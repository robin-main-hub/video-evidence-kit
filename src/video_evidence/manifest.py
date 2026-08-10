"""Creation and verification of sealed video evidence pack manifests."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .png import read_png_dimensions
from .timecode import format_timecode


SCHEMA_VERSION = "video-evidence-pack-v1"
VERIFIER_VERSION = "0.1.0"

_TOP_LEVEL_KEYS = {
    "schema_version",
    "pack_id",
    "created_at",
    "source",
    "requested_interval",
    "frames",
    "transcript",
    "verification",
}
_SOURCE_KEYS = {"type", "locator", "acquisition_method", "tools"}
_INTERVAL_KEYS = {"start_ms", "end_ms"}
_FRAME_KEYS = {
    "id",
    "timestamp_ms",
    "timestamp",
    "file",
    "width",
    "height",
    "bytes",
    "sha256",
}
_TRANSCRIPT_KEYS = {"file", "format", "included", "bytes", "sha256"}
_VERIFICATION_KEYS = {"status", "verifier_version"}
_SOURCE_TYPES = {"existing_frames", "local_video", "url"}
_PACK_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_CREATED_AT_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T"
    r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|\+00:00)"
)
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
_MAX_PNG_DIMENSION = 0x7FFF_FFFF


@dataclass(frozen=True)
class VerificationReport:
    """Non-throwing verification result for a single evidence pack."""

    ok: bool
    errors: tuple[str, ...]
    frame_count: int
    manifest_sha256: str | None

    def raise_for_errors(self) -> None:
        """Raise ``ValueError`` when verification did not succeed."""
        if not self.ok:
            details = "\n".join(self.errors)
            raise ValueError(f"evidence pack verification failed:\n{details}")


def sha256_file(path: Path) -> str:
    """Return the lowercase SHA-256 digest of a file's bytes."""
    digest = sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_bytes(value: object) -> bytes:
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
        allow_nan=False,
    )
    return (text + "\n").encode("utf-8")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_safe_pack_id(value: object) -> bool:
    return isinstance(value, str) and _PACK_ID_PATTERN.fullmatch(value) is not None


def _is_utc_rfc3339(value: object) -> bool:
    if not isinstance(value, str) or _CREATED_AT_PATTERN.fullmatch(value) is None:
        return False
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.utcoffset() is not None and parsed.utcoffset().total_seconds() == 0


def _is_safe_source_locator(value: object) -> bool:
    if not _is_nonempty_string(value):
        return False
    assert isinstance(value, str)
    if value.casefold().startswith("file:"):
        return False
    if value.startswith(("/", "\\")):
        return False
    if PureWindowsPath(value).is_absolute():
        return False
    return not re.match(r"^[A-Za-z]:[\\/]", value)


def _has_symlink_component(pack_root: Path, relative_path: PurePosixPath) -> bool:
    current = pack_root
    for part in relative_path.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _safe_evidence_path(value: object, category: str) -> PurePosixPath | None:
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    if "\\" in value or PureWindowsPath(value).is_absolute():
        return None
    path = PurePosixPath(value)
    if path.as_posix() != value:
        return None
    if path.is_absolute() or len(path.parts) != 2:
        return None
    if path.parts[0] != category or path.parts[1] in {"", ".", ".."}:
        return None
    if any(part == ".." for part in path.parts):
        return None
    if category == "frames" and (
        path.name == ".png" or not path.name.endswith(".png")
    ):
        return None
    return path


def _input_evidence_path(
    pack_root: Path, value: object, category: str
) -> tuple[str, Path]:
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError(f"{category} path must be a string or path-like value")

    raw = os.fspath(value)
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError(f"{category} path must be a nonempty filesystem path")

    root_resolved = pack_root.resolve(strict=False)
    supplied = Path(raw)
    if supplied.is_absolute():
        try:
            relative = supplied.resolve(strict=False).relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError(f"{category} path must stay inside the pack root") from exc
        relative_value = relative.as_posix()
    else:
        relative_value = raw

    relative_path = _safe_evidence_path(relative_value, category)
    if relative_path is None:
        raise ValueError(
            f"{category} path must be a safe direct child of {category}/"
        )
    disk_path = pack_root.joinpath(*relative_path.parts)
    if _has_symlink_component(pack_root, relative_path):
        raise ValueError(f"{category} path must not contain a symlink")
    try:
        disk_path.resolve(strict=False).relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"{category} path resolves outside the pack root") from exc
    if not disk_path.is_file():
        raise ValueError(f"{category} file is missing or is not regular: {relative_value}")
    return relative_path.as_posix(), disk_path


