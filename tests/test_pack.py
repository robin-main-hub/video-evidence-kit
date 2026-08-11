import dataclasses
import json
import os
import stat
import struct
import traceback
import zlib
from pathlib import Path

import pytest

import video_evidence.manifest as manifest_module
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


def _png_parts() -> tuple[bytes, bytes, bytes]:
    ihdr_data = struct.pack(">IIBBBBB", 2, 3, 8, 6, 0, 0, 0)
    scanlines = b"".join(b"\x00" + bytes((17, 238, 127, 255)) * 2 for _ in range(3))
    return (
        _png_chunk(b"IHDR", ihdr_data),
        _png_chunk(b"IDAT", zlib.compress(scanlines)),
        _png_chunk(b"IEND", b""),
    )


def _corrupt_chunk_crc(payload: bytes, chunk_type: bytes) -> bytes:
    changed = bytearray(payload)
    type_offset = payload.index(chunk_type, 8)
    chunk_length = int.from_bytes(payload[type_offset - 4 : type_offset], "big")
    crc_offset = type_offset + 4 + chunk_length
    changed[crc_offset] ^= 0x01
    return bytes(changed)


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


def _node_snapshot(path: Path) -> tuple[int, int, int, int, tuple[str, ...]]:
    value = path.stat(follow_symlinks=False)
    entries = tuple(sorted(item.name for item in path.iterdir())) if path.is_dir() else ()
    return (
        value.st_dev,
        value.st_ino,
        value.st_mtime_ns,
        value.st_ctime_ns,
        entries,
    )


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


@pytest.mark.parametrize(
    "locator",
    [
        "https://example.invalid/private?token=value",
        "relative/private-video.mp4",
        "source:../private",
        "source:item#fragment",
        "token:private-value",
    ],
)
def test_import_frames_rejects_nonopaque_source_locator_before_artifacts(
    tmp_path: Path, locator: str
) -> None:
    metadata = _metadata()
    metadata["source"] = {**metadata["source"], "locator": locator}
    output = tmp_path / "sealed-pack"

    with pytest.raises(ValueError, match="opaque identifier syntax") as caught:
        import_frames([_single_input(tmp_path)], output, metadata)

    assert locator not in str(caught.value)
    _assert_no_import_paths(output)


def test_private_fd_import_matches_public_import_and_keeps_caller_fd_open(
    tmp_path: Path,
) -> None:
    frame = _single_input(tmp_path)
    anchored_output = tmp_path / "anchored-pack"
    public_output = tmp_path / "public-pack"
    parent_descriptor = os.open(tmp_path, pack_module._directory_flags())
    try:
        result = pack_module._import_frames_fd(
            [frame],
            parent_descriptor,
            anchored_output.name,
            _metadata(),
            anchored_output,
        )

        assert result == anchored_output
        assert stat.S_ISDIR(os.fstat(parent_descriptor).st_mode)
    finally:
        os.close(parent_descriptor)

    assert import_frames([frame], public_output, _metadata()) == public_output
    assert verify_pack(anchored_output).ok
    assert verify_pack(public_output).ok
    assert (anchored_output / "manifest.json").read_bytes() == (
        public_output / "manifest.json"
    ).read_bytes()


def test_private_fd_import_preflight_collision_uses_retained_parent(
    tmp_path: Path,
) -> None:
    frame = _single_input(tmp_path)
    parent = tmp_path / "original"
    moved = tmp_path / "moved"
    parent.mkdir()
    parent_descriptor = os.open(parent, pack_module._directory_flags())
    os.rename(parent, moved)
    parent.mkdir()
    (moved / "anchored-pack").mkdir()
    try:
        with pytest.raises(ValueError, match="OUTPUT_EXISTS"):
            pack_module._import_frames_fd(
                [frame],
                parent_descriptor,
                "anchored-pack",
                _metadata(),
                parent / "anchored-pack",
            )

        assert list(parent.iterdir()) == []
        assert (moved / "anchored-pack").is_dir()
    finally:
        os.close(parent_descriptor)
        parent.rmdir()
        os.rename(moved, parent)


