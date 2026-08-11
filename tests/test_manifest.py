import copy
import hashlib
import json
import multiprocessing
import os
import re
import stat
import struct
import zlib
from collections.abc import Callable
from pathlib import Path

import pytest

import video_evidence.manifest as manifest_module
from video_evidence.manifest import (
    VerificationReport,
    build_manifest,
    sha256_file,
    verify_pack,
)


SCHEMA_PATH = (
    Path(__file__).parents[1] / "docs" / "schemas" / "manifest-v1.schema.json"
)
LOCATOR_CASES = [
    ("synthetic-fixtures", True),
    ("fixture:forward-green-001", True),
    ("source:sha256:" + "a" * 64, True),
    ("local:sha256:" + "b" * 16, True),
    ("url:sha256:" + "c" * 8, True),
    ("evidence-source:sha256:" + "d" * 64, True),
    ("archive:provider-neutral_001.v2", True),
    ("relative/video file.mp4", False),
    ("relative\\video.mp4", False),
    ("https://example.com/watch?v=1", False),
    ("https:example.com", False),
    ("source:../private", False),
    ("source:opaque..private", False),
    ("source:%2e%2e%2fprivate", False),
    ("source:item?token=value", False),
    ("source:item#fragment", False),
    ("user:password@example", False),
    ("token:abc12345", False),
    ("source:secret-value", False),
    ("sk-proj-abc12345", False),
    ("source:ghp_abcdefghijklmnopqrstuvwxyz", False),
    ("source:xoxb-privatevalue", False),
    ("github-pat:privatevalue", False),
    ("file:opaque-source", False),
    ("Fixture:forward-green-001", False),
    ("source:sha256:abc", False),
    (" synthetic-fixtures", False),
    ("synthetic-fixtures ", False),
    ("synthetic\nfixtures", False),
    ("synthetic\x7ffixtures", False),
    ("   ", False),
]
TEXT_CASES = [
    ("generated-test-fixtures", True),
    ("generated test fixtures", True),
    ("", False),
    ("   ", False),
    (" padded", False),
    ("padded ", False),
    ("line\nbreak", False),
    ("delete\x7fcharacter", False),
]


class _StatWithCtime:
    def __init__(self, value: os.stat_result, ctime_ns: int) -> None:
        self._value = value
        self.st_ctime_ns = ctime_ns

    def __getattr__(self, name: str) -> object:
        return getattr(self._value, name)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(chunk_type)
    checksum = zlib.crc32(data, checksum)
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", checksum)


def _write_png(path: Path, width: int, height: int, channel: int = 0) -> None:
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


def _metadata() -> dict[str, object]:
    return {
        "pack_id": "synthetic-pack-001",
        "created_at": "2026-08-11T01:02:03Z",
        "source": {
            "type": "existing_frames",
            "locator": "synthetic-fixtures",
            "acquisition_method": "generated-test-fixtures",
            "tools": {"video-evidence-kit": "0.1.0"},
        },
        "requested_interval": {"start_ms": 1_000, "end_ms": 2_500},
    }


def _make_pack(
    tmp_path: Path, *, include_transcript: bool = False
) -> tuple[Path, dict[str, object]]:
    pack_root = tmp_path / "pack"
    _write_png(pack_root / "frames" / "first.png", 2, 3, channel=17)
    _write_png(pack_root / "frames" / "second.png", 4, 5, channel=29)
    transcript = None
    if include_transcript:
        transcript_path = pack_root / "transcript" / "captions.txt"
        transcript_path.parent.mkdir(parents=True)
        transcript_path.write_text("synthetic transcript\n", encoding="utf-8")
        transcript = {
            "path": "transcript/captions.txt",
            "format": "text/plain",
            "included": False,
            "bytes": -1,
            "sha256": "caller-value-must-not-be-trusted",
        }

    manifest = build_manifest(
        pack_root,
        _metadata(),
        [
            {
                "path": "frames/first.png",
                "timestamp_ms": 1_000,
                "id": "caller-id-is-ignored",
                "width": -1,
                "height": -1,
                "bytes": -1,
                "sha256": "caller-value-must-not-be-trusted",
            },
            {"path": "frames/second.png", "timestamp_ms": 2_500},
        ],
        transcript,
    )
    return pack_root, manifest


def _make_unsealed_pack(tmp_path: Path) -> Path:
    pack_root = tmp_path / "pack"
    _write_png(pack_root / "frames" / "only.png", 2, 3, channel=17)
    return pack_root


def _build_manifest_worker(pack_root: str, result_queue: object) -> None:
    try:
        build_manifest(
            Path(pack_root),
            _metadata(),
            [{"path": "frames/only.png", "timestamp_ms": 1_000}],
        )
    except Exception as exc:
        result_queue.put(("error", type(exc).__name__, str(exc)))
    else:
        result_queue.put(("ok", "", ""))


def _write_manifest(pack_root: Path, manifest: object) -> None:
    payload = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False
    )
    (pack_root / "manifest.json").write_text(payload + "\n", encoding="utf-8")


def _mutate_manifest(
    pack_root: Path, mutation: Callable[[dict[str, object]], None]
) -> dict[str, object]:
    manifest = json.loads((pack_root / "manifest.json").read_text(encoding="utf-8"))
    mutation(manifest)
    _write_manifest(pack_root, manifest)
    return manifest


def _assert_error(report: VerificationReport, code: str) -> None:
    assert not report.ok
    assert any(error.startswith(f"{code}:") for error in report.errors), report.errors


def test_build_manifest_derives_values_and_verify_pack_accepts_valid_pack(
    tmp_path: Path,
) -> None:
    pack_root, manifest = _make_pack(tmp_path, include_transcript=True)

    first_path = pack_root / "frames" / "first.png"
    transcript_path = pack_root / "transcript" / "captions.txt"
    assert set(manifest) == {
        "schema_version",
        "pack_id",
        "created_at",
        "source",
        "requested_interval",
        "frames",
        "transcript",
        "verification",
    }
    assert manifest["schema_version"] == "video-evidence-pack-v1"
    assert manifest["frames"] == [
        {
            "id": "F001",
            "timestamp_ms": 1_000,
            "timestamp": "00:00:01.000",
            "file": "frames/first.png",
            "width": 2,
            "height": 3,
            "bytes": first_path.stat().st_size,
            "sha256": hashlib.sha256(first_path.read_bytes()).hexdigest(),
        },
        {
            "id": "F002",
            "timestamp_ms": 2_500,
            "timestamp": "00:00:02.500",
            "file": "frames/second.png",
            "width": 4,
            "height": 5,
            "bytes": (pack_root / "frames" / "second.png").stat().st_size,
            "sha256": sha256_file(pack_root / "frames" / "second.png"),
        },
    ]
    assert manifest["transcript"] == {
        "file": "transcript/captions.txt",
        "format": "text/plain",
        "included": True,
        "bytes": transcript_path.stat().st_size,
        "sha256": sha256_file(transcript_path),
    }
    assert manifest["verification"] == {
        "status": "VERIFIED",
        "verifier_version": "0.1.0",
    }

    report = verify_pack(pack_root)

    assert report == VerificationReport(
        ok=True,
        errors=(),
        frame_count=2,
        manifest_sha256=sha256_file(pack_root / "manifest.json"),
    )
    report.raise_for_errors()


