import struct
import zlib
from pathlib import Path

import pytest

import video_evidence.png as png_module
from video_evidence.png import read_png_dimensions
from video_evidence.timecode import format_timecode, parse_timecode


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_MAX_DIMENSION = 0x7FFF_FFFF


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(chunk_type)
    checksum = zlib.crc32(data, checksum)
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", checksum)


def _ihdr(
    width: int,
    height: int,
    *,
    bit_depth: int = 8,
    color_type: int = 6,
    compression: int = 0,
    filter_method: int = 0,
    interlace: int = 0,
) -> bytes:
    ihdr_data = (
        width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + bytes((bit_depth, color_type, compression, filter_method, interlace))
    )
    return _png_chunk(b"IHDR", ihdr_data)


def _png_bytes(width: int, height: int, channel: int = 17) -> bytes:
    pixel = bytes((channel, 255 - channel, 127, 255))
    scanlines = b"".join(b"\x00" + pixel * width for _ in range(height))
    return (
        PNG_SIGNATURE
        + _ihdr(width, height)
        + _png_chunk(b"IDAT", zlib.compress(scanlines))
        + _png_chunk(b"IEND", b"")
    )


def _ihdr_only(width: int, height: int, **fields: int) -> bytes:
    return PNG_SIGNATURE + _ihdr(width, height, **fields)


def test_parse_timecode_returns_integer_milliseconds() -> None:
    result = parse_timecode("00:01:23.500")

    assert result == 83_500
    assert isinstance(result, int)


@pytest.mark.parametrize(
    ("milliseconds", "expected"),
    [
        (0, "00:00:00.000"),
        (83_500, "00:01:23.500"),
        (359_999_999, "99:59:59.999"),
        (360_000_000, "100:00:00.000"),
    ],
)
def test_format_timecode_uses_canonical_millisecond_format(
    milliseconds: int, expected: str
) -> None:
    assert format_timecode(milliseconds) == expected


def test_parse_timecode_permits_more_than_two_hour_digits() -> None:
    assert parse_timecode("123:45:06.007") == 445_506_007


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0:00:00.000",
        "00:0:00.000",
        "00:00:0.000",
        "00:00:00.00",
        "00:00:00.0000",
        "00:00:00,000",
        " 00:00:00.000",
        "00:00:00.000 ",
        "+00:00:00.000",
        "not-a-timecode",
    ],
)
def test_parse_timecode_rejects_malformed_values(value: str) -> None:
    with pytest.raises(ValueError, match="timecode"):
        parse_timecode(value)


@pytest.mark.parametrize("value", ["00:60:00.000", "00:00:60.000"])
def test_parse_timecode_rejects_minute_or_second_overflow(value: str) -> None:
    with pytest.raises(ValueError, match="timecode"):
        parse_timecode(value)


def test_timecode_rejects_negative_values() -> None:
    with pytest.raises(ValueError, match="timecode"):
        parse_timecode("-00:00:01.000")

    with pytest.raises(ValueError, match="milliseconds"):
        format_timecode(-1)


