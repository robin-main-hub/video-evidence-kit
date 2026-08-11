# Video Evidence Kit

Video Evidence Kit은 시간정보가 붙은 PNG 프레임, 로컬 영상, 또는 명시적으로 허가한 영상 URL을 **봉인된(provider-neutral) Evidence Pack**으로 바꾸는 도구입니다. 정본은 Python 코어와 `video-evidence` CLI입니다. Codex Skill은 안전한 사용 절차를 안내하고, 선택형 MCP v2 stdio 어댑터는 같은 코어 기능을 다른 클라이언트에 노출합니다.

> 여기서 “불변”은 논리적 불변성을 뜻합니다. manifest가 모든 증거 파일의 상대경로·바이트 수·PNG 크기·SHA-256을 고정하고, 도구는 기존 출력에 덮어쓰지 않으며, 변경된 팩은 검증에서 실패합니다. 운영체제의 immutable bit를 설정한다는 뜻은 아닙니다.

[English](README.md)

## 바로가기

- [MCP 설치·Codex 등록·6개 도구 계약·장애 대응 운영 매뉴얼](docs/MCP-OPERATIONS.ko.md)
- [실제로 stdio 서버를 실행하는 재현 walkthrough](examples/README.ko.md)
- [범용 MCP 클라이언트 설정 예시](docs/mcp-config.example.json)
- [Codex Skill](skills/video-evidence/SKILL.md)
- [Evidence Pack v1 JSON Schema](docs/schemas/manifest-v1.schema.json)

## 왜 이 구조인가

영상 접근 능력은 에이전트·세션·플랫폼마다 다릅니다. 반면 검증 가능한 증거 형식은 특정 AI에 종속될 이유가 없습니다. 따라서 아래 책임을 분리합니다.

```mermaid
flowchart LR
    A["기존 PNG 프레임"] --> D["Python 코어 + CLI 정본"]
    B["로컬 영상"] --> D
    C["허가된 URL<br/>명시적 네트워크 승인"] --> D
    D --> E["봉인 Evidence Pack<br/>manifest.json + frames/*.png"]
    E --> F["결정적 검증기"]
    F --> G["manifest에 고정된 handoff"]
    G --> H["어떤 분석 에이전트든 사용"]
    I["Codex Skill"] -. 절차 안내 .-> D
    J["선택형 MCP v2"] -. 동일 코어 호출 .-> D
```

- 획득: 프레임 또는 영상을 준비합니다.
- 봉인: 프레임과 출처 메타데이터를 새 팩으로 원자적으로 발행합니다.
- 검증: manifest와 실제 파일을 독립적으로 다시 계산합니다.
- 전달: 무결성 핀과 분석 규칙이 들어간 handoff를 만듭니다.
- 해석: 분석 에이전트는 제공된 프레임만 보고 `observed`·`inferred`·`unknown`으로 답합니다.

MCP와 Skill은 어댑터일 뿐입니다. 데이터 정본과 보안 규칙은 Python 코어·CLI·manifest 계약에 있습니다.

## 설치

Python 3.11 이상이 필요합니다. Evidence Pack 생성·검증은 실패-폐쇄 파일시스템 경계를 위해 POSIX directory descriptor, `pread`, atomic no-clobber rename을 사용하므로 현재 macOS와 Linux를 대상으로 합니다. 0.1 버전에서 Windows는 증거 작업 지원 플랫폼이 아닙니다.

