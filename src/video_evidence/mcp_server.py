"""Optional MCP v2 stdio adapter for the video evidence core."""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import unicodedata
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

from . import __version__
from .acquire import doctor as core_doctor
from .acquire import pack_local as core_pack_local
from .acquire import pack_url as core_pack_url
from .errors import CliInputError, classify_exception, exception_marker
from .handoff import generate_handoff as core_generate_handoff
from .manifest import (
    MAX_FRAMES,
    SOURCE_LOCATOR_MAX_CHARS,
    SOURCE_LOCATOR_PATTERN,
    validate_source_locator,
    verify_pack as core_verify_pack,
)
from .pack import FrameInput, import_frames as core_import_frames


try:
    from mcp.server import MCPServer
    from mcp.types import CallToolResult, TextContent, Tool
except ModuleNotFoundError as error:
    if error.name not in {"mcp", "mcp.server"}:
        raise
    MCPServer = None  # type: ignore[assignment,misc]
    CallToolResult = None  # type: ignore[assignment,misc]
    TextContent = None  # type: ignore[assignment,misc]
    Tool = None  # type: ignore[assignment,misc]


_MAX_PATH_CHARS = 4_096
_MAX_TEXT_CHARS = 4_096
_MAX_TOOL_ENTRIES = 128
_PACK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T"
    r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
_MISSING_SDK_LINE = "DEPENDENCY_MISSING: install video-evidence-kit[mcp]\n"
_CallableT = TypeVar("_CallableT", bound=Callable[..., object])
_ResultT = TypeVar("_ResultT")

_PATH_SCHEMA = {"type": "string", "minLength": 1, "maxLength": _MAX_PATH_CHARS}
_TEXT_SCHEMA = {"type": "string", "minLength": 1, "maxLength": _MAX_TEXT_CHARS}
_SOURCE_LOCATOR_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "maxLength": SOURCE_LOCATOR_MAX_CHARS,
    "pattern": SOURCE_LOCATOR_PATTERN,
}
_TIMESTAMPS_SCHEMA = {
    "type": "array",
    "items": {"type": "integer", "minimum": 0},
    "minItems": 1,
    "maxItems": MAX_FRAMES,
    "uniqueItems": True,
}
_FRAME_SCHEMA = {
    "type": "object",
    "properties": {
        "path": _PATH_SCHEMA,
        "timestamp_ms": {"type": "integer", "minimum": 0},
    },
    "required": ["path", "timestamp_ms"],
    "additionalProperties": False,
}
_REQUESTED_INTERVAL_SCHEMA = {
    "type": "object",
    "properties": {
        "start_ms": {"type": "integer", "minimum": 0},
        "end_ms": {"type": "integer", "minimum": 0},
    },
    "required": ["start_ms", "end_ms"],
    "additionalProperties": False,
}
_TOOLS_SCHEMA = {
    "type": "object",
    "propertyNames": {
        "type": "string",
        "minLength": 1,
        "maxLength": _MAX_TEXT_CHARS,
    },
    "additionalProperties": {
        "type": "string",
        "minLength": 1,
        "maxLength": _MAX_TEXT_CHARS,
    },
    "maxProperties": _MAX_TOOL_ENTRIES,
}
_TOOL_INPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "video_evidence_doctor": {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    },
    "video_evidence_pack_local": {
        "type": "object",
        "properties": {
            "video_path": _PATH_SCHEMA,
            "output_dir": _PATH_SCHEMA,
            "timestamps": _TIMESTAMPS_SCHEMA,
        },
        "required": ["video_path", "output_dir", "timestamps"],
        "additionalProperties": False,
    },
    "video_evidence_import_frames": {
        "type": "object",
        "properties": {
            "frames": {
                "type": "array",
                "items": _FRAME_SCHEMA,
                "minItems": 1,
                "maxItems": MAX_FRAMES,
            },
            "output_dir": _PATH_SCHEMA,
            "pack_id": _TEXT_SCHEMA,
            "source_locator": _SOURCE_LOCATOR_SCHEMA,
            "created_at": {
                "anyOf": [_TEXT_SCHEMA, {"type": "null"}],
                "default": None,
            },
            "acquisition_method": {
                **_TEXT_SCHEMA,
                "default": "video-evidence import-frames",
            },
            "tools": {
                "anyOf": [_TOOLS_SCHEMA, {"type": "null"}],
                "default": None,
            },
            "requested_interval": {
                "anyOf": [_REQUESTED_INTERVAL_SCHEMA, {"type": "null"}],
                "default": None,
            },
        },
        "required": ["frames", "output_dir", "pack_id", "source_locator"],
        "additionalProperties": False,
    },
    "video_evidence_verify": {
        "type": "object",
        "properties": {"pack_root": _PATH_SCHEMA},
        "required": ["pack_root"],
        "additionalProperties": False,
    },
    "video_evidence_generate_handoff": {
        "type": "object",
        "properties": {
            "pack_root": _PATH_SCHEMA,
            "output_path": _PATH_SCHEMA,
            "agent_name": {
                "anyOf": [
                    {"type": "string", "minLength": 1, "maxLength": 80},
                    {"type": "null"},
                ],
                "default": None,
            },
        },
        "required": ["pack_root", "output_path"],
        "additionalProperties": False,
    },
    "video_evidence_pack_url": {
        "type": "object",
        "properties": {
            "url": _TEXT_SCHEMA,
            "output_dir": _PATH_SCHEMA,
            "timestamps": _TIMESTAMPS_SCHEMA,
            "keep_source": {"type": "boolean", "default": False},
        },
        "required": ["url", "output_dir", "timestamps"],
        "additionalProperties": False,
    },
}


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