def test_read_png_dimensions_reads_signature_and_ihdr(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(_png_bytes(1_920, 1_080))

    assert read_png_dimensions(image) == (1_920, 1_080)


@pytest.mark.parametrize(
    ("width", "height"),
    [
        (0x8000_0000, 1),
        (0xFFFF_FFFF, 1),
        (1, 0x8000_0000),
        (1, 0xFFFF_FFFF),
    ],
)
def test_read_png_dimensions_rejects_dimensions_above_png_limit(
    tmp_path: Path, width: int, height: int
) -> None:
    image = tmp_path / "oversized-dimension.png"
    image.write_bytes(_ihdr_only(width, height))

    with pytest.raises(ValueError, match="dimensions"):
        read_png_dimensions(image)


def test_read_png_dimensions_rejects_invalid_signature(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(b"NOT PNG!" + _png_bytes(32, 24)[8:])

    with pytest.raises(ValueError, match="PNG"):
        read_png_dimensions(image)


def test_read_png_dimensions_requires_ihdr_as_first_chunk(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(_png_bytes(32, 24).replace(b"IHDR", b"IDAT", 1))

    with pytest.raises(ValueError, match="IHDR"):
        read_png_dimensions(image)


def test_read_png_dimensions_requires_13_byte_ihdr(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    header = _png_bytes(32, 24)
    image.write_bytes(header[:8] + (12).to_bytes(4, "big") + header[12:])

    with pytest.raises(ValueError, match="IHDR"):
        read_png_dimensions(image)


@pytest.mark.parametrize("length", [0, 7, 8, 11, 15, 16, 24, 28, 29, 32])
def test_read_png_dimensions_rejects_truncated_files(
    tmp_path: Path, length: int
) -> None:
    image = tmp_path / f"truncated-{length}.png"
    image.write_bytes(_png_bytes(32, 24)[:length])

    with pytest.raises(ValueError, match="PNG|IHDR"):
        read_png_dimensions(image)


@pytest.mark.parametrize(("width", "height"), [(0, 24), (32, 0), (0, 0)])
def test_read_png_dimensions_rejects_zero_dimensions(
    tmp_path: Path, width: int, height: int
) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(_ihdr_only(width, height))

    with pytest.raises(ValueError, match="dimensions"):
        read_png_dimensions(image)


def test_read_png_dimensions_rejects_ihdr_only_fake_png(tmp_path: Path) -> None:
    image = tmp_path / "fake.png"
    ihdr_data = struct.pack(">IIBBBBB", 32, 24, 8, 6, 0, 0, 0)
    image.write_bytes(
        PNG_SIGNATURE
        + struct.pack(">I", 13)
        + b"IHDR"
        + ihdr_data
        + b"\x00\x00\x00\x00"
    )

    with pytest.raises(ValueError, match="CRC|IDAT|IEND"):
        read_png_dimensions(image)


@pytest.mark.parametrize("chunk_type", [b"IHDR", b"IDAT", b"IEND"])
def test_read_png_dimensions_checks_every_chunk_crc(
    tmp_path: Path, chunk_type: bytes
) -> None:
    payload = bytearray(_png_bytes(2, 3))
    type_offset = payload.index(chunk_type, 8)
    chunk_length = int.from_bytes(payload[type_offset - 4 : type_offset], "big")
    payload[type_offset + 4 + chunk_length] ^= 0x01
    image = tmp_path / f"bad-{chunk_type.decode().lower()}-crc.png"
    image.write_bytes(payload)

    with pytest.raises(ValueError, match="CRC"):
        read_png_dimensions(image)


@pytest.mark.parametrize(
    ("case", "payload"),
    [
        ("missing-idat", PNG_SIGNATURE + _ihdr(2, 3) + _png_chunk(b"IEND", b"")),
        (
            "empty-idat",
            PNG_SIGNATURE
            + _ihdr(2, 3)
            + _png_chunk(b"IDAT", b"")
            + _png_chunk(b"IEND", b""),
        ),
        (
            "missing-iend",
            PNG_SIGNATURE
            + _ihdr(2, 3)
            + _png_chunk(b"IDAT", zlib.compress((b"\x00" + b"\x00" * 8) * 3)),
        ),
        ("trailing", _png_bytes(2, 3) + b"x"),
        (
            "duplicate-ihdr",
            PNG_SIGNATURE
            + _ihdr(2, 3)
            + _ihdr(2, 3)
            + _png_chunk(b"IDAT", zlib.compress((b"\x00" + b"\x00" * 8) * 3))
            + _png_chunk(b"IEND", b""),
        ),
        (
            "nonconsecutive-idat",
            PNG_SIGNATURE
            + _ihdr(2, 3)
            + _png_chunk(b"IDAT", zlib.compress((b"\x00" + b"\x00" * 8) * 3)[:4])
            + _png_chunk(b"tEXt", b"k\x00v")
            + _png_chunk(b"IDAT", zlib.compress((b"\x00" + b"\x00" * 8) * 3)[4:])
            + _png_chunk(b"IEND", b""),
        ),
    ],
)
def test_read_png_dimensions_requires_complete_canonical_chunk_structure(
    tmp_path: Path, case: str, payload: bytes
) -> None:
    image = tmp_path / f"{case}.png"
    image.write_bytes(payload)

    with pytest.raises(ValueError, match="IHDR|IDAT|IEND|trailing|truncated"):
        read_png_dimensions(image)


@pytest.mark.parametrize(
    "fields",
    [
        {"bit_depth": 3},
        {"bit_depth": 4, "color_type": 6},
        {"color_type": 1},
        {"compression": 1},
        {"filter_method": 1},
        {"interlace": 2},
    ],
)
def test_read_png_dimensions_rejects_illegal_ihdr_fields(
    tmp_path: Path, fields: dict[str, int]
) -> None:
    image = tmp_path / "illegal-ihdr.png"
    image.write_bytes(_ihdr_only(2, 3, **fields))

    with pytest.raises(ValueError, match="IHDR|bit depth|color|compression|filter|interlace"):
        read_png_dimensions(image)


@pytest.mark.parametrize(
    ("case", "decoded"),
    [
        ("invalid-zlib", b"not-zlib"),
        ("short-scanlines", zlib.compress((b"\x00" + b"\x00" * 8) * 2)),
        ("long-scanlines", zlib.compress((b"\x00" + b"\x00" * 8) * 4)),
        ("bad-filter", zlib.compress((b"\x05" + b"\x00" * 8) * 3)),
    ],
)
def test_read_png_dimensions_validates_bounded_decoded_scanlines(
    tmp_path: Path, case: str, decoded: bytes
) -> None:
    image = tmp_path / f"{case}.png"
    payload = (
        PNG_SIGNATURE
        + _ihdr(2, 3)
        + _png_chunk(b"IDAT", decoded)
        + _png_chunk(b"IEND", b"")
    )
    image.write_bytes(payload)

    with pytest.raises(ValueError, match="zlib|scanline|filter|image data"):
        read_png_dimensions(image)


def test_read_png_dimensions_rejects_palette_larger_than_index_depth(
    tmp_path: Path,
) -> None:
    image = tmp_path / "oversized-palette.png"
    image.write_bytes(
        PNG_SIGNATURE
        + _ihdr(1, 1, bit_depth=1, color_type=3)
        + _png_chunk(b"PLTE", b"\x00\x00\x00\x7f\x7f\x7f\xff\xff\xff")
        + _png_chunk(b"IDAT", zlib.compress(b"\x00\x00"))
        + _png_chunk(b"IEND", b"")
    )

    with pytest.raises(ValueError, match="PLTE|palette"):
        read_png_dimensions(image)


def test_read_png_dimensions_rejects_out_of_range_palette_index(
    tmp_path: Path,
) -> None:
    image = tmp_path / "bad-palette-index.png"
    image.write_bytes(
        PNG_SIGNATURE
        + _ihdr(1, 1, bit_depth=1, color_type=3)
        + _png_chunk(b"PLTE", b"\x00\x00\x00")
        + _png_chunk(b"IDAT", zlib.compress(b"\x00\x80"))
        + _png_chunk(b"IEND", b"")
    )

    with pytest.raises(ValueError, match="palette index"):
        read_png_dimensions(image)


def test_read_png_dimensions_rejects_palette_index_after_up_filter(
    tmp_path: Path,
) -> None:
    image = tmp_path / "bad-filtered-palette-index.png"
    image.write_bytes(
        PNG_SIGNATURE
        + _ihdr(1, 2, bit_depth=1, color_type=3)
        + _png_chunk(b"PLTE", b"\x00\x00\x00")
        + _png_chunk(b"IDAT", zlib.compress(b"\x00\x00\x02\x80"))
        + _png_chunk(b"IEND", b"")
    )

    with pytest.raises(ValueError, match="palette index"):
        read_png_dimensions(image)


def test_read_png_dimensions_intentionally_rejects_unused_zlib_stream_bytes(
    tmp_path: Path,
) -> None:
    image = tmp_path / "noncanonical-zlib-tail.png"
    filtered = (b"\x00" + b"\x00" * 8) * 3
    image.write_bytes(
        PNG_SIGNATURE
        + _ihdr(2, 3)
        + _png_chunk(b"IDAT", zlib.compress(filtered) + b"unused")
        + _png_chunk(b"IEND", b"")
    )

    with pytest.raises(ValueError, match="after.*zlib|trailing compressed"):
        read_png_dimensions(image)


def test_png_validation_budgets_are_public_and_fixed() -> None:
    assert png_module.MAX_PNG_FILE_BYTES == 256 * 1024 * 1024
    assert png_module.MAX_PNG_CHUNK_BYTES == 64 * 1024 * 1024
    assert png_module.MAX_PNG_CHUNKS == 10_000
    assert png_module.MAX_PNG_DIMENSION == PNG_MAX_DIMENSION
    assert png_module.MAX_PNG_PIXELS == 100_000_000
    assert png_module.MAX_PNG_SCANLINES == 1_000_000
    assert png_module.MAX_PNG_ROW_BYTES == 64 * 1024 * 1024
    assert png_module.MAX_PNG_DECOMPRESSED_BYTES == 512 * 1024 * 1024


def test_validate_png_reader_rejects_file_size_budget_before_reading() -> None:
    def forbid_read(_: int) -> bytes:
        raise AssertionError("oversized PNG reader must not be called")

    with pytest.raises(ValueError, match="file-size limit"):
        png_module.validate_png_reader(
            forbid_read, file_size=png_module.MAX_PNG_FILE_BYTES + 1
        )


def test_read_png_dimensions_rejects_chunk_length_budget(tmp_path: Path) -> None:
    image = tmp_path / "oversized-chunk.png"
    image.write_bytes(
        PNG_SIGNATURE
        + _ihdr(1, 1)
        + (png_module.MAX_PNG_CHUNK_BYTES + 1).to_bytes(4, "big")
        + b"IDAT"
    )

    with pytest.raises(ValueError, match="chunk.*limit"):
        read_png_dimensions(image)


def test_read_png_dimensions_rejects_chunk_count_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "many-chunks.png"
    image.write_bytes(_png_bytes(1, 1))
    monkeypatch.setattr(png_module, "MAX_PNG_CHUNKS", 1)

    with pytest.raises(ValueError, match="chunk limit"):
        read_png_dimensions(image)


@pytest.mark.parametrize(
    ("width", "height", "message"),
    [
        (0x8000_0000, 1, "dimensions"),
        (10_001, 10_000, "pixel limit"),
    ],
)
def test_read_png_dimensions_rejects_dimension_and_pixel_budgets(
    tmp_path: Path, width: int, height: int, message: str
) -> None:
    image = tmp_path / "oversized-canvas.png"
    image.write_bytes(_ihdr_only(width, height))

    with pytest.raises(ValueError, match=message):
        read_png_dimensions(image)


def test_read_png_dimensions_rejects_decompressed_work_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "large-decoded-image.png"
    image.write_bytes(_png_bytes(2, 3))
    monkeypatch.setattr(png_module, "MAX_PNG_DECOMPRESSED_BYTES", 8)

    with pytest.raises(ValueError, match="decompressed.*limit"):
        read_png_dimensions(image)


def test_read_png_dimensions_rejects_scanline_work_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "many-scanlines.png"
    image.write_bytes(_png_bytes(2, 3))
    monkeypatch.setattr(png_module, "MAX_PNG_SCANLINES", 2, raising=False)

    with pytest.raises(ValueError, match="scanline.*limit"):
        read_png_dimensions(image)


def test_read_png_dimensions_accepts_valid_adam7_scanline_layout(
    tmp_path: Path,
) -> None:
    width, height = 5, 5
    passes = (
        (0, 0, 8, 8),
        (4, 0, 8, 8),
        (0, 4, 4, 8),
        (2, 0, 4, 4),
        (0, 2, 2, 4),
        (1, 0, 2, 2),
        (0, 1, 1, 2),
    )
    filtered = bytearray()
    for x_start, y_start, x_step, y_step in passes:
        pass_width = max(0, (width - x_start + x_step - 1) // x_step)
        pass_height = max(0, (height - y_start + y_step - 1) // y_step)
        if not pass_width or not pass_height:
            continue
        row_bytes = pass_width * 4
        filtered.extend((b"\x00" + b"\x00" * row_bytes) * pass_height)

    image = tmp_path / "adam7.png"
    image.write_bytes(
        PNG_SIGNATURE
        + _ihdr(width, height, interlace=1)
        + _png_chunk(b"IDAT", zlib.compress(bytes(filtered)))
        + _png_chunk(b"IEND", b"")
    )

    assert read_png_dimensions(image) == (width, height)
