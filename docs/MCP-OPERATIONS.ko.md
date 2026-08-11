# Video Evidence MCP 운영 매뉴얼

이 문서는 Video Evidence Kit의 **MCP v2 stdio 서버를 설치·등록·호출·감사·업그레이드하는 정본 운영서**입니다. CLI 전체 설명은 [한국어 README](../README.ko.md), manifest 형식은 [Evidence Pack v1 JSON Schema](schemas/manifest-v1.schema.json), 합성 검증은 [실행 가능한 walkthrough](../examples/mcp_stdio_walkthrough.py), 실제 운영자 입력은 [operator client](../examples/mcp_operator_client.py)를 참조하십시오.

## 먼저 답: 이것은 무엇을 하는 MCP인가

Video Evidence MCP는 영상을 자동으로 이해하고 최종 의미 판정을 내리는 MCP가 아닙니다. 다음 네 일을 수행하는 **증거 준비·봉인·검증 MCP**입니다.

1. 기존 PNG 프레임을 가져오거나 로컬 영상·허가된 URL에서 지정 시점의 프레임을 추출합니다.
2. 프레임 바이트, 순서, 시각, 크기, PNG 구조, SHA-256을 `manifest.json`에 고정합니다.
3. 팩 전체를 다시 읽어 변조·추가 파일·경로 탈출·symlink·교체 race를 검사합니다.
4. 별도의 시각 분석 에이전트가 프레임 ID를 인용하며 답하도록 제한된 handoff를 만듭니다.

따라서 실제 구조는 다음과 같습니다.

```mermaid
flowchart LR
    A["기존 PNG"] --> M["Video Evidence MCP\nstdio adapter"]
    B["로컬 영상"] --> M
    C["허가된 URL\n별도 네트워크 승인"] --> M
    M --> K["Python core\n정본 로직"]
    K --> P["Evidence Pack\nmanifest + frames"]
    P --> V["독립 재검증"]
    V --> H["분석 handoff"]
    H --> X["Codex·Gemini 등\n시각 분석자"]
    X --> R["observed / inferred / unknown\n+ frame citations"]
```

MCP는 얇은 호출 어댑터이고 Python 코어가 정본입니다. MCP 없이 CLI로도 같은 결과를 만들 수 있습니다.

## 언제 MCP를 쓰고 언제 CLI를 쓰나

| 상황 | 권장 표면 | 이유 |
|---|---|---|
| 에이전트가 도구 목록을 발견하고 구조화 인자로 호출 | MCP | JSON Schema와 `isError`가 클라이언트에 노출됨 |
| 사람이 한 번 실행하거나 shell 자동화 | CLI | 호출·환경·종료코드가 가장 명시적임 |
| URL 다운로드처럼 네트워크 승인이 필요한 예외 작업 | 우선 CLI | 매 호출마다 `--allow-network`를 눈으로 확인 가능 |
| 반복적인 pack 검증·handoff 생성 | MCP 또는 CLI | 둘 다 동일 코어를 호출함 |
| 프레임의 의미·UI 상태·행동을 판정 | 별도 분석 에이전트 | MCP 자체는 semantic judge가 아님 |
| 자막을 획득·작성·요약 | 다른 상류 도구 | 공개 CLI/MCP는 transcript를 만들지 않음 |

## 실행 모델과 신뢰 경계

- 전송 방식은 로컬 **stdio**입니다. 포트를 열거나 상시 daemon으로 대기하지 않습니다.
- Codex 같은 MCP 클라이언트가 필요할 때 `video-evidence-mcp` 자식 프로세스를 실행합니다.
- 서버는 공식 Python MCP SDK v2를 사용하며 정확히 여섯 개 도구만 등록합니다.
- 모든 도구는 `additionalProperties: false` 스키마를 사용합니다. 모르는 키를 붙이면 실패합니다.
- MCP 응답은 사람용 텍스트와 기계용 `structuredContent`에 같은 envelope를 넣습니다.
- 실제 영상, 프레임, 완성 pack, handoff, retained source는 Git 저장소 밖에 둡니다.
- 팩 무결성 검증은 “이 프레임이 정말 그 원본 영상에서 왔다”거나 “샘플링이 충분하다”는 사실까지 증명하지 않습니다. 그것은 상류 획득 영수증과 운영자 판단의 책임입니다.

