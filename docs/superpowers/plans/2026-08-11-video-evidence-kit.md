# Video Evidence Kit Implementation Plan

**Implementation status:** Completed and independently re-reviewed on 2026-08-11.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build, verify, and privately publish a reusable CLI, Codex Skill, and optional MCP server for producing sealed video evidence packs and agent handoffs.

**Architecture:** A dependency-light Python core owns manifests, frame import, verification, acquisition orchestration, and handoff generation. The CLI and MCP server are thin adapters over the core, while a Codex Skill documents the operational authority boundary. Real media stays outside Git.

**Tech Stack:** Python 3.11+, `pytest`, `build`, external `yt-dlp` and `ffmpeg`, optional official MCP Python SDK v2 (`mcp>=2,<3`), Markdown, JSON, GitHub CLI.

---

## File Map

```text
video-evidence-kit/
├── pyproject.toml                     # package metadata, CLI entries, optional extras
├── README.md                          # English overview and quickstart
├── README.ko.md                       # Korean operating guide
├── LICENSE
├── .gitignore
├── src/video_evidence/
│   ├── __init__.py                    # public version
│   ├── errors.py                      # typed domain failures
│   ├── timecode.py                    # strict timestamp parsing/formatting
│   ├── png.py                         # dependency-free PNG metadata reader
│   ├── manifest.py                    # schemas, hashes, pack verification
│   ├── pack.py                        # staging, frame import, promotion
│   ├── acquire.py                     # safe yt-dlp/ffmpeg orchestration
│   ├── handoff.py                     # provider-neutral prompt generator
│   ├── cli.py                         # argparse command surface
│   └── mcp_server.py                  # optional MCP v2 adapter
├── skills/video-evidence/
│   └── SKILL.md                       # Codex operational skill
├── tests/
│   ├── helpers.py
│   ├── test_timecode_png.py
│   ├── test_manifest.py
│   ├── test_pack.py
│   ├── test_acquire.py
│   ├── test_handoff.py
│   ├── test_cli.py
│   ├── test_mcp_server.py
│   └── test_skill.py
└── docs/
    ├── mcp-config.example.json
    └── schemas/manifest-v1.schema.json
```

### Task 1: Scaffold package and repository policy

**Files:** `pyproject.toml`, `.gitignore`, `LICENSE`, `src/video_evidence/__init__.py`, `tests/helpers.py`

- [x] Write a failing import/version smoke test in `tests/test_cli.py` that imports `video_evidence` and expects `__version__ == "0.1.0"`.
- [x] Run `python3 -m pytest tests/test_cli.py -q`; expect import failure.
- [x] Add `pyproject.toml` with `requires-python = ">=3.11"`, zero core dependencies, `dev = ["pytest>=8", "build>=1"]`, `mcp = ["mcp>=2,<3"]`, and console scripts `video-evidence` and `video-evidence-mcp`.
- [x] Add a `.gitignore` covering virtual environments, caches, build products, `packs/`, media extensions, cookies, and audit outputs.
- [x] Add MIT `LICENSE` and package version.
- [x] Create `.venv`, install editable dev package, and rerun the test; expect pass.
- [x] Initialize Git with default branch `main` and commit `chore: scaffold video evidence kit`.

### Task 2: Implement strict timecode and PNG primitives

**Files:** `src/video_evidence/timecode.py`, `src/video_evidence/png.py`, `tests/test_timecode_png.py`

- [x] Write tests for `parse_timecode("00:01:23.500") == 83.5`, millisecond formatting, malformed input, minute overflow, PNG signature, IHDR dimensions, and truncated files.
- [x] Run the test module and confirm missing-symbol failures.
- [x] Implement `parse_timecode(value: str) -> int` returning integer milliseconds and `format_timecode(milliseconds: int) -> str`.
- [x] Implement `read_png_dimensions(path: Path) -> tuple[int, int]` using the PNG signature and IHDR bytes only.
- [x] Run the module and full suite; expect pass.
- [x] Commit `feat: add timecode and png primitives`.

### Task 3: Implement manifest creation and verification

