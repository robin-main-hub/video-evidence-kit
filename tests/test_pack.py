import dataclasses
import json
import os
import stat
import struct
import zlib
from pathlib import Path

import pytest

import video_evidence.pack as pack_module
from video_evidence.manifest import VerificationReport
from video_evidence.manifest import verify_pack
from video_evidence.pack import FrameInput, import_frames


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(chunk_type)
    checksum = zlib.crc32(data, checksum)
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", checksum)


def _png_bytes(width: int, height: int, channel: int) -> bytes:
    pixel = bytes((channel, 255 - channel, 127, 255))
    scanlines = b"".join(b"\x00" + pixel * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(scanlines))
        + _png_chunk(b"IEND", b"")
    )


def _metadata() -> dict[str, object]:
    return {
        "pack_id": "imported-pack-001",
        "created_at": "2026-08-11T01:02:03Z",
        "source": {
            "type": "existing_frames",
            "locator": "caller-supplied-frames",
            "acquisition_method": "frame-import",
            "tools": {"video-evidence-kit": "0.1.0"},
        },
        "requested_interval": {"start_ms": 1_000, "end_ms": 2_500},
    }


def _write_png(path: Path, width: int = 2, height: int = 3, channel: int = 17) -> bytes:
    payload = _png_bytes(width, height, channel)
    path.write_bytes(payload)
    return payload


def _siblings(output: Path) -> tuple[Path, Path]:
    return (
        output.with_name(f"{output.name}.staging"),
        output.with_name(f"{output.name}.failed-staging"),
    )


def _single_input(tmp_path: Path, timestamp_ms: int = 1_000) -> FrameInput:
    source = tmp_path / "source.png"
    _write_png(source)
    return FrameInput(source, timestamp_ms)


def _assert_no_import_paths(output: Path) -> None:
    staging, failed = _siblings(output)
    assert not os.path.lexists(output)
    assert not os.path.lexists(staging)
    assert not os.path.lexists(failed)


def test_frame_input_is_frozen() -> None:
    frame = FrameInput(Path("frame.png"), 1_000)

    with pytest.raises(dataclasses.FrozenInstanceError):
        frame.timestamp_ms = 2_000  # type: ignore[misc]


def test_import_frames_preserves_order_bytes_sources_and_builds_valid_pack(
    tmp_path: Path,
) -> None:
    first = tmp_path / "source-first.png"
    second = tmp_path / "source-second.png"
    first_bytes = _write_png(first, 2, 3, 17)
    second_bytes = _write_png(second, 4, 5, 29)
    first.chmod(0o640)
    second.chmod(0o604)
    before = [
        (path.read_bytes(), stat.S_IMODE(path.stat().st_mode), path.stat().st_mtime_ns)
        for path in (first, second)
    ]
    output = tmp_path / "sealed-pack"

    result = import_frames(
        [FrameInput(first, 1_000), FrameInput(second, 2_500)],
        output,
        _metadata(),
    )

    assert result == output
    assert verify_pack(output).ok
    frame_names = [path.name for path in sorted((output / "frames").iterdir())]
    assert frame_names == ["F001-000000001000.png", "F002-000000002500.png"]
    assert (output / "frames" / frame_names[0]).read_bytes() == first_bytes
    assert (output / "frames" / frame_names[1]).read_bytes() == second_bytes
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert [frame["timestamp_ms"] for frame in manifest["frames"]] == [1_000, 2_500]
    assert [frame["file"] for frame in manifest["frames"]] == [
        "frames/F001-000000001000.png",
        "frames/F002-000000002500.png",
    ]
    manifest_bytes = (output / "manifest.json").read_bytes()
    assert os.fsencode(first.resolve()) not in manifest_bytes
    assert os.fsencode(second.resolve()) not in manifest_bytes
    assert before == [
        (path.read_bytes(), stat.S_IMODE(path.stat().st_mode), path.stat().st_mtime_ns)
        for path in (first, second)
    ]
    assert stat.S_IMODE(output.stat().st_mode) == 0o700
    assert stat.S_IMODE((output / "frames").stat().st_mode) == 0o700
    assert all(
        stat.S_IMODE(path.stat().st_mode) == 0o600
        for path in (output / "frames").iterdir()
    )


def test_import_frames_is_deterministic_across_output_locations(tmp_path: Path) -> None:
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    _write_png(first, 2, 3, 17)
    _write_png(second, 4, 5, 29)
    inputs = [FrameInput(first, 1_000), FrameInput(second, 2_500)]

    first_output = import_frames(inputs, tmp_path / "first-pack", _metadata())
    second_output = import_frames(inputs, tmp_path / "second-pack", _metadata())

    assert (first_output / "manifest.json").read_bytes() == (
        second_output / "manifest.json"
    ).read_bytes()


