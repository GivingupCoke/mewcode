# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

"""Git Worktree 管理系统的测试（第 13 章）。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from mewcode.cache import FileCache
from mewcode.config import WorktreeConfig, load_config
from mewcode.tools.exit_worktree import ExitWorktreeParams, ExitWorktreeTool
from mewcode.worktree.changes import count_worktree_changes, has_worktree_changes
from mewcode.worktree.integration import build_worktree_notice, generate_worktree_name
from mewcode.worktree.manager import WorktreeError, WorktreeManager
from mewcode.worktree.models import WorktreeSession
from mewcode.worktree.session import load_worktree_session, save_worktree_session
from mewcode.worktree.slug import flatten_slug, validate_slug

# =========================================================================
# A. Slug 校验
# =========================================================================

class TestValidateSlug:
    def test_valid_simple(self):
        assert validate_slug("my-feature") is None

    def test_valid_with_dots(self):
        assert validate_slug("v1.0") is None

    def test_valid_nested(self):
        assert validate_slug("team/alice") is None

    def test_valid_single_char(self):
        assert validate_slug("a") is None

    def test_valid_underscores(self):
        assert validate_slug("my_feature_2") is None

    def test_empty(self):
        assert validate_slug("") is not None

    def test_too_long(self):
        assert validate_slug("a" * 65) is not None
        assert validate_slug("a" * 64) is None

    def test_path_traversal(self):
        assert validate_slug("../../etc/passwd") is not None

    def test_dot_segment(self):
        assert validate_slug("foo/./bar") is not None
        assert validate_slug("foo/../bar") is not None

    def test_dot_only(self):
        assert validate_slug(".") is not None
        assert validate_slug("..") is not None

    def test_spaces(self):
        assert validate_slug("my feature") is not None

    def test_special_chars(self):
        assert validate_slug("my@feature") is not None
        assert validate_slug("my feature") is not None
        assert validate_slug("my;feature") is not None

    def test_empty_segment(self):
        assert validate_slug("foo//bar") is not None

class TestFlattenSlug:
    def test_no_slash(self):
        assert flatten_slug("my-feature") == "my-feature"

    def test_with_slash(self):
        assert flatten_slug("team/alice") == "team+alice"

    def test_multiple_slashes(self):
        assert flatten_slug("a/b/c") == "a+b+c"

# =========================================================================
# B. FileCache
# =========================================================================

class TestFileCache:
    def test_put_and_get(self):
        cache = FileCache()
        cache.put("/tmp/test.py", "content")
        assert cache.get("/tmp/test.py") == "content"

    def test_miss(self):
        cache = FileCache()
        assert cache.get("/nonexistent") is None

    def test_invalidate(self):
        cache = FileCache()
        cache.put("/tmp/test.py", "content")
        cache.invalidate("/tmp/test.py")
        assert cache.get("/tmp/test.py") is None

    def test_clear(self):
        cache = FileCache()
        cache.put("/a", "1")
        cache.put("/b", "2")
        assert len(cache) == 2
        cache.clear()
        assert len(cache) == 0
        assert cache.get("/a") is None

    def test_invalidate_nonexistent(self):
        cache = FileCache()
        cache.invalidate("/nonexistent")  # 不应抛出异常

# =========================================================================
# C. 配置扩展
# =========================================================================

class TestWorktreeConfig:
    def test_defaults(self):
        cfg = WorktreeConfig()
        assert "node_modules" in cfg.symlink_directories
        assert cfg.stale_cleanup_interval == 3600
        assert cfg.stale_cutoff_hours == 24

    def test_load_config_without_worktree_section(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            "providers:\n"
            "  - name: test\n"
            "    protocol: openai\n"
            "    base_url: http://localhost\n"
            "    model: gpt-4\n"
        )
        cfg = load_config(config_file)
        assert cfg.worktree.stale_cleanup_interval == 3600

    def test_load_config_with_worktree_section(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            "providers:\n"
            "  - name: test\n"
            "    protocol: openai\n"
            "    base_url: http://localhost\n"
            "    model: gpt-4\n"
            "worktree:\n"
            "  symlink_directories:\n"
            "    - .venv\n"
            "  stale_cleanup_interval: 1800\n"
            "  stale_cutoff_hours: 12\n"
        )
        cfg = load_config(config_file)
        assert cfg.worktree.symlink_directories == [".venv"]
        assert cfg.worktree.stale_cleanup_interval == 1800
        assert cfg.worktree.stale_cutoff_hours == 12

# =========================================================================
# H. 会话持久化
# =========================================================================

class TestSessionPersistence:

    def test_save_and_load(self, tmp_path):
        session = WorktreeSession(
            original_cwd="/original",
            worktree_path="/wt/path",
            worktree_name="my-feature",
            original_branch="main",
            original_head_commit="abc123",
        )
        save_worktree_session(tmp_path, session)
        loaded = load_worktree_session(tmp_path)
        assert loaded is not None
        assert loaded.worktree_name == "my-feature"
        assert loaded.original_cwd == "/original"
        assert loaded.worktree_head_commit == ""

    def test_save_none_clears(self, tmp_path):
        session = WorktreeSession(
            original_cwd="/original",
            worktree_path="/wt/path",
            worktree_name="my-feature",
            original_branch="main",
            original_head_commit="abc123",
        )
        save_worktree_session(tmp_path, session)
        save_worktree_session(tmp_path, None)
        loaded = load_worktree_session(tmp_path)
        assert loaded is None

    def test_load_missing_file(self, tmp_path):
        assert load_worktree_session(tmp_path) is None

    def test_load_corrupt_json(self, tmp_path):
        path = tmp_path / "worktree_session.json"
        path.write_text("not json")
        assert load_worktree_session(tmp_path) is None

# =========================================================================
# 集成辅助函数
# =========================================================================

class TestIntegrationHelpers:
    def test_generate_worktree_name(self):
        name = generate_worktree_name()
        assert name.startswith("agent-")
        assert len(name) == 14  # "agent-" + 8 个十六进制字符

    def test_build_worktree_notice(self):
        notice = build_worktree_notice("/parent/dir", "/wt/dir")
        assert "/parent/dir" in notice
        assert "/wt/dir" in notice
        assert "WORKTREE CONTEXT" in notice

# =========================================================================
# D. WorktreeManager（需要真实的 git 仓库）
# =========================================================================

def _init_git_repo(path: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(path), capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=str(path), capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(path), capture_output=True)
    (path / "README.md").write_text("# Test")
    subprocess.run(["git", "add", "."], cwd=str(path), capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), capture_output=True)


def _commit_file(repo: str, filename: str, content: str, message: str) -> None:
    (Path(repo) / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    return repo

@pytest.fixture
def manager(git_repo):
    cache = FileCache()
    return WorktreeManager(
        repo_root=str(git_repo),
        file_cache=cache,
        symlink_directories=[],
    )

@pytest.mark.asyncio
class TestWorktreeManager:
    async def test_create(self, manager, git_repo):
        wt = await manager.create("test-feature")
        assert wt.name == "test-feature"
        assert wt.branch == "worktree-test-feature"
        assert Path(wt.path).exists()
        assert (Path(wt.path) / "README.md").exists()

    async def test_create_preserves_user_hooks_path(self, manager, git_repo):
        custom_hooks = git_repo / "custom-hooks"
        custom_hooks.mkdir()
        subprocess.run(
            ["git", "config", "core.hooksPath", "custom-hooks"],
            cwd=git_repo,
            check=True,
        )

        wt = await manager.create("preserve-hooks")

        for working_directory in (git_repo, Path(wt.path)):
            configured = subprocess.run(
                ["git", "config", "--get", "core.hooksPath"],
                cwd=working_directory,
                check=True,
                capture_output=True,
                text=True,
            )
            assert configured.stdout.strip() == "custom-hooks"

    async def test_create_invalid_slug(self, manager):
        with pytest.raises(WorktreeError, match="must not contain"):
            await manager.create("../escape")

    async def test_create_duplicate(self, manager):
        await manager.create("dup")
        with pytest.raises(WorktreeError, match="already exists"):
            await manager.create("dup")

    async def test_create_nested_slug(self, manager):
        wt = await manager.create("team/alice")
        assert wt.branch == "worktree-team+alice"
        assert Path(wt.path).exists()

    async def test_create_existing_branch_preserves_head(self, manager):
        wt = await manager.create("existing-head")
        _commit_file(wt.path, "result.txt", "result", "preserved result")
        existing_head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=wt.path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        # Simulate a crash that left the branch but not the worktree directory.
        shutil.rmtree(wt.path)
        subprocess.run(["git", "worktree", "prune"], cwd=manager.repo_root, check=True)
        manager.active.clear()

        recreated = await manager.create("existing-head", base_branch="HEAD")

        branch_head = subprocess.run(
            ["git", "rev-parse", recreated.branch],
            cwd=manager.repo_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert branch_head == existing_head
        assert (Path(recreated.path) / "result.txt").read_text(encoding="utf-8") == "result"

    async def test_create_existing_branch_rejects_conflicting_base(
        self, manager, git_repo
    ):
        wt = await manager.create("conflicting-base")
        _commit_file(wt.path, "result.txt", "result", "branch result")
        existing_head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=wt.path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        shutil.rmtree(wt.path)
        subprocess.run(["git", "worktree", "prune"], cwd=manager.repo_root, check=True)

        # Advance the requested base so it is no longer an ancestor of the branch.
        _commit_file(str(git_repo), "main.txt", "main", "main result")
        manager.active.clear()

        with pytest.raises(WorktreeError, match="not based on requested base"):
            await manager.create("conflicting-base", base_branch="HEAD")

        branch_head = subprocess.run(
            ["git", "rev-parse", "worktree-conflicting-base"],
            cwd=manager.repo_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert branch_head == existing_head
        assert not Path(manager.worktree_dir, "conflicting-base").exists()

    async def test_fast_recovery_rejects_conflicting_base(
        self, manager, git_repo
    ):
        wt = await manager.create("recovery-conflict")
        _commit_file(str(git_repo), "main.txt", "main", "main result")
        manager.active.clear()

        with pytest.raises(WorktreeError, match="not based on requested base"):
            await manager.create("recovery-conflict", base_branch="HEAD")

        assert Path(wt.path).exists()

    async def test_create_missing_branch_uses_requested_base(self, manager, git_repo):
        initial_head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=git_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(["git", "branch", "release-base"], cwd=git_repo, check=True)
        _commit_file(str(git_repo), "main.txt", "main", "main result")

        wt = await manager.create("new-from-base", base_branch="release-base")

        branch_head = subprocess.run(
            ["git", "rev-parse", wt.branch],
            cwd=manager.repo_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert branch_head == initial_head
        assert not (Path(wt.path) / "main.txt").exists()

    async def test_fast_recovery_marks_baseline_unknown(self, manager):
        wt1 = await manager.create("recover")
        path = wt1.path
        manager.active.clear()
        wt2 = await manager.create("recover")
        assert wt2.path == path
        assert wt2.head_commit == ""

    async def test_fast_recovery_after_keep_does_not_delete_existing_commit(
        self, manager
    ):
        wt = await manager.create("recover-kept-commit")
        await manager.enter("recover-kept-commit")
        _commit_file(wt.path, "result.txt", "result", "preserved result")
        await manager.exit("recover-kept-commit", action="keep")
        assert load_worktree_session(Path(manager.repo_root) / ".mewcode") is None

        restarted = WorktreeManager(manager.repo_root, symlink_directories=[])
        recovered = await restarted.create("recover-kept-commit")
        await restarted.enter(recovered.name)

        with pytest.raises(WorktreeError, match="has changes"):
            await restarted.exit(recovered.name, action="remove")
        assert Path(wt.path).exists()

    async def test_fast_recovery_with_unknown_baseline_skips_auto_cleanup(
        self, manager
    ):
        wt = await manager.create("recover-auto-cleanup")
        _commit_file(wt.path, "result.txt", "result", "preserved result")

        restarted = WorktreeManager(manager.repo_root, symlink_directories=[])
        recovered = await restarted.create("recover-auto-cleanup")
        cleanup = await restarted.auto_cleanup(recovered.name, recovered.head_commit)

        assert cleanup.kept is True
        assert Path(wt.path).exists()

    async def test_enter_and_session(self, manager):
        wt = await manager.create("enter-test")
        session = await manager.enter("enter-test")
        assert session.worktree_name == "enter-test"
        assert session.worktree_head_commit == wt.head_commit
        assert manager.current_session is not None

    async def test_enter_clears_cache(self, manager):
        await manager.create("cache-test")
        manager.file_cache.put("/some/file", "old content")
        await manager.enter("cache-test")
        assert manager.file_cache.get("/some/file") is None

    async def test_exit_keep(self, manager):
        await manager.create("exit-keep")
        await manager.enter("exit-keep")
        await manager.exit("exit-keep", action="keep")
        assert manager.current_session is None
        assert "exit-keep" in manager.active

    async def test_exit_remove_clean(self, manager):
        await manager.create("exit-rm")
        await manager.enter("exit-rm")
        await manager.exit("exit-rm", action="remove", discard_changes=True)
        assert "exit-rm" not in manager.active

    async def test_exit_remove_failure_preserves_session_and_active_state(
        self, manager, monkeypatch
    ):
        wt = await manager.create("exit-remove-failure")
        session = await manager.enter("exit-remove-failure")
        original_run_git = manager._run_git

        def fail_worktree_remove(args, cwd=None):
            if args[:2] == ["worktree", "remove"]:
                return subprocess.CompletedProcess(
                    args=["git", *args],
                    returncode=1,
                    stdout="",
                    stderr="simulated removal failure",
                )
            return original_run_git(args, cwd)

        monkeypatch.setattr(manager, "_run_git", fail_worktree_remove)

        with pytest.raises(WorktreeError, match="simulated removal failure"):
            await manager.exit(
                "exit-remove-failure",
                action="remove",
                discard_changes=True,
            )

        assert Path(wt.path).exists()
        assert manager.active[wt.name] is wt
        assert manager.current_session is session
        assert load_worktree_session(Path(manager.repo_root) / ".mewcode") == session

        tool = ExitWorktreeTool(manager)
        result = await tool.execute(
            ExitWorktreeParams(action="remove", discard_changes=True)
        )
        assert result.is_error is True
        assert "simulated removal failure" in result.output
        assert manager.current_session is session

    async def test_exit_remove_with_changes_blocked(self, manager, git_repo):
        wt = await manager.create("exit-protect")
        (Path(wt.path) / "new_file.txt").write_text("changes")
        await manager.enter("exit-protect")
        with pytest.raises(WorktreeError, match="has changes"):
            await manager.exit(
                "exit-protect", action="remove", discard_changes=False
            )

    async def test_list_worktrees(self, manager):
        await manager.create("list-a")
        await manager.create("list-b")
        wts = manager.list_worktrees()
        names = {wt.name for wt in wts}
        assert names == {"list-a", "list-b"}

    async def test_enter_nonexistent(self, manager):
        with pytest.raises(WorktreeError, match="not found"):
            await manager.enter("nope")

    async def test_restore_preserves_original_worktree_baseline(self, manager):
        wt = await manager.create("restore-baseline")
        await manager.enter("restore-baseline")
        (Path(wt.path) / "committed.txt").write_text("result", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=wt.path, check=True)
        subprocess.run(
            [
                "git", "-c", "user.name=Test", "-c", "user.email=t@t",
                "commit", "-m", "result",
            ],
            cwd=wt.path,
            check=True,
            capture_output=True,
        )
        restored_manager = WorktreeManager(manager.repo_root, symlink_directories=[])
        restored_manager.restore_session()
        assert restored_manager.active["restore-baseline"].head_commit == wt.head_commit

    async def test_restore_legacy_session_preserves_commits_and_migrates_baseline(
        self, manager
    ):
        wt = await manager.create("legacy-restore")
        await manager.enter("legacy-restore")
        (Path(wt.path) / "committed.txt").write_text("result", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=wt.path, check=True)
        subprocess.run(
            ["git", "commit", "-m", "legacy result"],
            cwd=wt.path,
            check=True,
            capture_output=True,
        )
        session_path = Path(manager.repo_root) / ".mewcode" / "worktree_session.json"
        legacy_session = json.loads(session_path.read_text(encoding="utf-8"))
        legacy_session.pop("worktree_head_commit")
        session_path.write_text(json.dumps(legacy_session), encoding="utf-8")

        restored_manager = WorktreeManager(manager.repo_root, symlink_directories=[])
        restored_manager.restore_session()

        with pytest.raises(WorktreeError, match="has changes"):
            await restored_manager.exit("legacy-restore", action="remove")
        assert Path(wt.path).exists()
        assert restored_manager.active["legacy-restore"].head_commit == wt.head_commit
        migrated_session = json.loads(session_path.read_text(encoding="utf-8"))
        assert migrated_session["worktree_head_commit"] == wt.head_commit

    async def test_restore_legacy_session_keeps_unknown_baseline(
        self, manager, git_repo
    ):
        wt = await manager.create("legacy-unknown")
        (git_repo / "later.txt").write_text("later", encoding="utf-8")
        subprocess.run(["git", "add", "later.txt"], cwd=git_repo, check=True)
        subprocess.run(
            ["git", "commit", "-m", "later main commit"],
            cwd=git_repo,
            check=True,
            capture_output=True,
        )
        await manager.enter("legacy-unknown")
        session_path = Path(manager.repo_root) / ".mewcode" / "worktree_session.json"
        legacy_session = json.loads(session_path.read_text(encoding="utf-8"))
        legacy_session.pop("worktree_head_commit")
        session_path.write_text(json.dumps(legacy_session), encoding="utf-8")

        restored_manager = WorktreeManager(manager.repo_root, symlink_directories=[])
        restored_manager.restore_session()

        assert restored_manager.active["legacy-unknown"].head_commit == ""
        with pytest.raises(WorktreeError, match="has changes"):
            await restored_manager.exit("legacy-unknown", action="remove")
        assert Path(wt.path).exists()

    async def test_exit_tool_uses_worktree_creation_baseline(self, manager, git_repo):
        wt = await manager.create("exit-custom-base")
        (git_repo / "later.txt").write_text("later", encoding="utf-8")
        subprocess.run(["git", "add", "later.txt"], cwd=git_repo, check=True)
        subprocess.run(
            ["git", "commit", "-m", "later main commit"],
            cwd=git_repo,
            check=True,
            capture_output=True,
        )
        await manager.enter("exit-custom-base")
        tool = ExitWorktreeTool(manager)

        result = await tool.execute(ExitWorktreeParams(action="remove"))

        assert result.is_error is False
        assert not Path(wt.path).exists()

# =========================================================================
# F. 变更检测与自动清理
# =========================================================================

@pytest.mark.asyncio
class TestChangeDetection:
    @pytest.mark.parametrize("head_commit", ["", "not-a-commit"])
    async def test_unknown_or_invalid_baseline_is_treated_as_changed(
        self, manager, head_commit
    ):
        wt = await manager.create("unknown-baseline")

        changes = count_worktree_changes(wt.path, head_commit)

        assert changes.new_commits > 0

    async def test_non_ancestor_baseline_is_treated_as_changed(
        self, manager, git_repo
    ):
        wt = await manager.create("non-ancestor-baseline")
        (git_repo / "later.txt").write_text("later", encoding="utf-8")
        subprocess.run(["git", "add", "later.txt"], cwd=git_repo, check=True)
        subprocess.run(
            ["git", "commit", "-m", "later main commit"],
            cwd=git_repo,
            check=True,
            capture_output=True,
        )
        descendant = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=git_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        changes = count_worktree_changes(wt.path, descendant)

        assert changes.new_commits > 0

    async def test_clean_worktree(self, manager):
        wt = await manager.create("clean-wt")
        assert not has_worktree_changes(wt.path, wt.head_commit)

    async def test_uncommitted_changes(self, manager):
        wt = await manager.create("dirty-wt")
        (Path(wt.path) / "dirty.txt").write_text("new")
        assert has_worktree_changes(wt.path, wt.head_commit)

    async def test_new_commits(self, manager):
        wt = await manager.create("commit-wt")
        assert wt.head_commit, "head_commit should not be empty after create"
        (Path(wt.path) / "committed.txt").write_text("new")
        subprocess.run(["git", "add", "."], cwd=wt.path, capture_output=True, check=True)
        result = subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=t@t",
             "commit", "-m", "test"],
            cwd=wt.path, capture_output=True, text=True,
        )
        assert result.returncode == 0, f"commit failed: {result.stderr}"
        changes = count_worktree_changes(wt.path, wt.head_commit)
        assert changes.new_commits > 0

    async def test_auto_cleanup_removes_clean(self, manager):
        wt = await manager.create("auto-clean")
        result = await manager.auto_cleanup("auto-clean", wt.head_commit)
        assert not result.kept
        assert "auto-clean" not in manager.active

    async def test_auto_cleanup_keeps_dirty(self, manager):
        wt = await manager.create("auto-dirty")
        (Path(wt.path) / "file.txt").write_text("content")
        result = await manager.auto_cleanup("auto-dirty", wt.head_commit)
        assert result.kept
        assert result.path == wt.path
        assert "auto-dirty" in manager.active

    async def test_auto_cleanup_remove_failure_keeps_worktree(
        self, manager, monkeypatch
    ):
        wt = await manager.create("auto-remove-failure")
        original_run_git = manager._run_git

        def fail_worktree_remove(args, cwd=None):
            if args[:2] == ["worktree", "remove"]:
                return subprocess.CompletedProcess(
                    args=["git", *args],
                    returncode=1,
                    stdout="",
                    stderr="simulated cleanup failure",
                )
            return original_run_git(args, cwd)

        monkeypatch.setattr(manager, "_run_git", fail_worktree_remove)

        result = await manager.auto_cleanup(wt.name, wt.head_commit)

        assert result.kept is True
        assert result.path == wt.path
        assert result.branch == wt.branch
        assert manager.active[wt.name] is wt
        assert Path(wt.path).exists()

# =========================================================================
# D4. read_worktree_head_sha
# =========================================================================

class TestReadWorktreeHeadSha:
    @pytest.mark.asyncio
    async def test_valid_worktree(self, manager):
        wt = await manager.create("sha-test")
        sha = WorktreeManager.read_worktree_head_sha(wt.path)
        assert sha is not None
        assert len(sha) == 40

    def test_nonexistent_dir(self):
        sha = WorktreeManager.read_worktree_head_sha("/nonexistent/path")
        assert sha is None

    def test_not_a_worktree(self, tmp_path):
        sha = WorktreeManager.read_worktree_head_sha(str(tmp_path))
        assert sha is None