**Files:** `src/video_evidence/manifest.py`, `tests/test_manifest.py`, `docs/schemas/manifest-v1.schema.json`

- [x] Write failing tests for a valid pack and for changed hashes, byte counts, dimensions, duplicate IDs, non-increasing timestamps, absolute paths, `..` traversal, symlinks, missing frames, undeclared extra files, and transcript mismatches.
- [x] Define `sha256_file(path)`, `build_manifest(pack_root, metadata, frame_specs, transcript=None)`, and `verify_pack(pack_root) -> VerificationReport` in tests.
- [x] Run tests and confirm failures before implementation.
- [x] Implement exact-key validation for schema `video-evidence-pack-v1`; only `manifest.json`, `frames/`, optional `transcript/`, and optional `handoff/` are allowed.
- [x] Reject every symlink and any resolved path outside the pack root.
- [x] Add the matching JSON Schema document for external consumers.
- [x] Run targeted and full tests; expect pass.
- [x] Commit `feat: add sealed evidence manifest`.

### Task 4: Implement fail-closed frame import

**Files:** `src/video_evidence/pack.py`, `tests/test_pack.py`

- [x] Write failing tests for `import_frames` with ordered timestamp mappings, existing output, duplicate timestamps, staging promotion, validation failure quarantine, and cleanup behavior.
- [x] Define `FrameInput(path: Path, timestamp_ms: int)` and `import_frames(inputs, output_dir, metadata) -> Path`.
- [x] Run tests and confirm missing implementation.
- [x] Implement a sibling `.staging` directory, deterministic filenames `F001-<timecode>.png`, byte-preserving copies, manifest creation, self-verification, and atomic promotion.
- [x] On failure, move staging to `.failed-staging` only when safe; never overwrite an existing path.
- [x] Run tests; expect pass.
- [x] Commit `feat: import and seal frame packs`.

### Task 5: Implement deterministic handoff generation

**Files:** `src/video_evidence/handoff.py`, `tests/test_handoff.py`

- [x] Write failing tests requiring manifest byte/SHA pins, complete frame inventory, observed/inferred/unknown labels, frame citations, transcript separation, no source-media claim, no network/search/prior-research use, and deterministic output.
- [x] Define `generate_handoff(pack_root, output_path, agent_name=None) -> Path`.
- [x] Run tests and confirm failure.
- [x] Generate a Korean-first provider-neutral Markdown prompt containing only pack-relative evidence, required output JSON shape, and fail-closed rules.
- [x] Verify an existing handoff path is never overwritten.
- [x] Run tests; expect pass.
- [x] Commit `feat: generate agent evidence handoffs`.

### Task 6: Implement safe local and URL acquisition

**Files:** `src/video_evidence/acquire.py`, `tests/test_acquire.py`

- [x] Write failing tests with a fake runner for command arrays, interval validation, missing binaries, URL network gate, temporary source cleanup, `--keep-source`, ffmpeg timestamp extraction, and subprocess failure receipts.
- [x] Define `doctor()`, `pack_local(video_path, output_dir, timestamps)`, and `pack_url(url, output_dir, timestamps, allow_network=False, keep_source=False)`.
- [x] Run tests and confirm failure.
- [x] Implement subprocess calls as argument arrays with `shell=False`; do not read cookies or browser profiles.
- [x] Require explicit network authorization for URL acquisition and record only tool names/versions, not temp paths or credentials.
- [x] Reuse `import_frames` for final sealing.
- [x] Run tests; expect pass.
- [x] Commit `feat: add safe video acquisition`.

### Task 7: Build CLI surface

**Files:** `src/video_evidence/cli.py`, `tests/test_cli.py`

- [x] Write failing CLI tests for `doctor`, `import-frames`, `pack-local`, `pack-url`, `verify`, `handoff`, JSON error output, and exit codes.
- [x] Run targeted tests and confirm failure.
- [x] Implement argparse subcommands with explicit inputs and machine-readable `--json` output.
- [x] Map domain errors to stable codes: `OUTPUT_EXISTS`, `INVALID_INPUT`, `DEPENDENCY_MISSING`, `NETWORK_DISABLED`, `ACQUISITION_FAILED`, and `VERIFICATION_FAILED`.
- [x] Run CLI and full tests; expect pass.
- [x] Commit `feat: expose video evidence cli`.