## 요구사항

### 필수

- Python 3.11 이상
- macOS 또는 Linux
- `video-evidence-kit` Python 패키지
- MCP 사용 시 optional dependency `mcp>=2,<3`

### 작업별 외부 실행 파일

| 작업 | 필요 도구 | 네트워크 |
|---|---|---|
| 기존 PNG import | 없음 | 없음 |
| pack 검증·handoff | 없음 | 없음 |
| 로컬 영상 추출 | `ffmpeg` | 없음 |
| URL 영상 획득 | `yt-dlp`, `ffmpeg` | 명시적 승인 필요 |

현재 의존성 상태는 네트워크 없이 확인할 수 있습니다.

```bash
video-evidence doctor --json
```

## 설치

### 저장소 개발 설치

저장소 루트에서 다음을 실행합니다.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev,mcp]'
.venv/bin/video-evidence doctor --json
```

이 방식은 저장소 위치를 옮기면 executable 경로도 바뀝니다. 장기 등록에는 다음처럼 고정된 별도 venv를 권장합니다.

### 장기 운영용 고정 설치

아래 예시는 저장소 루트에서 실행합니다. `~`를 MCP 도구 인자에 넣는 것은 금지에 가깝게 생각해야 하지만, shell 설치 명령에서 확장되는 `"$HOME"`은 사용할 수 있습니다.

```bash
python3 -m venv "$HOME/.local/share/video-evidence-kit/venv"
"$HOME/.local/share/video-evidence-kit/venv/bin/python" \
  -m pip install '.[mcp]'
mkdir -p "$HOME/.local/bin"
ln -s "$HOME/.local/share/video-evidence-kit/venv/bin/video-evidence" \
  "$HOME/.local/bin/video-evidence"
ln -s "$HOME/.local/share/video-evidence-kit/venv/bin/video-evidence-mcp" \
  "$HOME/.local/bin/video-evidence-mcp"
```

이미 같은 symlink나 파일이 있으면 위 `ln -s`는 실패합니다. 기존 설치를 덮어쓰지 말고 먼저 `ls -l`과 `readlink`로 대상을 확인하십시오.

## Codex에 MCP 등록

### 1. executable 절대경로 확인

GUI 앱은 interactive shell의 `PATH`를 그대로 상속하지 않을 수 있습니다. 등록에는 절대경로가 안전합니다.

```bash
MCP_BIN="$(python3 - <<'PY'
import os
import shutil

executable = shutil.which("video-evidence-mcp")
if executable is None:
    raise SystemExit("video-evidence-mcp is not on PATH")
print(os.path.abspath(executable))
PY
)"
test -f "$MCP_BIN"
test -x "$MCP_BIN"
printf '%s\n' "$MCP_BIN"
```

저장소 venv를 직접 등록할 때는 다음처럼 경로를 만듭니다.

```bash
MCP_BIN="$(pwd)/.venv/bin/video-evidence-mcp"
test -x "$MCP_BIN"
```

### 2. 네트워크 차단 상태로 등록

```bash
codex mcp add video-evidence \
  --env VIDEO_EVIDENCE_ALLOW_NETWORK=0 \
  -- "$MCP_BIN"
```

`--` 뒤는 Codex가 stdio 서버를 시작할 때 실행할 command array입니다. 이 저장소는 추가 인자가 필요하지 않습니다.

### 3. 등록 영수증 확인

```bash
codex mcp get video-evidence
codex mcp list
```

정상 등록의 핵심 필드는 다음과 같습니다.

```text
video-evidence
  enabled: true
  transport: stdio
  command: /absolute/path/to/video-evidence-mcp
  env: VIDEO_EVIDENCE_ALLOW_NETWORK=*****
