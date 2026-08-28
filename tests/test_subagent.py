# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

"""SubAgent 系统的测试（第 12 章）。"""

from __future__ import annotations

import asyncio
import textwrap
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mewcode.agents.parser import AgentDef, AgentParseError, parse_agent_file, parse_frontmatter
from mewcode.agents.loader import AgentLoader
from mewcode.agents.tool_filter import (
    ALL_AGENT_DISALLOWED_TOOLS,
    ASYNC_AGENT_ALLOWED_TOOLS,
    resolve_agent_tools,
)
from mewcode.agents.fork import (
    FORK_BOILERPLATE_TAG,
    ForkError,
    build_forked_messages,
)
from mewcode.agents.trace import TraceManager, TraceNode
from mewcode.agents.task_manager import BackgroundTask, TaskManager
from mewcode.agents.notification import format_task_notification, inject_task_notifications
from mewcode.conversation import ConversationManager, Message, ToolResultBlock, ToolUseBlock
from mewcode.tools import ToolRegistry
from mewcode.tools.base import Tool, ToolResult

# =====================================================================
# 辅助函数
# =====================================================================

class DummyTool(Tool):
    params_model = MagicMock

    def __init__(self, name: str, category: str = "read"):
        self.name = name
        self.description = f"Dummy {name}"
        self.category = category
        self.is_concurrency_safe = True
        self.is_system_tool = False

    def get_schema(self):
        return {"name": self.name, "description": self.description, "input_schema": {}}

    async def execute(self, params):
        return ToolResult(output=f"{self.name} executed")

def make_registry(*tool_names: str) -> ToolRegistry:
    reg = ToolRegistry()
    for name in tool_names:
        reg.register(DummyTool(name))
    return reg

def make_agent_md(
    name: str = "test-agent",
    description: str = "A test agent",
    body: str = "You are a test agent.",
    **extra_fields: str,
) -> str:
    lines = [f"name: {name}", f"description: {description}"]
    for k, v in extra_fields.items():
        lines.append(f"{k}: {v}")
    frontmatter = "\n".join(lines)
    return f"---\n{frontmatter}\n---\n\n{body}"

# =====================================================================
# 1. Agent 定义解析
# =====================================================================

class TestAgentParser:
    def test_parse_valid_agent(self, tmp_path: Path):
        md = make_agent_md(
            name="security-reviewer",
            description="Security review agent",
            model="haiku",
            maxTurns="20",
        )
        f = tmp_path / "security-reviewer.md"
        f.write_text(md)
        agent_def = parse_agent_file(f)
        assert agent_def.agent_type == "security-reviewer"
        assert agent_def.when_to_use == "Security review agent"
        assert agent_def.model == "haiku"
        assert agent_def.max_turns == 20
        assert agent_def.system_prompt == "You are a test agent."

    def test_parse_missing_name(self, tmp_path: Path):
        f = tmp_path / "bad.md"
        f.write_text("---\ndescription: test\n---\nbody")
        with pytest.raises(AgentParseError, match="name"):
            parse_agent_file(f)

    def test_parse_missing_description(self, tmp_path: Path):
        f = tmp_path / "bad.md"
        f.write_text("---\nname: test\n---\nbody")
        with pytest.raises(AgentParseError, match="description"):
            parse_agent_file(f)

    def test_parse_invalid_model(self, tmp_path: Path):
        f = tmp_path / "bad.md"
        f.write_text("---\nname: t\ndescription: t\nmodel: gpt-4\n---\nbody")
        with pytest.raises(AgentParseError, match="model"):
            parse_agent_file(f)

    def test_parse_invalid_permission_mode(self, tmp_path: Path):
        f = tmp_path / "bad.md"
        f.write_text("---\nname: t\ndescription: t\npermissionMode: yolo\n---\nbody")
        with pytest.raises(AgentParseError, match="permissionMode"):
            parse_agent_file(f)

    def test_parse_invalid_max_turns(self, tmp_path: Path):
        f = tmp_path / "bad.md"
        f.write_text("---\nname: t\ndescription: t\nmaxTurns: -5\n---\nbody")
        with pytest.raises(AgentParseError, match="maxTurns"):
            parse_agent_file(f)

    def test_parse_bad_yaml(self, tmp_path: Path):
        f = tmp_path / "bad.md"
        f.write_text("---\n: :\n---\nbody")
        with pytest.raises(AgentParseError):
            parse_agent_file(f)

    def test_parse_no_frontmatter(self, tmp_path: Path):
        f = tmp_path / "bad.md"
        f.write_text("just text no frontmatter")
        with pytest.raises(AgentParseError, match="frontmatter"):
            parse_agent_file(f)

    def test_parse_disallowed_tools(self, tmp_path: Path):
        md = textwrap.dedent("""\
        ---
        name: reader
        description: Read-only agent
        disallowedTools:
          - EditFile
          - WriteFile
          - Bash
        ---
        Read only.
        """)
        f = tmp_path / "reader.md"
        f.write_text(md)
        agent_def = parse_agent_file(f)
        assert agent_def.disallowed_tools == ["EditFile", "WriteFile", "Bash"]

    def test_parse_default_values(self, tmp_path: Path):
        md = make_agent_md()
        f = tmp_path / "default.md"
        f.write_text(md)
        agent_def = parse_agent_file(f)
        assert agent_def.model == "inherit"
        assert agent_def.max_turns == 50
        assert agent_def.permission_mode == "default"
        assert agent_def.background is False
        assert agent_def.tools == []
        assert agent_def.disallowed_tools == []

    def test_frontmatter_parse(self):
        raw = "---\nname: x\ndescription: y\n---\nbody text"
        meta, body = parse_frontmatter(raw)
        assert meta == {"name": "x", "description": "y"}
        assert body == "body text"

    def test_valid_permission_modes(self, tmp_path: Path):
        for mode in ("default", "acceptEdits", "dontAsk"):
            f = tmp_path / f"{mode}.md"
            f.write_text(f"---\nname: t\ndescription: t\npermissionMode: {mode}\n---\nbody")
            agent_def = parse_agent_file(f)
            assert agent_def.permission_mode == mode

    def test_valid_models(self, tmp_path: Path):
        for model in ("inherit", "haiku", "sonnet", "opus"):
            f = tmp_path / f"{model}.md"
            f.write_text(f"---\nname: t\ndescription: t\nmodel: {model}\n---\nbody")
            agent_def = parse_agent_file(f)
            assert agent_def.model == model

