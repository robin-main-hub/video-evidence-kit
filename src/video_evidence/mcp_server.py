"""Optional MCP v2 stdio adapter for the video evidence core."""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import TypeVar

from . import __version__
from .acquire import doctor as core_doctor
from .acquire import pack_local as core_pack_local
from .acquire import pack_url as core_pack_url
from .errors import CliInputError, classify_exception
from .handoff import generate_handoff as core_generate_handoff
from .manifest import MAX_FRAMES, verify_pack as core_verify_pack
from .pack import FrameInput, import_frames as core_import_frames


try:
    from mcp.server import MCPServer
except ModuleNotFoundError as error:
    if error.name not in {"mcp", "mcp.server"}:
        raise
    MCPServer = None  # type: ignore[assignment,misc]


_MAX_PATH_CHARS = 4_096
_MAX_TEXT_CHARS = 4_096
_MAX_TOOL_ENTRIES = 128
_PACK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T"
    r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")
_MISSING_SDK_LINE = "DEPENDENCY_MISSING: install video-evidence-kit[mcp]\n"
_CallableT = TypeVar("_CallableT", bound=Callable[..., object])


if MCPServer is not None:
    server = MCPServer(
        "video-evidence",
        description="Create and verify sealed video evidence packs.",
        version=__version__,
    )


def _register(name: str) -> Callable[[_CallableT], _CallableT]:
    if MCPServer is None:
        return lambda function: function
    return server.tool(name=name)


def _success(tool: str, result: object) -> dict[str, object]:
    return {"ok": True, "tool": tool, "result": result}


def _failure(
    tool: str,
    error: BaseException,
    *,
    sensitive_values: Sequence[object] = (),
) -> dict[str, object]:
    classified = classify_exception(error, sensitive_values=sensitive_values)
    return {
        "ok": False,
        "tool": tool,
        "error": {
            "code": classified.code,
            "message": classified.message,
        },
    }


def _invalid(message: str) -> None:
    raise CliInputError(message)


def _has_disallowed_control(value: str) -> bool:
    return any(
        unicodedata.category(character) in {"Cc", "Cf", "Cs"}
        for character in value
    )


def _normalize_path(value: object, label: str) -> Path:
    """Lexically normalize one literal path without user expansion or I/O."""
    if (
        not isinstance(value, str)
        or not value
        or not value.strip()
        or len(value) > _MAX_PATH_CHARS
        or _has_disallowed_control(value)
    ):
        _invalid(f"{label} must be a bounded literal path without controls")
    try:
        normalized = os.path.abspath(value)
    except (OSError, TypeError, ValueError):
        _invalid(f"{label} must be a valid literal path")
    if len(normalized) > _MAX_PATH_CHARS or _has_disallowed_control(normalized):
        _invalid(f"{label} is too long after absolute normalization")
    return Path(normalized)


def _core_path_result(value: object) -> dict[str, str]:
    try:
        raw = os.fspath(value)
    except TypeError:
        raise RuntimeError("core returned a non-path result") from None
    if not isinstance(raw, str) or not raw or _has_disallowed_control(raw):
        raise RuntimeError("core returned an invalid path result")
    normalized = os.path.abspath(raw)
    if len(normalized) > _MAX_PATH_CHARS:
        raise RuntimeError("core returned an excessive path result")
    return {"output": normalized}


def _bounded_text(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > _MAX_TEXT_CHARS
        or _has_disallowed_control(value)
    ):
        _invalid(f"{label} must be bounded nonempty text without controls")
    return value


def _parse_pack_id(value: object) -> str:
    text = _bounded_text(value, "pack_id")
    if _PACK_ID.fullmatch(text) is None:
        _invalid("pack_id must be a safe identifier")
    return text


def _parse_source_locator(value: object) -> str:
    text = _bounded_text(value, "source_locator")
    if (
        text.casefold().startswith("file:")
        or text.startswith(("/", "\\"))
        or PureWindowsPath(text).is_absolute()
        or _WINDOWS_ABSOLUTE.match(text) is not None
    ):
        _invalid("source_locator must be opaque and non-absolute")
    return text