@pytest.mark.parametrize("existing_name", ["output", "staging", "failed"])
@pytest.mark.parametrize("existing_kind", ["regular", "directory", "dangling_symlink"])
def test_import_frames_rejects_every_existing_destination_node_by_lexists(
    tmp_path: Path, existing_name: str, existing_kind: str
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    target = {"output": output, "staging": staging, "failed": failed}[existing_name]
    if existing_kind == "regular":
        target.write_bytes(b"sentinel")
    elif existing_kind == "directory":
        target.mkdir()
    else:
        os.symlink(tmp_path / "missing-target", target)

    with pytest.raises(ValueError, match="OUTPUT_EXISTS"):
        import_frames([frame], output, _metadata())

    assert os.path.lexists(target)


def test_existing_output_is_rejected_before_input_validation(tmp_path: Path) -> None:
    output = tmp_path / "sealed-pack"
    output.write_bytes(b"sentinel")

    with pytest.raises(ValueError, match="OUTPUT_EXISTS"):
        import_frames([FrameInput(tmp_path / "missing.png", -1)], output, _metadata())

    assert output.read_bytes() == b"sentinel"


def test_import_frames_requires_nonempty_inputs(tmp_path: Path) -> None:
    output = tmp_path / "sealed-pack"

    with pytest.raises(ValueError, match="at least one|nonempty"):
        import_frames([], output, _metadata())

    _assert_no_import_paths(output)


@pytest.mark.parametrize(
    "timestamps",
    [
        [1_000, 1_000],
        [2_000, 1_000],
        [True],
        [-1],
        [1.5],
    ],
)
def test_import_frames_rejects_invalid_timestamps_before_staging(
    tmp_path: Path, timestamps: list[object]
) -> None:
    inputs = []
    for index, timestamp in enumerate(timestamps):
        source = tmp_path / f"source-{index}.png"
        _write_png(source)
        inputs.append(FrameInput(source, timestamp))  # type: ignore[arg-type]
    output = tmp_path / "sealed-pack"

    with pytest.raises(ValueError, match="timestamp|increasing|unique"):
        import_frames(inputs, output, _metadata())

    _assert_no_import_paths(output)


@pytest.mark.parametrize(
    "input_kind",
    [
        "missing",
        "symlink",
        "dangling_symlink",
        "directory",
        "fifo",
        "bad_png",
        "truncated_png",
    ],
)
def test_import_frames_rejects_unsafe_or_invalid_input_before_staging(
    tmp_path: Path, input_kind: str
) -> None:
    source = tmp_path / "source.png"
    if input_kind == "symlink":
        target = tmp_path / "target.png"
        _write_png(target)
        os.symlink(target, source)
    elif input_kind == "dangling_symlink":
        os.symlink(tmp_path / "missing-target.png", source)
    elif input_kind == "directory":
        source.mkdir()
    elif input_kind == "fifo":
        os.mkfifo(source)
    elif input_kind == "bad_png":
        source.write_bytes(b"not a png")
    elif input_kind == "truncated_png":
        source.write_bytes(_png_bytes(2, 3, 17)[:32])
    output = tmp_path / "sealed-pack"

    with pytest.raises(ValueError, match="input|regular|PNG|missing|symlink"):
        import_frames([FrameInput(source, 1_000)], output, _metadata())

    _assert_no_import_paths(output)


def test_invalid_metadata_failure_quarantines_staging(tmp_path: Path) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    metadata = _metadata()
    del metadata["pack_id"]

    with pytest.raises(ValueError, match="pack_id") as caught:
        import_frames([frame], output, metadata)

    assert not os.path.lexists(output)
    assert not os.path.lexists(staging)
    assert failed.is_dir()
    assert any("STAGING_QUARANTINED" in note for note in caught.value.__notes__)


def test_build_manifest_failure_quarantines_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)

    def fail_build(*args: object, **kwargs: object) -> object:
        raise RuntimeError("injected build failure")

    monkeypatch.setattr(pack_module, "build_manifest", fail_build)

    with pytest.raises(RuntimeError, match="injected build failure") as caught:
        import_frames([frame], output, _metadata())

    assert not os.path.lexists(output)
    assert not os.path.lexists(staging)
    assert failed.is_dir()
    assert any("STAGING_QUARANTINED" in note for note in caught.value.__notes__)


def test_explicit_staging_verification_failure_quarantines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    report = VerificationReport(False, ("INJECTED: failed",), 1, None)
    monkeypatch.setattr(pack_module, "verify_pack", lambda path: report)

    with pytest.raises(ValueError, match="INJECTED") as caught:
        import_frames([frame], output, _metadata())

    assert not os.path.lexists(output)
    assert not os.path.lexists(staging)
    assert failed.is_dir()
    assert any("STAGING_QUARANTINED" in note for note in caught.value.__notes__)


