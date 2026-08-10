"""Stable public error classification for CLI adapters."""

from __future__ import annotations

import errno

import pytest

from video_evidence.errors import CliInputError, classify_exception


@pytest.mark.parametrize(
    ("error", "code", "exit_code"),
    [
        (CliInputError("bad timestamp"), "INVALID_INPUT", 2),
        (ValueError("OUTPUT_EXISTS: already present"), "OUTPUT_EXISTS", 3),
        (ValueError("DEPENDENCY_MISSING: ffmpeg"), "DEPENDENCY_MISSING", 4),
        (ValueError("NETWORK_DISABLED: authorization required"), "NETWORK_DISABLED", 5),
        (ValueError("ACQUISITION_FAILED: ffmpeg failed"), "ACQUISITION_FAILED", 6),
        (ValueError("VERIFICATION_FAILED: invalid pack"), "VERIFICATION_FAILED", 7),
        (FileExistsError("destination exists"), "OUTPUT_EXISTS", 3),
        (RuntimeError("unexpected"), "INTERNAL_ERROR", 1),
    ],
)
def test_classify_exception_maps_stable_public_codes(
    error: BaseException,
    code: str,
    exit_code: int,
) -> None:
    classified = classify_exception(error)

    assert classified.code == code
    assert classified.exit_code == exit_code
    assert classified.message


@pytest.mark.parametrize(
    ("marker", "code", "exit_code"),
    [
        ("INVALID_CONFIGURATION", "ACQUISITION_FAILED", 6),
        ("DNS_RESOLUTION_FAILED", "ACQUISITION_FAILED", 6),
        ("NETWORK_DESTINATION_DENIED", "ACQUISITION_FAILED", 6),
        ("UNSAFE_MEDIA_REFERENCE", "ACQUISITION_FAILED", 6),
        ("INVALID_OUTPUT", "ACQUISITION_FAILED", 6),
        ("INVALID_OUTPUT_PARENT", "ACQUISITION_FAILED", 6),
        ("OUTPUT_PARENT_CHANGED", "ACQUISITION_FAILED", 6),
        ("OUTPUT_PARENT_UNBOUND", "ACQUISITION_FAILED", 6),
        ("DIRECTORY_OPEN_FAILED", "ACQUISITION_FAILED", 6),
        ("DIRECTORY_RACE", "ACQUISITION_FAILED", 6),
        ("COPY_FAILED", "ACQUISITION_FAILED", 6),
        ("RENAME_FAILED", "ACQUISITION_FAILED", 6),
        ("CLEANUP_RESIDUAL", "ACQUISITION_FAILED", 6),
        ("PLATFORM_UNSAFE", "DEPENDENCY_MISSING", 4),
        ("PACK_CHANGED", "VERIFICATION_FAILED", 7),
        ("PACK_ROOT_REPLACED", "VERIFICATION_FAILED", 7),
        ("FRAME_READ", "VERIFICATION_FAILED", 7),
        ("STAGING_CREATE_RACE", "VERIFICATION_FAILED", 7),
        ("STAGING_NAMESPACE_MISMATCH", "VERIFICATION_FAILED", 7),
        ("PROMOTION_SOURCE_MISMATCH", "VERIFICATION_FAILED", 7),
        ("STAGING_PRESERVED", "VERIFICATION_FAILED", 7),
        ("STAGING_QUARANTINE_IDENTITY_MISMATCH", "VERIFICATION_FAILED", 7),
        ("STAGING_QUARANTINED", "VERIFICATION_FAILED", 7),
        ("STAGING_UNANCHORED", "VERIFICATION_FAILED", 7),
        ("ANCHORED_STAGING", "VERIFICATION_FAILED", 7),
        ("FINAL_NAMESPACE_MISSING", "VERIFICATION_FAILED", 7),
        ("FINAL_RETAINED", "VERIFICATION_FAILED", 7),
        ("FINAL_QUARANTINE_IDENTITY_MISMATCH", "VERIFICATION_FAILED", 7),
        ("FINAL_QUARANTINED", "VERIFICATION_FAILED", 7),
    ],
)
def test_classifier_maps_audited_core_marker_tokens_exactly(
    marker: str,
    code: str,
    exit_code: int,
) -> None:
    classified = classify_exception(ValueError(f"{marker}: bounded detail"))

    assert classified.code == code
    assert classified.exit_code == exit_code


def test_classifier_reads_the_exact_oseerror_payload_marker() -> None:
    classified = classify_exception(
        OSError(errno.EIO, "RENAME_FAILED: atomic promotion failed")
    )

    assert classified.code == "ACQUISITION_FAILED"
    assert classified.exit_code == 6


def test_classifier_maps_runtime_platform_capability_marker_only() -> None:
    classified = classify_exception(
        RuntimeError("PLATFORM_UNSAFE: atomic rename unavailable")
    )

    assert classified.code == "DEPENDENCY_MISSING"
    assert classified.exit_code == 4


def test_classifier_accepts_actual_runtime_cleanup_residual_marker() -> None:
    classified = classify_exception(
        RuntimeError("CLEANUP_RESIDUAL: private publication cleanup failed")
    )

    assert classified.code == "ACQUISITION_FAILED"
    assert classified.exit_code == 6


@pytest.mark.parametrize(
    "error",
    [
        ValueError("caller wrote OUTPUT_EXISTS: inside an unrelated explanation"),
        ValueError("INVALID_INPUT: forged legacy marker"),
        ValueError("UNKNOWN_MARKER: private implementation detail"),
        ValueError("unmarked private implementation detail"),
        TypeError("programming contract violation"),
    ],
)
def test_unrecognized_value_errors_and_all_type_errors_are_generic_internal_errors(
    error: BaseException,
) -> None:
    classified = classify_exception(error)

    assert classified.code == "INTERNAL_ERROR"
    assert classified.exit_code == 1
    assert classified.message == "an internal error occurred"


def test_classifier_requires_an_exact_first_marker_token() -> None:
    for error in (
        ValueError("prefix DNS_RESOLUTION_FAILED: not first"),
        ValueError("DNS_RESOLUTION_FAILED_SUFFIX: not exact"),
        RuntimeError("OUTPUT_EXISTS: wrong supported type-marker pair"),
    ):
        classified = classify_exception(error)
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


def test_cli_input_error_redacts_explicit_sensitive_values_with_spaces() -> None:
    secret = "/Users/private folder/frame one.png"

    classified = classify_exception(
        CliInputError(f"could not read {secret}"),
        sensitive_values=(secret,),
    )

    assert classified.code == "INVALID_INPUT"
    assert secret not in classified.message
    assert "private folder" not in classified.message
