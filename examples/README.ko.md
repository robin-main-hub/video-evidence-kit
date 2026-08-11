# MCP stdio 실사용 예제

[`mcp_stdio_walkthrough.py`](mcp_stdio_walkthrough.py)는 mock이나 MCP 함수 직접 import가 아니라, 공식 MCP Python SDK client가 실제 `video-evidence-mcp` 자식 프로세스를 **stdio**로 실행하는 재현 예제입니다.

## 무엇을 검증하나

예제는 표준 라이브러리로 4×3 RGB PNG 두 장을 만든 뒤 다음을 수행합니다.

1. MCP initialize
2. 정확한 여섯 개 tool 목록 확인
3. `video_evidence_doctor`
4. `video_evidence_import_frames`
5. `video_evidence_verify`
6. `video_evidence_generate_handoff`
7. 단일 JSON 실행 영수증 출력

상위 shell에 네트워크 허용 변수가 있더라도 서버 자식에는 `VIDEO_EVIDENCE_ALLOW_NETWORK=0`을 명시합니다. URL을 호출하지 않습니다.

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

테스트는 부모 환경을 일부러 `VIDEO_EVIDENCE_ALLOW_NETWORK=1`로 만든 뒤 예제가 서버 자식에서 다시 `0`으로 잠그는지, 실제 stdio가 네 도구를 수행하는지, 두 프레임 pack과 handoff가 생기는지 확인합니다.

## 실제 PNG로 바꾸기

운영 코드에서 합성 PNG 생성 부분을 복사하지 말고, MCP call의 `frames`만 실제 절대경로와 확정 밀리초로 교체합니다.

```json
{
  "frames": [
    {"path": "/absolute/incoming/frame-a.png", "timestamp_ms": 10000},
    {"path": "/absolute/incoming/frame-b.png", "timestamp_ms": 20000}
  ],
  "output_dir": "/absolute/evidence-packs/review-001",
  "pack_id": "review-001",
  "source_locator": "source:sha256:3a25b5f0"
}
```

실제 URL·경로·cookie·token을 `source_locator`에 넣지 않습니다.

## 로컬 영상으로 바꾸기

`video_evidence_import_frames` 대신 다음 tool call을 사용합니다.

```json
{
  "video_path": "/absolute/incoming/source.mp4",
  "output_dir": "/absolute/evidence-packs/local-001",
  "timestamps": [10000, 20000]
}
```

`ffmpeg`가 필요하며 네트워크는 사용하지 않습니다.

## URL 획득은 예제에 넣지 않은 이유

재현 테스트가 외부 네트워크·영상 상태·로그인·지역 제한에 의존하지 않게 하기 위해서입니다. URL 획득은 권한과 egress 경계를 확인한 운영자가 별도로 승인해야 합니다. 상시 MCP는 network-off로 두고 CLI의 `--allow-network`를 쓰는 것이 권장됩니다.

전체 계약과 장애 대응은 [MCP 운영 매뉴얼](../docs/MCP-OPERATIONS.ko.md)을 참조하십시오.