# =====================================================================
# 2. Agent 加载器
# =====================================================================

class TestAgentLoader:
    def test_load_builtins(self, tmp_path: Path):
        loader = AgentLoader(str(tmp_path))
        agents = loader.load_all()
        assert "Explore" in agents
        assert "Plan" in agents
        assert "general-purpose" in agents
        assert agents["Explore"].model == "haiku"
        assert agents["Explore"].max_turns == 30

    def test_verification_disabled_by_default(self, tmp_path: Path):
        loader = AgentLoader(str(tmp_path), enable_verification=False)
        agents = loader.load_all()
        assert "Verification" not in agents

    def test_verification_enabled(self, tmp_path: Path):
        loader = AgentLoader(str(tmp_path), enable_verification=True)
        agents = loader.load_all()
        assert "Verification" in agents

    def test_project_overrides_builtin(self, tmp_path: Path):
        agents_dir = tmp_path / ".mewcode" / "agents"
        agents_dir.mkdir(parents=True)
        custom_md = make_agent_md(
            name="Explore",
            description="Custom Explore",
            body="Custom system prompt.",
        )
        (agents_dir / "explore.md").write_text(custom_md)

        loader = AgentLoader(str(tmp_path))
        agents = loader.load_all()
        assert agents["Explore"].when_to_use == "Custom Explore"
        assert agents["Explore"].source == "project"

    def test_get_returns_agent(self, tmp_path: Path):
        loader = AgentLoader(str(tmp_path))
        loader.load_all()
        explore = loader.get("Explore")
        assert explore is not None
        assert explore.agent_type == "Explore"

    def test_get_unknown_returns_none(self, tmp_path: Path):
        loader = AgentLoader(str(tmp_path))
        loader.load_all()
        assert loader.get("nonexistent") is None

    def test_get_discovers_agent_added_after_initial_load(self, tmp_path: Path):
        loader = AgentLoader(str(tmp_path))
        loader.load_all()
        agents_dir = tmp_path / ".mewcode" / "agents"
        agents_dir.mkdir(parents=True)
        (agents_dir / "later.md").write_text(
            make_agent_md(name="later", description="Added later")
        )

        agent = loader.get("later")

        assert agent is not None
        assert agent.when_to_use == "Added later"

    def test_get_project_agent_added_later_overrides_user_and_deletion_falls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        user_agents = tmp_path / "user-agents"
        user_agents.mkdir()
        user_agent = user_agents / "explore.md"
        user_agent.write_text(
            make_agent_md(name="Explore", description="User Explore")
        )
        monkeypatch.setattr("mewcode.agents.loader.USER_AGENTS_DIR", str(user_agents))
        loader = AgentLoader(str(tmp_path))
        loader.load_all()
        original = loader.get("Explore")
        assert original is not None
        assert original.when_to_use == "User Explore"
        assert original.source == "user"

        agents_dir = tmp_path / ".mewcode" / "agents"
        agents_dir.mkdir(parents=True)
        project_agent = agents_dir / "explore.md"
        project_agent.write_text(
            make_agent_md(name="Explore", description="Project Explore")
        )

        overridden = loader.get("Explore")
        assert overridden is not None
        assert overridden.when_to_use == "Project Explore"
        assert overridden.source == "project"

        project_agent.unlink()
        fallback = loader.get("Explore")
        assert fallback is not None
        assert fallback.when_to_use == original.when_to_use
        assert fallback.source == "user"

    def test_frontmatter_rename_at_same_path_overrides_user_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        user_agents = tmp_path / "user-agents"
        user_agents.mkdir()
        (user_agents / "explore.md").write_text(
            make_agent_md(name="Explore", description="User Explore")
        )
        monkeypatch.setattr("mewcode.agents.loader.USER_AGENTS_DIR", str(user_agents))
        project_agents = tmp_path / ".mewcode" / "agents"
        project_agents.mkdir(parents=True)
        project_file = project_agents / "unchanged.md"
        project_file.write_text(
            make_agent_md(name="project-old", description="Old project")
        )
        loader = AgentLoader(str(tmp_path))
        loader.load_all()
        assert loader.get("Explore").when_to_use == "User Explore"

        project_file.write_text(
            make_agent_md(name="Explore", description="Renamed project")
        )

        renamed = loader.get("Explore")
        assert renamed.when_to_use == "Renamed project"
        assert renamed.source == "project"

    def test_get_drops_deleted_agent_from_cache(self, tmp_path: Path):
        agents_dir = tmp_path / ".mewcode" / "agents"
        agents_dir.mkdir(parents=True)
        agent_file = agents_dir / "temporary.md"
        agent_file.write_text(make_agent_md(name="temporary"))
        loader = AgentLoader(str(tmp_path))
        loader.load_all()
        agent_file.unlink()

        assert loader.get("temporary") is None

    def test_get_reindexes_agent_after_file_and_frontmatter_rename(self, tmp_path: Path):
        agents_dir = tmp_path / ".mewcode" / "agents"
        agents_dir.mkdir(parents=True)
        old_file = agents_dir / "old.md"
        old_file.write_text(make_agent_md(name="old"))
        loader = AgentLoader(str(tmp_path))
        loader.load_all()
        new_file = old_file.rename(agents_dir / "new.md")
        new_file.write_text(make_agent_md(name="new"))

        assert loader.get("old") is None
        assert loader.get("new") is not None

    def test_list_agents(self, tmp_path: Path):
        loader = AgentLoader(str(tmp_path))
        loader.load_all()
        agent_list = loader.list_agents()
        names = [name for name, _ in agent_list]
        assert "Explore" in names
        assert "Plan" in names
        assert "general-purpose" in names

    def test_hot_reload(self, tmp_path: Path):
        agents_dir = tmp_path / ".mewcode" / "agents"
        agents_dir.mkdir(parents=True)
        f = agents_dir / "custom.md"
        f.write_text(make_agent_md(name="custom", description="v1"))

        loader = AgentLoader(str(tmp_path))
        loader.load_all()
        assert loader.get("custom").when_to_use == "v1"

        f.write_text(make_agent_md(name="custom", description="v2"))
        assert loader.get("custom").when_to_use == "v2"

    def test_hot_reload_falls_back_to_last_valid_agent_then_recovers(
        self, tmp_path: Path
    ):
        agents_dir = tmp_path / ".mewcode" / "agents"
        agents_dir.mkdir(parents=True)
        agent_file = agents_dir / "custom.md"
        agent_file.write_text(make_agent_md(name="custom", description="v1"))
        loader = AgentLoader(str(tmp_path))
        loader.load_all()
        assert loader.get("custom").when_to_use == "v1"

        agent_file.write_text("broken content without frontmatter", encoding="utf-8")
        cached = loader.get("custom")
        assert cached is not None
        assert cached.when_to_use == "v1"

        agent_file.write_text(make_agent_md(name="custom", description="v2"))
        recovered = loader.get("custom")
        assert recovered is not None
        assert recovered.when_to_use == "v2"

    def test_bad_file_skipped(self, tmp_path: Path):
        agents_dir = tmp_path / ".mewcode" / "agents"
        agents_dir.mkdir(parents=True)
        (agents_dir / "bad.md").write_text("no frontmatter")
        (agents_dir / "good.md").write_text(
            make_agent_md(name="good", description="ok")
        )

        loader = AgentLoader(str(tmp_path))
        agents = loader.load_all()
        assert "good" in agents
        assert "bad" not in agents

