"""Bounded structural validation for PNG evidence frames."""

from __future__ import annotations

import os
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Protocol


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_PNG_FILE_BYTES = 256 * 1024 * 1024
MAX_PNG_CHUNK_BYTES = 64 * 1024 * 1024
MAX_PNG_CHUNKS = 10_000
MAX_PNG_DIMENSION = 0x7FFF_FFFF
MAX_PNG_PIXELS = 100_000_000
MAX_PNG_SCANLINES = 1_000_000
MAX_PNG_ROW_BYTES = 64 * 1024 * 1024
MAX_PNG_DECOMPRESSED_BYTES = 512 * 1024 * 1024
_READ_BYTES = 1024 * 1024
_INFLATE_BYTES = 1024 * 1024
_IHDR_LENGTH = 13
_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_ALLOWED_BIT_DEPTHS = {
    0: {1, 2, 4, 8, 16},
    2: {8, 16},
    3: {1, 2, 4, 8},
    4: {8, 16},
    6: {8, 16},
}
_KNOWN_CRITICAL_CHUNKS = {b"IHDR", b"PLTE", b"IDAT", b"IEND"}
_ADAM7_PASSES = (
    (0, 0, 8, 8),
    (4, 0, 8, 8),
    (0, 4, 4, 8),
    (2, 0, 4, 4),
    (0, 2, 2, 4),
    (1, 0, 2, 2),
    (0, 1, 1, 2),
)

Reader = Callable[[int], bytes]


class _ZlibDecompressor(Protocol):
    eof: bool
    unconsumed_tail: bytes
    unused_data: bytes

    def decompress(self, data: bytes, max_length: int = 0) -> bytes: ...


class _BoundedReader:
    def __init__(self, reader: Reader, file_size: int | None) -> None:
        if file_size is not None and (
            not isinstance(file_size, int)
            or isinstance(file_size, bool)
            or file_size < 0
        ):
            raise ValueError("PNG file size must be a nonnegative integer")
        if file_size is not None and file_size > MAX_PNG_FILE_BYTES:
            raise ValueError(
                f"PNG exceeds the {MAX_PNG_FILE_BYTES}-byte file-size limit"
            )
        self._reader = reader
        self.file_size = file_size
        self.total = 0

    def read(self, size: int) -> bytes:
        data = self._reader(size)
        if not isinstance(data, bytes):
            raise ValueError("PNG reader must return bytes")
        if len(data) > size:
            raise ValueError("PNG reader returned more bytes than requested")
        self.total += len(data)
        if self.total > MAX_PNG_FILE_BYTES:
            raise ValueError(
                f"PNG exceeds the {MAX_PNG_FILE_BYTES}-byte file-size limit"
            )
        return data

    def exact(self, size: int, description: str) -> bytes:
        chunks: list[bytes] = []
        remaining = size
        while remaining:
            data = self.read(remaining)
            if not data:
                raise ValueError(f"truncated PNG {description}")
            chunks.append(data)
            remaining -= len(data)
        return b"".join(chunks)


_RowLayout = tuple[int, int, bool]


