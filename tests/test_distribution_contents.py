from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tarfile


REPO_ROOT = Path(__file__).resolve().parents[1]
REQUIRED_MANIFEST_LINES = {
    "include README.ko.md",
    "include docs/MCP-OPERATIONS.ko.md",
    "include docs/mcp-config.example.json",
    "recursive-include docs/schemas *.json",
    "recursive-include examples *.md *.py",
    "recursive-include skills/video-evidence *.md *.yaml",
}
REQUIRED_SDIST_ASSETS = {
    "README.ko.md",
    "docs/MCP-OPERATIONS.ko.md",
    "docs/mcp-config.example.json",
    "docs/schemas/manifest-v1.schema.json",
    "examples/README.ko.md",
    "examples/mcp_operator_client.py",
    "examples/mcp_stdio_walkthrough.py",
    "skills/video-evidence/SKILL.md",
    "skills/video-evidence/agents/openai.yaml",
}


def test_source_distribution_includes_documented_mcp_assets(
    tmp_path: Path,
) -> None:
    manifest_path = REPO_ROOT / "MANIFEST.in"
    assert manifest_path.is_file(), "MANIFEST.in must declare documented assets"
    lines = {
        line.strip()
        for line in manifest_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    assert lines == REQUIRED_MANIFEST_LINES

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--sdist",
            "--no-isolation",
            "--outdir",
            str(tmp_path),
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    archives = list(tmp_path.glob("*.tar.gz"))
    assert len(archives) == 1
    with tarfile.open(archives[0], mode="r:gz") as archive:
        members = {
            "/".join(Path(member.name).parts[1:])
            for member in archive.getmembers()
            if len(Path(member.name).parts) > 1
        }
    assert REQUIRED_SDIST_ASSETS <= members
