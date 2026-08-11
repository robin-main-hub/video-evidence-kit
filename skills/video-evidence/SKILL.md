---
name: video-evidence
description: Use when video review, frame extraction, visual evidence collection, or cross-agent media analysis requires an auditable and reproducible evidence pack.
---

# Video Evidence

## Overview

Create a sealed pack before analysis. The `video-evidence` CLI and verifier are the canonical authority; this Skill is guidance and MCP is optional.

On `command not found`, use the checkout's `.venv/bin/video-evidence`; otherwise install per README and rerun `doctor`. If unavailable, stop. Do not create an ad-hoc pack or manifest.

## Workflow

1. Run `video-evidence doctor` and inspect missing dependencies.
2. Choose exactly one acquisition path:
   - Existing PNG frames: run `video-evidence import-frames` with a constrained opaque source locator such as `fixture:review-001` or `source:sha256:<8-64 lowercase hex>` and one timestamp per frame.
   - Local video: run `video-evidence pack-local` with explicit timestamps.
   - Authorized URL: run `video-evidence pack-url` with explicit timestamps and `--allow-network`. Network access is off by default.
3. Run `video-evidence verify <PACK_DIR>` after creation and immediately before use. Stop unless it succeeds.
4. Run `video-evidence handoff <PACK_DIR> --output <HANDOFF.md>` only for a verified pack.
5. Give the verified pack and handoff to the agent. Never modify it; rebuild changed inputs.

## Evidence Rules

- Fail closed on any error; never hand-edit a manifest to force success.
- Do not invent evidence, metadata, timestamps, URLs, tool output, or missing context.
- Label every downstream claim as `observed`, `inferred`, or `unknown`. Never turn an inference into an observation.
- Do not commit source video, downloaded media, frames, evidence packs, or generated handoffs. Store them outside the repository.
- Use only media the user is authorized to process.

## Audit

Keep `--json` receipts outside the pack. Record pack ID, manifest SHA-256, frame count, verification result, and handoff path. Audit claims against frame timestamps.

## Optional MCP

Use MCP only when already configured. Call fully qualified tools such as `video-evidence:video_evidence_verify` and `video-evidence:video_evidence_generate_handoff`. URL acquisition uses `video-evidence:video_evidence_pack_url` only when the environment contains exactly `VIDEO_EVIDENCE_ALLOW_NETWORK=1`. Verify with the canonical CLI.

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
- Passing paths, URLs, query/fragment data, userinfo, or secret-labeled values as source locators: use a lowercase opaque token or namespace/token identifier.