def test_import_frames_runs_explicit_verification_before_and_after_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, _ = _siblings(output)
    real_verify = pack_module.verify_pack
    verified_paths: list[Path] = []

    def track_verify(path: Path) -> VerificationReport:
        verified_paths.append(path)
        return real_verify(path)

    monkeypatch.setattr(pack_module, "verify_pack", track_verify)

    import_frames([frame], output, _metadata())

    assert verified_paths == [staging, output]


def test_injected_copy_failure_quarantines_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)

    def fail_copy(*args: object, **kwargs: object) -> None:
        raise OSError("injected copy failure")

    monkeypatch.setattr(pack_module, "_copy_fd", fail_copy)

    with pytest.raises(OSError, match="injected copy failure") as caught:
        import_frames([frame], output, _metadata())

    assert not os.path.lexists(output)
    assert not os.path.lexists(staging)
    assert failed.is_dir()
    assert any("STAGING_QUARANTINED" in note for note in caught.value.__notes__)


def test_promotion_race_never_overwrites_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    real_rename = pack_module._rename_noreplace
    sentinel = b"racing writer\n"

    def race_rename(source: Path, destination: Path) -> None:
        if source == staging and destination == output:
            output.mkdir()
            (output / "sentinel").write_bytes(sentinel)
        real_rename(source, destination)

    monkeypatch.setattr(pack_module, "_rename_noreplace", race_rename)

    with pytest.raises((FileExistsError, ValueError), match="exist|OUTPUT_EXISTS"):
        import_frames([frame], output, _metadata())

    assert (output / "sentinel").read_bytes() == sentinel
    assert not os.path.lexists(staging)
    assert failed.is_dir()


def test_valid_promotion_does_not_use_clobbering_python_renames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"

    def forbid(*args: object, **kwargs: object) -> None:
        raise AssertionError("clobbering rename must not be used")

    monkeypatch.setattr(os, "rename", forbid)
    monkeypatch.setattr(os, "replace", forbid)

    assert import_frames([frame], output, _metadata()) == output


def test_unavailable_safe_rename_leaves_staging_for_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)

    def unavailable(source: Path, destination: Path) -> None:
        raise pack_module._NoClobberRenameUnavailable("injected unavailable primitive")

    monkeypatch.setattr(pack_module, "_rename_noreplace", unavailable)

    with pytest.raises(pack_module._NoClobberRenameUnavailable) as caught:
        import_frames([frame], output, _metadata())

    assert not os.path.lexists(output)
    assert staging.is_dir()
    assert not os.path.lexists(failed)
    assert any("STAGING_PRESERVED" in note for note in caught.value.__notes__)


def test_quarantine_race_never_overwrites_and_leaves_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    real_rename = pack_module._rename_noreplace
    sentinel = b"existing quarantine\n"

    def fail_copy(*args: object, **kwargs: object) -> None:
        raise OSError("injected copy failure")

    def race_quarantine(source: Path, destination: Path) -> None:
        if source == staging and destination == failed:
            failed.write_bytes(sentinel)
        real_rename(source, destination)

    monkeypatch.setattr(pack_module, "_copy_fd", fail_copy)
    monkeypatch.setattr(pack_module, "_rename_noreplace", race_quarantine)

    with pytest.raises(OSError, match="injected copy failure") as caught:
        import_frames([frame], output, _metadata())

    assert not os.path.lexists(output)
    assert staging.is_dir()
    assert failed.read_bytes() == sentinel
    assert any("STAGING_PRESERVED" in note for note in caught.value.__notes__)


def test_quarantine_parent_fsync_failure_reports_failed_staging_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)

    def fail_parent_fsync(path: Path) -> None:
        raise OSError(f"injected parent fsync failure for {path.name}")

    monkeypatch.setattr(pack_module, "_fsync_parent", fail_parent_fsync)

    with pytest.raises(OSError, match="injected parent fsync failure") as caught:
        import_frames([frame], output, _metadata())

    assert not os.path.lexists(output)
    assert not os.path.lexists(staging)
    assert failed.is_dir()
    assert any("STAGING_QUARANTINED" in note for note in caught.value.__notes__)


def test_post_promotion_verification_failure_preserves_final_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    real_verify = pack_module.verify_pack
    calls = 0

    def fail_second_verify(path: Path) -> VerificationReport:
        nonlocal calls
        calls += 1
        if calls == 2:
            return VerificationReport(False, ("INJECTED_FINAL: failed",), 1, None)
        return real_verify(path)

    monkeypatch.setattr(pack_module, "verify_pack", fail_second_verify)

    with pytest.raises(ValueError, match="INJECTED_FINAL") as caught:
        import_frames([frame], output, _metadata())

    assert output.is_dir()
    assert not os.path.lexists(staging)
    assert not os.path.lexists(failed)
    assert any("FINAL_PRESERVED" in note for note in caught.value.__notes__)
