# MCP Operations Publication Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Publish a truthful, detailed, reproducible operating guide for the private Video Evidence Kit MCP, register its purpose in GitHub metadata, and preserve the final release evidence in the canonical BIG-SHOT vault.

**Architecture:** The Python core remains the authority and the existing MCP v2 stdio server remains a thin adapter. Documentation will separate installation, client registration, tool contracts, audited examples, security boundaries, and troubleshooting; a checked-in stdio walkthrough will exercise the real server with synthetic PNGs and network disabled. GitHub metadata and BIG-SHOT will point to the same final commit and verification receipts without storing real media.

**Tech Stack:** Python 3.11+, official MCP Python SDK v2, stdio transport, pytest, Markdown, JSON, GitHub CLI, BIG-SHOT Markdown vault.

---

## File Map

- Create `docs/MCP-OPERATIONS.ko.md`: authoritative Korean installation, registration, tool-contract, security, troubleshooting, lifecycle, and operator runbook.
- Create `examples/mcp_stdio_walkthrough.py`: executable end-to-end MCP client using two generated PNGs and network-disabled stdio.
- Create `examples/mcp_operator_client.py`: executable client for operator-supplied PNGs, local video, and explicitly authorized URLs.
- Create `examples/README.ko.md`: copy-and-run walkthrough, expected results, and extensions for local video and authorized URL acquisition.
- Create `tests/test_mcp_walkthrough.py`: subprocess acceptance test for the checked-in example and assertions for exact tools, pack verification, and handoff creation.
- Create `tests/test_mcp_operator_client.py`: real-stdio acceptance tests for operator input and the explicit URL network gate.
- Create `MANIFEST.in` and `tests/test_distribution_contents.py`: keep the published runbook, schemas, Skill, and executable examples in the source distribution.
- Modify `src/video_evidence/mcp_server.py`, `src/video_evidence/handoff.py`, and `tests/test_mcp_server.py`: correct the public `INVALID_INPUT` contract discovered during independent review.
- Modify `docs/mcp-config.example.json`: retain the safe network-off default and explain its relationship to the detailed runbook through adjacent documentation.
- Modify `README.ko.md`: add a prominent MCP operations and examples entry point.
- Modify `README.md`: add the corresponding English navigation entry without duplicating the Korean runbook.
- Modify `docs/superpowers/plans/2026-08-11-mcp-operations-publication.md`: mark executed steps complete only after fresh verification.
- Create one canonical BIG-SHOT repo worklog and append exactly one matching repo INDEX row after the GitHub commit is final.

### Task 1: Add the reproducible MCP stdio walkthrough

**Files:**
- Create: `examples/mcp_stdio_walkthrough.py`
- Create: `tests/test_mcp_walkthrough.py`

- [x] **Step 1: Write the failing acceptance test**

The test runs the repository example with the current Python interpreter and an isolated output root, parses the final JSON object, and asserts the exact six tool names, `VERIFIED` pack status, two frames, an existing handoff, and network-disabled operation.

- [x] **Step 2: Run the targeted test and verify RED**

Run: `python -m pytest tests/test_mcp_walkthrough.py -q`

Expected: failure because `examples/mcp_stdio_walkthrough.py` does not exist.

- [x] **Step 3: Implement the minimal real stdio client**

Use `mcp.ClientSession`, `mcp.StdioServerParameters`, and `mcp.client.stdio.stdio_client`; initialize the session, list tools, call `video_evidence_doctor`, `video_evidence_import_frames`, `video_evidence_verify`, and `video_evidence_generate_handoff`. Generate two valid synthetic RGB PNGs with the standard library, pass only opaque locator `fixture:mcp-walkthrough-001`, set `VIDEO_EVIDENCE_ALLOW_NETWORK=0`, and print a single JSON summary after all calls succeed.

- [x] **Step 4: Run the targeted test and verify GREEN**

Run: `python -m pytest tests/test_mcp_walkthrough.py -q`

Expected: `1 passed` with no network access and no repository media artifacts.

### Task 2: Publish the detailed Korean MCP operations manual

