# Video Evidence Kit

Video Evidence Kit turns timestamped PNGs, a local video, or an explicitly authorized video URL into a sealed, provider-neutral Evidence Pack. The Python core and `video-evidence` CLI are canonical. A Codex Skill guides the workflow, and an optional MCP v2 stdio adapter exposes the same core operations.

> A pack is *logically immutable*: the manifest pins every evidence file by path, byte count, dimensions, and SHA-256. The tool creates a new directory, refuses to overwrite an existing output, and verification detects changes. It does not claim to set an operating-system immutability flag.

## Documentation

- [Detailed Korean MCP operations runbook](docs/MCP-OPERATIONS.ko.md)
- [Executable real-stdio walkthrough](examples/README.ko.md)
- [Generic MCP client configuration](docs/mcp-config.example.json)
- [Codex Skill](skills/video-evidence/SKILL.md)
- [Evidence Pack v1 JSON Schema](docs/schemas/manifest-v1.schema.json)

## Architecture

```mermaid
flowchart LR
    A["Existing PNG frames"] --> D["Python core + CLI"]
    B["Local video"] --> D
    C["Authorized URL<br/>explicit opt-in"] --> D
    D --> E["Sealed Evidence Pack<br/>manifest.json + frames/*.png"]
    E --> F["Deterministic verifier"]
    F --> G["Pinned handoff prompt"]
    G --> H["Any analysis agent"]
    I["Codex Skill"] -. guides .-> D
    J["Optional MCP v2 adapter"] -. calls same core .-> D
```

Acquisition, sealing, verification, and interpretation remain separate. MCP and the Skill are adapters; neither replaces the core or manifest contract.

## Install

Python 3.11 or newer is required. Evidence-pack creation and verification currently target macOS and Linux because the fail-closed filesystem boundary depends on POSIX directory descriptors, `pread`, and atomic no-clobber rename primitives. Windows is not a supported evidence-operation platform in version 0.1.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
video-evidence doctor
```

For development:

```bash
python -m pip install -e '.[dev,mcp]'
pytest -q
python -m build
```

For the optional MCP server:

```bash
python -m pip install '.[mcp]'
video-evidence-mcp
```

`ffmpeg` is required for local-video extraction. URL acquisition additionally requires `yt-dlp`. They are external executables, not Python dependencies; `video-evidence doctor --json` reports whether they are available.

## Quick start

All timestamps must be unique and strictly increasing. The CLI accepts integer milliseconds or `HH:MM:SS.mmm`.

### Seal existing PNG frames

Use an opaque source locator. Accepted forms are a lowercase bare token, `<namespace>:<token>`, or `<namespace>:sha256:<8-64 lowercase hex>`; for example `fixture:forward-green-001` or `source:sha256:3a25b5f0`. Tokens use only lowercase letters, digits, `.`, `_`, and `-`, while namespaces use lowercase letters, digits, and `-`. URL/path syntax, `..`, percent escapes, query or fragment delimiters, userinfo, URL-scheme namespaces, and secret-labeled components are rejected. Never put a path, credential, cookie, or private URL in the manifest.

```bash
video-evidence import-frames \
  --output ./evidence-packs/review-001 \
  --pack-id review-001 \
  --source-locator source:sha256:3a25b5f0 \
  --frame 00:00:10.000=./incoming/frame-a.png \
  --frame 00:00:20.000=./incoming/frame-b.png \
  --tool upstream-extractor=2026.08 \
  --json
```

### Extract from a local video

```bash
video-evidence pack-local \
  --video ./incoming/source.mp4 \
  --output ./evidence-packs/local-001 \
  --timestamp 10000 \
  --timestamp 20000 \
  --json
```

The recorded source locator is a digest-derived value such as `local:sha256:...`, never the supplied filesystem path.

### Acquire from a URL

URL acquisition is off unless the caller supplies `--allow-network`:

```bash
video-evidence pack-url \
  --url 'https://www.youtube.com/watch?v=VIDEO_ID' \
  --output ./evidence-packs/url-001 \
  --timestamp 10000 \
  --timestamp 20000 \
  --allow-network \
  --json
