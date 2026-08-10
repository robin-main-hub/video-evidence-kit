"""Repository policy tests keep generated evidence outside Git."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "relative_path",
    [
        "evidence-packs/demo/manifest.json",
        "frame-packs/demo/manifest.json",
        "handoffs/demo.md",
        "receipts/demo.json",
        "verify-receipt.json",
    ],
)
def test_generated_evidence_and_receipt_paths_are_ignored(
    relative_path: str,
) -> None:
    result = subprocess.run(
        ["git", "check-ignore", "--quiet", "--", relative_path],
        cwd=REPO_ROOT,
        check=False,
    )

    assert result.returncode == 0


@pytest.mark.parametrize("relative_path", ["README.md", "src/video_evidence/pack.py"])
def test_source_and_documentation_remain_trackable(relative_path: str) -> None:
    result = subprocess.run(
        ["git", "check-ignore", "--quiet", "--", relative_path],
        cwd=REPO_ROOT,
        check=False,
    )

    assert result.returncode == 1