def test_build_manifest_rejects_ihdr_only_fake_png(tmp_path: Path) -> None:
    pack_root = tmp_path / "pack"
    frame_path = pack_root / "frames" / "fake.png"
    frame_path.parent.mkdir(parents=True)
    ihdr_data = struct.pack(">IIBBBBB", 2, 3, 8, 6, 0, 0, 0)
    frame_path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + ihdr_data
        + b"\x00\x00\x00\x00"
    )

    with pytest.raises(ValueError, match="PNG|CRC|IDAT|IEND"):
        build_manifest(
            pack_root,
            _metadata(),
            [{"path": "frames/fake.png", "timestamp_ms": 1_000}],
        )

    assert not (pack_root / "manifest.json").exists()


def test_verify_pack_rejects_ihdr_only_fake_png_even_when_manifest_matches(
    tmp_path: Path,
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    frame_path = pack_root / "frames" / "first.png"
    ihdr_data = struct.pack(">IIBBBBB", 2, 3, 8, 6, 0, 0, 0)
    frame_path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + ihdr_data
        + b"\x00\x00\x00\x00"
    )

    def match_fake_bytes(manifest: dict[str, object]) -> None:
        frame = manifest["frames"][0]
        frame["bytes"] = frame_path.stat().st_size
        frame["sha256"] = hashlib.sha256(frame_path.read_bytes()).hexdigest()

    _mutate_manifest(pack_root, match_fake_bytes)

    _assert_error(verify_pack(pack_root), "FRAME_PNG")


def test_build_manifest_accepts_absolute_input_paths_but_serializes_relatives(
    tmp_path: Path,
) -> None:
    pack_root = tmp_path / "pack"
    frame_path = pack_root / "frames" / "only.png"
    transcript_path = pack_root / "transcript" / "captions.txt"
    _write_png(frame_path, 6, 7)
    transcript_path.parent.mkdir(parents=True)
    transcript_path.write_text("captions\n", encoding="utf-8")

    manifest = build_manifest(
        pack_root,
        _metadata(),
        [{"path": frame_path, "timestamp_ms": 1_000}],
        {"path": transcript_path, "format": "text/plain"},
    )

    assert manifest["frames"][0]["file"] == "frames/only.png"
    assert manifest["transcript"]["file"] == "transcript/captions.txt"
    serialized = (pack_root / "manifest.json").read_text(encoding="utf-8")
    assert str(tmp_path) not in serialized


def test_build_manifest_rejects_bare_png_filename(tmp_path: Path) -> None:
    pack_root = tmp_path / "pack"
    _write_png(pack_root / "frames" / ".png", 1, 1)

    with pytest.raises(ValueError, match="safe direct child"):
        build_manifest(
            pack_root,
            _metadata(),
            [{"path": "frames/.png", "timestamp_ms": 1_000}],
        )

    assert not (pack_root / "manifest.json").exists()


def test_build_manifest_never_serializes_unrecognized_metadata_paths(
    tmp_path: Path,
) -> None:
    pack_root = tmp_path / "pack"
    _write_png(pack_root / "frames" / "only.png", 1, 1)
    metadata = _metadata()
    metadata["temporary_path"] = "/private/tmp/source-video.mp4"
    metadata["credential_path"] = "/Users/example/.config/cookies.txt"
    source = copy.deepcopy(metadata["source"])
    assert isinstance(source, dict)
    source["cookie_path"] = "/Users/example/.config/browser-cookies"
    metadata["source"] = source

    build_manifest(
        pack_root,
        metadata,
        [{"path": "frames/only.png", "timestamp_ms": 1_000}],
    )

    serialized = (pack_root / "manifest.json").read_text(encoding="utf-8")
    assert "temporary_path" not in serialized
    assert "credential_path" not in serialized
    assert "cookie_path" not in serialized
    assert "/private/" not in serialized
    assert "/Users/" not in serialized


@pytest.mark.parametrize(("locator", "valid"), LOCATOR_CASES)
def test_build_manifest_source_locator_matches_shared_string_policy(
    tmp_path: Path, locator: str, valid: bool
) -> None:
    pack_root = _make_unsealed_pack(tmp_path)
    metadata = _metadata()
    metadata["source"] = {**metadata["source"], "locator": locator}

    if valid:
        manifest = build_manifest(
            pack_root,
            metadata,
            [{"path": "frames/only.png", "timestamp_ms": 1_000}],
        )
        assert manifest["source"]["locator"] == locator
    else:
        with pytest.raises(ValueError, match="locator"):
            build_manifest(
                pack_root,
                metadata,
                [{"path": "frames/only.png", "timestamp_ms": 1_000}],
            )


@pytest.mark.parametrize("field", ["acquisition_method", "transcript_format"])
@pytest.mark.parametrize(("value", "valid"), TEXT_CASES)
def test_build_manifest_text_fields_match_shared_string_policy(
    tmp_path: Path, field: str, value: str, valid: bool
) -> None:
    pack_root = _make_unsealed_pack(tmp_path)
    metadata = _metadata()
    transcript = None
    if field == "acquisition_method":
        metadata["source"] = {
            **metadata["source"],
            "acquisition_method": value,
        }
    else:
        transcript_path = pack_root / "transcript" / "captions.txt"
        transcript_path.parent.mkdir()
        transcript_path.write_text("captions\n", encoding="utf-8")
        transcript = {"path": "transcript/captions.txt", "format": value}

    operation = lambda: build_manifest(
        pack_root,
        metadata,
        [{"path": "frames/only.png", "timestamp_ms": 1_000}],
        transcript,
    )
    if valid:
        operation()
    else:
        with pytest.raises(ValueError, match="nonempty"):
            operation()


