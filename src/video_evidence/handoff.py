"""Deterministic, fail-closed handoffs for verified evidence packs."""

from __future__ import annotations

import errno
import json
import os
import secrets
import stat
import unicodedata
from hashlib import sha256
from pathlib import Path
from typing import Any

from .manifest import MAX_MANIFEST_BYTES, verify_pack


_DEFAULT_AGENT_NAME = "분석 에이전트"
_MAX_AGENT_NAME_LENGTH = 80
_READ_CHUNK_BYTES = 1024 * 1024
_TEMP_ATTEMPTS = 128
_StatIdentity = tuple[int, int, int, int, int, int]


def _stat_identity(value: os.stat_result) -> _StatIdentity:
    return (
        value.st_dev,
        value.st_ino,
        stat.S_IFMT(value.st_mode),
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _same_inode(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def _normalize_agent_name(agent_name: str | None) -> str:
    if agent_name is None:
        return _DEFAULT_AGENT_NAME
    if not isinstance(agent_name, str):
        raise ValueError("agent_name must be a string")
    if not agent_name or agent_name != agent_name.strip():
        raise ValueError("agent_name must be nonempty without surrounding whitespace")
    normalized = unicodedata.normalize("NFC", agent_name)
    if len(agent_name) > _MAX_AGENT_NAME_LENGTH or len(normalized) > _MAX_AGENT_NAME_LENGTH:
        raise ValueError(
            f"agent_name must be at most {_MAX_AGENT_NAME_LENGTH} characters"
        )
    if any(
        unicodedata.category(character).startswith("C")
        or (character.isspace() and character != " ")
        for character in normalized
    ):
        raise ValueError("agent_name must not contain control or format characters")
    return normalized


def _open_pack_root(pack_root: Path) -> int:
    try:
        named = os.lstat(pack_root)
    except (OSError, ValueError) as exc:
        raise ValueError("PACK_CHANGED: verified pack root became unreadable") from exc
    if stat.S_ISLNK(named.st_mode) or not stat.S_ISDIR(named.st_mode):
        raise ValueError("PACK_CHANGED: verified pack root is not a real directory")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(pack_root, flags)
    except OSError as exc:
        raise ValueError("PACK_CHANGED: verified pack root became unreadable") from exc
    opened = os.fstat(descriptor)
    if not stat.S_ISDIR(opened.st_mode) or not _same_inode(named, opened):
        os.close(descriptor)
        raise ValueError("PACK_CHANGED: verified pack root changed before reading")
    return descriptor


def _read_manifest_snapshot(
    pack_root: Path, expected_sha256: str
) -> tuple[bytes, dict[str, Any]]:
    root_descriptor = _open_pack_root(pack_root)
    manifest_descriptor: int | None = None
    try:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            manifest_descriptor = os.open(
                "manifest.json", flags, dir_fd=root_descriptor
            )
        except OSError as exc:
            raise ValueError(
                "PACK_CHANGED: manifest.json is missing or unreadable"
            ) from exc
        before = os.fstat(manifest_descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("PACK_CHANGED: manifest.json is not a regular file")
        if before.st_size < 1 or before.st_size > MAX_MANIFEST_BYTES:
            raise ValueError("PACK_CHANGED: manifest.json byte count is invalid")

        chunks: list[bytes] = []
        byte_count = 0
        while True:
            chunk = os.read(manifest_descriptor, _READ_CHUNK_BYTES)
            if not chunk:
                break
            chunks.append(chunk)
            byte_count += len(chunk)
            if byte_count > MAX_MANIFEST_BYTES:
                raise ValueError("PACK_CHANGED: manifest.json exceeds its byte budget")
        payload = b"".join(chunks)
        after = os.fstat(manifest_descriptor)
        if _stat_identity(before) != _stat_identity(after) or len(payload) != before.st_size:
            raise ValueError("PACK_CHANGED: manifest.json changed while being read")
        digest = sha256(payload).hexdigest()
        if digest != expected_sha256:
            raise ValueError("PACK_CHANGED: manifest.json hash mismatched verification")
        try:
            manifest = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("PACK_CHANGED: manifest.json is unreadable JSON") from exc
        if not isinstance(manifest, dict):
            raise ValueError("PACK_CHANGED: manifest.json root is not an object")
        if _stat_identity(os.fstat(root_descriptor)) != _stat_identity(
            os.stat(pack_root, follow_symlinks=False)
        ):
            raise ValueError("PACK_CHANGED: pack root changed while reading manifest")
        return payload, manifest
    finally:
        if manifest_descriptor is not None:
            os.close(manifest_descriptor)
        os.close(root_descriptor)


def _open_output_parent(parent: Path) -> tuple[int, Path]:
    try:
        named = os.lstat(parent)
    except (OSError, ValueError) as exc:
        raise ValueError("output parent must already exist as a directory") from exc
    if stat.S_ISLNK(named.st_mode):
        raise ValueError("output parent must not be a symlink")
    if not stat.S_ISDIR(named.st_mode):
        raise ValueError("output parent must already exist as a directory")

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow:
        raise ValueError("PLATFORM_UNSAFE: output parent no-follow support is required")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | nofollow
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(parent, flags)
    except OSError as exc:
        raise ValueError("output parent must be a stable nonsymlink directory") from exc
    opened = os.fstat(descriptor)
    if not stat.S_ISDIR(opened.st_mode) or not _same_inode(named, opened):
        os.close(descriptor)
        raise ValueError("output parent changed before it could be retained")
    try:
        resolved = parent.resolve(strict=True)
        resolved_stat = os.stat(resolved, follow_symlinks=False)
    except (OSError, RuntimeError) as exc:
        os.close(descriptor)
        raise ValueError("output parent could not be resolved safely") from exc
    if not _same_inode(opened, resolved_stat):
        os.close(descriptor)
        raise ValueError("output parent changed while being resolved")
    return descriptor, resolved


def _entry_stat(directory_descriptor: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=directory_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _unlink_if_identity(
    directory_descriptor: int, name: str, identity: tuple[int, int]
) -> bool:
    current = _entry_stat(directory_descriptor, name)
    if current is None or (current.st_dev, current.st_ino) != identity:
        return False
    try:
        os.unlink(name, dir_fd=directory_descriptor)
    except FileNotFoundError:
        return False
    return True


def _write_all(descriptor: int, payload: bytes) -> None:
    remaining = memoryview(payload)
    while remaining:
        written = os.write(descriptor, remaining)
        if written <= 0:
            raise OSError("handoff temporary write made no progress")
        remaining = remaining[written:]


def _publish_bytes(
    parent_descriptor: int, output_name: str, payload: bytes
) -> None:
    if _entry_stat(parent_descriptor, output_name) is not None:
        raise ValueError(f"OUTPUT_EXISTS: output already exists: {output_name}")

    temporary_name: str | None = None
    temporary_descriptor: int | None = None
    temporary_identity: tuple[int, int] | None = None
    completed = False
    namespace_changed = False
    try:
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if not nofollow:
            raise ValueError("PLATFORM_UNSAFE: output no-follow support is required")
        flags = (
            os.O_RDWR
            | os.O_CREAT
            | os.O_EXCL
            | nofollow
            | getattr(os, "O_CLOEXEC", 0)
        )
        for _ in range(_TEMP_ATTEMPTS):
            candidate = f".video-evidence-handoff.{secrets.token_hex(16)}.tmp"
            try:
                temporary_descriptor = os.open(
                    candidate, flags, 0o600, dir_fd=parent_descriptor
                )
            except FileExistsError:
                continue
            temporary_name = candidate
            break
        else:
            raise OSError("could not reserve a handoff temporary file")

        created = os.fstat(temporary_descriptor)
        if not stat.S_ISREG(created.st_mode):
            raise OSError("handoff temporary output is not a regular file")
        temporary_identity = (created.st_dev, created.st_ino)
        os.fchmod(temporary_descriptor, 0o600)
        _write_all(temporary_descriptor, payload)
        written = os.fstat(temporary_descriptor)
        if written.st_size != len(payload):
            raise OSError("handoff temporary byte count mismatched requested bytes")
        os.fsync(temporary_descriptor)

        try:
            os.link(
                temporary_name,
                output_name,
                src_dir_fd=parent_descriptor,
                dst_dir_fd=parent_descriptor,
                follow_symlinks=False,
            )
        except OSError as exc:
            if isinstance(exc, FileExistsError) or exc.errno == errno.EEXIST:
                raise ValueError(
                    f"OUTPUT_EXISTS: output appeared during publication: {output_name}"
                ) from None
            raise

        published = _entry_stat(parent_descriptor, output_name)
        if (
            published is None
            or not stat.S_ISREG(published.st_mode)
            or (published.st_dev, published.st_ino) != temporary_identity
        ):
            raise OSError("published handoff is not the retained temporary inode")
        os.fsync(parent_descriptor)
        os.unlink(temporary_name, dir_fd=parent_descriptor)
        temporary_name = None
        namespace_changed = True
        os.fsync(parent_descriptor)

        final = _entry_stat(parent_descriptor, output_name)
        if (
            final is None
            or not stat.S_ISREG(final.st_mode)
            or (final.st_dev, final.st_ino) != temporary_identity
            or final.st_size != len(payload)
        ):
            raise OSError("published handoff changed before completion")
        completed = True
    finally:
        if temporary_identity is not None and not completed:
            namespace_changed = (
                _unlink_if_identity(
                    parent_descriptor, output_name, temporary_identity
                )
                or namespace_changed
            )
        if temporary_name is not None and temporary_identity is not None:
            namespace_changed = (
                _unlink_if_identity(
                    parent_descriptor, temporary_name, temporary_identity
                )
                or namespace_changed
            )
        if namespace_changed and not completed:
            try:
                os.fsync(parent_descriptor)
            except OSError:
                pass
        if temporary_descriptor is not None:
            os.close(temporary_descriptor)


def _json_block(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        indent=2,
        allow_nan=False,
    )


def _render_handoff(
    manifest: dict[str, Any],
    manifest_payload: bytes,
    manifest_sha256: str,
    agent_name: str,
    pack_locator: str,
) -> bytes:
    pack_id = manifest["pack_id"]
    frames = [
        {
            "frame_id": frame["id"],
            "timestamp": frame["timestamp"],
            "file": frame["file"],
            "bytes": frame["bytes"],
            "sha256": frame["sha256"],
        }
        for frame in manifest["frames"]
    ]
    integrity = {
        "pack_id": pack_id,
        "pack_locator": pack_locator,
        "manifest_bytes": len(manifest_payload),
        "manifest_sha256": manifest_sha256,
    }
    response = {
        "status": "COMPLETE",
        "pack_id": pack_id,
        "inspected_frame_ids": [frame["frame_id"] for frame in frames],
        "findings": [
            {
                "claim": "증거로 뒷받침되는 주장",
                "epistemic_status": "observed",
                "frame_citations": [frames[0]["frame_id"]],
                "transcript_citations": [],
                "confidence": 0.0,
            }
        ],
        "limitations": [],
        "integrity_receipt": {
            "manifest_bytes": len(manifest_payload),
            "manifest_sha256": manifest_sha256,
        },
    }

    sections = [
        "# 봉인 증거팩 분석 지시서",
        "",
        "이 지시서는 한국어 우선이며 특정 제공자·모델에 종속되지 않습니다.",
        "",
        "## 수신 대상",
        "",
        "아래 JSON 식별자의 분석 에이전트가 이 지시를 수행하십시오.",
        "",
        "```json",
        _json_block({"agent_name": agent_name}),
        "```",
        "",
        "## 팩 위치와 무결성 핀",
        "",
        (
            "`pack_locator`는 이 handoff 파일의 부모 디렉터리를 기준으로 한 "
            "POSIX 상대 경로입니다. 절대 경로를 응답에 복사하지 마십시오."
        ),
        "",
        "```json",
        _json_block(integrity),
        "```",
        "",
        "## 완전한 순서형 프레임 인벤토리",
        "",
        "아래 순서는 manifest의 정본 순서입니다. 모든 supplied frame(제공 프레임)을 하나도 빠짐없이 검사하십시오.",
        "",
        "```json",
        _json_block(frames),
        "```",
    ]

    transcript = manifest.get("transcript")
    if transcript is not None:
        transcript_inventory = {
            "file": transcript["file"],
            "format": transcript["format"],
            "bytes": transcript["bytes"],
            "sha256": transcript["sha256"],
        }
        sections.extend(
            [
                "",
                "## 별도 전사 증거 인벤토리",
                "",
                (
                    "전사는 별도 증거입니다. transcript_citations는 프레임 인용과 분리하고, "
                    "전사 내용을 시각적 주장과 혼합하지 마십시오."
                ),
                "",
                "```json",
                _json_block(transcript_inventory),
                "```",
            ]
        )

    sections.extend(
        [
            "",
            "## 증거·인식론 규칙",
            "",
            "- `observed`: 제공 프레임의 픽셀에서 직접 관찰한 내용입니다. 모든 observed claim에는 하나 이상의 유효한 frame_citations가 필요합니다.",
            "- `inferred`: 인용한 프레임에 근거한 제한적 해석입니다. 모든 inferred claim에는 하나 이상의 유효한 frame_citations가 필요하며 추론임을 명시합니다.",
            "- `unknown`: 증거가 불충분하여 판단할 수 없는 내용입니다. 무엇이 부족한지 claim 또는 limitations에 명시합니다.",
            "- 전사 인용은 프레임 인용과 분리합니다. transcript_citations에만 기록하며 전사가 없으면 빈 배열을 사용합니다.",
            "",
            "## 명시적 금지 사항",
            "",
            "- 원본 동영상을 시청했다고 주장하거나 원본 동영상에 접근했다고 주장하지 마십시오. source video를 watched/accessed 했다는 표현도 금지합니다.",
            "- 네트워크, 웹, 검색, URL 열기를 사용하거나 시도하지 마십시오.",
            "- 사전 조사, 이전 대화, 기억, gold answer 또는 정답지를 사용하지 마십시오.",
            "- 표시하지 않은 추론을 사실처럼 쓰지 마십시오.",
            "- 팩을 수정, 추가, 삭제, 이동하거나 손상 복구를 시도하지 마십시오.",
            "",
            "## 실패-폐쇄 절차",
            "",
            "- manifest 또는 어느 증거든 읽을 수 없거나, 누락되었거나, 선언된 bytes 또는 SHA-256 해시가 불일치하면 분석을 중단하고 status를 `BLOCKED`로 반환하십시오.",
            "- 모든 supplied frame을 검사하지 못하면 `COMPLETE`를 반환하지 마십시오. `COMPLETE`의 inspected_frame_ids는 위 프레임 ID 전체를 정본 순서로 포함해야 합니다.",
            "- `BLOCKED`일 때는 확인하지 못한 항목과 증거가 불충분한 이유를 limitations에 기록하고 근거 없는 findings를 만들지 마십시오.",
            "- integrity_receipt는 위 manifest_bytes와 manifest_sha256을 정확히 그대로 echo해야 합니다.",
            "",
            "## 응답 계약",
            "",
            "응답은 설명이나 Markdown fence 없이 정확히 하나의 machine-readable JSON 객체여야 합니다. status는 `COMPLETE` 또는 `BLOCKED`만 허용됩니다.",
            "",
            "```json",
            _json_block(response),
            "```",
            "",
            "각 findings 항목은 claim, epistemic_status, frame_citations, transcript_citations, confidence를 모두 포함해야 합니다. confidence는 0.0부터 1.0 사이의 수입니다.",
        ]
    )
    return ("\n".join(sections) + "\n").encode("utf-8")


def generate_handoff(
    pack_root: Path,
    output_path: Path,
    agent_name: str | None = None,
) -> Path:
    """Verify a pack and exclusively publish its deterministic Markdown handoff."""
    root = Path(pack_root)
    output = Path(output_path)

    initial_report = verify_pack(root)
    initial_report.raise_for_errors()
    if initial_report.manifest_sha256 is None:
        raise ValueError("evidence pack verification did not return a manifest digest")

    normalized_agent_name = _normalize_agent_name(agent_name)
    manifest_payload, manifest = _read_manifest_snapshot(
        root, initial_report.manifest_sha256
    )
    final_report = verify_pack(root)
    final_report.raise_for_errors()
    manifest_sha256 = sha256(manifest_payload).hexdigest()
    if final_report.manifest_sha256 != manifest_sha256:
        raise ValueError("PACK_CHANGED: manifest hash mismatched final verification")

    if output.name in {"", ".", ".."}:
        raise ValueError("output_path must name a file")
    parent_descriptor, resolved_parent = _open_output_parent(output.parent)
    try:
        try:
            resolved_pack = root.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("PACK_CHANGED: verified pack root became unavailable") from exc
        resolved_output = resolved_parent / output.name
        if resolved_output == resolved_pack or resolved_pack in resolved_output.parents:
            raise ValueError("output_path must be outside the pack root")
        if _entry_stat(parent_descriptor, output.name) is not None:
            raise ValueError(f"OUTPUT_EXISTS: output already exists: {output.name}")

        pack_locator = Path(
            os.path.relpath(resolved_pack, start=resolved_parent)
        ).as_posix()
        payload = _render_handoff(
            manifest,
            manifest_payload,
            manifest_sha256,
            normalized_agent_name,
            pack_locator,
        )
        _publish_bytes(parent_descriptor, output.name, payload)
        return output
    finally:
        os.close(parent_descriptor)
