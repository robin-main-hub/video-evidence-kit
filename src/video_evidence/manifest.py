"""Creation and verification of sealed video evidence pack manifests."""

from __future__ import annotations

import json
import errno
import os
import re
import secrets
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from itertools import islice
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .png import (
    MAX_PNG_DIMENSION,
    MAX_PNG_FILE_BYTES,
    read_png_dimensions,
    validate_png_reader,
)
from .timecode import format_timecode


SCHEMA_VERSION = "video-evidence-pack-v1"
VERIFIER_VERSION = "0.1.0"

# Public verification budgets for bounded work on untrusted packs.
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_TREE_ENTRIES = 4096
MAX_TREE_DEPTH = 4
MAX_ERRORS = 100
MAX_DECLARED_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_FRAMES = 999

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
_ASCII_CONTROL_PATTERN = re.compile(r"[\x00-\x1f\x7f]")
_SOURCE_LOCATOR_SENSITIVE_COMPONENT = (
    r"(?:auth|authorization|bearer|cookie|cookies|credential|credentials|key|"
    r"ghp|pass|passwd|password|pat|pk|pwd|rk|secret|secrets|session|sk|token|"
    r"tokens|userinfo|xoxa|xoxb|xoxp|xoxr|xoxs)"
)
SOURCE_LOCATOR_PATTERN = (
    r"^(?!.*\.\.)"
    r"(?!(?:data|file|ftp|ftps|http|https|mailto|sftp|ssh|ws|wss):)"
    rf"(?!{_SOURCE_LOCATOR_SENSITIVE_COMPONENT}(?:$|[:._-]))"
    rf"(?!.*[:._-]{_SOURCE_LOCATOR_SENSITIVE_COMPONENT}(?:$|[:._-]))"
    r"(?:[a-z0-9][a-z0-9._-]{0,127}|"
    r"[a-z][a-z0-9-]{0,31}:"
    r"(?:[a-z0-9][a-z0-9._-]{0,127}|sha256:[0-9a-f]{8,64}))$"
)
SOURCE_LOCATOR_MAX_CHARS = 161
_SOURCE_LOCATOR_PATTERN = re.compile(SOURCE_LOCATOR_PATTERN)
_StatSignature = tuple[int, int, int, int, int, int]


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


@dataclass(frozen=True)
class _FileSnapshot:
    identity: _StatSignature
    byte_count: int
    sha256: str
    png_dimensions: tuple[int, int] | None


@dataclass(frozen=True)
class _PublishedManifest:
    identity: _StatSignature
    sha256: str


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
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and _ASCII_CONTROL_PATTERN.search(value) is None
    )


def _is_safe_pack_id(value: object) -> bool:
    return _is_nonempty_string(value) and _PACK_ID_PATTERN.fullmatch(value) is not None


def _is_utc_rfc3339(value: object) -> bool:
    if not _is_nonempty_string(value) or _CREATED_AT_PATTERN.fullmatch(value) is None:
        return False
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.utcoffset() is not None and parsed.utcoffset().total_seconds() == 0


def validate_source_locator(value: object) -> str:
    """Return a canonical opaque locator or raise a sanitized ``ValueError``."""
    if (
        not isinstance(value, str)
        or len(value) > SOURCE_LOCATOR_MAX_CHARS
        or _SOURCE_LOCATOR_PATTERN.fullmatch(value) is None
    ):
        raise ValueError("source locator must use opaque identifier syntax")
    return value


def _is_safe_source_locator(value: object) -> bool:
    try:
        validate_source_locator(value)
    except ValueError:
        return False
    return True