**Files:**
- Create: `docs/MCP-OPERATIONS.ko.md`
- Create: `examples/README.ko.md`
- Modify: `docs/mcp-config.example.json`

- [x] **Step 1: Document the authority and process model**

State that the MCP is not an automatic semantic video judge: it packages selected frames, verifies bytes and metadata, and creates a constrained handoff; an analyst separately interprets the sealed frames. Include a data-flow diagram and a CLI-versus-MCP decision table.

- [x] **Step 2: Document installation and exact Codex registration**

Include editable install, persistent local install, `codex mcp add video-evidence --env VIDEO_EVIDENCE_ALLOW_NETWORK=0 -- /absolute/path/to/video-evidence-mcp`, `codex mcp get`, `codex mcp list`, and `codex mcp remove`. Explain restart/session discovery behavior and why absolute executable paths are safer than relying on GUI `PATH`.

- [x] **Step 3: Document all six tool contracts**

For each tool, list required and optional fields, defaults, path semantics, limits, exact success envelope, error envelope, and a complete JSON argument example. Record that `pack_url` is rejected unless the server process has exactly `VIDEO_EVIDENCE_ALLOW_NETWORK=1`.

- [x] **Step 4: Document real operating recipes**

Cover existing PNG import, local MP4 extraction, authorized YouTube/Vimeo acquisition, verification, handoff generation, analyst review, Antigravity-produced frames, receipt retention, rerun/no-clobber handling, and cleanup. Link the executable walkthrough and show its expected output fields.

- [x] **Step 5: Document security, limits, and troubleshooting**

Cover opaque locators, secret/path redaction, no-clobber output, staging/quarantine, symlink and file-race rejection, 2 GiB child-file limit, transport-level egress caveat, transcript non-support in public CLI/MCP, POSIX scope, error codes, dependency checks, and upgrade/rollback/uninstall procedures.

### Task 3: Connect the repository entry points and GitHub metadata

**Files:**
- Modify: `README.ko.md`
- Modify: `README.md`

- [x] **Step 1: Add concise navigation from both READMEs**

Link the detailed Korean MCP operations manual, executable stdio walkthrough, generic config example, Skill directory, and evidence schema while preserving the existing architecture statement.

- [x] **Step 2: Verify documentation paths and Markdown syntax**

Run: `git diff --check` and a repository-local link checker implemented as a short read-only Python command over relative Markdown links.

Expected: no whitespace errors and no missing checked-in relative targets.

- [x] **Step 3: Set private GitHub repository metadata**

Set description to `Private, auditable video-to-frame Evidence Pack CLI, Codex Skill, and MCP v2 stdio server with fail-closed verification.` and topics to `mcp`, `video-evidence`, `video-analysis`, `codex`, `ffmpeg`, `yt-dlp`, `evidence-pack`, and `python` using `gh repo edit`.

### Task 4: Verify, commit, publish, and record in BIG-SHOT

**Files:**
- Modify: `docs/superpowers/plans/2026-08-11-mcp-operations-publication.md`
- Create: canonical BIG-SHOT repo log selected by `PROJECT_MAP.md` and the repo INDEX rules.
- Modify: the matching canonical BIG-SHOT `INDEX-<repo-id>.md`.

- [x] **Step 1: Run fresh repository verification**

Run targeted walkthrough test, full `python -m pytest -q`, `python -m build`, Skill validator, MCP list-tools smoke, example execution, `git diff --check`, secret scan over tracked changes, and `git status --short`.

- [x] **Step 2: Review the complete diff**

Confirm no real video, audio, frame, transcript, cookie, token, private URL, local pack, or generated handoff is tracked; confirm every numeric claim in documentation comes from the fresh verification output.

- [x] **Step 3: Commit and publish**

Commit the documentation, example, acceptance test, and completed plan on `codex/document-mcp-operations`; integrate to `main` without overwriting unrelated work; push `main`; and verify `origin/main` points at the local final commit.

- [x] **Step 4: Write the canonical BIG-SHOT record**

