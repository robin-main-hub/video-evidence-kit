"""Command-line adapter tests."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import video_evidence
import video_evidence.cli as cli
from video_evidence.errors import CliInputError
from video_evidence.manifest import VerificationReport, verify_pack
from video_evidence.pack import FrameInput


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(chunk_type)
    checksum = zlib.crc32(data, checksum)
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", checksum)


def _write_png(path: Path, channel: int = 17) -> None:
    width, height = 2, 3
    pixel = bytes((channel, 255 - channel, 127, 255))
    scanlines = b"".join(b"\x00" + pixel * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(scanlines))
        + _png_chunk(b"IEND", b"")
    )


def _read_json_output(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.endswith("\n")
    payload = json.loads(captured.out)
    assert captured.out == (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    )
    return payload


def _import_argv(first: Path, second: Path, output: Path) -> list[str]:
    return [
        "import-frames",
        "--output",
        os.fspath(output),
        "--pack-id",
        "cli-pack-001",
        "--source-locator",
        "opaque-stage-04",
        "--frame",
        f"1000={first}",
        "--frame",
        f"00:00:02.500={second}",
        "--created-at",
        "2026-08-11T01:02:03Z",
        "--tool",
        "ffmpeg=7=1",
        "--interval-start",
        "500",
        "--interval-end",
        "00:00:03.000",
    ]


def test_package_version() -> None:
    assert video_evidence.__version__ == "0.1.0"


def test_main_is_callable() -> None:
    assert callable(cli.main)


@pytest.mark.parametrize("option", ["--help", "--version"])
def test_top_level_help_and_version_return_success_without_system_exit(
    option: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main([option]) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    if option == "--help":
        assert "{doctor,verify,handoff,import-frames,pack-local,pack-url}" in captured.out
    else:
        assert captured.out == "video-evidence 0.1.0\n"


def test_doctor_json_success_is_exact_sorted_and_newline_terminated(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = {
        "python": {"available": True, "version": "3.11.9"},
        "ffmpeg": {"available": False, "version": None},
    }
    monkeypatch.setattr(cli, "doctor", lambda: report)

    assert cli.main(["doctor", "--json"]) == 0

    payload = _read_json_output(capsys)
    assert payload == {"ok": True, "command": "doctor", "result": report}
    assert set(payload) == {"ok", "command", "result"}


def test_doctor_human_success_is_concise_and_stable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        cli,
        "doctor",
        lambda: {
            "python": {"available": True, "version": "3.11.9"},
            "yt-dlp": {"available": False, "version": None},
        },
    )

    assert cli.main(["doctor"]) == 0

    captured = capsys.readouterr()
    assert captured.out == (
        "doctor: ok\n"
        "python: available (3.11.9)\n"
        "yt-dlp: missing\n"
    )
    assert captured.err == ""


def test_import_verify_and_handoff_use_real_core_and_preserve_metadata(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first = tmp_path / "first.png"
    second = tmp_path / "second=take.png"
    _write_png(first, 17)
    _write_png(second, 29)
    output = tmp_path / "sealed-pack"

    assert cli.main([*_import_argv(first, second, output), "--json"]) == 0
    import_payload = _read_json_output(capsys)
    assert import_payload == {
        "ok": True,
        "command": "import-frames",
        "result": {"output": os.fspath(output)},
    }
    report = verify_pack(output)
    assert report.ok
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert [frame["timestamp_ms"] for frame in manifest["frames"]] == [1_000, 2_500]
    assert manifest["created_at"] == "2026-08-11T01:02:03Z"
    assert manifest["source"] == {
        "type": "existing_frames",
        "locator": "opaque-stage-04",
        "acquisition_method": "video-evidence import-frames",
        "tools": {"ffmpeg": "7=1", "video-evidence": "0.1.0"},
    }
    assert manifest["requested_interval"] == {"start_ms": 500, "end_ms": 3_000}

    assert cli.main(["verify", os.fspath(output), "--json"]) == 0
    verify_payload = _read_json_output(capsys)
    assert verify_payload == {
        "ok": True,
        "command": "verify",
        "result": {
            "frame_count": 2,
            "manifest_sha256": report.manifest_sha256,
        },
    }

    handoff = tmp_path / "handoff.md"
    assert cli.main(
        [
            "handoff",
            os.fspath(output),
            "--output",
            os.fspath(handoff),
            "--agent-name",
            "검증 에이전트",
            "--json",
        ]
    ) == 0
    handoff_payload = _read_json_output(capsys)
    assert handoff_payload == {
        "ok": True,
        "command": "handoff",
        "result": {"output": os.fspath(handoff)},
    }
    assert handoff.is_file()
    assert "검증 에이전트" in handoff.read_text(encoding="utf-8")


def test_import_frames_defaults_and_split_first_for_frame_and_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict[str, object] = {}
    source = tmp_path / "frame=part=one.png"
    output = tmp_path / "output"

    def fake_import(
        frames: tuple[FrameInput, ...],
        output_dir: Path,
        metadata: dict[str, object],
    ) -> Path:
        captured["frames"] = frames
        captured["output"] = output_dir
        captured["metadata"] = metadata
        return output_dir

    monkeypatch.setattr(cli, "import_frames", fake_import)
    monkeypatch.setattr(
        cli,
        "_current_utc_rfc3339",
        lambda: "2026-08-11T11:12:13Z",
        raising=False,
    )

    assert cli.main(
        [
            "import-frames",
            "--output",
            os.fspath(output),
            "--pack-id",
            "default-pack",
            "--source-locator",
            "opaque",
            "--frame",
            f"00:00:01.234={source}",
            "--tool",
            "extractor=version=with=equals",
            "--json",
        ]
    ) == 0
    _read_json_output(capsys)
    assert captured["frames"] == (FrameInput(source, 1_234),)
    assert captured["output"] == output
    assert captured["metadata"] == {
        "pack_id": "default-pack",
        "created_at": "2026-08-11T11:12:13Z",
        "source": {
            "type": "existing_frames",
            "locator": "opaque",
            "acquisition_method": "video-evidence import-frames",
            "tools": {
                "video-evidence": "0.1.0",
                "extractor": "version=with=equals",
            },
        },
        "requested_interval": {"start_ms": 1_234, "end_ms": 1_234},
    }


@pytest.mark.parametrize(
    "forged_tool",
    [
        "video-evidence=99.0-forged",
        "VIDEO-EVIDENCE=99.0-forged",
        "Video-Evidence=99.0-forged",
    ],
)
def test_import_frames_rejects_reserved_provenance_tool_under_nfc_casefold(
    forged_tool: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    called = False

    def fake_import(*_args: object, **_kwargs: object) -> Path:
        nonlocal called
        called = True
        return tmp_path / "should-not-exist"

    monkeypatch.setattr(cli, "import_frames", fake_import)

    assert cli.main(
        [
            "import-frames",
            "--output",
            os.fspath(tmp_path / "pack"),
            "--pack-id",
            "pack-id",
            "--source-locator",
            "opaque",
            "--frame",
            f"1000={tmp_path / 'frame.png'}",
            "--tool",
            forged_tool,
            "--json",
        ]
    ) == 2

    payload = _read_json_output(capsys)
    assert payload["error"]["code"] == "INVALID_INPUT"
    assert "99.0-forged" not in payload["error"]["message"]
    assert called is False


def test_pack_local_parses_both_timestamp_forms_and_forwards_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: list[object] = []
    video = tmp_path / "source.mp4"
    output = tmp_path / "pack"

    def fake_pack_local(
        video_path: Path, output_dir: Path, timestamps: tuple[int, ...]
    ) -> Path:
        captured.extend((video_path, output_dir, timestamps))
        return output_dir

    monkeypatch.setattr(cli, "pack_local", fake_pack_local)

    assert cli.main(
        [
            "pack-local",
            "--video",
            os.fspath(video),
            "--output",
            os.fspath(output),
            "--timestamp",
            "1000",
            "--timestamp",
            "00:00:02.500",
            "--json",
        ]
    ) == 0
    _read_json_output(capsys)
    assert captured == [video, output, (1_000, 2_500)]


@pytest.mark.parametrize(
    ("flags", "allow_network", "keep_source"),
    [([], False, False), (["--allow-network", "--keep-source"], True, True)],
)
def test_pack_url_forwards_network_gate_and_keep_source_exactly(
    flags: list[str],
    allow_network: bool,
    keep_source: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict[str, object] = {}
    output = tmp_path / "pack"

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
            output=output_dir,
            timestamps=timestamps,
            allow_network=allow_network,
            keep_source=keep_source,
        )
        return output_dir

    monkeypatch.setattr(cli, "pack_url", fake_pack_url)

    assert cli.main(
        [
            "pack-url",
            "--url",
            "https://example.invalid/watch?v=opaque",
            "--output",
            os.fspath(output),
            "--timestamp",
            "1234",
            *flags,
            "--json",
        ]
    ) == 0
    _read_json_output(capsys)
    assert captured == {
        "url": "https://example.invalid/watch?v=opaque",
        "output": output,
        "timestamps": (1_234,),
        "allow_network": allow_network,
        "keep_source": keep_source,
    }


def test_handoff_thin_boundary_forwards_optional_agent_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack = tmp_path / "pack"
    output = tmp_path / "handoff.md"
    calls: list[tuple[Path, Path, str | None]] = []

    def fake_handoff(pack_root: Path, output_path: Path, agent_name: str | None) -> Path:
        calls.append((pack_root, output_path, agent_name))
        return output_path

    monkeypatch.setattr(cli, "generate_handoff", fake_handoff)

    assert cli.main(
        [
            "handoff",
            os.fspath(pack),
            "--output",
            os.fspath(output),
            "--agent-name",
            "frame analyst",
            "--json",
        ]
    ) == 0
    _read_json_output(capsys)
    assert calls == [(pack, output, "frame analyst")]


def test_verify_human_success_is_stable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    digest = "a" * 64
    monkeypatch.setattr(
        cli,
        "verify_pack",
        lambda _path: VerificationReport(True, (), 4, digest),
    )

    assert cli.main(["verify", "opaque-pack"]) == 0

    captured = capsys.readouterr()
    assert captured.out == f"verified: frames=4 manifest_sha256={digest}\n"
    assert captured.err == ""


def test_invalid_verification_report_is_verification_failure_without_leakage(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        cli,
        "verify_pack",
        lambda _path: VerificationReport(
            False,
            (
                "FRAME_HASH: /Users/private/evidence.png mismatched "
                "https://example.invalid/?token=secret",
            ),
            1,
            None,
        ),
    )

    assert cli.main(["verify", "/Users/private/pack", "--json"]) == 7

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["command"] == "verify"
    assert payload["error"]["code"] == "VERIFICATION_FAILED"
    assert set(payload) == {"ok", "command", "error"}
    assert "/Users/private" not in captured.out
    assert "https://" not in captured.out
    assert "secret" not in captured.out
    assert "Traceback" not in captured.out + captured.err


def test_malformed_handoff_pack_is_verification_failure_with_real_core(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    malformed_pack = tmp_path / "malformed-pack"
    malformed_pack.mkdir()
    (malformed_pack / "manifest.json").write_text("{}", encoding="utf-8")

    assert cli.main(
        [
            "handoff",
            os.fspath(malformed_pack),
            "--output",
            os.fspath(tmp_path / "handoff.md"),
            "--json",
        ]
    ) == 7

    payload = _read_json_output(capsys)
    assert payload["error"] == {
        "code": "VERIFICATION_FAILED",
        "message": "verification failed",
    }


def test_exact_core_invalid_input_marker_is_wrapped_as_typed_cli_input_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*_args: object, **_kwargs: object) -> Path:
        raise ValueError("INVALID_INPUT: source is missing")

    monkeypatch.setattr(cli, "pack_local", fail)

    assert cli.main(
        [
            "pack-local",
            "--video",
            os.fspath(tmp_path / "missing.mp4"),
            "--output",
            os.fspath(tmp_path / "pack"),
            "--timestamp",
            "1000",
            "--json",
        ]
    ) == 2

    payload = _read_json_output(capsys)
    assert payload["error"]["code"] == "INVALID_INPUT"


@pytest.mark.parametrize(
    "extra",
    [
        ["--pack-id", "unsafe pack id"],
        ["--source-locator", "/Users/private/source.png"],
        ["--source-locator", "https://example.invalid/watch?token=private"],
        ["--source-locator", "relative/private-video.mp4"],
        ["--source-locator", "source:../private"],
        ["--source-locator", "source:item#fragment"],
        ["--source-locator", "token:private-value"],
        ["--acquisition-method", " surrounding whitespace "],
    ],
)
def test_cli_owned_import_metadata_validation_uses_typed_input_errors(
    extra: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    arguments = {
        "--pack-id": "safe-pack",
        "--source-locator": "opaque",
        "--acquisition-method": "frame-import",
    }
    arguments[extra[0]] = extra[1]
    called = False

    def fake_import(*_args: object, **_kwargs: object) -> Path:
        nonlocal called
        called = True
        return tmp_path / "pack"

    monkeypatch.setattr(cli, "import_frames", fake_import)
    argv = [
        "import-frames",
        "--output",
        os.fspath(tmp_path / "pack"),
        "--pack-id",
        arguments["--pack-id"],
        "--source-locator",
        arguments["--source-locator"],
        "--acquisition-method",
        arguments["--acquisition-method"],
        "--frame",
        f"1000={tmp_path / 'frame.png'}",
        "--json",
    ]

    assert cli.main(argv) == 2

    payload = _read_json_output(capsys)
    assert payload["error"]["code"] == "INVALID_INPUT"
    assert extra[1] not in payload["error"]["message"]
    assert called is False


@pytest.mark.parametrize(
    ("error", "code", "exit_code"),
    [
        (CliInputError("bad value"), "INVALID_INPUT", 2),
        (ValueError("OUTPUT_EXISTS: already present"), "OUTPUT_EXISTS", 3),
        (ValueError("DEPENDENCY_MISSING: ffmpeg"), "DEPENDENCY_MISSING", 4),
        (ValueError("NETWORK_DISABLED: authorization required"), "NETWORK_DISABLED", 5),
        (ValueError("ACQUISITION_FAILED: tool failed"), "ACQUISITION_FAILED", 6),
        (ValueError("VERIFICATION_FAILED: pack failed"), "VERIFICATION_FAILED", 7),
        (ValueError("unknown implementation failure"), "INTERNAL_ERROR", 1),
        (TypeError("programming contract violation"), "INTERNAL_ERROR", 1),
        (RuntimeError("unexpected implementation detail"), "INTERNAL_ERROR", 1),
    ],
)
def test_json_errors_have_exact_shape_and_exit_codes(
    error: BaseException,
    code: str,
    exit_code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail() -> dict[str, object]:
        raise error

    monkeypatch.setattr(cli, "doctor", fail)

    assert cli.main(["doctor", "--json"]) == exit_code

    payload = _read_json_output(capsys)
    assert payload["ok"] is False
    assert payload["command"] == "doctor"
    assert payload["error"]["code"] == code
    assert set(payload) == {"ok", "command", "error"}
    assert set(payload["error"]) == {"code", "message"}


def test_internal_error_is_generic_and_never_leaks_traceback_path_url_or_token(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail() -> dict[str, object]:
        raise RuntimeError(
            "boom /Users/private/file https://example.invalid token=top-secret"
        )

    monkeypatch.setattr(cli, "doctor", fail)

    assert cli.main(["doctor", "--json"]) == 1

    captured = capsys.readouterr()
    assert json.loads(captured.out)["error"] == {
        "code": "INTERNAL_ERROR",
        "message": "an internal error occurred",
    }
    for secret in ("/Users/private", "https://", "top-secret", "Traceback"):
        assert secret not in captured.out + captured.err


def test_argparse_error_uses_json_shape_when_json_appears_anywhere(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["--json", "pack-local"]) == 2

    payload = _read_json_output(capsys)
    assert payload["ok"] is False
    assert payload["command"] == "pack-local"
    assert payload["error"] == {
        "code": "INVALID_INPUT",
        "message": "invalid command-line arguments",
    }


def test_argparse_human_error_is_concise_and_main_does_not_raise_system_exit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["pack-local"]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "error: INVALID_INPUT: invalid command-line arguments\n"
    )
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    ("argv", "secret"),
    [
        (
            ["doctor", "--json", "--unknown=https://private.invalid/?token=inline"],
            "inline",
        ),
        (["doctor", "--json", "--opaque", "separate-secret"], "separate-secret"),
        (["doctor", "--json", "opaque-positional-secret"], "opaque-positional-secret"),
        (
            ["--json", "https://private.invalid/positional?token=url-secret"],
            "url-secret",
        ),
        (
            [
                "import-frames",
                "--output",
                "pack",
                "--pack-id",
                "id",
                "--source-locator",
                "opaque-locator-secret",
                "--frame",
                "1000=frame.png",
                "--source-type=forged-choice-secret",
                "--json",
            ],
            "forged-choice-secret",
        ),
    ],
)
def test_argparse_json_errors_never_republish_any_argv_derived_text(
    argv: list[str],
    secret: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(argv) == 2

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["error"] == {
        "code": "INVALID_INPUT",
        "message": "invalid command-line arguments",
    }
    assert secret not in captured.out + captured.err
    assert "https://" not in captured.out + captured.err
    assert "opaque-locator-secret" not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


def test_argparse_human_error_never_republishes_inline_or_separate_values(
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = [
        "doctor",
        "--api-key=inline-secret",
        "--locator",
        "separate-secret",
        "https://private.invalid/?token=url-secret",
    ]

    assert cli.main(argv) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "error: INVALID_INPUT: invalid command-line arguments\n"
    )
    for secret in (
        "inline-secret",
        "separate-secret",
        "url-secret",
        "https://",
        "--api-key",
        "--locator",
    ):
        assert secret not in captured.err


@pytest.mark.parametrize(
    "argv",
    [
        [
            "import-frames",
            "--output",
            "pack",
            "--pack-id",
            "id",
            "--source-locator",
            "opaque",
            "--frame",
            "not-a-timestamp=frame.png",
            "--json",
        ],
        [
            "pack-local",
            "--video",
            "video.mp4",
            "--output",
            "pack",
            "--timestamp",
            "-1",
            "--json",
        ],
        [
            "import-frames",
            "--output",
            "pack",
            "--pack-id",
            "id",
            "--source-locator",
            "opaque",
            "--frame",
            "1000=frame.png",
            "--created-at",
            "not-rfc3339",
            "--json",
        ],
        [
            "import-frames",
            "--output",
            "pack",
            "--pack-id",
            "id",
            "--source-locator",
            "opaque",
            "--frame",
            "1000=frame.png",
            "--tool",
            "missing-separator",
            "--json",
        ],
    ],
)
def test_value_parsing_failures_are_invalid_input(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(argv) == 2

    payload = _read_json_output(capsys)
    assert payload["error"]["code"] == "INVALID_INPUT"


def test_oversized_integer_timestamp_is_typed_invalid_input_not_internal_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    digit_limit = sys.get_int_max_str_digits()
    oversized = "9" * max(10_000, digit_limit + 1)
    called = False

    def fake_pack_local(*_args: object, **_kwargs: object) -> Path:
        nonlocal called
        called = True
        return tmp_path / "pack"

    monkeypatch.setattr(cli, "pack_local", fake_pack_local)

    assert cli.main(
        [
            "pack-local",
            "--video",
            os.fspath(tmp_path / "video.mp4"),
            "--output",
            os.fspath(tmp_path / "pack"),
            "--timestamp",
            oversized,
            "--json",
        ]
    ) == 2

    payload = _read_json_output(capsys)
    assert payload["error"]["code"] == "INVALID_INPUT"
    assert oversized not in payload["error"]["message"]
    assert called is False


@pytest.mark.parametrize("json_output", [False, True])
def test_domain_errors_redact_inline_recognized_option_values_in_all_formats(
    json_output: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    private_values = (
        "inline-output-secret",
        "inline-source-private",
        "inline-frame-secret.png",
        "inline-tool-secret",
        "inline-pack-secret",
        "inline-method-secret",
    )

    def fail(*_args: object, **_kwargs: object) -> Path:
        raise ValueError(
            "ACQUISITION_FAILED: " + " ".join(private_values)
        )

    monkeypatch.setattr(cli, "import_frames", fail)
    argv = [
        "import-frames",
        "--output=inline-output-secret",
        "--pack-id=inline-pack-secret",
        "--source-locator=inline-source-private",
        "--acquisition-method=inline-method-secret",
        "--frame=1000=inline-frame-secret.png",
        "--tool=extractor=inline-tool-secret",
    ]
    if json_output:
        argv.append("--json")

    assert cli.main(argv) == 6

    captured = capsys.readouterr()
    rendered = captured.out + captured.err
    if json_output:
        assert json.loads(captured.out)["error"]["code"] == "ACQUISITION_FAILED"
        assert captured.err == ""
    else:
        assert captured.out == ""
        assert captured.err.startswith("error: ACQUISITION_FAILED: ")
    for value in private_values:
        assert value not in rendered


def test_sensitive_collection_supports_inline_and_separate_value_options() -> None:
    argv = [
        "pack-url",
        "--output=inline-output",
        "--video=inline-video",
        "--url=https://private.invalid/watch?token=inline-url",
        "--source-locator=inline-source",
        "--frame=1000=inline-frame.png",
        "--tool=extractor=inline-tool",
        "--agent-name=inline-agent",
        "--pack-id=inline-pack",
        "--acquisition-method=inline-method",
        "--created-at=2026-08-11T01:02:03Z",
        "--interval-start=1000",
        "--interval-end",
        "2000",
        "--timestamp",
        "3000",
    ]

    sensitive = set(cli._sensitive_values(argv))

    assert {
        "inline-output",
        "inline-video",
        "https://private.invalid/watch?token=inline-url",
        "inline-source",
        "1000=inline-frame.png",
        "inline-frame.png",
        "extractor=inline-tool",
        "inline-tool",
        "inline-agent",
        "inline-pack",
        "inline-method",
        "2026-08-11T01:02:03Z",
        "1000",
        "2000",
        "3000",
    }.issubset(sensitive)


def test_existing_output_maps_to_output_exists_with_real_core(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first = tmp_path / "first.png"
    second = tmp_path / "second=take.png"
    _write_png(first, 17)
    _write_png(second, 29)
    output = tmp_path / "sealed-pack"
    argv = _import_argv(first, second, output)
    assert cli.main(argv) == 0
    capsys.readouterr()

    assert cli.main([*argv, "--json"]) == 3

    payload = _read_json_output(capsys)
    assert payload["error"]["code"] == "OUTPUT_EXISTS"


def test_python_module_entrypoint_smoke() -> None:
    project_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.fspath(project_root / "src")

    result = subprocess.run(
        [sys.executable, "-m", "video_evidence.cli", "--version"],
        cwd=project_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout == "video-evidence 0.1.0\n"
    assert result.stderr == ""
