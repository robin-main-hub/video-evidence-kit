# Video Evidence Kit — Design

**Status:** approved by user directive; v0.1 transcript scope clarified before publication
**Date:** 2026-08-11  
**Repository:** `robin-main-hub/video-evidence-kit` (private)

## 1. Goal

Build a durable, provider-neutral workflow that turns a video URL, local video, or an existing set of timestamped frames into a cryptographically sealed evidence pack. Agents that cannot directly watch a video receive only the prepared pack and a generated handoff prompt. Analysis claims remain separable from acquisition receipts and later audits.

The first operational consumer is Antigravity, but no core schema or command is Antigravity-specific.

## 2. Chosen Architecture

The source of truth is a Python library and CLI. Two adapters sit above it:

1. A Codex Skill explains the safe workflow and invokes the CLI.
2. An optional stdio MCP server exposes the same deterministic operations to other clients.

This avoids putting acquisition logic inside prompts or duplicating it in each agent integration. MCP is an adapter, not the authority.

## 3. Alternatives Considered

### Prompt-only workflow

Fast to write, but cannot guarantee frame coverage, hashes, path safety, or repeatable output. Rejected as the long-term architecture.

### MCP-first service

Convenient for multiple clients, but introduces a daemon, network permissions, and protocol dependencies before the data model is stable. Rejected as the core; retained as an optional adapter.

### Skill plus deterministic CLI

Keeps packaging auditable and usable without any agent runtime. A Skill can guide Codex while the optional MCP adapter serves other clients. Selected.

## 4. Repository Boundary

The private GitHub repository contains:

- Python package and CLI
- optional MCP adapter
- Codex Skill
- JSON schemas
- synthetic test fixtures
- Korean and English documentation

It does not contain:

- downloaded videos or audio
- real YouTube frames
- captions copied from real videos
- current `useful-tool` research, gold answers, or private audit traces
- cookies, tokens, browser profiles, or absolute user-specific paths

Real packs remain local and are ignored by Git.

## 5. Core Commands

### `video-evidence doctor`

Report Python, `yt-dlp`, and `ffmpeg` availability. It performs no download and does not infer whether an operator has authorized network use.

### `video-evidence pack-url`

Given a URL and explicit timestamps, download to a temporary directory, extract timestamped frames, create a manifest, verify it, and remove the source media unless `--keep-source` is supplied. Existing output paths fail closed. Version 0.1 does not acquire or import transcripts through CLI or MCP.

### `video-evidence pack-local`

Extract a pack from an explicitly supplied local video without network access.

### `video-evidence import-frames`

Create a pack from existing images plus a timestamp map. This is the Stage-04 path for the already extracted Scrapling keyframes.

### `video-evidence verify`

Validate schema, relative paths, allowed file set, byte counts, SHA-256 values, PNG structure and dimensions, unique frame IDs, strictly increasing timestamps, and a transcript record when one is already declared by an externally constructed v1 pack.

### `video-evidence handoff`

Generate a provider-neutral analysis prompt pinned to the pack manifest. The prompt requires every claim to cite frame IDs and forbids network, prior research, and unstated inference.

## 6. Evidence-Pack Contract

Each pack contains only:

```text
manifest.json
frames/*.png
transcript/<optional file>
```

`manifest.json` records:

- schema version and pack ID
- source type and a constrained opaque locator: lowercase bare token, `<namespace>:<token>`, or `<namespace>:sha256:<8-64 lowercase hex>`; path/URL syntax and secret-labeled components are invalid
- requested interval
- acquisition method and tool versions
- ordered frame IDs, timestamps, relative filenames, dimensions, bytes, and SHA-256
- a reserved optional transcript filename, bytes, SHA-256, format, and explicit inclusion flag; public v0.1 acquisition/import commands emit `null`
- creation time and verification status

Credentials, cookies, temporary paths, and source media paths are never serialized.

## 7. Analysis Boundary

Generated handoffs distinguish three layers:

1. **Observed:** pixels, or transcript text when a supplied v1 pack already declares it, directly support the claim.
2. **Inferred:** a bounded interpretation based on cited evidence.
3. **Unknown:** evidence is insufficient.

An agent may not claim it watched the source video. It may claim only that it inspected the supplied pack. Each answer cites one or more frame IDs; transcript citations are separate. The pack manifest and generated prompt are pinned by byte count and SHA-256.

## 8. MCP Adapter

The optional stdio server exposes:

- `video_evidence_doctor`
- `video_evidence_pack_local`
- `video_evidence_import_frames`
- `video_evidence_verify`
- `video_evidence_generate_handoff`
- `video_evidence_pack_url` only when `VIDEO_EVIDENCE_ALLOW_NETWORK=1`

All path arguments are resolved and validated. Commands never use `shell=True`. The MCP adapter imports the same core functions as the CLI.

## 9. Safety and Failure Handling

- Existing output directories fail with `OUTPUT_EXISTS`.
- Work is written to a sibling staging directory and promoted only after verification.
- Failed staging is preserved under a quarantine suffix when safe.
- URL acquisition is disabled by default in MCP.
- `pack-url` requires an explicit URL and interval; it never reads browser cookies by default.
- Temporary source media is deleted after a successful pack unless explicitly retained.
- Paths in manifests are relative and cannot escape the pack root.
- Symlinks inside packs are rejected.
- Real media and packs are covered by `.gitignore`.

## 10. Testing

Tests use generated synthetic PNG files and fake subprocess runners. Coverage includes:

- valid pack creation and verification
- hash, byte, dimension, timestamp, path traversal, symlink, missing-file, and extra-file failures
- fail-closed existing outputs
- staging promotion and quarantine behavior
- deterministic handoff generation and provenance pins
- CLI smoke tests
- MCP tool registration and network-disabled behavior
- Skill structure validation

A local acceptance test imports the existing fourteen Scrapling keyframes into a Stage-04 pack outside the repository and verifies the manifest without committing the frames.

## 11. Success Criteria

- All automated tests pass.
- Package builds and CLI help works in a clean virtual environment.
- Codex Skill passes structural validation and documents the authority boundary.
- MCP server starts over stdio and lists the expected tools.
- The real Stage-04 Scrapling frame pack verifies locally and its generated public prompt contains no gold paths or answer strings.
- GitHub repository exists under `robin-main-hub`, is private, and the default branch is pushed.

## 12. Version-One Scope

Version 0.1 supports PNG evidence packs, local videos, existing frames, and URL acquisition through external `yt-dlp`/`ffmpeg` on macOS and Linux. Its fail-closed evidence operations depend on POSIX directory descriptors and atomic no-clobber rename primitives; Windows evidence operations are not supported. Its manifest verifier and handoff generator understand a separately constructed v1 pack that already declares a hashed transcript, but the public CLI and MCP do not acquire, import, or author that transcript record. Transcript production is explicitly deferred. Version 0.1 also does not provide a web UI, hosted storage, authentication service, automatic semantic scoring, or a persistent MCP daemon.
