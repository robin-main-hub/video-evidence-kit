"""Safe, fail-closed video acquisition for evidence frame packs."""

from __future__ import annotations

import ipaddress
import os
import platform
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from .manifest import MAX_FRAMES
from .pack import FrameInput, import_frames


_SUBPROCESS_TIMEOUT_SECONDS = 30
_MAX_RECEIPT_CHARS = 240
_MAX_URL_CHARS = 2_048
_COPY_CHUNK_BYTES = 1024 * 1024
_SAFE_SUFFIX = re.compile(r"\.[a-z0-9]{1,16}")
_DOWNLOAD_NAME = re.compile(r"source(?P<suffix>\.[a-z0-9]{1,16})")
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_URL_TOKEN = re.compile(r"(?i)(?:https?|file)://[^\s]+")
_POSIX_PATH_TOKEN = re.compile(r"(?<![A-Za-z0-9_.-])/(?:[^\s]+)")
_WINDOWS_PATH_TOKEN = re.compile(r"(?i)\b[A-Z]:[\\/][^\s]+")
_PERCENT_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)

_StatIdentity = tuple[int, int, int, int, int]
_NodeIdentity = tuple[int, int]


@dataclass(frozen=True)
class _OpenSource:
    descriptor: int
    identity: _StatIdentity
    digest: str


@dataclass(frozen=True)
class _PreservedSource:
    path: Path
    identity: _NodeIdentity


def _stat_identity(value: os.stat_result) -> _StatIdentity:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
    )


def _node_identity(value: os.stat_result) -> _NodeIdentity:
    return value.st_dev, value.st_ino


def _safe_first_line(
    value: object,
    *,
    secrets: Sequence[object] = (),
) -> str | None:
    """Return one bounded printable line with URLs and paths redacted."""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    elif isinstance(value, str):
        text = value
    elif value is None:
        return None
    else:
        text = str(value)

    first = text.splitlines()[0] if text.splitlines() else text
    first = _ANSI_ESCAPE.sub("", first)
    for secret in sorted(
        (str(item) for item in secrets if item is not None and str(item)),
        key=len,
        reverse=True,
    ):
        first = first.replace(secret, "<redacted>")
    first = _URL_TOKEN.sub("<redacted>", first)
    first = _WINDOWS_PATH_TOKEN.sub("<redacted>", first)
    first = _POSIX_PATH_TOKEN.sub("<redacted>", first)
    first = "".join(character if character.isprintable() else " " for character in first)
    first = " ".join(first.split())
    if not first:
        return None
    return first[:_MAX_RECEIPT_CHARS]