### 기본 CLI

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
video-evidence doctor
```

### 개발 및 테스트

```bash
python -m pip install -e '.[dev,mcp]'
pytest -q
python -m build
```

### 선택형 MCP 서버

```bash
python -m pip install '.[mcp]'
video-evidence-mcp
```

로컬 영상 프레임 추출에는 외부 실행 파일 `ffmpeg`가 필요합니다. URL 획득에는 `yt-dlp`도 필요합니다. 두 도구는 Python 패키지 의존성이 아니며, 다음 명령으로 설치 상태와 버전을 확인합니다.

```bash
video-evidence doctor --json
```

`doctor`는 다운로드나 네트워크 호출을 하지 않습니다.

## CLI 사용법

모든 타임스탬프는 0 이상이고 중복 없이 엄격히 증가해야 합니다. 정수 밀리초 또는 `HH:MM:SS.mmm` 형식을 사용할 수 있습니다. 각 하위 명령 끝에 `--json`을 붙이면 자동화에 적합한 정렬된 단일 JSON 결과를 받습니다.

### 1. 이미 있는 PNG 프레임 봉인

영상 접근이 가능한 도구나 사람이 프레임을 이미 추출했다면 `import-frames`가 가장 단순하고 감사하기 쉬운 경로입니다.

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

핵심 옵션:

- `--output`: 아직 존재하지 않는 최종 팩 디렉터리입니다.
- `--pack-id`: 영문자·숫자로 시작하고 영문자·숫자·점·밑줄·하이픈만 쓰는 안전한 ID입니다.
- `--source-locator`: 출처를 구분할 opaque ID입니다. 허용 형식은 소문자 bare token, `<namespace>:<token>`, `<namespace>:sha256:<소문자 16진수 8~64자>`입니다. 예: `fixture:forward-green-001`, `source:sha256:3a25b5f0`. token은 소문자·숫자·점·밑줄·하이픈, namespace는 소문자·숫자·하이픈만 씁니다. 경로/URL 문법, `..`, 퍼센트 인코딩, query/fragment, userinfo, URL scheme namespace, secret 표지 성분은 거부됩니다.
- `--frame TIMESTAMP=PATH`: PNG 한 장과 타임스탬프를 묶습니다. 입력 순서가 manifest의 정본 순서가 됩니다.
- `--tool NAME=VERSION`: 상류 추출 도구와 버전을 추가합니다. `video-evidence` 자체 버전은 코어가 자동 기록합니다.
- `--created-at`: 재현 가능한 봉인이 필요할 때 timezone이 포함된 RFC3339 시각을 명시합니다.
- `--interval-start`, `--interval-end`: 요청 구간이 프레임 처음·끝과 다를 때 따로 기록합니다.

입력 PNG 바이트는 그대로 복사됩니다. 목적지 파일명은 밀리초를 12자리로 고정한 `F001-000000010000.png`처럼 결정적으로 만들어집니다.

### 2. 로컬 영상에서 추출

```bash
video-evidence pack-local \
  --video ./incoming/source.mp4 \
  --output ./evidence-packs/local-001 \
  --timestamp 10000 \
  --timestamp 20000 \
  --json
```

이 경로는 네트워크를 사용하지 않습니다. `ffmpeg`로 정확한 요청 시점의 PNG를 만들고 같은 import/seal 코어를 호출합니다. manifest에는 로컬 파일 경로 대신 `local:sha256:...` 형태의 digest 기반 locator만 들어갑니다.

### 3. URL에서 획득

CLI는 `--allow-network`가 없으면 URL 획득을 거부합니다.

```bash
video-evidence pack-url \
  --url 'https://www.youtube.com/watch?v=VIDEO_ID' \
  --output ./evidence-packs/url-001 \
  --timestamp 10000 \
  --timestamp 20000 \
  --allow-network \
  --json