# =====================================================================
# 3. 工具过滤
# =====================================================================

class TestToolFilter:

    def test_global_disallowed(self):
        reg = make_registry("ReadFile", "Agent", "Bash", "AskUserQuestion")
        definition = AgentDef(
            agent_type="test", when_to_use="test", source="builtin"
        )
        filtered = resolve_agent_tools(reg, definition)
        names = {t.name for t in filtered.list_tools()}
        assert "Agent" not in names
        assert "AskUserQuestion" not in names
        assert "ReadFile" in names
        assert "Bash" in names

    def test_disallowed_tools_in_definition(self):
        reg = make_registry("ReadFile", "EditFile", "WriteFile", "Bash", "Grep")
        definition = AgentDef(
            agent_type="test",
            when_to_use="test",
            disallowed_tools=["EditFile", "WriteFile", "Bash"],
            source="builtin",
        )
        filtered = resolve_agent_tools(reg, definition)
        names = {t.name for t in filtered.list_tools()}
        assert names == {"ReadFile", "Grep"}

    def test_tools_whitelist(self):
        reg = make_registry("ReadFile", "EditFile", "WriteFile", "Bash", "Grep")
        definition = AgentDef(
            agent_type="test",
            when_to_use="test",
            tools=["ReadFile", "Grep"],
            source="builtin",
        )
        filtered = resolve_agent_tools(reg, definition)
        names = {t.name for t in filtered.list_tools()}
        assert names == {"ReadFile", "Grep"}

    def test_background_whitelist(self):
        reg = make_registry("ReadFile", "EditFile", "WriteFile", "Bash", "Grep", "Agent", "SomeOtherTool")
        definition = AgentDef(
            agent_type="test", when_to_use="test", source="builtin"
        )
        filtered = resolve_agent_tools(reg, definition, is_background=True)
        names = {t.name for t in filtered.list_tools()}
        assert "Agent" not in names
        assert "SomeOtherTool" not in names
        for name in names:
            assert name in ASYNC_AGENT_ALLOWED_TOOLS

    def test_combined_whitelist_and_blacklist(self):
        reg = make_registry("ReadFile", "EditFile", "WriteFile", "Bash", "Grep")
        definition = AgentDef(
            agent_type="test",
            when_to_use="test",
            tools=["ReadFile", "EditFile", "Grep"],
            disallowed_tools=["EditFile"],
            source="builtin",
        )
        filtered = resolve_agent_tools(reg, definition)
        names = {t.name for t in filtered.list_tools()}
        assert names == {"ReadFile", "Grep"}

    def test_custom_agent_extra_restrictions(self):
        reg = make_registry("ReadFile", "EnterPlanMode", "ExitPlanMode")
        definition = AgentDef(
            agent_type="test", when_to_use="test", source="project"
        )
        filtered = resolve_agent_tools(reg, definition)
        names = {t.name for t in filtered.list_tools()}
        assert "EnterPlanMode" not in names
        assert "ExitPlanMode" not in names
        assert "ReadFile" in names

    def test_builtin_no_custom_restrictions(self):
        # EnterPlanMode 现在已归入 ALL_AGENT_DISALLOWED（与 Go 版本保持一致），
        # 所以应当用一个只在 CUSTOM 而不在 ALL 中的工具，来验证内置 agent
        # 会跳过 custom 这一层。由于 Go 版本会把 ALL 克隆进 CUSTOM，
        # 这里只验证内置 agent 仍然能拿到正常的工具。
        reg = make_registry("ReadFile", "Bash", "Grep")
        definition = AgentDef(
            agent_type="test", when_to_use="test", source="builtin"
        )
        filtered = resolve_agent_tools(reg, definition)
        names = {t.name for t in filtered.list_tools()}
        assert "ReadFile" in names
        assert "Bash" in names

# =====================================================================
# 4. Fork 模式
# =====================================================================

