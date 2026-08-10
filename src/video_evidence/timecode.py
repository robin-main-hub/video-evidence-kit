"""Strict millisecond timecode parsing and formatting."""

import re


_TIMECODE_PATTERN = re.compile(
    r"(?P<hours>[0-9]{2,}):(?P<minutes>[0-5][0-9]):"
    r"(?P<seconds>[0-5][0-9])\.(?P<milliseconds>[0-9]{3})"
)


def parse_timecode(value: str) -> int:
    """Parse a canonical ``HH:MM:SS.mmm`` timecode into milliseconds."""
    match = _TIMECODE_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid timecode: {value!r}")

    hours = int(match.group("hours"))
    minutes = int(match.group("minutes"))
    seconds = int(match.group("seconds"))
    milliseconds = int(match.group("milliseconds"))
    return ((hours * 60 + minutes) * 60 + seconds) * 1_000 + milliseconds


def format_timecode(milliseconds: int) -> str:
    """Format nonnegative milliseconds as canonical ``HH:MM:SS.mmm``."""
    if milliseconds < 0:
        raise ValueError("milliseconds must be nonnegative")

    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, remainder = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{remainder:03d}"