@pytest.mark.parametrize(
    ("tools", "valid"),
    [
        ({"ffmpeg": "8.0"}, True),
        ({" ffmpeg": "8.0"}, False),
        ({"ffmpeg ": "8.0"}, False),
        ({"ffmpeg": " 8.0"}, False),
        ({"ffmpeg": "8.0\n"}, False),
        ({"": "8.0"}, False),
        ({"ffmpeg": ""}, False),
    ],
)
def test_build_manifest_tool_strings_follow_trimmed_control_free_policy(
    tmp_path: Path, tools: dict[str, str], valid: bool
) -> None:
    pack_root = _make_unsealed_pack(tmp_path)
    metadata = _metadata()
    metadata["source"] = {**metadata["source"], "tools": tools}

    operation = lambda: build_manifest(
        pack_root,
        metadata,
        [{"path": "frames/only.png", "timestamp_ms": 1_000}],
    )
    if valid:
        operation()
    else:
        with pytest.raises(ValueError, match="tools"):
            operation()


def test_build_manifest_is_deterministic_and_writes_canonical_utf8_json(
    tmp_path: Path,
) -> None:
    first_root, first_manifest = _make_pack(tmp_path / "first")
    second_root, second_manifest = _make_pack(tmp_path / "second")
    first_bytes = (first_root / "manifest.json").read_bytes()
    second_bytes = (second_root / "manifest.json").read_bytes()
    expected = (
        json.dumps(
            first_manifest,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")

    assert first_manifest == second_manifest
    assert first_bytes == second_bytes == expected
    assert first_bytes.endswith(b"\n") and not first_bytes.endswith(b"\n\n")


@pytest.mark.parametrize("existing_kind", ["regular", "symlink", "hardlink", "fifo"])
def test_build_manifest_rejects_every_existing_manifest_node_without_blocking(
    tmp_path: Path, existing_kind: str
) -> None:
    pack_root = _make_unsealed_pack(tmp_path)
    manifest_path = pack_root / "manifest.json"
    external = tmp_path / "external-target"
    sentinel = b"external sentinel\n"
    external.write_bytes(sentinel)
    if existing_kind == "regular":
        manifest_path.write_bytes(b"existing manifest\n")
    elif existing_kind == "symlink":
        os.symlink(external, manifest_path)
    elif existing_kind == "hardlink":
        os.link(external, manifest_path)
    else:
        os.mkfifo(manifest_path)

    context = multiprocessing.get_context("fork")
    result_queue = context.Queue()
    process = context.Process(
        target=_build_manifest_worker, args=(str(pack_root), result_queue)
    )
    process.start()
    process.join(timeout=1)
    if process.is_alive():
        process.terminate()
        process.join(timeout=1)
        pytest.fail("build_manifest blocked on an existing manifest node")

    status, _, message = result_queue.get(timeout=1)
    result_queue.close()
    assert status == "error", message
    assert "manifest.json already exists" in message
    assert external.read_bytes() == sentinel
    assert not list(pack_root.glob(".manifest.json.*.tmp"))


def test_build_manifest_publish_race_never_overwrites_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root = _make_unsealed_pack(tmp_path)
    manifest_path = pack_root / "manifest.json"
    external = tmp_path / "racing-target"
    sentinel = b"racing destination must survive\n"
    external.write_bytes(sentinel)
    external_identity = (external.stat().st_dev, external.stat().st_ino)
    real_link = os.link
    real_replace = os.replace
    raced_operation: str | None = None

    def install_racing_destination() -> None:
        if not manifest_path.exists():
            real_link(external, manifest_path)

    def racing_link(source: object, destination: object, **kwargs: object) -> None:
        nonlocal raced_operation
        raced_operation = "link"
        install_racing_destination()
        real_link(source, destination, **kwargs)

    def racing_replace(source: object, destination: object, **kwargs: object) -> None:
        nonlocal raced_operation
        raced_operation = "replace"
        install_racing_destination()
        real_replace(source, destination, **kwargs)

    monkeypatch.setattr(os, "link", racing_link)
    monkeypatch.setattr(os, "replace", racing_replace)

    with pytest.raises(ValueError, match="manifest.json already exists"):
        build_manifest(
            pack_root,
            _metadata(),
            [{"path": "frames/only.png", "timestamp_ms": 1_000}],
        )

    assert raced_operation == "link"
    assert manifest_path.read_bytes() == sentinel
    assert external.read_bytes() == sentinel
    assert (manifest_path.stat().st_dev, manifest_path.stat().st_ino) == external_identity
    assert (external.stat().st_dev, external.stat().st_ino) == external_identity
    assert not list(pack_root.glob(".manifest.json.*.tmp"))


def test_build_manifest_detects_pack_root_path_swap_after_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root = _make_unsealed_pack(tmp_path / "original")
    replacement_root = _make_unsealed_pack(tmp_path / "replacement")
    build_manifest(
        replacement_root,
        _metadata(),
        [{"path": "frames/only.png", "timestamp_ms": 1_000}],
    )
    replacement_manifest = replacement_root / "manifest.json"
    replacement_bytes = replacement_manifest.read_bytes()
    replacement_identity = (
        replacement_manifest.stat().st_dev,
        replacement_manifest.stat().st_ino,
    )
    moved_root = tmp_path / "published-root"
    real_link = os.link
    swapped = False

    def swap_root_after_link(
        source: object, destination: object, **kwargs: object
    ) -> None:
        nonlocal swapped
        real_link(source, destination, **kwargs)
        if not swapped:
            pack_root.rename(moved_root)
            replacement_root.rename(pack_root)
            swapped = True

    monkeypatch.setattr(os, "link", swap_root_after_link)

    with pytest.raises(ValueError, match="PACK_ROOT_REPLACED"):
        build_manifest(
            pack_root,
            _metadata(),
            [{"path": "frames/only.png", "timestamp_ms": 1_000}],
        )

    assert swapped
    assert (pack_root / "manifest.json").read_bytes() == replacement_bytes
    assert (
        (pack_root / "manifest.json").stat().st_dev,
        (pack_root / "manifest.json").stat().st_ino,
    ) == replacement_identity
    assert not (moved_root / "manifest.json").exists()


def test_build_manifest_detects_same_bytes_manifest_inode_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root = _make_unsealed_pack(tmp_path)
    manifest_path = pack_root / "manifest.json"
    replacement_path = pack_root / ".replacement-manifest"
    real_close = os.close
    real_fstat = os.fstat
    replaced = False
    published_identity: tuple[int, int] | None = None
    published_bytes: bytes | None = None

    def replace_manifest_before_verification(file_descriptor: int) -> None:
        nonlocal replaced, published_identity, published_bytes
        if not replaced and manifest_path.exists():
            opened = real_fstat(file_descriptor)
            current = manifest_path.stat()
            if (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino):
                published_identity = (current.st_dev, current.st_ino)
                published_bytes = manifest_path.read_bytes()
                replacement_path.write_bytes(published_bytes)
                os.replace(replacement_path, manifest_path)
                replaced = True
        real_close(file_descriptor)

    monkeypatch.setattr(os, "close", replace_manifest_before_verification)

    with pytest.raises(ValueError, match="PUBLISHED_MANIFEST_IDENTITY"):
        build_manifest(
            pack_root,
            _metadata(),
            [{"path": "frames/only.png", "timestamp_ms": 1_000}],
        )

    assert replaced
    assert published_identity is not None
    assert manifest_path.read_bytes() == published_bytes
    assert (manifest_path.stat().st_dev, manifest_path.stat().st_ino) != published_identity


def test_build_manifest_binds_verification_to_published_manifest_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root = _make_unsealed_pack(tmp_path)
    manifest_path = pack_root / "manifest.json"
    real_close = os.close
    real_fstat = os.fstat
    mutated = False

    def mutate_manifest_before_verification(file_descriptor: int) -> None:
        nonlocal mutated
        if not mutated and manifest_path.exists():
            opened = real_fstat(file_descriptor)
            current = manifest_path.stat()
            if (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino):
                payload = manifest_path.read_bytes()
                changed = payload.replace(
                    b"synthetic-pack-001", b"synthetic-pack-002", 1
                )
                assert len(changed) == len(payload) and changed != payload
                manifest_path.write_bytes(changed)
                os.utime(
                    manifest_path,
                    ns=(current.st_atime_ns, current.st_mtime_ns),
                )
                mutated = True
        real_close(file_descriptor)

    monkeypatch.setattr(os, "close", mutate_manifest_before_verification)

    with pytest.raises(ValueError, match="PUBLISHED_MANIFEST_SHA256"):
        build_manifest(
            pack_root,
            _metadata(),
            [{"path": "frames/only.png", "timestamp_ms": 1_000}],
        )

    assert mutated
    assert not manifest_path.exists()


@pytest.mark.parametrize("dangling", [False, True])
def test_build_manifest_rejects_pack_root_symlink(
    tmp_path: Path, dangling: bool
) -> None:
    target_parent = tmp_path / "target"
    target = target_parent / "pack"
    if not dangling:
        target = _make_unsealed_pack(target_parent)
    linked_root = tmp_path / "linked-pack"
    os.symlink(target, linked_root, target_is_directory=True)

    with pytest.raises(ValueError, match="pack root must not be a symlink"):
        build_manifest(
            linked_root,
            _metadata(),
            [{"path": "frames/only.png", "timestamp_ms": 1_000}],
        )

    assert not (target / "manifest.json").exists()


def test_build_manifest_uses_short_write_loop_fsync_link_and_private_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root = _make_unsealed_pack(tmp_path)
    real_write = os.write
    real_fsync = os.fsync
    real_link = os.link
    write_calls: list[int] = []
    fsync_calls: list[int] = []
    link_calls: list[tuple[object, object]] = []

    def short_write(file_descriptor: int, data: object) -> int:
        write_calls.append(len(data))
        return real_write(file_descriptor, data[:7])

    def tracked_fsync(file_descriptor: int) -> None:
        fsync_calls.append(file_descriptor)
        real_fsync(file_descriptor)

    def tracked_link(source: object, destination: object, **kwargs: object) -> None:
        link_calls.append((source, destination))
        real_link(source, destination, **kwargs)

    monkeypatch.setattr(os, "write", short_write)
    monkeypatch.setattr(os, "fsync", tracked_fsync)
    monkeypatch.setattr(os, "link", tracked_link)

    build_manifest(
        pack_root,
        _metadata(),
        [{"path": "frames/only.png", "timestamp_ms": 1_000}],
    )

    manifest_path = pack_root / "manifest.json"
    assert len(write_calls) > 1
    assert len(fsync_calls) >= 3
    assert link_calls
    assert stat.S_IMODE(manifest_path.stat().st_mode) == 0o600
    assert not list(pack_root.glob(".manifest.json.*.tmp"))


def test_build_manifest_cleans_temporary_file_when_atomic_link_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root = _make_unsealed_pack(tmp_path)

    def fail_link(*args: object, **kwargs: object) -> None:
        raise OSError("synthetic link failure")

    monkeypatch.setattr(os, "link", fail_link)

    with pytest.raises(OSError, match="synthetic link failure"):
        build_manifest(
            pack_root,
            _metadata(),
            [{"path": "frames/only.png", "timestamp_ms": 1_000}],
        )

    assert not (pack_root / "manifest.json").exists()
    assert not list(pack_root.glob(".manifest.json.*.tmp"))


def test_build_manifest_removes_verified_manifest_when_pack_verification_fails(
    tmp_path: Path,
) -> None:
    pack_root = _make_unsealed_pack(tmp_path)
    extra_path = pack_root / "undeclared-extra.txt"
    extra_path.write_text("extra\n", encoding="utf-8")

    with pytest.raises(ValueError, match="UNDECLARED_FILE"):
        build_manifest(
            pack_root,
            _metadata(),
            [{"path": "frames/only.png", "timestamp_ms": 1_000}],
        )

    assert extra_path.read_text(encoding="utf-8") == "extra\n"
    assert not (pack_root / "manifest.json").exists()
    assert not list(pack_root.glob(".manifest.json.*.tmp"))


def test_verify_pack_rejects_noncanonical_manifest_bytes(tmp_path: Path) -> None:
    pack_root, manifest = _make_pack(tmp_path)
    (pack_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )

    _assert_error(verify_pack(pack_root), "MANIFEST_CANONICAL")


def test_manifest_resource_budget_constants_are_public_and_fixed() -> None:
    assert manifest_module.MAX_MANIFEST_BYTES == 1024 * 1024
    assert manifest_module.MAX_TREE_ENTRIES == 4096
    assert manifest_module.MAX_TREE_DEPTH == 4
    assert manifest_module.MAX_ERRORS == 100
    assert manifest_module.MAX_DECLARED_TOTAL_BYTES == 1024 * 1024 * 1024
    assert manifest_module.MAX_FRAMES == 999


def test_verify_pack_rejects_manifest_over_size_budget(tmp_path: Path) -> None:
    pack_root, _ = _make_pack(tmp_path)
    (pack_root / "manifest.json").write_bytes(
        b" " * (manifest_module.MAX_MANIFEST_BYTES + 1)
    )

    report = verify_pack(pack_root)

    _assert_error(report, "MANIFEST_TOO_LARGE")
    assert report.manifest_sha256 is None


def test_verify_pack_rejects_tree_entry_budget_before_declared_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    monkeypatch.setattr(manifest_module, "MAX_TREE_ENTRIES", 4)
    (pack_root / "extra.txt").write_text("extra", encoding="utf-8")

    def forbid_declared_read(*args: object, **kwargs: object) -> object:
        raise AssertionError("declared file read ran after the tree budget failed")

    monkeypatch.setattr(
        manifest_module, "_read_declared_snapshot", forbid_declared_read
    )

    report = verify_pack(pack_root)

    _assert_error(report, "TREE_ENTRY_LIMIT")
    assert not any(error.startswith("VERIFICATION_INTERNAL:") for error in report.errors)


def test_verify_pack_bounds_scandir_consumption_before_sorting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    limit = 2
    monkeypatch.setattr(manifest_module, "MAX_TREE_ENTRIES", limit)

    class FakeEntry:
        def __init__(self, name: str) -> None:
            self.name = name

    class GuardedScandir:
        def __init__(self) -> None:
            self.consumed = 0

        def __enter__(self) -> "GuardedScandir":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def __iter__(self) -> "GuardedScandir":
            return self

        def __next__(self) -> FakeEntry:
            self.consumed += 1
            if self.consumed > limit + 1:
                raise AssertionError("scandir consumed past remaining budget plus one")
            return FakeEntry(f"entry-{self.consumed}")

    guarded = GuardedScandir()
    monkeypatch.setattr(os, "scandir", lambda _: guarded)

    report = verify_pack(pack_root)

    assert guarded.consumed == limit + 1
    _assert_error(report, "TREE_ENTRY_LIMIT")
    assert not any(error.startswith("VERIFICATION_INTERNAL:") for error in report.errors)


def test_verify_pack_rejects_tree_depth_budget(tmp_path: Path) -> None:
    pack_root, _ = _make_pack(tmp_path)
    deep_file = pack_root / "extra" / "one" / "two" / "three" / "too-deep.txt"
    deep_file.parent.mkdir(parents=True)
    deep_file.write_text("extra", encoding="utf-8")

    _assert_error(verify_pack(pack_root), "TREE_DEPTH_LIMIT")


def test_verify_pack_caps_accumulated_errors(tmp_path: Path) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        invalid = copy.deepcopy(manifest["frames"][0])
        invalid.update(
            id="bad",
            timestamp_ms=-1,
            timestamp=1,
            file="bad",
            width=0,
            height=0,
            bytes=-1,
            sha256="bad",
            unexpected=True,
        )
        manifest["frames"] = [copy.deepcopy(invalid) for _ in range(30)]

    _mutate_manifest(pack_root, mutate)

    report = verify_pack(pack_root)

    assert not report.ok
    assert len(report.errors) == manifest_module.MAX_ERRORS


def test_verify_pack_rejects_declared_byte_budget_before_file_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        manifest["frames"][0]["bytes"] = (
            manifest_module.MAX_DECLARED_TOTAL_BYTES + 1
        )

    _mutate_manifest(pack_root, mutate)

    def forbid_declared_read(*args: object, **kwargs: object) -> object:
        raise AssertionError("declared file read ran after the byte budget failed")

    monkeypatch.setattr(
        manifest_module, "_read_declared_snapshot", forbid_declared_read
    )

    report = verify_pack(pack_root)

    _assert_error(report, "DECLARED_BYTES_LIMIT")
    assert not any(error.startswith("VERIFICATION_INTERNAL:") for error in report.errors)


def test_verify_pack_rejects_frame_limit_before_file_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        frame = manifest["frames"][0]
        manifest["frames"] = [copy.deepcopy(frame) for _ in range(1000)]

    _mutate_manifest(pack_root, mutate)

    def forbid_declared_read(*args: object, **kwargs: object) -> object:
        raise AssertionError("declared file read ran after the frame limit failed")

    monkeypatch.setattr(
        manifest_module, "_read_declared_snapshot", forbid_declared_read
    )

    report = verify_pack(pack_root)

    _assert_error(report, "FRAME_LIMIT")
    assert not any(error.startswith("VERIFICATION_INTERNAL:") for error in report.errors)


def test_verify_pack_caches_hardlinked_declared_file_by_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    first = pack_root / "frames" / "first.png"
    second = pack_root / "frames" / "second.png"
    second.unlink()
    os.link(first, second)

    def mutate(manifest: dict[str, object]) -> None:
        for key in ("width", "height", "bytes", "sha256"):
            manifest["frames"][1][key] = manifest["frames"][0][key]

    _mutate_manifest(pack_root, mutate)
    identity = (first.stat().st_dev, first.stat().st_ino)
    real_read = os.read
    declared_read_calls = 0

    def counted_read(file_descriptor: int, size: int) -> bytes:
        nonlocal declared_read_calls
        opened = os.fstat(file_descriptor)
        if (opened.st_dev, opened.st_ino) == identity:
            declared_read_calls += 1
        return real_read(file_descriptor, size)

    monkeypatch.setattr(os, "read", counted_read)

    report = verify_pack(pack_root)

    assert report.ok, report.errors
    assert declared_read_calls == 2


def test_verify_pack_detects_tree_mutation_during_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    root_stat = pack_root.stat()
    root_identity = (root_stat.st_dev, root_stat.st_ino)
    real_scandir = os.scandir
    mutated = False

    class MutatingScandir:
        def __init__(self, path: object) -> None:
            self._path = path
            self._iterator = real_scandir(path)

        def __enter__(self) -> "MutatingScandir":
            self._iterator.__enter__()
            return self

        def __exit__(self, *args: object) -> object:
            return self._iterator.__exit__(*args)

        def __iter__(self) -> "MutatingScandir":
            return self

        def __next__(self) -> os.DirEntry[str]:
            nonlocal mutated
            try:
                return next(self._iterator)
            except StopIteration:
                if not mutated:
                    if isinstance(self._path, int):
                        scanned = os.fstat(self._path)
                        is_root = (scanned.st_dev, scanned.st_ino) == root_identity
                    else:
                        is_root = Path(self._path).samefile(pack_root)
                    if is_root:
                        (pack_root / "late-extra.txt").write_text(
                            "late", encoding="utf-8"
                        )
                        mutated = True
                raise

    monkeypatch.setattr(os, "scandir", MutatingScandir)

    report = verify_pack(pack_root)

    assert mutated
    _assert_error(report, "TREE_MUTATED")


def test_verify_pack_detects_tree_mutation_after_initial_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    real_read_declared_snapshot = manifest_module._read_declared_snapshot
    mutated = False

    def insert_late_frame(*args: object, **kwargs: object) -> object:
        nonlocal mutated
        if not mutated:
            _write_png(pack_root / "frames" / "late.png", 1, 1, channel=41)
            mutated = True
        return real_read_declared_snapshot(*args, **kwargs)

    monkeypatch.setattr(
        manifest_module, "_read_declared_snapshot", insert_late_frame
    )

    report = verify_pack(pack_root)

    assert mutated
    _assert_error(report, "TREE_MUTATED")


def test_verify_pack_detects_declared_file_ctime_only_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    frame = pack_root / "frames" / "first.png"
    target = frame.stat()
    target_identity = (target.st_dev, target.st_ino)
    real_fstat = os.fstat
    target_calls = 0

    def ctime_mutating_fstat(file_descriptor: int) -> os.stat_result | _StatWithCtime:
        nonlocal target_calls
        result = real_fstat(file_descriptor)
        if (result.st_dev, result.st_ino) == target_identity:
            target_calls += 1
            if target_calls >= 2:
                return _StatWithCtime(result, target.st_ctime_ns + 1)
        return result

    monkeypatch.setattr(os, "fstat", ctime_mutating_fstat)

    report = verify_pack(pack_root)

    assert target_calls >= 2
    _assert_error(report, "DECLARED_FILE_MUTATION")


def test_verify_pack_detects_directory_ctime_only_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    frames = (pack_root / "frames").stat()
    frames_identity = (frames.st_dev, frames.st_ino)
    real_stat = os.stat
    real_fstat = os.fstat
    real_read_declared_snapshot = manifest_module._read_declared_snapshot
    ctime_changed = False

    def with_changed_ctime(result: os.stat_result) -> os.stat_result | _StatWithCtime:
        if ctime_changed and (result.st_dev, result.st_ino) == frames_identity:
            return _StatWithCtime(result, frames.st_ctime_ns + 1)
        return result

    def ctime_stat(*args: object, **kwargs: object) -> os.stat_result | _StatWithCtime:
        return with_changed_ctime(real_stat(*args, **kwargs))

    def ctime_fstat(file_descriptor: int) -> os.stat_result | _StatWithCtime:
        return with_changed_ctime(real_fstat(file_descriptor))

    def change_ctime_before_declared_read(
        *args: object, **kwargs: object
    ) -> object:
        nonlocal ctime_changed
        ctime_changed = True
        return real_read_declared_snapshot(*args, **kwargs)

    monkeypatch.setattr(os, "stat", ctime_stat)
    monkeypatch.setattr(os, "fstat", ctime_fstat)
    monkeypatch.setattr(
        manifest_module,
        "_read_declared_snapshot",
        change_ctime_before_declared_read,
    )

    report = verify_pack(pack_root)

    assert ctime_changed
    _assert_error(report, "TREE_MUTATED")


def test_verify_pack_detects_same_size_frame_content_tampering(tmp_path: Path) -> None:
    pack_root, _ = _make_pack(tmp_path)
    frame_path = pack_root / "frames" / "first.png"
    content = bytearray(frame_path.read_bytes())
    content[-1] ^= 1
    frame_path.write_bytes(content)

    report = verify_pack(pack_root)

    _assert_error(report, "FRAME_HASH")
    assert not any(error.startswith("FRAME_BYTES:") for error in report.errors)


@pytest.mark.parametrize(
    ("field", "value", "error_code"),
    [
        ("bytes", 1, "FRAME_BYTES"),
        ("width", 999, "FRAME_DIMENSIONS"),
        ("height", 999, "FRAME_DIMENSIONS"),
        ("sha256", "0" * 64, "FRAME_HASH"),
    ],
)
def test_verify_pack_detects_frame_metadata_mismatch(
    tmp_path: Path, field: str, value: object, error_code: str
) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        manifest["frames"][0][field] = value

    _mutate_manifest(pack_root, mutate)

    _assert_error(verify_pack(pack_root), error_code)


@pytest.mark.parametrize(
    ("ids", "error_code"),
    [
        (("F001", "F001"), "FRAME_ID"),
        (("F001", "F003"), "FRAME_ID"),
        (("F002", "F001"), "FRAME_ID"),
    ],
)
def test_verify_pack_rejects_duplicate_or_nonsequential_ids(
    tmp_path: Path, ids: tuple[str, str], error_code: str
) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        for frame, frame_id in zip(manifest["frames"], ids, strict=True):
            frame["id"] = frame_id

    _mutate_manifest(pack_root, mutate)

    _assert_error(verify_pack(pack_root), error_code)


@pytest.mark.parametrize("timestamp_ms", [1_000, 999])
def test_verify_pack_rejects_nonincreasing_timestamps(
    tmp_path: Path, timestamp_ms: int
) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        manifest["frames"][1]["timestamp_ms"] = timestamp_ms
        manifest["frames"][1]["timestamp"] = (
            "00:00:01.000" if timestamp_ms == 1_000 else "00:00:00.999"
        )

    _mutate_manifest(pack_root, mutate)

    _assert_error(verify_pack(pack_root), "FRAME_TIMESTAMP_ORDER")


def test_verify_pack_rejects_timestamp_string_mismatch(tmp_path: Path) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        manifest["frames"][0]["timestamp"] = "00:00:01.001"

    _mutate_manifest(pack_root, mutate)

    _assert_error(verify_pack(pack_root), "FRAME_TIMESTAMP")


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "/tmp/absolute.png",
        "C:\\absolute\\frame.png",
        "frames/../outside.png",
        "../frames/outside.png",
        "frames\\windows.png",
        "frames/./first.png",
        "frames//first.png",
        "frames/ leading.png",
        "frames/control\x01.png",
    ],
)
def test_verify_pack_rejects_unsafe_frame_paths(
    tmp_path: Path, unsafe_path: str
) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        manifest["frames"][0]["file"] = unsafe_path

    _mutate_manifest(pack_root, mutate)

    _assert_error(verify_pack(pack_root), "FRAME_FILE")


