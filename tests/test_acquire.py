"""Tests for fail-closed local and URL video acquisition."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

import video_evidence.acquire as acquire
from video_evidence.manifest import verify_pack
from video_evidence.pack import FrameInput


_FFMPEG = "/opt/video-tools/ffmpeg"
_YT_DLP = "/opt/video-tools/yt-dlp"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(chunk_type)
    checksum = zlib.crc32(data, checksum)
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", checksum)
    )


def _png_bytes(channel: int = 17) -> bytes:
    width, height = 2, 3
    pixel = bytes((channel, 255 - channel, 127, 255))
    scanlines = b"".join(b"\x00" + pixel * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(scanlines))
        + _png_chunk(b"IEND", b"")
    )


class FakeRunner:
    """Record argument-array subprocess calls and synthesize media outputs."""

    def __init__(
        self,
        *,
        download_action: Callable[[Path, str], None] | None = None,
        extraction_action: Callable[[list[str]], None] | None = None,
        fail_tool: str | None = None,
        fail_returncode: int = 0,
        fail_stderr: Callable[[list[str]], str] | None = None,
        timeout_tool: str | None = None,
    ) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.download_action = download_action or self._default_download
        self.extraction_action = extraction_action or self._default_extraction
        self.fail_tool = fail_tool
        self.fail_returncode = fail_returncode
        self.fail_stderr = fail_stderr
        self.timeout_tool = timeout_tool
        self.temp_roots: list[Path] = []

    @staticmethod
    def _default_download(template: Path, _url: str) -> None:
        Path(str(template).replace("%(ext)s", "mp4")).write_bytes(b"source-media")

    @staticmethod
    def _default_extraction(argv: list[str]) -> None:
        Path(argv[-1]).write_bytes(_png_bytes())

    def __call__(self, args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = list(args)
        self.calls.append((argv, dict(kwargs)))
        tool = Path(argv[0]).name

        if argv[1:] == ["-version"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                "ffmpeg version 7.1.1 /private/build\nconfiguration: hidden\n",
                "",
            )
        if argv[1:] == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, "2026.08.11\nignored\n", "")

        if tool == self.timeout_tool:
            raise subprocess.TimeoutExpired(
                argv,
                kwargs.get("timeout", 1),
                stderr="timeout included a private command argument",
            )

        if tool == self.fail_tool:
            stderr = self.fail_stderr(argv) if self.fail_stderr else "tool failed"
            return subprocess.CompletedProcess(
                argv,
                self.fail_returncode,
                "ignored stdout",
                stderr,
            )

        if tool == "yt-dlp":
            output_index = argv.index("--output") + 1
            template = Path(argv[output_index])
            self.temp_roots.append(template.parent.parent)
            self.download_action(template, argv[-1])
        elif tool == "ffmpeg":
            self.temp_roots.append(Path(argv[-1]).parent.parent)
            self.extraction_action(argv)
        else:  # pragma: no cover - a test assertion with a clearer diagnostic
            raise AssertionError(f"unexpected fake tool: {tool}")
        return subprocess.CompletedProcess(argv, 0, "", "")


def _install_tools(
    monkeypatch: pytest.MonkeyPatch,
    runner: FakeRunner,
    *,
    available: Mapping[str, str | None] | None = None,
) -> list[str]:
    lookups: list[str] = []
    resolved = dict(available or {"ffmpeg": _FFMPEG, "yt-dlp": _YT_DLP})

    def fake_which(name: str) -> str | None:
        lookups.append(name)
        return resolved.get(name)

    monkeypatch.setattr(acquire.shutil, "which", fake_which)
    monkeypatch.setattr(acquire.subprocess, "run", runner)
    monkeypatch.setattr(acquire, "_RUNNER", runner, raising=False)
    monkeypatch.setattr(
        acquire,
        "_DNS_RESOLVER",
        lambda _host, _port, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))
        ],
        raising=False,
    )
    return lookups


def _capturing_importer(
    captured: dict[str, object], *, create_output: bool = True
) -> Callable[[Sequence[FrameInput], Path, Mapping[str, object]], Path]:
    def fake_import(
        inputs: Sequence[FrameInput],
        output_dir: Path,
        metadata: Mapping[str, object],
    ) -> Path:
        captured["inputs"] = tuple(inputs)
        captured["frame_bytes"] = tuple(Path(item.path).read_bytes() for item in inputs)
        captured["frame_paths"] = tuple(Path(item.path) for item in inputs)
        captured["output_dir"] = Path(output_dir)
        captured["metadata"] = json.loads(json.dumps(metadata))
        if create_output:
            Path(output_dir).mkdir()
        return Path(output_dir)

    return fake_import


def _capturing_fd_importer(
    captured: dict[str, object], *, create_output: bool = True
) -> Callable[[Sequence[FrameInput], int, str, Mapping[str, object], Path], Path]:
    def fake_import(
        inputs: Sequence[FrameInput],
        parent_descriptor: int,
        output_name: str,
        metadata: Mapping[str, object],
        display_path: Path,
    ) -> Path:
        captured["inputs"] = tuple(inputs)
        captured["frame_bytes"] = tuple(Path(item.path).read_bytes() for item in inputs)
        captured["frame_paths"] = tuple(Path(item.path) for item in inputs)
        captured["output_dir"] = Path(display_path)
        captured["output_name"] = output_name
        captured["parent_identity"] = (
            os.fstat(parent_descriptor).st_dev,
            os.fstat(parent_descriptor).st_ino,
        )
        captured["metadata"] = json.loads(json.dumps(metadata))
        if create_output:
            os.mkdir(output_name, dir_fd=parent_descriptor)
        return Path(display_path)

    return fake_import


def _assert_safe_subprocess_kwargs(
    kwargs: Mapping[str, object], *, pass_fds: tuple[int, ...]
) -> None:
    assert kwargs["shell"] is False
    assert kwargs["check"] is False
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert isinstance(kwargs["timeout"], (int, float))
    assert 0 < kwargs["timeout"] <= 30
    assert kwargs["pass_fds"] == pass_fds


def _actual_calls(runner: FakeRunner, tool: str) -> list[tuple[list[str], dict[str, Any]]]:
    return [
        (argv, kwargs)
        for argv, kwargs in runner.calls
        if Path(argv[0]).name == tool
        and argv[1:] not in (["-version"], ["--version"])
    ]


def _dns_records(*addresses: str) -> list[tuple[object, ...]]:
    records: list[tuple[object, ...]] = []
    for address in addresses:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        records.append((family, socket.SOCK_STREAM, 6, "", (address, 0)))
    return records


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/video",
        "http://localhost/video",
        "https://youtube.com.evil.example/video",
        "https://evil-youtube.com/video",
    ],
)
def test_url_host_allowlist_rejects_literals_localhost_and_deceptive_suffixes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)
    monkeypatch.delenv("VIDEO_EVIDENCE_ALLOWED_HOSTS", raising=False)
    resolved = False

    def forbidden_resolver(*_args: object, **_kwargs: object) -> list[object]:
        nonlocal resolved
        resolved = True
        raise AssertionError("disallowed host must not reach DNS")

    monkeypatch.setattr(acquire, "_DNS_RESOLVER", forbidden_resolver, raising=False)

    with pytest.raises(ValueError, match="NETWORK_DESTINATION_DENIED") as caught:
        acquire.pack_url(url, tmp_path / "pack", [0], allow_network=True)

    assert url not in str(caught.value)
    assert not resolved
    assert lookups == []
    assert runner.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "https://youtube.com/watch?v=abc",
        "https://www.youtube.com/watch?v=abc",
        "https://youtu.be/abc",
        "https://www.youtube-nocookie.com/embed/abc",
        "https://vimeo.com/123",
        "https://player.vimeo.com/video/123",
    ],
)
def test_default_public_video_host_allowlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    runner = FakeRunner()
    _install_tools(monkeypatch, runner)
    monkeypatch.delenv("VIDEO_EVIDENCE_ALLOWED_HOSTS", raising=False)
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        acquire, "_import_frames_fd", _capturing_fd_importer(captured)
    )

    acquire.pack_url(url, tmp_path / "pack", [0], allow_network=True)

    assert captured["output_dir"] == tmp_path / "pack"


def test_environment_cannot_expand_builtin_provider_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)
    monkeypatch.setenv("VIDEO_EVIDENCE_ALLOWED_HOSTS", "example.com")
    resolved = False

    def forbidden_resolver(*_args: object, **_kwargs: object) -> list[object]:
        nonlocal resolved
        resolved = True
        raise AssertionError("non-provider host must not reach DNS")

    monkeypatch.setattr(acquire, "_DNS_RESOLVER", forbidden_resolver, raising=False)

    with pytest.raises(ValueError, match="NETWORK_DESTINATION_DENIED"):
        acquire.pack_url(
            "https://example.com/video",
            tmp_path / "pack",
            [0],
            allow_network=True,
        )

    assert not resolved
    assert lookups == []
    assert runner.calls == []


@pytest.mark.parametrize(
    "addresses",
    [
        ("127.0.0.1",),
        ("10.0.0.1",),
        ("169.254.1.2",),
        ("224.0.0.1",),
        ("0.0.0.0",),
        ("8.8.8.8", "10.0.0.1"),
        ("2606:4700:4700::1111", "::1"),
    ],
)
def test_url_dns_requires_every_answer_to_be_global(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    addresses: tuple[str, ...],
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)
    monkeypatch.delenv("VIDEO_EVIDENCE_ALLOWED_HOSTS", raising=False)
    monkeypatch.setattr(
        acquire,
        "_DNS_RESOLVER",
        lambda _host, _port, **_kwargs: _dns_records(*addresses),
        raising=False,
    )

    with pytest.raises(ValueError, match="NETWORK_DESTINATION_DENIED"):
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            tmp_path / "pack",
            [0],
            allow_network=True,
        )

    assert lookups == []
    assert runner.calls == []


def test_dns_resolution_timeout_is_bounded_and_precedes_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)
    monkeypatch.delenv("VIDEO_EVIDENCE_ALLOWED_HOSTS", raising=False)
    release = threading.Event()

    def blocked_resolver(*_args: object, **_kwargs: object) -> list[object]:
        release.wait(2)
        return _dns_records("8.8.8.8")

    monkeypatch.setattr(acquire, "_DNS_RESOLVER", blocked_resolver, raising=False)
    monkeypatch.setattr(acquire, "_DNS_TIMEOUT_SECONDS", 0.01, raising=False)
    started = time.monotonic()
    try:
        with pytest.raises(ValueError, match="DNS_RESOLUTION_FAILED"):
            acquire.pack_url(
                "https://www.youtube.com/watch?v=abc",
                tmp_path / "pack",
                [0],
                allow_network=True,
            )
    finally:
        release.set()

    assert time.monotonic() - started < 0.5
    assert lookups == []
    assert runner.calls == []


@pytest.mark.parametrize(
    ("suffix", "payload"),
    [
        (".m3u8", b"binary-looking"),
        (".pls", b"binary-looking"),
        (".txt", b"binary-looking"),
        (".mp4", b"#EXTM3U\nhttps://internal.example/stream"),
        (".mp4", b"ffconcat version 1.0\nfile '/private/movie'"),
        (".mp4", b"[playlist]\nFile1=http://internal.example"),
        (".mp4", b"<ASX><ENTRY href='http://internal.example'/></ASX>"),
    ],
)
def test_local_reference_media_is_rejected_before_any_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
    payload: bytes,
) -> None:
    source = tmp_path / f"source{suffix}"
    source.write_bytes(payload)
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError, match="UNSAFE_MEDIA_REFERENCE"):
        acquire.pack_local(source, tmp_path / "pack", [0])

    assert lookups == []
    assert runner.calls == []


@pytest.mark.parametrize("kind", ["extension", "header"])
def test_downloaded_reference_media_never_reaches_ffmpeg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    def download(template: Path, _url: str) -> None:
        if kind == "extension":
            Path(str(template).replace("%(ext)s", "m3u8")).write_bytes(b"playlist")
        else:
            Path(str(template).replace("%(ext)s", "mp4")).write_bytes(
                b"#EXTM3U\nhttp://internal.example/stream"
            )

    runner = FakeRunner(download_action=download)
    _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError, match="UNSAFE_MEDIA_REFERENCE"):
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            tmp_path / "pack",
            [0],
            allow_network=True,
        )

    assert all(Path(argv[0]).name != "ffmpeg" for argv, _kwargs in runner.calls)


def test_url_rejects_oversized_download_before_ffmpeg_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = 12

    def download(template: Path, _url: str) -> None:
        Path(str(template).replace("%(ext)s", "mp4")).write_bytes(b"x" * (limit + 1))

    runner = FakeRunner(download_action=download)
    _install_tools(monkeypatch, runner)
    monkeypatch.setattr(acquire, "_MAX_DOWNLOAD_BYTES", limit, raising=False)

    with pytest.raises(
        ValueError,
        match=r"^ACQUISITION_FAILED: downloaded source exceeds byte budget$",
    ) as caught:
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            tmp_path / "pack",
            [0],
            allow_network=True,
        )

    assert os.fspath(tmp_path) not in str(caught.value)
    assert _actual_calls(runner, "ffmpeg") == []
    assert not (tmp_path / "pack").exists()
    assert all(not root.exists() for root in runner.temp_roots)


def test_ctime_only_source_mutation_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"unchanged bytes")
    before = source.stat()

    def mutate_ctime(argv: list[str]) -> None:
        os.link(source, tmp_path / "new-hardlink.mp4")
        after = source.stat()
        assert after.st_size == before.st_size
        assert after.st_mtime_ns == before.st_mtime_ns
        assert after.st_ctime_ns != before.st_ctime_ns
        Path(argv[-1]).write_bytes(_png_bytes())

    runner = FakeRunner(extraction_action=mutate_ctime)
    _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError, match="ACQUISITION_FAILED"):
        acquire.pack_local(source, tmp_path / "pack", [0])


def test_production_supervisor_bounds_stdout_and_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acquire, "_RUNNER", None, raising=False)
    script = (
        "import os;"
        "os.write(1,b'A'*200000);"
        "os.write(2,b'B'*200000)"
    )

    result = acquire._invoke([sys.executable, "-c", script])

    assert result.returncode == 0
    assert len(result.stdout.encode()) == 65_536
    assert len(result.stderr.encode()) == 65_536


def test_production_supervisor_hard_limits_downloaded_file_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acquire, "_RUNNER", None, raising=False)
    destination = tmp_path / "streamed-source.mp4"
    limit = 1_024
    script = (
        "from pathlib import Path; import sys; "
        "Path(sys.argv[1]).write_bytes(b'x' * 8192)"
    )

    result = acquire._invoke(
        [sys.executable, "-c", script, os.fspath(destination)],
        file_size_limit=limit,
    )

    assert result.returncode != 0
    assert destination.stat().st_size <= limit


class _TimeoutProcess:
    def __init__(self) -> None:
        self.pid = 42_424
        self.stdout = io.BytesIO(b"noisy output")
        self.stderr = io.BytesIO(b"private failure")
        self.returncode: int | None = None
        self.wait_calls: list[float | None] = []

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        if len(self.wait_calls) == 1:
            raise subprocess.TimeoutExpired(["fake-tool"], timeout)
        self.returncode = -signal.SIGKILL
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode


def test_supervisor_timeout_kills_process_group_and_reaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _TimeoutProcess()
    popen_kwargs: dict[str, object] = {}
    signals: list[tuple[int, int]] = []

    def fake_popen(_args: Sequence[str], **kwargs: object) -> _TimeoutProcess:
        popen_kwargs.update(kwargs)
        return process

    monkeypatch.setattr(acquire, "_RUNNER", None, raising=False)
    monkeypatch.setattr(acquire.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(acquire.os, "killpg", lambda pid, sig: signals.append((pid, sig)))

    with pytest.raises(subprocess.TimeoutExpired):
        acquire._invoke(["fake-tool"])

    assert popen_kwargs["shell"] is False
    assert popen_kwargs["start_new_session"] is True
    assert signals == [
        (process.pid, signal.SIGTERM),
        (process.pid, signal.SIGKILL),
    ]
    assert len(process.wait_calls) >= 2
    assert process.wait_calls[-1] is None


def test_keep_source_parent_swap_and_restore_publishes_pack_and_source_together(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path / "base"
    parent = base / "original"
    moved = base / "moved"
    parent.mkdir(parents=True)
    output = parent / "pack"
    runner = FakeRunner()
    _install_tools(monkeypatch, runner)
    real_import = acquire._import_frames_fd
    decoy_was_empty = False

    def swapping_import(
        inputs: Sequence[FrameInput],
        parent_descriptor: int,
        output_name: str,
        metadata: Mapping[str, object],
        display_path: Path,
    ) -> Path:
        nonlocal decoy_was_empty
        os.rename(parent, moved)
        parent.mkdir()
        try:
            result = real_import(
                inputs,
                parent_descriptor,
                output_name,
                metadata,
                display_path,
            )
            decoy_was_empty = list(parent.iterdir()) == []
            assert (moved / "pack").is_dir()
            assert (moved / "pack.source.mp4").is_file()
            return result
        finally:
            parent.rmdir()
            os.rename(moved, parent)

    monkeypatch.setattr(acquire, "_import_frames_fd", swapping_import)

    result = acquire.pack_url(
        "https://www.youtube.com/watch?v=abc",
        output,
        [0],
        allow_network=True,
        keep_source=True,
    )

    assert result == output
    assert decoy_was_empty
    assert verify_pack(output).ok
    assert (parent / "pack.source.mp4").read_bytes() == b"source-media"
    assert not os.path.lexists(moved)


@pytest.mark.parametrize("replacement", [False, True])
def test_unbound_output_parent_preserves_anchored_pack_and_source_for_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: bool,
) -> None:
    base = tmp_path / "base"
    parent = base / "original"
    moved = base / "moved"
    parent.mkdir(parents=True)
    output = parent / "pack"
    runner = FakeRunner()
    _install_tools(monkeypatch, runner)
    real_import = acquire._import_frames_fd

    def swapping_import(
        inputs: Sequence[FrameInput],
        parent_descriptor: int,
        output_name: str,
        metadata: Mapping[str, object],
        display_path: Path,
    ) -> Path:
        os.rename(parent, moved)
        if replacement:
            parent.mkdir()
        return real_import(
            inputs,
            parent_descriptor,
            output_name,
            metadata,
            display_path,
        )

    monkeypatch.setattr(acquire, "_import_frames_fd", swapping_import)

    with pytest.raises(ValueError, match="OUTPUT_PARENT_UNBOUND"):
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            output,
            [0],
            allow_network=True,
            keep_source=True,
        )

    assert verify_pack(moved / "pack").ok
    assert (moved / "pack.source.mp4").read_bytes() == b"source-media"
    assert not os.path.lexists(parent / "pack")
    assert not os.path.lexists(parent / "pack.source.mp4")


def test_same_url_with_different_media_has_distinct_opaque_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = iter((b"first media bytes", b"second media bytes"))

    def download(template: Path, _url: str) -> None:
        Path(str(template).replace("%(ext)s", "mp4")).write_bytes(next(payloads))

    runner = FakeRunner(download_action=download)
    _install_tools(monkeypatch, runner)
    manifests: list[dict[str, object]] = []

    def capture(
        _inputs: Sequence[FrameInput],
        parent_descriptor: int,
        output_name: str,
        metadata: Mapping[str, object],
        display_path: Path,
    ) -> Path:
        manifests.append(json.loads(json.dumps(metadata)))
        os.mkdir(output_name, dir_fd=parent_descriptor)
        return display_path

    monkeypatch.setattr(acquire, "_import_frames_fd", capture)
    url = "https://www.youtube.com/watch?v=private-video-id"

    for index in range(2):
        acquire.pack_url(
            url,
            tmp_path / f"pack-{index}",
            [0],
            allow_network=True,
        )

    assert manifests[0]["pack_id"] != manifests[1]["pack_id"]
    assert manifests[0]["source"]["locator"] != manifests[1]["source"]["locator"]
    assert "private-video-id" not in json.dumps(manifests)


def test_doctor_reports_python_and_sanitized_tool_versions_without_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)

    report = acquire.doctor()

    assert set(report) == {"python", "ffmpeg", "yt-dlp"}
    assert report["python"] == {
        "available": True,
        "version": acquire.platform.python_version(),
    }
    assert report["ffmpeg"] == {
        "available": True,
        "version": "ffmpeg version 7.1.1 <redacted>",
    }
    assert report["yt-dlp"] == {"available": True, "version": "2026.08.11"}
    assert lookups == ["ffmpeg", "yt-dlp"]
    assert [call[0] for call in runner.calls] == [
        [_FFMPEG, "-version"],
        [_YT_DLP, "--version"],
    ]
    for _argv, kwargs in runner.calls:
        _assert_safe_subprocess_kwargs(kwargs, pass_fds=())
    assert all("http" not in argument for argv, _kwargs in runner.calls for argument in argv)


def test_doctor_does_not_run_missing_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(
        monkeypatch,
        runner,
        available={"ffmpeg": None, "yt-dlp": None},
    )

    report = acquire.doctor()

    assert report["ffmpeg"] == {"available": False, "version": None}
    assert report["yt-dlp"] == {"available": False, "version": None}
    assert lookups == ["ffmpeg", "yt-dlp"]
    assert runner.calls == []


@pytest.mark.parametrize(
    "timestamps",
    [[], [True], [-1], [1.5], [1_000, 1_000], [2_000, 1_000], "1000"],
)
def test_local_timestamps_are_validated_before_files_or_subprocesses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timestamps: object,
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError, match="INVALID_INPUT"):
        acquire.pack_local(
            tmp_path / "missing.mp4",
            tmp_path / "pack",
            timestamps,  # type: ignore[arg-type]
        )

    assert lookups == []
    assert runner.calls == []


@pytest.mark.parametrize(
    "timestamps",
    [[], [False], [-1], [1.5], [1_000, 1_000], [2_000, 1_000], b"1000"],
)
def test_url_timestamps_are_validated_before_dependencies_or_subprocesses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timestamps: object,
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError, match="INVALID_INPUT"):
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            tmp_path / "pack",
            timestamps,  # type: ignore[arg-type]
            allow_network=True,
        )

    assert lookups == []
    assert runner.calls == []


def test_url_network_gate_precedes_dependency_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError, match="NETWORK_DISABLED"):
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            tmp_path / "pack",
            [0],
            allow_network=False,
        )

    assert lookups == []
    assert runner.calls == []


@pytest.mark.parametrize("allow_network", [None, 1, "yes", object()])
def test_url_network_authorization_must_be_literal_true(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allow_network: object,
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError, match="NETWORK_DISABLED"):
        acquire.pack_url(
            "https://example.com/video",
            tmp_path / "pack",
            [0],
            allow_network=allow_network,  # type: ignore[arg-type]
        )

    assert lookups == []
    assert runner.calls == []


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        ("file:///private/movie.mp4", "/private/movie.mp4"),
        ("private:///private/movie.mp4", "/private/movie.mp4"),
        ("https://user:secret@example.com/video", "secret"),
        ("https://example.com/video#private-fragment", "private-fragment"),
        ("https://example.com/white space", "white space"),
        ("https://example.com/control\x00byte", "control"),
        ("HTTPS://example.com/video", "HTTPS"),
        ("https://EXAMPLE.com/video", "EXAMPLE"),
        ("https://example.com/%7euser", "%7euser"),
        ("https://example.com/../video", "../video"),
        ("https://", "https://"),
        ("https://example.com/" + "a" * 2_100, "a" * 100),
    ],
)
def test_url_validation_rejects_unsafe_or_unnormalized_values_without_leakage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    secret: str,
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError, match="INVALID_INPUT") as caught:
        acquire.pack_url(url, tmp_path / "pack", [0], allow_network=True)

    assert secret not in str(caught.value)
    assert lookups == []
    assert runner.calls == []


def test_pack_local_reports_missing_ffmpeg_without_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "video.mp4"
    source.write_bytes(b"video")
    runner = FakeRunner()
    lookups = _install_tools(
        monkeypatch,
        runner,
        available={"ffmpeg": None, "yt-dlp": _YT_DLP},
    )

    with pytest.raises(ValueError, match=r"DEPENDENCY_MISSING: ffmpeg$"):
        acquire.pack_local(source, tmp_path / "pack", [0])

    assert lookups == ["ffmpeg"]
    assert runner.calls == []


def test_pack_url_reports_missing_ytdlp_before_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    lookups = _install_tools(
        monkeypatch,
        runner,
        available={"ffmpeg": _FFMPEG, "yt-dlp": None},
    )

    with pytest.raises(ValueError, match=r"DEPENDENCY_MISSING: yt-dlp$"):
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            tmp_path / "pack",
            [0],
            allow_network=True,
        )

    assert lookups == ["yt-dlp"]
    assert runner.calls == []


@pytest.mark.parametrize(
    "kind", ["missing", "symlink", "dangling_symlink", "directory", "fifo"]
)
def test_pack_local_rejects_nonregular_and_symlink_inputs_before_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    source = tmp_path / "private-source.mp4"
    if kind == "symlink":
        target = tmp_path / "target.mp4"
        target.write_bytes(b"video")
        os.symlink(target, source)
    elif kind == "dangling_symlink":
        os.symlink(tmp_path / "missing-target.mp4", source)
    elif kind == "directory":
        source.mkdir()
    elif kind == "fifo":
        os.mkfifo(source)
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError, match="INVALID_INPUT") as caught:
        acquire.pack_local(source, tmp_path / "pack", [0])

    assert os.fspath(tmp_path) not in str(caught.value)
    assert lookups == []
    assert runner.calls == []


@pytest.mark.skipif(os.name != "posix", reason="fd-backed extraction is POSIX-only")
def test_pack_local_uses_held_fd_exact_ffmpeg_order_and_import_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "private-video-name.mp4"
    source_bytes = b"synthetic-video-source"
    source.write_bytes(source_bytes)
    runner = FakeRunner()
    lookups = _install_tools(monkeypatch, runner)
    captured: dict[str, object] = {}
    monkeypatch.setattr(acquire, "import_frames", _capturing_importer(captured))
    output = tmp_path / "sealed-pack"

    result = acquire.pack_local(source, output, [0, 1_234, 61_005])

    assert result == output
    assert lookups == ["ffmpeg"]
    extraction_calls = _actual_calls(runner, "ffmpeg")
    assert len(extraction_calls) == 3
    seek_values = ["0.000", "1.234", "61.005"]
    for index, ((argv, kwargs), seek) in enumerate(
        zip(extraction_calls, seek_values, strict=True), start=1
    ):
        assert argv[:8] == [
            _FFMPEG,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-protocol_blacklist",
            "http,https,tcp,tls,udp,ftp,sftp,rtmp,rtsp,concat,subfile,crypto,data",
            "-i",
        ]
        assert "-safe" not in argv
        assert re.fullmatch(r"/(?:dev/fd|proc/self/fd)/[0-9]+", argv[8])
        assert argv[9:-1] == [
            "-ss",
            seek,
            "-frames:v",
            "1",
            "-c:v",
            "png",
            "-n",
        ]
        assert Path(argv[-1]).name == f"frame-{index:03d}-{[0, 1234, 61005][index - 1]:012d}.png"
        assert os.fspath(source) not in argv
        passed_fd = int(Path(argv[8]).name)
        _assert_safe_subprocess_kwargs(kwargs, pass_fds=(passed_fd,))

    inputs = captured["inputs"]
    assert isinstance(inputs, tuple)
    assert [item.timestamp_ms for item in inputs] == [0, 1_234, 61_005]
    assert captured["frame_bytes"] == (_png_bytes(),) * 3
    assert captured["output_dir"] == output
    metadata = captured["metadata"]
    assert isinstance(metadata, dict)
    digest = hashlib.sha256(source_bytes).hexdigest()
    assert metadata["source"] == {
        "type": "local_video",
        "locator": f"local:sha256:{digest[:16]}",
        "acquisition_method": "ffmpeg-frame-extraction",
        "tools": {"ffmpeg": "ffmpeg version 7.1.1 <redacted>"},
    }
    assert metadata["pack_id"] == f"local-{digest[:24]}"
    assert metadata["requested_interval"] == {"start_ms": 0, "end_ms": 61_005}
    assert re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z",
        metadata["created_at"],
    )
    assert os.fspath(source.resolve()) not in json.dumps(metadata)
    for path in captured["frame_paths"]:
        assert not Path(path).exists()
    assert all(not root.exists() for root in runner.temp_roots)


@pytest.mark.skipif(os.name != "posix", reason="fd-backed extraction is POSIX-only")
def test_local_fd_path_replacement_uses_open_file_but_fails_ctime_revalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "video.mp4"
    original = b"original-open-file"
    source.write_bytes(original)
    observed: list[bytes] = []

    def replace_path_and_extract(argv: list[str]) -> None:
        replacement = tmp_path / "replacement.mp4"
        replacement.write_bytes(b"attacker replacement")
        os.replace(replacement, source)
        with Path(argv[argv.index("-i") + 1]).open("rb") as stream:
            observed.append(stream.read())
        Path(argv[-1]).write_bytes(_png_bytes())

    runner = FakeRunner(extraction_action=replace_path_and_extract)
    _install_tools(monkeypatch, runner)
    captured: dict[str, object] = {}
    monkeypatch.setattr(acquire, "import_frames", _capturing_importer(captured))

    with pytest.raises(ValueError, match="ACQUISITION_FAILED"):
        acquire.pack_local(source, tmp_path / "pack", [0])

    assert observed == [original]
    assert captured == {}


@pytest.mark.skipif(os.name != "posix", reason="fd-backed extraction is POSIX-only")
def test_local_fd_identity_mutation_fails_before_import_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "private-video.mp4"
    source.write_bytes(b"A" * 32)

    def mutate_open_file(argv: list[str]) -> None:
        source.write_bytes(b"B" * 32)
        Path(argv[-1]).write_bytes(_png_bytes())

    runner = FakeRunner(extraction_action=mutate_open_file)
    _install_tools(monkeypatch, runner)
    imported = False

    def forbidden_import(*_args: object, **_kwargs: object) -> Path:
        nonlocal imported
        imported = True
        raise AssertionError("import_frames must not be called")

    monkeypatch.setattr(acquire, "import_frames", forbidden_import)

    with pytest.raises(ValueError, match="ACQUISITION_FAILED") as caught:
        acquire.pack_local(source, tmp_path / "pack", [0])

    assert not imported
    assert os.fspath(tmp_path) not in str(caught.value)
    assert all(not root.exists() for root in runner.temp_roots)


def test_pack_url_uses_safe_ytdlp_command_opaque_metadata_and_import_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://www.youtube.com/watch?v=abc%20def"
    source_bytes = b"downloaded-media"

    def download(template: Path, received_url: str) -> None:
        assert received_url == url
        Path(str(template).replace("%(ext)s", "webm")).write_bytes(source_bytes)

    runner = FakeRunner(download_action=download)
    lookups = _install_tools(monkeypatch, runner)
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        acquire, "_import_frames_fd", _capturing_fd_importer(captured)
    )
    output = tmp_path / "url-pack"

    result = acquire.pack_url(url, output, [1_000, 2_500], allow_network=True)

    assert result == output
    assert lookups == ["yt-dlp", "ffmpeg"]
    download_calls = _actual_calls(runner, "yt-dlp")
    assert len(download_calls) == 1
    download_argv, download_kwargs = download_calls[0]
    expected_prefix = [
        _YT_DLP,
        "--ignore-config",
        "--no-plugin-dirs",
        "--no-remote-components",
        "--use-extractors",
        "youtube.*,vimeo.*,-generic",
        "--no-playlist",
        "--no-progress",
        "--no-warnings",
        "--no-write-info-json",
        "--no-write-thumbnail",
        "--no-write-subs",
        "--no-write-auto-subs",
        "--no-part",
        "--proxy",
        "",
        "--socket-timeout",
        "10",
        "--retries",
        "0",
        "--fragment-retries",
        "0",
        "--extractor-retries",
        "0",
        "--file-access-retries",
        "0",
        "--no-geo-bypass",
        "--compat-options",
        "no-youtube-channel-redirect",
        "--output",
    ]
    assert download_argv[: len(expected_prefix)] == expected_prefix
    template = Path(download_argv[len(expected_prefix)])
    assert template.name == "source.%(ext)s"
    assert download_argv[len(expected_prefix) + 1 :] == ["--", url]
    assert not any(
        option in download_argv
        for option in ("--cookies", "--cookies-from-browser", "--config-locations")
    )
    assert callable(download_kwargs["preexec_fn"])
    _assert_safe_subprocess_kwargs(download_kwargs, pass_fds=())

    extraction_calls = _actual_calls(runner, "ffmpeg")
    assert [call[0][call[0].index("-ss") + 1] for call in extraction_calls] == [
        "1.000",
        "2.500",
    ]
    assert all(call[0].index("-ss") > call[0].index("-i") for call in extraction_calls)
    assert all(call[0][-2] == "-n" for call in extraction_calls)

    metadata = captured["metadata"]
    assert isinstance(metadata, dict)
    url_digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    media_digest = hashlib.sha256(source_bytes).hexdigest()
    digest = hashlib.sha256(
        f"url:{url_digest}:media:{media_digest}".encode("ascii")
    ).hexdigest()
    assert metadata["source"] == {
        "type": "url",
        "locator": f"url:sha256:{digest[:16]}",
        "acquisition_method": "yt-dlp+ffmpeg-frame-extraction",
        "tools": {
            "yt-dlp": "2026.08.11",
            "ffmpeg": "ffmpeg version 7.1.1 <redacted>",
        },
    }
    assert metadata["pack_id"] == f"url-{digest[:24]}"
    assert metadata["requested_interval"] == {"start_ms": 1_000, "end_ms": 2_500}
    assert url not in json.dumps(metadata)
    assert captured["frame_bytes"] == (_png_bytes(), _png_bytes())
    assert not any(path.name.startswith("source") for path in output.rglob("*"))
    for path in captured["frame_paths"]:
        assert not Path(path).exists()
    assert all(not root.exists() for root in runner.temp_roots)


@pytest.mark.parametrize(
    "kind", ["none", "multiple", "symlink", "directory", "fifo", "traversal", "unsafe_suffix"]
)
def test_url_requires_exactly_one_safe_downloaded_regular_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")

    def unsafe_download(template: Path, _url: str) -> None:
        directory = template.parent
        if kind == "none":
            return
        if kind == "multiple":
            (directory / "source.mp4").write_bytes(b"one")
            (directory / "source.webm").write_bytes(b"two")
        elif kind == "symlink":
            os.symlink(outside, directory / "source.mp4")
        elif kind == "directory":
            (directory / "source.mp4").mkdir()
        elif kind == "fifo":
            os.mkfifo(directory / "source.mp4")
        elif kind == "traversal":
            (directory.parent / "escaped.mp4").write_bytes(b"escaped")
        elif kind == "unsafe_suffix":
            (directory / "source.tar.gz").write_bytes(b"unsafe")

    runner = FakeRunner(download_action=unsafe_download)
    _install_tools(monkeypatch, runner)
    imported = False

    def forbidden_import(*_args: object, **_kwargs: object) -> Path:
        nonlocal imported
        imported = True
        raise AssertionError("unsafe media must not reach import_frames")

    monkeypatch.setattr(acquire, "_import_frames_fd", forbidden_import)

    with pytest.raises(ValueError, match="ACQUISITION_FAILED") as caught:
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            tmp_path / "pack",
            [0],
            allow_network=True,
        )

    assert not imported
    assert os.fspath(tmp_path) not in str(caught.value)
    assert all(not root.exists() for root in runner.temp_roots)


def test_url_subprocess_failure_is_bounded_and_redacts_url_paths_and_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://www.youtube.com/watch?v=private-secret"

    def private_stderr(argv: list[str]) -> str:
        template = argv[argv.index("--output") + 1]
        return (
            f"download failed for {url} at {template} using {_YT_DLP}\x00\n"
            + "x" * 5_000
        )

    runner = FakeRunner(
        fail_tool="yt-dlp",
        fail_returncode=19,
        fail_stderr=private_stderr,
    )
    _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError) as caught:
        acquire.pack_url(url, tmp_path / "pack", [0], allow_network=True)

    message = str(caught.value)
    assert message == "ACQUISITION_FAILED: yt-dlp exited with return code 19"
    assert url not in message
    assert os.fspath(tmp_path) not in message
    assert _YT_DLP not in message
    assert "\x00" not in message
    assert len(message) <= 512
    assert all(not root.exists() for root in runner.temp_roots)


def test_subprocess_timeout_has_stable_marker_without_command_or_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://www.youtube.com/watch?v=private-secret"
    runner = FakeRunner(timeout_tool="yt-dlp")
    _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError) as caught:
        acquire.pack_url(url, tmp_path / "pack", [0], allow_network=True)

    message = str(caught.value)
    assert message == "ACQUISITION_FAILED: yt-dlp timed out"
    assert url not in message
    assert _YT_DLP not in message
    assert os.fspath(tmp_path) not in message
    assert all(not root.exists() for root in runner.temp_roots)


def test_local_ffmpeg_failure_cleans_frames_and_sanitizes_user_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "private-video.mp4"
    source.write_bytes(b"video")
    runner = FakeRunner(
        fail_tool="ffmpeg",
        fail_returncode=23,
        fail_stderr=lambda _argv: f"cannot decode {source}\nsecond line",
    )
    _install_tools(monkeypatch, runner)

    with pytest.raises(ValueError) as caught:
        acquire.pack_local(source, tmp_path / "pack", [0])

    message = str(caught.value)
    assert message == "ACQUISITION_FAILED: ffmpeg exited with return code 23"
    assert os.fspath(source) not in message
    assert os.fspath(tmp_path) not in message
    assert all(not root.exists() for root in runner.temp_roots)


def test_import_frames_failure_is_preserved_and_temporary_frames_are_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "video.mp4"
    source.write_bytes(b"video")
    runner = FakeRunner()
    _install_tools(monkeypatch, runner)
    expected = RuntimeError("import sentinel")
    frame_paths: list[Path] = []

    def failing_import(
        inputs: Sequence[FrameInput],
        _output_dir: Path,
        _metadata: Mapping[str, object],
    ) -> Path:
        frame_paths.extend(Path(item.path) for item in inputs)
        raise expected

    monkeypatch.setattr(acquire, "import_frames", failing_import)

    with pytest.raises(RuntimeError) as caught:
        acquire.pack_local(source, tmp_path / "pack", [0])

    assert caught.value is expected
    assert frame_paths and all(not path.exists() for path in frame_paths)
    assert all(not root.exists() for root in runner.temp_roots)


def test_keep_source_preserves_exclusive_fsynced_copy_adjacent_to_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_bytes = b"retained-downloaded-media"

    def download(template: Path, _url: str) -> None:
        Path(str(template).replace("%(ext)s", "mp4")).write_bytes(source_bytes)

    runner = FakeRunner(download_action=download)
    _install_tools(monkeypatch, runner)
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        acquire, "_import_frames_fd", _capturing_fd_importer(captured)
    )
    output = tmp_path / "pack"

    acquire.pack_url(
        "https://www.youtube.com/watch?v=abc",
        output,
        [0],
        allow_network=True,
        keep_source=True,
    )

    preserved = tmp_path / "pack.source.mp4"
    assert preserved.read_bytes() == source_bytes
    assert stat.S_IMODE(preserved.stat().st_mode) == 0o600
    assert not any(path.name.startswith("source") for path in output.rglob("*"))
    assert all(not root.exists() for root in runner.temp_roots)


@pytest.mark.parametrize("kind", ["regular", "symlink", "dangling_symlink"])
def test_keep_source_collision_fails_before_import_without_clobbering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    output = tmp_path / "pack"
    preserved = tmp_path / "pack.source.mp4"
    target = tmp_path / "target.mp4"
    target.write_bytes(b"target")
    if kind == "regular":
        preserved.write_bytes(b"sentinel")
    elif kind == "symlink":
        os.symlink(target, preserved)
    else:
        os.symlink(tmp_path / "missing.mp4", preserved)
    before = os.lstat(preserved)
    runner = FakeRunner()
    _install_tools(monkeypatch, runner)
    imported = False

    def forbidden_import(*_args: object, **_kwargs: object) -> Path:
        nonlocal imported
        imported = True
        raise AssertionError("collision must precede import_frames")

    monkeypatch.setattr(acquire, "_import_frames_fd", forbidden_import)

    with pytest.raises(ValueError, match="OUTPUT_EXISTS"):
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            output,
            [0],
            allow_network=True,
            keep_source=True,
        )

    after = os.lstat(preserved)
    assert (before.st_dev, before.st_ino, before.st_mode) == (
        after.st_dev,
        after.st_ino,
        after.st_mode,
    )
    assert not imported
    assert not output.exists()
    assert all(not root.exists() for root in runner.temp_roots)


def test_keep_source_copy_failure_removes_owned_partial_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    _install_tools(monkeypatch, runner)
    imported = False

    def fail_copy(_source_fd: int, destination_fd: int) -> None:
        os.write(destination_fd, b"partial")
        raise OSError("copy failed at /private/source")

    def forbidden_import(*_args: object, **_kwargs: object) -> Path:
        nonlocal imported
        imported = True
        raise AssertionError("failed preservation must precede import_frames")

    monkeypatch.setattr(acquire, "_copy_fd_contents", fail_copy)
    monkeypatch.setattr(acquire, "_import_frames_fd", forbidden_import)
    output = tmp_path / "pack"

    with pytest.raises(ValueError, match="ACQUISITION_FAILED") as caught:
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            output,
            [0],
            allow_network=True,
            keep_source=True,
        )

    assert "/private/source" not in str(caught.value)
    assert not os.path.lexists(tmp_path / "pack.source.mp4")
    assert not imported
    assert all(not root.exists() for root in runner.temp_roots)


def test_keep_source_failure_cleanup_uses_retained_output_parent_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    _install_tools(monkeypatch, runner)
    expected = RuntimeError("seal failure")

    parent = tmp_path / "original"
    moved = tmp_path / "moved"
    parent.mkdir()
    output = parent / "pack"

    def failing_import(*_args: object, **_kwargs: object) -> Path:
        os.rename(parent, moved)
        parent.mkdir()
        raise expected

    monkeypatch.setattr(acquire, "_import_frames_fd", failing_import)

    with pytest.raises(RuntimeError) as caught:
        acquire.pack_url(
            "https://www.youtube.com/watch?v=abc",
            output,
            [0],
            allow_network=True,
            keep_source=True,
        )

    assert caught.value is expected
    assert not os.path.lexists(moved / "pack.source.mp4")
    assert not os.path.lexists(parent / "pack.source.mp4")
    assert all(not root.exists() for root in runner.temp_roots)
