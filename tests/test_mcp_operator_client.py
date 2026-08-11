from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
OPERATOR_CLIENT = REPO_ROOT / "examples" / "mcp_operator_client.py"
SERVER_COMMAND = Path(sys.executable).with_name("video-evidence-mcp")
FIXTURE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAADCAIAAAA7ljmR"
    "AAAAEElEQVR4nGMQ0bCBIwacHABr9wWhnd+yFgAAAABJRU5ErkJggg=="
)


def test_operator_client_imports_real_paths_verifies_and_generates_handoff(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    first.write_bytes(FIXTURE_PNG)
    second.write_bytes(FIXTURE_PNG)
    pack = tmp_path / "operator-pack"
    handoff = tmp_path / "operator-handoff.md"
    environment = os.environ.copy()
    environment["VIDEO_EVIDENCE_ALLOW_NETWORK"] = "1"

    result = subprocess.run(
        [
            sys.executable,
            os.fspath(OPERATOR_CLIENT),
            "--server-command",
            os.fspath(SERVER_COMMAND),
            "import-frames",
            "--frame",
            f"1000={first}",
            "--frame",
            f"2500={second}",
            "--output-dir",
            os.fspath(pack),
            "--pack-id",
            "operator-import-001",
            "--source-locator",
            "fixture:operator-import-001",
            "--created-at",
            "2026-08-11T00:00:00Z",
            "--handoff-output",
            os.fspath(handoff),
            "--agent-name",
            "visual-review-agent",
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
    assert summary["status"] == "OPERATOR_CALL_COMPLETE"
    assert summary["mode"] == "import-frames"
    assert summary["network_allowed"] is False
    assert summary["acquisition"]["tool"] == "video_evidence_import_frames"
    assert summary["acquisition"]["ok"] is True
    assert summary["verify"]["result"]["frame_count"] == 2
    assert summary["handoff"]["tool"] == "video_evidence_generate_handoff"
    assert pack.joinpath("manifest.json").is_file()
    assert handoff.is_file()


def test_operator_client_pack_url_requires_explicit_network_flag(
    tmp_path: Path,
) -> None:
    output = tmp_path / "url-pack"
    result = subprocess.run(
        [
            sys.executable,
            os.fspath(OPERATOR_CLIENT),
            "--server-command",
            os.fspath(SERVER_COMMAND),
            "pack-url",
            "--url",
            "https://www.youtube.com/watch?v=blocked-fixture",
            "--output-dir",
            os.fspath(output),
            "--timestamp-ms",
            "1000",
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 2
    assert "--allow-network" in result.stderr
    assert not output.exists()