def test_verify_pack_rejects_bare_png_filename(tmp_path: Path) -> None:
    pack_root, _ = _make_pack(tmp_path)
    (pack_root / "frames" / "first.png").replace(pack_root / "frames" / ".png")

    def mutate(manifest: dict[str, object]) -> None:
        manifest["frames"][0]["file"] = "frames/.png"

    _mutate_manifest(pack_root, mutate)

    _assert_error(verify_pack(pack_root), "FRAME_FILE")


@pytest.mark.parametrize("dangling", [False, True])
def test_verify_pack_rejects_every_symlink(tmp_path: Path, dangling: bool) -> None:
    pack_root, _ = _make_pack(tmp_path)
    link = pack_root / "frames" / "linked.png"
    target = tmp_path / "missing.png"
    if not dangling:
        _write_png(target, 9, 9)
    os.symlink(target, link)

    _assert_error(verify_pack(pack_root), "SYMLINK")


@pytest.mark.parametrize("declared_kind", ["frame", "transcript"])
@pytest.mark.parametrize("dangling", [False, True])
def test_verify_pack_reports_declared_symlink_immediately(
    tmp_path: Path, declared_kind: str, dangling: bool
) -> None:
    pack_root, _ = _make_pack(
        tmp_path, include_transcript=declared_kind == "transcript"
    )
    declared_path = (
        pack_root / "frames" / "first.png"
        if declared_kind == "frame"
        else pack_root / "transcript" / "captions.txt"
    )
    target = tmp_path / f"{declared_kind}-target"
    if dangling:
        declared_path.unlink()
    else:
        declared_path.replace(target)
    os.symlink(target, declared_path)

    report = verify_pack(pack_root)

    code = "FRAME_SYMLINK" if declared_kind == "frame" else "TRANSCRIPT_SYMLINK"
    _assert_error(report, code)