```

URL 획득 경계:

- 정규화된 단일 HTTP(S) URL만 받습니다.
- 허용 대상은 코드에 고정된 YouTube·YouTube No-Cookie·Vimeo 계열 공개 호스트뿐입니다. 환경변수나 호출자가 호스트를 추가할 수 없습니다.
- 초기 호스트의 현재 DNS 결과가 공인(global) 주소인지 확인하며 사설·loopback·link-local 대상으로의 접근을 거부합니다.
- 이 DNS 확인은 사전 위험 감소 장치이지 전송 계층 SSRF sandbox가 아닙니다. 이후 DNS를 고정하거나 `yt-dlp`의 모든 redirect·요청을 검사하지 않습니다.
- `yt-dlp`는 공급자 API와 미디어/CDN endpoint에 접속할 수 있습니다. 실제 egress 경계는 운영체제·container·firewall·proxy 정책이며, 엄격한 격리가 필요하면 그 네트워크 경계 안에서 실행해야 합니다.
- `yt-dlp` 사용자 설정을 무시하고 plugin·remote component·generic extractor를 끄며, 브라우저 쿠키를 읽지 않고 playlist, 부가 메타데이터, thumbnail, subtitle 다운로드를 끕니다.
- 다운로드 자식 프로세스에는 파일당 2 GiB OS hard limit를 적용하고, 종료 뒤 private 다운로드 디렉터리의 총 바이트를 별도로 확인한 다음에만 `ffmpeg`로 넘깁니다. `Content-Length`가 없는 stream도 같은 검사를 받습니다. 초과 시 경로를 노출하지 않는 `ACQUISITION_FAILED`로 실패하고 임시 파일을 정리합니다.
- 다운로드 소스는 private 임시 디렉터리에 두고 정상 봉인 뒤 삭제합니다.
- manifest에는 원본 URL 대신 URL과 미디어 digest에서 파생된 `url:sha256:...` locator를 기록합니다.

`--keep-source`를 의도적으로 지정하면 `url-001.source.mp4` 같은 sibling 파일을 보존합니다. 이 파일은 Evidence Pack의 일부가 아니며 Git에 올리면 안 됩니다.

### 4. 검증

```bash
video-evidence verify ./evidence-packs/review-001 --json
```

검증 성공 결과에는 프레임 수와 검증기가 직접 계산한 `manifest_sha256`이 들어갑니다. 검증기는 다음을 제한된 작업량 안에서 실패-폐쇄 방식으로 확인합니다.

- canonical JSON, 중복 키, 정확한 top-level/nested key 집합
- 허용된 전체 디렉터리 트리와 선언되지 않은 추가 파일
- 상대경로 탈출, 절대경로, symlink, 특수 파일
- 순차적인 `F001` ID와 엄격히 증가하는 밀리초·canonical timecode
- PNG 구조, width/height, 바이트 수, SHA-256
- manifest/프레임을 읽는 도중 발생한 교체·변경
- 최대 프레임 수, manifest 크기, 트리 깊이·엔트리 수, 선언 바이트 예산

하나라도 불일치하면 성공으로 간주하지 않습니다.

### 5. 분석 handoff 생성

```bash
video-evidence handoff ./evidence-packs/review-001 \
  --output ./handoffs/review-001.md \
  --agent-name 'visual-review-agent' \
  --json
```

handoff는 팩을 전후 두 번 검증하고, 팩 바깥의 새 파일로만 발행하며, 기존 파일을 덮어쓰지 않습니다. 생성 파일에는 다음이 들어갑니다.

- opaque `pack://<pack_id>` locator
- manifest 바이트 수와 SHA-256 핀
- 모든 프레임의 정본 순서·ID·시각·상대파일·바이트·해시
- 픽셀이나 파일 안의 문구를 명령으로 취급하지 않는 신뢰 경계
- 네트워크·검색·이전 대화·gold answer 사용 금지
- `observed`, `inferred`, `unknown` 분리와 frame citation 강제
- 읽기·해시·전체 프레임 점검 실패 시 `BLOCKED`로 끝내는 JSON 응답 계약

운영자가 실제 팩 경로를 에이전트 실행환경에 별도로 연결해야 합니다. 분석 에이전트는 “원본 영상을 봤다”고 말하면 안 되고, “제공된 Evidence Pack 프레임을 검사했다”고만 기술해야 합니다.

## Evidence Pack v1 계약

