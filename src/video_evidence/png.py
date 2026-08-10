"""Minimal PNG header inspection without image-decoding dependencies."""

from pathlib import Path
from typing import BinaryIO


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_IHDR_LENGTH = 13
_MAX_DIMENSION = 0x7FFF_FFFF


def _read_exact(stream: BinaryIO, size: int, description: str) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ValueError(f"truncated PNG {description}")
    return data


def read_png_dimensions(path: Path) -> tuple[int, int]:
    """Read width and height from a PNG whose first chunk is a complete IHDR."""
    with path.open("rb") as stream:
        signature = _read_exact(stream, len(_PNG_SIGNATURE), "signature")
        if signature != _PNG_SIGNATURE:
            raise ValueError("invalid PNG signature")

        chunk_length = int.from_bytes(
            _read_exact(stream, 4, "IHDR length"), byteorder="big"
        )
        chunk_type = _read_exact(stream, 4, "IHDR type")
        if chunk_type != b"IHDR":
            raise ValueError("PNG first chunk must be IHDR")
        if chunk_length != _IHDR_LENGTH:
            raise ValueError("PNG IHDR length must be 13 bytes")

        ihdr_data = _read_exact(stream, _IHDR_LENGTH, "IHDR data")
        _read_exact(stream, 4, "IHDR CRC")

    width = int.from_bytes(ihdr_data[:4], byteorder="big")
    height = int.from_bytes(ihdr_data[4:8], byteorder="big")
    if not (1 <= width <= _MAX_DIMENSION and 1 <= height <= _MAX_DIMENSION):
        raise ValueError(f"PNG dimensions must be between 1 and {_MAX_DIMENSION}")
    return width, height
