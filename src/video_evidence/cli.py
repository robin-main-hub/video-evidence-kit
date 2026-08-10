"""Dependency-light command-line interface for video evidence packs."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Callable, NoReturn, TextIO, TypeVar

from . import __version__
from .acquire import doctor, pack_local, pack_url
from .errors import (
    ClassifiedError,
    CliInputError,
    classify_exception,
    exception_marker,
)
from .handoff import generate_handoff
from .manifest import verify_pack
from .pack import FrameInput, import_frames
from .timecode import parse_timecode


_COMMANDS = (
    "doctor",
    "verify",
    "handoff",
    "import-frames",
    "pack-local",
    "pack-url",
)
_INTEGER_TIMESTAMP = re.compile(r"[0-9]+")
_PACK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T"
    r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
_SENSITIVE_VALUE_OPTIONS = frozenset(
    {
        "--acquisition-method",
        "--agent-name",
        "--created-at",
        "--frame",
        "--interval-end",
        "--interval-start",
        "--output",
        "--pack-id",
        "--source-locator",
        "--source-type",
        "--timestamp",
        "--tool",
        "--url",
        "--video",
    }
)
_COMPOSITE_SENSITIVE_OPTIONS = frozenset({"--frame", "--tool"})
_Result = TypeVar("_Result")


class _ParserFailure(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _ParserExit(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _ParserFailure(message)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if message:
            self._print_message(message, sys.stderr if status else sys.stdout)
        raise _ParserExit(status)


def _add_json_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="emit deterministic JSON")


def _build_parser() -> _ArgumentParser:
    parser = _ArgumentParser(
        prog="video-evidence",
        description="Create and verify sealed video evidence packs.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"video-evidence {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor_parser = subparsers.add_parser("doctor", help="inspect local dependencies")
    _add_json_option(doctor_parser)

    verify_parser = subparsers.add_parser("verify", help="verify a sealed pack")
    verify_parser.add_argument("pack", type=Path)
    _add_json_option(verify_parser)

    handoff_parser = subparsers.add_parser("handoff", help="generate an agent handoff")
    handoff_parser.add_argument("pack", type=Path)
    handoff_parser.add_argument("--output", required=True, type=Path)
    handoff_parser.add_argument("--agent-name")
    _add_json_option(handoff_parser)

    import_parser = subparsers.add_parser(
        "import-frames", help="seal existing PNG frames"
    )
    import_parser.add_argument("--output", required=True, type=Path)
    import_parser.add_argument("--pack-id", required=True)
    import_parser.add_argument("--source-locator", required=True)
    import_parser.add_argument("--frame", required=True, action="append")
    import_parser.add_argument("--created-at")
    import_parser.add_argument(
        "--source-type",
        choices=("existing_frames", "local_video", "url"),
        default="existing_frames",
    )
    import_parser.add_argument(
        "--acquisition-method", default="video-evidence import-frames"
    )
    import_parser.add_argument("--tool", action="append", default=[])
    import_parser.add_argument("--interval-start")
    import_parser.add_argument("--interval-end")
    _add_json_option(import_parser)

    local_parser = subparsers.add_parser(
        "pack-local", help="extract frames from a local video"
    )
    local_parser.add_argument("--video", required=True, type=Path)
    local_parser.add_argument("--output", required=True, type=Path)
    local_parser.add_argument("--timestamp", required=True, action="append")
    _add_json_option(local_parser)

    url_parser = subparsers.add_parser("pack-url", help="acquire and extract a URL")
    url_parser.add_argument("--url", required=True)
    url_parser.add_argument("--output", required=True, type=Path)
    url_parser.add_argument("--timestamp", required=True, action="append")
    url_parser.add_argument("--allow-network", action="store_true")
    url_parser.add_argument("--keep-source", action="store_true")
    _add_json_option(url_parser)
    return parser


def _invalid_input(message: str) -> NoReturn:
    raise CliInputError(message)


def _parse_timestamp(value: str) -> int:
    try:
        if _INTEGER_TIMESTAMP.fullmatch(value):
            return int(value)
        return parse_timecode(value)
    except (TypeError, ValueError, OverflowError):
        _invalid_input("timestamp must be integer milliseconds or HH:MM:SS.mmm")


def _parse_timestamps(values: Sequence[str]) -> tuple[int, ...]:
    return tuple(_parse_timestamp(value) for value in values)


def _parse_frame(value: str) -> FrameInput:
    timestamp_text, separator, path_text = value.partition("=")
    if not separator or not path_text:
        _invalid_input("frame must use TIMESTAMP=PATH")
    return FrameInput(Path(path_text), _parse_timestamp(timestamp_text))


def _parse_tool(value: str) -> tuple[str, str]:
    name, separator, version = value.partition("=")
    if (
        not separator
        or not name
        or not version
        or name != name.strip()
        or version != version.strip()
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        _invalid_input("tool must use nonempty NAME=VERSION")
    if unicodedata.normalize("NFC", name).casefold() == "video-evidence":
        _invalid_input("tool name is reserved")
    return name, version


def _valid_cli_text(value: str) -> bool:
    return (
        bool(value)
        and value == value.strip()
        and all(ord(character) >= 32 and ord(character) != 127 for character in value)
    )


def _parse_pack_id(value: str) -> str:
    if not _valid_cli_text(value) or _PACK_ID.fullmatch(value) is None:
        _invalid_input("pack-id must be a safe identifier")
    return value


def _parse_source_locator(value: str) -> str:
    if (
        not _valid_cli_text(value)
        or value.casefold().startswith("file:")
        or value.startswith(("/", "\\"))
        or PureWindowsPath(value).is_absolute()
        or _WINDOWS_ABSOLUTE.match(value) is not None
    ):
        _invalid_input("source-locator must be opaque and non-absolute")
    return value


def _parse_acquisition_method(value: str) -> str:
    if not _valid_cli_text(value):
        _invalid_input("acquisition-method must be nonempty without controls")
    return value


def _parse_agent_name(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = unicodedata.normalize("NFC", value)
    if (
        not _valid_cli_text(value)
        or len(value) > 80
        or len(normalized) > 80
        or any(
            unicodedata.category(character).startswith("C")
            or (character.isspace() and character != " ")
            for character in normalized
        )
    ):
        _invalid_input("agent-name is invalid")
    return normalized


def _call_core(
    operation: Callable[..., _Result],
    *args: object,
    **kwargs: object,
) -> _Result:
    try:
        return operation(*args, **kwargs)
    except ValueError as error:
        if exception_marker(error) == "INVALID_INPUT":
            raise CliInputError("invalid input") from None
        raise


def _current_utc_rfc3339() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _parse_created_at(value: str | None) -> str:
    if value is None:
        return _current_utc_rfc3339()
    if _RFC3339.fullmatch(value) is None:
        _invalid_input("created-at must be RFC3339 with a timezone")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        _invalid_input("created-at must be a valid RFC3339 timestamp")
    if parsed.utcoffset() is None:
        _invalid_input("created-at must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _path_result(value: os.PathLike[str] | str) -> dict[str, str]:
    return {"output": os.fspath(value)}


def _run_command(arguments: argparse.Namespace) -> object:
    command = arguments.command
    if command == "doctor":
        return _call_core(doctor)
    if command == "verify":
        report = verify_pack(arguments.pack)
        if not report.ok or report.manifest_sha256 is None:
            raise ValueError("VERIFICATION_FAILED: evidence pack verification failed")
        return {
            "frame_count": report.frame_count,
            "manifest_sha256": report.manifest_sha256,
        }
    if command == "handoff":
        return _path_result(
            _call_core(
                generate_handoff,
                arguments.pack,
                arguments.output,
                _parse_agent_name(arguments.agent_name),
            )
        )
    if command == "import-frames":
        frames = tuple(_parse_frame(value) for value in arguments.frame)
        timestamps = tuple(frame.timestamp_ms for frame in frames)
        tools: dict[str, str] = {}
        for value in arguments.tool:
            name, version = _parse_tool(value)
            tools[name] = version
        tools["video-evidence"] = __version__
        interval_start = (
            min(timestamps)
            if arguments.interval_start is None
            else _parse_timestamp(arguments.interval_start)
        )
        interval_end = (
            max(timestamps)
            if arguments.interval_end is None
            else _parse_timestamp(arguments.interval_end)
        )
        if interval_end < interval_start:
            _invalid_input("interval-end must be greater than or equal to interval-start")
        metadata = {
            "pack_id": _parse_pack_id(arguments.pack_id),
            "created_at": _parse_created_at(arguments.created_at),
            "source": {
                "type": arguments.source_type,
                "locator": _parse_source_locator(arguments.source_locator),
                "acquisition_method": _parse_acquisition_method(
                    arguments.acquisition_method
                ),
                "tools": tools,
            },
            "requested_interval": {
                "start_ms": interval_start,
                "end_ms": interval_end,
            },
        }
        return _path_result(
            _call_core(import_frames, frames, arguments.output, metadata)
        )
    if command == "pack-local":
        timestamps = _parse_timestamps(arguments.timestamp)
        return _path_result(
            _call_core(pack_local, arguments.video, arguments.output, timestamps)
        )
    if command == "pack-url":
        timestamps = _parse_timestamps(arguments.timestamp)
        return _path_result(
            _call_core(
                pack_url,
                arguments.url,
                arguments.output,
                timestamps,
                allow_network=arguments.allow_network,
                keep_source=arguments.keep_source,
            )
        )
    raise RuntimeError("unreachable CLI command")


def _json_line(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ) + "\n"


def _emit_json(value: object, stream: TextIO | None = None) -> None:
    (sys.stdout if stream is None else stream).write(_json_line(value))


def _emit_human_success(command: str, result: object) -> None:
    if command == "doctor" and isinstance(result, Mapping):
        sys.stdout.write("doctor: ok\n")
        for name in sorted(result):
            status = result[name]
            if isinstance(status, Mapping) and status.get("available") is True:
                version = status.get("version")
                suffix = f" ({version})" if version else ""
                sys.stdout.write(f"{name}: available{suffix}\n")
            else:
                sys.stdout.write(f"{name}: missing\n")
        return
    if command == "verify" and isinstance(result, Mapping):
        sys.stdout.write(
            "verified: "
            f"frames={result['frame_count']} "
            f"manifest_sha256={result['manifest_sha256']}\n"
        )
        return
    if isinstance(result, Mapping) and "output" in result:
        sys.stdout.write(f"{command}: ok output={result['output']}\n")
        return
    sys.stdout.write(f"{command}: ok\n")


def _emit_error(command: str, error: ClassifiedError, json_output: bool) -> None:
    if json_output:
        _emit_json(
            {
                "ok": False,
                "command": command,
                "error": {"code": error.code, "message": error.message},
            }
        )
    else:
        sys.stderr.write(f"error: {error.code}: {error.message}\n")


def _command_hint(argv: Sequence[str]) -> str:
    for value in argv:
        if value in _COMMANDS:
            return value
    return "cli"


def _sensitive_values(argv: Sequence[str]) -> tuple[str, ...]:
    values: list[str] = []
    pending_option: str | None = None

    def retain(option: str, private_value: str) -> None:
        if not private_value:
            return
        values.append(private_value)
        if option in _COMPOSITE_SENSITIVE_OPTIONS:
            _, separator, nested_value = private_value.partition("=")
            if separator and nested_value:
                values.append(nested_value)

    for value in argv:
        if pending_option is not None:
            retain(pending_option, value)
            pending_option = None
            continue

        option, separator, inline_value = value.partition("=")
        if separator and option in _SENSITIVE_VALUE_OPTIONS:
            retain(option, inline_value)
            continue
        if value in _SENSITIVE_VALUE_OPTIONS:
            pending_option = value
            continue
        if "://" in value or os.path.isabs(value):
            values.append(value)
    return tuple(values)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI without allowing argparse or domain tracebacks to escape."""
    if argv is None:
        raw_argv = list(sys.argv[1:])
    elif isinstance(argv, (str, bytes)):
        raw_argv = [str(argv)]
    else:
        raw_argv = list(argv)

    json_output = "--json" in raw_argv
    command = _command_hint(raw_argv)
    parser = _build_parser()
    try:
        arguments = parser.parse_args(raw_argv)
    except _ParserExit as exit_request:
        return exit_request.status
    except _ParserFailure:
        classified = classify_exception(
            CliInputError("invalid command-line arguments")
        )
        _emit_error(command, classified, json_output)
        return classified.exit_code

    command = arguments.command
    json_output = bool(arguments.json)
    try:
        result = _run_command(arguments)
    except Exception as error:
        classified = classify_exception(
            error,
            sensitive_values=_sensitive_values(raw_argv),
        )
        _emit_error(command, classified, json_output)
        return classified.exit_code

    if json_output:
        _emit_json({"ok": True, "command": command, "result": result})
    else:
        _emit_human_success(command, result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
