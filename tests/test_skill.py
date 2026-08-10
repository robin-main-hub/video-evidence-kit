"""Contract tests for the Codex skill wrapper.

The no-skill RED evaluation produced an ad-hoc evidence directory that claimed
success but failed the canonical ``video-evidence verify`` command.  These
tests keep the wrapper anchored to that canonical CLI contract instead of
letting future agents reconstruct an incompatible format.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from video_evidence import cli


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_ROOT / "skills" / "video-evidence"
SKILL_FILE = SKILL_DIR / "SKILL.md"
OPENAI_YAML = SKILL_DIR / "agents" / "openai.yaml"


def _skill_text() -> str:
    return SKILL_FILE.read_text(encoding="utf-8")


def _frontmatter(text: str) -> dict[str, str]:
    opening, payload, body = text.split("---", 2)
    assert opening == ""
    assert body.strip()
    result: dict[str, str] = {}
    for line in payload.strip().splitlines():
        key, separator, value = line.partition(":")
        assert separator
        result[key.strip()] = value.strip()
    return result


def test_skill_files_exist() -> None:
    assert SKILL_FILE.is_file()
    assert OPENAI_YAML.is_file()


def test_frontmatter_is_trigger_only_and_exact() -> None:
    metadata = _frontmatter(_skill_text())

    assert set(metadata) == {"name", "description"}
    assert metadata["name"] == "video-evidence"
    description = metadata["description"]
    assert description.startswith("Use when ")
    assert len(description) < 500
    assert "video" in description.casefold()
    assert "evidence" in description.casefold()
    for workflow_word in ("doctor", "verify", "handoff", "import-frames"):
        assert workflow_word not in description


def test_skill_is_concise_and_contains_no_initializer_placeholders() -> None:
    text = _skill_text()

    assert len(text.splitlines()) < 500
    assert len(text.split()) < 500
    assert "TODO" not in text
    assert "[TODO" not in text


@pytest.mark.parametrize(
    "command",
    ["doctor", "import-frames", "pack-local", "pack-url", "verify", "handoff"],
)
def test_every_documented_cli_workflow_has_real_help(
    command: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert f"video-evidence {command}" in _skill_text()
    assert cli.main([command, "--help"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.startswith(f"usage: video-evidence {command}")


def test_skill_declares_cli_authority_and_fail_closed_evidence_rules() -> None:
    text = _skill_text()
    lowered = text.casefold()

    assert "canonical authority" in lowered
    assert "mcp" in lowered and "optional" in lowered
    assert "video-evidence:video_evidence_verify" in text
    assert "video-evidence:video_evidence_generate_handoff" in text
    assert "VIDEO_EVIDENCE_ALLOW_NETWORK=1" in text
    assert "--allow-network" in text
    assert "observed" in lowered
    assert "inferred" in lowered
    assert "unknown" in lowered
    assert "do not invent" in lowered
    assert "fail closed" in lowered
    assert "do not commit" in lowered
    assert "## Audit" in text


def test_skill_handles_missing_cli_without_recreating_the_format() -> None:
    lowered = _skill_text().casefold()

    assert "command not found" in lowered
    assert ".venv/bin/video-evidence" in lowered
    assert "do not create an ad-hoc pack" in lowered


def test_skill_includes_one_placeholder_example_without_private_paths() -> None:
    text = _skill_text()

    assert text.count("## Example") == 1
    assert "<PACK_DIR>" in text
    assert "<FRAME_001.PNG>" in text
    assert "/Users/" not in text
    assert "youtube.com/watch" not in text


def test_openai_interface_is_minimal_and_deterministic() -> None:
    assert OPENAI_YAML.read_text(encoding="utf-8") == (
        "interface:\n"
        '  display_name: "Video Evidence"\n'
        '  short_description: "Seal and hand off auditable video frame evidence"\n'
        '  default_prompt: "Use $video-evidence to create and verify a sealed frame evidence pack for another agent."\n'
    )
