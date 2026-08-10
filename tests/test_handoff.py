import errno
import hashlib
import importlib
import importlib.util
import json
import os
import stat
import struct
import unicodedata
import zlib
from pathlib import Path
from types import ModuleType

import pytest

from video_evidence.manifest import build_manifest


def _handoff_module() -> ModuleType:
    spec = importlib.util.find_spec("video_evidence.handoff")
    assert spec is not None, "video_evidence.handoff must exist"
    return importlib.import_module("video_evidence.handoff")


def _generate_handoff(
    pack_root: Path, output_path: Path, agent_name: str | None = None
) -> Path:
    return _handoff_module().generate_handoff(pack_root, output_path, agent_name)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(chunk_type)
    checksum = zlib.crc32(data, checksum)
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", checksum)


def _write_png(path: Path, width: int, height: int, channel: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pixel = bytes((channel, 255 - channel, 127, 255))
    scanlines = b"".join(b"\x00" + pixel * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(scanlines))
        + _png_chunk(b"IEND", b"")
    )


def _make_pack(
    base: Path, *, include_transcript: bool = False
) -> tuple[Path, dict[str, object]]:
    pack_root = base / "sealed-pack"
    _write_png(pack_root / "frames" / "first.png", 2, 3, 17)
    _write_png(pack_root / "frames" / "second.png", 4, 5, 29)
    transcript = None
    if include_transcript:
        transcript_path = pack_root / "transcript" / "captions.txt"
        transcript_path.parent.mkdir()
        transcript_path.write_text("별도 전사 증거\n", encoding="utf-8")
        transcript = {"path": "transcript/captions.txt", "format": "text/plain"}

    manifest = build_manifest(
        pack_root,
        {
            "pack_id": "handoff-pack-001",
            "created_at": "2026-08-11T01:02:03Z",
            "source": {
                "type": "local_video",
                "locator": "private/source-video.mp4",
                "acquisition_method": "synthetic-test",
                "tools": {"video-evidence-kit": "0.1.0"},
            },
            "requested_interval": {"start_ms": 1_000, "end_ms": 2_500},
        },
        [
            {"path": "frames/first.png", "timestamp_ms": 1_000},
            {"path": "frames/second.png", "timestamp_ms": 2_500},
        ],
        transcript,
    )
    return pack_root, manifest


def _new_output(base: Path, name: str = "handoff.md") -> Path:
    parent = base / "handoffs"
    parent.mkdir(parents=True)
    return parent / name


def _assert_parent_empty(parent: Path) -> None:
    assert list(parent.iterdir()) == []


def test_generate_handoff_module_exists() -> None:
    assert importlib.util.find_spec("video_evidence.handoff") is not None


def test_generate_handoff_pins_manifest_and_complete_ordered_frame_inventory(
    tmp_path: Path,
) -> None:
    pack_root, manifest = _make_pack(tmp_path)
    output = _new_output(tmp_path)
    manifest_payload = (pack_root / "manifest.json").read_bytes()
    manifest_sha256 = hashlib.sha256(manifest_payload).hexdigest()

    result = _generate_handoff(pack_root, output)

    payload = output.read_bytes()
    text = payload.decode("utf-8")
    assert result == output
    assert payload.endswith(b"\n")
    assert f'"manifest_bytes": {len(manifest_payload)}' in text
    assert f'"manifest_sha256": "{manifest_sha256}"' in text
    assert '"pack_id": "handoff-pack-001"' in text
    assert '"pack_locator": "../sealed-pack"' in text
    positions: list[int] = []
    for frame in manifest["frames"]:
        frame_id = frame["id"]
        position = text.index(f'"frame_id": "{frame_id}"')
        positions.append(position)
        assert f'"timestamp": "{frame["timestamp"]}"' in text[position:]
        assert f'"file": "{frame["file"]}"' in text[position:]
        assert f'"bytes": {frame["bytes"]}' in text[position:]
        assert f'"sha256": "{frame["sha256"]}"' in text[position:]
    assert positions == sorted(positions)
    assert "generated_at" not in text
    assert "created_at" not in text


def test_generate_handoff_keeps_declared_transcript_separate(tmp_path: Path) -> None:
    pack_root, manifest = _make_pack(tmp_path, include_transcript=True)
    output = _new_output(tmp_path)

    _generate_handoff(pack_root, output)

    text = output.read_text(encoding="utf-8")
    transcript = manifest["transcript"]
    assert "## 별도 전사 증거 인벤토리" in text
    assert f'"file": "{transcript["file"]}"' in text
    assert f'"format": "{transcript["format"]}"' in text
    assert f'"bytes": {transcript["bytes"]}' in text
    assert f'"sha256": "{transcript["sha256"]}"' in text
    assert "transcript_citations" in text
    assert "프레임 인용과 분리" in text
    assert "시각적 주장과 혼합" in text


