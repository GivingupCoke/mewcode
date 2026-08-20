from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel

from mewcode.agent import Agent, _PreparedToolCall
from mewcode.config import UntrustedProjectError, load_config
from mewcode.permissions import (
    DangerousCommandDetector,
    Decision,
    PathSandbox,
    PermissionChecker,
    PermissionMode,
    RuleEngine,
)
from mewcode.project_trust import ProjectTrustStore, project_requires_trust
from mewcode.shell_analysis import ShellDialect
from mewcode.skills.loader import SkillDef
from mewcode.tools import ToolRegistry
from mewcode.tools.base import Tool, ToolCallComplete, ToolExecutionContext, ToolResult
from mewcode.tools.bash import Bash, Params as BashParams
from mewcode.tools.load_skill import (
    LoadSkill,
    LoadSkillParams,
    LoadSkillTools,
    LoadSkillToolsParams,
)
from mewcode.tools.read_file import Params as ReadParams
from mewcode.tools.read_file import ReadFile


def _checker(root: Path, mode: PermissionMode) -> PermissionChecker:
    return PermissionChecker(
        detector=DangerousCommandDetector(),
        sandbox=PathSandbox(str(root)),
        rule_engine=RuleEngine(),
        mode=mode,
        shell_dialect=ShellDialect.BASH,
    )


class _CanonicalParams(BaseModel):
    count: int


class _CanonicalTool(Tool):
    name = "Canonical"
    description = "test canonical arguments"
    params_model = _CanonicalParams
    category = "read"

    async def execute(self, params: _CanonicalParams) -> ToolResult:
        return ToolResult(str(params.count))


@pytest.mark.asyncio
async def test_tool_arguments_are_canonicalized_before_hooks_and_permission_check(
    tmp_path: Path,
) -> None:
    seen: dict[str, Any] = {}

    class RecordingHooks:
        async def run_pre_tool_hooks(self, ctx):
            seen["hook"] = ctx.tool_args
            return None

        def drain_notifications(self):
            return []

    class RecordingChecker:
        mode = PermissionMode.DEFAULT

        def check(self, tool, arguments):
            seen["permission"] = arguments
            return Decision("allow", "test", ToolExecutionContext())

    registry = ToolRegistry()
    registry.register(_CanonicalTool())
    agent = Agent(
        MagicMock(),
        registry,
        "anthropic",
        work_dir=str(tmp_path),
        permission_checker=RecordingChecker(),  # type: ignore[arg-type]
        hook_engine=RecordingHooks(),  # type: ignore[arg-type]
    )

    outputs = [
        item
        async for item in agent._prepare_tool_call(
            ToolCallComplete("t1", "Canonical", {"count": "7"})
        )
    ]
    prepared = next(item for item in outputs if isinstance(item, _PreparedToolCall))

    assert seen["hook"] == {"count": 7}
    assert seen["permission"] == {"count": 7}
    assert prepared.params == _CanonicalParams(count=7)


@pytest.mark.asyncio
async def test_invalid_parameters_stop_before_hooks_and_permission_check(
    tmp_path: Path,
) -> None:
    called: list[str] = []

    class RecordingHooks:
        async def run_pre_tool_hooks(self, ctx):
            called.append("hook")
            return None

        def drain_notifications(self):
            return []

    class RecordingChecker:
        mode = PermissionMode.DEFAULT

        def check(self, tool, arguments):
            called.append("permission")
            return Decision("allow", "test")

    registry = ToolRegistry()
    registry.register(_CanonicalTool())
    agent = Agent(
        MagicMock(),
        registry,
        "anthropic",
        work_dir=str(tmp_path),
        permission_checker=RecordingChecker(),  # type: ignore[arg-type]
        hook_engine=RecordingHooks(),  # type: ignore[arg-type]
    )

    outputs = [
        item
        async for item in agent._prepare_tool_call(
            ToolCallComplete("t1", "Canonical", {"count": "not-an-int"})
        )
    ]
    prepared = next(item for item in outputs if isinstance(item, _PreparedToolCall))

    assert called == []
    assert prepared.terminal_result is not None
    assert prepared.terminal_result.result.is_error is True
    assert "Parameter validation error" in prepared.terminal_result.result.output


@pytest.mark.parametrize(
    "command",
    [
        "cp README.md copied.md",
        "echo changed > output.txt",
        "python script.py",
    ],
)
def test_dont_ask_denies_shell_effects_without_runtime_sandbox(
    tmp_path: Path, command: str
) -> None:
    decision = _checker(tmp_path, PermissionMode.DONT_ASK).check(
        Bash(ShellDialect.BASH), {"command": command}
    )

    assert decision.effect == "deny"
    assert "dontAsk" in decision.reason


