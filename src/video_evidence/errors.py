"""Stable, privacy-safe error classification for public adapters."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass


ERROR_EXIT_CODES = {
    "INTERNAL_ERROR": 1,
    "INVALID_INPUT": 2,
    "OUTPUT_EXISTS": 3,
    "DEPENDENCY_MISSING": 4,
    "NETWORK_DISABLED": 5,
    "ACQUISITION_FAILED": 6,
    "VERIFICATION_FAILED": 7,
}

_DOMAIN_CODES = frozenset(ERROR_EXIT_CODES) - {"INTERNAL_ERROR"}
_MARKER = re.compile(
    r"^(?P<code>"
    + "|".join(sorted(_DOMAIN_CODES))
    + r")(?:\s*:\s*(?P<detail>.*))?$"
)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_URL = re.compile(r"(?i)(?:https?|file|ftp)://[^\s]+")
_WINDOWS_PATH = re.compile(r"(?i)\b[A-Z]:[\\/][^\s]+")
_POSIX_PATH = re.compile(r"(?<![A-Za-z0-9_.-])/(?:[^\s]+)")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[-_]?key|access[-_]?token|refresh[-_]?token|client[-_]?secret|"
    r"authorization|password|secret|token)"
    r"\s*[:=]\s*[^\s,;]+"
)
_BEARER_TOKEN = re.compile(r"(?i)\bbearer\s+[^\s,;]+")
_MAX_MESSAGE_CHARS = 240

_DEFAULT_MESSAGES = {
    "OUTPUT_EXISTS": "output already exists",
    "INVALID_INPUT": "invalid input",
    "DEPENDENCY_MISSING": "a required dependency is unavailable",
    "NETWORK_DISABLED": "network access is disabled",
    "ACQUISITION_FAILED": "acquisition failed",
    "VERIFICATION_FAILED": "verification failed",
    "INTERNAL_ERROR": "an internal error occurred",
}


@dataclass(frozen=True)
class ClassifiedError:
    """One stable public error code, sanitized message, and process exit code."""

    code: str
    message: str
    exit_code: int


def _first_line(value: object) -> str:
    text = str(value)
    return text.splitlines()[0] if text.splitlines() else text


def _sanitize_message(value: object, sensitive_values: Sequence[object]) -> str:
    text = _ANSI_ESCAPE.sub("", _first_line(value))
    secrets = sorted(
        {
            str(item)
            for item in sensitive_values
            if item is not None and str(item)
        },
        key=len,
        reverse=True,
    )
    for secret in secrets:
        text = text.replace(secret, "<redacted>")
    text = _URL.sub("<redacted>", text)
    text = _WINDOWS_PATH.sub("<redacted>", text)
    text = _POSIX_PATH.sub("<redacted>", text)
    text = _SECRET_ASSIGNMENT.sub(r"\1=<redacted>", text)
    text = _BEARER_TOKEN.sub("Bearer <redacted>", text)
    text = "".join(character if character.isprintable() else " " for character in text)
    return " ".join(text.split())[:_MAX_MESSAGE_CHARS]


def classify_exception(
    error: BaseException,
    *,
    sensitive_values: Sequence[object] = (),
) -> ClassifiedError:
    """Classify an exception without substring guessing or private-data leakage.

    Domain markers are honored only when they occupy the complete first line of a
    ``ValueError``. Concrete exception types cover the two marker-free public
    cases. Everything else fails closed as ``INTERNAL_ERROR``.
    """
    code: str
    detail: str
    first_line = _first_line(error)

    if isinstance(error, FileExistsError):
        code = "OUTPUT_EXISTS"
        detail = first_line
    elif isinstance(error, ValueError):
        marker = _MARKER.fullmatch(first_line)
        if marker is None:
            code = "INVALID_INPUT"
            detail = first_line
        else:
            code = marker.group("code")
            detail = marker.group("detail") or ""
    elif isinstance(error, TypeError):
        code = "INVALID_INPUT"
        detail = first_line
    else:
        code = "INTERNAL_ERROR"
        detail = ""

    if code == "INTERNAL_ERROR":
        message = _DEFAULT_MESSAGES[code]
    else:
        message = _sanitize_message(detail, sensitive_values)
        if not message:
            message = _DEFAULT_MESSAGES[code]
    return ClassifiedError(code, message, ERROR_EXIT_CODES[code])