def _invoke(
    args: Sequence[str],
    *,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess[str]:
    """Invoke one bounded command without a shell."""
    return subprocess.run(
        list(args),
        shell=False,
        check=False,
        capture_output=True,
        text=True,
        timeout=_SUBPROCESS_TIMEOUT_SECONDS,
        pass_fds=pass_fds,
    )


def _run_checked(
    tool: str,
    args: Sequence[str],
    *,
    pass_fds: tuple[int, ...] = (),
    secrets: Sequence[object] = (),
) -> subprocess.CompletedProcess[str]:
    try:
        result = _invoke(args, pass_fds=pass_fds)
    except subprocess.TimeoutExpired:
        raise ValueError(f"ACQUISITION_FAILED: {tool} timed out") from None
    except (OSError, ValueError):
        raise ValueError(f"ACQUISITION_FAILED: {tool} could not be executed") from None

    if not isinstance(result.returncode, int) or result.returncode != 0:
        returncode = result.returncode if isinstance(result.returncode, int) else "unknown"
        detail = _safe_first_line(result.stderr, secrets=secrets)
        suffix = f": {detail}" if detail else ""
        raise ValueError(
            f"ACQUISITION_FAILED: {tool} exited with return code {returncode}{suffix}"
        )
    return result


def _probe_version(tool: str, executable: str) -> str | None:
    version_args = [executable, "-version" if tool == "ffmpeg" else "--version"]
    try:
        result = _invoke(version_args)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return _safe_first_line(result.stdout or result.stderr, secrets=(executable,))


def _require_tool(tool: str) -> str:
    try:
        executable = shutil.which(tool)
    except (OSError, TypeError):
        executable = None
    if not isinstance(executable, str) or not executable:
        raise ValueError(f"DEPENDENCY_MISSING: {tool}")
    return executable


def _required_version(tool: str, executable: str) -> str:
    version_args = [executable, "-version" if tool == "ffmpeg" else "--version"]
    result = _run_checked(tool, version_args, secrets=(executable,))
    return _safe_first_line(
        result.stdout or result.stderr,
        secrets=(executable,),
    ) or "unknown"


def doctor() -> dict[str, object]:
    """Report local acquisition dependencies without performing network work."""
    report: dict[str, object] = {
        "python": {
            "available": True,
            "version": platform.python_version(),
        }
    }
    for tool in ("ffmpeg", "yt-dlp"):
        try:
            executable = shutil.which(tool)
        except (OSError, TypeError):
            executable = None
        available = isinstance(executable, str) and bool(executable)
        report[tool] = {
            "available": available,
            "version": _probe_version(tool, executable) if available else None,
        }
    return report


def _validate_timestamps(timestamps: Sequence[int]) -> tuple[int, ...]:
    if isinstance(timestamps, (str, bytes, bytearray)) or not isinstance(
        timestamps, Sequence
    ):
        raise ValueError("INVALID_INPUT: timestamps must be a nonempty sequence")
    try:
        values = tuple(timestamps)
    except (TypeError, ValueError):
        raise ValueError("INVALID_INPUT: timestamps must be a nonempty sequence") from None
    if not values:
        raise ValueError("INVALID_INPUT: timestamps must be nonempty")
    if len(values) > MAX_FRAMES:
        raise ValueError(f"INVALID_INPUT: timestamps may contain at most {MAX_FRAMES} values")

    previous: int | None = None
    for value in values:
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(
                "INVALID_INPUT: timestamps must contain nonnegative integers"
            )
        if previous is not None and value <= previous:
            raise ValueError(
                "INVALID_INPUT: timestamps must be unique and strictly increasing"
            )
        previous = value
    return values


def _normalized_percent_encoding(value: str) -> bool:
    index = 0
    while index < len(value):
        if value[index] != "%":
            index += 1
            continue
        match = _PERCENT_ESCAPE.match(value, index)
        if match is None:
            return False
        encoded = match.group(1)
        if encoded != encoded.upper():
            return False
        if chr(int(encoded, 16)) in _UNRESERVED:
            return False
        index = match.end()
    return True


def _normalized_host(hostname: str) -> str | None:
    if ":" in hostname:
        try:
            address = ipaddress.IPv6Address(hostname)
        except ValueError:
            return None
        return f"[{address.compressed}]"

    if hostname.endswith(".") or len(hostname) > 253:
        return None
    labels = hostname.split(".")
    if any(
        not label
        or len(label) > 63
        or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) is None
        for label in labels
    ):
        return None
    return hostname


def _validate_url(url: str) -> str:
    invalid = ValueError("INVALID_INPUT: URL must be a normalized HTTP(S) URL")
    if (
        not isinstance(url, str)
        or not url
        or len(url) > _MAX_URL_CHARS
        or not url.isascii()
        or "\\" in url
        or any(
            character.isspace()
            or ord(character) < 0x20
            or ord(character) == 0x7F
            for character in url
        )
    ):
        raise invalid
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise invalid from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or parsed.hostname is None
    ):
        raise invalid

    normalized_host = _normalized_host(parsed.hostname)
    if normalized_host is None:
        raise invalid
    if port is not None and not 1 <= port <= 65_535:
        raise invalid
    if port in ({"http": 80, "https": 443}[parsed.scheme],):
        raise invalid
    normalized_netloc = normalized_host + (f":{port}" if port is not None else "")
    if parsed.netloc != normalized_netloc:
        raise invalid
    if parsed.path and not parsed.path.startswith("/"):
        raise invalid
    if any(segment in {".", ".."} for segment in parsed.path.split("/")):
        raise invalid
    if not _normalized_percent_encoding(parsed.path) or not _normalized_percent_encoding(
        parsed.query
    ):
        raise invalid
    if parsed.geturl() != url:
        raise invalid
    return url