```

URL acquisition accepts only the built-in public YouTube, YouTube No-Cookie, and Vimeo provider host families. There is no environment-variable or caller-supplied host extension. The `yt-dlp` process ignores user configuration, disables plugins, remote components, and the generic extractor, and does not read browser cookies.

Before launching `yt-dlp`, the tool normalizes the initial HTTP(S) URL, checks that its host belongs to one of those providers, and rejects the request if any current DNS answer is loopback, private, link-local, or otherwise non-global. This is a preflight risk-reduction check, **not** a transport-level SSRF sandbox: it does not pin later DNS answers or inspect every redirect and request made by `yt-dlp`. Provider extraction can contact provider API and media/CDN endpoints. The operating-system, container, firewall, or proxy policy is the authoritative egress boundary; run URL acquisition inside an appropriate network sandbox when that distinction matters.

The download child inherits a 2 GiB per-file hard OS limit, and the completed private download directory receives an independent aggregate byte check before media reaches `ffmpeg`. This does not depend on `Content-Length`, so streamed and unknown-length output is checked too. An over-budget result fails as a sanitized `ACQUISITION_FAILED` and the temporary directory is removed. Normal temporary source media is also removed after sealing. `--keep-source` deliberately preserves a sibling file named like `url-001.source.mp4`; that file is not part of the pack and must never be committed.

### Verify and generate a handoff

```bash
video-evidence verify ./evidence-packs/review-001 --json

video-evidence handoff ./evidence-packs/review-001 \
  --output ./handoffs/review-001.md \
  --agent-name 'visual-review-agent' \
  --json
```

`handoff` re-verifies the pack, writes outside the pack, refuses to overwrite, and pins the manifest byte count and SHA-256. The generated contract requires every `observed` or `inferred` finding to cite frame IDs, keeps transcript citations separate, and uses `unknown` when evidence is insufficient.

## Evidence Pack v1

The runtime authority is [`docs/schemas/manifest-v1.schema.json`](docs/schemas/manifest-v1.schema.json) plus the stricter verifier in the Python core. A normal v1 pack contains:

```text
<pack>/
├── manifest.json
└── frames/
    ├── F001-000000010000.png
    └── F002-000000020000.png