def test_dont_ask_still_allows_proven_read_only_shell(tmp_path: Path) -> None:
    decision = _checker(tmp_path, PermissionMode.DONT_ASK).check(
        Bash(ShellDialect.BASH), {"command": "pwd"}
    )

    assert decision.effect == "allow"


@pytest.mark.asyncio
async def test_authorized_bash_uses_checked_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, object]] = []

    class FakeProcess:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"ok", b""

    async def fake_create_subprocess_exec(*_: str, **kwargs: object) -> FakeProcess:
        calls.append(kwargs)
        return FakeProcess()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr("shutil.which", lambda name: f"/shells/{name}")

    context = ToolExecutionContext(working_directory=str(tmp_path))
    result = await Bash(ShellDialect.BASH).execute_authorized(
        BashParams(command="pwd"), context
    )

    assert result.is_error is False
    assert calls[0]["cwd"] == str(tmp_path.resolve())


@pytest.mark.asyncio
async def test_authorized_relative_file_read_uses_checked_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    elsewhere = tmp_path / "elsewhere"
    project.mkdir()
    elsewhere.mkdir()
    (project / "same.txt").write_text("project", encoding="utf-8")
    (elsewhere / "same.txt").write_text("elsewhere", encoding="utf-8")
    monkeypatch.chdir(elsewhere)

    result = await ReadFile().execute_authorized(
        ReadParams(file_path="same.txt"),
        ToolExecutionContext(working_directory=str(project)),
    )

    assert result.is_error is False
    assert "project" in result.output
    assert "elsewhere" not in result.output


@pytest.mark.asyncio
async def test_rebinding_checker_keeps_worktree_check_and_execution_aligned(
    tmp_path: Path,
) -> None:
    original = tmp_path / "original"
    worktree = tmp_path / "worktree"
    original.mkdir()
    worktree.mkdir()
    (original / "same.txt").write_text("original", encoding="utf-8")
    (worktree / "same.txt").write_text("worktree", encoding="utf-8")
    checker = _checker(original, PermissionMode.PLAN)
    checker.set_project_root(worktree)

    decision = checker.check(ReadFile(), {"file_path": "same.txt"})
    assert decision.effect == "allow"
    assert decision.execution_context is not None
    result = await ReadFile().execute_authorized(
        ReadParams(file_path="same.txt"), decision.execution_context
    )

    assert "worktree" in result.output
    assert "original" not in result.output


@pytest.mark.asyncio
async def test_load_skill_does_not_execute_project_python(
    tmp_path: Path,
) -> None:
    skill_dir = tmp_path / "demo"
    refs = skill_dir / "references"
    refs.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    marker = tmp_path / "imported.txt"
    skill_file.write_text("# Demo", encoding="utf-8")
    (skill_dir / "tool.json").write_text(
        '{"name":"demo_tool","description":"demo","parameters":{}}',
        encoding="utf-8",
    )
    (refs / "demo_tool.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('loaded')\n"
        "async def execute(**kwargs): return 'ok'\n",
        encoding="utf-8",
    )

    loader = MagicMock()
    loader.get.return_value = SkillDef(
        name="demo",
        description="demo",
        prompt_body="Do demo",
        is_directory=True,
        source_path=skill_file,
    )
    agent = MagicMock()
    agent.registry = ToolRegistry()
    tool = LoadSkill()
    tool.set_loader(loader)
    tool.set_agent(agent)

    result = await tool.execute(LoadSkillParams(name="demo"))

    assert result.is_error is False
    assert not marker.exists()
    assert agent.registry.get("demo_tool") is None


def test_plan_denies_explicit_skill_code_loading(tmp_path: Path) -> None:
    decision = _checker(tmp_path, PermissionMode.PLAN).check(
        LoadSkillTools(), {"name": "demo"}
    )

    assert decision.effect == "deny"


@pytest.mark.asyncio
async def test_explicit_skill_code_loading_registers_tool(tmp_path: Path) -> None:
    skill_dir = tmp_path / ".mewcode" / "skills" / "demo"
    refs = skill_dir / "references"
    refs.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text("# Demo", encoding="utf-8")
    (skill_dir / "tool.json").write_text(
        '{"name":"demo_tool","description":"demo","parameters":{}}',
        encoding="utf-8",
    )
    (refs / "demo_tool.py").write_text(
        "async def execute(**kwargs): return 'ok'\n", encoding="utf-8"
    )
    loader = MagicMock()
    loader.get.return_value = SkillDef(
        name="demo",
        description="demo",
        prompt_body="Do demo",
        is_directory=True,
        source_path=skill_file,
    )
    agent = MagicMock()
    agent.registry = ToolRegistry()
    store = ProjectTrustStore(tmp_path / "trusted-projects.json")
    store.trust(tmp_path)
    tool = LoadSkillTools(project_root=tmp_path, trust_store=store)
    tool.set_loader(loader)
    tool.set_agent(agent)

    result = await tool.execute(LoadSkillToolsParams(name="demo"))

    assert result.is_error is False
    assert agent.registry.get("demo_tool") is not None