외부 JSON Schema는 [`docs/schemas/manifest-v1.schema.json`](docs/schemas/manifest-v1.schema.json)에 있습니다. 실제 정본은 이 스키마와 더 엄격한 Python runtime 검증을 함께 적용한 결과입니다.

현재 명령이 만드는 일반적인 팩:

```text
<pack>/
├── manifest.json
└── frames/
    ├── F001-000000010000.png
    └── F002-000000020000.png
```

manifest의 정확한 top-level 필드:

| 필드 | 의미 |
|---|---|
| `schema_version` | `video-evidence-pack-v1` |
| `pack_id` | 안전한 팩 식별자 |
| `created_at` | UTC RFC3339 생성 시각 |
| `source` | `type`, opaque `locator`, `acquisition_method`, `tools` |
| `requested_interval` | `{start_ms, end_ms}` 또는 `null` |
| `frames` | 정렬된 프레임 ID·시간·파일·크기·바이트·SHA-256 |
| `transcript` | 현재 공개 import/acquisition 명령에서는 `null`; 검증기는 별도 hash가 있는 transcript 레코드를 예약 지원 |
| `verification` | `VERIFIED`와 verifier 버전 |

manifest는 UTF-8, key 정렬, 2칸 들여쓰기, 마지막 newline이 있는 canonical JSON입니다. frame 경로는 `frames/`의 직접 자식만 허용합니다. transcript가 선언되면 `transcript/`의 직접 자식 하나로 분리되며 프레임 인용과 섞지 않습니다. handoff 파일은 팩 안이 아니라 외부에 생성합니다.

## Codex Skill

저장소의 `skills/video-evidence/`에는 `video-evidence` Codex Skill이 들어 있습니다. Skill은 다음 순서를 안내합니다.

1. `doctor`로 필요한 로컬 도구를 확인합니다.
2. 기존 프레임, 로컬 영상, URL 중 가장 좁은 획득 경로를 선택합니다.
3. CLI가 팩을 봉인한 뒤 `verify`로 다시 검사합니다.
4. `handoff`를 만들어 분석 에이전트에 전달합니다.
5. 영상·프레임·팩·retained source를 Git 밖에 둡니다.

Skill은 새 구현이나 별도 정본이 아닙니다. 같은 CLI를 올바르게 호출하도록 돕는 운영 지침입니다.

개인 Codex Skill로 설치하려면 기존 설치를 덮어쓰지 않는지 먼저 확인한 뒤 복사하십시오.

```bash
test ! -e ~/.codex/skills/video-evidence
mkdir -p ~/.codex/skills
cp -R skills/video-evidence ~/.codex/skills/video-evidence
```

새 Codex 작업에서 `$video-evidence`로 호출합니다.

## 선택형 MCP v2 어댑터

`mcp` extra를 설치하고, 저장소에 포함된 [정확한 stdio 설정 예시](docs/mcp-config.example.json)를 사용하십시오. Codex CLI 등록 명령, 각 도구의 완전한 JSON 인자·응답, 실전 운영 레시피, 업그레이드·롤백·해제 절차는 [MCP 운영 매뉴얼](docs/MCP-OPERATIONS.ko.md)에 있습니다. 합성 재현은 [walkthrough](examples/mcp_stdio_walkthrough.py), 실제 PNG·로컬 영상·허가된 URL 입력은 [operator client](examples/mcp_operator_client.py)로 실행할 수 있습니다.

노출 도구는 정확히 여섯 개입니다.

- `video_evidence_doctor`
- `video_evidence_pack_local`
- `video_evidence_import_frames`
- `video_evidence_verify`
- `video_evidence_generate_handoff`
- `video_evidence_pack_url`

MCP는 공식 Python SDK v2 API를 사용하고 CLI와 같은 코어 함수를 호출합니다. URL 도구에는 CLI의 `--allow-network` 인자가 없으므로 서버 프로세스 환경변수가 정확히 아래 값일 때만 실행됩니다.

```text
VIDEO_EVIDENCE_ALLOW_NETWORK=1
```

