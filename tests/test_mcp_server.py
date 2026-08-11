from __future__ import annotations

import asyncio
import base64
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent

from video_evidence import __version__
from video_evidence.pack import FrameInput


EXPECTED_TOOLS = [
    "video_evidence_doctor",
    "video_evidence_pack_local",
    "video_evidence_import_frames",
    "video_evidence_verify",
    "video_evidence_generate_handoff",
    "video_evidence_pack_url",
]
_FIXTURE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAADCAIAAAA7ljmR"
    "AAAAEElEQVR4nGMQ0bCBIwacHABr9wWhnd+yFgAAAABJRU5ErkJggg=="
)


def _module() -> ModuleType:
    return importlib.import_module("video_evidence.mcp_server")


def _assert_success(
    payload: dict[str, object], tool: str, result: object
) -> None:
    assert payload == {"ok": True, "tool": tool, "result": result}
    assert set(payload) == {"ok", "tool", "result"}


def _assert_error(
    payload: dict[str, object], tool: str, code: str
) -> dict[str, str]:
    assert set(payload) == {"ok", "tool", "error"}
    assert payload["ok"] is False
    assert payload["tool"] == tool
    error = payload["error"]
    assert isinstance(error, dict)
    assert set(error) == {"code", "message"}
    assert error["code"] == code
    assert isinstance(error["message"], str)
    return error


def _sdk_call(
    module: ModuleType,
    name: str,
    arguments: object,
) -> CallToolResult:
    result = asyncio.run(module.server.call_tool(name, arguments))
    assert isinstance(result, CallToolResult)
    return result


def _assert_sdk_error(
    result: CallToolResult,
    tool: str,
    code: str,
) -> dict[str, str]:
    assert result.is_error is True
    envelope = result.structured_content
    assert isinstance(envelope, dict)
    error = _assert_error(envelope, tool, code)
    assert len(result.content) == 1
    content = result.content[0]
    assert isinstance(content, TextContent)
    assert json.loads(content.text) == envelope
    return error


def _assert_sdk_success(result: CallToolResult, tool: str) -> dict[str, object]:
    assert result.is_error is False
    envelope = result.structured_content
    assert isinstance(envelope, dict)
    assert envelope["ok"] is True
    assert envelope["tool"] == tool
    assert set(envelope) == {"ok", "tool", "result"}
    assert len(result.content) == 1
    content = result.content[0]
    assert isinstance(content, TextContent)
    assert json.loads(content.text) == envelope
    return envelope


def test_registers_exactly_six_tools_through_official_v2_sdk() -> None:
    module = _module()

    assert isinstance(module.server, MCPServer)
    tools = asyncio.run(module.server.list_tools())

    assert [tool.name for tool in tools] == EXPECTED_TOOLS


def test_real_missing_local_source_is_invalid_input_at_sdk_boundary(
    tmp_path: Path,
) -> None:
    module = _module()

    result = _sdk_call(
        module,
        "video_evidence_pack_local",
        {
            "video_path": os.fspath(tmp_path / "missing.mp4"),
            "output_dir": os.fspath(tmp_path / "pack"),
            "timestamps": [1_000],
        },
    )

    error = _assert_sdk_error(
        result,
        "video_evidence_pack_local",
        "INVALID_INPUT",
    )
    assert error["message"] == "invalid input"


def test_real_invalid_handoff_destinations_are_invalid_input_at_sdk_boundary(
    tmp_path: Path,
) -> None:
    module = _module()
    frame = tmp_path / "frame.png"
    frame.write_bytes(_FIXTURE_PNG)
    pack = tmp_path / "pack"
    imported = _sdk_call(
        module,
        "video_evidence_import_frames",
        {
            "frames": [{"path": os.fspath(frame), "timestamp_ms": 1_000}],
            "output_dir": os.fspath(pack),
            "pack_id": "mcp-invalid-handoff-probe",
            "source_locator": "fixture:mcp-invalid-handoff-probe",
            "created_at": "2026-08-11T00:00:00Z",
        },
    )
    _assert_sdk_success(imported, "video_evidence_import_frames")

    for output_path in (
        pack / "handoff.md",
        tmp_path / "missing-parent" / "handoff.md",
    ):
        result = _sdk_call(
            module,
            "video_evidence_generate_handoff",
            {
                "pack_root": os.fspath(pack),
                "output_path": os.fspath(output_path),
            },
        )
        error = _assert_sdk_error(
            result,
            "video_evidence_generate_handoff",
            "INVALID_INPUT",
        )
        assert error["message"] == "invalid input"