```

Codex는 환경변수 값을 출력에서 가릴 수 있습니다. 마스킹은 값이 `1`이라는 뜻이 아니므로, 등록 명령과 로컬 설정을 함께 관리하십시오.

등록 직후 이미 열려 있던 작업에서 도구가 보이지 않으면 새 Codex 작업을 열거나 클라이언트를 재시작해 MCP 목록을 다시 로드합니다.

### 4. 교체·해제

`codex mcp add`로 기존 이름을 조용히 덮어쓴다고 가정하지 마십시오. 현재 값을 먼저 확인한 뒤 의도적으로 교체합니다.

```bash
codex mcp get video-evidence
codex mcp remove video-evidence
codex mcp add video-evidence \
  --env VIDEO_EVIDENCE_ALLOW_NETWORK=0 \
  -- "/new/absolute/path/video-evidence-mcp"
codex mcp get video-evidence
```

완전 해제:

```bash
codex mcp remove video-evidence
```

## 다른 stdio MCP 클라이언트에 등록

범용 설정 형태는 [mcp-config.example.json](mcp-config.example.json)에 있습니다.

```json
{
  "mcpServers": {
    "video-evidence": {
      "command": "video-evidence-mcp",
      "args": [],
      "env": {
        "VIDEO_EVIDENCE_ALLOW_NETWORK": "0"
      }
    }
  }
}
```

클라이언트가 login shell의 `PATH`를 상속하지 않는다면 `command`를 절대경로로 바꿉니다. HTTP URL, bearer token, OAuth 설정은 필요하지 않습니다. 이것은 원격 MCP 서버가 아닙니다.

## 공통 도구 계약

### 경로

- 경로 문자열은 1~4,096자입니다.
- `~` expansion을 하지 않습니다. `~/video.mp4`는 홈 디렉터리가 아니라 서버 현재 디렉터리 아래의 문자 그대로 `~` 폴더로 해석될 수 있습니다.
- 상대경로는 **MCP 서버 프로세스의 현재 작업 디렉터리**를 기준으로 절대화됩니다. 클라이언트별 cwd가 다를 수 있으므로 운영에서는 절대경로를 사용하십시오.
- control character가 포함된 경로는 거부됩니다.
- 최종 output, staging, quarantine, retained source, handoff가 이미 있으면 덮어쓰지 않고 실패합니다.

### 타임스탬프

- MCP에서는 정수 밀리초만 받습니다. CLI가 받는 `HH:MM:SS.mmm` 문자열은 MCP 인자가 아닙니다.
- 0 이상이어야 합니다.
- 1~999개를 받습니다.
- 중복 없이 **엄격히 증가하는 순서**여야 합니다. 단순히 서로 다른 값이면 충분하지 않습니다.

### 텍스트와 ID

- 일반 텍스트는 1~4,096자이며 앞뒤 공백과 control character를 거부합니다.
- `pack_id`는 영문자 또는 숫자로 시작하고 이후 영문자·숫자·`.`·`_`·`-`만 허용합니다.
- `source_locator`는 최대 161자의 opaque ID입니다. URL, 파일 경로, `..`, URL scheme, query/fragment, userinfo, `token`·`secret`·`password` 등 민감 표지 성분을 넣을 수 없습니다.
- 허용 예: `fixture:mcp-walkthrough-001`, `source:sha256:3a25b5f0`.
- 금지 예: `https://example.com/video`, `file:/private/video.mp4`, `source:token-123`, `../video`.

### 성공 envelope

모든 성공 도구는 `structuredContent`와 단일 text content에 같은 객체를 반환하고 MCP `isError`는 `false`입니다.

```json
{
  "ok": true,
  "tool": "video_evidence_verify",
  "result": {
    "frame_count": 2,
    "manifest_sha256": "64-lowercase-hex"
  }
}
```

### 실패 envelope

모든 공개 실패는 경로·URL·민감 입력을 정리한 envelope로 반환되고 MCP `isError`는 `true`입니다.

```json
{
  "ok": false,
  "tool": "video_evidence_pack_url",
  "error": {
    "code": "NETWORK_DISABLED",
    "message": "network access is disabled"
  }
}
```

