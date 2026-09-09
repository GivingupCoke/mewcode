from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


class _SessionManager:
    def __init__(self, work_dir: str) -> None:
        self.work_dir = work_dir

    def cleanup(self) -> None:
        pass

    def create(self) -> SimpleNamespace:
        return SimpleNamespace(session_id="main-session")


class _SkillLoader:
    def __init__(self, work_dir: str) -> None:
        self.work_dir = work_dir

    def load_all(self) -> None:
        pass

    def get_catalog(self) -> list[tuple[str, str]]:
        return []


class _AgentLoader:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def load_all(self) -> None:
        pass

    def list_agents(self) -> list[tuple[str, str]]:
        return []


class _WorktreeManager:
    def __init__(self, *args, **kwargs) -> None:
        self.repo_root = kwargs.get("repo_root", "")

    def restore_session(self):
        return None


class _RootHistory:
    def __init__(self, *args, **kwargs) -> None:
        self.scoped_view = None

    def for_scope(self, scope_id: str):
        self.scoped_view = SimpleNamespace(scope_id=scope_id)
        return self.scoped_view


class _Widget:
    display = True
    placeholder = ""

    def update(self, *args, **kwargs) -> None:
        pass

    def load_history(self, *args, **kwargs) -> None:
        pass

    def focus(self) -> None:
        pass


def _patch_tui_provider_dependencies(monkeypatch, tmp_path: Path) -> None:
    import mewcode.app as app_module
    import mewcode.filehistory as filehistory_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_module, "SessionManager", _SessionManager)
    monkeypatch.setattr(app_module, "SkillLoader", _SkillLoader)
    monkeypatch.setattr(app_module, "AgentLoader", _AgentLoader)
    monkeypatch.setattr(app_module, "WorktreeManager", _WorktreeManager)
    monkeypatch.setattr(filehistory_module, "FileHistory", _RootHistory)
    monkeypatch.setattr(
        app_module.MewCodeApp,
        "_start_background_task",
        lambda self, *args, **kwargs: None,
    )
    monkeypatch.setattr(
        app_module.MewCodeApp,
        "_update_mode_label",
        lambda self: None,
    )


def test_tui_select_provider_binds_main_history_to_agent_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mewcode.app import MewCodeApp
    from mewcode.config import ProviderConfig

    _patch_tui_provider_dependencies(monkeypatch, tmp_path)
    provider = ProviderConfig(
        name="test",
        protocol="anthropic",
        base_url="https://example.invalid",
        model="test-model",
    )
    app = MewCodeApp([provider], max_iterations=73)
    app.run_worker = lambda awaitable, **kwargs: awaitable.close()
    app.query_one = lambda *args, **kwargs: _Widget()
    app.query = lambda *args, **kwargs: []
    app.client = MagicMock()
    monkeypatch.setattr("mewcode.app.create_client", lambda _provider: MagicMock())
    monkeypatch.setattr(
        "mewcode.langgraph_runtime.models.create_langchain_chat_model",
        lambda _provider: MagicMock(),
    )

    app._select_provider(provider)

    assert app.agent is not None
    assert app.agent.max_iterations == 73
    root_history = app.file_history
    expected_view = root_history.scoped_view
    assert expected_view is not None
    assert expected_view.scope_id == app.agent.execution_scope_id
    assert app.agent.file_history is expected_view
    assert app.registry.get("WriteFile").file_history is expected_view
    assert app.registry.get("EditFile").file_history is expected_view


def test_cli_history_helper_binds_agent_and_write_tools_to_one_view() -> None:
    from mewcode.filehistory import bind_agent_file_history
    from mewcode.tools import ToolRegistry
    from mewcode.tools.edit_file import EditFile
    from mewcode.tools.write_file import WriteFile

    scoped_view = object()
    root_history = MagicMock()
    root_history.for_scope.return_value = scoped_view
    agent = SimpleNamespace(
        execution_scope_id="agent-cli",
        file_history=None,
    )
    registry = ToolRegistry()
    registry.register(WriteFile())
    registry.register(EditFile())

    result = bind_agent_file_history(root_history, agent, registry)

    root_history.for_scope.assert_called_once_with("agent-cli")
    assert result is scoped_view
    assert agent.file_history is scoped_view
    assert registry.get("WriteFile").file_history is scoped_view
    assert registry.get("EditFile").file_history is scoped_view