def test_private_fd_import_promotion_collision_uses_retained_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    parent = tmp_path / "original"
    moved = tmp_path / "moved"
    parent.mkdir()
    parent_descriptor = os.open(parent, pack_module._directory_flags())
    os.rename(parent, moved)
    parent.mkdir()
    real_rename = pack_module._rename_noreplace_at
    sentinel = b"anchored promotion collision\n"

    def collide_at_promotion(
        retained_parent: int, source_name: str, destination_name: str
    ) -> None:
        if source_name == "anchored-pack.staging" and destination_name == "anchored-pack":
            os.mkdir(destination_name, mode=0o700, dir_fd=retained_parent)
            destination_descriptor = os.open(
                destination_name,
                pack_module._directory_flags(),
                dir_fd=retained_parent,
            )
            try:
                sentinel_descriptor = os.open(
                    "sentinel",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=destination_descriptor,
                )
                try:
                    os.write(sentinel_descriptor, sentinel)
                finally:
                    os.close(sentinel_descriptor)
            finally:
                os.close(destination_descriptor)
        real_rename(retained_parent, source_name, destination_name)

    monkeypatch.setattr(pack_module, "_rename_noreplace_at", collide_at_promotion)
    try:
        with pytest.raises(ValueError, match="OUTPUT_EXISTS") as caught:
            pack_module._import_frames_fd(
                [frame],
                parent_descriptor,
                "anchored-pack",
                _metadata(),
                parent / "anchored-pack",
            )

        assert list(parent.iterdir()) == []
        assert (moved / "anchored-pack" / "sentinel").read_bytes() == sentinel
        assert verify_pack(moved / "anchored-pack.failed-staging").ok
        assert any("STAGING_QUARANTINED" in note for note in caught.value.__notes__)
    finally:
        os.close(parent_descriptor)
        parent.rmdir()
        os.rename(moved, parent)


def test_private_fd_import_quarantine_collision_uses_retained_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    parent = tmp_path / "original"
    moved = tmp_path / "moved"
    parent.mkdir()
    parent_descriptor = os.open(parent, pack_module._directory_flags())
    os.rename(parent, moved)
    parent.mkdir()
    sentinel = b"anchored quarantine collision\n"

    def fail_with_quarantine_collision(
        _source: object, _destination_descriptor: int
    ) -> None:
        os.mkdir("anchored-pack.failed-staging", mode=0o700, dir_fd=parent_descriptor)
        failed_descriptor = os.open(
            "anchored-pack.failed-staging",
            pack_module._directory_flags(),
            dir_fd=parent_descriptor,
        )
        try:
            sentinel_descriptor = os.open(
                "sentinel",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=failed_descriptor,
            )
            try:
                os.write(sentinel_descriptor, sentinel)
            finally:
                os.close(sentinel_descriptor)
        finally:
            os.close(failed_descriptor)
        raise OSError("injected anchored copy failure")

    monkeypatch.setattr(pack_module, "_copy_fd", fail_with_quarantine_collision)
    try:
        with pytest.raises(OSError, match="injected anchored copy failure") as caught:
            pack_module._import_frames_fd(
                [frame],
                parent_descriptor,
                "anchored-pack",
                _metadata(),
                parent / "anchored-pack",
            )

        assert list(parent.iterdir()) == []
        assert (moved / "anchored-pack.staging").is_dir()
        assert (
            moved / "anchored-pack.failed-staging" / "sentinel"
        ).read_bytes() == sentinel
        assert any("STAGING_PRESERVED" in note for note in caught.value.__notes__)
    finally:
        os.close(parent_descriptor)
        parent.rmdir()
        os.rename(moved, parent)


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


def test_input_failure_trace_does_not_disclose_absolute_source_path(
    tmp_path: Path,
) -> None:
    source = tmp_path / "private-source-name.png"
    output = tmp_path / "sealed-pack"

    with pytest.raises(ValueError) as caught:
        import_frames([FrameInput(source, 1_000)], output, _metadata())

    rendered = "".join(
        traceback.format_exception(
            type(caught.value), caught.value, caught.value.__traceback__
        )
    )
    assert os.fspath(tmp_path) not in rendered
    assert "INVALID_INPUT" in rendered