def test_generate_handoff_omits_transcript_inventory_when_not_declared(
    tmp_path: Path,
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = _new_output(tmp_path)

    _generate_handoff(pack_root, output)

    text = output.read_text(encoding="utf-8")
    assert "## 별도 전사 증거 인벤토리" not in text
    assert "transcript/captions.txt" not in text
    assert '"transcript_citations": []' in text


def test_generate_handoff_contains_epistemic_prohibitions_and_json_contract(
    tmp_path: Path,
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = _new_output(tmp_path)

    _generate_handoff(pack_root, output)

    text = output.read_text(encoding="utf-8")
    for label in ("observed", "inferred", "unknown"):
        assert label in text
    for phrase in (
        "모든 supplied frame",
        "frame_citations",
        "전사 인용은 프레임 인용과 분리",
        "증거가 불충분",
        "원본 동영상을 시청",
        "원본 동영상에 접근",
        "네트워크",
        "웹",
        "검색",
        "URL 열기",
        "사전 조사",
        "이전 대화",
        "gold answer",
        "표시하지 않은 추론",
        "팩을 수정",
        "읽을 수 없거나",
        "누락",
        "해시가 불일치",
        "COMPLETE",
        "BLOCKED",
        '"status"',
        '"pack_id"',
        '"inspected_frame_ids"',
        '"findings"',
        '"claim"',
        '"epistemic_status"',
        '"frame_citations"',
        '"transcript_citations"',
        '"confidence"',
        '"limitations"',
        '"integrity_receipt"',
        '"manifest_bytes"',
        '"manifest_sha256"',
    ):
        assert phrase in text


def test_generate_handoff_serializes_no_absolute_or_source_paths(tmp_path: Path) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = _new_output(tmp_path)

    _generate_handoff(pack_root.resolve(), output.resolve())

    text = output.read_text(encoding="utf-8")
    assert os.fspath(pack_root.resolve()) not in text
    assert os.fspath(tmp_path.resolve()) not in text
    assert "private/source-video.mp4" not in text
    assert "source-video.mp4" not in text
    assert '"pack_locator": "../sealed-pack"' in text


def test_generate_handoff_is_deterministic_for_normalized_name_and_placement(
    tmp_path: Path,
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    first = _new_output(tmp_path, "first.md")
    second = first.with_name("second.md")
    decomposed = "Cafe\N{COMBINING ACUTE ACCENT} 분석기"
    composed = unicodedata.normalize("NFC", decomposed)

    _generate_handoff(pack_root, first, decomposed)
    _generate_handoff(pack_root, second, composed)

    assert first.read_bytes() == second.read_bytes()
    text = first.read_text(encoding="utf-8")
    assert composed in text
    assert decomposed not in text


@pytest.mark.parametrize(
    "agent_name",
    [
        "",
        " 분석기",
        "분석기 ",
        "분석\n기",
        "분석\x7f기",
        "분석\N{ZERO WIDTH SPACE}기",
        "가" * 81,
    ],
)
def test_generate_handoff_rejects_unsafe_agent_names(
    tmp_path: Path, agent_name: str
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = _new_output(tmp_path)

    with pytest.raises(ValueError, match="agent_name"):
        _generate_handoff(pack_root, output, agent_name)

    assert not os.path.lexists(output)
    _assert_parent_empty(output.parent)


def test_generate_handoff_verifies_invalid_pack_before_output_validation(
    tmp_path: Path,
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    with (pack_root / "frames" / "first.png").open("ab") as stream:
        stream.write(b"tampered")
    output = tmp_path / "missing-parent" / "handoff.md"

    with pytest.raises(ValueError, match="verification"):
        _generate_handoff(pack_root, output)

    assert not output.parent.exists()


def test_generate_handoff_rejects_output_inside_pack(tmp_path: Path) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = pack_root / "handoff.md"

    with pytest.raises(ValueError, match="outside"):
        _generate_handoff(pack_root, output)

    assert not os.path.lexists(output)


@pytest.mark.parametrize("parent_kind", ["missing", "symlink"])
def test_generate_handoff_requires_existing_nonsymlink_parent(
    tmp_path: Path, parent_kind: str
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    parent = tmp_path / "handoffs"
    if parent_kind == "symlink":
        real_parent = tmp_path / "real-handoffs"
        real_parent.mkdir()
        os.symlink(real_parent, parent, target_is_directory=True)
    output = parent / "handoff.md"

    with pytest.raises(ValueError, match="parent"):
        _generate_handoff(pack_root, output)

    assert not os.path.lexists(output)


@pytest.mark.parametrize(
    "existing_kind", ["regular", "directory", "symlink", "dangling_symlink", "fifo"]
)
def test_generate_handoff_never_overwrites_any_existing_output_node(
    tmp_path: Path, existing_kind: str
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = _new_output(tmp_path)
    sentinel = b"existing destination\n"
    external = tmp_path / "external"
    external.write_bytes(sentinel)
    if existing_kind == "regular":
        output.write_bytes(sentinel)
    elif existing_kind == "directory":
        output.mkdir()
    elif existing_kind == "symlink":
        os.symlink(external, output)
    elif existing_kind == "dangling_symlink":
        os.symlink(tmp_path / "missing-target", output)
    else:
        os.mkfifo(output)
    before = os.lstat(output)

    with pytest.raises(ValueError, match="OUTPUT_EXISTS"):
        _generate_handoff(pack_root, output)

    after = os.lstat(output)
    assert (before.st_dev, before.st_ino, before.st_mode) == (
        after.st_dev,
        after.st_ino,
        after.st_mode,
    )
    if existing_kind == "regular":
        assert output.read_bytes() == sentinel
    if existing_kind == "symlink":
        assert external.read_bytes() == sentinel
    assert sorted(path.name for path in output.parent.iterdir()) == [output.name]


def test_generate_handoff_handles_positive_short_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = _new_output(tmp_path)
    module = _handoff_module()
    real_write = os.write
    short_write_count = 0

    def short_write(descriptor: int, data: bytes | memoryview) -> int:
        nonlocal short_write_count
        short_write_count += 1
        size = max(1, len(data) // 3)
        return real_write(descriptor, data[:size])

    monkeypatch.setattr(module.os, "write", short_write)

    _generate_handoff(pack_root, output)

    assert short_write_count > 1
    assert output.read_bytes().decode("utf-8").startswith("# 봉인 증거팩")
    assert sorted(path.name for path in output.parent.iterdir()) == [output.name]


def test_generate_handoff_cleans_temp_when_write_makes_no_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = _new_output(tmp_path)
    module = _handoff_module()
    monkeypatch.setattr(module.os, "write", lambda descriptor, data: 0)

    with pytest.raises(OSError, match="no progress"):
        _generate_handoff(pack_root, output)

    assert not os.path.lexists(output)
    _assert_parent_empty(output.parent)


@pytest.mark.parametrize("failure_call", [1, 2, 3])
def test_generate_handoff_fsync_failures_leave_no_output_or_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_call: int
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = _new_output(tmp_path)
    module = _handoff_module()
    real_fsync = os.fsync
    calls = 0

    def injected_fsync(descriptor: int) -> None:
        nonlocal calls
        calls += 1
        if calls == failure_call:
            raise OSError("injected fsync failure")
        real_fsync(descriptor)

    monkeypatch.setattr(module.os, "fsync", injected_fsync)

    with pytest.raises(OSError, match="injected fsync failure"):
        _generate_handoff(pack_root, output)

    assert not os.path.lexists(output)
    _assert_parent_empty(output.parent)


def test_generate_handoff_link_failure_leaves_no_output_or_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = _new_output(tmp_path)
    module = _handoff_module()

    def fail_link(*args: object, **kwargs: object) -> None:
        raise OSError("injected link failure")

    monkeypatch.setattr(module.os, "link", fail_link)

    with pytest.raises(OSError, match="injected link failure"):
        _generate_handoff(pack_root, output)

    assert not os.path.lexists(output)
    _assert_parent_empty(output.parent)


def test_generate_handoff_eexist_race_preserves_destination_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    output = _new_output(tmp_path)
    module = _handoff_module()
    sentinel = b"racing destination\n"
    real_open = os.open
    real_write = os.write

    def racing_link(
        source: str,
        destination: str,
        *,
        src_dir_fd: int,
        dst_dir_fd: int,
        follow_symlinks: bool,
    ) -> None:
        descriptor = real_open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=dst_dir_fd,
        )
        try:
            assert real_write(descriptor, sentinel) == len(sentinel)
        finally:
            os.close(descriptor)
        raise FileExistsError(errno.EEXIST, "injected destination race")

    monkeypatch.setattr(module.os, "link", racing_link)

    with pytest.raises(ValueError, match="OUTPUT_EXISTS"):
        _generate_handoff(pack_root, output)

    assert output.read_bytes() == sentinel
    assert sorted(path.name for path in output.parent.iterdir()) == [output.name]