def test_verify_pack_reads_declared_files_once_without_path_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path, include_transcript=True)

    def forbid_reopen(*args: object, **kwargs: object) -> object:
        raise AssertionError("declared file was reopened through a pathname helper")

    monkeypatch.setattr(manifest_module, "sha256_file", forbid_reopen)
    monkeypatch.setattr(manifest_module, "read_png_dimensions", forbid_reopen)

    report = verify_pack(pack_root)

    assert report.ok, report.errors


def test_verify_pack_rejects_declared_file_mutation_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    frame_path = pack_root / "frames" / "first.png"
    frame_stat = frame_path.stat()
    frame_identity = (frame_stat.st_dev, frame_stat.st_ino)
    real_read = os.read
    mutated = False

    def mutating_read(file_descriptor: int, size: int) -> bytes:
        nonlocal mutated
        opened = os.fstat(file_descriptor)
        if not mutated and (opened.st_dev, opened.st_ino) == frame_identity:
            content = bytearray(frame_path.read_bytes())
            content[-1] ^= 1
            frame_path.write_bytes(content)
            mutated = True
        return real_read(file_descriptor, size)

    monkeypatch.setattr(os, "read", mutating_read)

    report = verify_pack(pack_root)

    assert mutated
    _assert_error(report, "DECLARED_FILE_MUTATION")