def _has_symlink_component(pack_root: Path, relative_path: PurePosixPath) -> bool:
    current = pack_root
    for part in relative_path.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _safe_evidence_path(value: object, category: str) -> PurePosixPath | None:
    if not _is_nonempty_string(value):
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
    if path.name != path.name.strip():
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
    try:
        locator = validate_source_locator(locator)
    except ValueError:
        raise ValueError(
            "metadata source locator must use opaque identifier syntax"
        ) from None
    if not _is_nonempty_string(acquisition_method):
        raise ValueError("metadata acquisition method must be nonempty")
    if not isinstance(tools, Mapping) or not all(
        _is_nonempty_string(key) and _is_nonempty_string(item)
        for key, item in tools.items()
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


def _open_pack_root(pack_root: Path) -> int:
    if os.path.lexists(pack_root) and pack_root.is_symlink():
        raise ValueError("pack root must not be a symlink")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        root_fd = os.open(pack_root, flags)
    except OSError as exc:
        raise ValueError("pack root is missing or is not a directory") from exc
    if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
        os.close(root_fd)
        raise ValueError("pack root is missing or is not a directory")
    return root_fd


def _entry_exists(directory_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _unlink_manifest_identity(
    root_fd: int, identity: tuple[int, int]
) -> bool:
    try:
        current = os.stat("manifest.json", dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(current.st_mode)
        or (current.st_dev, current.st_ino) != identity
    ):
        return False
    os.unlink("manifest.json", dir_fd=root_fd)
    os.fsync(root_fd)
    return True


def _write_new_manifest(root_fd: int, payload: bytes) -> _PublishedManifest:
    temporary_name: str | None = None
    temporary_fd: int | None = None
    created_identity: tuple[int, int] | None = None
    completed = False
    try:
        if _entry_exists(root_fd, "manifest.json"):
            raise ValueError("manifest.json already exists")

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        for _ in range(128):
            candidate = f".manifest.json.{secrets.token_hex(16)}.tmp"
            try:
                temporary_fd = os.open(candidate, flags, 0o600, dir_fd=root_fd)
            except FileExistsError:
                continue
            temporary_name = candidate
            break
        else:
            raise OSError("could not reserve a manifest temporary file")

        view = memoryview(payload)
        while view:
            written = os.write(temporary_fd, view)
            if written <= 0:
                raise OSError("manifest temporary write made no progress")
            view = view[written:]
        os.fsync(temporary_fd)
        temporary = os.fstat(temporary_fd)
        temporary_identity = (temporary.st_dev, temporary.st_ino)
        try:
            os.link(
                temporary_name,
                "manifest.json",
                src_dir_fd=root_fd,
                dst_dir_fd=root_fd,
                follow_symlinks=False,
            )
        except FileExistsError as exc:
            raise ValueError("manifest.json already exists") from exc

        created_identity = temporary_identity
        created = os.stat("manifest.json", dir_fd=root_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(created.st_mode)
            or (created.st_dev, created.st_ino) != temporary_identity
        ):
            raise OSError("atomic manifest destination identity does not match temporary")
        os.fsync(root_fd)
        os.unlink(temporary_name, dir_fd=root_fd)
        temporary_name = None
        os.fsync(root_fd)
        os.fsync(temporary_fd)
        published_identity = _stat_identity(os.fstat(temporary_fd))
        published = os.stat(
            "manifest.json", dir_fd=root_fd, follow_symlinks=False
        )
        if _stat_identity(published) != published_identity:
            raise OSError("published manifest identity changed before verification")
        os.close(temporary_fd)
        temporary_fd = None
        completed = True
        return _PublishedManifest(
            identity=published_identity,
            sha256=sha256(payload).hexdigest(),
        )
    finally:
        if temporary_fd is not None:
            os.close(temporary_fd)
        if temporary_name is not None:
            try:
                os.unlink(temporary_name, dir_fd=root_fd)
            except FileNotFoundError:
                pass
        if created_identity is not None and not completed:
            _unlink_manifest_identity(root_fd, created_identity)


def _path_names_root(pack_root: Path, identity: tuple[int, int]) -> bool:
    try:
        current_fd = _open_pack_root(pack_root)
    except ValueError:
        return False
    try:
        current = os.fstat(current_fd)
        return (current.st_dev, current.st_ino) == identity
    finally:
        os.close(current_fd)


def build_manifest(
    pack_root: Path,
    metadata: Mapping[str, object],
    frame_specs: Sequence[Mapping[str, object]],
    transcript: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build and canonically write a v1 manifest from files already in a pack."""
    root = Path(pack_root)
    if os.path.lexists(root) and root.is_symlink():
        raise ValueError("pack root must not be a symlink")
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata must be an object")
    if isinstance(frame_specs, (str, bytes)) or not isinstance(frame_specs, Sequence):
        raise ValueError("frame specifications must be a sequence")
    if not frame_specs:
        raise ValueError("at least one frame is required")
    if len(frame_specs) > MAX_FRAMES:
        raise ValueError(f"v1 packs support at most {MAX_FRAMES} frames")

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

    payload = _canonical_bytes(manifest)
    root_fd = _open_pack_root(root)
    retained_root = os.fstat(root_fd)
    root_identity = (retained_root.st_dev, retained_root.st_ino)
    try:
        published = _write_new_manifest(root_fd, payload)
        report = _verify_pack_fd(root_fd, published)
        if not _path_names_root(root, root_identity):
            report = VerificationReport(
                False,
                (*report.errors, "PACK_ROOT_REPLACED: pack root path changed"),
                report.frame_count,
                report.manifest_sha256,
            )
        if not report.ok:
            removed = _unlink_manifest_identity(
                root_fd, (published.identity[0], published.identity[1])
            )
            details = "; ".join(report.errors)
            if not removed:
                details = (
                    f"{details}; MANIFEST_CLEANUP: created manifest identity changed"
                )
            raise ValueError(f"manifest self-verification failed: {details}")
        return manifest
    finally:
        os.close(root_fd)


def _build_manifest_fd(
    root_fd: int,
    metadata: Mapping[str, object],
    frame_specs: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """Seal frames through a caller-retained pack-root descriptor.

    This private entry point exists for staging workflows that must not resolve the
    pack root through a mutable pathname.  The public ``build_manifest`` contract
    remains path based and unchanged.
    """
    retained_root = os.fstat(root_fd)
    if not stat.S_ISDIR(retained_root.st_mode):
        raise ValueError("pack root descriptor must name a directory")
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata must be an object")
    if isinstance(frame_specs, (str, bytes)) or not isinstance(frame_specs, Sequence):
        raise ValueError("frame specifications must be a sequence")
    if not frame_specs:
        raise ValueError("at least one frame is required")
    if len(frame_specs) > MAX_FRAMES:
        raise ValueError(f"v1 packs support at most {MAX_FRAMES} frames")

    pack_id = metadata.get("pack_id")
    created_at = metadata.get("created_at")
    if not _is_safe_pack_id(pack_id):
        raise ValueError("metadata pack_id must be a nonempty safe identifier")
    if not _is_utc_rfc3339(created_at):
        raise ValueError("metadata created_at must be a UTC RFC3339 string")

    frames: list[dict[str, object]] = []
    previous_timestamp: int | None = None
    declared_files: set[str] = set()
    cache: dict[_StatSignature, _FileSnapshot] = {}
    errors: list[str] = []
    for index, spec in enumerate(frame_specs, start=1):
        if not isinstance(spec, Mapping):
            raise ValueError(f"frame {index} specification must be an object")
        timestamp_ms = spec.get("timestamp_ms")
        if not _is_int(timestamp_ms) or timestamp_ms < 0:
            raise ValueError(f"frame {index} timestamp_ms must be nonnegative")
        if previous_timestamp is not None and timestamp_ms <= previous_timestamp:
            raise ValueError("frame timestamps must be strictly increasing")
        previous_timestamp = timestamp_ms

        supplied_path = _spec_path(spec, "frame")
        if not isinstance(supplied_path, (str, os.PathLike)):
            raise ValueError("frame path must be a string or path-like value")
        raw_path = os.fspath(supplied_path)
        if not isinstance(raw_path, str):
            raise ValueError("frame path must be text")
        relative_path = _safe_evidence_path(raw_path, "frames")
        if relative_path is None:
            raise ValueError("frame path must be a safe relative frames/*.png path")
        relative_file = relative_path.as_posix()
        if relative_file in declared_files:
            raise ValueError(f"duplicate frame file: {relative_file}")
        declared_files.add(relative_file)

        snapshot = _read_declared_snapshot(
            root_fd,
            relative_path,
            errors,
            cache,
            "FRAME",
            f"frame {index}",
        )
        if snapshot is None or snapshot.png_dimensions is None or errors:
            details = "; ".join(errors) or f"FRAME_READ: frame {index} unavailable"
            raise ValueError(f"frame snapshot validation failed: {details}")
        width, height = snapshot.png_dimensions
        frames.append(
            {
                "id": f"F{index:03d}",
                "timestamp_ms": timestamp_ms,
                "timestamp": format_timecode(timestamp_ms),
                "file": relative_file,
                "width": width,
                "height": height,
                "bytes": snapshot.byte_count,
                "sha256": snapshot.sha256,
            }
        )

    manifest: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "pack_id": pack_id,
        "created_at": created_at,
        "source": _copy_source(metadata.get("source")),
        "requested_interval": _copy_requested_interval(
            metadata.get("requested_interval")
        ),
        "frames": frames,
        "transcript": None,
        "verification": {
            "status": "VERIFIED",
            "verifier_version": VERIFIER_VERSION,
        },
    }

    published = _write_new_manifest(root_fd, _canonical_bytes(manifest))
    report = _verify_pack_fd(root_fd, published)
    if not report.ok:
        removed = _unlink_manifest_identity(
            root_fd, (published.identity[0], published.identity[1])
        )
        details = "; ".join(report.errors)
        if not removed:
            details = f"{details}; MANIFEST_CLEANUP: created manifest identity changed"
        raise ValueError(f"manifest self-verification failed: {details}")
    return manifest


def _error(errors: list[str], code: str, message: str) -> None:
    if len(errors) < MAX_ERRORS:
        errors.append(f"{code}: {message}")


def _stat_identity(value: os.stat_result) -> _StatSignature:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _open_relative_regular(
    root_fd: int,
    relative_path: PurePosixPath,
    errors: list[str],
    code_prefix: str,
    subject: str,
) -> tuple[int, os.stat_result] | None:
    directory_fd = os.dup(root_fd)
    directory_flags = (
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        for component in relative_path.parts[:-1]:
            try:
                before = os.stat(component, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                _error(errors, f"{code_prefix}_MISSING", f"{subject} is missing")
                return None
            if stat.S_ISLNK(before.st_mode):
                _error(errors, f"{code_prefix}_SYMLINK", f"{subject} contains a symlink")
                return None
            if not stat.S_ISDIR(before.st_mode):
                _error(errors, f"{code_prefix}_NOT_FILE", f"{subject} parent is not a directory")
                return None
            try:
                next_fd = os.open(component, directory_flags, dir_fd=directory_fd)
            except OSError as exc:
                code = f"{code_prefix}_SYMLINK" if exc.errno == errno.ELOOP else f"{code_prefix}_OPEN"
                _error(errors, code, f"cannot open {subject}: {exc}")
                return None
            after = os.fstat(next_fd)
            if _stat_identity(before) != _stat_identity(after):
                os.close(next_fd)
                _error(errors, "DECLARED_FILE_MUTATION", f"{subject} parent changed while opening")
                return None
            os.close(directory_fd)
            directory_fd = next_fd

        name = relative_path.parts[-1]
        try:
            before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            _error(errors, f"{code_prefix}_MISSING", f"{subject} is missing")
            return None
        if stat.S_ISLNK(before.st_mode):
            _error(errors, f"{code_prefix}_SYMLINK", f"{subject} is a symlink")
            return None
        if not stat.S_ISREG(before.st_mode):
            _error(errors, f"{code_prefix}_NOT_FILE", f"{subject} is not a regular file")
            return None
        file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            file_fd = os.open(name, file_flags, dir_fd=directory_fd)
        except OSError as exc:
            code = f"{code_prefix}_SYMLINK" if exc.errno == errno.ELOOP else f"{code_prefix}_OPEN"
            _error(errors, code, f"cannot open {subject}: {exc}")
            return None
        opened = os.fstat(file_fd)
        if not stat.S_ISREG(opened.st_mode):
            os.close(file_fd)
            _error(errors, f"{code_prefix}_NOT_FILE", f"{subject} is not a regular file")
            return None
        if _stat_identity(before) != _stat_identity(opened):
            os.close(file_fd)
            _error(errors, "DECLARED_FILE_MUTATION", f"{subject} changed while opening")
            return None
        return file_fd, opened
    finally:
        os.close(directory_fd)


def _read_declared_snapshot(
    root_fd: int,
    relative_path: PurePosixPath,
    errors: list[str],
    cache: dict[_StatSignature, _FileSnapshot],
    code_prefix: str,
    subject: str,
) -> _FileSnapshot | None:
    opened = _open_relative_regular(
        root_fd, relative_path, errors, code_prefix, subject
    )
    if opened is None:
        return None
    file_fd, before = opened
    identity = _stat_identity(before)
    try:
        cached = cache.get(identity)
        if cached is not None:
            after = os.fstat(file_fd)
            if _stat_identity(after) != identity:
                _error(errors, "DECLARED_FILE_MUTATION", f"{subject} changed while verifying")
                return None
            return cached

        if sum(item.byte_count for item in cache.values()) + before.st_size > MAX_DECLARED_TOTAL_BYTES:
            _error(
                errors,
                "DECLARED_BYTES_LIMIT",
                f"declared files exceed {MAX_DECLARED_TOTAL_BYTES} bytes",
            )
            return None

        digest = sha256()
        byte_count = 0
        png_dimensions = None
        skip_snapshot = False
        if code_prefix == "FRAME":
            buffered = bytearray()
            reached_eof = False

            def read_and_hash(size: int) -> bytes:
                nonlocal byte_count, reached_eof
                while len(buffered) < size and not reached_eof:
                    chunk = os.read(file_fd, 1024 * 1024)
                    if not chunk:
                        reached_eof = True
                        break
                    byte_count += len(chunk)
                    digest.update(chunk)
                    buffered.extend(chunk)
                result = bytes(buffered[:size])
                del buffered[:size]
                return result

            try:
                png_dimensions = validate_png_reader(
                    read_and_hash, file_size=before.st_size
                )
            except ValueError as exc:
                _error(errors, "FRAME_PNG", f"{subject} is not a readable PNG: {exc}")
                if before.st_size > MAX_PNG_FILE_BYTES:
                    skip_snapshot = True
                else:
                    while not reached_eof:
                        chunk = os.read(file_fd, 1024 * 1024)
                        if not chunk:
                            reached_eof = True
                            break
                        byte_count += len(chunk)
                        digest.update(chunk)
        else:
            while True:
                chunk = os.read(file_fd, 1024 * 1024)
                if not chunk:
                    break
                byte_count += len(chunk)
                digest.update(chunk)
        after = os.fstat(file_fd)
        if _stat_identity(after) != identity:
            _error(errors, "DECLARED_FILE_MUTATION", f"{subject} changed while verifying")
            return None
        if skip_snapshot:
            return None
        if byte_count != before.st_size:
            _error(errors, "DECLARED_FILE_MUTATION", f"{subject} changed while verifying")
            return None
        snapshot = _FileSnapshot(
            identity=identity,
            byte_count=byte_count,
            sha256=digest.hexdigest(),
            png_dimensions=png_dimensions,
        )
        cache[identity] = snapshot
        return snapshot
    except OSError as exc:
        _error(errors, f"{code_prefix}_READ", f"cannot inspect {subject}: {exc}")
        return None
    finally:
        os.close(file_fd)


def _read_manifest_bytes(
    root_fd: int, errors: list[str]
) -> tuple[bytes, str, _StatSignature] | None:
    opened = _open_relative_regular(
        root_fd,
        PurePosixPath("manifest.json"),
        errors,
        "MANIFEST",
        "manifest.json",
    )
    if opened is None:
        return None
    manifest_fd, before = opened
    identity = _stat_identity(before)
    try:
        if before.st_size > MAX_MANIFEST_BYTES:
            _error(
                errors,
                "MANIFEST_TOO_LARGE",
                f"manifest.json exceeds {MAX_MANIFEST_BYTES} bytes",
            )
            return None
        payload = bytearray()
        while len(payload) <= MAX_MANIFEST_BYTES:
            chunk = os.read(
                manifest_fd,
                min(1024 * 1024, MAX_MANIFEST_BYTES + 1 - len(payload)),
            )
            if not chunk:
                break
            payload.extend(chunk)
        if len(payload) > MAX_MANIFEST_BYTES:
            _error(
                errors,
                "MANIFEST_TOO_LARGE",
                f"manifest.json exceeds {MAX_MANIFEST_BYTES} bytes",
            )
            return None
        after = os.fstat(manifest_fd)
        if _stat_identity(after) != identity or len(payload) != before.st_size:
            _error(
                errors,
                "MANIFEST_MUTATION",
                "manifest.json changed while being read",
            )
            return None
        result = bytes(payload)
        return result, sha256(result).hexdigest(), identity
    except OSError as exc:
        _error(errors, "MANIFEST_READ", f"cannot read manifest.json: {exc}")
        return None
    finally:
        os.close(manifest_fd)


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


def _scan_tree(
    root_fd: int, errors: list[str]
) -> tuple[
    set[str],
    set[str],
    dict[str, _StatSignature],
    bool,
]:
    files: set[str] = set()
    directories: set[str] = set()
    signatures = {".": _stat_identity(os.fstat(root_fd))}
    entry_count = 0
    complete = True

    def visit(
        directory_fd: int,
        relative_directory: PurePosixPath | None,
        depth: int,
    ) -> None:
        nonlocal complete, entry_count
        before_directory = os.fstat(directory_fd)
        try:
            with os.scandir(directory_fd) as iterator:
                remaining_budget = MAX_TREE_ENTRIES - entry_count
                entries = list(islice(iterator, remaining_budget + 1))
        except OSError as exc:
            label = "." if relative_directory is None else relative_directory.as_posix()
            _error(errors, "PACK_SCAN", f"cannot inspect {label}: {exc}")
            complete = False
            return

        if len(entries) > remaining_budget:
            _error(
                errors,
                "TREE_ENTRY_LIMIT",
                f"evidence tree exceeds {MAX_TREE_ENTRIES} entries",
            )
            complete = False
            return
        entries.sort(key=lambda entry: entry.name)

        for entry in entries:
            entry_count += 1
            if entry_count > MAX_TREE_ENTRIES:
                _error(
                    errors,
                    "TREE_ENTRY_LIMIT",
                    f"evidence tree exceeds {MAX_TREE_ENTRIES} entries",
                )
                complete = False
                break
            relative = (
                PurePosixPath(entry.name)
                if relative_directory is None
                else relative_directory / entry.name
            )
            label = relative.as_posix()
            entry_depth = depth + 1
            if entry_depth > MAX_TREE_DEPTH:
                _error(
                    errors,
                    "TREE_DEPTH_LIMIT",
                    f"evidence tree entry exceeds depth {MAX_TREE_DEPTH}: {label}",
                )
                complete = False
                continue
            try:
                before = os.stat(
                    entry.name, dir_fd=directory_fd, follow_symlinks=False
                )
                if stat.S_ISLNK(before.st_mode):
                    _error(errors, "SYMLINK", f"symlink is forbidden: {label}")
                elif stat.S_ISDIR(before.st_mode):
                    directories.add(label)
                    signatures[label] = _stat_identity(before)
                    flags = (
                        os.O_RDONLY
                        | getattr(os, "O_DIRECTORY", 0)
                        | getattr(os, "O_NOFOLLOW", 0)
                    )
                    child_fd = os.open(entry.name, flags, dir_fd=directory_fd)
                    try:
                        if _stat_identity(os.fstat(child_fd)) != _stat_identity(before):
                            _error(
                                errors,
                                "TREE_MUTATED",
                                f"directory changed while opening: {label}",
                            )
                            complete = False
                        else:
                            visit(child_fd, relative, entry_depth)
                    finally:
                        os.close(child_fd)
                    after = os.stat(
                        entry.name, dir_fd=directory_fd, follow_symlinks=False
                    )
                    if _stat_identity(after) != _stat_identity(before):
                        _error(
                            errors,
                            "TREE_MUTATED",
                            f"directory changed during inventory: {label}",
                        )
                        complete = False
                elif stat.S_ISREG(before.st_mode):
                    files.add(label)
                    signatures[label] = _stat_identity(before)
                else:
                    _error(errors, "UNSUPPORTED_ENTRY", f"not a regular file: {label}")
            except OSError as exc:
                _error(errors, "PACK_SCAN", f"cannot inspect {label}: {exc}")
                complete = False

        after_directory = os.fstat(directory_fd)
        if _stat_identity(after_directory) != _stat_identity(before_directory):
            label = "." if relative_directory is None else relative_directory.as_posix()
            _error(errors, "TREE_MUTATED", f"directory changed during inventory: {label}")
            complete = False

    visit(root_fd, None, 0)
    return files, directories, signatures, complete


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
            "source locator must use opaque identifier syntax",
        )
    if not _is_nonempty_string(source.get("acquisition_method")):
        _error(
            errors,
            "SOURCE_ACQUISITION_METHOD",
            "source acquisition_method must be nonempty",
        )
    tools = source.get("tools")
    if not isinstance(tools, dict) or not all(
        _is_nonempty_string(key) and _is_nonempty_string(item)
        for key, item in tools.items()
    ):
        _error(errors, "SOURCE_TOOLS", "source tools must map strings to strings")


def _validate_declared_file(
    root_fd: int,
    relative_path: PurePosixPath,
    record: dict[str, object],
    errors: list[str],
    cache: dict[_StatSignature, _FileSnapshot],
    path_cache: dict[str, _FileSnapshot | None],
    code_prefix: str,
    subject: str,
) -> _FileSnapshot | None:
    label = relative_path.as_posix()
    if label in path_cache:
        snapshot = path_cache[label]
    else:
        snapshot = _read_declared_snapshot(
            root_fd, relative_path, errors, cache, code_prefix, subject
        )
        path_cache[label] = snapshot
    if snapshot is None:
        return None
    if _is_int(record.get("bytes")) and record["bytes"] != snapshot.byte_count:
        _error(errors, f"{code_prefix}_BYTES", f"{subject} byte count does not match disk")
    expected_sha = record.get("sha256")
    if (
        isinstance(expected_sha, str)
        and _SHA256_PATTERN.fullmatch(expected_sha)
        and expected_sha != snapshot.sha256
    ):
        _error(errors, f"{code_prefix}_HASH", f"{subject} SHA-256 does not match disk")
    return snapshot


def _declared_resources_within_budget(
    manifest: dict[str, object], errors: list[str]
) -> bool:
    frames = manifest.get("frames")
    if isinstance(frames, list) and len(frames) > MAX_FRAMES:
        _error(errors, "FRAME_LIMIT", f"frames exceeds {MAX_FRAMES} entries")
        return False

    declared_sizes: dict[str, int] = {}
    records: list[tuple[object, str]] = []
    if isinstance(frames, list):
        records.extend((frame, "frames") for frame in frames)
    transcript = manifest.get("transcript")
    if transcript is not None:
        records.append((transcript, "transcript"))
    for record, category in records:
        if not isinstance(record, dict):
            continue
        relative_path = _safe_evidence_path(record.get("file"), category)
        byte_count = record.get("bytes")
        if relative_path is None or not _is_int(byte_count) or byte_count < 0:
            continue
        label = relative_path.as_posix()
        declared_sizes[label] = max(byte_count, declared_sizes.get(label, 0))
    if sum(declared_sizes.values()) > MAX_DECLARED_TOTAL_BYTES:
        _error(
            errors,
            "DECLARED_BYTES_LIMIT",
            f"declared files exceed {MAX_DECLARED_TOTAL_BYTES} bytes",
        )
        return False
    return True


def _validate_frames(
    value: object,
    root_fd: int,
    errors: list[str],
    cache: dict[_StatSignature, _FileSnapshot],
    path_cache: dict[str, _FileSnapshot | None],
    check_files: bool,
) -> tuple[int, set[str]]:
    if not isinstance(value, list):
        _error(errors, "FRAMES_TYPE", "frames must be a list")
        return 0, set()
    frame_count = len(value)
    if not value:
        _error(errors, "FRAMES_EMPTY", "frames must contain at least one frame")
    if frame_count > MAX_FRAMES:
        return frame_count, set()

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
        if not _is_int(width) or not 1 <= width <= MAX_PNG_DIMENSION:
            _error(errors, "FRAME_WIDTH", f"frame {index} width is invalid")
        height = frame.get("height")
        if not _is_int(height) or not 1 <= height <= MAX_PNG_DIMENSION:
            _error(errors, "FRAME_HEIGHT", f"frame {index} height is invalid")
        byte_count = frame.get("bytes")
        if not _is_int(byte_count) or byte_count < 0:
            _error(errors, "FRAME_BYTES", f"frame {index} bytes is invalid")
        digest = frame.get("sha256")
        if not isinstance(digest, str) or _SHA256_PATTERN.fullmatch(digest) is None:
            _error(errors, "FRAME_SHA256", f"frame {index} sha256 is invalid")

        if relative_path is not None and check_files:
            snapshot = _validate_declared_file(
                root_fd,
                relative_path,
                frame,
                errors,
                cache,
                path_cache,
                "FRAME",
                f"frame {index}",
            )
            expected = (frame.get("width"), frame.get("height"))
            if (
                snapshot is not None
                and snapshot.png_dimensions is not None
                and all(_is_int(item) for item in expected)
                and snapshot.png_dimensions != expected
            ):
                _error(
                    errors,
                    "FRAME_DIMENSIONS",
                    f"frame {index} dimensions do not match disk",
                )

    return frame_count, declared


def _validate_transcript(
    value: object,
    root_fd: int,
    errors: list[str],
    cache: dict[_StatSignature, _FileSnapshot],
    path_cache: dict[str, _FileSnapshot | None],
    check_files: bool,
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
    if check_files:
        _validate_declared_file(
            root_fd,
            relative_path,
            transcript,
            errors,
            cache,
            path_cache,
            "TRANSCRIPT",
            "transcript",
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
    manifest: object, root_fd: int, errors: list[str]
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
    check_files = _declared_resources_within_budget(manifest, errors)
    cache: dict[_StatSignature, _FileSnapshot] = {}
    path_cache: dict[str, _FileSnapshot | None] = {}
    frame_count, frame_files = _validate_frames(
        manifest.get("frames"), root_fd, errors, cache, path_cache, check_files
    )
    transcript_files = _validate_transcript(
        manifest.get("transcript"),
        root_fd,
        errors,
        cache,
        path_cache,
        check_files,
    )
    _validate_verification(manifest.get("verification"), errors)

    declared_files = {"manifest.json", *frame_files, *transcript_files}
    allowed_directories = {"frames"}
    if transcript_files:
        allowed_directories.add("transcript")
    return frame_count, declared_files, allowed_directories


def _verify_pack_fd(
    root_fd: int,
    published: _PublishedManifest | None = None,
) -> VerificationReport:
    errors: list[str] = []
    manifest_digest: str | None = None
    frame_count = 0

    try:
        root_identity = _stat_identity(os.fstat(root_fd))
        files, directories, tree_signatures, tree_complete = _scan_tree(
            root_fd, errors
        )
        if not tree_complete:
            return VerificationReport(False, tuple(errors), 0, None)

        manifest_read = _read_manifest_bytes(root_fd, errors)
        if manifest_read is None:
            return VerificationReport(False, tuple(errors), 0, None)
        payload, manifest_digest, manifest_identity = manifest_read
        if published is not None:
            if manifest_identity != published.identity:
                _error(
                    errors,
                    "PUBLISHED_MANIFEST_IDENTITY",
                    "verified manifest is not the published manifest inode",
                )
            if manifest_digest != published.sha256:
                _error(
                    errors,
                    "PUBLISHED_MANIFEST_SHA256",
                    "verified manifest bytes differ from canonical published bytes",
                )
        manifest, parsed = _parse_manifest(payload, errors)
        if not parsed:
            declared_files = {"manifest.json"}
            allowed_directories: set[str] = set()
        else:
            frame_count, declared_files, allowed_directories = _validate_manifest(
                manifest, root_fd, errors
            )

        (
            final_files,
            final_directories,
            final_tree_signatures,
            final_tree_complete,
        ) = _scan_tree(root_fd, errors)
        if final_tree_signatures != tree_signatures:
            _error(
                errors,
                "TREE_MUTATED",
                "evidence tree changed after initial inventory",
            )
        if not final_tree_complete:
            return VerificationReport(
                False, tuple(errors), frame_count, manifest_digest
            )
        files = final_files
        directories = final_directories

        for extra_file in sorted(files - declared_files):
            _error(errors, "UNDECLARED_FILE", f"undeclared regular file: {extra_file}")
        for extra_directory in sorted(directories - allowed_directories):
            _error(
                errors,
                "UNDECLARED_DIRECTORY",
                f"undeclared directory: {extra_directory}",
            )
        if _stat_identity(os.fstat(root_fd)) != root_identity:
            _error(errors, "TREE_MUTATED", "pack root changed during verification")
    except Exception as exc:  # Verification is deliberately fail-closed and non-throwing.
        _error(errors, "VERIFICATION_INTERNAL", f"verification could not complete: {exc}")

    return VerificationReport(not errors, tuple(errors), frame_count, manifest_digest)


def verify_pack(pack_root: Path) -> VerificationReport:
    """Verify a v1 evidence pack without raising for malformed input."""
    root = Path(pack_root)
    errors: list[str] = []
    if root.is_symlink():
        _error(errors, "PACK_ROOT_SYMLINK", "pack root must not be a symlink")
        return VerificationReport(False, tuple(errors), 0, None)
    if not root.exists() or not root.is_dir():
        _error(errors, "PACK_ROOT", "pack root is missing or is not a directory")
        return VerificationReport(False, tuple(errors), 0, None)
    try:
        root_fd = _open_pack_root(root)
    except ValueError as exc:
        _error(errors, "PACK_ROOT", str(exc))
        return VerificationReport(False, tuple(errors), 0, None)
    try:
        return _verify_pack_fd(root_fd)
    finally:
        os.close(root_fd)