def _descriptor_digest(descriptor: int) -> str:
    digest = sha256()
    os.lseek(descriptor, 0, os.SEEK_SET)
    while True:
        chunk = os.read(descriptor, _COPY_CHUNK_BYTES)
        if not chunk:
            break
        digest.update(chunk)
    os.lseek(descriptor, 0, os.SEEK_SET)
    return digest.hexdigest()


def _open_regular_source(path: Path) -> _OpenSource:
    if os.name != "posix":
        raise ValueError("PLATFORM_UNSAFE: fd-backed acquisition requires POSIX")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow:
        raise ValueError("PLATFORM_UNSAFE: source acquisition requires O_NOFOLLOW")
    try:
        source = Path(path)
    except TypeError:
        raise ValueError("INVALID_INPUT: source must be path-like") from None
    if not os.path.lexists(source):
        raise ValueError("INVALID_INPUT: source is missing")
    try:
        before = os.lstat(source)
    except OSError:
        raise ValueError("INVALID_INPUT: source cannot be inspected") from None
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
        raise ValueError("INVALID_INPUT: source must be a non-symlink regular file")

    flags = (
        os.O_RDONLY
        | nofollow
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(source, flags)
    except OSError:
        raise ValueError("INVALID_INPUT: source cannot be opened without following") from None
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or _stat_identity(opened) != _stat_identity(
            before
        ):
            raise ValueError("INVALID_INPUT: source changed while opening")
        try:
            os.lseek(descriptor, 0, os.SEEK_SET)
        except OSError:
            raise ValueError("INVALID_INPUT: source must be seekable") from None
        digest = _descriptor_digest(descriptor)
        final = os.fstat(descriptor)
        if _stat_identity(opened) != _stat_identity(final):
            raise ValueError("INVALID_INPUT: source changed while hashing")
        return _OpenSource(descriptor, _stat_identity(final), digest)
    except BaseException:
        os.close(descriptor)
        raise


def _assert_source_unchanged(source: _OpenSource) -> None:
    if _stat_identity(os.fstat(source.descriptor)) != source.identity:
        raise ValueError("ACQUISITION_FAILED: source changed during extraction")
    try:
        digest = _descriptor_digest(source.descriptor)
    except OSError:
        raise ValueError("ACQUISITION_FAILED: source could not be revalidated") from None
    if digest != source.digest or _stat_identity(os.fstat(source.descriptor)) != source.identity:
        raise ValueError("ACQUISITION_FAILED: source changed during extraction")


def _fd_reference(source: _OpenSource) -> str:
    try:
        os.lseek(source.descriptor, 0, os.SEEK_SET)
    except OSError:
        raise ValueError("PLATFORM_UNSAFE: source descriptor is not seekable") from None
    expected = os.fstat(source.descriptor)
    for root in ("/dev/fd", "/proc/self/fd"):
        candidate = f"{root}/{source.descriptor}"
        probe: int | None = None
        try:
            probe = os.open(candidate, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            visible = os.fstat(probe)
        except OSError:
            continue
        finally:
            if probe is not None:
                os.close(probe)
        if (
            stat.S_ISREG(visible.st_mode)
            and (visible.st_dev, visible.st_ino) == (expected.st_dev, expected.st_ino)
        ):
            os.lseek(source.descriptor, 0, os.SEEK_SET)
            return candidate
    raise ValueError("PLATFORM_UNSAFE: no stable inherited-fd path is available")


def _temporary_root() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="video-evidence-acquire-")


def _make_private_directory(path: Path) -> None:
    path.mkdir(mode=0o700)
    path.chmod(0o700)


def _seek_value(timestamp_ms: int) -> str:
    return f"{timestamp_ms // 1_000}.{timestamp_ms % 1_000:03d}"


def _extract_frames(
    ffmpeg: str,
    source: _OpenSource,
    temp_root: Path,
    timestamps: Sequence[int],
) -> tuple[FrameInput, ...]:
    frames_dir = temp_root / "frames"
    _make_private_directory(frames_dir)
    source_reference = _fd_reference(source)
    results: list[FrameInput] = []

    for index, timestamp_ms in enumerate(timestamps, start=1):
        frame_path = frames_dir / f"frame-{index:03d}-{timestamp_ms:012d}.png"
        if os.path.lexists(frame_path):
            raise ValueError("ACQUISITION_FAILED: deterministic frame target exists")
        os.lseek(source.descriptor, 0, os.SEEK_SET)
        args = [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            source_reference,
            "-ss",
            _seek_value(timestamp_ms),
            "-frames:v",
            "1",
            "-c:v",
            "png",
            "-n",
            os.fspath(frame_path),
        ]
        _run_checked(
            "ffmpeg",
            args,
            pass_fds=(source.descriptor,),
            secrets=(ffmpeg, source_reference, frame_path, temp_root),
        )
        try:
            produced = os.lstat(frame_path)
        except OSError:
            raise ValueError(
                "ACQUISITION_FAILED: ffmpeg did not create a regular PNG frame"
            ) from None
        if stat.S_ISLNK(produced.st_mode) or not stat.S_ISREG(produced.st_mode):
            raise ValueError(
                "ACQUISITION_FAILED: ffmpeg did not create a regular PNG frame"
            )
        _assert_source_unchanged(source)
        results.append(FrameInput(frame_path, timestamp_ms))

    expected_names = {Path(item.path).name for item in results}
    try:
        actual_names = {entry.name for entry in os.scandir(frames_dir)}
    except OSError:
        raise ValueError("ACQUISITION_FAILED: extracted frames cannot be inspected") from None
    if actual_names != expected_names:
        raise ValueError("ACQUISITION_FAILED: unexpected extraction output")
    return tuple(results)


def _created_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _metadata(
    *,
    source_type: str,
    digest: str,
    timestamps: Sequence[int],
    tools: Mapping[str, str],
) -> dict[str, object]:
    if source_type == "local_video":
        prefix = "local"
        acquisition_method = "ffmpeg-frame-extraction"
    else:
        prefix = "url"
        acquisition_method = "yt-dlp+ffmpeg-frame-extraction"
    return {
        "pack_id": f"{prefix}-{digest[:24]}",
        "created_at": _created_at(),
        "source": {
            "type": source_type,
            "locator": f"{prefix}:sha256:{digest[:16]}",
            "acquisition_method": acquisition_method,
            "tools": dict(tools),
        },
        "requested_interval": {
            "start_ms": timestamps[0],
            "end_ms": timestamps[-1],
        },
    }


def _ensure_temp_download_layout(temp_root: Path, download_dir: Path) -> None:
    try:
        root_entries = list(os.scandir(temp_root))
    except OSError:
        raise ValueError("ACQUISITION_FAILED: download output cannot be inspected") from None
    if (
        len(root_entries) != 1
        or root_entries[0].name != download_dir.name
        or root_entries[0].is_symlink()
        or not root_entries[0].is_dir(follow_symlinks=False)
    ):
        raise ValueError("ACQUISITION_FAILED: download escaped its private directory")


def _resolve_download(temp_root: Path, download_dir: Path) -> tuple[_OpenSource, str]:
    _ensure_temp_download_layout(temp_root, download_dir)
    try:
        entries = list(os.scandir(download_dir))
    except OSError:
        raise ValueError("ACQUISITION_FAILED: download output cannot be inspected") from None
    if len(entries) != 1:
        raise ValueError("ACQUISITION_FAILED: expected exactly one downloaded source")
    entry = entries[0]
    match = _DOWNLOAD_NAME.fullmatch(entry.name)
    if (
        match is None
        or entry.is_symlink()
        or not entry.is_file(follow_symlinks=False)
    ):
        raise ValueError("ACQUISITION_FAILED: downloaded source is unsafe")
    suffix = match.group("suffix")
    if _SAFE_SUFFIX.fullmatch(suffix) is None:
        raise ValueError("ACQUISITION_FAILED: downloaded source suffix is unsafe")
    try:
        source = _open_regular_source(Path(entry.path))
    except ValueError as exc:
        if str(exc).startswith("PLATFORM_UNSAFE"):
            raise
        raise ValueError("ACQUISITION_FAILED: downloaded source is unsafe") from None
    return source, suffix


def _copy_fd_contents(source_fd: int, destination_fd: int) -> None:
    os.lseek(source_fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(source_fd, _COPY_CHUNK_BYTES)
        if not chunk:
            break
        remaining = memoryview(chunk)
        while remaining:
            written = os.write(destination_fd, remaining)
            if written <= 0:
                raise OSError("preserved source copy made no progress")
            remaining = remaining[written:]


def _directory_flags() -> int:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    if not nofollow or not directory:
        raise ValueError("PLATFORM_UNSAFE: no-follow directory access is required")
    return os.O_RDONLY | nofollow | directory | getattr(os, "O_CLOEXEC", 0)


def _preserve_source(
    source: _OpenSource,
    output_dir: Path,
    suffix: str,
) -> _PreservedSource:
    output = Path(output_dir)
    if not output.name or _SAFE_SUFFIX.fullmatch(suffix) is None:
        raise ValueError("INVALID_OUTPUT: preserved source destination is invalid")
    name = f"{output.name}.source{suffix}"
    try:
        parent_fd = os.open(output.parent, _directory_flags())
    except OSError:
        raise ValueError("INVALID_OUTPUT: output parent must be a no-follow directory") from None

    destination_fd: int | None = None
    created_identity: _NodeIdentity | None = None
    try:
        try:
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("OUTPUT_EXISTS: preserved source destination exists")

        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            destination_fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            raise ValueError("OUTPUT_EXISTS: preserved source destination exists") from None
        except OSError:
            raise ValueError("ACQUISITION_FAILED: preserved source cannot be created") from None

        created = os.fstat(destination_fd)
        created_identity = _node_identity(created)
        if not stat.S_ISREG(created.st_mode):
            raise OSError("exclusive preserved source is not regular")
        os.fchmod(destination_fd, 0o600)
        _assert_source_unchanged(source)
        _copy_fd_contents(source.descriptor, destination_fd)
        os.fsync(destination_fd)
        _assert_source_unchanged(source)
        os.close(destination_fd)
        destination_fd = None
        os.fsync(parent_fd)
        final = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if _node_identity(final) != created_identity or not stat.S_ISREG(final.st_mode):
            raise OSError("preserved source identity changed")
        return _PreservedSource(output.parent / name, created_identity)
    except BaseException as exc:
        if destination_fd is not None:
            try:
                os.close(destination_fd)
            except OSError:
                pass
        if created_identity is not None:
            try:
                current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if _node_identity(current) == created_identity:
                    os.unlink(name, dir_fd=parent_fd)
                    os.fsync(parent_fd)
            except OSError:
                pass
        if isinstance(exc, ValueError) and str(exc).startswith(
            ("OUTPUT_EXISTS", "INVALID_OUTPUT", "PLATFORM_UNSAFE", "ACQUISITION_FAILED")
        ):
            raise
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise ValueError("ACQUISITION_FAILED: preserved source copy failed") from None
    finally:
        os.close(parent_fd)


def _remove_preserved_source(preserved: _PreservedSource, error: BaseException) -> None:
    try:
        parent_fd = os.open(preserved.path.parent, _directory_flags())
    except (OSError, ValueError):
        error.add_note("PRESERVED_SOURCE_CLEANUP_FAILED")
        return
    try:
        try:
            current = os.stat(
                preserved.path.name,
                dir_fd=parent_fd,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            return
        if _node_identity(current) != preserved.identity:
            error.add_note("PRESERVED_SOURCE_RETAINED_IDENTITY_CHANGED")
            return
        os.unlink(preserved.path.name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    except OSError:
        error.add_note("PRESERVED_SOURCE_CLEANUP_FAILED")
    finally:
        os.close(parent_fd)


def pack_local(
    video_path: Path,
    output_dir: Path,
    timestamps: Sequence[int],
) -> Path:
    """Extract and seal frames from a caller-owned local regular file."""
    requested = _validate_timestamps(timestamps)
    source = _open_regular_source(video_path)
    try:
        ffmpeg = _require_tool("ffmpeg")
        ffmpeg_version = _required_version("ffmpeg", ffmpeg)
        with _temporary_root() as temporary:
            temp_root = Path(temporary)
            temp_root.chmod(0o700)
            frames = _extract_frames(ffmpeg, source, temp_root, requested)
            metadata = _metadata(
                source_type="local_video",
                digest=source.digest,
                timestamps=requested,
                tools={"ffmpeg": ffmpeg_version},
            )
            return import_frames(frames, Path(output_dir), metadata)
    finally:
        os.close(source.descriptor)


def pack_url(
    url: str,
    output_dir: Path,
    timestamps: Sequence[int],
    allow_network: bool = False,
    keep_source: bool = False,
) -> Path:
    """Download one authorized URL source, extract frames, and seal a pack."""
    if allow_network is not True:
        raise ValueError("NETWORK_DISABLED: URL acquisition requires explicit authorization")
    requested = _validate_timestamps(timestamps)
    normalized_url = _validate_url(url)
    if not isinstance(keep_source, bool):
        raise ValueError("INVALID_INPUT: keep_source must be a bool")

    yt_dlp = _require_tool("yt-dlp")
    ffmpeg = _require_tool("ffmpeg")
    yt_dlp_version = _required_version("yt-dlp", yt_dlp)
    ffmpeg_version = _required_version("ffmpeg", ffmpeg)
    url_digest = sha256(normalized_url.encode("utf-8")).hexdigest()

    source: _OpenSource | None = None
    preserved: _PreservedSource | None = None
    succeeded = False
    try:
        with _temporary_root() as temporary:
            temp_root = Path(temporary)
            temp_root.chmod(0o700)
            download_dir = temp_root / "download"
            _make_private_directory(download_dir)
            template = download_dir / "source.%(ext)s"
            download_args = [
                yt_dlp,
                "--ignore-config",
                "--no-playlist",
                "--no-progress",
                "--no-warnings",
                "--no-write-info-json",
                "--no-write-thumbnail",
                "--no-write-subs",
                "--no-write-auto-subs",
                "--no-part",
                "--output",
                os.fspath(template),
                "--",
                normalized_url,
            ]
            _run_checked(
                "yt-dlp",
                download_args,
                secrets=(normalized_url, yt_dlp, template, temp_root),
            )
            source, suffix = _resolve_download(temp_root, download_dir)
            frames = _extract_frames(ffmpeg, source, temp_root, requested)

            if keep_source:
                preserved = _preserve_source(source, Path(output_dir), suffix)
            metadata = _metadata(
                source_type="url",
                digest=url_digest,
                timestamps=requested,
                tools={
                    "yt-dlp": yt_dlp_version,
                    "ffmpeg": ffmpeg_version,
                },
            )
            result = import_frames(frames, Path(output_dir), metadata)
            succeeded = True
            return result
    except BaseException as exc:
        if preserved is not None and not succeeded:
            _remove_preserved_source(preserved, exc)
        raise
    finally:
        if source is not None:
            os.close(source.descriptor)
