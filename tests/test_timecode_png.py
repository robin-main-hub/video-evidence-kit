from pathlib import Path

import pytest

from video_evidence.png import read_png_dimensions
from video_evidence.timecode import format_timecode, parse_timecode


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_MAX_DIMENSION = 0x7FFF_FFFF


def _png_header(width: int, height: int) -> bytes:
    ihdr_data = (
        width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00"
    )
    return PNG_SIGNATURE + (13).to_bytes(4, "big") + b"IHDR" + ihdr_data + b"\x00" * 4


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
    image.write_bytes(_png_header(1_920, 1_080))

    assert read_png_dimensions(image) == (1_920, 1_080)


@pytest.mark.parametrize(
    ("width", "height"), [(PNG_MAX_DIMENSION, 1), (1, PNG_MAX_DIMENSION)]
)
def test_read_png_dimensions_accepts_maximum_dimension(
    tmp_path: Path, width: int, height: int
) -> None:
    image = tmp_path / "maximum-dimension.png"
    image.write_bytes(_png_header(width, height))

    assert read_png_dimensions(image) == (width, height)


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
    image.write_bytes(_png_header(width, height))

    with pytest.raises(ValueError, match="dimensions"):
        read_png_dimensions(image)


def test_read_png_dimensions_rejects_invalid_signature(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(b"NOT PNG!" + _png_header(32, 24)[8:])

    with pytest.raises(ValueError, match="PNG"):
        read_png_dimensions(image)


def test_read_png_dimensions_requires_ihdr_as_first_chunk(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(_png_header(32, 24).replace(b"IHDR", b"IDAT", 1))

    with pytest.raises(ValueError, match="IHDR"):
        read_png_dimensions(image)


def test_read_png_dimensions_requires_13_byte_ihdr(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    header = _png_header(32, 24)
    image.write_bytes(header[:8] + (12).to_bytes(4, "big") + header[12:])

    with pytest.raises(ValueError, match="IHDR"):
        read_png_dimensions(image)


@pytest.mark.parametrize("length", [0, 7, 8, 11, 15, 16, 24, 28, 29, 32])
def test_read_png_dimensions_rejects_truncated_files(
    tmp_path: Path, length: int
) -> None:
    image = tmp_path / f"truncated-{length}.png"
    image.write_bytes(_png_header(32, 24)[:length])

    with pytest.raises(ValueError, match="PNG|IHDR"):
        read_png_dimensions(image)


@pytest.mark.parametrize(("width", "height"), [(0, 24), (32, 0), (0, 0)])
def test_read_png_dimensions_rejects_zero_dimensions(
    tmp_path: Path, width: int, height: int
) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(_png_header(width, height))

    with pytest.raises(ValueError, match="dimensions"):
        read_png_dimensions(image)