### Task 8: Add optional MCP v2 adapter

**Files:** `src/video_evidence/mcp_server.py`, `tests/test_mcp_server.py`, `docs/mcp-config.example.json`

- [x] Install the optional extra with `pip install -e '.[dev,mcp]'`.
- [x] Write failing tests for six registered tool names, structured dict returns, path errors, and `video_evidence_pack_url` returning `NETWORK_DISABLED` unless `VIDEO_EVIDENCE_ALLOW_NETWORK=1`.
- [x] Use the official v2 API `from mcp.server import MCPServer` and create one server instance.
- [x] Decorate thin functions that call the same core APIs; make `main()` call `mcp.run()` for stdio.
- [x] Add a generic stdio client configuration example without absolute machine paths.
- [x] Run MCP tests and a server-import smoke test; expect pass.
- [x] Commit `feat: add optional mcp server`.

### Task 9: Create and validate the Codex Skill

**Files:** `skills/video-evidence/SKILL.md`, `tests/test_skill.py`

- [x] Write a failing structural test for YAML frontmatter, name `video-evidence`, concise description, explicit triggers, CLI-first workflow, no embedded secrets, and references to actual commands.
- [x] Write the Skill with progressive disclosure: doctor, choose acquisition path, create/verify pack, generate handoff, audit outputs, and never commit media.
- [x] Run structural tests and the Skill validation tooling supplied by the skill-creator instructions.
- [x] Commit `feat: add video evidence codex skill`.

### Task 10: Documentation, build, and synthetic acceptance

**Files:** `README.md`, `README.ko.md`

- [x] Document installation, CLI examples, Skill installation, MCP configuration, privacy boundary, and troubleshooting in English and Korean.
- [x] Run `python -m build` and install the wheel into a clean temporary virtual environment.
- [x] Generate synthetic PNGs, import a pack, verify it, generate a handoff, and confirm reproducible hashes.
- [x] Run `pytest -q`; require zero failures.
- [x] Commit `docs: add operating guides and release checks`.

### Task 11: Local Stage-04 real-frame acceptance outside Git

**Files outside repository:**

- `<research-root>/frame-packs/stage04-scrapling-001`
- `<research-root>/ANTIGRAVITY-STAGE-04-FRAME-PACK-001-PROMPT.md`

- [x] Verify both output paths and their staging/quarantine siblings are absent.
- [x] Import the fourteen existing high-resolution Scrapling keyframes with their sealed timestamps.
- [x] Verify the resulting pack and generate the public Antigravity handoff.
- [x] Scan the handoff for gold paths, gold answer strings, source-video claims, and absolute private input paths.
- [x] Record pack manifest and prompt byte/SHA receipts outside Git.

### Task 12: Final review and private GitHub publication

- [x] Run `pytest -q`, `python -m build`, wheel smoke installation, Skill validation, MCP import/list-tools smoke, and Stage-04 pack verification fresh.
- [x] Run a secret and large-file scan; confirm real media, packs, gold, cookies, and tokens are absent from the Git index.
- [x] Request an independent code review and fix every Critical or Important finding.
- [x] Ensure `git status --short` contains only intended files, commit the final receipt, and create private repository `robin-main-hub/video-evidence-kit`.
- [x] Push `main`, verify `isPrivate=true`, default branch, remote HEAD, and repository URL through GitHub API.

## Plan Self-Review

- Spec coverage: CLI, Skill, MCP adapter, sealed schemas, safety, synthetic tests, local real-frame acceptance, and private publication all map to tasks.
- Placeholder scan: no deferred implementation marker or unspecified error-handling step remains.
- Type consistency: timestamps are integer milliseconds internally and canonical strings in manifests; all adapters use the same core functions.
- Dependency decision: core remains dependency-free; official MCP Python SDK v2 is optional and bounded to `mcp>=2,<3`.
- Version-control boundary: real media and current research stay outside the new repository.