```

The exact manifest keys are:

- `schema_version`: currently `video-evidence-pack-v1`
- `pack_id` and UTC `created_at`
- `source`: type, opaque locator, acquisition method, and tool versions
- `requested_interval`: integer millisecond bounds or `null`
- ordered `frames`: ID, milliseconds, canonical timecode, relative file, PNG dimensions, bytes, and SHA-256
- `transcript`: `null` for current public acquisition/import commands; the verifier reserves a separately hashed transcript record
- `verification`: `VERIFIED` and verifier version

`verify` performs bounded, fail-closed checks over canonical JSON, exact keys, the complete file tree, relative paths, regular files, symlinks, frame order, PNG structure and dimensions, sizes, hashes, and concurrent changes. A successful result returns the independently computed manifest SHA-256.

## Codex Skill

The repository includes the `video-evidence` Skill under `skills/video-evidence/`. It teaches an agent to run the CLI-first workflow: diagnose dependencies, choose the correct acquisition path, verify the finished pack, generate a handoff, and keep media outside Git. The Skill is operational guidance, not a second implementation.

Install it as a personal Codex Skill without overwriting an existing copy:

```bash
test ! -e ~/.codex/skills/video-evidence
mkdir -p ~/.codex/skills
cp -R skills/video-evidence ~/.codex/skills/video-evidence
```

Invoke `$video-evidence` in a new Codex task.

## MCP v2 adapter

Install the `mcp` extra and use the checked-in [exact stdio configuration example](docs/mcp-config.example.json). The [detailed Korean operations runbook](docs/MCP-OPERATIONS.ko.md) covers Codex registration, every tool contract, security, troubleshooting, upgrades, rollback, and removal. The [walkthrough](examples/mcp_stdio_walkthrough.py) starts a real stdio child server and seals two synthetic PNGs with network access disabled; the [operator client](examples/mcp_operator_client.py) accepts real frame, local-video, or explicitly authorized URL inputs. The server exposes six tools:

- `video_evidence_doctor`
- `video_evidence_pack_local`
- `video_evidence_import_frames`
- `video_evidence_verify`
- `video_evidence_generate_handoff`
- `video_evidence_pack_url`

The MCP server uses the official Python SDK v2 API and calls the same Python core as the CLI. Its URL tool is disabled unless the server process receives exactly:

```text
VIDEO_EVIDENCE_ALLOW_NETWORK=1
```

The example deliberately sets it to `0`. Change it only for an authorized acquisition run, then return it to `0`. The CLI uses the separate, explicit `--allow-network` gate; setting the MCP environment variable does not silently authorize CLI calls.

## Provider roles

The pack format does not depend on a model vendor:

- Antigravity, Gemini, or another video-capable environment may act as an upstream frame producer **only when that environment actually provides authorized video access**. Import its PNG outputs with timestamps; the kit does not claim or create proprietary access.
- Codex can orchestrate the canonical CLI through the repository Skill, verify receipts, and pass the generated handoff to an analyst.
- Grok or another research agent may contribute separate social/web context. That context is not visual evidence in the sealed pack unless it is independently captured under an appropriate evidence contract.
- Any agent that can read the supplied files may analyze a verified pack. It must say it inspected the supplied frames, not that it watched the source video.

The kit verifies pack integrity and provenance fields. It cannot prove that an upstream timestamp is truthful, that a frame came from the claimed source, or that an analyst's interpretation is correct.

## Security and privacy

- Network access is denied by default.
- URL acquisition requires `--allow-network` in the CLI or exact `VIDEO_EVIDENCE_ALLOW_NETWORK=1` for the MCP process.
- URL input is fixed to the built-in YouTube/YouTube No-Cookie/Vimeo provider families; custom hosts and the generic `yt-dlp` extractor are not enabled.
- Initial-host DNS screening is not a transport sandbox. `yt-dlp` can contact provider/CDN endpoints, so OS or network policy remains the real egress control.
- URL downloads use a 2 GiB child-process file limit plus a completed-output byte check before extraction.
- Manifest locators use the constrained opaque grammar above; paths, raw URLs, query/fragment data, userinfo-like values, and secret-labeled components are rejected.
- Subprocesses use argument arrays, bounded output, timeouts, and no shell.
- Existing final, staging, quarantine, handoff, and retained-source destinations fail closed instead of being overwritten.
- Staging is promoted only after self-verification; suspicious failures are preserved for audit when safe.
- Real videos, extracted frames, retained sources, and completed packs never belong in Git. The repository contains only code, schemas, documentation, and synthetic test data.
- Error adapters classify and sanitize failures so paths, URLs, and supplied secrets are not echoed.

Use only media you are authorized to process. Review the generated manifest and handoff before sharing them across trust boundaries.

## Reproducibility

For a reproducible import, keep the same ordered PNG bytes, timestamps, `pack_id`, `source_locator`, tool-version metadata, interval, and explicit `--created-at`. The canonical manifest and copied frame bytes will then be stable. Acquisition commands record the current UTC creation time and external tool versions, so separate runs are intentionally different receipts.

Recommended audit sequence:

```bash
video-evidence verify ./evidence-packs/review-001 --json > verify-receipt.json
shasum -a 256 ./handoffs/review-001.md
pytest -q
python -m build
```

The suite uses synthetic PNGs and fake external-media subprocess runners. MCP acceptance tests launch a real local stdio child server, but they perform no external network acquisition; no real video, downloaded frame, caption, cookie, token, or private research artifact is required or committed.

## Scope

Version 0.1 seals PNG frame packs, extracts selected timestamps from local video, acquires authorized URL media through external tools, verifies packs, and generates deterministic analysis handoffs. The verifier and handoff generator can consume a separately constructed v1 pack with a declared hashed transcript, but public CLI/MCP commands do not acquire, import, or author transcript records. It is not a video player, semantic judge, hosted storage service, authentication service, or persistent remote MCP service.

Licensed under the [MIT License](LICENSE).