안정된 오류 코드는 다음 일곱 개입니다.

| 코드 | 의미 | 운영자 조치 |
|---|---|---|
| `INVALID_INPUT` | 스키마·값·순서·문법 오류 | 도구 인자와 절대경로 확인 |
| `OUTPUT_EXISTS` | no-clobber 출력 충돌 | 기존 산출물을 감사한 뒤 새 이름 사용 |
| `DEPENDENCY_MISSING` | MCP SDK, `ffmpeg`, `yt-dlp` 또는 안전 플랫폼 기능 없음 | `doctor`, 설치, 실행환경 확인 |
| `NETWORK_DISABLED` | URL 호출에 정확한 승인 없음 | 가능하면 CLI로 명시 승인; MCP 환경 재검토 |
| `ACQUISITION_FAILED` | 다운로드·추출·출력 부모·정리·네트워크 경계 실패 | 입력과 외부 도구 영수증 확인 |
| `VERIFICATION_FAILED` | manifest/프레임/tree/race/승격 검증 실패 | 팩을 신뢰하지 말고 quarantine·원본 확인 |
| `INTERNAL_ERROR` | 공개 분류가 없는 내부 오류 | 입력을 되비치지 말고 재현 절차와 버전 기록 |

## 정확한 여섯 개 도구

| 도구 | 역할 | 네트워크 | 핵심 결과 |
|---|---|---|---|
| `video_evidence_doctor` | Python·`ffmpeg`·`yt-dlp` 상태 | 없음 | dependency report |
| `video_evidence_pack_local` | 로컬 영상 지정 시점 추출·봉인 | 없음 | pack 절대경로 |
| `video_evidence_import_frames` | 기존 PNG 순서·시각을 새 팩으로 봉인 | 없음 | pack 절대경로 |
| `video_evidence_verify` | 팩 독립 재검증 | 없음 | frame count, manifest SHA-256 |
| `video_evidence_generate_handoff` | 검증된 팩용 분석 지시서 생성 | 없음 | handoff 절대경로 |
| `video_evidence_pack_url` | 허가 URL 다운로드·추출·봉인 | 있음 | pack 절대경로 |

### 1. `video_evidence_doctor`

인자:

```json
{}
```

성공 결과 예:

```json
{
  "ok": true,
  "tool": "video_evidence_doctor",
  "result": {
    "python": {"available": true, "version": "3.14.6"},
    "ffmpeg": {"available": true, "version": "ffmpeg version 8.1.2 ..."},
    "yt-dlp": {"available": true, "version": "2026.07.04"}
  }
}
```

`doctor`는 설치 여부와 버전만 확인하며 URL을 다운로드하지 않습니다.

### 2. `video_evidence_pack_local`

필수 인자:

| 필드 | 타입 | 조건 |
|---|---|---|
| `video_path` | string | 읽을 로컬 영상의 절대경로 권장 |
| `output_dir` | string | 아직 존재하지 않는 최종 pack 경로 |
| `timestamps` | integer[] | 1~999개, 0 이상, 엄격히 증가 |

호출 예:

```json
{
  "video_path": "/data/incoming/demo.mp4",
  "output_dir": "/data/evidence-packs/demo-local-001",
  "timestamps": [1000, 2500, 5000]
}
```

성공 결과:

```json
{
  "ok": true,
  "tool": "video_evidence_pack_local",
  "result": {"output": "/data/evidence-packs/demo-local-001"}
}
```

이 도구는 `ffmpeg`가 필요합니다. manifest에는 원본 절대경로가 아니라 미디어 digest에서 만든 `local:sha256:...` locator가 들어갑니다.

### 3. `video_evidence_import_frames`

필수 인자:

| 필드 | 타입 | 조건 |
|---|---|---|
| `frames` | object[] | `{path, timestamp_ms}` 정확히 두 키, 1~999개 |
| `output_dir` | string | 아직 존재하지 않는 pack 경로 |
| `pack_id` | string | safe identifier |
| `source_locator` | string | opaque locator 문법 |

