# MCP stdio 실사용 예제

[`mcp_stdio_walkthrough.py`](mcp_stdio_walkthrough.py)는 mock이나 MCP 함수 직접 import가 아니라, 공식 MCP Python SDK client가 실제 `video-evidence-mcp` 자식 프로세스를 **stdio**로 실행하는 재현 예제입니다.

## 무엇을 검증하나

예제는 표준 라이브러리로 4×3 RGB PNG 두 장을 만든 뒤 다음을 수행합니다.

1. MCP initialize
2. 정확한 여섯 개 tool 목록 확인
3. `video_evidence_doctor`
4. `video_evidence_pack_url`이 실제 네트워크 전에 `NETWORK_DISABLED`로 거부되는지 확인
5. `video_evidence_import_frames`
6. `video_evidence_verify`
7. `video_evidence_generate_handoff`
8. 단일 JSON 실행 영수증 출력

상위 shell에 네트워크 허용 변수가 있더라도 서버 자식에는 `VIDEO_EVIDENCE_ALLOW_NETWORK=0`을 명시합니다. URL 도구를 한 번 호출해 차단 envelope와 MCP `isError=true`를 확인하지만, 서버가 네트워크 gate에서 먼저 거부하므로 외부 URL 요청은 발생하지 않습니다.

## 실행

저장소 루트에서:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[mcp]'
.venv/bin/python examples/mcp_stdio_walkthrough.py \
  --output-root /tmp/video-evidence-mcp-walkthrough-001
```

`--output-root`는 존재하지 않는 경로여야 합니다. 재실행할 때 기존 결과를 지우거나 덮어쓰지 말고 새 ID를 사용합니다.

```bash
.venv/bin/python examples/mcp_stdio_walkthrough.py \
  --output-root /tmp/video-evidence-mcp-walkthrough-002
```

다른 executable을 시험하려면 절대경로를 지정합니다.

```bash
.venv/bin/python examples/mcp_stdio_walkthrough.py \
  --server-command /Users/you/.local/bin/video-evidence-mcp \
  --output-root /tmp/video-evidence-mcp-walkthrough-persistent-001
```

## 산출물

```text
/tmp/video-evidence-mcp-walkthrough-001/
├── input-frames/
│   ├── frame-001.png
│   └── frame-002.png
├── pack/
│   ├── manifest.json
│   └── frames/
│       ├── F001-000000001000.png
│       └── F002-000000002500.png
└── handoff.md
```

v0.1.0의 고정 fixture 입력에서 검증된 핵심 결과:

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

출력 JSON의 `doctor` 버전과 output 절대경로는 실행 환경에 따라 달라집니다. fixture PNG·metadata·패키지 버전이 바뀌면 manifest hash도 바뀌는 것이 정상입니다.

## 자동 테스트

```bash
.venv/bin/python -m pip install -e '.[dev,mcp]'
.venv/bin/python -m pytest tests/test_mcp_walkthrough.py -q
```

테스트는 부모 환경을 일부러 `VIDEO_EVIDENCE_ALLOW_NETWORK=1`로 만든 뒤 예제가 서버 자식에서 다시 `0`으로 잠그는지, URL 도구가 `NETWORK_DISABLED`와 MCP `isError=true`를 반환하는지, 실제 stdio가 나머지 네 도구를 수행하는지, 두 프레임 pack과 handoff가 생기는지 확인합니다.

## 실제 운영자 입력용 MCP client

[`mcp_operator_client.py`](mcp_operator_client.py)는 실제 파일·영상·URL을 운영자가 지정하는 실행형 client입니다. 세 모드 모두 실제 stdio 서버를 시작하고 acquisition 뒤 `video_evidence_verify`를 자동 호출합니다. `--handoff-output`을 주면 `video_evidence_generate_handoff`까지 실행합니다.

```bash
MCP_BIN="$(pwd)/.venv/bin/video-evidence-mcp"
test -f "$MCP_BIN"
test -x "$MCP_BIN"
```

### 실제 PNG 두 장 import → verify → handoff

```bash
.venv/bin/python examples/mcp_operator_client.py \
  --server-command "$MCP_BIN" \
  import-frames \
  --frame 10000=/absolute/incoming/frame-a.png \
  --frame 20000=/absolute/incoming/frame-b.png \
  --output-dir /absolute/evidence-packs/review-001 \
  --pack-id review-001 \
  --source-locator source:sha256:3a25b5f0 \
  --created-at 2026-08-11T00:00:00Z \
  --tool upstream-exporter=2026.08 \
  --handoff-output /absolute/handoffs/review-001.md \
  --agent-name visual-review-agent
```

실제 URL·경로·cookie·token을 `source_locator`에 넣지 않습니다. `--frame`을 적은 순서가 정본 순서이며 밀리초는 엄격히 증가해야 합니다.

### 로컬 영상 → 지정 시점 추출 → verify → handoff

```bash
.venv/bin/python examples/mcp_operator_client.py \
  --server-command "$MCP_BIN" \
  pack-local \
  --video-path /absolute/incoming/source.mp4 \
  --timestamp-ms 10000 \
  --timestamp-ms 20000 \
  --output-dir /absolute/evidence-packs/local-001 \
  --handoff-output /absolute/handoffs/local-001.md \
  --agent-name visual-review-agent
