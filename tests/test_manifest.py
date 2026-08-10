import copy
import hashlib
import json
import os
import re
import struct
import zlib
from collections.abc import Callable
from pathlib import Path

import pytest

from video_evidence.manifest import (
    VerificationReport,
    build_manifest,
    sha256_file,
    verify_pack,
)


SCHEMA_PATH = (
    Path(__file__).parents[1] / "docs" / "schemas" / "manifest-v1.schema.json"
)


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


def test_build_manifest_is_deterministic_and_writes_canonical_utf8_json(
    tmp_path: Path,
) -> None:
    pack_root, manifest = _make_pack(tmp_path)
    first_bytes = (pack_root / "manifest.json").read_bytes()

    rebuilt = build_manifest(
        pack_root,
        _metadata(),
        [
            {"path": "frames/first.png", "timestamp_ms": 1_000},
            {"path": "frames/second.png", "timestamp_ms": 2_500},
        ],
    )
    expected = (
        json.dumps(
            manifest, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False
        )
        + "\n"
    ).encode("utf-8")

    assert rebuilt == manifest
    assert first_bytes == expected
    assert (pack_root / "manifest.json").read_bytes() == expected
    assert first_bytes.endswith(b"\n") and not first_bytes.endswith(b"\n\n")


def test_verify_pack_rejects_noncanonical_manifest_bytes(tmp_path: Path) -> None:
    pack_root, manifest = _make_pack(tmp_path)
    (pack_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )

    _assert_error(verify_pack(pack_root), "MANIFEST_CANONICAL")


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
    ],
)
def test_verify_pack_rejects_absolute_source_locators(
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

    frame_pattern = schema["properties"]["frames"]["items"]["properties"]["file"]["pattern"]
    transcript_pattern = transcript_object["properties"]["file"]["pattern"]
    assert re.fullmatch(frame_pattern, "frames/F001.png")
    assert not re.fullmatch(frame_pattern, "/tmp/F001.png")
    assert not re.fullmatch(frame_pattern, "frames/../F001.png")
    assert not re.fullmatch(frame_pattern, "frames/.png")
    assert re.fullmatch(transcript_pattern, "transcript/captions.txt")
    assert not re.fullmatch(transcript_pattern, "transcript/../captions.txt")