선택 인자:

| 필드 | 기본값 | 조건 |
|---|---|---|
| `created_at` | 호출 시점 UTC | timezone이 있는 RFC3339, UTC로 정규화 |
| `acquisition_method` | `video-evidence import-frames` | 1~4,096자 안전 텍스트 |
| `tools` | `{}` + 코어가 `video-evidence` 버전 추가 | 최대 128개 name/version; 자체 버전 위조 금지 |
| `requested_interval` | 첫·마지막 프레임 시각 | 정확히 `{start_ms, end_ms}`, `end_ms >= start_ms` |

완전한 호출 예:

```json
{
  "frames": [
    {"path": "/data/frames/frame-a.png", "timestamp_ms": 1000},
    {"path": "/data/frames/frame-b.png", "timestamp_ms": 2500}
  ],
  "output_dir": "/data/evidence-packs/demo-import-001",
  "pack_id": "demo-import-001",
  "source_locator": "source:sha256:3a25b5f0",
  "created_at": "2026-08-11T00:00:00Z",
  "acquisition_method": "authorized upstream frame export",
  "tools": {"upstream-exporter": "2026.08"},
  "requested_interval": {"start_ms": 500, "end_ms": 3000}
}
```

성공 결과:

```json
{
  "ok": true,
  "tool": "video_evidence_import_frames",
  "result": {"output": "/data/evidence-packs/demo-import-001"}
}
```

입력 PNG 바이트는 목적지에 복사되며 각 파일은 구조·CRC·scanline·크기·SHA-256 검사를 받습니다. 입력 순서가 정본 프레임 순서입니다.

### 4. `video_evidence_verify`

인자:

```json
{
  "pack_root": "/data/evidence-packs/demo-import-001"
}
```

성공 결과:

```json
{
  "ok": true,
  "tool": "video_evidence_verify",
  "result": {
    "frame_count": 2,
    "manifest_sha256": "023bf96fef46051d7fc254018637858bf808f4415355202a7687cec5330e548b"
  }
}
```

위 해시는 checked-in 합성 walkthrough fixture의 실제 결과입니다. 다른 pack에는 다른 해시가 나오는 것이 정상입니다.

### 5. `video_evidence_generate_handoff`

필수 인자:

| 필드 | 타입 | 조건 |
|---|---|---|
| `pack_root` | string | 검증 가능한 pack 절대경로 |
| `output_path` | string | pack 밖의 아직 존재하지 않는 파일 |

선택 인자 `agent_name`은 `null` 또는 1~80자의 안전한 단일행 이름입니다.

```json
{
  "pack_root": "/data/evidence-packs/demo-import-001",
  "output_path": "/data/handoffs/demo-import-001.md",
  "agent_name": "visual-review-agent"
}
```

성공 결과:

```json
{
  "ok": true,
  "tool": "video_evidence_generate_handoff",
  "result": {"output": "/data/handoffs/demo-import-001.md"}
}
```

handoff 생성기는 pack을 전후 두 번 검증합니다. handoff에는 manifest hash, frame ID·시각·파일·hash, prompt-injection 경계, 분석 응답 JSON 계약이 들어갑니다.

### 6. `video_evidence_pack_url`

필수 인자:

| 필드 | 타입 | 조건 |
|---|---|---|
| `url` | string | 허가된 단일 HTTP(S) YouTube/Vimeo 계열 URL |
| `output_dir` | string | 아직 존재하지 않는 pack 경로 |
| `timestamps` | integer[] | 1~999개, 0 이상, 엄격히 증가 |

선택 `keep_source`의 기본값은 `false`입니다.

```json
{
  "url": "https://www.youtube.com/watch?v=VIDEO_ID",
  "output_dir": "/data/evidence-packs/demo-url-001",
  "timestamps": [10000, 20000],
  "keep_source": false
}
```

기본 등록에서는 반드시 다음처럼 실패해야 정상입니다.

```json
{
  "ok": false,
  "tool": "video_evidence_pack_url",
  "error": {
    "code": "NETWORK_DISABLED",
    "message": "network access is disabled"
  }
}
```