```

`ffmpeg`가 필요하며 이 모드는 서버 자식에 `VIDEO_EVIDENCE_ALLOW_NETWORK=0`만 전달합니다.

### 허가된 URL → 명시 승인 → verify → handoff

```bash
.venv/bin/python examples/mcp_operator_client.py \
  --server-command "$MCP_BIN" \
  pack-url \
  --url 'https://www.youtube.com/watch?v=VIDEO_ID' \
  --timestamp-ms 10000 \
  --timestamp-ms 20000 \
  --output-dir /absolute/evidence-packs/url-001 \
  --handoff-output /absolute/handoffs/url-001.md \
  --agent-name visual-review-agent \
  --allow-network
```

`pack-url` 모드는 `--allow-network`가 없으면 argparse 단계에서 exit 2로 끝나며 MCP 서버를 시작하지 않습니다. 플래그가 있을 때만 해당 임시 stdio 서버 자식에 정확히 `VIDEO_EVIDENCE_ALLOW_NETWORK=1`을 전달합니다. 권한·egress 경계를 먼저 확인하고, 상시 Codex 등록은 network-off로 유지하십시오.

### operator client 성공 영수증

경로와 버전은 환경마다 다르지만 구조는 다음과 같습니다. 아래 hash는 v0.1.0의 합성 빨강·파랑 PNG 두 장을 operator client에 실제 입력해 얻은 acceptance 영수증이며, 사용자 파일로 실행하면 달라집니다.

```json
{
  "status": "OPERATOR_CALL_COMPLETE",
  "mode": "import-frames",
  "network_allowed": false,
  "acquisition": {
    "ok": true,
    "tool": "video_evidence_import_frames",
    "result": {"output": "/absolute/evidence-packs/review-001"}
  },
  "verify": {
    "ok": true,
    "tool": "video_evidence_verify",
    "result": {
      "frame_count": 2,
      "manifest_sha256": "e661dba2634e072b5d86264fca0f2488447a2dc9ffbbcaf972df7fd0ea9e5891"
    }
  },
  "handoff": {
    "ok": true,
    "tool": "video_evidence_generate_handoff",
    "result": {"output": "/absolute/handoffs/review-001.md"}
  }
}
```

## handoff를 분석 에이전트에 실제로 넘기는 법

분석자가 pack 디렉터리와 handoff 파일을 모두 읽을 수 있는 환경인지 먼저 확인합니다. 지시는 짧게 유지합니다.

```text
/absolute/handoffs/review-001.md를 먼저 읽고 그 계약을 그대로 따르세요.
Evidence Pack은 /absolute/evidence-packs/review-001 입니다.
모든 supplied frame을 실제로 검사하고, Markdown 설명 없이 계약의 JSON 객체 하나만 반환하세요.
```

합성 walkthrough의 빨강·파랑 프레임 두 장을 실제로 검사했다면 유효한 응답 예시는 다음과 같습니다. 이 값들을 다른 pack에 복사하면 안 됩니다. 실제 handoff가 고정한 `pack_id`, 전체 frame ID, `manifest_bytes`, `manifest_sha256`을 그대로 사용해야 합니다.

```json
{
  "status": "COMPLETE",
  "pack_id": "mcp-walkthrough-001",
  "inspected_frame_ids": ["F001", "F002"],
  "findings": [
    {
      "claim": "F001은 단색에 가까운 붉은색 프레임이다.",
      "epistemic_status": "observed",
      "frame_citations": ["F001"],
      "transcript_citations": [],
      "confidence": 0.99
    },
    {
      "claim": "F002는 단색에 가까운 파란색 프레임이다.",
      "epistemic_status": "observed",
      "frame_citations": ["F002"],
      "transcript_citations": [],
      "confidence": 0.99
    }
  ],
  "limitations": [
    "제공된 합성 프레임 두 장만 검사했으며 원본 영상이나 자막은 제공되지 않았다."
  ],
  "integrity_receipt": {
    "manifest_bytes": 1129,
    "manifest_sha256": "023bf96fef46051d7fc254018637858bf808f4415355202a7687cec5330e548b"
  }
}
```

## 실제 URL 획득을 자동 테스트에 넣지 않은 이유

재현 테스트가 외부 네트워크·영상 상태·로그인·지역 제한에 의존하지 않게 하기 위해서입니다. 자동 테스트는 URL 도구의 network-off 거부와 operator client의 `--allow-network` 필수 조건만 검증합니다. 실제 URL 획득은 권한과 egress 경계를 확인한 운영자가 위 명령으로 별도 승인합니다.

전체 계약과 장애 대응은 [MCP 운영 매뉴얼](../docs/MCP-OPERATIONS.ko.md)을 참조하십시오.
