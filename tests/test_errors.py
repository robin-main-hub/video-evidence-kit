"""Stable public error classification for CLI adapters."""

from __future__ import annotations

import pytest

from video_evidence.errors import classify_exception


@pytest.mark.parametrize(
    ("error", "code", "exit_code"),
    [
        (ValueError("OUTPUT_EXISTS: already present"), "OUTPUT_EXISTS", 3),
        (ValueError("INVALID_INPUT: bad timestamp"), "INVALID_INPUT", 2),
        (ValueError("DEPENDENCY_MISSING: ffmpeg"), "DEPENDENCY_MISSING", 4),
        (ValueError("NETWORK_DISABLED: authorization required"), "NETWORK_DISABLED", 5),
        (ValueError("ACQUISITION_FAILED: ffmpeg failed"), "ACQUISITION_FAILED", 6),
        (ValueError("VERIFICATION_FAILED: invalid pack"), "VERIFICATION_FAILED", 7),
        (FileExistsError("destination exists"), "OUTPUT_EXISTS", 3),
        (TypeError("timestamp must be an integer"), "INVALID_INPUT", 2),
        (RuntimeError("unexpected"), "INTERNAL_ERROR", 1),
    ],
)
def test_classify_exception_maps_stable_codes_by_type_and_prefix_marker(
    error: BaseException,
    code: str,
    exit_code: int,
) -> None:
    classified = classify_exception(error)

    assert classified.code == code
    assert classified.exit_code == exit_code
    assert classified.message


def test_classifier_does_not_match_domain_markers_buried_in_arbitrary_text() -> None:
    classified = classify_exception(
        ValueError("caller wrote OUTPUT_EXISTS: inside an unrelated explanation")
    )

    assert classified.code == "INVALID_INPUT"
    assert classified.exit_code == 2


def test_classifier_requires_a_supported_exception_type_for_markers() -> None:
    classified = classify_exception(RuntimeError("OUTPUT_EXISTS: misleading marker"))

    assert classified.code == "INTERNAL_ERROR"
    assert classified.message == "an internal error occurred"


def test_classifier_sanitizes_paths_urls_tokens_controls_and_multiline_details() -> None:
    classified = classify_exception(
        ValueError(
            "ACQUISITION_FAILED: source /Users/private/movie.mp4 at "
            "https://example.invalid/watch?token=url-secret token=plain-secret "
            "access_token=access-secret\n"
            "Traceback: private detail\x1b[31m"
        )
    )

    assert classified.code == "ACQUISITION_FAILED"
    assert "/Users/private" not in classified.message
    assert "https://" not in classified.message
    assert "url-secret" not in classified.message
    assert "plain-secret" not in classified.message
    assert "access-secret" not in classified.message
    assert "Traceback" not in classified.message
    assert "\x1b" not in classified.message


def test_classifier_redacts_explicit_sensitive_values_with_spaces() -> None:
    secret = "/Users/private folder/frame one.png"

    classified = classify_exception(
        ValueError(f"INVALID_INPUT: could not read {secret}"),
        sensitive_values=(secret,),
    )

    assert secret not in classified.message
    assert "private folder" not in classified.message