MCP 서버 프로세스 환경이 **정확히** `VIDEO_EVIDENCE_ALLOW_NETWORK=1`일 때만 코어가 호출됩니다. 미설정, `0`, `true`, `yes`, 공백 포함 값은 모두 차단입니다. 운영상 URL 획득은 네트워크-off MCP를 상시 유지하고 CLI의 명시적 `--allow-network`로 실행하는 편이 더 감사하기 쉽습니다.

## 복사해 실행하는 실제 stdio 예제

[walkthrough 코드](../examples/mcp_stdio_walkthrough.py)는 mock이 아니라 실제 `video-evidence-mcp` 자식 프로세스를 stdio로 실행합니다. 합성 RGB PNG 두 장을 만들고 다음 다섯 도구를 차례로 호출합니다.

1. `video_evidence_doctor`
2. `video_evidence_pack_url` — 실제 네트워크 전에 `NETWORK_DISABLED`인지 확인
3. `video_evidence_import_frames`
4. `video_evidence_verify`
5. `video_evidence_generate_handoff`

실행:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[mcp]'
.venv/bin/python examples/mcp_stdio_walkthrough.py \
  --output-root /tmp/video-evidence-mcp-walkthrough-001
```

`--output-root`는 존재하지 않아야 합니다. 예제는 상위 환경에 `VIDEO_EVIDENCE_ALLOW_NETWORK=1`이 있더라도 서버 자식에는 명시적으로 `0`을 전달합니다.

검증된 v0.1.0 fixture 결과 핵심값:

```json
{
  "status": "WALKTHROUGH_COMPLETE",
  "network_allowed": false,
  "network_probe": {
    "ok": false,
    "tool": "video_evidence_pack_url",
    "error": {
      "code": "NETWORK_DISABLED",
      "message": "network access is disabled"
    }
  },
  "tools": [
    "video_evidence_doctor",
    "video_evidence_pack_local",
    "video_evidence_import_frames",
    "video_evidence_verify",
    "video_evidence_generate_handoff",
    "video_evidence_pack_url"
  ],
  "verify": {
    "ok": true,
    "result": {
      "frame_count": 2,
      "manifest_sha256": "023bf96fef46051d7fc254018637858bf808f4415355202a7687cec5330e548b"
    },
    "tool": "video_evidence_verify"
  }
}
```

상세 실행법과 산출물 트리는 [examples/README.ko.md](../examples/README.ko.md)에 있습니다.

실제 PNG·로컬 영상·허가된 URL을 MCP로 처리할 때는 [operator client](../examples/mcp_operator_client.py)를 사용합니다. 세 모드 모두 acquisition 뒤 verify를 수행하고 선택적으로 handoff까지 생성하며, URL 모드는 `--allow-network`가 없으면 서버를 시작하기 전에 실패합니다. 완전한 복사 실행 명령과 분석 에이전트의 실제 JSON 응답 예시는 [실사용 예제 문서](../examples/README.ko.md)에 있습니다.

## 실전 운영 레시피

### 레시피 A: Antigravity·Gemini가 만든 프레임을 봉인

1. 상류 도구가 실제로 읽은 영상과 선택 시각을 별도 영수증에 기록합니다.
2. PNG를 Git 밖의 새 디렉터리에 저장합니다.
3. MCP `video_evidence_import_frames`에 절대경로·밀리초·opaque locator를 전달합니다.
4. 반환된 pack을 `video_evidence_verify`로 다시 검증합니다.
5. handoff를 생성해 별도 분석 에이전트에 pack과 함께 제공합니다.
6. 분석 결과가 모든 관찰에 `F001` 같은 frame citation을 붙였는지 확인합니다.

이 흐름은 상류 프레임 생산자를 신뢰하는 것이 아니라, **상류 결과를 받은 뒤 더 이상 조용히 바뀌지 않게 봉인**하는 흐름입니다.

### 레시피 B: 로컬 MP4의 특정 장면 점검

1. `doctor`에서 `ffmpeg.available=true`를 확인합니다.
2. 운영자가 시각을 밀리초로 확정합니다.
3. `video_evidence_pack_local`을 새 output으로 호출합니다.
4. `verify` 결과의 `frame_count`와 `manifest_sha256`을 작업로그에 저장합니다.
5. handoff와 pack을 파일 접근 가능한 분석자에게 전달합니다.

장면 전환이 빠르면 한 시점만 쓰지 말고 전후 시각을 추가합니다. 도구는 샘플링 충분성을 자동 판정하지 않습니다.

### 레시피 C: 허가된 YouTube/Vimeo URL

1. 콘텐츠 접근·처리 권한을 확인합니다.
2. 가능하면 MCP 등록은 network-off로 유지합니다.
3. CLI에서 URL과 타임스탬프를 사람이 확인하고 `--allow-network`를 붙입니다.
4. 엄격한 egress 격리가 필요하면 OS/container/firewall 경계 안에서 실행합니다.
5. `keep_source=false`를 기본으로 사용하고, 보존할 때는 pack과 분리된 민감 미디어로 취급합니다.
6. pack 검증 후 manifest locator가 원 URL을 노출하지 않는지 확인합니다.

URL allowlist와 초기 DNS 검사는 위험 감소 장치이지 완전한 전송 sandbox가 아닙니다. `yt-dlp`가 공급자 API와 CDN endpoint에 접속할 수 있습니다.

### 레시피 D: 실패 후 재시도

1. 오류 envelope의 `code`를 먼저 기록합니다.
2. 기존 output을 지우거나 덮어쓰지 않습니다.
3. `.staging`·quarantine·retained source가 남았으면 작업로그에 이름과 상태를 기록하고 사람이 검사합니다.
4. 원인을 고친 뒤 `-attempt-002`처럼 새로운 output 경로를 사용합니다.
5. 성공 pack만 별도로 검증하고 handoff를 만듭니다.

## 보안·개인정보 세부사항

- `source_locator`에 실제 URL, 경로, 사용자명, 고객명, cookie, token, secret을 넣지 마십시오.
- 도구는 공개 오류 메시지에서 입력 경로·URL·secret-shaped 값을 정리하지만, 운영자는 애초에 민감값을 manifest 메타데이터에 넣지 않아야 합니다.
- subprocess는 shell을 열지 않고 argument array로 실행합니다.
- URL 작업은 사용자 `yt-dlp` 설정, plugin, remote component, generic extractor, 브라우저 cookie, playlist, thumbnail, subtitle 다운로드를 끕니다.
- 다운로드 자식에는 파일당 2 GiB hard limit가 적용되고, 완료 디렉터리 총 바이트도 검사합니다.
- PNG 한 파일은 최대 256 MiB, manifest는 최대 1 MiB, v1 선언 파일 총합은 최대 1 GiB입니다.
- 검증은 선언되지 않은 추가 파일, symlink, 특수 파일, 상대경로 탈출, 중복 JSON key, non-canonical JSON, 파일 교체를 거부합니다.
- 현재 증거 작업은 POSIX directory descriptor와 no-clobber rename을 전제로 하므로 Windows는 지원하지 않습니다.
- 공개 CLI/MCP는 transcript를 획득·import·작성하지 않습니다. verifier가 별도 구성된 hash-declared transcript 레코드를 이해하는 것과 transcript 생산 기능은 다른 문제입니다.

## 트러블슈팅

### Codex에 도구가 보이지 않음

```bash
codex mcp get video-evidence
codex mcp list
test -x /absolute/path/to/video-evidence-mcp
/absolute/path/to/video-evidence-mcp </dev/null
```

마지막 명령은 stdio EOF로 종료될 수 있으며, 목적은 executable·SDK import 경계를 확인하는 것입니다. 기존 작업이 MCP 목록을 캐시했다면 새 작업에서 다시 확인합니다.

### `DEPENDENCY_MISSING`

```bash
video-evidence doctor --json
python -m pip show mcp video-evidence-kit
command -v ffmpeg
command -v yt-dlp
```

`import_frames`, `verify`, `generate_handoff`만 쓸 때 `ffmpeg`와 `yt-dlp`가 없어도 됩니다.

### `INVALID_INPUT`

- 모든 path를 절대경로로 바꿉니다.
- `~`를 제거합니다.
- timestamps를 오름차순 정수 밀리초로 정렬합니다.
- JSON object의 추가 키를 제거합니다.
- `pack_id`와 `source_locator` 문법을 다시 확인합니다.
- `created_at`에 timezone을 포함합니다.

### `OUTPUT_EXISTS`

이 오류는 정상적인 no-clobber 보호입니다. 기존 pack을 검증한 뒤 새 output ID를 사용하십시오. 자동으로 삭제하거나 덮어쓰지 마십시오.

### `NETWORK_DISABLED`

기본 안전 상태입니다. URL이 꼭 필요한지 먼저 확인하고, 기존 PNG나 로컬 영상 경로가 있으면 그것을 사용합니다. 승인 작업이면 CLI `--allow-network`를 권장합니다.

### `VERIFICATION_FAILED`

팩을 분석자에게 넘기지 마십시오. manifest와 frames tree를 변경하지 말고 실패 상태를 별도 보존한 뒤, 원본 입력에서 새 pack을 만듭니다.

## 업그레이드·롤백·제거

### 업그레이드

```bash
git fetch origin
git switch main
git pull --ff-only
"$HOME/.local/share/video-evidence-kit/venv/bin/python" \
  -m pip install --upgrade '.[mcp]'