class TestForkMode:
    def test_basic_fork(self):
        conv = ConversationManager()
        conv.add_user_message("Hello")
        conv.add_assistant_message("Hi there!")
        conv.add_user_message("Do something")

        forked = build_forked_messages(conv, "Write tests")
        messages = forked.history
        assert len(messages) == 4  # 3 条原始消息 + 1 条 fork 任务
        assert FORK_BOILERPLATE_TAG in messages[-1].content
        assert "Write tests" in messages[-1].content

    def test_fork_preserves_history(self):
        conv = ConversationManager()
        conv.add_user_message("msg1")
        conv.add_assistant_message("resp1")
        conv.add_user_message("msg2")
        conv.add_assistant_message("resp2")

        forked = build_forked_messages(conv, "task")
        assert forked.history[0].content == "msg1"
        assert forked.history[1].content == "resp1"
        assert forked.history[2].content == "msg2"
        assert forked.history[3].content == "resp2"

    def test_fork_wraps_pending_tool_use(self):
        conv = ConversationManager()
        conv.add_user_message("Hello")
        conv.add_assistant_message(
            "Let me check",
            [ToolUseBlock(tool_use_id="tu1", tool_name="ReadFile", arguments={"file_path": "x"})],
        )

        forked = build_forked_messages(conv, "task")
        # 应当包含：user、assistant+tool_use、占位的 tool_result、fork 任务
        assert len(forked.history) == 4
        placeholder = forked.history[2]
        assert placeholder.role == "user"
        assert len(placeholder.tool_results) == 1
        assert placeholder.tool_results[0].tool_use_id == "tu1"
        assert placeholder.tool_results[0].content == "interrupted"

    def test_no_double_fork(self):
        conv = ConversationManager()
        conv.add_user_message(f"test {FORK_BOILERPLATE_TAG}")
        with pytest.raises(ForkError, match="Cannot fork"):
            build_forked_messages(conv, "task")

    def test_fork_is_deep_copy(self):
        conv = ConversationManager()
        conv.add_user_message("original")

        forked = build_forked_messages(conv, "task")
        forked.add_user_message("extra")
        assert len(conv.history) == 1
        assert len(forked.history) == 3  # 原始消息 + fork 任务 + 额外消息

# =====================================================================
# 5. Trace 管理器
# =====================================================================

class TestTraceManager:
    def test_create_node(self):
        tm = TraceManager()
        node = tm.create("Explore", parent_id="parent1", trace_id="trace1")
        assert node.agent_type == "Explore"
        assert node.parent_id == "parent1"
        assert node.trace_id == "trace1"
        assert node.status == "running"

    def test_auto_trace_id(self):
        tm = TraceManager()
        node = tm.create("test")
        assert node.trace_id is not None
        assert len(node.trace_id) > 0

    def test_update_tokens(self):
        tm = TraceManager()
        node = tm.create("test")
        tm.update(node.agent_id, input_tokens=100, output_tokens=50)
        updated = tm.get(node.agent_id)
        assert updated.input_tokens == 100
        assert updated.output_tokens == 50

    def test_complete(self):
        tm = TraceManager()
        node = tm.create("test")
        tm.complete(node.agent_id, "completed")
        updated = tm.get(node.agent_id)
        assert updated.status == "completed"
        assert updated.end_time is not None

    def test_get_tree(self):
        tm = TraceManager()
        n1 = tm.create("agent1", trace_id="trace-x")
        n2 = tm.create("agent2", parent_id=n1.agent_id, trace_id="trace-x")
        n3 = tm.create("agent3", trace_id="trace-y")

        tree = tm.get_tree("trace-x")
        ids = {n.agent_id for n in tree}
        assert n1.agent_id in ids
        assert n2.agent_id in ids
        assert n3.agent_id not in ids

    def test_get_total_tokens(self):
        tm = TraceManager()
        n1 = tm.create("a1", trace_id="t1")
        n2 = tm.create("a2", trace_id="t1")
        tm.update(n1.agent_id, input_tokens=100, output_tokens=50)
        tm.update(n2.agent_id, input_tokens=200, output_tokens=80)

        total_in, total_out = tm.get_total_tokens("t1")
        assert total_in == 300
        assert total_out == 130

    def test_get_nonexistent(self):
        tm = TraceManager()
        assert tm.get("nope") is None

    def test_update_nonexistent_is_noop(self):
        tm = TraceManager()
        tm.update("nope", input_tokens=100)

    def test_complete_nonexistent_is_noop(self):
        tm = TraceManager()
        tm.complete("nope", "failed")

# =====================================================================
# 6. 任务管理器
# =====================================================================