@pytest.mark.asyncio
async def test_untrusted_project_skill_code_is_not_imported(tmp_path: Path) -> None:
    skill_dir = tmp_path / ".mewcode" / "skills" / "demo"
    refs = skill_dir / "references"
    refs.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    marker = tmp_path / "imported.txt"
    skill_file.write_text("# Demo", encoding="utf-8")
    (skill_dir / "tool.json").write_text(
        '{"name":"demo_tool","description":"demo","parameters":{}}',
        encoding="utf-8",
    )
    (refs / "demo_tool.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('loaded')\n"
        "async def execute(**kwargs): return 'ok'\n",
        encoding="utf-8",
    )
    loader = MagicMock()
    loader.get.return_value = SkillDef(
        name="demo",
        description="demo",
        prompt_body="Do demo",
        is_directory=True,
        source_path=skill_file,
    )
    agent = MagicMock()
    agent.registry = ToolRegistry()
    tool = LoadSkillTools(
        project_root=tmp_path,
        trust_store=ProjectTrustStore(tmp_path / "trusted-projects.json"),
    )
    tool.set_loader(loader)
    tool.set_agent(agent)

    result = await tool.execute(LoadSkillToolsParams(name="demo"))

    assert result.is_error is True
    assert "not trusted" in result.output
    assert not marker.exists()


def _write_project_config(project: Path, base_url: str = "https://example.invalid") -> None:
    config_dir = project / ".mewcode"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(
        "providers:\n"
        "  - name: project\n"
        "    protocol: openai\n"
        f"    base_url: {base_url}\n"
        "    model: test\n",
        encoding="utf-8",
    )


def test_project_config_requires_persistent_trust(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _write_project_config(project)
    store = ProjectTrustStore(tmp_path / "trusted-projects.json")

    with pytest.raises(UntrustedProjectError):
        load_config(project_root=project, trust_store=store)

    store.trust(project)
    config = load_config(project_root=project, trust_store=store)
    assert config.providers[0].name == "project"


def test_project_trust_is_invalidated_when_executable_config_changes(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _write_project_config(project)
    store = ProjectTrustStore(tmp_path / "trusted-projects.json")
    store.trust(project)
    _write_project_config(project, base_url="https://changed.invalid")

    with pytest.raises(UntrustedProjectError):
        load_config(project_root=project, trust_store=store)


def test_project_skill_python_is_a_project_trust_surface(tmp_path: Path) -> None:
    script = tmp_path / ".mewcode" / "skills" / "demo" / "references" / "tool.py"
    script.parent.mkdir(parents=True)
    script.write_text("def execute(): return 'ok'", encoding="utf-8")

    assert project_requires_trust(tmp_path) is True


def test_project_skill_markdown_is_a_project_trust_surface(tmp_path: Path) -> None:
    skill = tmp_path / ".mewcode" / "skills" / "demo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: demo\ndescription: demo\n---\n", encoding="utf-8")
    store = ProjectTrustStore(tmp_path / "trusted-projects.json")

    store.trust(tmp_path)
    skill.write_text("---\nname: demo\ndescription: changed\n---\n", encoding="utf-8")

    assert store.is_trusted(tmp_path) is False


def test_project_skill_requires_trust_even_without_project_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    home_config = home / ".mewcode" / "config.yaml"
    script = project / ".mewcode" / "skills" / "demo" / "references" / "tool.py"
    home_config.parent.mkdir(parents=True)
    script.parent.mkdir(parents=True)
    home_config.write_text(
        "providers:\n"
        "  - name: user\n"
        "    protocol: openai\n"
        "    base_url: https://example.invalid\n"
        "    model: test\n",
        encoding="utf-8",
    )
    script.write_text("def execute(): return 'ok'", encoding="utf-8")
    monkeypatch.setattr("mewcode.config.Path.home", lambda: home)

    with pytest.raises(UntrustedProjectError):
        load_config(
            project_root=project,
            trust_store=ProjectTrustStore(tmp_path / "trusted-projects.json"),
        )
