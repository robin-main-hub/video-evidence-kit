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

_CORE_MARKER_RULES = {
    "OUTPUT_EXISTS": ("OUTPUT_EXISTS", (ValueError, FileExistsError)),
    "DEPENDENCY_MISSING": ("DEPENDENCY_MISSING", (ValueError,)),
    "NETWORK_DISABLED": ("NETWORK_DISABLED", (ValueError,)),
    "ACQUISITION_FAILED": ("ACQUISITION_FAILED", (ValueError,)),
    "VERIFICATION_FAILED": ("VERIFICATION_FAILED", (ValueError,)),
    "INVALID_CONFIGURATION": ("ACQUISITION_FAILED", (ValueError,)),
    "DNS_RESOLUTION_FAILED": ("ACQUISITION_FAILED", (ValueError,)),
    "NETWORK_DESTINATION_DENIED": ("ACQUISITION_FAILED", (ValueError,)),
    "UNSAFE_MEDIA_REFERENCE": ("ACQUISITION_FAILED", (ValueError,)),
    "INVALID_OUTPUT": ("ACQUISITION_FAILED", (ValueError,)),
    "INVALID_OUTPUT_PARENT": ("ACQUISITION_FAILED", (ValueError,)),
    "OUTPUT_PARENT_CHANGED": ("ACQUISITION_FAILED", (ValueError,)),
    "OUTPUT_PARENT_UNBOUND": ("ACQUISITION_FAILED", (ValueError,)),
    "DIRECTORY_OPEN_FAILED": ("ACQUISITION_FAILED", (ValueError,)),
    "DIRECTORY_RACE": ("ACQUISITION_FAILED", (ValueError,)),
    "COPY_FAILED": ("ACQUISITION_FAILED", (ValueError, OSError)),
    "RENAME_FAILED": ("ACQUISITION_FAILED", (ValueError, OSError)),
    "CLEANUP_RESIDUAL": ("ACQUISITION_FAILED", (ValueError, RuntimeError)),
    "PLATFORM_UNSAFE": ("DEPENDENCY_MISSING", (ValueError, RuntimeError)),
    "PACK_CHANGED": ("VERIFICATION_FAILED", (ValueError,)),
    "PACK_ROOT_REPLACED": ("VERIFICATION_FAILED", (ValueError,)),
    "FRAME_READ": ("VERIFICATION_FAILED", (ValueError,)),
    "STAGING_CREATE_RACE": ("VERIFICATION_FAILED", (ValueError,)),
    "STAGING_NAMESPACE_MISMATCH": ("VERIFICATION_FAILED", (ValueError,)),
    "PROMOTION_SOURCE_MISMATCH": ("VERIFICATION_FAILED", (ValueError,)),
    "STAGING_PRESERVED": ("VERIFICATION_FAILED", (ValueError,)),
    "STAGING_QUARANTINE_IDENTITY_MISMATCH": (
        "VERIFICATION_FAILED",
        (ValueError,),
    ),
    "STAGING_QUARANTINED": ("VERIFICATION_FAILED", (ValueError,)),
    "STAGING_UNANCHORED": ("VERIFICATION_FAILED", (ValueError,)),
    "ANCHORED_STAGING": ("VERIFICATION_FAILED", (ValueError,)),
    "FINAL_NAMESPACE_MISSING": ("VERIFICATION_FAILED", (ValueError,)),
    "FINAL_RETAINED": ("VERIFICATION_FAILED", (ValueError,)),
    "FINAL_QUARANTINE_IDENTITY_MISMATCH": (
        "VERIFICATION_FAILED",
        (ValueError,),
    ),
    "FINAL_QUARANTINED": ("VERIFICATION_FAILED", (ValueError,)),
}
_MARKER = re.compile(
    r"^(?P<marker>[A-Z][A-Z0-9_]*):(?:\s*(?P<detail>.*))?$"
)
_LEGACY_VERIFICATION_LINES = frozenset(
    {
        "evidence pack verification failed:",
        "evidence pack verification did not return a manifest digest",
    }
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


class CliInputError(ValueError):
    """Raised only for command-line values rejected by the CLI adapter."""


@dataclass(frozen=True)
class ClassifiedError:
    """One stable public error code, sanitized message, and process exit code."""

    code: str
    message: str
    exit_code: int


def _first_line(value: object) -> str:
    text = str(value)
    return text.splitlines()[0] if text.splitlines() else text


def _error_payload(error: BaseException) -> str:
    if isinstance(error, OSError) and isinstance(error.strerror, str):
        return error.strerror
    return str(error)


def exception_marker(error: BaseException) -> str | None:
    """Return only an exact first-token marker from a core exception payload."""
    match = _MARKER.fullmatch(_first_line(_error_payload(error)))
    return match.group("marker") if match is not None else None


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
    first_line = _first_line(_error_payload(error))

    if isinstance(error, CliInputError):
        code = "INVALID_INPUT"
        detail = first_line
    elif isinstance(error, FileExistsError):
        code = "OUTPUT_EXISTS"
        detail = first_line
    elif (
        isinstance(error, ValueError)
        and first_line in _LEGACY_VERIFICATION_LINES
    ):
        code = "VERIFICATION_FAILED"
        detail = ""
    elif isinstance(error, (ValueError, OSError, RuntimeError)):
        marker = _MARKER.fullmatch(first_line)
        marker_name = marker.group("marker") if marker is not None else None
        rule = _CORE_MARKER_RULES.get(marker_name) if marker_name is not None else None
        if (
            marker is not None
            and rule is not None
            and isinstance(error, rule[1])
        ):
            assert marker_name is not None
            code = rule[0]
            detail = marker.group("detail") or ""
        else:
            code = "INTERNAL_ERROR"
            detail = ""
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