class TestTaskManager:
    @pytest.fixture
    def mock_agent(self):
        agent = MagicMock()
        agent.total_input_tokens = 100
        agent.total_output_tokens = 50
        agent.run_to_completion = AsyncMock(return_value="task done")
        # 普通（非团队）subagent：team_name 为空，否则 _run_background 会进入
        # 团队空闲循环（每秒一轮、最多 60 次），后台任务永远走不到 finally 的
        # notify_queue.put，poll_completed 便收不到完成通知。
        agent.team_name = ""
        agent._team_manager = None
        return agent

    @pytest.mark.asyncio
    async def test_launch_and_complete(self, mock_agent):
        tm = TaskManager()
        task_id = tm.launch(mock_agent, "do something", name="test-task")
        assert task_id is not None

        bg = tm.get(task_id)
        assert bg is not None
        assert bg.name == "test-task"
        assert bg.status == "running"

        # 等待任务完成
        await asyncio.sleep(0.1)
        bg = tm.get(task_id)
        assert bg.status == "completed"
        assert bg.result == "task done"

    @pytest.mark.asyncio
    async def test_poll_completed(self, mock_agent):
        tm = TaskManager()
        task_id = tm.launch(mock_agent, "do something")
        await asyncio.sleep(0.1)

        completed = tm.poll_completed()
        assert len(completed) == 1
        assert completed[0].id == task_id

        # 第二次轮询返回空
        assert tm.poll_completed() == []

    @pytest.mark.asyncio
    async def test_cancel(self, mock_agent):
        async def long_running(*a, **kw):
            await asyncio.sleep(10)
            return "done"

        mock_agent.run_to_completion = long_running
        tm = TaskManager()
        task_id = tm.launch(mock_agent, "long task")
        await asyncio.sleep(0.1)

        assert tm.cancel(task_id) is True
        await asyncio.sleep(0.2)

        bg = tm.get(task_id)
        assert bg.status == "cancelled"

    @pytest.mark.asyncio
    async def test_failed_task(self):
        agent = MagicMock()
        agent.total_input_tokens = 0
        agent.total_output_tokens = 0
        agent.run_to_completion = AsyncMock(side_effect=RuntimeError("boom"))

        tm = TaskManager()
        task_id = tm.launch(agent, "will fail")
        await asyncio.sleep(0.1)

        bg = tm.get(task_id)
        assert bg.status == "failed"
        assert "boom" in bg.result

    @pytest.mark.asyncio
    async def test_list_tasks(self, mock_agent):
        tm = TaskManager()
        tm.launch(mock_agent, "task1", name="t1")
        tm.launch(mock_agent, "task2", name="t2")
        tasks = tm.list_tasks()
        assert len(tasks) == 2
        names = {t.name for t in tasks}
        assert names == {"t1", "t2"}
        await asyncio.sleep(0.1)  # 让后台任务跑完

    def test_cancel_nonexistent(self):
        tm = TaskManager()
        assert tm.cancel("nope") is False

# =====================================================================
# 7. 通知
# =====================================================================

class TestNotification:
    def test_format_notification(self):
        bg = BackgroundTask(
            id="abc123",
            name="test-agent",
            agent=MagicMock(),
            task="do stuff",
            status="completed",
            result="All done!",
            start_time=100.0,
            end_time=130.0,
        )
        text = format_task_notification(bg)
        assert "<task-notification>" in text
        assert "abc123" in text
        assert "test-agent" in text
        assert "completed" in text
        assert "All done!" in text
        assert "</task-notification>" in text

    def test_truncate_long_result(self):
        bg = BackgroundTask(
            id="x",
            name="long",
            agent=MagicMock(),
            task="t",
            status="completed",
            result="x" * 10000,
            start_time=100.0,
            end_time=105.0,
        )
        text = format_task_notification(bg)
        assert "truncated" in text

    def test_inject_notifications(self):
        conv = ConversationManager()
        bg1 = BackgroundTask(
            id="t1", name="a1", agent=MagicMock(), task="t",
            status="completed", result="r1",
            start_time=100.0, end_time=105.0,
        )
        bg2 = BackgroundTask(
            id="t2", name="a2", agent=MagicMock(), task="t",
            status="failed", result="r2",
            start_time=100.0, end_time=110.0,
        )
        inject_task_notifications(conv, [bg1, bg2])
        assert len(conv.history) == 2
        assert conv.history[0].role == "user"
        assert "<task-notification>" in conv.history[0].content
        assert "t1" in conv.history[0].content
        assert "t2" in conv.history[1].content

# =====================================================================
# 8. 配置
# =====================================================================

class TestConfig:
    def test_enable_fork_default(self, tmp_path: Path):
        from mewcode.config import load_config
        cfg = tmp_path / "config.yaml"
        cfg.write_text(textwrap.dedent("""\
        providers:
          - name: test
            protocol: anthropic
            base_url: https://api.example.com
            model: claude-3
        """))
        config = load_config(cfg)
        assert config.enable_fork is False
        assert config.enable_verification_agent is False

    def test_enable_fork_true(self, tmp_path: Path):
        from mewcode.config import load_config
        cfg = tmp_path / "config.yaml"
        cfg.write_text(textwrap.dedent("""\
        providers:
          - name: test
            protocol: anthropic
            base_url: https://api.example.com
            model: claude-3
        enable_fork: true
        enable_verification_agent: true
        """))
        config = load_config(cfg)
        assert config.enable_fork is True
        assert config.enable_verification_agent is True

# =====================================================================
# 9. 权限模式
# =====================================================================

class TestPermissionMode:
    def test_dont_ask_mode(self):
        from mewcode.permissions.modes import PermissionMode, mode_decide
        assert PermissionMode.DONT_ASK.value == "dontAsk"
        assert mode_decide(PermissionMode.DONT_ASK, "read") == "allow"
        assert mode_decide(PermissionMode.DONT_ASK, "write") == "allow"
        assert mode_decide(PermissionMode.DONT_ASK, "command") == "allow"

# =====================================================================
# 10. AgentTool 参数
# =====================================================================