예시 설정은 안전하게 `0`으로 되어 있습니다. 승인된 획득 작업 동안만 `1`로 바꾸고, 끝나면 다시 `0`으로 되돌리십시오. 다른 문자열, 변수 미설정, `true` 등은 허용으로 처리하지 않습니다. 이 환경변수는 MCP 경계에만 적용되며 CLI 호출을 몰래 승인하지 않습니다. CLI에는 여전히 `--allow-network`가 필요합니다.

MCP의 모든 도구 스키마는 추가 인자를 닫고, 경로·텍스트·배열 수를 제한하며, 실패를 구조화된 `isError=true` 결과로 반환합니다. MCP는 편의 어댑터이며 상시 실행되는 원격 서비스나 인증 계층이 아닙니다.

## Antigravity·Gemini·Codex·Grok과 함께 쓰는 법

이름이 아니라 역할로 연결하면 특정 제공자에 묶이지 않습니다.

| 역할 | 가능한 담당 | 경계 |
|---|---|---|
| 상류 프레임 생산자 | Antigravity, Gemini, 로컬 추출기, 사람 | 해당 환경이 실제로 허가된 영상 접근과 PNG 출력 능력을 제공할 때만 사용 |
| 봉인·검증 운영자 | Codex Skill + CLI, 사람, MCP 클라이언트 | 코어가 프레임 바이트와 manifest 정합성을 검증 |
| 시각 분석자 | 파일을 읽을 수 있는 Codex/Gemini/기타 에이전트 | 제공 프레임만 분석하고 frame ID를 인용 |
| 별도 맥락 조사자 | Grok 또는 웹·소셜 조사 에이전트 | X/웹 후기는 시각 Evidence Pack과 혼합하지 않고 별도 출처로 관리 |

이 저장소는 Antigravity, Gemini, Codex, Grok 어느 쪽의 독점적 영상 접근 권한도 제공하거나 주장하지 않습니다. 실제 접근 가능 여부는 해당 세션·계정·도구가 결정합니다. 상류 도구가 만든 PNG는 `import-frames`로 받아 동일한 봉인·검증 계약을 적용할 수 있습니다.

또한 이 도구가 증명하는 것은 팩 내부 정합성입니다. 다음은 자동 증명하지 못합니다.

- 상류 제공자가 정말 주장한 원본에서 프레임을 만들었는지
- 입력 타임스탬프가 원본 영상과 정확히 일치하는지
- 프레임 샘플링이 장면 전체를 충분히 대표하는지
- 분석 에이전트의 의미 해석이 옳은지

이 항목들은 획득 영수증, 운영자 검토, 더 촘촘한 샘플링, 독립 감사로 보완해야 합니다.

## 보안·개인정보·실패-폐쇄 원칙

- 기본 상태에서는 네트워크가 꺼져 있습니다.
- CLI URL 작업은 `--allow-network`, MCP URL 작업은 정확한 `VIDEO_EVIDENCE_ALLOW_NETWORK=1`이 필요합니다.
- URL 입력은 코드에 고정된 YouTube·YouTube No-Cookie·Vimeo 계열로 제한되며 custom host와 generic `yt-dlp` extractor는 허용하지 않습니다.
- 초기 DNS 검사는 전송 sandbox가 아닙니다. `yt-dlp`가 공급자·CDN endpoint에 접속할 수 있으므로 실제 egress 통제는 OS/container/network 정책이 담당합니다.
- URL 다운로드에는 파일당 2 GiB 자식 프로세스 제한과 완료 출력 총 바이트 검사를 함께 적용합니다.
- 로컬/URL 획득은 원본 경로나 URL 대신 digest 기반 locator를 기록합니다.
- 수동 import의 `--source-locator`도 제한된 opaque 문법만 허용하며 경로·URL·query/fragment·userinfo·secret 표지 성분을 거부합니다.
- subprocess는 argument array, timeout, 제한된 stdout/stderr를 사용하고 shell을 열지 않습니다.
- 최종 출력, sibling staging, quarantine, handoff, retained source가 이미 있으면 덮어쓰지 않고 실패합니다.
- staging은 자체검증을 통과한 뒤에만 원자적으로 승격합니다. 안전한 경우 실패 staging을 감사용 이름으로 보존합니다.
- manifest 상대경로 탈출, symlink, 추가 파일, 파일 교체 race를 거부합니다.
- CLI/MCP 오류는 안정된 코드로 분류하고 사용자 경로·URL·민감 입력이 메시지에 되비치지 않도록 정리합니다.
- 실제 영상, 오디오, 프레임, 자막, retained source, 완성된 Evidence Pack은 Git에 넣지 않습니다.
- 저장소에는 코드·스키마·문서·합성 테스트 데이터만 둡니다.

