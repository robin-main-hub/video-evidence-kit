#!/usr/bin/env python3
"""Run a real network-disabled Video Evidence MCP stdio walkthrough."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import struct
import sys
import zlib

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


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(kind)
    checksum = zlib.crc32(data, checksum) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)


def _write_rgb_png(path: Path, rgb: tuple[int, int, int]) -> None:
    width = 4
    height = 3
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = bytes(rgb) * width
    scanlines = b"".join(b"\x00" + row for _ in range(height))
    payload = (
        signature
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(scanlines))
        + _png_chunk(b"IEND", b"")
    )
    path.write_bytes(payload)


def _envelope(result: object, tool: str) -> dict[str, object]:
    payload = getattr(result, "structured_content", None)
    if not isinstance(payload, dict):
        raise RuntimeError(f"{tool} returned no structured content")
    if getattr(result, "is_error", False) or payload.get("ok") is not True:
        error = payload.get("error")
        raise RuntimeError(f"{tool} failed: {error!r}")
    return payload


def _error_envelope(
    result: object,
    tool: str,
    expected_code: str,
) -> dict[str, object]:
    payload = getattr(result, "structured_content", None)
    if not isinstance(payload, dict):
        raise RuntimeError(f"{tool} returned no structured content")
    error = payload.get("error")
    if (
        getattr(result, "is_error", False) is not True
        or payload.get("ok") is not False
        or not isinstance(error, dict)
        or error.get("code") != expected_code
    ):
        raise RuntimeError(f"{tool} did not fail with {expected_code}")
    return payload


async def _run(output_root: Path, server_command: str) -> dict[str, object]:
    output_root.mkdir(parents=True, exist_ok=False, mode=0o700)
    frame_root = output_root / "input-frames"
    frame_root.mkdir(mode=0o700)
    first_frame = frame_root / "frame-001.png"
    second_frame = frame_root / "frame-002.png"
    _write_rgb_png(first_frame, (220, 40, 40))
    _write_rgb_png(second_frame, (40, 100, 220))

    pack_root = output_root / "pack"
    handoff_path = output_root / "handoff.md"
    parameters = StdioServerParameters(
        command=server_command,
        args=[],
        env={"VIDEO_EVIDENCE_ALLOW_NETWORK": "0"},
    )

    async with stdio_client(parameters) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            listed = await session.list_tools()
            tool_names = [tool.name for tool in listed.tools]
            if tool_names != EXPECTED_TOOLS:
                raise RuntimeError(f"unexpected MCP tool surface: {tool_names!r}")

            doctor = _envelope(
                await session.call_tool("video_evidence_doctor", {}),
                "video_evidence_doctor",
            )
            network_probe = _error_envelope(
                await session.call_tool(
                    "video_evidence_pack_url",
                    {
                        "url": "https://www.youtube.com/watch?v=blocked-fixture",
                        "output_dir": os.fspath(output_root / "blocked-url-pack"),
                        "timestamps": [1_000],
                        "keep_source": False,
                    },
                ),
                "video_evidence_pack_url",
                "NETWORK_DISABLED",
            )
            imported = _envelope(
                await session.call_tool(
                    "video_evidence_import_frames",
                    {
                        "frames": [
                            {
                                "path": os.fspath(first_frame),
                                "timestamp_ms": 1_000,
                            },
                            {
                                "path": os.fspath(second_frame),
                                "timestamp_ms": 2_500,
                            },
                        ],
                        "output_dir": os.fspath(pack_root),
                        "pack_id": "mcp-walkthrough-001",
                        "source_locator": "fixture:mcp-walkthrough-001",
                        "created_at": "2026-08-11T00:00:00Z",
                        "acquisition_method": "synthetic MCP stdio walkthrough",
                        "tools": {"frame-generator": "stdlib-1"},
                        "requested_interval": {
                            "start_ms": 1_000,
                            "end_ms": 2_500,
                        },
                    },
                ),
                "video_evidence_import_frames",
            )
            verified = _envelope(
                await session.call_tool(
                    "video_evidence_verify",
                    {"pack_root": os.fspath(pack_root)},
                ),
                "video_evidence_verify",
            )
            handoff = _envelope(
                await session.call_tool(
                    "video_evidence_generate_handoff",
                    {
                        "pack_root": os.fspath(pack_root),
                        "output_path": os.fspath(handoff_path),
                        "agent_name": "visual-review-agent",
                    },
                ),
                "video_evidence_generate_handoff",
            )

    return {
        "status": "WALKTHROUGH_COMPLETE",
        "network_allowed": False,
        "tools": tool_names,
        "doctor": doctor,
        "network_probe": network_probe,
        "import_frames": imported,
        "verify": verified,
        "handoff": handoff,
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Exercise the Video Evidence MCP over real stdio."
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        required=True,
        help="New directory for generated synthetic inputs, pack, and handoff.",
    )
    parser.add_argument(
        "--server-command",
        default=os.fspath(Path(sys.executable).with_name("video-evidence-mcp")),
        help="Absolute video-evidence-mcp executable path.",
    )
    return parser.parse_args()


def main() -> int:
    arguments = _parse_args()
    summary = asyncio.run(
        _run(arguments.output_root.resolve(), arguments.server_command)
    )
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