class TestAgentToolParams:
    def test_required_fields(self):
        from mewcode.tools.agent_tool import AgentToolParams
        params = AgentToolParams(prompt="do this", description="test")
        assert params.prompt == "do this"
        assert params.subagent_type == "general-purpose"
        assert params.context_mode == "fresh"
        assert params.run_in_background is False

    def test_context_mode_schema_is_explicit(self):
        from mewcode.tools.agent_tool import AgentToolParams

        schema = AgentToolParams.model_json_schema()
        properties = schema["properties"]
        expected_descriptions = {
            "prompt",
            "description",
            "subagent_type",
            "context_mode",
            "model",
            "run_in_background",
            "name",
            "isolation",
            "team_name",
        }
        assert expected_descriptions == properties.keys()
        for field_name in expected_descriptions:
            assert properties[field_name]["description"].strip()
        assert properties["subagent_type"]["default"] == "general-purpose"
        assert properties["context_mode"]["default"] == "fresh"
        assert "fresh" in properties["context_mode"]["description"]
        assert "fork" in properties["context_mode"]["description"]
        assert schema["additionalProperties"] is False

    @pytest.mark.parametrize(
        "overrides",
        [
            {"subagent_type": ""},
            {"subagent_type": None},
            {"fork": True},
            {"context_mode": "clone"},
            {"isolation": "shared"},
        ],
    )
    def test_rejects_invalid_or_legacy_fields(self, overrides):
        from pydantic import ValidationError

        from mewcode.tools.agent_tool import AgentToolParams

        payload = {"prompt": "do", "description": "test"}
        payload.update(overrides)
        with pytest.raises(ValidationError):
            AgentToolParams(**payload)

    def test_optional_fields(self):
        from mewcode.tools.agent_tool import AgentToolParams
        params = AgentToolParams(
            prompt="do",
            description="test",
            subagent_type="Explore",
            model="haiku",
            run_in_background=True,
            name="my-agent",
            isolation="worktree",
        )
        assert params.subagent_type == "Explore"
        assert params.model == "haiku"
        assert params.run_in_background is True
        assert params.name == "my-agent"
        assert params.isolation == "worktree"

    @pytest.mark.asyncio
    async def test_named_role_fork_uses_parent_context_and_background_task(
        self, tmp_path: Path
    ):
        from mewcode.context import create_replacement_state
        from mewcode.permissions import PermissionMode
        from mewcode.shell_analysis import ShellDialect
        from mewcode.tools.agent_tool import AgentTool, AgentToolParams

        definition = AgentDef(
            agent_type="Explore",
            when_to_use="explore",
            permission_mode="default",
            system_prompt="ROLE_INSTRUCTIONS_UNIQUE",
            tools=["ReadFile"],
            disallowed_tools=["Bash"],
        )
        loader = MagicMock()
        loader.get.return_value = definition
        parent = MagicMock()
        parent.permission_mode = PermissionMode.DEFAULT
        parent.permission_checker.shell_dialect = ShellDialect.BASH
        parent.permission_checker.mcp_policy = None
        parent.permission_checker.sandbox_manager = None
        parent.registry = make_registry("ReadFile", "Bash")
        parent._full_registry = None
        parent.protocol = "anthropic"
        parent.work_dir = str(tmp_path)
        parent.max_iterations = 10
        parent.context_window = 1000
        parent.hook_engine = None
        parent.task_supervisor = None
        parent.agent_id = "parent"
        parent.trace_id = "trace"
        parent.client = MagicMock()
        parent.replacement_state = create_replacement_state()
        parent.replacement_state.seen_ids.add("parent-tool")
        parent.replacement_state.replacements["parent-tool"] = "parent-value"
        parent._current_conversation = ConversationManager()
        parent._current_conversation.add_user_message("earlier context")

        task_manager = MagicMock()
        task_manager.launch.return_value = "task-1"
        trace_manager = MagicMock()
        trace_manager.create.return_value = MagicMock(agent_id="child")
        captured: dict[str, object] = {}

        class FakeAgent:
            def __init__(self, **kwargs):
                captured["agent"] = self
                captured["registry"] = kwargs["registry"]
                self.replacement_state = create_replacement_state()
                self.parent_id = None
                self.trace_id = None
                self.agent_id = "child"
                self.total_input_tokens = 0
                self.total_output_tokens = 0

        tool = AgentTool(
            agent_loader=loader,
            task_manager=task_manager,
            trace_manager=trace_manager,
            parent_agent=parent,
            enable_fork=True,
        )
        tool._select_llm = MagicMock(return_value=MagicMock())

        with patch("mewcode.agent.Agent", FakeAgent):
            result = await tool.execute(
                AgentToolParams(
                    prompt="inspect the earlier result",
                    description="inspect",
                    subagent_type="Explore",
                    context_mode="fork",
                )
            )

        assert result.is_error is False
        assert "Context: fork" in result.output
        task_manager.launch.assert_called_once()
        launch_kwargs = task_manager.launch.call_args.kwargs
        assert launch_kwargs["task"] == ""
        fork_conversation = launch_kwargs["fork_conversation"]
        assert fork_conversation is not None
        assert "earlier context" in fork_conversation.history[0].content
        assert "inspect the earlier result" in fork_conversation.history[-1].content
        fork_text = chr(10).join(
            message.content for message in fork_conversation.history
        )
        assert "ROLE_INSTRUCTIONS_UNIQUE" in fork_text
        assert [tool.name for tool in captured["registry"].list_tools()] == ["ReadFile"]
        assert captured["agent"].replacement_state is not parent.replacement_state
        assert captured["agent"].replacement_state.seen_ids == {"parent-tool"}
        assert captured["agent"].replacement_state.replacements == {
            "parent-tool": "parent-value"
        }
        captured["agent"].replacement_state.seen_ids.add("child-tool")
        captured["agent"].replacement_state.replacements["parent-tool"] = "child-value"
        assert "child-tool" not in parent.replacement_state.seen_ids
        assert parent.replacement_state.replacements["parent-tool"] == "parent-value"

    @pytest.mark.asyncio
    async def test_fresh_role_runs_inline_even_when_fork_enabled(self, tmp_path: Path):
        from mewcode.context import create_replacement_state
        from mewcode.permissions import PermissionMode
        from mewcode.shell_analysis import ShellDialect
        from mewcode.tools.agent_tool import AgentTool, AgentToolParams

        definition = AgentDef(
            agent_type="Explore",
            when_to_use="explore",
            permission_mode="default",
            system_prompt="TEAM_ROLE_INSTRUCTIONS_UNIQUE",
        )
        loader = MagicMock()
        loader.get.return_value = definition
        parent = MagicMock()
        parent.permission_mode = PermissionMode.DEFAULT
        parent.permission_checker.shell_dialect = ShellDialect.BASH
        parent.permission_checker.mcp_policy = None
        parent.permission_checker.sandbox_manager = None
        parent.registry = make_registry("ReadFile")
        parent._full_registry = None
        parent.protocol = "anthropic"
        parent.work_dir = str(tmp_path)
        parent.max_iterations = 10
        parent.context_window = 1000
        parent.hook_engine = None
        parent.task_supervisor = None
        parent.agent_id = "parent"
        parent.trace_id = "trace"
        parent.client = MagicMock()
        parent.replacement_state = create_replacement_state()
        task_manager = MagicMock()
        trace_manager = MagicMock()
        trace_manager.create.return_value = MagicMock(agent_id="child")
        captured: dict[str, object] = {}

        class FakeAgent:
            def __init__(self, **kwargs):
                captured["agent"] = self
                self.replacement_state = create_replacement_state()
                self.parent_id = None
                self.trace_id = None
                self.agent_id = "child"
                self.total_input_tokens = 0
                self.total_output_tokens = 0

            async def run_to_completion(self, prompt: str) -> str:
                captured["prompt"] = prompt
                return "done"

        tool = AgentTool(
            agent_loader=loader,
            task_manager=task_manager,
            trace_manager=trace_manager,
            parent_agent=parent,
            enable_fork=True,
        )
        tool._select_llm = MagicMock(return_value=MagicMock())

        with patch("mewcode.agent.Agent", FakeAgent):
            result = await tool.execute(
                AgentToolParams(
                    prompt="independent inspection",
                    description="inspect",
                    subagent_type="Explore",
                )
            )

        assert "Context: fresh" in result.output
        assert result.output.endswith("done")
        task_manager.launch.assert_not_called()
        assert captured["prompt"] == "independent inspection"
        assert captured["agent"].replacement_state is not parent.replacement_state

    @pytest.mark.asyncio
    async def test_worktree_fork_fails_before_creating_worktree(self, tmp_path: Path):
        from mewcode.permissions import PermissionMode
        from mewcode.shell_analysis import ShellDialect
        from mewcode.tools.agent_tool import AgentTool, AgentToolParams

        definition = AgentDef(
            agent_type="worker",
            when_to_use="worker",
            permission_mode="default",
            isolation="worktree",
        )
        loader = MagicMock()
        loader.get.return_value = definition
        worktree_manager = MagicMock()
        parent = MagicMock()
        parent.permission_mode = PermissionMode.DEFAULT
        parent.permission_checker.shell_dialect = ShellDialect.BASH
        parent.registry = make_registry("ReadFile")
        parent.work_dir = str(tmp_path)

        tool = AgentTool(
            agent_loader=loader,
            task_manager=MagicMock(),
            trace_manager=MagicMock(),
            parent_agent=parent,
            enable_fork=True,
            worktree_manager=worktree_manager,
        )

        result = await tool.execute(
            AgentToolParams(
                prompt="fork in worktree",
                description="test",
                subagent_type="worker",
                context_mode="fork",
            )
        )

        assert result.is_error is True
        assert "fork" in result.output.lower()
        worktree_manager.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_in_process_teammate_fork_keeps_named_role(self, tmp_path: Path):
        from mewcode.context import create_replacement_state
        from mewcode.permissions import PermissionMode
        from mewcode.shell_analysis import ShellDialect
        from mewcode.teams.models import AgentTeam, BackendType
        from mewcode.tools.agent_tool import AgentTool, AgentToolParams

        definition = AgentDef(
            agent_type="Explore",
            when_to_use="explore",
            permission_mode="default",
            system_prompt="TEAM_ROLE_INSTRUCTIONS_UNIQUE",
        )
        loader = MagicMock()
        loader.get.return_value = definition
        team = AgentTeam(name="team", lead_agent_id="parent")
        team_manager = MagicMock()
        team_manager.get_team.return_value = team
        team_manager.detect_backend.return_value = BackendType.IN_PROCESS
        worktree_manager = MagicMock()
        worktree_manager.create = AsyncMock(
            return_value=MagicMock(path=str(tmp_path / "worktree"))
        )

        parent = MagicMock()
        parent.permission_mode = PermissionMode.DEFAULT
        parent.permission_checker.shell_dialect = ShellDialect.BASH
        parent.permission_checker.mcp_policy = None
        parent.permission_checker.sandbox_manager = None
        parent.registry = make_registry("ReadFile", "Bash")
        parent._full_registry = None
        parent.protocol = "anthropic"
        parent.work_dir = str(tmp_path)
        parent.max_iterations = 10
        parent.context_window = 1000
        parent.hook_engine = None
        parent.task_supervisor = None
        parent.agent_id = "parent"
        parent.trace_id = "trace"
        parent.client = MagicMock()
        parent.replacement_state = create_replacement_state()
        parent.replacement_state.seen_ids.add("team-parent-tool")
        parent.replacement_state.replacements["team-parent-tool"] = "parent-value"
        parent._current_conversation = ConversationManager()
        parent._current_conversation.add_user_message("team context")

        task_manager = MagicMock()
        task_manager.launch.return_value = "task-1"
        trace_manager = MagicMock()
        trace_manager.create.return_value = MagicMock(agent_id="child")
        captured: dict[str, object] = {}

        class FakeAgent:
            def __init__(self, **kwargs):
                captured["agent"] = self
                self.replacement_state = create_replacement_state()
                self.parent_id = None
                self.trace_id = None
                self.agent_id = "child"
                self.total_input_tokens = 0
                self.total_output_tokens = 0

        tool = AgentTool(
            agent_loader=loader,
            task_manager=task_manager,
            trace_manager=trace_manager,
            parent_agent=parent,
            enable_fork=True,
            worktree_manager=worktree_manager,
            team_manager=team_manager,
        )
        tool._select_llm = MagicMock(return_value=MagicMock(model="test-model"))

        with patch("mewcode.agent.Agent", FakeAgent):
            result = await tool.execute(
                AgentToolParams(
                    prompt="continue the team context",
                    description="continue",
                    subagent_type="Explore",
                    context_mode="fork",
                    team_name="team",
                )
            )

        assert result.is_error is False
        worktree_manager.create.assert_awaited_once()
        task_manager.launch.assert_called_once()
        launch_kwargs = task_manager.launch.call_args.kwargs
        assert launch_kwargs["task"] == ""
        assert launch_kwargs["fork_conversation"] is not None
        fork_conversation = launch_kwargs["fork_conversation"]
        assert "team context" in fork_conversation.history[0].content
        assert "continue the team context" in fork_conversation.history[-1].content
        fork_text = chr(10).join(message.content for message in fork_conversation.history)
        assert "TEAM_ROLE_INSTRUCTIONS_UNIQUE" in fork_text
        assert "You are running as an agent in a team" in fork_text
        assert captured["agent"].replacement_state is not parent.replacement_state
        assert captured["agent"].replacement_state.seen_ids == {"team-parent-tool"}
        assert captured["agent"].replacement_state.replacements == {
            "team-parent-tool": "parent-value"
        }
        captured["agent"].replacement_state.seen_ids.add("team-child-tool")
        captured["agent"].replacement_state.replacements["team-parent-tool"] = (
            "child-value"
        )
        assert "team-child-tool" not in parent.replacement_state.seen_ids
        assert (
            parent.replacement_state.replacements["team-parent-tool"]
            == "parent-value"
        )
        assert team_manager.register_member.call_args.args[1].agent_type == "Explore"

    @pytest.mark.asyncio
    async def test_pane_teammate_fork_rejected_before_worktree_creation(
        self, tmp_path: Path
    ):
        from mewcode.permissions import PermissionMode
        from mewcode.shell_analysis import ShellDialect
        from mewcode.teams.models import AgentTeam, BackendType
        from mewcode.tools.agent_tool import AgentTool, AgentToolParams

        definition = AgentDef(
            agent_type="Explore",
            when_to_use="explore",
            permission_mode="default",
        )
        loader = MagicMock()
        loader.get.return_value = definition
        team = AgentTeam(name="team", lead_agent_id="parent")
        team_manager = MagicMock()
        team_manager.get_team.return_value = team
        team_manager.detect_backend.return_value = BackendType.TMUX
        worktree_manager = MagicMock()
        worktree_manager.create = AsyncMock()

        parent = MagicMock()
        parent.permission_mode = PermissionMode.DEFAULT
        parent.permission_checker.shell_dialect = ShellDialect.BASH
        parent.registry = make_registry("ReadFile")
        parent.work_dir = str(tmp_path)
        parent._current_conversation = ConversationManager()
        parent._current_conversation.add_user_message("pane context")

        tool = AgentTool(
            agent_loader=loader,
            task_manager=MagicMock(),
            trace_manager=MagicMock(),
            parent_agent=parent,
            enable_fork=True,
            worktree_manager=worktree_manager,
            team_manager=team_manager,
        )

        result = await tool.execute(
            AgentToolParams(
                prompt="fork pane teammate",
                description="test",
                subagent_type="Explore",
                context_mode="fork",
                team_name="team",
            )
        )

        assert result.is_error is True
        assert "fork" in result.output.lower()
        worktree_manager.create.assert_not_awaited()
        team_manager.register_member.assert_not_called()

    @pytest.mark.asyncio
    async def test_plan_parent_forces_child_plan_mode_and_shell_dialect(
        self, tmp_path: Path
    ):
        from mewcode.permissions import PermissionMode
        from mewcode.shell_analysis import ShellDialect
        from mewcode.tools.agent_tool import AgentTool, AgentToolParams

        definition = AgentDef(
            agent_type="test",
            when_to_use="test",
            permission_mode="dontAsk",
            source="builtin",
        )
        loader = MagicMock()
        loader.get.return_value = definition

        parent = MagicMock()
        parent.permission_mode = PermissionMode.PLAN
        parent.permission_checker.shell_dialect = ShellDialect.BASH
        parent.registry = make_registry("ReadFile", "Bash")
        parent._full_registry = None
        parent.protocol = "anthropic"
        parent.work_dir = str(tmp_path)
        parent.max_iterations = 10
        parent.context_window = 1000
        parent.hook_engine = None
        parent.agent_id = "parent"
        parent.trace_id = "trace"

        captured: dict[str, object] = {}

        class FakeAgent:
            def __init__(self, **kwargs):
                captured["checker"] = kwargs["permission_checker"]
                self.parent_id = None
                self.trace_id = None
                self.agent_id = "child"
                self.total_input_tokens = 0
                self.total_output_tokens = 0

            async def run_to_completion(self, prompt: str) -> str:
                return "done"

        tool = AgentTool(
            agent_loader=loader,
            task_manager=TaskManager(),
            trace_manager=TraceManager(),
            parent_agent=parent,
        )
        tool._select_llm = MagicMock(return_value=MagicMock())

        with patch("mewcode.agent.Agent", FakeAgent):
            result = await tool.execute(
                AgentToolParams(
                    prompt="inspect",
                    description="inspect",
                    subagent_type="test",
                )
            )

        checker = captured["checker"]
        assert result.is_error is False
        assert checker.mode is PermissionMode.PLAN
        assert checker.shell_dialect is ShellDialect.BASH

# =====================================================================
# 11. Agent（run_to_completion 基础功能、agent_id、trace_id）
# =====================================================================

class TestAgentExtensions:
    def test_agent_has_id(self):
        from mewcode.agent import Agent
        client = MagicMock()
        registry = ToolRegistry()
        agent = Agent(client=client, registry=registry, protocol="anthropic")
        assert agent.agent_id is not None
        assert len(agent.agent_id) > 0
        assert agent.parent_id is None
        assert agent.trace_id is None

    def test_agent_catalog(self):
        from mewcode.agent import Agent
        client = MagicMock()
        registry = ToolRegistry()
        agent = Agent(client=client, registry=registry, protocol="anthropic")
        agent.set_agent_catalog("## Agents\n- Explore")
        assert agent._agent_catalog == "## Agents\n- Explore"
