from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
WALKTHROUGH = REPO_ROOT / "examples" / "mcp_stdio_walkthrough.py"
EXPECTED_TOOLS = [
    "video_evidence_doctor",
    "video_evidence_pack_local",
    "video_evidence_import_frames",
    "video_evidence_verify",
    "video_evidence_generate_handoff",
    "video_evidence_pack_url",
]


def test_walkthrough_exercises_real_network_disabled_stdio_server(
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "walkthrough-output"
    environment = os.environ.copy()
    environment["VIDEO_EVIDENCE_ALLOW_NETWORK"] = "1"

    result = subprocess.run(
        [
            sys.executable,
            os.fspath(WALKTHROUGH),
            "--output-root",
            os.fspath(output_root),
        ],
        cwd=REPO_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["status"] == "WALKTHROUGH_COMPLETE"
    assert summary["network_allowed"] is False
    assert summary["tools"] == EXPECTED_TOOLS
    assert summary["doctor"]["ok"] is True
    assert summary["import_frames"]["ok"] is True
    assert summary["verify"]["ok"] is True
    assert summary["verify"]["result"]["frame_count"] == 2
    assert len(summary["verify"]["result"]["manifest_sha256"]) == 64
    assert summary["handoff"]["ok"] is True

    pack_root = Path(summary["import_frames"]["result"]["output"])
    handoff_path = Path(summary["handoff"]["result"]["output"])
    assert pack_root == output_root / "pack"
    assert handoff_path == output_root / "handoff.md"
    assert (pack_root / "manifest.json").is_file()
    assert handoff_path.is_file()