def _call_core(
    operation: Callable[..., _ResultT],
    *args: object,
    **kwargs: object,
) -> _ResultT:
    """Translate only trusted core INVALID_INPUT markers for the MCP adapter."""
    try:
        return operation(*args, **kwargs)
    except ValueError as error:
        if exception_marker(error) == "INVALID_INPUT":
            raise CliInputError("invalid input") from None
        raise


def _native_call_result(
    envelope: dict[str, object],
    *,
    is_error: bool,
) -> Any:
    if CallToolResult is None or TextContent is None:
        raise RuntimeError("MCP SDK is unavailable")
    payload = json.dumps(
        envelope,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return CallToolResult(
        content=[TextContent(type="text", text=payload)],
        structuredContent=envelope,
        isError=is_error,
    )


def _native_failure(tool: str, code: str) -> Any:
    if code == "NETWORK_DISABLED":
        error = ValueError("NETWORK_DISABLED: network access is disabled")
    elif code == "INVALID_INPUT":
        error = CliInputError("invalid input")
    else:
        error = RuntimeError("internal error")
    return _native_call_result(_failure(tool, error), is_error=True)


def _apply_native_error_semantics(result: Any) -> Any:
    if CallToolResult is None or not isinstance(result, CallToolResult):
        return result
    envelope = result.structured_content
    if isinstance(envelope, dict) and envelope.get("ok") is False:
        return _native_call_result(envelope, is_error=True)
    return result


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
    try:
        return validate_source_locator(text)
    except ValueError:
        _invalid("source_locator must use opaque identifier syntax")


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


def _raw_object(
    value: object,
    *,
    allowed: set[str],
    required: set[str],
) -> dict[str, object]:
    if type(value) is not dict:
        _invalid("invalid input")
    arguments = value
    if any(type(key) is not str for key in arguments):
        _invalid("invalid input")
    keys = set(arguments)
    if keys - allowed or required - keys:
        _invalid("invalid input")
    return arguments


def _raw_text(value: object, label: str) -> str:
    if type(value) is not str:
        _invalid("invalid input")
    return _bounded_text(value, label)


def _raw_timestamps(value: object) -> tuple[int, ...]:
    if type(value) is not list or any(type(item) is not int for item in value):
        _invalid("invalid input")
    return _validate_timestamps(value)


def _raw_frames(value: object) -> tuple[int, ...]:
    if type(value) is not list or not value or len(value) > MAX_FRAMES:
        _invalid("invalid input")
    timestamps: list[int] = []
    for item in value:
        frame = _raw_object(
            item,
            allowed={"path", "timestamp_ms"},
            required={"path", "timestamp_ms"},
        )
        _raw_text(frame["path"], "frame path")
        timestamp = frame["timestamp_ms"]
        if type(timestamp) is not int:
            _invalid("invalid input")
        timestamps.append(timestamp)
    return _raw_timestamps(timestamps)


def _raw_tools(value: object) -> None:
    if value is None:
        return
    if type(value) is not dict or any(
        type(name) is not str or type(version) is not str
        for name, version in value.items()
    ):
        _invalid("invalid input")
    _parse_tools(value)


def _raw_interval(value: object, timestamps: tuple[int, ...]) -> None:
    if value is None:
        return
    interval = _raw_object(
        value,
        allowed={"start_ms", "end_ms"},
        required={"start_ms", "end_ms"},
    )
    if type(interval["start_ms"]) is not int or type(interval["end_ms"]) is not int:
        _invalid("invalid input")
    _parse_requested_interval(interval, timestamps)


def _validate_raw_doctor(value: object) -> None:
    _raw_object(value, allowed=set(), required=set())


def _validate_raw_pack_local(value: object) -> None:
    arguments = _raw_object(
        value,
        allowed={"video_path", "output_dir", "timestamps"},
        required={"video_path", "output_dir", "timestamps"},
    )
    _raw_text(arguments["video_path"], "video_path")
    _raw_text(arguments["output_dir"], "output_dir")
    _raw_timestamps(arguments["timestamps"])


def _validate_raw_import_frames(value: object) -> None:
    allowed = {
        "frames",
        "output_dir",
        "pack_id",
        "source_locator",
        "created_at",
        "acquisition_method",
        "tools",
        "requested_interval",
    }
    arguments = _raw_object(
        value,
        allowed=allowed,
        required={"frames", "output_dir", "pack_id", "source_locator"},
    )
    timestamps = _raw_frames(arguments["frames"])
    _raw_text(arguments["output_dir"], "output_dir")
    _parse_pack_id(_raw_text(arguments["pack_id"], "pack_id"))
    _parse_source_locator(
        _raw_text(arguments["source_locator"], "source_locator")
    )
    if "created_at" in arguments:
        created_at = arguments["created_at"]
        if created_at is not None and type(created_at) is not str:
            _invalid("invalid input")
        _parse_created_at(created_at)
    if "acquisition_method" in arguments:
        _raw_text(arguments["acquisition_method"], "acquisition_method")
    if "tools" in arguments:
        _raw_tools(arguments["tools"])
    if "requested_interval" in arguments:
        _raw_interval(arguments["requested_interval"], timestamps)


def _validate_raw_verify(value: object) -> None:
    arguments = _raw_object(
        value,
        allowed={"pack_root"},
        required={"pack_root"},
    )
    _raw_text(arguments["pack_root"], "pack_root")


def _validate_raw_handoff(value: object) -> None:
    arguments = _raw_object(
        value,
        allowed={"pack_root", "output_path", "agent_name"},
        required={"pack_root", "output_path"},
    )
    _raw_text(arguments["pack_root"], "pack_root")
    _raw_text(arguments["output_path"], "output_path")
    if "agent_name" in arguments:
        agent_name = arguments["agent_name"]
        if agent_name is not None and type(agent_name) is not str:
            _invalid("invalid input")
        _parse_agent_name(agent_name)


def _validate_raw_pack_url(value: object) -> None:
    arguments = _raw_object(
        value,
        allowed={"url", "output_dir", "timestamps", "keep_source"},
        required={"url", "output_dir", "timestamps"},
    )
    _raw_text(arguments["url"], "url")
    _raw_text(arguments["output_dir"], "output_dir")
    _raw_timestamps(arguments["timestamps"])
    if "keep_source" in arguments and type(arguments["keep_source"]) is not bool:
        _invalid("invalid input")


_RAW_VALIDATORS: dict[str, Callable[[object], None]] = {
    "video_evidence_doctor": _validate_raw_doctor,
    "video_evidence_pack_local": _validate_raw_pack_local,
    "video_evidence_import_frames": _validate_raw_import_frames,
    "video_evidence_verify": _validate_raw_verify,
    "video_evidence_generate_handoff": _validate_raw_handoff,
    "video_evidence_pack_url": _validate_raw_pack_url,
}


if MCPServer is not None:

    class SafeMCPServer(MCPServer):
        """MCPServer with a strict, privacy-safe raw argument boundary."""

        async def list_tools(self) -> list[Any]:
            registered = await super().list_tools()
            public_tools: list[Any] = []
            for item in registered:
                schema = _TOOL_INPUT_SCHEMAS.get(item.name)
                if schema is None:
                    public_tools.append(item)
                    continue
                assert Tool is not None
                public_tools.append(
                    Tool(
                        name=item.name,
                        title=item.title,
                        description=item.description,
                        inputSchema=copy.deepcopy(schema),
                        execution=item.execution,
                        outputSchema=item.output_schema,
                        icons=item.icons,
                        annotations=item.annotations,
                        _meta=item.meta,
                    )
                )
            return public_tools

        async def call_tool(
            self,
            name: str,
            arguments: object,
            context: object | None = None,
        ) -> Any:
            if (
                name == "video_evidence_pack_url"
                and os.environ.get("VIDEO_EVIDENCE_ALLOW_NETWORK") != "1"
            ):
                return _native_failure(name, "NETWORK_DISABLED")

            validator = _RAW_VALIDATORS.get(name)
            if validator is None:
                try:
                    return await super().call_tool(name, arguments, context)
                except Exception:
                    raise RuntimeError("unknown tool") from None
            try:
                validator(arguments)
            except Exception:
                return _native_failure(name, "INVALID_INPUT")

            try:
                result = await super().call_tool(name, arguments, context)
            except Exception:
                return _native_failure(name, "INTERNAL_ERROR")
            return _apply_native_error_semantics(result)


    server = SafeMCPServer(
        "video-evidence",
        description="Create and verify sealed video evidence packs.",
        version=__version__,
    )


def _register(name: str) -> Callable[[_CallableT], _CallableT]:
    if MCPServer is None:
        return lambda function: function
    return server.tool(name=name)


@_register("video_evidence_doctor")
def video_evidence_doctor() -> dict[str, object]:
    """Report local video acquisition dependencies."""
    tool = "video_evidence_doctor"
    try:
        return _success(tool, _call_core(core_doctor))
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
        result = _call_core(core_pack_local, video, output, requested)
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
        result = _call_core(core_import_frames, parsed_frames, output, metadata)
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
        report = _call_core(core_verify_pack, pack)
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
        result = _call_core(
            core_generate_handoff,
            pack,
            output,
            _parse_agent_name(agent_name),
        )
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
        result = _call_core(
            core_pack_url,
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
