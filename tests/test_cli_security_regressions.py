from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

import pytest

from mewcode.__main__ import _configure_project_logging
from mewcode.teams.manager import TeamManager


def test_logging_refuses_debug_log_symlink_without_nofollow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    project = tmp_path / "project"
    log_dir = project / ".mewcode"
    log_dir.mkdir(parents=True)
    target = tmp_path / "important.txt"
    target.write_text("keep me", encoding="utf-8")
    (log_dir / "debug.log").symlink_to(target)

    with pytest.raises(OSError):
        _configure_project_logging(project)

    assert target.read_text(encoding="utf-8") == "keep me"


def test_logging_refuses_mewcode_directory_symlink(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / ".mewcode").symlink_to(outside, target_is_directory=True)

    with pytest.raises(OSError):
        _configure_project_logging(project)

    assert not (outside / "debug.log").exists()


def test_team_cleanup_preserves_dirty_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "tracked.txt").write_text("base", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)
    worktree = tmp_path / "member"
    subprocess.run(["git", "worktree", "add", str(worktree)], cwd=repo, check=True, capture_output=True)
    (worktree / "result.py").write_text("result = 1", encoding="utf-8")

    removed = TeamManager()._cleanup_worktree(str(worktree))

    assert removed is False
    assert (worktree / "result.py").read_text(encoding="utf-8") == "result = 1"


@pytest.fixture(autouse=True)
def reset_logging() -> None:
    yield
    root = logging.getLogger()
    for handler in list(root.handlers):
        handler.close()
        root.removeHandler(handler)