After re-reading the canonical routing state, double-check the next worklog number from both INDEX and filenames. Record `프로젝트: <mapped project>`, private repo URL, final commit SHA, installed MCP/Skill paths, six-tool surface, network gate, real walkthrough command/result, full verification counts, GitHub metadata, limitations, decisions, and any failed attempts with reasons. Append one exact matching INDEX row and verify every new wiki link resolves.

## Plan Self-Review

- Spec coverage: dedicated operations manual, executable use example, repository registration, GitHub metadata, verification, commit/push, and BIG-SHOT recording are each mapped to one task.
- Placeholder scan: no `TBD`, `TODO`, deferred implementation, or unspecified test step remains.
- Type consistency: MCP tool names and output fields match the existing v2 server contract; the example uses the installed official SDK client surface.
- Scope: no production media, automatic semantic-scoring feature, hosted MCP transport, authentication service, or transcript acquisition is introduced.

## Independent-review corrections and fresh receipts

The first independent review found no Critical issue and six Important gaps. Each gap was reproduced against the repository before correction:

1. trusted core `INVALID_INPUT` markers reached the MCP boundary as `INTERNAL_ERROR`;
2. the documented executable lookup could accept the current directory when lookup failed;
3. the walkthrough forwarded the complete parent environment to the child;
4. the network-disabled result was a constant rather than a real rejected tool call;
5. the source distribution omitted the newly advertised runbook and examples;
6. the real-input sections showed inert JSON rather than a runnable MCP client.

The correction added narrow core-marker translation, real SDK-boundary tests, fail-closed executable discovery, an environment-leak assertion, an actual `NETWORK_DISABLED` probe, manifest-status inspection, source-distribution membership tests, and the executable operator client. Unknown core failures remain sanitized as `INTERNAL_ERROR`.

Fresh verification on 2026-08-11:

- focused correction suite: `7 passed in 4.15s`;
- full repository suite: `629 passed in 4.72s`;
- isolated sdist and wheel build: success;
- sdist membership: operations runbook, config, schema, both clients, examples README, and Skill present;
- Skill validator: `Skill is valid!`;
- persistent MCP registration: enabled stdio command `/Users/robin/.local/bin/video-evidence-mcp`, network gate stored and masked;
- persistent walkthrough: two frames, `verification.status=VERIFIED`, manifest SHA-256 `023bf96fef46051d7fc254018637858bf808f4415355202a7687cec5330e548b`, and real `NETWORK_DISABLED` rejection;
- operator-client fixed fixture: two frames and manifest SHA-256 `e661dba2634e072b5d86264fca0f2488447a2dc9ffbbcaf972df7fd0ea9e5891`;
- pre-existing Stage 04 pack: 14 frames and manifest SHA-256 `1a870fb963a981c0939b3859aff9ed2b4d5de93550ae4d9ff06b58fd223701e7`;
- relative Markdown links, whitespace, secret-shaped diff scan, and tracked/untracked media-extension scan: clean.
- post-correction independent re-review: `Critical 0 / Important 0 / Minor 0`; focused reviewer suite `73 passed in 3.94s`.

One verification attempt ran the full suite and a separate build concurrently. Because the distribution-membership test itself invokes setuptools sdist creation, both processes used the same project-local sdist staging name and the separate build observed an incomplete staging tree. The test suite still passed; no repository source failed. The build gate was therefore rerun serially in a fresh output directory and produced both the sdist and wheel successfully.

Publication and durable-record receipts:

- private GitHub `main` first publication: `67301955cc364a5621913fb9bacfc4dba6d7e7c8`, verified equal to `refs/heads/main`;
- post-merge isolated-venv suite: `629 passed in 6.40s`;
- canonical BIG-SHOT log: `ai-ops/repos/video-evidence-kit/20260811_Codex_video-evidence-kit-v0.1-정밀기록-0001_작업로그.md`;
- canonical BIG-SHOT repo index: `ai-ops/repos/video-evidence-kit/INDEX-video-evidence-kit.md`, exact `video-evidence-kit#0001` 1:1 row;
- top-level BIG-SHOT catalog: `ai-ops/INDEX-ai-ops.md` registered `video-evidence-kit` without modifying `PROJECT_MAP.md`.