def _copy_source(source_value: object) -> dict[str, object]:
    if not isinstance(source_value, Mapping):
        raise ValueError("metadata source must be an object")

    source_type = source_value.get("type")
    locator = source_value.get("locator")
    acquisition_method = source_value.get("acquisition_method")
    tools = source_value.get("tools")
    if source_type not in _SOURCE_TYPES:
        raise ValueError("metadata source type is invalid")
    if not _is_safe_source_locator(locator):
        raise ValueError("metadata source locator must not be an absolute local path")
    if not _is_nonempty_string(acquisition_method):
        raise ValueError("metadata acquisition method must be nonempty")
    if not isinstance(tools, Mapping) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in tools.items()
    ):
        raise ValueError("metadata source tools must map strings to strings")

    return {
        "type": source_type,
        "locator": locator,
        "acquisition_method": acquisition_method,
        "tools": dict(tools),
    }


def _copy_requested_interval(value: object) -> dict[str, int] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != _INTERVAL_KEYS:
        raise ValueError("requested interval must contain exactly start_ms and end_ms")
    start_ms = value.get("start_ms")
    end_ms = value.get("end_ms")
    if (
        not _is_int(start_ms)
        or not _is_int(end_ms)
        or start_ms < 0
        or end_ms < start_ms
    ):
        raise ValueError("requested interval values are invalid")
    return {"start_ms": start_ms, "end_ms": end_ms}


def _spec_path(spec: Mapping[str, object], category: str) -> object:
    has_path = "path" in spec
    has_file = "file" in spec
    if has_path == has_file:
        raise ValueError(f"{category} specification needs exactly one of path or file")
    return spec["path"] if has_path else spec["file"]