def test_doctor_returns_structured_core_result_and_sdk_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    report = {
        "python": {"available": True, "version": "3.14.6"},
        "ffmpeg": {"available": False, "version": None},
    }
    monkeypatch.setattr(module, "core_doctor", lambda: report)

    payload = module.video_evidence_doctor()
    _assert_success(payload, "video_evidence_doctor", report)

    sdk_result = asyncio.run(module.server.call_tool("video_evidence_doctor", {}))
    assert sdk_result.is_error is False
    assert sdk_result.structured_content == payload


def test_pack_local_normalizes_literal_paths_and_forwards_exact_core_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    captured: dict[str, object] = {}

    def fake_pack_local(
        video_path: Path,
        output_dir: Path,
        timestamps: tuple[int, ...],
    ) -> Path:
        captured.update(
            video_path=video_path,
            output_dir=output_dir,
            timestamps=timestamps,
        )
        return output_dir

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module, "core_pack_local", fake_pack_local)

    payload = module.video_evidence_pack_local(
        "~/literal-video.mp4",
        "packs/../pack-local",
        [0, 1_250],
    )

    expected_video = tmp_path / "~" / "literal-video.mp4"
    expected_output = tmp_path / "pack-local"
    assert captured == {
        "video_path": expected_video,
        "output_dir": expected_output,
        "timestamps": (0, 1_250),
    }
    _assert_success(
        payload,
        "video_evidence_pack_local",
        {"output": os.fspath(expected_output)},
    )


def test_import_frames_validates_and_forwards_authoritative_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    captured: dict[str, object] = {}

    def fake_import_frames(
        frames: tuple[FrameInput, ...],
        output_dir: Path,
        metadata: dict[str, object],
    ) -> Path:
        captured.update(frames=frames, output_dir=output_dir, metadata=metadata)
        return output_dir

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module, "core_import_frames", fake_import_frames)

    payload = module.video_evidence_import_frames(
        frames=[
            {"path": "frames/one.png", "timestamp_ms": 1_000},
            {"path": "frames/two.png", "timestamp_ms": 2_500},
        ],
        output_dir="packs/output",
        pack_id="pack-001",
        source_locator="opaque-source-001",
        created_at="2026-08-11T00:00:00+00:00",
        acquisition_method="trusted frame import",
        tools={"ffmpeg": "7.1"},
        requested_interval={"start_ms": 900, "end_ms": 2_600},
    )

    expected_output = tmp_path / "packs" / "output"
    assert captured == {
        "frames": (
            FrameInput(tmp_path / "frames" / "one.png", 1_000),
            FrameInput(tmp_path / "frames" / "two.png", 2_500),
        ),
        "output_dir": expected_output,
        "metadata": {
            "pack_id": "pack-001",
            "created_at": "2026-08-11T00:00:00Z",
            "source": {
                "type": "existing_frames",
                "locator": "opaque-source-001",
                "acquisition_method": "trusted frame import",
                "tools": {
                    "ffmpeg": "7.1",
                    "video-evidence": __version__,
                },
            },
            "requested_interval": {"start_ms": 900, "end_ms": 2_600},
        },
    }
    _assert_success(
        payload,
        "video_evidence_import_frames",
        {"output": os.fspath(expected_output)},
    )


