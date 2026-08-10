"""Fail-closed import and sealing of existing PNG evidence frames."""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import stat
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .manifest import MAX_DECLARED_TOTAL_BYTES, MAX_FRAMES
from .manifest import _build_manifest_fd as build_manifest
from .manifest import _verify_pack_fd as verify_pack


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MAX_PNG_DIMENSION = 0x7FFF_FFFF
_MAX_PNG_CHUNK_BYTES = 256 * 1024 * 1024
_MAX_PNG_CHUNKS = 100_000
_COPY_CHUNK_BYTES = 1024 * 1024
_RENAME_NOREPLACE = 1
_RENAME_EXCL = 0x00000004

_StatIdentity = tuple[int, int, int, int, int, int]
_NodeIdentity = tuple[int, int, int]


@dataclass(frozen=True)
class FrameInput:
    """One caller-ordered PNG frame and its nonnegative timestamp."""

    path: Path
    timestamp_ms: int


@dataclass(frozen=True)
class _OpenFrame:
    descriptor: int
    timestamp_ms: int
    identity: _StatIdentity


class _NoClobberRenameUnavailable(RuntimeError):
    """Raised when this platform cannot atomically rename without replacement."""


def _stat_identity(value: os.stat_result) -> _StatIdentity:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _node_identity(value: os.stat_result) -> _NodeIdentity:
    return value.st_dev, value.st_ino, value.st_ctime_ns


