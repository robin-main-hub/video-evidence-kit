---
name: video-evidence
description: Use when video review, frame extraction, visual evidence collection, or cross-agent media analysis requires an auditable and reproducible evidence pack.
---

# Video Evidence

## Overview

Create a sealed frame pack before asking another agent to analyze video. Treat the `video-evidence` CLI and its manifest verifier as the canonical authority; treat the Skill as guidance and MCP as optional convenience only.

## Workflow

1. Run `video-evidence doctor` and inspect missing dependencies.
2. Choose exactly one acquisition path:
   - Existing PNG frames: run `video-evidence import-frames` with an opaque, non-absolute source locator and one timestamp per frame.
   - Local video: run `video-evidence pack-local` with explicit timestamps.
   - Authorized URL: run `video-evidence pack-url` with explicit timestamps and `--allow-network`. Network access is off by default.
3. Run `video-evidence verify <PACK_DIR>` after creation and immediately before use. Stop unless it succeeds.
4. Run `video-evidence handoff <PACK_DIR> --output <HANDOFF.md>` only for a verified pack.
5. Give the sealed pack and generated handoff to the analysis agent. Keep the pack unchanged; rebuild it if inputs change.

## Evidence Rules

- Fail closed. Stop and report the typed error when acquisition, verification, or handoff fails; do not hand-edit a manifest to force success.
- Do not invent evidence, metadata, timestamps, URLs, tool output, or missing context.
- Label every downstream claim as `observed`, `inferred`, or `unknown`. Never turn an inference into an observation.
- Do not commit source video, downloaded media, frames, evidence packs, or generated handoffs. Store them outside the repository.
- Use only media the user is authorized to process.

## Audit

Capture `--json` receipts outside the pack. Record the pack ID, manifest SHA-256, frame count, verification outcome, and handoff path. Audit each downstream claim against a referenced frame timestamp.

## Optional MCP

Prefer the CLI for reproducible work. If the MCP adapter is already configured, use fully qualified tools such as `video-evidence:video_evidence_doctor`, `video-evidence:video_evidence_import_frames`, `video-evidence:video_evidence_pack_local`, `video-evidence:video_evidence_verify`, and `video-evidence:video_evidence_generate_handoff`. URL acquisition uses `video-evidence:video_evidence_pack_url` only when the server environment contains exactly `VIDEO_EVIDENCE_ALLOW_NETWORK=1`. Verify the resulting pack with the canonical CLI.

## Quick Reference

| Need | Command |
|---|---|
| Check runtime | `video-evidence doctor --json` |
| Seal PNGs | `video-evidence import-frames --help` |
| Extract local frames | `video-evidence pack-local --help` |
| Acquire URL | `video-evidence pack-url --help` |
| Verify seal | `video-evidence verify <PACK_DIR> --json` |
| Create prompt | `video-evidence handoff <PACK_DIR> --output <HANDOFF.md>` |

## Example

Seal two existing frames, verify the pack, then create its handoff:

```bash
video-evidence doctor
video-evidence import-frames \
  --output <PACK_DIR> \
  --pack-id <PACK_ID> \
  --source-locator <OPAQUE_SOURCE> \
  --frame 10000=<FRAME_001.PNG> \
  --frame 20000=<FRAME_002.PNG>
video-evidence verify <PACK_DIR>
video-evidence handoff <PACK_DIR> --output <HANDOFF.md>
```

## Common Mistakes

- Reusing an unverified ad-hoc folder: import it through the CLI instead.
- Treating a successful download as verified evidence: require `verify` success.
- Enabling URL access implicitly: require `--allow-network` for CLI or the exact MCP environment gate.
- Passing private absolute paths as source locators: use an opaque identifier.