def build_manifest(
    pack_root: Path,
    metadata: Mapping[str, object],
    frame_specs: Sequence[Mapping[str, object]],
    transcript: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build and canonically write a v1 manifest from files already in a pack."""
    root = Path(pack_root)
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata must be an object")
    if isinstance(frame_specs, (str, bytes)) or not isinstance(frame_specs, Sequence):
        raise ValueError("frame specifications must be a sequence")
    if not frame_specs:
        raise ValueError("at least one frame is required")
    if len(frame_specs) > 999:
        raise ValueError("v1 packs support at most 999 frames")

    pack_id = metadata.get("pack_id")
    created_at = metadata.get("created_at")
    if not _is_safe_pack_id(pack_id):
        raise ValueError("metadata pack_id must be a nonempty safe identifier")
    if not _is_utc_rfc3339(created_at):
        raise ValueError("metadata created_at must be a UTC RFC3339 string")

    frames: list[dict[str, object]] = []
    previous_timestamp: int | None = None
    declared_files: set[str] = set()
    for index, spec in enumerate(frame_specs, start=1):
        if not isinstance(spec, Mapping):
            raise ValueError(f"frame {index} specification must be an object")
        timestamp_ms = spec.get("timestamp_ms")
        if not _is_int(timestamp_ms) or timestamp_ms < 0:
            raise ValueError(f"frame {index} timestamp_ms must be nonnegative")
        if previous_timestamp is not None and timestamp_ms <= previous_timestamp:
            raise ValueError("frame timestamps must be strictly increasing")
        previous_timestamp = timestamp_ms

        relative_file, disk_path = _input_evidence_path(
            root, _spec_path(spec, "frame"), "frames"
        )
        if relative_file in declared_files:
            raise ValueError(f"duplicate frame file: {relative_file}")
        declared_files.add(relative_file)
        width, height = read_png_dimensions(disk_path)
        frames.append(
            {
                "id": f"F{index:03d}",
                "timestamp_ms": timestamp_ms,
                "timestamp": format_timecode(timestamp_ms),
                "file": relative_file,
                "width": width,
                "height": height,
                "bytes": disk_path.stat().st_size,
                "sha256": sha256_file(disk_path),
            }
        )

    transcript_manifest: dict[str, object] | None = None
    if transcript is not None:
        if not isinstance(transcript, Mapping):
            raise ValueError("transcript specification must be an object")
        transcript_format = transcript.get("format")
        if not _is_nonempty_string(transcript_format):
            raise ValueError("transcript format must be nonempty")
        relative_file, disk_path = _input_evidence_path(
            root, _spec_path(transcript, "transcript"), "transcript"
        )
        transcript_manifest = {
            "file": relative_file,
            "format": transcript_format,
            "included": True,
            "bytes": disk_path.stat().st_size,
            "sha256": sha256_file(disk_path),
        }

    manifest: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "pack_id": pack_id,
        "created_at": created_at,
        "source": _copy_source(metadata.get("source")),
        "requested_interval": _copy_requested_interval(
            metadata.get("requested_interval")
        ),
        "frames": frames,
        "transcript": transcript_manifest,
        "verification": {
            "status": "VERIFIED",
            "verifier_version": VERIFIER_VERSION,
        },
    }

    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("manifest.json must not be a symlink")
    root.mkdir(parents=True, exist_ok=True)
    manifest_path.write_bytes(_canonical_bytes(manifest))
    return manifest


def _error(errors: list[str], code: str, message: str) -> None:
    errors.append(f"{code}: {message}")


def _exact_object(
    value: object,
    expected_keys: set[str],
    errors: list[str],
    code_prefix: str,
    label: str,
) -> dict[str, object] | None:
    if not isinstance(value, dict):
        _error(errors, f"{code_prefix}_TYPE", f"{label} must be an object")
        return None
    if set(value) != expected_keys:
        _error(errors, f"{code_prefix}_KEYS", f"{label} has incorrect keys")
    return value


def _scan_tree(pack_root: Path, errors: list[str]) -> tuple[set[str], set[str]]:
    files: set[str] = set()
    directories: set[str] = set()

    def visit(directory: Path, relative_directory: PurePosixPath | None) -> None:
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as exc:
            label = "." if relative_directory is None else relative_directory.as_posix()
            _error(errors, "PACK_SCAN", f"cannot inspect {label}: {exc}")
            return

        for entry in entries:
            relative = (
                PurePosixPath(entry.name)
                if relative_directory is None
                else relative_directory / entry.name
            )
            label = relative.as_posix()
            try:
                if entry.is_symlink():
                    _error(errors, "SYMLINK", f"symlink is forbidden: {label}")
                elif entry.is_dir(follow_symlinks=False):
                    directories.add(label)
                    visit(Path(entry.path), relative)
                elif entry.is_file(follow_symlinks=False):
                    files.add(label)
                else:
                    _error(errors, "UNSUPPORTED_ENTRY", f"not a regular file: {label}")
            except OSError as exc:
                _error(errors, "PACK_SCAN", f"cannot inspect {label}: {exc}")

    visit(pack_root, None)
    return files, directories


def _parse_manifest(
    payload: bytes, errors: list[str]
) -> tuple[object | None, bool]:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        _error(errors, "MANIFEST_ENCODING", f"manifest is not UTF-8: {exc}")
        return None, False

    duplicate_keys: list[str] = []

    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                duplicate_keys.append(key)
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise ValueError(f"non-finite number {value}")

    try:
        manifest = json.loads(
            text,
            object_pairs_hook=object_pairs,
            parse_constant=reject_constant,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        _error(errors, "MANIFEST_JSON", f"invalid JSON: {exc}")
        return None, False

    if duplicate_keys:
        names = ", ".join(sorted(set(duplicate_keys)))
        _error(errors, "MANIFEST_DUPLICATE_KEY", f"duplicate keys: {names}")
    try:
        if payload != _canonical_bytes(manifest):
            _error(
                errors,
                "MANIFEST_CANONICAL",
                "manifest.json must use sorted keys, indent 2, and one trailing newline",
            )
    except (TypeError, ValueError) as exc:
        _error(errors, "MANIFEST_CANONICAL", f"cannot canonicalize manifest: {exc}")
    return manifest, True


def _validate_requested_interval(value: object, errors: list[str]) -> None:
    if value is None:
        return
    interval = _exact_object(
        value, _INTERVAL_KEYS, errors, "REQUESTED_INTERVAL", "requested_interval"
    )
    if interval is None:
        return
    start_ms = interval.get("start_ms")
    end_ms = interval.get("end_ms")
    if (
        not _is_int(start_ms)
        or not _is_int(end_ms)
        or start_ms < 0
        or end_ms < start_ms
    ):
        _error(
            errors,
            "REQUESTED_INTERVAL_VALUE",
            "interval values must be nonnegative integers with end_ms >= start_ms",
        )


def _validate_source(value: object, errors: list[str]) -> None:
    source = _exact_object(
        value, _SOURCE_KEYS, errors, "SOURCE", "source"
    )
    if source is None:
        return
    if source.get("type") not in _SOURCE_TYPES:
        _error(errors, "SOURCE_TYPE", "source type is invalid")
    if not _is_safe_source_locator(source.get("locator")):
        _error(
            errors,
            "SOURCE_LOCATOR",
            "source locator must be nonempty and must not be an absolute local path",
        )
    if not _is_nonempty_string(source.get("acquisition_method")):
        _error(
            errors,
            "SOURCE_ACQUISITION_METHOD",
            "source acquisition_method must be nonempty",
        )
    tools = source.get("tools")
    if not isinstance(tools, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in tools.items()
    ):
        _error(errors, "SOURCE_TOOLS", "source tools must map strings to strings")


def _validate_declared_file(
    pack_root: Path,
    relative_path: PurePosixPath,
    record: dict[str, object],
    errors: list[str],
    code_prefix: str,
    subject: str,
) -> Path | None:
    label = relative_path.as_posix()
    if _has_symlink_component(pack_root, relative_path):
        return None
    path = pack_root.joinpath(*relative_path.parts)
    if not path.exists():
        _error(errors, f"{code_prefix}_MISSING", f"{subject} is missing: {label}")
        return None
    if not path.is_file():
        _error(
            errors,
            f"{code_prefix}_NOT_FILE",
            f"{subject} is not a regular file: {label}",
        )
        return None
    try:
        actual_bytes = path.stat().st_size
        if _is_int(record.get("bytes")) and record["bytes"] != actual_bytes:
            _error(
                errors, f"{code_prefix}_BYTES", f"{subject} byte count does not match disk"
            )
        expected_sha = record.get("sha256")
        if (
            isinstance(expected_sha, str)
            and _SHA256_PATTERN.fullmatch(expected_sha)
            and sha256_file(path) != expected_sha
        ):
            _error(
                errors, f"{code_prefix}_HASH", f"{subject} SHA-256 does not match disk"
            )
    except OSError as exc:
        _error(errors, f"{code_prefix}_READ", f"cannot inspect {subject}: {exc}")
        return None
    return path


def _validate_frames(
    value: object, pack_root: Path, errors: list[str]
) -> tuple[int, set[str]]:
    if not isinstance(value, list):
        _error(errors, "FRAMES_TYPE", "frames must be a list")
        return 0, set()
    frame_count = len(value)
    if not value:
        _error(errors, "FRAMES_EMPTY", "frames must contain at least one frame")
    if frame_count > 999:
        _error(errors, "FRAME_ID", "v1 packs support at most 999 frame IDs")

    declared: set[str] = set()
    previous_timestamp: int | None = None
    for index, frame in enumerate(value, start=1):
        frame = _exact_object(
            frame, _FRAME_KEYS, errors, "FRAME", f"frame {index}"
        )
        if frame is None:
            continue

        expected_id = f"F{index:03d}"
        if index > 999 or frame.get("id") != expected_id:
            _error(errors, "FRAME_ID", f"frame {index} ID must be {expected_id}")

        timestamp_ms = frame.get("timestamp_ms")
        if not _is_int(timestamp_ms) or timestamp_ms < 0:
            _error(
                errors,
                "FRAME_TIMESTAMP_MS",
                f"frame {index} timestamp_ms must be a nonnegative integer",
            )
        else:
            if previous_timestamp is not None and timestamp_ms <= previous_timestamp:
                _error(
                    errors,
                    "FRAME_TIMESTAMP_ORDER",
                    f"frame {index} timestamp must be strictly increasing",
                )
            previous_timestamp = timestamp_ms
            expected_timestamp = format_timecode(timestamp_ms)
            if frame.get("timestamp") != expected_timestamp:
                _error(
                    errors,
                    "FRAME_TIMESTAMP",
                    f"frame {index} timestamp must be {expected_timestamp}",
                )
        if not isinstance(frame.get("timestamp"), str):
            _error(errors, "FRAME_TIMESTAMP", f"frame {index} timestamp must be a string")

        relative_path = _safe_evidence_path(frame.get("file"), "frames")
        if relative_path is None:
            _error(
                errors,
                "FRAME_FILE",
                f"frame {index} file must be a relative frames/*.png path",
            )
        else:
            label = relative_path.as_posix()
            if label in declared:
                _error(errors, "FRAME_FILE", f"duplicate frame file: {label}")
            declared.add(label)

        width = frame.get("width")
        if not _is_int(width) or not 1 <= width <= _MAX_PNG_DIMENSION:
            _error(errors, "FRAME_WIDTH", f"frame {index} width is invalid")
        height = frame.get("height")
        if not _is_int(height) or not 1 <= height <= _MAX_PNG_DIMENSION:
            _error(errors, "FRAME_HEIGHT", f"frame {index} height is invalid")
        byte_count = frame.get("bytes")
        if not _is_int(byte_count) or byte_count < 0:
            _error(errors, "FRAME_BYTES", f"frame {index} bytes is invalid")
        digest = frame.get("sha256")
        if not isinstance(digest, str) or _SHA256_PATTERN.fullmatch(digest) is None:
            _error(errors, "FRAME_SHA256", f"frame {index} sha256 is invalid")

        if relative_path is not None:
            path = _validate_declared_file(
                pack_root, relative_path, frame, errors, "FRAME", f"frame {index}"
            )
            if path is not None:
                try:
                    dimensions = read_png_dimensions(path)
                except (OSError, ValueError) as exc:
                    _error(
                        errors,
                        "FRAME_PNG",
                        f"frame {index} is not a readable PNG: {exc}",
                    )
                else:
                    expected = (frame.get("width"), frame.get("height"))
                    if all(_is_int(item) for item in expected) and dimensions != expected:
                        _error(
                            errors,
                            "FRAME_DIMENSIONS",
                            f"frame {index} dimensions do not match disk",
                        )

    return frame_count, declared


def _validate_transcript(
    value: object, pack_root: Path, errors: list[str]
) -> set[str]:
    if value is None:
        return set()
    transcript = _exact_object(
        value, _TRANSCRIPT_KEYS, errors, "TRANSCRIPT", "transcript"
    )
    if transcript is None:
        return set()
    if transcript.get("included") is not True:
        _error(errors, "TRANSCRIPT_INCLUDED", "transcript included must be true")
    if not _is_nonempty_string(transcript.get("format")):
        _error(errors, "TRANSCRIPT_FORMAT", "transcript format must be nonempty")

    relative_path = _safe_evidence_path(transcript.get("file"), "transcript")
    if relative_path is None:
        _error(
            errors,
            "TRANSCRIPT_FILE",
            "transcript file must be a relative transcript/* path",
        )
    byte_count = transcript.get("bytes")
    if not _is_int(byte_count) or byte_count < 0:
        _error(errors, "TRANSCRIPT_BYTES", "transcript bytes is invalid")
    digest = transcript.get("sha256")
    if not isinstance(digest, str) or _SHA256_PATTERN.fullmatch(digest) is None:
        _error(errors, "TRANSCRIPT_SHA256", "transcript sha256 is invalid")

    if relative_path is None:
        return set()
    label = relative_path.as_posix()
    _validate_declared_file(
        pack_root, relative_path, transcript, errors, "TRANSCRIPT", "transcript"
    )
    return {label}


def _validate_verification(value: object, errors: list[str]) -> None:
    verification = _exact_object(
        value, _VERIFICATION_KEYS, errors, "VERIFICATION", "verification"
    )
    if verification is None:
        return
    if verification.get("status") != "VERIFIED":
        _error(errors, "VERIFICATION_STATUS", "verification status must be VERIFIED")
    if verification.get("verifier_version") != VERIFIER_VERSION:
        _error(
            errors,
            "VERIFIER_VERSION",
            f"verifier_version must be {VERIFIER_VERSION}",
        )


def _validate_manifest(
    manifest: object, pack_root: Path, errors: list[str]
) -> tuple[int, set[str], set[str]]:
    if not isinstance(manifest, dict):
        _error(errors, "MANIFEST_TYPE", "manifest root must be an object")
        return 0, {"manifest.json"}, set()
    if set(manifest) != _TOP_LEVEL_KEYS:
        _error(errors, "TOP_LEVEL_KEYS", "manifest has incorrect top-level keys")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        _error(errors, "SCHEMA_VERSION", f"schema_version must be {SCHEMA_VERSION}")
    if not _is_safe_pack_id(manifest.get("pack_id")):
        _error(errors, "PACK_ID", "pack_id must be a nonempty safe identifier")
    if not _is_utc_rfc3339(manifest.get("created_at")):
        _error(errors, "CREATED_AT", "created_at must be a UTC RFC3339 string")

    _validate_source(manifest.get("source"), errors)
    _validate_requested_interval(manifest.get("requested_interval"), errors)
    frame_count, frame_files = _validate_frames(
        manifest.get("frames"), pack_root, errors
    )
    transcript_files = _validate_transcript(
        manifest.get("transcript"), pack_root, errors
    )
    _validate_verification(manifest.get("verification"), errors)

    declared_files = {"manifest.json", *frame_files, *transcript_files}
    allowed_directories = {"frames"}
    if transcript_files:
        allowed_directories.add("transcript")
    return frame_count, declared_files, allowed_directories


def verify_pack(pack_root: Path) -> VerificationReport:
    """Verify a v1 evidence pack without raising for malformed input."""
    root = Path(pack_root)
    errors: list[str] = []
    manifest_digest: str | None = None
    frame_count = 0

    try:
        if root.is_symlink():
            _error(errors, "PACK_ROOT_SYMLINK", "pack root must not be a symlink")
            return VerificationReport(False, tuple(errors), 0, None)
        if not root.exists() or not root.is_dir():
            _error(errors, "PACK_ROOT", "pack root is missing or is not a directory")
            return VerificationReport(False, tuple(errors), 0, None)

        files, directories = _scan_tree(root, errors)
        manifest_path = root / "manifest.json"
        if manifest_path.is_symlink():
            _error(errors, "MANIFEST_SYMLINK", "manifest.json must not be a symlink")
            return VerificationReport(False, tuple(errors), 0, None)
        if "manifest.json" not in files:
            _error(errors, "MANIFEST_MISSING", "manifest.json is missing")
            return VerificationReport(False, tuple(errors), 0, None)

        try:
            payload = manifest_path.read_bytes()
            manifest_digest = sha256(payload).hexdigest()
        except OSError as exc:
            _error(errors, "MANIFEST_READ", f"cannot read manifest.json: {exc}")
            return VerificationReport(False, tuple(errors), 0, None)

        manifest, parsed = _parse_manifest(payload, errors)
        if not parsed:
            declared_files = {"manifest.json"}
            allowed_directories: set[str] = set()
        else:
            frame_count, declared_files, allowed_directories = _validate_manifest(
                manifest, root, errors
            )

        for extra_file in sorted(files - declared_files):
            _error(errors, "UNDECLARED_FILE", f"undeclared regular file: {extra_file}")
        for extra_directory in sorted(directories - allowed_directories):
            _error(
                errors,
                "UNDECLARED_DIRECTORY",
                f"undeclared directory: {extra_directory}",
            )
    except Exception as exc:  # Verification is deliberately fail-closed and non-throwing.
        _error(errors, "VERIFICATION_INTERNAL", f"verification could not complete: {exc}")

    return VerificationReport(not errors, tuple(errors), frame_count, manifest_digest)