def test_staging_failure_trace_uses_safe_names_without_absolute_output_path(
    tmp_path: Path,
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "private-output-name"
    metadata = _metadata()
    del metadata["pack_id"]

    with pytest.raises(ValueError) as caught:
        import_frames([frame], output, metadata)

    rendered = "".join(
        traceback.format_exception(
            type(caught.value), caught.value, caught.value.__traceback__
        )
    )
    assert os.fspath(tmp_path) not in rendered
    assert "private-output-name.failed-staging" in rendered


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


@pytest.mark.parametrize(
    ("case", "payload"),
    [
        ("ihdr_only", b"\x89PNG\r\n\x1a\n" + _png_parts()[0]),
        (
            "bad_ihdr_crc",
            _corrupt_chunk_crc(_png_bytes(2, 3, 17), b"IHDR"),
        ),
        (
            "bad_idat_crc",
            _corrupt_chunk_crc(_png_bytes(2, 3, 17), b"IDAT"),
        ),
        (
            "truncated_chunk",
            b"\x89PNG\r\n\x1a\n"
            + _png_parts()[0]
            + (10).to_bytes(4, "big")
            + b"IDATabc",
        ),
        (
            "missing_idat",
            b"\x89PNG\r\n\x1a\n" + _png_parts()[0] + _png_parts()[2],
        ),
        (
            "missing_iend",
            b"\x89PNG\r\n\x1a\n" + _png_parts()[0] + _png_parts()[1],
        ),
        ("trailing_data", _png_bytes(2, 3, 17) + b"trailing"),
        (
            "nonempty_iend",
            b"\x89PNG\r\n\x1a\n"
            + _png_parts()[0]
            + _png_parts()[1]
            + _png_chunk(b"IEND", b"x"),
        ),
        (
            "unbounded_chunk",
            b"\x89PNG\r\n\x1a\n"
            + _png_parts()[0]
            + (0xFFFF_FFFF).to_bytes(4, "big")
            + b"IDAT",
        ),
    ],
)
def test_import_frames_requires_complete_crc_valid_png_before_staging(
    tmp_path: Path, case: str, payload: bytes
) -> None:
    source = tmp_path / f"{case}.png"
    source.write_bytes(payload)
    output = tmp_path / "sealed-pack"

    with pytest.raises(ValueError, match="PNG|chunk|CRC|IDAT|IEND|trailing"):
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
    real_verify = pack_module.verify_pack
    verified_inodes: list[tuple[int, int]] = []

    def track_verify(descriptor: int) -> VerificationReport:
        value = os.fstat(descriptor)
        verified_inodes.append((value.st_dev, value.st_ino))
        return real_verify(descriptor)

    monkeypatch.setattr(pack_module, "verify_pack", track_verify)

    import_frames([frame], output, _metadata())

    assert len(verified_inodes) == 2
    assert verified_inodes[0] == verified_inodes[1]


def test_staging_path_swap_before_population_never_mutates_substitute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    displaced = tmp_path / "anchored-original"
    sentinel = b"substitute must stay untouched\n"
    real_populate = pack_module._populate_staging
    snapshots: list[tuple[int, int, int, int, tuple[str, ...]]] = []

    def swap_then_populate(*args: object, **kwargs: object) -> object:
        os.rename(staging, displaced)
        staging.mkdir(mode=0o711)
        (staging / "sentinel").write_bytes(sentinel)
        snapshots.append(_node_snapshot(staging))
        result = real_populate(*args, **kwargs)
        snapshots.append(_node_snapshot(staging))
        return result

    monkeypatch.setattr(pack_module, "_populate_staging", swap_then_populate)

    with pytest.raises(Exception):
        import_frames([frame], output, _metadata())

    assert snapshots[0] == snapshots[1]
    assert staging.is_dir()
    assert (staging / "sentinel").read_bytes() == sentinel
    assert not displaced.exists()
    assert verify_pack(failed).ok
    assert not os.path.lexists(output)


def test_staging_symlink_swap_during_manifest_build_keeps_target_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    displaced = tmp_path / "anchored-original"
    target = tmp_path / "substitute-target"
    target.mkdir(mode=0o711)
    sentinel = b"symlink target must stay untouched\n"
    (target / "sentinel").write_bytes(sentinel)
    before = _node_snapshot(target)
    real_copy_source = manifest_module._copy_source
    swapped = False

    def swap_during_build(value: object) -> dict[str, object]:
        nonlocal swapped
        if not swapped:
            swapped = True
            os.rename(staging, displaced)
            os.symlink(target, staging)
        return real_copy_source(value)

    monkeypatch.setattr(manifest_module, "_copy_source", swap_during_build)

    with pytest.raises(Exception):
        import_frames([frame], output, _metadata())

    assert staging.is_symlink()
    assert _node_snapshot(target) == before
    assert (target / "sentinel").read_bytes() == sentinel
    assert not displaced.exists()
    assert verify_pack(failed).ok
    assert not os.path.lexists(output)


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


def test_partial_copy_failure_fsyncs_file_and_directories_around_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    real_fsync = os.fsync
    copy_started = False
    events: list[str] = []

    def descriptor_kind(descriptor: int) -> str:
        value = os.fstat(descriptor)
        if stat.S_ISREG(value.st_mode):
            return "partial-file"
        names = set(os.listdir(descriptor))
        if any(name.startswith("F001-") for name in names):
            return "frames"
        if "frames" in names:
            return "staging"
        return "parent"

    def partial_copy(source: object, destination_descriptor: int) -> None:
        nonlocal copy_started
        os.write(destination_descriptor, b"partial evidence")
        copy_started = True
        raise OSError("injected partial copy failure")

    def track_fsync(descriptor: int) -> None:
        if copy_started:
            events.append(descriptor_kind(descriptor))
        real_fsync(descriptor)

    monkeypatch.setattr(pack_module, "_copy_fd", partial_copy)
    monkeypatch.setattr(os, "fsync", track_fsync)

    with pytest.raises(OSError, match="injected partial copy failure"):
        import_frames([frame], output, _metadata())

    assert events[:3] == ["partial-file", "frames", "staging"]
    assert events.count("frames") >= 2
    assert events.count("parent") >= 2
    assert not os.path.lexists(output)
    assert not os.path.lexists(staging)
    assert failed.is_dir()


@pytest.mark.parametrize(
    ("failed_kind", "expected_code"),
    [
        ("partial-file", "PARTIAL_OUTPUT_FSYNC_FAILED"),
        ("frames", "PARTIAL_FRAMES_FSYNC_FAILED"),
    ],
)
def test_partial_copy_durability_failure_is_reported_and_quarantine_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_kind: str,
    expected_code: str,
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    real_fsync = os.fsync
    copy_started = False
    injected = False

    def descriptor_kind(descriptor: int) -> str:
        value = os.fstat(descriptor)
        if stat.S_ISREG(value.st_mode):
            return "partial-file"
        names = set(os.listdir(descriptor))
        if any(name.startswith("F001-") for name in names):
            return "frames"
        if "frames" in names:
            return "staging"
        return "parent"

    def partial_copy(source: object, destination_descriptor: int) -> None:
        nonlocal copy_started
        os.write(destination_descriptor, b"partial evidence")
        copy_started = True
        raise OSError("injected partial copy failure")

    def fail_selected_fsync(descriptor: int) -> None:
        nonlocal injected
        if copy_started and not injected and descriptor_kind(descriptor) == failed_kind:
            injected = True
            raise OSError("injected durability failure")
        real_fsync(descriptor)

    monkeypatch.setattr(pack_module, "_copy_fd", partial_copy)
    monkeypatch.setattr(os, "fsync", fail_selected_fsync)

    with pytest.raises(OSError, match="injected partial copy failure") as caught:
        import_frames([frame], output, _metadata())

    assert injected
    assert failed.is_dir()
    notes = "\n".join(caught.value.__notes__)
    assert expected_code in notes
    assert "DURABILITY_UNCONFIRMED" in notes


def test_promotion_race_never_overwrites_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    real_rename = pack_module._rename_noreplace_at
    sentinel = b"racing writer\n"

    def race_rename(
        parent_descriptor: int, source_name: str, destination_name: str
    ) -> None:
        if source_name == staging.name and destination_name == output.name:
            output.mkdir()
            (output / "sentinel").write_bytes(sentinel)
        real_rename(parent_descriptor, source_name, destination_name)

    monkeypatch.setattr(pack_module, "_rename_noreplace_at", race_rename)

    with pytest.raises((FileExistsError, ValueError), match="exist|OUTPUT_EXISTS"):
        import_frames([frame], output, _metadata())

    assert (output / "sentinel").read_bytes() == sentinel
    assert not os.path.lexists(staging)
    assert failed.is_dir()


def test_promotion_source_swap_is_detected_and_substitute_is_quarantined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    moved = tmp_path / "anchored-moved"
    sentinel = b"substituted promotion source\n"
    real_rename_at = getattr(pack_module, "_rename_noreplace_at", None)

    def race_source(
        parent_descriptor: int, source_name: str, destination_name: str
    ) -> None:
        assert real_rename_at is not None
        if source_name == staging.name and destination_name == output.name:
            os.rename(
                source_name,
                moved.name,
                src_dir_fd=parent_descriptor,
                dst_dir_fd=parent_descriptor,
            )
            os.mkdir(source_name, mode=0o700, dir_fd=parent_descriptor)
            (staging / "sentinel").write_bytes(sentinel)
        real_rename_at(parent_descriptor, source_name, destination_name)

    monkeypatch.setattr(
        pack_module, "_rename_noreplace_at", race_source, raising=False
    )

    with pytest.raises(ValueError, match="PROMOTION_SOURCE_MISMATCH") as caught:
        import_frames([frame], output, _metadata())

    assert not os.path.lexists(output)
    assert (failed / "sentinel").read_bytes() == sentinel
    assert verify_pack(moved).ok
    notes = "\n".join(caught.value.__notes__)
    assert "FINAL_QUARANTINED" in notes
    assert "ANCHORED_STAGING: anchored-moved" in notes


def test_promotion_source_swap_with_quarantine_race_reports_final_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    moved = tmp_path / "anchored-moved"
    sentinel = b"substituted promotion source\n"
    real_rename_at = getattr(pack_module, "_rename_noreplace_at", None)

    def race_then_block_quarantine(
        parent_descriptor: int, source_name: str, destination_name: str
    ) -> None:
        assert real_rename_at is not None
        if source_name == staging.name and destination_name == output.name:
            os.rename(
                source_name,
                moved.name,
                src_dir_fd=parent_descriptor,
                dst_dir_fd=parent_descriptor,
            )
            os.mkdir(source_name, mode=0o700, dir_fd=parent_descriptor)
            (staging / "sentinel").write_bytes(sentinel)
            real_rename_at(parent_descriptor, source_name, destination_name)
            return
        if source_name == output.name and destination_name == failed.name:
            failed.write_bytes(b"quarantine race\n")
        real_rename_at(parent_descriptor, source_name, destination_name)

    monkeypatch.setattr(
        pack_module,
        "_rename_noreplace_at",
        race_then_block_quarantine,
        raising=False,
    )

    with pytest.raises(ValueError, match="PROMOTION_SOURCE_MISMATCH") as caught:
        import_frames([frame], output, _metadata())

    assert (output / "sentinel").read_bytes() == sentinel
    assert failed.read_bytes() == b"quarantine race\n"
    assert verify_pack(moved).ok
    notes = "\n".join(caught.value.__notes__)
    assert "FINAL_RETAINED" in notes
    assert "ANCHORED_STAGING: anchored-moved" in notes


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

    def unavailable(
        parent_descriptor: int, source_name: str, destination_name: str
    ) -> None:
        raise pack_module._NoClobberRenameUnavailable("injected unavailable primitive")

    monkeypatch.setattr(pack_module, "_rename_noreplace_at", unavailable)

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
    real_rename = pack_module._rename_noreplace_at
    sentinel = b"existing quarantine\n"

    def fail_copy(*args: object, **kwargs: object) -> None:
        raise OSError("injected copy failure")

    def race_quarantine(
        parent_descriptor: int, source_name: str, destination_name: str
    ) -> None:
        if source_name == staging.name and destination_name == failed.name:
            failed.write_bytes(sentinel)
        real_rename(parent_descriptor, source_name, destination_name)

    monkeypatch.setattr(pack_module, "_copy_fd", fail_copy)
    monkeypatch.setattr(pack_module, "_rename_noreplace_at", race_quarantine)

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

    real_rename = pack_module._rename_noreplace_at
    real_fsync = os.fsync
    parent_identity: tuple[int, int] | None = None
    quarantine_complete = False
    injected = False

    def fail_copy(*args: object, **kwargs: object) -> None:
        raise OSError("injected copy failure")

    def track_quarantine(
        parent_descriptor: int, source_name: str, destination_name: str
    ) -> None:
        nonlocal parent_identity, quarantine_complete
        real_rename(parent_descriptor, source_name, destination_name)
        if destination_name == failed.name:
            value = os.fstat(parent_descriptor)
            parent_identity = (value.st_dev, value.st_ino)
            quarantine_complete = True

    def fail_post_quarantine_parent_fsync(descriptor: int) -> None:
        nonlocal injected
        value = os.fstat(descriptor)
        identity = (value.st_dev, value.st_ino)
        if quarantine_complete and identity == parent_identity and not injected:
            injected = True
            raise OSError("injected parent fsync failure")
        real_fsync(descriptor)

    monkeypatch.setattr(pack_module, "_copy_fd", fail_copy)
    monkeypatch.setattr(pack_module, "_rename_noreplace_at", track_quarantine)
    monkeypatch.setattr(os, "fsync", fail_post_quarantine_parent_fsync)

    with pytest.raises(OSError, match="injected copy failure") as caught:
        import_frames([frame], output, _metadata())

    assert not os.path.lexists(output)
    assert not os.path.lexists(staging)
    assert failed.is_dir()
    assert injected
    notes = "\n".join(caught.value.__notes__)
    assert "POST_QUARANTINE_PARENT_FSYNC_FAILED" in notes
    assert "STAGING_QUARANTINED" in notes
    assert "DURABILITY_UNCONFIRMED" in notes


def test_post_promotion_verification_failure_quarantines_final_pack(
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

    assert not os.path.lexists(output)
    assert not os.path.lexists(staging)
    assert failed.is_dir()
    assert any("FINAL_QUARANTINED" in note for note in caught.value.__notes__)


def test_post_promotion_quarantine_failure_reports_residual_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _single_input(tmp_path)
    output = tmp_path / "sealed-pack"
    staging, failed = _siblings(output)
    real_verify = pack_module.verify_pack
    real_rename = pack_module._rename_noreplace_at
    verify_calls = 0
    rename_calls = 0

    def fail_second_verify(path: Path) -> VerificationReport:
        nonlocal verify_calls
        verify_calls += 1
        if verify_calls == 2:
            return VerificationReport(False, ("INJECTED_FINAL: failed",), 1, None)
        return real_verify(path)

    def fail_quarantine_rename(
        parent_descriptor: int, source_name: str, destination_name: str
    ) -> None:
        nonlocal rename_calls
        rename_calls += 1
        if rename_calls == 2:
            raise OSError("injected quarantine failure")
        real_rename(parent_descriptor, source_name, destination_name)

    monkeypatch.setattr(pack_module, "verify_pack", fail_second_verify)
    monkeypatch.setattr(pack_module, "_rename_noreplace_at", fail_quarantine_rename)

    with pytest.raises(
        ValueError,
        match="ACQUISITION_FAILED: final output could not be quarantined",
    ) as caught:
        import_frames([frame], output, _metadata())

    assert output.is_dir()
    assert not os.path.lexists(staging)
    assert not os.path.lexists(failed)
    assert caught.value.__cause__ is not None
    assert any("FINAL_RETAINED" in note for note in caught.value.__notes__)
