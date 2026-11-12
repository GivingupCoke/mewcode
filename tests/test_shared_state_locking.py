"""Cross-process regressions for shared state read-modify-write operations."""

from __future__ import annotations

import multiprocessing
import os
import stat
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from runtime_support import ScriptedChatModel


def _run_together(target, arguments: list[tuple]) -> None:
    context = multiprocessing.get_context("spawn")
    start = context.Event()
    processes = [context.Process(target=target, args=(*args, start)) for args in arguments]
    for process in processes:
        process.start()
    start.set()
    for process in processes:
        process.join(timeout=15)
        assert process.exitcode == 0


def _memory_writer(
    home: str, project: str, category: str, value: str, start
) -> None:
    from mewcode.memory.auto_memory import MemoryManager

    original_write = MemoryManager._write

    def delayed_write(self, path, content):
        time.sleep(0.15)
        return original_write(self, path, content)

    with patch.object(Path, "home", classmethod(lambda cls: Path(home))):
        with patch.object(MemoryManager, "_write", delayed_write):
            manager = MemoryManager(project)
            assert start.wait(5)
            manager._merge_memory_items([(category, value)])


@pytest.mark.parametrize(
    ("category", "filename"),
    [("用户偏好", "user"), ("项目知识", "project")],
)
def test_concurrent_memory_updates_keep_both_entries(
    tmp_path: Path, category: str, filename: str
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    _run_together(
        _memory_writer,
        [(str(home), str(project), category, value) for value in ("first", "second")],
    )
    target = (home if filename == "user" else project) / ".mewcode" / "memories.md"
    content = target.read_text(encoding="utf-8")
    assert "- first" in content
    assert "- second" in content


def _trust_writer(home: str, store_path: str, project: str, start) -> None:
    from mewcode.project_trust import ProjectTrustStore

    with patch.object(Path, "home", classmethod(lambda cls: Path(home))):
        store = ProjectTrustStore(store_path)
        original_load = store._load

        def delayed_load():
            result = original_load()
            time.sleep(0.15)
            return result

        store._load = delayed_load
        assert start.wait(5)
        store.trust(project)


def test_concurrent_project_trust_keeps_both_projects(tmp_path: Path) -> None:
    import json

    home = tmp_path / "home"
    home.mkdir()
    store_path = home / ".mewcode" / "trusted-projects.json"
    projects = [tmp_path / name for name in ("project-a", "project-b")]
    for project in projects:
        project.mkdir()
    _run_together(
        _trust_writer,
        [(str(home), str(store_path), str(project)) for project in projects],
    )
    saved = json.loads(store_path.read_text(encoding="utf-8"))
    assert set(saved["projects"]) == {os.path.normcase(str(project)) for project in projects}


def _rule_writer(
    home: str, local_path: str, kind: str, value: str, start
) -> None:
    from mewcode.permissions import rules as rules_module
    from mewcode.permissions.rules import PrefixRule, Rule, RuleEngine

    loader_name = "_load_rules_file" if kind == "yaml" else "_load_exec_rules_file"
    original_load = getattr(rules_module, loader_name)

    def delayed_load(*args, **kwargs):
        result = original_load(*args, **kwargs)
        time.sleep(0.15)
        return result

    with patch.object(Path, "home", classmethod(lambda cls: Path(home))):
        with patch.object(rules_module, loader_name, delayed_load):
            engine = RuleEngine(local_rules_path=Path(local_path))
            assert start.wait(5)
            if kind == "yaml":
                assert engine.append_local_rule(
                    Rule("Bash", f"echo {value}", "allow")
                )
            else:
                assert engine.append_local_prefix_rule(
                    PrefixRule(("echo", value), "allow")
                )


@pytest.mark.parametrize("kind", ["yaml", "prefix"])
def test_concurrent_local_rule_updates_keep_both_rules(
    tmp_path: Path, kind: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    local_path = tmp_path / "project" / ".mewcode" / "permissions.local.yaml"
    local_path.parent.mkdir(parents=True)
    _run_together(
        _rule_writer,
        [(str(home), str(local_path), kind, value) for value in ("first", "second")],
    )
    target = (
        local_path
        if kind == "yaml"
        else local_path.parent / "rules" / "auto.rules"
    )
    content = target.read_text(encoding="utf-8")
    assert "first" in content
    assert "second" in content


def test_sidecar_lock_is_private_and_stable_across_data_replacement(
    tmp_path: Path,
) -> None:
    from mewcode.locking import state_file_lock, state_lock_path

    home = tmp_path / "home"
    home.mkdir()
    data_path = tmp_path / "project" / ".mewcode" / "permissions.local.yaml"
    data_path.parent.mkdir(parents=True)
    with patch.object(Path, "home", classmethod(lambda cls: home)):
        lock_path = state_lock_path(data_path)
        with state_file_lock(data_path):
            data_path.write_text("first", encoding="utf-8")
            data_path.replace(data_path.with_suffix(".old"))
            data_path.write_text("second", encoding="utf-8")
            assert state_lock_path(data_path) == lock_path
            assert lock_path.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
            assert stat.S_IMODE(lock_path.parent.stat().st_mode) == 0o700


def test_legacy_memory_writer_merges_instead_of_replacing(tmp_path: Path) -> None:
    from mewcode.memory.auto_memory import MemoryManager

    home = tmp_path / "home"
    home.mkdir()
    with patch.object(Path, "home", classmethod(lambda cls: home)):
        manager = MemoryManager(str(tmp_path / "project"))
        manager._write_memories("### 用户偏好\n- first\n")
        manager._write_memories("### 用户偏好\n- second\n")
        content = manager.user_path.read_text(encoding="utf-8")

    assert "- first" in content
    assert "- second" in content


def test_lock_timeout_does_not_clear_local_rules(tmp_path: Path) -> None:
    from mewcode.locking import state_file_lock
    from mewcode.permissions import rules as rules_module
    from mewcode.permissions.rules import RuleEngine

    home = tmp_path / "home"
    home.mkdir()
    local_path = tmp_path / "project" / ".mewcode" / "permissions.local.yaml"
    local_path.parent.mkdir(parents=True)
    local_path.write_text("- effect: allow\n  rule: Bash(echo first)\n", encoding="utf-8")
    engine = RuleEngine(local_rules_path=local_path)

    def short_lock(path):
        return state_file_lock(path, timeout=0.02)

    with patch.object(Path, "home", classmethod(lambda cls: home)):
        with state_file_lock(local_path):
            with patch.object(rules_module, "state_file_lock", short_lock):
                assert engine.clear_local_rules() is False
    assert "echo first" in local_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_memory_extraction_retries_after_lock_timeout(tmp_path: Path) -> None:
    from mewcode.conversation import ConversationManager, Message
    from mewcode.memory.auto_memory import MemoryManager
    from mewcode.tools.base import TextDelta

    home = tmp_path / "home"
    home.mkdir()
    conversation = ConversationManager(
        history=[Message(role="user", content="我偏好使用空格缩进")]
    )

    class _Client:
        async def stream(self, conversation, *, system):
            del conversation, system
            yield TextDelta(
                '{"items":[{"category":"用户偏好","content":"使用空格缩进",'
                '"source_index":0,"source_quote":"我偏好使用空格缩进"}]}'
            )

    with patch.object(Path, "home", classmethod(lambda cls: home)):
        manager = MemoryManager(str(tmp_path / "project"))
        original_merge = manager._merge_memory_items
        attempts = 0

        def timed_out_once(items):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TimeoutError("state lock busy")
            original_merge(items)

        manager._merge_memory_items = timed_out_once
        with pytest.raises(TimeoutError):
            await manager.extract(ScriptedChatModel(_Client()), conversation, "openai", session_id="retry")
        await manager.extract(ScriptedChatModel(_Client()), conversation, "openai", session_id="retry")

        assert attempts == 2
        assert "使用空格缩进" in manager.user_path.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="symlink creation requires Windows privileges")
def test_sidecar_lock_rejects_symbolic_link(tmp_path: Path) -> None:
    from mewcode.locking import state_file_lock, state_lock_path

    home = tmp_path / "home"
    home.mkdir()
    data_path = tmp_path / "state.json"
    with patch.object(Path, "home", classmethod(lambda cls: home)):
        lock_path = state_lock_path(data_path)
        lock_path.parent.mkdir(parents=True)
        lock_path.symlink_to(tmp_path / "outside")
        with pytest.raises(OSError):
            with state_file_lock(data_path):
                pytest.fail("symbolic-link lock must not be acquired")