@pytest.mark.parametrize("dangling", [False, True])
def test_verify_pack_rejects_pack_root_symlink(
    tmp_path: Path, dangling: bool
) -> None:
    target = tmp_path / "missing-pack"
    if not dangling:
        target, _ = _make_pack(tmp_path / "target")
    linked_root = tmp_path / "linked-pack"
    os.symlink(target, linked_root, target_is_directory=True)

    report = verify_pack(linked_root)

    _assert_error(report, "PACK_ROOT_SYMLINK")
    assert report.frame_count == 0
    assert report.manifest_sha256 is None


def test_verify_pack_rejects_missing_declared_frame(tmp_path: Path) -> None:
    pack_root, _ = _make_pack(tmp_path)
    (pack_root / "frames" / "first.png").unlink()

    _assert_error(verify_pack(pack_root), "FRAME_MISSING")


@pytest.mark.parametrize("extra_kind", ["file", "nested_file", "empty_directory"])
def test_verify_pack_rejects_undeclared_extra_content(
    tmp_path: Path, extra_kind: str
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    if extra_kind == "file":
        (pack_root / "notes.txt").write_text("extra", encoding="utf-8")
    elif extra_kind == "nested_file":
        extra = pack_root / "frames" / "nested" / "extra.png"
        _write_png(extra, 1, 1)
    else:
        (pack_root / "handoff").mkdir()

    report = verify_pack(pack_root)

    expected = "UNDECLARED_DIRECTORY" if extra_kind != "file" else "UNDECLARED_FILE"
    _assert_error(report, expected)


@pytest.mark.parametrize("location", ["top_extra", "top_missing", "source", "frame"])
def test_verify_pack_rejects_bad_top_level_or_nested_keys(
    tmp_path: Path, location: str
) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        if location == "top_extra":
            manifest["unexpected"] = True
        elif location == "top_missing":
            del manifest["pack_id"]
        elif location == "source":
            manifest["source"]["credential_path"] = "/secret"
        else:
            manifest["frames"][0]["unexpected"] = True

    _mutate_manifest(pack_root, mutate)

    code = {
        "top_extra": "TOP_LEVEL_KEYS",
        "top_missing": "TOP_LEVEL_KEYS",
        "source": "SOURCE_KEYS",
        "frame": "FRAME_KEYS",
    }[location]
    _assert_error(verify_pack(pack_root), code)


def test_verify_pack_is_nonthrowing_for_malformed_json(tmp_path: Path) -> None:
    pack_root = tmp_path / "pack"
    pack_root.mkdir()
    (pack_root / "manifest.json").write_bytes(b'{"schema_version": ')

    report = verify_pack(pack_root)

    _assert_error(report, "MANIFEST_JSON")
    assert report.frame_count == 0
    assert report.manifest_sha256 == sha256_file(pack_root / "manifest.json")
    with pytest.raises(ValueError, match="MANIFEST_JSON"):
        report.raise_for_errors()


@pytest.mark.parametrize(
    ("mutation", "error_code"),
    [
        (lambda manifest: manifest.update(schema_version=1), "SCHEMA_VERSION"),
        (lambda manifest: manifest.update(frames={}), "FRAMES_TYPE"),
        (lambda manifest: manifest["frames"][0].update(timestamp_ms=True), "FRAME_TIMESTAMP_MS"),
        (lambda manifest: manifest["frames"][0].update(width="2"), "FRAME_WIDTH"),
        (lambda manifest: manifest["source"].update(tools=[]), "SOURCE_TOOLS"),
        (lambda manifest: manifest.update(requested_interval=[]), "REQUESTED_INTERVAL_TYPE"),
        (lambda manifest: manifest.update(verification=[]), "VERIFICATION_TYPE"),
    ],
)
def test_verify_pack_is_nonthrowing_for_malformed_types(
    tmp_path: Path,
    mutation: Callable[[dict[str, object]], None],
    error_code: str,
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    _mutate_manifest(pack_root, mutation)

    _assert_error(verify_pack(pack_root), error_code)


@pytest.mark.parametrize(
    "locator",
    [
        "/private/tmp/video.mp4",
        "C:\\Users\\example\\video.mp4",
        "\\\\server\\share\\video.mp4",
        "file:///private/tmp/video.mp4",
        "relative/private-video.mp4",
        "https://example.invalid/watch?token=private",
        "source:../private",
        "source:item#fragment",
        "token:private-value",
    ],
)
def test_verify_pack_rejects_nonopaque_source_locators(
    tmp_path: Path, locator: str
) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        manifest["source"]["locator"] = locator

    _mutate_manifest(pack_root, mutate)

    _assert_error(verify_pack(pack_root), "SOURCE_LOCATOR")


@pytest.mark.parametrize(
    ("field", "value", "error_code"),
    [
        ("sha256", "0" * 64, "TRANSCRIPT_HASH"),
        ("bytes", 1, "TRANSCRIPT_BYTES"),
        ("file", "/tmp/captions.txt", "TRANSCRIPT_FILE"),
        ("file", "transcript/../captions.txt", "TRANSCRIPT_FILE"),
        ("file", "captions.txt", "TRANSCRIPT_FILE"),
    ],
)
def test_verify_pack_detects_transcript_hash_byte_or_path_mismatch(
    tmp_path: Path, field: str, value: object, error_code: str
) -> None:
    pack_root, _ = _make_pack(tmp_path, include_transcript=True)

    def mutate(manifest: dict[str, object]) -> None:
        manifest["transcript"][field] = value

    _mutate_manifest(pack_root, mutate)

    _assert_error(verify_pack(pack_root), error_code)


def test_verify_pack_rejects_empty_frames(tmp_path: Path) -> None:
    pack_root, _ = _make_pack(tmp_path)

    def mutate(manifest: dict[str, object]) -> None:
        manifest["frames"] = []

    _mutate_manifest(pack_root, mutate)

    _assert_error(verify_pack(pack_root), "FRAMES_EMPTY")


@pytest.mark.parametrize(
    ("mutation", "error_code"),
    [
        (lambda manifest: manifest.update(pack_id="../unsafe"), "PACK_ID"),
        (lambda manifest: manifest.update(created_at="2026-08-11T01:02:03+09:00"), "CREATED_AT"),
        (lambda manifest: manifest["source"].update(type="camera"), "SOURCE_TYPE"),
        (
            lambda manifest: manifest["source"].update(acquisition_method=""),
            "SOURCE_ACQUISITION_METHOD",
        ),
        (lambda manifest: manifest["source"].update(tools={"ffmpeg": 8}), "SOURCE_TOOLS"),
        (
            lambda manifest: manifest.update(
                requested_interval={"start_ms": 5, "end_ms": 4}
            ),
            "REQUESTED_INTERVAL_VALUE",
        ),
        (lambda manifest: manifest["verification"].update(status="PENDING"), "VERIFICATION_STATUS"),
        (
            lambda manifest: manifest["verification"].update(verifier_version="0.2.0"),
            "VERIFIER_VERSION",
        ),
    ],
)
def test_verify_pack_enforces_fixed_manifest_contract(
    tmp_path: Path,
    mutation: Callable[[dict[str, object]], None],
    error_code: str,
) -> None:
    pack_root, _ = _make_pack(tmp_path)
    _mutate_manifest(pack_root, mutation)

    _assert_error(verify_pack(pack_root), error_code)


def test_manifest_schema_reflects_exact_v1_object_contract() -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    expected_top_level = {
        "schema_version",
        "pack_id",
        "created_at",
        "source",
        "requested_interval",
        "frames",
        "transcript",
        "verification",
    }

    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == expected_top_level
    assert set(schema["properties"]) == expected_top_level
    assert schema["properties"]["schema_version"]["const"] == "video-evidence-pack-v1"
    assert schema["properties"]["source"]["additionalProperties"] is False
    assert schema["properties"]["frames"]["maxItems"] == 999
    assert schema["properties"]["frames"]["items"]["additionalProperties"] is False
    transcript_object = schema["properties"]["transcript"]["oneOf"][1]
    assert transcript_object["additionalProperties"] is False
    assert schema["properties"]["verification"]["additionalProperties"] is False
    assert "lexical JSON integers" in schema["$comment"]
    assert "end_ms >= start_ms" in schema["$comment"]

    frame_pattern = schema["properties"]["frames"]["items"]["properties"]["file"]["pattern"]
    transcript_pattern = transcript_object["properties"]["file"]["pattern"]
    assert re.fullmatch(frame_pattern, "frames/F001.png")
    assert not re.fullmatch(frame_pattern, "/tmp/F001.png")
    assert not re.fullmatch(frame_pattern, "frames/../F001.png")
    assert not re.fullmatch(frame_pattern, "frames/.png")
    assert not re.fullmatch(frame_pattern, "frames/ leading.png")
    assert not re.fullmatch(frame_pattern, "frames/control\x01.png")
    assert re.fullmatch(transcript_pattern, "transcript/captions.txt")
    assert not re.fullmatch(transcript_pattern, "transcript/../captions.txt")

    locator_pattern = schema["properties"]["source"]["properties"]["locator"]["pattern"]
    acquisition_pattern = schema["properties"]["source"]["properties"]["acquisition_method"]["pattern"]
    format_pattern = transcript_object["properties"]["format"]["pattern"]
    tools_schema = schema["properties"]["source"]["properties"]["tools"]
    tool_key_pattern = tools_schema["propertyNames"]["pattern"]
    tool_value_pattern = tools_schema["patternProperties"][".*"]["pattern"]
    for value, valid in LOCATOR_CASES:
        assert bool(re.fullmatch(locator_pattern, value)) is valid
    for value, valid in TEXT_CASES:
        assert bool(re.fullmatch(acquisition_pattern, value)) is valid
        assert bool(re.fullmatch(format_pattern, value)) is valid
        assert bool(re.fullmatch(tool_key_pattern, value)) is valid
        assert bool(re.fullmatch(tool_value_pattern, value)) is valid
