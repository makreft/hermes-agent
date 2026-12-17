"""Tests for the terminal-tabs skill."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

SKILL_DIR = Path(__file__).resolve().parents[2] / "skills" / "devops" / "terminal-tabs"
SKILL_MD = SKILL_DIR / "SKILL.md"
SCRIPT = SKILL_DIR / "scripts" / "open-tab.sh"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_skill_md_exists_with_frontmatter() -> None:
    text = _read(SKILL_MD)
    assert text.startswith("---\n")
    end = text.index("\n---\n", 4)
    frontmatter = text[4:end]
    assert "name: terminal-tabs" in frontmatter
    assert "version:" in frontmatter
    assert "platforms: [linux]" in frontmatter


def test_description_is_short_and_one_sentence() -> None:
    text = _read(SKILL_MD)
    end = text.index("\n---\n", 4)
    line = next(l for l in text[4:end].splitlines() if l.startswith("description:"))
    description = line.split(":", 1)[1].strip()
    assert description.endswith(".")
    assert len(description) <= 60


def test_script_is_executable_and_valid_bash() -> None:
    mode = SCRIPT.stat().st_mode
    assert mode & stat.S_IXUSR, "open-tab.sh must be executable"
    result = subprocess.run(
        ["bash", "-n", str(SCRIPT)], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stderr


def test_script_rejects_unknown_option() -> None:
    result = subprocess.run(
        [str(SCRIPT), "--nonsense", "--", "true"],
        capture_output=True,
        text=True,
        timeout=30, check=False,
        env={**os.environ, "PATH": os.environ["PATH"]},
    )
    assert result.returncode == 2
    assert "unknown option" in result.stderr


def test_script_rejects_missing_command() -> None:
    result = subprocess.run(
        [str(SCRIPT)], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 2
    assert "no command" in result.stderr


@pytest.mark.parametrize(
    "needle",
    [
        "Failed to get screen from object path",
        "GNOME_TERMINAL_SCREEN",
        "gnome-terminal-server",
        "--new-window",
    ],
)
def test_documentation_covers_the_key_facts(needle: str) -> None:
    assert needle in _read(SKILL_MD)


def test_script_harvests_screen_from_server_children() -> None:
    source = _read(SCRIPT)
    assert "ps --ppid" in source, "must list live children of the terminal server"
    assert "/proc/$kind/environ" in source.replace("\\", ""), (
        "must read the child's environ"
    )
    assert 'sed -ne \'s/^GNOME_TERMINAL_SCREEN=//p\'' in source
    assert "unset GNOME_TERMINAL_SCREEN" in source, (
        "inherited stale values must never win"
    )