def _current_utc_rfc3339() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _parse_created_at(value: object | None) -> str:
    if value is None:
        return _current_utc_rfc3339()
    text = _bounded_text(value, "created_at")
    if _RFC3339.fullmatch(text) is None:
        _invalid("created_at must be RFC3339 with a timezone")
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        _invalid("created_at must be valid RFC3339")
    if parsed.utcoffset() is None:
        _invalid("created_at must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_agent_name(value: object | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _invalid("agent_name must be a string")
    normalized = unicodedata.normalize("NFC", value)
    if (
        not value
        or value != value.strip()
        or len(value) > 80
        or len(normalized) > 80
        or any(
            unicodedata.category(character).startswith("C")
            or (character.isspace() and character != " ")
            for character in normalized
        )
    ):
        _invalid("agent_name is invalid")
    return normalized


def _validate_timestamps(value: object) -> tuple[int, ...]:
    if not isinstance(value, list) or not value or len(value) > MAX_FRAMES:
        _invalid("timestamps must be a bounded nonempty list")
    timestamps: list[int] = []
    previous: int | None = None
    for timestamp in value:
        if (
            not isinstance(timestamp, int)
            or isinstance(timestamp, bool)
            or timestamp < 0
            or (previous is not None and timestamp <= previous)
        ):
            _invalid(
                "timestamps must be nonnegative integers in strictly increasing order"
            )
        timestamps.append(timestamp)
        previous = timestamp
    return tuple(timestamps)


def _parse_frames(value: object) -> tuple[FrameInput, ...]:
    if not isinstance(value, list) or not value or len(value) > MAX_FRAMES:
        _invalid("frames must be a bounded nonempty list")

    paths: list[str] = []
    raw_timestamps: list[int] = []
    for frame in value:
        if not isinstance(frame, dict) or set(frame) != {"path", "timestamp_ms"}:
            _invalid("each frame must contain exactly path and timestamp_ms")
        path = frame["path"]
        timestamp = frame["timestamp_ms"]
        if not isinstance(path, str):
            _invalid("each frame path must be a string")
        if not isinstance(timestamp, int) or isinstance(timestamp, bool):
            _invalid("each frame timestamp_ms must be an integer")
        paths.append(path)
        raw_timestamps.append(timestamp)

    timestamps = _validate_timestamps(raw_timestamps)
    return tuple(
        FrameInput(_normalize_path(path, "frame path"), timestamp)
        for path, timestamp in zip(paths, timestamps, strict=True)
    )


def _parse_tools(value: object | None) -> dict[str, str]:
    if value is None:
        return {"video-evidence": __version__}
    if not isinstance(value, dict) or len(value) > _MAX_TOOL_ENTRIES:
        _invalid("tools must be a bounded object mapping names to versions")

    parsed: dict[str, str] = {}
    for raw_name, raw_version in value.items():
        name = _bounded_text(raw_name, "tool name")
        version = _bounded_text(raw_version, "tool version")
        if unicodedata.normalize("NFC", name).casefold() == "video-evidence":
            _invalid("the video-evidence tool version is authoritative")
        parsed[name] = version
    parsed["video-evidence"] = __version__
    return parsed


def _parse_requested_interval(
    value: object | None,
    timestamps: tuple[int, ...],
) -> dict[str, int]:
    if value is None:
        return {"start_ms": timestamps[0], "end_ms": timestamps[-1]}
    if not isinstance(value, dict) or set(value) != {"start_ms", "end_ms"}:
        _invalid("requested_interval must contain exactly start_ms and end_ms")
    start_ms = value["start_ms"]
    end_ms = value["end_ms"]
    if (
        not isinstance(start_ms, int)
        or isinstance(start_ms, bool)
        or not isinstance(end_ms, int)
        or isinstance(end_ms, bool)
        or start_ms < 0
        or end_ms < start_ms
    ):
        _invalid("requested_interval values are invalid")
    return {"start_ms": start_ms, "end_ms": end_ms}


@_register("video_evidence_doctor")
def video_evidence_doctor() -> dict[str, object]:
    """Report local video acquisition dependencies."""
    tool = "video_evidence_doctor"
    try:
        return _success(tool, core_doctor())
    except Exception as error:
        return _failure(tool, error)


@_register("video_evidence_pack_local")
def video_evidence_pack_local(
    video_path: str,
    output_dir: str,
    timestamps: list[int],
) -> dict[str, object]:
    """Extract selected frames from a local video into a sealed pack."""
    tool = "video_evidence_pack_local"
    sensitive = (video_path, output_dir)
    try:
        video = _normalize_path(video_path, "video_path")
        output = _normalize_path(output_dir, "output_dir")
        requested = _validate_timestamps(timestamps)
        result = core_pack_local(video, output, requested)
        return _success(tool, _core_path_result(result))
    except Exception as error:
        return _failure(tool, error, sensitive_values=sensitive)


@_register("video_evidence_import_frames")
def video_evidence_import_frames(
    frames: list[dict[str, object]],
    output_dir: str,
    pack_id: str,
    source_locator: str,
    created_at: str | None = None,
    acquisition_method: str = "video-evidence import-frames",
    tools: dict[str, str] | None = None,
    requested_interval: dict[str, int] | None = None,
) -> dict[str, object]:
    """Import ordered PNG frames into a sealed evidence pack."""
    tool = "video_evidence_import_frames"
    frame_paths = tuple(
        frame.get("path")
        for frame in frames
        if isinstance(frame, dict) and "path" in frame
    ) if isinstance(frames, list) else ()
    sensitive = (
        *frame_paths,
        output_dir,
        pack_id,
        source_locator,
        created_at,
        acquisition_method,
        tools,
    )
    try:
        parsed_frames = _parse_frames(frames)
        timestamps = tuple(frame.timestamp_ms for frame in parsed_frames)
        output = _normalize_path(output_dir, "output_dir")
        metadata = {
            "pack_id": _parse_pack_id(pack_id),
            "created_at": _parse_created_at(created_at),
            "source": {
                "type": "existing_frames",
                "locator": _parse_source_locator(source_locator),
                "acquisition_method": _bounded_text(
                    acquisition_method, "acquisition_method"
                ),
                "tools": _parse_tools(tools),
            },
            "requested_interval": _parse_requested_interval(
                requested_interval, timestamps
            ),
        }
        result = core_import_frames(parsed_frames, output, metadata)
        return _success(tool, _core_path_result(result))
    except Exception as error:
        return _failure(tool, error, sensitive_values=sensitive)


@_register("video_evidence_verify")
def video_evidence_verify(pack_root: str) -> dict[str, object]:
    """Verify a sealed evidence pack."""
    tool = "video_evidence_verify"
    sensitive = (pack_root,)
    try:
        pack = _normalize_path(pack_root, "pack_root")
        report = core_verify_pack(pack)
        if report.ok is not True or report.manifest_sha256 is None:
            raise ValueError("VERIFICATION_FAILED: evidence pack verification failed")
        return _success(
            tool,
            {
                "frame_count": report.frame_count,
                "manifest_sha256": report.manifest_sha256,
            },
        )
    except Exception as error:
        return _failure(tool, error, sensitive_values=sensitive)


@_register("video_evidence_generate_handoff")
def video_evidence_generate_handoff(
    pack_root: str,
    output_path: str,
    agent_name: str | None = None,
) -> dict[str, object]:
    """Generate a deterministic agent handoff for a verified pack."""
    tool = "video_evidence_generate_handoff"
    sensitive = (pack_root, output_path, agent_name)
    try:
        pack = _normalize_path(pack_root, "pack_root")
        output = _normalize_path(output_path, "output_path")
        result = core_generate_handoff(pack, output, _parse_agent_name(agent_name))
        return _success(tool, _core_path_result(result))
    except Exception as error:
        return _failure(tool, error, sensitive_values=sensitive)


@_register("video_evidence_pack_url")
def video_evidence_pack_url(
    url: str,
    output_dir: str,
    timestamps: list[int],
    keep_source: bool = False,
) -> dict[str, object]:
    """Acquire an authorized URL and create a sealed evidence pack."""
    tool = "video_evidence_pack_url"
    sensitive = (url, output_dir)
    if os.environ.get("VIDEO_EVIDENCE_ALLOW_NETWORK") != "1":
        return _failure(
            tool,
            ValueError("NETWORK_DISABLED: network access is disabled"),
            sensitive_values=sensitive,
        )
    try:
        output = _normalize_path(output_dir, "output_dir")
        requested = _validate_timestamps(timestamps)
        if not isinstance(keep_source, bool):
            _invalid("keep_source must be a bool")
        result = core_pack_url(
            url,
            output,
            requested,
            allow_network=True,
            keep_source=keep_source,
        )
        return _success(tool, _core_path_result(result))
    except Exception as error:
        return _failure(tool, error, sensitive_values=sensitive)


def main() -> int:
    """Run the optional MCP server over direct stdio."""
    if MCPServer is None:
        sys.stderr.write(_MISSING_SDK_LINE)
        return 4
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
