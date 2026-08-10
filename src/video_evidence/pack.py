"""Fail-closed import and sealing of existing PNG evidence frames."""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .manifest import MAX_FRAMES, build_manifest, verify_pack


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_HEADER_BYTES = 33
_MAX_PNG_DIMENSION = 0x7FFF_FFFF
_COPY_CHUNK_BYTES = 1024 * 1024
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_EXCL = 0x00000004


@dataclass(frozen=True)
class FrameInput:
    """One caller-ordered PNG frame and its nonnegative timestamp."""

    path: Path
    timestamp_ms: int


@dataclass(frozen=True)
class _OpenFrame:
    descriptor: int
    timestamp_ms: int
    identity: tuple[int, int, int, int, int, int]


class _NoClobberRenameUnavailable(RuntimeError):
    """Raised when this platform cannot atomically rename without replacement."""


def _stat_identity(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _path_identity(path: Path) -> tuple[int, int] | None:
    try:
        value = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(value.st_mode):
        return None
    return value.st_dev, value.st_ino


def _read_png_header(descriptor: int) -> bytes:
    chunks: list[bytes] = []
    offset = 0
    while offset < _PNG_HEADER_BYTES:
        chunk = os.pread(descriptor, _PNG_HEADER_BYTES - offset, offset)
        if not chunk:
            break
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def _validate_png_descriptor(descriptor: int) -> None:
    header = _read_png_header(descriptor)
    if len(header) != _PNG_HEADER_BYTES or header[:8] != _PNG_SIGNATURE:
        raise ValueError("invalid or truncated PNG signature")
    if int.from_bytes(header[8:12], "big") != 13 or header[12:16] != b"IHDR":
        raise ValueError("PNG first chunk must be a 13-byte IHDR")
    width = int.from_bytes(header[16:20], "big")
    height = int.from_bytes(header[20:24], "big")
    if not (1 <= width <= _MAX_PNG_DIMENSION and 1 <= height <= _MAX_PNG_DIMENSION):
        raise ValueError("PNG dimensions are invalid")


def _open_frame(frame: FrameInput, index: int) -> _OpenFrame:
    try:
        source = Path(frame.path)
    except TypeError as exc:
        raise ValueError(f"input {index} path must be path-like") from exc

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow:
        raise ValueError("input validation requires O_NOFOLLOW support")
    flags = (
        os.O_RDONLY
        | nofollow
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(source, flags)
    except OSError as exc:
        raise ValueError(
            f"input {index} is missing, a symlink, or cannot be opened safely"
        ) from exc

    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError(f"input {index} must be a regular file")
        try:
            _validate_png_descriptor(descriptor)
        except ValueError as exc:
            raise ValueError(f"input {index} is not a valid PNG: {exc}") from exc
        final = os.fstat(descriptor)
        if _stat_identity(opened) != _stat_identity(final):
            raise ValueError(f"input {index} changed during validation")
        return _OpenFrame(descriptor, frame.timestamp_ms, _stat_identity(final))
    except BaseException:
        os.close(descriptor)
        raise


def _prepare_inputs(inputs: Sequence[FrameInput]) -> list[_OpenFrame]:
    if isinstance(inputs, (str, bytes)) or not isinstance(inputs, Sequence):
        raise ValueError("inputs must be a nonempty sequence")
    frames = tuple(inputs)
    if not frames:
        raise ValueError("inputs must contain at least one frame")
    if len(frames) > MAX_FRAMES:
        raise ValueError(f"inputs may contain at most {MAX_FRAMES} frames")

    previous_timestamp: int | None = None
    for index, frame in enumerate(frames, start=1):
        if not isinstance(frame, FrameInput):
            raise ValueError(f"input {index} must be a FrameInput")
        timestamp_ms = frame.timestamp_ms
        if not isinstance(timestamp_ms, int) or isinstance(timestamp_ms, bool):
            raise ValueError(f"input {index} timestamp_ms must be an int, not bool")
        if timestamp_ms < 0:
            raise ValueError(f"input {index} timestamp_ms must be nonnegative")
        if previous_timestamp is not None and timestamp_ms <= previous_timestamp:
            raise ValueError("input timestamps must be unique and strictly increasing")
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
            raise OSError("frame copy write made no progress")
        remaining = remaining[written:]


def _copy_fd(source: _OpenFrame, destination_descriptor: int) -> None:
    """Copy an already validated regular input descriptor to an exclusive output."""
    if _stat_identity(os.fstat(source.descriptor)) != source.identity:
        raise ValueError("input changed before copy")

    offset = 0
    while True:
        chunk = os.pread(source.descriptor, _COPY_CHUNK_BYTES, offset)
        if not chunk:
            break
        _write_all(destination_descriptor, chunk)
        offset += len(chunk)
    os.fsync(destination_descriptor)

    if offset != source.identity[3]:
        raise ValueError("input size changed during copy")
    if _stat_identity(os.fstat(source.descriptor)) != source.identity:
        raise ValueError("input changed during copy")


def _open_directory(path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags)
    if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise NotADirectoryError(os.fspath(path))
    return descriptor


def _populate_staging(staging: Path, opened: Sequence[_OpenFrame]) -> list[dict[str, object]]:
    staging_descriptor = _open_directory(staging)
    frames_descriptor: int | None = None
    try:
        os.fchmod(staging_descriptor, 0o700)
        os.fsync(staging_descriptor)
        os.mkdir("frames", mode=0o700, dir_fd=staging_descriptor)
        os.fsync(staging_descriptor)
        directory_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        frames_descriptor = os.open("frames", directory_flags, dir_fd=staging_descriptor)
        if not stat.S_ISDIR(os.fstat(frames_descriptor).st_mode):
            raise NotADirectoryError("staging frames entry is not a directory")
        os.fchmod(frames_descriptor, 0o700)
        os.fsync(frames_descriptor)

        frame_specs: list[dict[str, object]] = []
        destination_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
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
                    raise OSError("exclusive frame destination is not regular")
                os.fchmod(destination_descriptor, 0o600)
                _copy_fd(source, destination_descriptor)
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
    finally:
        if frames_descriptor is not None:
            os.close(frames_descriptor)
        os.close(staging_descriptor)


def _raise_rename_error(error_number: int, destination: Path) -> None:
    if error_number in {errno.EEXIST, errno.ENOTEMPTY}:
        raise FileExistsError(
            error_number,
            f"destination already exists: {destination.name}",
            os.fspath(destination),
        )
    unsupported = {
        errno.ENOSYS,
        errno.EINVAL,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        errno.EOPNOTSUPP,
    }
    if error_number in unsupported:
        raise _NoClobberRenameUnavailable(
            "atomic no-clobber rename is unavailable on this filesystem"
        )
    raise OSError(error_number, os.strerror(error_number), os.fspath(destination))


def _rename_noreplace(source: Path, destination: Path) -> None:
    """Atomically rename ``source`` only when ``destination`` is absent."""
    system = platform.system()
    library = ctypes.CDLL(None, use_errno=True)
    source_bytes = os.fsencode(source)
    destination_bytes = os.fsencode(destination)
    ctypes.set_errno(0)

    if system == "Darwin":
        renamex = getattr(library, "renamex_np", None)
        if renamex is None:
            raise _NoClobberRenameUnavailable(
                "renamex_np(RENAME_EXCL) is unavailable"
            )
        renamex.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        renamex.restype = ctypes.c_int
        result = renamex(source_bytes, destination_bytes, _RENAME_EXCL)
    elif system == "Linux":
        renameat2 = getattr(library, "renameat2", None)
        if renameat2 is None:
            raise _NoClobberRenameUnavailable(
                "renameat2(RENAME_NOREPLACE) is unavailable"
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
            _AT_FDCWD,
            source_bytes,
            _AT_FDCWD,
            destination_bytes,
            _RENAME_NOREPLACE,
        )
    else:
        raise _NoClobberRenameUnavailable(
            f"atomic no-clobber rename is unsupported on {system or 'this platform'}"
        )

    if result != 0:
        error_number = ctypes.get_errno()
        _raise_rename_error(error_number, destination)


def _fsync_parent(path: Path) -> None:
    descriptor = _open_directory(path.parent)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _quarantine_staging(
    staging: Path,
    failed_staging: Path,
    staging_identity: tuple[int, int],
) -> str:
    if _path_identity(staging) != staging_identity:
        return f"STAGING_PRESERVED: staging identity changed at {staging}"
    if os.path.lexists(failed_staging):
        return f"STAGING_PRESERVED: quarantine destination exists; staging left at {staging}"
    try:
        _rename_noreplace(staging, failed_staging)
    except BaseException as quarantine_error:
        return (
            f"STAGING_PRESERVED: safe quarantine unavailable or raced; "
            f"staging left at {staging}; quarantine error: {quarantine_error}"
        )
    try:
        _fsync_parent(failed_staging)
    except BaseException as sync_error:
        return (
            f"STAGING_QUARANTINED: failed staging preserved at {failed_staging}; "
            f"parent fsync failed: {sync_error}"
        )
    return f"STAGING_QUARANTINED: failed staging preserved at {failed_staging}"


def _ensure_destinations_absent(output: Path, staging: Path, failed: Path) -> None:
    for candidate in (output, staging, failed):
        if os.path.lexists(candidate):
            raise ValueError(f"OUTPUT_EXISTS: destination already exists: {candidate.name}")


def import_frames(
    inputs: Sequence[FrameInput],
    output_dir: Path,
    metadata: Mapping[str, object],
) -> Path:
    """Import ordered PNGs into a verified pack and promote it without clobbering."""
    output = Path(output_dir)
    if not output.name:
        raise ValueError("output_dir must name a pack directory")
    staging = output.with_name(f"{output.name}.staging")
    failed_staging = output.with_name(f"{output.name}.failed-staging")
    _ensure_destinations_absent(output, staging, failed_staging)

    opened = _prepare_inputs(inputs)
    staging_identity: tuple[int, int] | None = None
    promoted = False
    try:
        try:
            os.mkdir(staging, mode=0o700)
        except FileExistsError as exc:
            raise ValueError(
                f"OUTPUT_EXISTS: staging destination already exists: {staging.name}"
            ) from exc
        created = staging.stat(follow_symlinks=False)
        if not stat.S_ISDIR(created.st_mode):
            raise OSError("created staging path is not a directory")
        staging_identity = (created.st_dev, created.st_ino)
        _fsync_parent(staging)

        frame_specs = _populate_staging(staging, opened)
        build_manifest(staging, metadata, frame_specs)
        staging_report = verify_pack(staging)
        staging_report.raise_for_errors()

        if _path_identity(staging) != staging_identity:
            raise OSError("staging directory identity changed before promotion")
        for candidate in (output, failed_staging):
            if os.path.lexists(candidate):
                raise ValueError(
                    f"OUTPUT_EXISTS: destination appeared before promotion: {candidate.name}"
                )
        try:
            _rename_noreplace(staging, output)
        except FileExistsError as exc:
            raise ValueError(
                f"OUTPUT_EXISTS: output appeared during promotion: {output.name}"
            ) from exc
        promoted = True
        if _path_identity(output) != staging_identity:
            raise OSError("promoted output identity does not match staging")
        _fsync_parent(output)

        final_report = verify_pack(output)
        final_report.raise_for_errors()
        return output
    except BaseException as exc:
        if promoted:
            exc.add_note(f"FINAL_PRESERVED: promoted pack retained for audit at {output}")
        elif staging_identity is not None:
            exc.add_note(
                _quarantine_staging(staging, failed_staging, staging_identity)
            )
        raise
    finally:
        for item in opened:
            os.close(item.descriptor)
