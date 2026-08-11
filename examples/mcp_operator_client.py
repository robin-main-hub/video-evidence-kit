#!/usr/bin/env python3
"""Call Video Evidence MCP with operator-supplied frames, video, or URL."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


EXPECTED_TOOLS = [
    "video_evidence_doctor",
    "video_evidence_pack_local",
    "video_evidence_import_frames",
    "video_evidence_verify",
    "video_evidence_generate_handoff",
    "video_evidence_pack_url",
]


class ToolCallFailed(RuntimeError):
    def __init__(self, payload: dict[str, object]) -> None:
        super().__init__("MCP tool call failed")
        self.payload = payload


def _absolute_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("path must be absolute")
    return path


def _timestamp(value: str) -> int:
    try:
        timestamp = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timestamp must be an integer") from None
    if timestamp < 0:
        raise argparse.ArgumentTypeError("timestamp must be nonnegative")
    return timestamp


def _frame(value: str) -> tuple[int, Path]:
    raw_timestamp, separator, raw_path = value.partition("=")
    if not separator:
        raise argparse.ArgumentTypeError("frame must use TIMESTAMP_MS=/absolute/path")
    return _timestamp(raw_timestamp), _absolute_path(raw_path)


def _tool_version(value: str) -> tuple[str, str]:
    name, separator, version = value.partition("=")
    if not separator or not name or not version:
        raise argparse.ArgumentTypeError("tool must use NAME=VERSION")
    return name, version


def _success_payload(result: object, tool: str) -> dict[str, object]:
    payload = getattr(result, "structured_content", None)
    if not isinstance(payload, dict):
        raise RuntimeError(f"{tool} returned no structured content")
    if getattr(result, "is_error", False) or payload.get("ok") is not True:
        raise ToolCallFailed(payload)
    return payload


def _common_pack_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--output-dir", type=_absolute_path, required=True)
    parser.add_argument("--handoff-output", type=_absolute_path)
    parser.add_argument("--agent-name")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run audited Video Evidence operations through MCP stdio."
    )
    parser.add_argument(
        "--server-command",
        type=_absolute_path,
        default=Path(sys.executable).with_name("video-evidence-mcp"),
        help="Trusted absolute video-evidence-mcp executable path.",
    )
    subparsers = parser.add_subparsers(dest="mode", required=True)

    import_parser = subparsers.add_parser(
        "import-frames",
        help="Seal operator-supplied PNG frames.",
    )
    _common_pack_arguments(import_parser)
    import_parser.add_argument("--frame", type=_frame, action="append", required=True)
    import_parser.add_argument("--pack-id", required=True)
    import_parser.add_argument("--source-locator", required=True)
    import_parser.add_argument("--created-at")
    import_parser.add_argument(
        "--acquisition-method",
        default="operator-supplied MCP frame import",
    )
    import_parser.add_argument(
        "--tool",
        type=_tool_version,
        action="append",
        default=[],
    )

    local_parser = subparsers.add_parser(
        "pack-local",
        help="Extract selected timestamps from an operator-supplied local video.",
    )
    _common_pack_arguments(local_parser)
    local_parser.add_argument("--video-path", type=_absolute_path, required=True)
    local_parser.add_argument(
        "--timestamp-ms",
        type=_timestamp,
        action="append",
        required=True,
    )

    url_parser = subparsers.add_parser(
        "pack-url",
        help="Acquire one authorized URL through an ephemeral network-enabled server.",
    )
    _common_pack_arguments(url_parser)
    url_parser.add_argument("--url", required=True)
    url_parser.add_argument(
        "--timestamp-ms",
        type=_timestamp,
        action="append",
        required=True,
    )
    url_parser.add_argument(
        "--allow-network",
        action="store_true",
        required=True,
        help="Required explicit authorization for this URL run.",
    )
    url_parser.add_argument("--keep-source", action="store_true")
    return parser.parse_args()


def _acquisition_call(arguments: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    if arguments.mode == "import-frames":
        frames = [
            {"timestamp_ms": timestamp, "path": os.fspath(path)}
            for timestamp, path in arguments.frame
        ]
        payload: dict[str, Any] = {
            "frames": frames,
            "output_dir": os.fspath(arguments.output_dir),
            "pack_id": arguments.pack_id,
            "source_locator": arguments.source_locator,
            "acquisition_method": arguments.acquisition_method,
            "tools": dict(arguments.tool),
        }
        if arguments.created_at is not None:
            payload["created_at"] = arguments.created_at
        return "video_evidence_import_frames", payload
    if arguments.mode == "pack-local":
        return "video_evidence_pack_local", {
            "video_path": os.fspath(arguments.video_path),
            "output_dir": os.fspath(arguments.output_dir),
            "timestamps": arguments.timestamp_ms,
        }
    if arguments.mode == "pack-url":
        return "video_evidence_pack_url", {
            "url": arguments.url,
            "output_dir": os.fspath(arguments.output_dir),
            "timestamps": arguments.timestamp_ms,
            "keep_source": arguments.keep_source,
        }
    raise RuntimeError("unknown operator mode")


async def _run(arguments: argparse.Namespace) -> dict[str, object]:
    network_allowed = arguments.mode == "pack-url" and arguments.allow_network is True
    parameters = StdioServerParameters(
        command=os.fspath(arguments.server_command),
        args=[],
        env={
            "VIDEO_EVIDENCE_ALLOW_NETWORK": "1" if network_allowed else "0"
        },
    )
    acquisition_tool, acquisition_arguments = _acquisition_call(arguments)

    async with stdio_client(parameters) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            listed = await session.list_tools()
            tool_names = [tool.name for tool in listed.tools]
            if tool_names != EXPECTED_TOOLS:
                raise RuntimeError("unexpected MCP tool surface")
            doctor = _success_payload(
                await session.call_tool("video_evidence_doctor", {}),
                "video_evidence_doctor",
            )
            acquisition = _success_payload(
                await session.call_tool(acquisition_tool, acquisition_arguments),
                acquisition_tool,
            )
            verified = _success_payload(
                await session.call_tool(
                    "video_evidence_verify",
                    {"pack_root": os.fspath(arguments.output_dir)},
                ),
                "video_evidence_verify",
            )
            handoff: dict[str, object] | None = None
            if arguments.handoff_output is not None:
                handoff_arguments: dict[str, object] = {
                    "pack_root": os.fspath(arguments.output_dir),
                    "output_path": os.fspath(arguments.handoff_output),
                }
                if arguments.agent_name is not None:
                    handoff_arguments["agent_name"] = arguments.agent_name
                handoff = _success_payload(
                    await session.call_tool(
                        "video_evidence_generate_handoff",
                        handoff_arguments,
                    ),
                    "video_evidence_generate_handoff",
                )

    return {
        "status": "OPERATOR_CALL_COMPLETE",
        "mode": arguments.mode,
        "network_allowed": network_allowed,
        "tools": tool_names,
        "doctor": doctor,
        "acquisition": acquisition,
        "verify": verified,
        "handoff": handoff,
    }


def main() -> int:
    arguments = _parse_args()
    try:
        summary = asyncio.run(_run(arguments))
    except ToolCallFailed as error:
        print(
            json.dumps(
                {"status": "OPERATOR_CALL_FAILED", "response": error.payload},
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 1
    except Exception as error:
        sys.stderr.write(f"operator client failed: {type(error).__name__}\n")
        return 1
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