video-evidence doctor --json
codex mcp get video-evidence
```

업그레이드 뒤에는 [walkthrough](../examples/mcp_stdio_walkthrough.py), 전체 테스트, MCP tool-list smoke를 실행하고 도구 이름·스키마 변화가 없는지 확인합니다.

### 롤백

1. 작업로그에 마지막 정상 commit SHA와 설치 경로를 남깁니다.
2. 저장소를 그 commit의 별도 worktree 또는 깨끗한 checkout으로 준비합니다.
3. 새 venv에 해당 commit을 설치합니다.
4. walkthrough와 검증을 통과한 뒤 MCP 등록 command를 새 절대경로로 교체합니다.
5. 기존 venv는 검증이 끝날 때까지 삭제하지 않습니다.

### 제거

```bash
codex mcp remove video-evidence
```

그 다음에만 설치 venv·symlink를 사람이 확인해 제거합니다. Evidence Pack과 handoff는 Python 설치와 별개이므로 보존 정책에 따라 따로 관리합니다.

## 운영 체크리스트

### 실행 전

- [ ] 미디어 처리 권한 확인
- [ ] 입력 종류를 기존 PNG → 로컬 영상 → URL 순으로 최소화
- [ ] `doctor` 영수증 확인
- [ ] network-off 등록 확인
- [ ] 절대경로와 새 output ID 확정
- [ ] 타임스탬프 순서와 샘플링 범위 검토

### 실행 후

- [ ] MCP `ok=true`, `isError=false` 확인
- [ ] 별도 `verify` 성공 확인
- [ ] `frame_count`, `manifest_sha256` 기록
- [ ] handoff가 pack 밖에 생성됐는지 확인
- [ ] 분석자가 제공 프레임만 보고 frame ID를 인용했는지 확인
- [ ] 실제 미디어·프레임·pack·handoff가 Git에 들어가지 않았는지 확인
- [ ] URL 작업이었다면 retained source와 임시 파일 정책 확인

## 관련 파일

- [한국어 README](../README.ko.md)
- [영문 README](../README.md)
- [범용 MCP 설정 예시](mcp-config.example.json)
- [실행 가능한 MCP walkthrough](../examples/mcp_stdio_walkthrough.py)
- [실제 입력용 MCP operator client](../examples/mcp_operator_client.py)
- [walkthrough 설명](../examples/README.ko.md)
- [Codex Skill](../skills/video-evidence/SKILL.md)
- [Evidence Pack v1 Schema](schemas/manifest-v1.schema.json)