class _ScanlineValidator:
    def __init__(
        self,
        layouts: Iterator[_RowLayout],
        expected_bytes: int,
        *,
        palette_entries: int | None = None,
        palette_bit_depth: int | None = None,
    ) -> None:
        self._layouts = layouts
        self._remaining = 0
        self._expect_filter = True
        self._filter_type = 0
        self._pixel_count = 0
        self._filtered = bytearray()
        self._previous = bytearray()
        self._palette_entries = palette_entries
        self._palette_bit_depth = palette_bit_depth
        self.total = 0
        self.expected_bytes = expected_bytes

    def consume(self, data: bytes) -> None:
        offset = 0
        while offset < len(data):
            if self._expect_filter:
                try:
                    row_bytes, self._pixel_count, reset_previous = next(
                        self._layouts
                    )
                except StopIteration:
                    raise ValueError("PNG image data contains extra scanlines") from None
                if self._palette_entries is not None and row_bytes > MAX_PNG_ROW_BYTES:
                    raise ValueError("PNG palette row exceeds the bounded row limit")
                if data[offset] > 4:
                    raise ValueError("PNG scanline filter byte must be between 0 and 4")
                self._filter_type = data[offset]
                self._remaining = row_bytes
                if reset_previous:
                    self._previous = bytearray()
                if self._palette_entries is not None:
                    self._filtered = bytearray()
                offset += 1
                self.total += 1
                self._expect_filter = False
                continue

            take = min(self._remaining, len(data) - offset)
            if self._palette_entries is not None:
                self._filtered.extend(data[offset : offset + take])
            offset += take
            self.total += take
            self._remaining -= take
            if self._remaining == 0:
                if self._palette_entries is not None:
                    self._finish_palette_row()
                self._expect_filter = True

        if self.total > self.expected_bytes:
            raise ValueError("PNG image data exceeds the bounded scanline size")

    def finish(self) -> None:
        if self.total != self.expected_bytes or not self._expect_filter:
            raise ValueError("PNG image data does not contain complete scanlines")
        try:
            next(self._layouts)
        except StopIteration:
            return
        raise ValueError("PNG image data does not contain complete scanlines")

    def _finish_palette_row(self) -> None:
        assert self._palette_entries is not None
        assert self._palette_bit_depth is not None
        row = self._filtered
        previous = self._previous
        for index, raw in enumerate(row):
            left = row[index - 1] if index else 0
            up = previous[index] if index < len(previous) else 0
            upper_left = (
                previous[index - 1] if index and index - 1 < len(previous) else 0
            )
            if self._filter_type == 1:
                predictor = left
            elif self._filter_type == 2:
                predictor = up
            elif self._filter_type == 3:
                predictor = (left + up) // 2
            elif self._filter_type == 4:
                predictor = _paeth(left, up, upper_left)
            else:
                predictor = 0
            row[index] = (raw + predictor) & 0xFF

        mask = (1 << self._palette_bit_depth) - 1
        for pixel in range(self._pixel_count):
            bit_offset = pixel * self._palette_bit_depth
            byte_value = row[bit_offset // 8]
            shift = 8 - self._palette_bit_depth - bit_offset % 8
            palette_index = byte_value >> shift & mask
            if palette_index >= self._palette_entries:
                raise ValueError("PNG pixel contains an out-of-range palette index")
        self._previous = row


def _paeth(left: int, up: int, upper_left: int) -> int:
    prediction = left + up - upper_left
    left_distance = abs(prediction - left)
    up_distance = abs(prediction - up)
    upper_left_distance = abs(prediction - upper_left)
    if left_distance <= up_distance and left_distance <= upper_left_distance:
        return left
    if up_distance <= upper_left_distance:
        return up
    return upper_left


def _pass_size(length: int, start: int, step: int) -> int:
    if length <= start:
        return 0
    return (length - start + step - 1) // step


def _scanline_layout(
    width: int, height: int, bits_per_pixel: int, interlace: int
) -> tuple[Iterator[_RowLayout], int]:
    if interlace == 0:
        row_bytes = (width * bits_per_pixel + 7) // 8
        expected = height * (row_bytes + 1)
        scanline_count = height
        layouts = (
            (row_bytes, width, row_index == 0) for row_index in range(height)
        )
    else:
        passes: list[tuple[int, int, int]] = []
        expected = 0
        scanline_count = 0
        for x_start, y_start, x_step, y_step in _ADAM7_PASSES:
            pass_width = _pass_size(width, x_start, x_step)
            pass_height = _pass_size(height, y_start, y_step)
            if pass_width == 0 or pass_height == 0:
                continue
            row_bytes = (pass_width * bits_per_pixel + 7) // 8
            passes.append((pass_height, row_bytes, pass_width))
            expected += pass_height * (row_bytes + 1)
            scanline_count += pass_height

        def adam7_layouts() -> Iterator[_RowLayout]:
            for pass_height, row_bytes, pass_width in passes:
                for row_index in range(pass_height):
                    yield row_bytes, pass_width, row_index == 0

        layouts = adam7_layouts()

    if scanline_count > MAX_PNG_SCANLINES:
        raise ValueError("PNG scanline count exceeds the bounded work limit")
    if expected > MAX_PNG_DECOMPRESSED_BYTES:
        raise ValueError(
            "PNG decompressed scanlines exceed the bounded validation limit"
        )
    return layouts, expected


def _parse_ihdr(data: bytes) -> tuple[int, int, int, int, int, int]:
    width = int.from_bytes(data[:4], "big")
    height = int.from_bytes(data[4:8], "big")
    bit_depth, color_type, compression, filter_method, interlace = data[8:]
    if not (1 <= width <= MAX_PNG_DIMENSION and 1 <= height <= MAX_PNG_DIMENSION):
        raise ValueError(
            f"PNG dimensions must be between 1 and {MAX_PNG_DIMENSION}"
        )
    if width * height > MAX_PNG_PIXELS:
        raise ValueError(f"PNG dimensions exceed the {MAX_PNG_PIXELS}-pixel limit")
    if color_type not in _CHANNELS:
        raise ValueError("PNG IHDR color type is invalid")
    if bit_depth not in _ALLOWED_BIT_DEPTHS[color_type]:
        raise ValueError("PNG IHDR bit depth is invalid for its color type")
    if compression != 0:
        raise ValueError("PNG IHDR compression method must be 0")
    if filter_method != 0:
        raise ValueError("PNG IHDR filter method must be 0")
    if interlace not in {0, 1}:
        raise ValueError("PNG IHDR interlace method must be 0 or 1")
    bits_per_pixel = bit_depth * _CHANNELS[color_type]
    return width, height, bits_per_pixel, bit_depth, color_type, interlace


def _valid_chunk_type(chunk_type: bytes) -> bool:
    return len(chunk_type) == 4 and all(
        ord("A") <= value <= ord("Z") or ord("a") <= value <= ord("z")
        for value in chunk_type
    )


def validate_png_reader(
    reader: Reader, *, file_size: int | None = None
) -> tuple[int, int]:
    """Validate one complete PNG from a bounded byte reader and return dimensions.

    The reader must behave like ``read(size)`` and return at most ``size`` bytes.
    Validation covers framing, CRCs, critical chunk order, IHDR legality, a single
    zlib stream, and exact filtered scanline layout without retaining a full
    decoded image. Evidence canonicalization intentionally rejects unused bytes
    after the zlib stream even though some lenient PNG decoders ignore them.
    """
    source = _BoundedReader(reader, file_size)
    if source.exact(len(PNG_SIGNATURE), "signature") != PNG_SIGNATURE:
        raise ValueError("invalid PNG signature")

    dimensions: tuple[int, int] | None = None
    color_type: int | None = None
    seen_ihdr = False
    seen_plte = False
    seen_idat = False
    idat_finished = False
    idat_bytes = 0
    chunk_count = 0
    bits_per_pixel: int | None = None
    bit_depth: int | None = None
    interlace: int | None = None
    palette_entries: int | None = None
    inflater: _ZlibDecompressor | None = None
    scanlines: _ScanlineValidator | None = None

    while True:
        chunk_count += 1
        if chunk_count > MAX_PNG_CHUNKS:
            raise ValueError(f"PNG exceeds the {MAX_PNG_CHUNKS}-chunk limit")
        chunk_header = source.exact(8, "chunk header")
        chunk_length = int.from_bytes(chunk_header[:4], "big")
        chunk_type = chunk_header[4:]
        if chunk_length > MAX_PNG_CHUNK_BYTES:
            raise ValueError(
                f"PNG chunk exceeds the {MAX_PNG_CHUNK_BYTES}-byte limit"
            )
        if not _valid_chunk_type(chunk_type):
            raise ValueError("PNG chunk type must contain four ASCII letters")
        if not ord("A") <= chunk_type[2] <= ord("Z"):
            raise ValueError("PNG chunk type reserved bit must be zero")
        if chunk_count == 1 and (chunk_type != b"IHDR" or chunk_length != _IHDR_LENGTH):
            raise ValueError("PNG first chunk must be a 13-byte IHDR")
        if chunk_type == b"IHDR" and seen_ihdr:
            raise ValueError("PNG must contain exactly one IHDR")
        if chunk_type[0] <= ord("Z") and chunk_type not in _KNOWN_CRITICAL_CHUNKS:
            raise ValueError("PNG contains an unknown critical chunk")
        if chunk_type == b"IEND" and chunk_length != 0:
            raise ValueError("PNG IEND chunk must have zero length")
        if chunk_type == b"PLTE":
            if seen_plte or seen_idat:
                raise ValueError("PNG PLTE must occur at most once before IDAT")
            if chunk_length == 0 or chunk_length > 768 or chunk_length % 3:
                raise ValueError("PNG PLTE length is invalid")
            if (
                color_type == 3
                and bit_depth is not None
                and chunk_length // 3 > 1 << bit_depth
            ):
                raise ValueError("PNG PLTE has too many entries for its bit depth")
        if chunk_type == b"IDAT":
            if idat_finished:
                raise ValueError("PNG IDAT chunks must be consecutive")
            if not seen_ihdr or dimensions is None or color_type is None:
                raise ValueError("PNG IDAT must follow IHDR")
            if color_type == 3 and not seen_plte:
                raise ValueError("indexed-color PNG requires PLTE before IDAT")
            if not seen_idat:
                seen_idat = True
                inflater = zlib.decompressobj()
                width, height = dimensions
                assert bits_per_pixel is not None and interlace is not None
                layouts, expected = _scanline_layout(
                    width, height, bits_per_pixel, interlace
                )
                scanlines = _ScanlineValidator(
                    layouts,
                    expected,
                    palette_entries=palette_entries if color_type == 3 else None,
                    palette_bit_depth=bit_depth if color_type == 3 else None,
                )
        elif seen_idat and chunk_type != b"IEND":
            idat_finished = True

        checksum = zlib.crc32(chunk_type)
        ihdr_data = bytearray()
        remaining = chunk_length
        while remaining:
            data = source.exact(
                min(remaining, _READ_BYTES),
                f"{chunk_type.decode('ascii')} chunk data",
            )
            remaining -= len(data)
            checksum = zlib.crc32(data, checksum)
            if chunk_type == b"IHDR":
                ihdr_data.extend(data)
            elif chunk_type == b"IDAT":
                idat_bytes += len(data)
                assert inflater is not None and scanlines is not None
                pending = data
                while pending:
                    room = min(
                        _INFLATE_BYTES,
                        scanlines.expected_bytes + 1 - scanlines.total,
                    )
                    if room <= 0:
                        raise ValueError("PNG image data exceeds expected scanlines")
                    try:
                        decoded = inflater.decompress(pending, room)
                    except zlib.error as exc:
                        raise ValueError(f"PNG zlib image data is invalid: {exc}") from None
                    scanlines.consume(decoded)
                    if inflater.unused_data:
                        raise ValueError("PNG image data has bytes after its zlib stream")
                    tail = inflater.unconsumed_tail
                    if tail == pending and not decoded:
                        raise ValueError("PNG zlib validation made no progress")
                    pending = tail

        declared_crc = int.from_bytes(
            source.exact(4, f"{chunk_type.decode('ascii')} CRC"), "big"
        )
        if declared_crc != checksum & 0xFFFF_FFFF:
            raise ValueError(f"PNG {chunk_type.decode('ascii')} chunk CRC does not match")

        if chunk_type == b"IHDR":
            seen_ihdr = True
            (
                width,
                height,
                bits_per_pixel,
                bit_depth,
                parsed_color_type,
                interlace,
            ) = _parse_ihdr(bytes(ihdr_data))
            dimensions = (width, height)
            color_type = parsed_color_type
        elif chunk_type == b"PLTE":
            if color_type in {0, 4}:
                raise ValueError("grayscale PNG must not contain PLTE")
            seen_plte = True
            palette_entries = chunk_length // 3
        elif chunk_type == b"IEND":
            if not seen_idat or idat_bytes == 0:
                raise ValueError("PNG requires a nonempty IDAT sequence before IEND")
            assert inflater is not None and scanlines is not None
            if not inflater.eof:
                raise ValueError("PNG zlib image data is incomplete")
            if inflater.unused_data or inflater.unconsumed_tail:
                raise ValueError("PNG zlib image data has trailing compressed bytes")
            scanlines.finish()
            if source.read(1):
                raise ValueError("PNG has trailing bytes after IEND")
            if file_size is not None and source.total != file_size:
                raise ValueError("PNG file size changed or does not match its stream")
            assert dimensions is not None
            return dimensions


def validate_png_file_descriptor(descriptor: int) -> tuple[int, int]:
    """Validate a regular seekable file descriptor, restoring its offset to zero."""
    opened = os.fstat(descriptor)
    try:
        os.lseek(descriptor, 0, os.SEEK_SET)
        return validate_png_reader(
            lambda size: os.read(descriptor, size), file_size=opened.st_size
        )
    finally:
        os.lseek(descriptor, 0, os.SEEK_SET)


def read_png_dimensions(path: Path) -> tuple[int, int]:
    """Validate a complete bounded PNG and return its width and height."""
    with Path(path).open("rb") as stream:
        file_size = os.fstat(stream.fileno()).st_size
        return validate_png_reader(stream.read, file_size=file_size)