def test_import_frames_defaults_interval_and_authoritative_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    captured: dict[str, object] = {}

    def fake_import_frames(
        frames: tuple[FrameInput, ...],
        output_dir: Path,
        metadata: dict[str, object],
    ) -> Path:
        captured.update(frames=frames, output_dir=output_dir, metadata=metadata)
        return output_dir

    monkeypatch.setattr(module, "core_import_frames", fake_import_frames)
    monkeypatch.setattr(
        module,
        "_current_utc_rfc3339",
        lambda: "2026-08-11T01:02:03Z",
    )

    payload = module.video_evidence_import_frames(
        frames=[{"path": os.fspath(tmp_path / "frame.png"), "timestamp_ms": 321}],
        output_dir=os.fspath(tmp_path / "pack"),
        pack_id="pack-defaults",
        source_locator="opaque-defaults",
    )

    metadata = captured["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["created_at"] == "2026-08-11T01:02:03Z"
    assert metadata["source"] == {
        "type": "existing_frames",
        "locator": "opaque-defaults",
        "acquisition_method": "video-evidence import-frames",
        "tools": {"video-evidence": __version__},
    }
    assert metadata["requested_interval"] == {"start_ms": 321, "end_ms": 321}
    _assert_success(
        payload,
        "video_evidence_import_frames",
        {"output": os.fspath(tmp_path / "pack")},
    )


@pytest.mark.parametrize(
    "frames",
    [
        [{"path": "frame.png", "timestamp_ms": 1, "file": "forged.png"}],
        [{"path": "frame.png"}],
        [{"path": "frame.png", "timestamp_ms": True}],
        [{"path": 123, "timestamp_ms": 1}],
        "not-a-list",
    ],
)
def test_import_frames_rejects_nonexact_frame_items_before_core(
    frames: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    called = False

    def forbidden(*_args: object, **_kwargs: object) -> Path:
        nonlocal called
        called = True
        return tmp_path / "forbidden"

    monkeypatch.setattr(module, "core_import_frames", forbidden)
    payload = module.video_evidence_import_frames(
        frames=frames,
        output_dir=os.fspath(tmp_path / "pack"),
        pack_id="pack-id",
        source_locator="opaque",
    )

    _assert_error(payload, "video_evidence_import_frames", "INVALID_INPUT")
    assert called is False


@pytest.mark.parametrize(
    "tools",
    [
        {"video-evidence": "99.0-forged"},
        {"VIDEO-EVIDENCE": "99.0-forged"},
        {"Video-Evidence": "99.0-forged"},
    ],
)
def test_import_frames_rejects_reserved_version_override(
    tools: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    called = False

    def forbidden(*_args: object, **_kwargs: object) -> Path:
        nonlocal called
        called = True
        return tmp_path / "forbidden"

    monkeypatch.setattr(module, "core_import_frames", forbidden)
    payload = module.video_evidence_import_frames(
        frames=[{"path": os.fspath(tmp_path / "frame.png"), "timestamp_ms": 1}],
        output_dir=os.fspath(tmp_path / "pack"),
        pack_id="pack-id",
        source_locator="opaque",
        tools=tools,
    )

    error = _assert_error(
        payload, "video_evidence_import_frames", "INVALID_INPUT"
    )
    assert "99.0-forged" not in error["message"]
    assert called is False


@pytest.mark.parametrize(
    "secret_source",
    [
        "/private/customer/source.mp4",
        "https://example.invalid/watch?token=private",
        "relative/private-video.mp4",
        "source:../private",
        "source:item#fragment",
        "token:private-value",
    ],
)
def test_import_frames_rejects_nonopaque_source_locator_without_echo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    secret_source: str,
) -> None:
    module = _module()
    called = False

    def forbidden(*_args: object, **_kwargs: object) -> Path:
        nonlocal called
        called = True
        return tmp_path / "forbidden"

    monkeypatch.setattr(module, "core_import_frames", forbidden)
    payload = module.video_evidence_import_frames(
        frames=[{"path": os.fspath(tmp_path / "frame.png"), "timestamp_ms": 1}],
        output_dir=os.fspath(tmp_path / "pack"),
        pack_id="pack-id",
        source_locator=secret_source,
    )

    error = _assert_error(
        payload, "video_evidence_import_frames", "INVALID_INPUT"
    )
    assert secret_source not in error["message"]
    assert called is False


@pytest.mark.parametrize(
    "requested_interval",
    [
        {"start_ms": 0},
        {"start_ms": 0, "end_ms": 1, "extra": 2},
        {"start_ms": True, "end_ms": 1},
        {"start_ms": 2, "end_ms": 1},
        [0, 1],
    ],
)
def test_import_frames_rejects_nonexact_requested_interval(
    requested_interval: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.setattr(
        module,
        "core_import_frames",
        lambda *_args, **_kwargs: pytest.fail("invalid interval reached core"),
    )

    payload = module.video_evidence_import_frames(
        frames=[{"path": os.fspath(tmp_path / "frame.png"), "timestamp_ms": 1}],
        output_dir=os.fspath(tmp_path / "pack"),
        pack_id="pack-id",
        source_locator="opaque",
        requested_interval=requested_interval,
    )

    _assert_error(payload, "video_evidence_import_frames", "INVALID_INPUT")


@pytest.mark.parametrize(
    "timestamps",
    [[], [True], [-1], [2, 1], [1, 1], [1, "2"], "1,2"],
)
def test_pack_local_rejects_invalid_timestamp_lists_before_core(
    timestamps: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.setattr(
        module,
        "core_pack_local",
        lambda *_args, **_kwargs: pytest.fail("invalid timestamps reached core"),
    )

    payload = module.video_evidence_pack_local(
        os.fspath(tmp_path / "video.mp4"),
        os.fspath(tmp_path / "pack"),
        timestamps,
    )

    _assert_error(payload, "video_evidence_pack_local", "INVALID_INPUT")


@pytest.mark.parametrize(
    "bad_path",
    ["", " ", "bad\x00path", "bad\npath", "x" * 4_097],
)
def test_path_validation_rejects_empty_control_and_excessive_values_without_core(
    bad_path: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.setattr(
        module,
        "core_pack_local",
        lambda *_args, **_kwargs: pytest.fail("invalid path reached core"),
    )

    payload = module.video_evidence_pack_local(
        bad_path,
        os.fspath(tmp_path / "pack"),
        [0],
    )

    error = _assert_error(payload, "video_evidence_pack_local", "INVALID_INPUT")
    if bad_path:
        assert bad_path not in error["message"]


def test_verify_failure_is_structured_verification_failed_without_private_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    private_error = f"FRAME_READ: {tmp_path}/secret/frame.png token=private"
    monkeypatch.setattr(
        module,
        "core_verify_pack",
        lambda _path: SimpleNamespace(
            ok=False,
            errors=(private_error,),
            frame_count=0,
            manifest_sha256=None,
        ),
    )

    payload = module.video_evidence_verify(os.fspath(tmp_path / "secret-pack"))

    error = _assert_error(
        payload, "video_evidence_verify", "VERIFICATION_FAILED"
    )
    assert os.fspath(tmp_path) not in error["message"]
    assert "private" not in error["message"]


def test_verify_success_returns_only_count_and_manifest_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    digest = "a" * 64
    seen: list[Path] = []
    monkeypatch.setattr(
        module,
        "core_verify_pack",
        lambda path: seen.append(path)
        or SimpleNamespace(
            ok=True,
            errors=(),
            frame_count=2,
            manifest_sha256=digest,
        ),
    )

    payload = module.video_evidence_verify(os.fspath(tmp_path / "pack"))

    assert seen == [tmp_path / "pack"]
    _assert_success(
        payload,
        "video_evidence_verify",
        {"frame_count": 2, "manifest_sha256": digest},
    )


def test_generate_handoff_forwards_optional_agent_name_and_normalized_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    captured: dict[str, object] = {}

    def fake_handoff(
        pack_root: Path,
        output_path: Path,
        agent_name: str | None,
    ) -> Path:
        captured.update(
            pack_root=pack_root,
            output_path=output_path,
            agent_name=agent_name,
        )
        return output_path

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module, "core_generate_handoff", fake_handoff)

    payload = module.video_evidence_generate_handoff(
        "pack",
        "handoffs/agent.md",
        "검증 에이전트",
    )

    expected_output = tmp_path / "handoffs" / "agent.md"
    assert captured == {
        "pack_root": tmp_path / "pack",
        "output_path": expected_output,
        "agent_name": "검증 에이전트",
    }
    _assert_success(
        payload,
        "video_evidence_generate_handoff",
        {"output": os.fspath(expected_output)},
    )


def test_unknown_core_errors_are_sanitized_and_never_printed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _module()
    secret_path = os.fspath(tmp_path / "customer" / "video.mp4")
    secret_url = "https://media.example/video?token=private-token"

    def fail(*_args: object, **_kwargs: object) -> Path:
        raise RuntimeError(
            f"private argv --input {secret_path} {secret_url} Bearer private-token"
        )

    monkeypatch.setattr(module, "core_pack_local", fail)

    payload = module.video_evidence_pack_local(
        secret_path,
        os.fspath(tmp_path / "pack"),
        [0],
    )

    error = _assert_error(payload, "video_evidence_pack_local", "INTERNAL_ERROR")
    assert error["message"] == "an internal error occurred"
    assert secret_path not in repr(payload)
    assert secret_url not in repr(payload)
    assert "private-token" not in repr(payload)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_pack_url_network_disabled_precedes_all_path_dependency_and_core_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.delenv("VIDEO_EVIDENCE_ALLOW_NETWORK", raising=False)
    monkeypatch.setattr(
        module,
        "_normalize_path",
        lambda *_args, **_kwargs: pytest.fail("path work ran before network gate"),
    )
    monkeypatch.setattr(
        module,
        "core_pack_url",
        lambda *_args, **_kwargs: pytest.fail("core ran before network gate"),
    )

    payload = module.video_evidence_pack_url(
        "https://media.example/private?token=secret",
        os.fspath(tmp_path / "pack"),
        [0],
    )

    error = _assert_error(payload, "video_evidence_pack_url", "NETWORK_DISABLED")
    assert "media.example" not in error["message"]
    assert "secret" not in error["message"]


@pytest.mark.parametrize("value", ["true", "TRUE", "yes", "01", " 1", "1 "])
def test_pack_url_network_environment_requires_exact_one(
    value: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.setenv("VIDEO_EVIDENCE_ALLOW_NETWORK", value)
    monkeypatch.setattr(
        module,
        "core_pack_url",
        lambda *_args, **_kwargs: pytest.fail("truthy variant enabled network"),
    )

    payload = module.video_evidence_pack_url(
        "https://media.example/video",
        os.fspath(tmp_path / "pack"),
        [0],
    )

    _assert_error(payload, "video_evidence_pack_url", "NETWORK_DISABLED")


def test_pack_url_enabled_forwards_allow_network_true_and_keep_source_exactly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    captured: dict[str, object] = {}

    def fake_pack_url(
        url: str,
        output_dir: Path,
        timestamps: tuple[int, ...],
        *,
        allow_network: bool,
        keep_source: bool,
    ) -> Path:
        captured.update(
            url=url,
            output_dir=output_dir,
            timestamps=timestamps,
            allow_network=allow_network,
            keep_source=keep_source,
        )
        return output_dir

    monkeypatch.setenv("VIDEO_EVIDENCE_ALLOW_NETWORK", "1")
    monkeypatch.setattr(module, "core_pack_url", fake_pack_url)
    url = "https://media.example/video?id=opaque"

    payload = module.video_evidence_pack_url(
        url,
        os.fspath(tmp_path / "url-pack"),
        [10, 20],
        keep_source=True,
    )

    assert captured == {
        "url": url,
        "output_dir": tmp_path / "url-pack",
        "timestamps": (10, 20),
        "allow_network": True,
        "keep_source": True,
    }
    _assert_success(
        payload,
        "video_evidence_pack_url",
        {"output": os.fspath(tmp_path / "url-pack")},
    )


def test_pack_url_enabled_still_rejects_invalid_timestamps_before_core(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.setenv("VIDEO_EVIDENCE_ALLOW_NETWORK", "1")
    monkeypatch.setattr(
        module,
        "core_pack_url",
        lambda *_args, **_kwargs: pytest.fail("invalid timestamps reached core"),
    )

    payload = module.video_evidence_pack_url(
        "https://media.example/video",
        os.fspath(tmp_path / "pack"),
        [1, True],
    )

    _assert_error(payload, "video_evidence_pack_url", "INVALID_INPUT")


def test_main_calls_server_run_once_without_stdout(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _module()
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(module.server, "run", lambda *args: calls.append(args))

    assert module.main() == 0
    assert calls == [()]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_missing_sdk_import_and_main_fail_once_without_traceback() -> None:
    script = r'''
import importlib.abc
import sys

class BlockMcp(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "mcp" or fullname.startswith("mcp."):
            raise ModuleNotFoundError("No module named 'mcp'", name="mcp")
        return None

sys.meta_path.insert(0, BlockMcp())
from video_evidence import mcp_server
raise SystemExit(mcp_server.main())
'''

    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 4
    assert result.stdout == ""
    assert result.stderr == "DEPENDENCY_MISSING: install video-evidence-kit[mcp]\n"
    assert "Traceback" not in result.stderr


def test_generic_stdio_config_has_no_absolute_paths_and_network_defaults_off() -> None:
    config_path = Path(__file__).parents[1] / "docs" / "mcp-config.example.json"

    raw = config_path.read_text(encoding="utf-8")
    config = json.loads(raw)

    assert config == {
        "mcpServers": {
            "video-evidence": {
                "command": "video-evidence-mcp",
                "args": [],
                "env": {"VIDEO_EVIDENCE_ALLOW_NETWORK": "0"},
            }
        }
    }
    assert "/Users/" not in raw
    assert "C:\\" not in raw


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (
            "video_evidence_pack_local",
            {"video_path": "video.mp4", "output_dir": "pack", "timestamps": [True]},
        ),
        (
            "video_evidence_pack_local",
            {"video_path": "video.mp4", "output_dir": "pack", "timestamps": ["1"]},
        ),
        (
            "video_evidence_pack_local",
            {
                "video_path": "video.mp4",
                "output_dir": "pack",
                "timestamps": [1],
                "private_token": "token-should-never-appear",
            },
        ),
        (
            "video_evidence_pack_local",
            {"video_path": 123, "output_dir": "pack", "timestamps": [1]},
        ),
        (
            "video_evidence_import_frames",
            {
                "frames": [
                    {
                        "path": "frame.png",
                        "timestamp_ms": 1,
                        "private_path": "/private/customer/frame.png",
                    }
                ],
                "output_dir": "pack",
                "pack_id": "pack-id",
                "source_locator": "opaque",
            },
        ),
        (
            "video_evidence_import_frames",
            {
                "frames": [{"path": "frame.png", "timestamp_ms": 1}],
                "output_dir": "pack",
                "pack_id": "pack-id",
                "source_locator": "opaque",
                "requested_interval": {"start_ms": 0, "end_ms": "1"},
            },
        ),
        (
            "video_evidence_import_frames",
            {
                "frames": [{"path": "frame.png", "timestamp_ms": 1}],
                "output_dir": "pack",
                "pack_id": "pack-id",
                "source_locator": "opaque",
                "tools": {"ffmpeg": 7},
            },
        ),
        (
            "video_evidence_verify",
            {"pack_root": "pack", "unexpected": "Bearer private-token"},
        ),
        ("video_evidence_doctor", {"unexpected": "/private/customer/path"}),
    ],
)
def test_sdk_call_tool_rejects_raw_values_without_coercion_or_leak(
    tool: str,
    arguments: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    forbidden = lambda *_args, **_kwargs: pytest.fail("invalid raw input reached core")
    monkeypatch.setattr(module, "core_doctor", forbidden)
    monkeypatch.setattr(module, "core_pack_local", forbidden)
    monkeypatch.setattr(module, "core_import_frames", forbidden)
    monkeypatch.setattr(module, "core_verify_pack", forbidden)

    result = _sdk_call(module, tool, arguments)

    error = _assert_sdk_error(result, tool, "INVALID_INPUT")
    serialized = json.dumps(result.structured_content, ensure_ascii=False)
    assert error["message"] == "invalid input"
    assert "token-should-never-appear" not in serialized
    assert "private-token" not in serialized
    assert "/private/customer" not in serialized
    assert str(tmp_path) not in serialized


def test_sdk_pack_url_gate_precedes_malformed_raw_argument_validation_and_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.setenv("VIDEO_EVIDENCE_ALLOW_NETWORK", "true")
    monkeypatch.setattr(
        module,
        "core_pack_url",
        lambda *_args, **_kwargs: pytest.fail("disabled network reached core"),
    )
    arguments = {
        "unexpected": "Bearer private-token",
        "output_dir": "/private/customer/pack",
        "timestamps": [True],
    }

    result = _sdk_call(module, "video_evidence_pack_url", arguments)

    error = _assert_sdk_error(
        result, "video_evidence_pack_url", "NETWORK_DISABLED"
    )
    assert error["message"] == "network access is disabled"
    serialized = json.dumps(result.structured_content, ensure_ascii=False)
    assert "private-token" not in serialized
    assert "/private/customer" not in serialized


def test_sdk_pack_url_enabled_rejects_malformed_raw_arguments_without_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.setenv("VIDEO_EVIDENCE_ALLOW_NETWORK", "1")
    monkeypatch.setattr(
        module,
        "core_pack_url",
        lambda *_args, **_kwargs: pytest.fail("invalid URL arguments reached core"),
    )
    arguments = {
        "url": "https://media.example/video?token=private-token",
        "output_dir": "/private/customer/pack",
        "timestamps": ["1"],
        "unexpected": "private-argv",
    }

    result = _sdk_call(module, "video_evidence_pack_url", arguments)

    error = _assert_sdk_error(result, "video_evidence_pack_url", "INVALID_INPUT")
    assert error["message"] == "invalid input"
    serialized = json.dumps(result.structured_content, ensure_ascii=False)
    assert "media.example" not in serialized
    assert "private-token" not in serialized
    assert "/private/customer" not in serialized
    assert "private-argv" not in serialized


def test_sdk_unknown_tool_protocol_error_does_not_echo_raw_name_or_arguments() -> None:
    module = _module()
    private_name = "unknown-private-token-tool"
    private_path = "/private/customer/input"

    with pytest.raises(Exception) as raised:
        asyncio.run(
            module.server.call_tool(
                private_name,
                {"path": private_path, "authorization": "Bearer private-token"},
            )
        )

    message = str(raised.value)
    assert message == "unknown tool"
    assert private_name not in message
    assert private_path not in message
    assert "private-token" not in message


def test_sdk_list_tools_exposes_closed_exact_input_schemas() -> None:
    module = _module()

    schemas = {
        tool.name: tool.input_schema
        for tool in asyncio.run(module.server.list_tools())
    }

    assert set(schemas) == set(EXPECTED_TOOLS)
    expected_top_level = {
        "video_evidence_doctor": (set(), set()),
        "video_evidence_pack_local": (
            {"video_path", "output_dir", "timestamps"},
            {"video_path", "output_dir", "timestamps"},
        ),
        "video_evidence_import_frames": (
            {
                "frames",
                "output_dir",
                "pack_id",
                "source_locator",
                "created_at",
                "acquisition_method",
                "tools",
                "requested_interval",
            },
            {"frames", "output_dir", "pack_id", "source_locator"},
        ),
        "video_evidence_verify": ({"pack_root"}, {"pack_root"}),
        "video_evidence_generate_handoff": (
            {"pack_root", "output_path", "agent_name"},
            {"pack_root", "output_path"},
        ),
        "video_evidence_pack_url": (
            {"url", "output_dir", "timestamps", "keep_source"},
            {"url", "output_dir", "timestamps"},
        ),
    }
    for name, (properties, required) in expected_top_level.items():
        schema = schemas[name]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema["properties"]) == properties
        assert set(schema["required"]) == required

    for name in ("video_evidence_pack_local", "video_evidence_pack_url"):
        timestamp_schema = schemas[name]["properties"]["timestamps"]
        assert timestamp_schema["type"] == "array"
        assert timestamp_schema["items"] == {"type": "integer", "minimum": 0}
        assert timestamp_schema["minItems"] == 1
        assert timestamp_schema["maxItems"] == 999

    locator_schema = schemas["video_evidence_import_frames"]["properties"][
        "source_locator"
    ]
    assert locator_schema["maxLength"] == 161
    locator_pattern = locator_schema["pattern"]
    assert re.fullmatch(locator_pattern, "fixture:forward-green-001")
    assert re.fullmatch(locator_pattern, "source:sha256:" + "a" * 64)
    for invalid in (
        "https://example.invalid/watch?token=private",
        "relative/private-video.mp4",
        "source:../private",
        "source:item#fragment",
        "token:private-value",
    ):
        assert not re.fullmatch(locator_pattern, invalid)

    frames_schema = schemas["video_evidence_import_frames"]["properties"]["frames"]
    assert frames_schema["type"] == "array"
    assert frames_schema["minItems"] == 1
    assert frames_schema["maxItems"] == 999
    frame_item = frames_schema["items"]
    assert frame_item["type"] == "object"
    assert frame_item["additionalProperties"] is False
    assert set(frame_item["properties"]) == {"path", "timestamp_ms"}
    assert set(frame_item["required"]) == {"path", "timestamp_ms"}
    assert frame_item["properties"]["timestamp_ms"] == {
        "type": "integer",
        "minimum": 0,
    }

    interval_schema = schemas["video_evidence_import_frames"]["properties"][
        "requested_interval"
    ]["anyOf"][0]
    assert interval_schema["type"] == "object"
    assert interval_schema["additionalProperties"] is False
    assert set(interval_schema["properties"]) == {"start_ms", "end_ms"}
    assert set(interval_schema["required"]) == {"start_ms", "end_ms"}

    tools_schema = schemas["video_evidence_import_frames"]["properties"]["tools"][
        "anyOf"
    ][0]
    assert tools_schema["type"] == "object"
    assert tools_schema["additionalProperties"]["type"] == "string"
    assert tools_schema["maxProperties"] == 128


def test_sdk_domain_failures_set_native_error_semantics_for_all_six_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.setenv("VIDEO_EVIDENCE_ALLOW_NETWORK", "1")
    monkeypatch.setattr(
        module,
        "core_doctor",
        lambda: (_ for _ in ()).throw(RuntimeError("private doctor error")),
    )
    monkeypatch.setattr(
        module,
        "core_pack_local",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ValueError("OUTPUT_EXISTS: private local output")
        ),
    )
    monkeypatch.setattr(
        module,
        "core_import_frames",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ValueError("OUTPUT_EXISTS: private import output")
        ),
    )
    monkeypatch.setattr(
        module,
        "core_verify_pack",
        lambda _path: SimpleNamespace(
            ok=False,
            errors=("/private/customer/error",),
            frame_count=0,
            manifest_sha256=None,
        ),
    )
    monkeypatch.setattr(
        module,
        "core_generate_handoff",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ValueError("VERIFICATION_FAILED: private handoff failure")
        ),
    )
    monkeypatch.setattr(
        module,
        "core_pack_url",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ValueError("ACQUISITION_FAILED: private URL failure")
        ),
    )
    frame_path = os.fspath(tmp_path / "frame.png")
    cases = [
        ("video_evidence_doctor", {}, "INTERNAL_ERROR"),
        (
            "video_evidence_pack_local",
            {
                "video_path": os.fspath(tmp_path / "video.mp4"),
                "output_dir": os.fspath(tmp_path / "local-pack"),
                "timestamps": [1],
            },
            "OUTPUT_EXISTS",
        ),
        (
            "video_evidence_import_frames",
            {
                "frames": [{"path": frame_path, "timestamp_ms": 1}],
                "output_dir": os.fspath(tmp_path / "import-pack"),
                "pack_id": "pack-id",
                "source_locator": "opaque",
                "created_at": "2026-08-11T00:00:00Z",
            },
            "OUTPUT_EXISTS",
        ),
        (
            "video_evidence_verify",
            {"pack_root": os.fspath(tmp_path / "verify-pack")},
            "VERIFICATION_FAILED",
        ),
        (
            "video_evidence_generate_handoff",
            {
                "pack_root": os.fspath(tmp_path / "handoff-pack"),
                "output_path": os.fspath(tmp_path / "handoff.md"),
            },
            "VERIFICATION_FAILED",
        ),
        (
            "video_evidence_pack_url",
            {
                "url": "https://media.example/video",
                "output_dir": os.fspath(tmp_path / "url-pack"),
                "timestamps": [1],
            },
            "ACQUISITION_FAILED",
        ),
    ]

    for tool, arguments, code in cases:
        result = _sdk_call(module, tool, arguments)
        _assert_sdk_error(result, tool, code)


def test_sdk_successes_keep_native_nonerror_semantics_for_all_six_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.setenv("VIDEO_EVIDENCE_ALLOW_NETWORK", "1")
    monkeypatch.setattr(module, "core_doctor", lambda: {"python": {"available": True}})
    monkeypatch.setattr(module, "core_pack_local", lambda _v, output, _t: output)
    monkeypatch.setattr(module, "core_import_frames", lambda _f, output, _m: output)
    monkeypatch.setattr(
        module,
        "core_verify_pack",
        lambda _path: SimpleNamespace(
            ok=True,
            errors=(),
            frame_count=1,
            manifest_sha256="a" * 64,
        ),
    )
    monkeypatch.setattr(
        module,
        "core_generate_handoff",
        lambda _pack, output, _agent: output,
    )
    monkeypatch.setattr(
        module,
        "core_pack_url",
        lambda _url, output, _timestamps, **_kwargs: output,
    )
    cases = [
        ("video_evidence_doctor", {}),
        (
            "video_evidence_pack_local",
            {
                "video_path": os.fspath(tmp_path / "video.mp4"),
                "output_dir": os.fspath(tmp_path / "local-pack"),
                "timestamps": [1],
            },
        ),
        (
            "video_evidence_import_frames",
            {
                "frames": [
                    {"path": os.fspath(tmp_path / "frame.png"), "timestamp_ms": 1}
                ],
                "output_dir": os.fspath(tmp_path / "import-pack"),
                "pack_id": "pack-id",
                "source_locator": "opaque",
                "created_at": "2026-08-11T00:00:00Z",
            },
        ),
        (
            "video_evidence_verify",
            {"pack_root": os.fspath(tmp_path / "verify-pack")},
        ),
        (
            "video_evidence_generate_handoff",
            {
                "pack_root": os.fspath(tmp_path / "handoff-pack"),
                "output_path": os.fspath(tmp_path / "handoff.md"),
            },
        ),
        (
            "video_evidence_pack_url",
            {
                "url": "https://media.example/video",
                "output_dir": os.fspath(tmp_path / "url-pack"),
                "timestamps": [1],
            },
        ),
    ]

    for tool, arguments in cases:
        result = _sdk_call(module, tool, arguments)
        _assert_sdk_success(result, tool)