def _same_inode(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def _safe_label(value: str) -> str:
    return value.encode("unicode_escape", errors="backslashreplace").decode("ascii")


def _entry_stat(directory_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _entry_exists(directory_fd: int, name: str) -> bool:
    return _entry_stat(directory_fd, name) is not None


def _directory_flags() -> int:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    if not nofollow or not directory:
        raise ValueError("PLATFORM_UNSAFE: directory no-follow support is required")
    return os.O_RDONLY | nofollow | directory | getattr(os, "O_CLOEXEC", 0)


def _open_parent_directory(path: Path) -> int:
    try:
        descriptor = os.open(path, _directory_flags())
    except OSError:
        raise ValueError("INVALID_OUTPUT_PARENT: parent must be a no-follow directory") from None
    opened = os.fstat(descriptor)
    if not stat.S_ISDIR(opened.st_mode):
        os.close(descriptor)
        raise ValueError("INVALID_OUTPUT_PARENT: parent must be a directory")
    return descriptor


def _open_child_directory(directory_fd: int, name: str) -> tuple[int, os.stat_result]:
    before = _entry_stat(directory_fd, name)
    if before is None or not stat.S_ISDIR(before.st_mode):
        raise ValueError(f"DIRECTORY_OPEN_FAILED: {_safe_label(name)} is not a directory")
    try:
        descriptor = os.open(name, _directory_flags(), dir_fd=directory_fd)
    except OSError:
        raise ValueError(
            f"DIRECTORY_OPEN_FAILED: cannot open {_safe_label(name)} without following"
        ) from None
    opened = os.fstat(descriptor)
    if _stat_identity(before) != _stat_identity(opened):
        os.close(descriptor)
        raise ValueError(f"DIRECTORY_RACE: {_safe_label(name)} changed while opening")
    return descriptor, opened


def _read_exact(descriptor: int, size: int, description: str) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = os.read(descriptor, remaining)
        if not chunk:
            raise ValueError(f"truncated PNG {description}")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _validate_png_descriptor(descriptor: int) -> None:
    opened = os.fstat(descriptor)
    if opened.st_size > MAX_DECLARED_TOTAL_BYTES:
        raise ValueError("PNG exceeds the evidence-pack byte budget")
    os.lseek(descriptor, 0, os.SEEK_SET)
    signature = _read_exact(descriptor, len(_PNG_SIGNATURE), "signature")
    if signature != _PNG_SIGNATURE:
        raise ValueError("invalid PNG signature")

    seen_ihdr = False
    seen_idat = False
    chunk_count = 0
    while True:
        chunk_count += 1
        if chunk_count > _MAX_PNG_CHUNKS:
            raise ValueError("PNG contains too many chunks")
        chunk_header = _read_exact(descriptor, 8, "chunk header")
        chunk_length = int.from_bytes(chunk_header[:4], "big")
        chunk_type = chunk_header[4:]
        if chunk_length > _MAX_PNG_CHUNK_BYTES:
            raise ValueError("PNG chunk length exceeds the bounded import limit")
        if not all(
            ord("A") <= value <= ord("Z") or ord("a") <= value <= ord("z")
            for value in chunk_type
        ):
            raise ValueError("PNG chunk type must contain ASCII letters")
        if chunk_count == 1 and (chunk_type != b"IHDR" or chunk_length != 13):
            raise ValueError("PNG first chunk must be a 13-byte IHDR")
        if chunk_type == b"IHDR" and seen_ihdr:
            raise ValueError("PNG must contain exactly one IHDR")
        if chunk_type == b"IEND" and chunk_length != 0:
            raise ValueError("PNG IEND chunk must have zero length")

        checksum = zlib.crc32(chunk_type)
        ihdr_data = bytearray()
        remaining = chunk_length
        while remaining:
            data = _read_exact(
                descriptor,
                min(remaining, _COPY_CHUNK_BYTES),
                f"{chunk_type.decode('ascii')} chunk data",
            )
            checksum = zlib.crc32(data, checksum)
            if chunk_type == b"IHDR":
                ihdr_data.extend(data)
            remaining -= len(data)
        declared_checksum = int.from_bytes(
            _read_exact(descriptor, 4, f"{chunk_type.decode('ascii')} CRC"),
            "big",
        )
        if declared_checksum != checksum & 0xFFFF_FFFF:
            raise ValueError(
                f"PNG {chunk_type.decode('ascii')} chunk CRC does not match"
            )

        if chunk_type == b"IHDR":
            seen_ihdr = True
            width = int.from_bytes(ihdr_data[:4], "big")
            height = int.from_bytes(ihdr_data[4:8], "big")
            if not (
                1 <= width <= _MAX_PNG_DIMENSION
                and 1 <= height <= _MAX_PNG_DIMENSION
            ):
                raise ValueError("PNG dimensions are invalid")
        elif chunk_type == b"IDAT":
            seen_idat = True
        elif chunk_type == b"IEND":
            if not seen_idat:
                raise ValueError("PNG must contain at least one IDAT before IEND")
            if os.read(descriptor, 1):
                raise ValueError("PNG has trailing bytes after IEND")
            break

    os.lseek(descriptor, 0, os.SEEK_SET)


def _open_frame(frame: FrameInput, index: int) -> _OpenFrame:
    try:
        source = Path(frame.path)
    except TypeError:
        raise ValueError(f"INVALID_INPUT: input {index} path must be path-like") from None

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow:
        raise ValueError("PLATFORM_UNSAFE: input validation requires O_NOFOLLOW")
    flags = (
        os.O_RDONLY
        | nofollow
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(source, flags)
    except OSError:
        raise ValueError(
            f"INVALID_INPUT: input {index} is missing, a symlink, or unsafe"
        ) from None

    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError(f"INVALID_INPUT: input {index} must be a regular file")
        try:
            _validate_png_descriptor(descriptor)
        except ValueError as exc:
            raise ValueError(f"INVALID_INPUT: input {index} is not a valid PNG: {exc}") from None
        final = os.fstat(descriptor)
        if _stat_identity(opened) != _stat_identity(final):
            raise ValueError(f"INVALID_INPUT: input {index} changed during validation")
        return _OpenFrame(descriptor, frame.timestamp_ms, _stat_identity(final))
    except BaseException:
        os.close(descriptor)
        raise


def _prepare_inputs(inputs: Sequence[FrameInput]) -> list[_OpenFrame]:
    if isinstance(inputs, (str, bytes)) or not isinstance(inputs, Sequence):
        raise ValueError("INVALID_INPUT: inputs must be a nonempty sequence")
    frames = tuple(inputs)
    if not frames:
        raise ValueError("INVALID_INPUT: inputs must contain at least one frame")
    if len(frames) > MAX_FRAMES:
        raise ValueError(f"INVALID_INPUT: inputs may contain at most {MAX_FRAMES} frames")

    previous_timestamp: int | None = None
    for index, frame in enumerate(frames, start=1):
        if not isinstance(frame, FrameInput):
            raise ValueError(f"INVALID_INPUT: input {index} must be a FrameInput")
        timestamp_ms = frame.timestamp_ms
        if not isinstance(timestamp_ms, int) or isinstance(timestamp_ms, bool):
            raise ValueError(f"INVALID_INPUT: input {index} timestamp_ms must be an int")
        if timestamp_ms < 0:
            raise ValueError(f"INVALID_INPUT: input {index} timestamp_ms must be nonnegative")
        if previous_timestamp is not None and timestamp_ms <= previous_timestamp:
            raise ValueError("INVALID_INPUT: timestamps must be unique and strictly increasing")
        previous_timestamp = timestamp_ms

    opened: list[_OpenFrame] = []
    try:
        for index, frame in enumerate(frames, start=1):
            opened.append(_open_frame(frame, index))
        return opened
    except BaseException:
        for item in opened:
            os.close(item.descriptor)
        raise


def _write_all(descriptor: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = os.write(descriptor, remaining)
        if written <= 0:
            raise OSError("COPY_FAILED: frame write made no progress")
        remaining = remaining[written:]


def _copy_fd(source: _OpenFrame, destination_descriptor: int) -> None:
    if _stat_identity(os.fstat(source.descriptor)) != source.identity:
        raise ValueError("INVALID_INPUT: input changed before copy")

    os.lseek(source.descriptor, 0, os.SEEK_SET)
    byte_count = 0
    while True:
        chunk = os.read(source.descriptor, _COPY_CHUNK_BYTES)
        if not chunk:
            break
        _write_all(destination_descriptor, chunk)
        byte_count += len(chunk)
    os.fsync(destination_descriptor)

    if byte_count != source.identity[3]:
        raise ValueError("INVALID_INPUT: input size changed during copy")
    if _stat_identity(os.fstat(source.descriptor)) != source.identity:
        raise ValueError("INVALID_INPUT: input changed during copy")


def _attempt_failure_fsync(
    descriptor: int, error: BaseException, failure_code: str
) -> bool:
    try:
        os.fsync(descriptor)
    except OSError:
        error.add_note(failure_code)
        return False
    return True


def _populate_staging(
    staging_descriptor: int, opened: Sequence[_OpenFrame]
) -> list[dict[str, object]]:
    frames_descriptor: int | None = None
    try:
        os.fchmod(staging_descriptor, 0o700)
        os.fsync(staging_descriptor)
        os.mkdir("frames", mode=0o700, dir_fd=staging_descriptor)
        os.fsync(staging_descriptor)
        frames_descriptor, _ = _open_child_directory(staging_descriptor, "frames")
        os.fchmod(frames_descriptor, 0o700)
        os.fsync(frames_descriptor)

        frame_specs: list[dict[str, object]] = []
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if not nofollow:
            raise ValueError("PLATFORM_UNSAFE: output no-follow support is required")
        destination_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | nofollow
            | getattr(os, "O_CLOEXEC", 0)
        )
        for index, source in enumerate(opened, start=1):
            name = f"F{index:03d}-{source.timestamp_ms:012d}.png"
            destination_descriptor = os.open(
                name,
                destination_flags,
                0o600,
                dir_fd=frames_descriptor,
            )
            try:
                created = os.fstat(destination_descriptor)
                if not stat.S_ISREG(created.st_mode):
                    raise OSError("COPY_FAILED: exclusive destination is not regular")
                os.fchmod(destination_descriptor, 0o600)
                try:
                    _copy_fd(source, destination_descriptor)
                except BaseException as copy_error:
                    _attempt_failure_fsync(
                        destination_descriptor,
                        copy_error,
                        "PARTIAL_OUTPUT_FSYNC_FAILED",
                    )
                    raise
            finally:
                os.close(destination_descriptor)
            frame_specs.append(
                {
                    "path": f"frames/{name}",
                    "timestamp_ms": source.timestamp_ms,
                }
            )

        os.fsync(frames_descriptor)
        os.fsync(staging_descriptor)
        return frame_specs
    except BaseException as population_error:
        if frames_descriptor is not None:
            _attempt_failure_fsync(
                frames_descriptor,
                population_error,
                "PARTIAL_FRAMES_FSYNC_FAILED",
            )
        _attempt_failure_fsync(
            staging_descriptor,
            population_error,
            "PARTIAL_STAGING_FSYNC_FAILED",
        )
        raise
    finally:
        if frames_descriptor is not None:
            os.close(frames_descriptor)


def _raise_rename_error(error_number: int, destination_name: str) -> None:
    safe_destination = _safe_label(destination_name)
    if error_number in {errno.EEXIST, errno.ENOTEMPTY}:
        raise FileExistsError(
            error_number,
            f"OUTPUT_EXISTS: destination already exists: {safe_destination}",
            safe_destination,
        )
    unsupported = {
        errno.ENOSYS,
        errno.EINVAL,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        errno.EOPNOTSUPP,
    }
    if error_number in unsupported:
        raise _NoClobberRenameUnavailable(
            "PLATFORM_UNSAFE: atomic no-clobber rename is unavailable"
        )
    raise OSError(
        error_number,
        f"RENAME_FAILED: {os.strerror(error_number)}",
        safe_destination,
    )


def _rename_noreplace_at(
    parent_descriptor: int, source_name: str, destination_name: str
) -> None:
    """Atomically rename sibling entries without replacement through a parent FD."""
    system = platform.system()
    library = ctypes.CDLL(None, use_errno=True)
    source_bytes = os.fsencode(source_name)
    destination_bytes = os.fsencode(destination_name)
    ctypes.set_errno(0)

    if system == "Darwin":
        renameatx = getattr(library, "renameatx_np", None)
        if renameatx is None:
            raise _NoClobberRenameUnavailable(
                "PLATFORM_UNSAFE: renameatx_np(RENAME_EXCL) is unavailable"
            )
        renameatx.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameatx.restype = ctypes.c_int
        result = renameatx(
            parent_descriptor,
            source_bytes,
            parent_descriptor,
            destination_bytes,
            _RENAME_EXCL,
        )
    elif system == "Linux":
        renameat2 = getattr(library, "renameat2", None)
        if renameat2 is None:
            raise _NoClobberRenameUnavailable(
                "PLATFORM_UNSAFE: renameat2(RENAME_NOREPLACE) is unavailable"
            )
        renameat2.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int
        result = renameat2(
            parent_descriptor,
            source_bytes,
            parent_descriptor,
            destination_bytes,
            _RENAME_NOREPLACE,
        )
    else:
        raise _NoClobberRenameUnavailable(
            f"PLATFORM_UNSAFE: no atomic no-clobber rename on {_safe_label(system)}"
        )

    if result != 0:
        _raise_rename_error(ctypes.get_errno(), destination_name)


def _find_anchored_name(parent_descriptor: int, anchored_descriptor: int) -> str | None:
    anchored = os.fstat(anchored_descriptor)
    matches: list[str] = []
    with os.scandir(parent_descriptor) as entries:
        for entry in entries:
            candidate = _entry_stat(parent_descriptor, entry.name)
            if candidate is not None and _same_inode(candidate, anchored):
                matches.append(entry.name)
    if len(matches) == 1:
        return matches[0]
    return None


def _sync_for_quarantine(
    frames_descriptor: int | None,
    staging_descriptor: int,
    parent_descriptor: int,
    error: BaseException,
    phase: str,
) -> bool:
    durable = True
    targets: list[tuple[int, str]] = []
    if frames_descriptor is not None:
        targets.append((frames_descriptor, "FRAMES"))
    targets.extend(
        (
            (staging_descriptor, "STAGING"),
            (parent_descriptor, "PARENT"),
        )
    )
    for descriptor, subject in targets:
        try:
            os.fsync(descriptor)
        except OSError:
            durable = False
            error.add_note(f"{phase}_{subject}_FSYNC_FAILED")
    return durable


def _quarantine_anchored_staging_open(
    parent_descriptor: int,
    staging_descriptor: int,
    frames_descriptor: int | None,
    failed_name: str,
    error: BaseException,
) -> str:
    prior_notes = getattr(error, "__notes__", ())
    durable = not any("FSYNC_FAILED" in note for note in prior_notes)
    durable = _sync_for_quarantine(
        frames_descriptor,
        staging_descriptor,
        parent_descriptor,
        error,
        "PRE_QUARANTINE",
    ) and durable
    source_name = _find_anchored_name(parent_descriptor, staging_descriptor)
    if source_name is None:
        return "STAGING_PRESERVED: anchored inode has no unique sibling name"
    if _entry_exists(parent_descriptor, failed_name):
        return (
            "STAGING_PRESERVED: quarantine destination exists; anchored name is "
            f"{_safe_label(source_name)}"
        )
    try:
        _rename_noreplace_at(parent_descriptor, source_name, failed_name)
    except BaseException as quarantine_error:
        return (
            "STAGING_PRESERVED: safe quarantine unavailable or raced; anchored name is "
            f"{_safe_label(source_name)}; error={type(quarantine_error).__name__}"
        )
    quarantined = _entry_stat(parent_descriptor, failed_name)
    if quarantined is None or not _same_inode(
        quarantined, os.fstat(staging_descriptor)
    ):
        return "STAGING_QUARANTINE_IDENTITY_MISMATCH: failed-staging is not anchored inode"
    durable = (
        _sync_for_quarantine(
            frames_descriptor,
            staging_descriptor,
            parent_descriptor,
            error,
            "POST_QUARANTINE",
        )
        and durable
    )
    suffix = "DURABILITY_CONFIRMED" if durable else "DURABILITY_UNCONFIRMED"
    return f"STAGING_QUARANTINED: {_safe_label(failed_name)}; {suffix}"


def _quarantine_anchored_staging(
    parent_descriptor: int,
    staging_descriptor: int,
    failed_name: str,
    error: BaseException,
) -> str:
    frames_descriptor: int | None = None
    try:
        try:
            frames_descriptor, _ = _open_child_directory(
                staging_descriptor, "frames"
            )
        except (OSError, ValueError):
            frames_descriptor = None
        return _quarantine_anchored_staging_open(
            parent_descriptor,
            staging_descriptor,
            frames_descriptor,
            failed_name,
            error,
        )
    finally:
        if frames_descriptor is not None:
            os.close(frames_descriptor)


def _anchored_staging_note(parent_descriptor: int, staging_descriptor: int) -> str:
    name = _find_anchored_name(parent_descriptor, staging_descriptor)
    if name is None:
        return "ANCHORED_STAGING: retained descriptor has no unique sibling name"
    return f"ANCHORED_STAGING: {_safe_label(name)}"


def _quarantine_mismatched_final(
    parent_descriptor: int,
    output_name: str,
    failed_name: str,
    expected: os.stat_result | None,
    error: BaseException,
) -> str:
    if expected is None:
        return "FINAL_NAMESPACE_MISSING: promoted name is absent"
    current = _entry_stat(parent_descriptor, output_name)
    if current is None or not _same_inode(current, expected):
        return "FINAL_RETAINED: promoted name changed before safe quarantine"
    if _entry_exists(parent_descriptor, failed_name):
        return "FINAL_RETAINED: quarantine destination exists"
    try:
        _rename_noreplace_at(parent_descriptor, output_name, failed_name)
    except BaseException as quarantine_error:
        return (
            "FINAL_RETAINED: safe quarantine unavailable or raced; "
            f"error={type(quarantine_error).__name__}"
        )
    quarantined = _entry_stat(parent_descriptor, failed_name)
    if quarantined is None or not _same_inode(quarantined, expected):
        return "FINAL_QUARANTINE_IDENTITY_MISMATCH: failed-staging identity differs"
    try:
        os.fsync(parent_descriptor)
    except OSError:
        error.add_note("FINAL_QUARANTINE_PARENT_FSYNC_FAILED")
        return f"FINAL_QUARANTINED: {_safe_label(failed_name)}; DURABILITY_UNCONFIRMED"
    return f"FINAL_QUARANTINED: {_safe_label(failed_name)}; DURABILITY_CONFIRMED"


def _ensure_destinations_absent(
    parent_descriptor: int, output_name: str, staging_name: str, failed_name: str
) -> None:
    for name in (output_name, staging_name, failed_name):
        if _entry_exists(parent_descriptor, name):
            raise ValueError(
                f"OUTPUT_EXISTS: destination already exists: {_safe_label(name)}"
            )


def _open_promoted_directory(
    parent_descriptor: int, output_name: str
) -> tuple[int | None, os.stat_result | None]:
    expected = _entry_stat(parent_descriptor, output_name)
    if expected is None:
        return None, None
    if not stat.S_ISDIR(expected.st_mode) or stat.S_ISLNK(expected.st_mode):
        return None, expected
    try:
        descriptor = os.open(
            output_name, _directory_flags(), dir_fd=parent_descriptor
        )
    except OSError:
        return None, expected
    opened = os.fstat(descriptor)
    if not _same_inode(expected, opened):
        os.close(descriptor)
        return None, expected
    return descriptor, opened


def _import_frames_fd(
    inputs: Sequence[FrameInput],
    parent_fd: int,
    output_name: str,
    metadata: Mapping[str, object],
    display_path: Path,
) -> Path:
    """Seal and promote a pack relative to a caller-retained parent descriptor."""
    if (
        not isinstance(output_name, str)
        or not output_name
        or output_name in {".", ".."}
        or Path(output_name).name != output_name
    ):
        raise ValueError("INVALID_OUTPUT: output_name must be one safe sibling name")
    try:
        output = Path(display_path)
    except TypeError:
        raise ValueError("INVALID_OUTPUT: display_path must be path-like") from None
    if output.name != output_name:
        raise ValueError("INVALID_OUTPUT: display_path must name output_name")
    try:
        retained_parent = os.fstat(parent_fd)
    except OSError:
        raise ValueError("INVALID_OUTPUT_PARENT: retained parent is unavailable") from None
    if not stat.S_ISDIR(retained_parent.st_mode):
        raise ValueError("INVALID_OUTPUT_PARENT: retained parent must be a directory")

    parent_descriptor = parent_fd
    staging_name = f"{output_name}.staging"
    failed_name = f"{output_name}.failed-staging"

    opened: list[_OpenFrame] = []
    staging_descriptor: int | None = None
    final_descriptor: int | None = None
    staging_created = False
    promoted = False
    mismatch_handled = False
    try:
        _ensure_destinations_absent(
            parent_descriptor, output_name, staging_name, failed_name
        )
        opened = _prepare_inputs(inputs)

        try:
            os.mkdir(staging_name, mode=0o700, dir_fd=parent_descriptor)
        except FileExistsError:
            raise ValueError(
                f"OUTPUT_EXISTS: staging already exists: {_safe_label(staging_name)}"
            ) from None
        staging_created = True
        created = _entry_stat(parent_descriptor, staging_name)
        if created is None or not stat.S_ISDIR(created.st_mode):
            raise ValueError("STAGING_CREATE_RACE: created staging is not a directory")
        staging_descriptor, retained = _open_child_directory(
            parent_descriptor, staging_name
        )
        if _stat_identity(created) != _stat_identity(retained):
            raise ValueError("STAGING_CREATE_RACE: staging changed before retention")

        os.fchmod(staging_descriptor, 0o700)
        os.fsync(staging_descriptor)
        os.fsync(parent_descriptor)

        frame_specs = _populate_staging(staging_descriptor, opened)
        build_manifest(staging_descriptor, metadata, frame_specs)
        staging_report = verify_pack(staging_descriptor)
        staging_report.raise_for_errors()

        current_staging = _entry_stat(parent_descriptor, staging_name)
        if current_staging is None or not _same_inode(
            current_staging, os.fstat(staging_descriptor)
        ):
            raise ValueError("STAGING_NAMESPACE_MISMATCH: staging name changed")
        for candidate in (output_name, failed_name):
            if _entry_exists(parent_descriptor, candidate):
                raise ValueError(
                    f"OUTPUT_EXISTS: destination appeared: {_safe_label(candidate)}"
                )

        try:
            _rename_noreplace_at(parent_descriptor, staging_name, output_name)
        except FileExistsError:
            raise ValueError(
                f"OUTPUT_EXISTS: output appeared during promotion: {_safe_label(output_name)}"
            ) from None

        final_descriptor, final_namespace = _open_promoted_directory(
            parent_descriptor, output_name
        )
        retained_after_rename = os.fstat(staging_descriptor)
        if (
            final_descriptor is None
            or final_namespace is None
            or _node_identity(final_namespace) != _node_identity(retained_after_rename)
        ):
            error = ValueError(
                "PROMOTION_SOURCE_MISMATCH: final name is not retained staging inode"
            )
            error.add_note(
                _quarantine_mismatched_final(
                    parent_descriptor,
                    output_name,
                    failed_name,
                    final_namespace,
                    error,
                )
            )
            error.add_note(
                _anchored_staging_note(parent_descriptor, staging_descriptor)
            )
            mismatch_handled = True
            raise error

        promoted = True
        os.fsync(final_descriptor)
        os.fsync(parent_descriptor)
        final_report = verify_pack(final_descriptor)
        final_report.raise_for_errors()

        final_path_stat = _entry_stat(parent_descriptor, output_name)
        if final_path_stat is None or _node_identity(final_path_stat) != _node_identity(
            os.fstat(final_descriptor)
        ):
            error = ValueError(
                "PROMOTION_SOURCE_MISMATCH: final name changed during verification"
            )
            error.add_note(
                _quarantine_mismatched_final(
                    parent_descriptor,
                    output_name,
                    failed_name,
                    final_path_stat,
                    error,
                )
            )
            error.add_note(
                _anchored_staging_note(parent_descriptor, staging_descriptor)
            )
            mismatch_handled = True
            promoted = False
            raise error
        return output
    except BaseException as exc:
        if mismatch_handled:
            pass
        elif promoted:
            expected_final: os.stat_result | None = None
            if final_descriptor is not None:
                try:
                    expected_final = os.fstat(final_descriptor)
                except OSError:
                    expected_final = None
            quarantine_note = _quarantine_mismatched_final(
                parent_descriptor,
                output_name,
                failed_name,
                expected_final,
                exc,
            )
            exc.add_note(quarantine_note)
            if quarantine_note.startswith("FINAL_QUARANTINED:"):
                promoted = False
            else:
                residual = ValueError(
                    "ACQUISITION_FAILED: final output could not be quarantined"
                )
                residual.add_note(quarantine_note)
                raise residual from exc
        elif staging_descriptor is not None:
            exc.add_note(
                _quarantine_anchored_staging(
                    parent_descriptor,
                    staging_descriptor,
                    failed_name,
                    exc,
                )
            )
        elif staging_created:
            exc.add_note(
                f"STAGING_UNANCHORED: {_safe_label(staging_name)} left untouched"
            )
        raise
    finally:
        if final_descriptor is not None:
            os.close(final_descriptor)
        if staging_descriptor is not None:
            os.close(staging_descriptor)
        for item in opened:
            os.close(item.descriptor)


def import_frames(
    inputs: Sequence[FrameInput],
    output_dir: Path,
    metadata: Mapping[str, object],
) -> Path:
    """Import ordered PNGs into a verified pack and promote it without clobbering."""
    output = Path(output_dir)
    if not output.name:
        raise ValueError("INVALID_OUTPUT: output_dir must name a pack directory")
    parent_descriptor = _open_parent_directory(output.parent)
    try:
        return _import_frames_fd(
            inputs,
            parent_descriptor,
            output.name,
            metadata,
            output,
        )
    finally:
        os.close(parent_descriptor)