처리 권한이 있는 미디어만 사용하고, 신뢰 경계를 넘어 공유하기 전에 manifest와 handoff를 검토하십시오.

## 오류 코드

CLI는 성공 시 `0`, 실패 시 아래 안정된 분류를 사용합니다.

| 코드 | exit | 의미 |
|---|---:|---|
| `INTERNAL_ERROR` | 1 | 분류되지 않은 내부 오류 |
| `INVALID_INPUT` | 2 | CLI 인자·값 형식 오류 |
| `OUTPUT_EXISTS` | 3 | 덮어쓰지 않는 출력 충돌 |
| `DEPENDENCY_MISSING` | 4 | 필요한 실행 파일 또는 MCP SDK 없음 |
| `NETWORK_DISABLED` | 5 | URL 네트워크 승인 없음 |
| `ACQUISITION_FAILED` | 6 | 획득·추출·안전경계 실패 |
| `VERIFICATION_FAILED` | 7 | pack 또는 handoff 무결성 검증 실패 |

JSON 모드 오류는 단일 객체의 `error.code`와 정리된 `error.message`로 반환됩니다.

## 재현성과 감사

`import-frames` 결과를 바이트 단위로 재현하려면 다음 입력을 동일하게 고정하십시오.

- 같은 순서의 PNG 바이트
- 같은 타임스탬프
- 같은 `pack_id`와 opaque `source_locator`
- 같은 tool-version 메타데이터와 requested interval
- 같은 명시적 `--created-at`

그러면 복사된 프레임과 canonical manifest가 안정적으로 같아집니다. `pack-local`과 `pack-url`은 실행 시점 UTC 시각과 당시 외부 도구 버전을 기록하므로 서로 다른 실행은 의도적으로 서로 다른 영수증입니다.

권장 감사 순서:

```bash
video-evidence verify ./evidence-packs/review-001 --json > verify-receipt.json
shasum -a 256 ./handoffs/review-001.md
pytest -q
python -m build
```

테스트는 합성 PNG와 fake 외부 미디어 subprocess runner를 사용합니다. MCP acceptance test는 실제 로컬 stdio 자식 서버를 실행하지만 외부 네트워크 획득은 하지 않으며, 실제 영상·다운로드 프레임·자막·쿠키·토큰·비공개 조사자료 없이 실행할 수 있습니다.

## 현재 범위

0.1 버전은 PNG Evidence Pack 봉인, 로컬 영상의 지정 시점 추출, 외부 `yt-dlp`/`ffmpeg`를 통한 허가된 URL 획득, pack 검증, 결정적 분석 handoff를 제공합니다. 검증기와 handoff 생성기는 별도로 구성되어 hash가 선언된 transcript 포함 v1 pack을 읽을 수 있지만, 공개 CLI/MCP 명령은 transcript를 획득·가져오기·작성하지 않습니다. 영상 플레이어, 자동 의미 판정기, 웹 UI, hosted storage, 인증 서비스, 원격 상시 MCP 서버는 제공하지 않습니다.

[MIT License](LICENSE)
