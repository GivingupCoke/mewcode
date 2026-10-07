# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import shlex
import time as _time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from rich.text import Text as RichText
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message as TMessage
from textual.theme import Theme
from textual.widgets import Markdown, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from mewcode.agents.loader import AgentLoader
from mewcode.agents.notification import inject_task_notifications
from mewcode.agents.task_manager import TaskManager
from mewcode.agents.trace import TraceManager
from mewcode.cache import FileCache
from mewcode.client import (
    AuthenticationError,
    LLMClient,
    LLMError,
    create_client,
    resolve_context_window,
)
from mewcode.commands import (
    CommandContext,
    CommandRegistry,
    complete,
    parse_command,
)
from mewcode.commands.completion import CompletionPopup
from mewcode.commands.handlers import register_all_commands
from mewcode.commands.handlers.skill_register import register_skill_commands
from mewcode.commands.handlers.tasks import create_tasks_command
from mewcode.commands.handlers.worktree import create_worktree_command
from mewcode.config import MCPServerConfig, ProviderConfig
from mewcode.conversation import ConversationManager, Message
from mewcode.file_worker import FileWorkerClient, RemoteFileHistory
from mewcode.filehistory import rebind_session_file_runtime
from mewcode.hooks import HookEngine
from mewcode.langgraph_runtime.agent import LangChainRuntimeAgent
from mewcode.mcp import MCPManager
from mewcode.memory import (
    MemoryManager,
    Session,
    SessionManager,
    cleanup_expired_sessions,
    find_relevant_memories,
    generate_session_summary,
    load_instructions,
    render_reminder,
)
from mewcode.permissions import (
    DangerousCommandDetector,
    MCPPolicyConfig,
    MCPToolPolicy,
    PathSandbox,
    PermissionChecker,
    PermissionMode,
    RuleEngine,
    ShellDialect,
)
from mewcode.runtime.background_tasks import BackgroundTaskSupervisor, TaskKind
from mewcode.runtime.events import (
    AskUserEvent,
    CompactNotification,
    ErrorEvent,
    HookEvent,
    LoopComplete,
    PermissionRequest,
    PlanApprovalRequest,
    RetryEvent,
    StreamText,
    ThinkingText,
    ToolActivityEvent,
    ToolResultEvent,
    ToolUseEvent,
    TurnComplete,
    UsageEvent,
)
from mewcode.runtime.process_tasks import ProcessTaskManager
from mewcode.sandbox import SandboxExecutor, SandboxManager, SandboxUnavailableError
from mewcode.skills.executor import SkillExecutor
from mewcode.skills.loader import SkillLoader
from mewcode.teammate_tree import TeammateTree
from mewcode.tools import ToolRegistry, create_default_registry
from mewcode.tools.agent_tool import AgentTool
from mewcode.tools.ask_user import AskUserTool
from mewcode.tools.base import ToolExecutionContext
from mewcode.tools.impl.tool_search import ToolSearchTool
from mewcode.tools.load_skill import LoadSkill, LoadSkillTools
from mewcode.worktree.cleanup import start_stale_cleanup_task
from mewcode.worktree.manager import WorktreeManager

if TYPE_CHECKING:
    from mewcode.askuser_dialog import InlineAskUserWidget
    from mewcode.permission_dialog import (
        InlineMCPServerTrustWidget,
        InlinePermissionWidget,
    )
    from mewcode.plan_dialog import InlinePlanWidget

MAX_TRUNCATED_LINES = 20
MAX_AT_REF_BYTES = 10240

log = logging.getLogger(__name__)

_AT_REF_RE = re.compile(r"@([\w./_\-]+(?:\.[\w]+)*)")

_SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".mewcode", "build", ".gradle"}


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, remaining = divmod(total, 60)
    if minutes:
        return f"{minutes:02d}:{remaining:02d}"
    return f"{remaining} 秒"


def scan_files_for_at(prefix: str, work_dir: str, limit: int = 10) -> list[str]:
    matches: list[str] = []
    base = os.path.join(work_dir, os.path.dirname(prefix)) if "/" in prefix else work_dir
    name_prefix = os.path.basename(prefix).lower()
    if not os.path.isdir(base):
        return matches
    try:
        for entry in sorted(os.listdir(base)):
            if entry in _SKIP_DIRS or entry.startswith("."):
                continue
            if entry.lower().startswith(name_prefix):
                rel = os.path.join(os.path.dirname(prefix), entry) if "/" in prefix else entry
                if os.path.isdir(os.path.join(base, entry)):
                    rel += "/"
                matches.append(rel)
                if len(matches) >= limit:
                    break
    except OSError:
        pass
    return matches


def expand_at_refs(text: str, work_dir: str) -> str:
    def _replace(m: re.Match) -> str:
        rel_path = m.group(1)
        full_path = os.path.join(work_dir, rel_path)
        if not os.path.isfile(full_path):
            return m.group(0)
        try:
            content = open(full_path, encoding="utf-8", errors="replace").read(MAX_AT_REF_BYTES)
            return f"[File: {rel_path}]\n```\n{content}\n```"
        except Exception:
            return m.group(0)
    return _AT_REF_RE.sub(_replace, text)


class ChatInput(TextArea):
    BINDINGS = [
        Binding("enter", "submit", "Submit", priority=True),
        Binding("shift+enter", "newline", "Newline", priority=True),
        Binding("ctrl+j", "newline", "Newline", priority=True),
        Binding("tab", "complete", "Complete", priority=True),
        Binding("escape", "dismiss_popup", "Dismiss", priority=True),
        Binding("up", "nav_up", "Navigate up", priority=True),
        Binding("down", "nav_down", "Navigate down", priority=True),
    ]

    class Submitted(TMessage):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    class TabComplete(TMessage):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.cursor_blink = False
        self._history: list[str] = []
        self._history_index: int = -1
        self._history_draft: str = ""
        self._history_file: Path | None = None

    def load_history(self, work_dir: str) -> None:
        self._history_file = Path(work_dir) / ".mewcode" / "history"
        if self._history_file.exists():
            try:
                lines = self._history_file.read_text(encoding="utf-8").splitlines()
                self._history = [l for l in lines if l.strip()]
            except Exception:
                pass

    def _persist_entry(self, text: str) -> None:
        if self._history_file is None:
            return
        try:
            self._history_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self._history_file, "a", encoding="utf-8") as f:
                f.write(text + "\n")
        except Exception:
            pass

    def _popup(self) -> CompletionPopup | None:
        try:
            return self.app.query_one(CompletionPopup)
        except Exception:
            return None

    def action_submit(self) -> None:
        popup = self._popup()
        if popup is not None and popup.is_visible:
            selected = popup.get_selected()
            popup.hide()
            if selected:
                self._history.append(selected)
                self._persist_entry(selected)
                self._history_index = -1
                self._history_draft = ""
                self.post_message(self.Submitted(selected))
                self.clear()
                return
        text = self.text.strip()
        if text:
            self._history.append(text)
            self._persist_entry(text)
            self._history_index = -1
            self._history_draft = ""
            self.post_message(self.Submitted(text))
            self.clear()

    def action_newline(self) -> None:
        self.insert("\n")

    def action_complete(self) -> None:
        popup = self._popup()
        if popup is not None and popup.is_visible:
            selected = popup.get_selected()
            if selected:
                popup.hide()
                self.clear()
                self.insert(selected + " ")
            return
        text = self.text.strip()
        if text.startswith("/"):
            self.post_message(self.TabComplete(text))
        else:
            self.insert("\t")

    def action_dismiss_popup(self) -> None:
        popup = self._popup()
        if popup is not None:
            popup.hide()

    def action_nav_up(self) -> None:
        popup = self._popup()
        if popup is not None and popup.is_visible:
            popup.move_up()
            return
        if not self._history:
            return
        if self._history_index == -1:
            self._history_draft = self.text
            self._history_index = len(self._history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        else:
            return
        self.clear()
        self.insert(self._history[self._history_index])

    def action_nav_down(self) -> None:
        popup = self._popup()
        if popup is not None and popup.is_visible:
            popup.move_down()
            return
        if self._history_index == -1:
            return
        if self._history_index < len(self._history) - 1:
            self._history_index += 1
            self.clear()
            self.insert(self._history[self._history_index])
        else:
            self._history_index = -1
            self.clear()
            self.insert(self._history_draft)

    class AtFileRequest(TMessage):
        def __init__(self, prefix: str) -> None:
            super().__init__()
            self.prefix = prefix

    class SlashMenuUpdate(TMessage):
        def __init__(self, prefix: str | None) -> None:
            super().__init__()
            self.prefix = prefix

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        text = self.text
        if text.startswith("/"):
            prefix = text[1:]
            if " " not in prefix and "\n" not in prefix:
                self.post_message(self.SlashMenuUpdate(prefix))
            else:
                self.post_message(self.SlashMenuUpdate(None))
        else:
            self.post_message(self.SlashMenuUpdate(None))

        at_idx = text.rfind("@")
        if at_idx < 0:
            return
        after = text[at_idx + 1:]
        if " " in after or "\n" in after:
            return
        if after:
            self.post_message(self.AtFileRequest(after))


COLLAPSIBLE_TOOLS = {"ReadFile", "Glob", "Grep", "ToolSearch"}


def _is_subagent_tool(tool_name: str) -> bool:
    return tool_name == "Agent"


def _tool_title(tool_name: str, arguments: dict[str, Any]) -> str:
    if tool_name == "ReadFile":
        path = os.path.basename(arguments.get("file_path", ""))
        return f"Read {path}" if path else "Read"
    if tool_name == "WriteFile":
        path = os.path.basename(arguments.get("file_path", ""))
        content = arguments.get("content", "")
        lines = content.count("\n") + 1 if content else 0
        return f"Write {path} ({lines} lines)" if path else "Write"
    if tool_name == "EditFile":
        path = os.path.basename(arguments.get("file_path", ""))
        return f"Edit {path}" if path else "Edit"
    if tool_name == "Bash":
        cmd = arguments.get("command", "")
        short = cmd[:50] + "…" if len(cmd) > 50 else cmd
        return f"Bash: {short}" if short else "Bash"
    if tool_name == "Glob":
        return f"Glob: {arguments.get('pattern', '')}"
    if tool_name == "Grep":
        return f"Grep: {arguments.get('pattern', '')}"
    return tool_name


def _format_detail(tool_name: str, arguments: dict[str, Any], output: str) -> str:
    parts: list[str] = []

    if tool_name == "Bash":
        parts.append(f"  IN   {arguments.get('command', '')}")
        parts.append("")
        for line in output.splitlines():
            parts.append(f"  OUT  {line}")
    elif tool_name in ("ReadFile", "WriteFile", "EditFile"):
        parts.append(f"  {arguments.get('file_path', '')}")
        parts.append("")
        for line in output.splitlines()[:MAX_TRUNCATED_LINES]:
            parts.append(f"  {line}")
        total = output.count("\n") + 1
        if total > MAX_TRUNCATED_LINES:
            parts.append(f"  … ({total - MAX_TRUNCATED_LINES} more lines)")
    else:
        for line in output.splitlines()[:MAX_TRUNCATED_LINES]:
            parts.append(f"  {line}")
        total = output.count("\n") + 1
        if total > MAX_TRUNCATED_LINES:
            parts.append(f"  … ({total - MAX_TRUNCATED_LINES} more lines)")

    return "\n".join(parts)


class ToolCallBlock(Static, can_focus=True):

    def __init__(self, tool_name: str, arguments: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.tool_name = tool_name
        self._arguments = arguments
        self._title = _tool_title(tool_name, arguments)
        self._full_output = ""
        self._is_error = False
        self._elapsed = 0.0
        self._collapsed = True
        self._loading = True
        self._started_at = _time.monotonic()
        self._last_activity_at = self._started_at
        self._activity_timer = None
        self._render_loading()

    def on_mount(self) -> None:
        self._activity_timer = self.set_interval(1.0, self._render_loading)

    def _render_loading(self) -> None:
        now = _time.monotonic()
        elapsed = _format_elapsed(now - self._started_at)
        idle = _format_elapsed(now - self._last_activity_at)
        self.update(
            f"  ● {self._title}\n"
            f"    运行 {elapsed} · 最近活动 {idle}前 · Esc 取消"
        )
        self.add_class("tool-block-loading")

    def mark_activity(self, message: str = "") -> None:
        del message
        self._last_activity_at = _time.monotonic()
        if self._loading:
            self._render_loading()

    def set_result(self, output: str, is_error: bool, elapsed: float) -> None:
        self._full_output = output
        self._is_error = is_error
        self._elapsed = elapsed
        self._loading = False
        if self._activity_timer is not None:
            self._activity_timer.pause()
        self._collapsed = True
        self.remove_class("tool-block-loading")
        if is_error:
            self.add_class("tool-block-error")
        self._render_collapsed()

    def _render_collapsed(self) -> None:
        if self._is_error:
            self.update(f"  ✗ {self._title} ({self._elapsed:.1f}s)")
        else:
            self.update(f"  ✓ {self._title} ({self._elapsed:.1f}s)")

    def _render_expanded(self) -> None:
        if self._is_error:
            header = f"  ✗ {self._title} ({self._elapsed:.1f}s)"
        else:
            header = f"  ✓ {self._title} ({self._elapsed:.1f}s)"
        detail = _format_detail(self.tool_name, self._arguments, self._full_output)
        self.update(f"{header}\n{detail}")

    def on_click(self) -> None:
        if self._loading:
            return
        self._collapsed = not self._collapsed
        if self._collapsed:
            self._render_collapsed()
        else:
            self._render_expanded()


_MODE_CYCLE = [
    PermissionMode.DEFAULT,
    PermissionMode.ACCEPT_EDITS,
    PermissionMode.PLAN,
    PermissionMode.BYPASS,
]

_MODE_COLORS = {
    PermissionMode.DEFAULT: "dim",
    PermissionMode.ACCEPT_EDITS: "green",
    PermissionMode.PLAN: "yellow",
    PermissionMode.BYPASS: "red",
}

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _to_past_tense(verb: str) -> str:
    """把现在进行时动词转换为过去式。"""
    if verb.endswith("ing"):
        stem = verb[:-3]
        if stem.endswith("e"):
            return stem + "d"
        if stem and stem[-1] in "atutitet":
            return stem + "ed"
        return stem + "ed"
    return verb + "ed"


THINKING_VERBS = [
    "Accomplishing", "Architecting", "Baking", "Beboppin'", "Befuddling",
    "Bloviating", "Boogieing", "Boondoggling", "Bootstrapping", "Brewing",
    "Calculating", "Canoodling", "Caramelizing", "Cascading", "Cerebrating",
    "Choreographing", "Churning", "Coalescing", "Cogitating", "Combobulating",
    "Composing", "Computing", "Concocting", "Considering", "Contemplating",
    "Cooking", "Crafting", "Creating", "Crunching", "Crystallizing",
    "Cultivating", "Deciphering", "Deliberating", "Dilly-dallying",
    "Discombobulating", "Doodling", "Elucidating", "Enchanting", "Envisioning",
    "Fermenting", "Finagling", "Flambéing", "Flibbertigibbeting", "Flummoxing",
    "Forging", "Frolicking", "Gallivanting", "Garnishing", "Generating",
    "Germinating", "Grooving", "Harmonizing", "Hatching", "Honking",
    "Hullaballooing", "Ideating", "Imagining", "Improvising", "Incubating",
    "Inferring", "Infusing", "Kneading", "Lollygagging", "Manifesting",
    "Marinating", "Meandering", "Metamorphosing", "Mewing", "Moonwalking",
    "Moseying", "Mulling", "Musing", "Noodling", "Orbiting",
    "Orchestrating", "Percolating", "Philosophising", "Pondering",
    "Pontificating", "Pouncing", "Purring", "Puzzling", "Razzle-dazzling",
    "Ruminating", "Scampering", "Simmering", "Sketching", "Spelunking",
    "Spinning", "Sprouting", "Synthesizing", "Thinking", "Tinkering",
    "Transfiguring", "Transmuting", "Undulating", "Unfurling", "Unravelling",
    "Vibing", "Wandering", "Whisking", "Working", "Wrangling", "Zigzagging",
]  # 共 105 个动词，与 Go 版 internal/tui/verbs.go 完全一致


class ToolGroupSummary(Static, can_focus=True):


    def __init__(self, count: int, total_elapsed: float, **kwargs: Any) -> None:
        label = f"● Done ({count} tool uses · {total_elapsed:.1f}s)  (ctrl+o to expand)"
        super().__init__(label, **kwargs)
        self._count = count
        self._total = total_elapsed
        self._expanded = False

    def _refresh_display(self) -> None:
        if self._expanded:
            self.update(f"▼ Done ({self._count} tool uses · {self._total:.1f}s)")
        else:
            self.update(
                f"● Done ({self._count} tool uses · {self._total:.1f}s)"
                "  (ctrl+o to expand)"
            )

    def toggle(self) -> None:
        self._expanded = not self._expanded
        self._refresh_display()


    def on_click(self) -> None:
        self.toggle()


class SubAgentBlock(Static, can_focus=True):

    def __init__(self, agent_type: str, description: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._agent_type = agent_type or "agent"
        self._description = description[:60] if description else ""
        self._done = False
        self._is_error = False
        self._elapsed = 0.0
        self._collapsed = True
        self._result_preview = ""
        self._tool_count = 0
        self._render_running()

    def _render_running(self) -> None:
        desc = f"({self._description})" if self._description else ""
        self.update(f"● {self._agent_type}{desc}\n     Running…")

    def set_result(self, output: str, is_error: bool, elapsed: float) -> None:
        self._done = True
        self._is_error = is_error
        self._elapsed = elapsed
        self._result_preview = output[:300] if output else ""
        self._parse_stats(output)
        self._render_done()

    def _parse_stats(self, output: str) -> None:
        import re
        m = re.search(r"(\d+)\s+tool", output[:200])
        if m:
            self._tool_count = int(m.group(1))

    def _render_done(self) -> None:
        desc = f"({self._description})" if self._description else ""
        tool_info = f"{self._tool_count} tool uses · " if self._tool_count else ""
        if self._collapsed:
            self.update(
                f"● {self._agent_type}{desc}\n"
                f"    ⎿  Done ({tool_info}{self._elapsed:.1f}s)  (ctrl+o to expand)"
            )
        else:
            self.update(
                f"● {self._agent_type}{desc}\n"
                f"    ⎿  Done ({tool_info}{self._elapsed:.1f}s)\n"
                f"  {self._result_preview}"
            )

    def on_click(self) -> None:
        if not self._done:
            return
        self._collapsed = not self._collapsed
        self._render_done()


_MEWCODE_THEME = Theme(
    name="mewcode",
    primary="#875FFF",
    background="#1a1a1a",
    surface="#1a1a1a",
    panel="#1a1a1a",
    dark=True,
)


class MewCodeApp(App):
    CSS_PATH = "styles.tcss"
    TITLE = "MewCode"
    INLINE_PADDING = 0
    BINDINGS = [
        Binding("ctrl+c", "handle_ctrl_c", "Quit", priority=True),
        Binding("escape", "cancel", "Cancel", priority=True),
        Binding("shift+tab", "cycle_mode", "Cycle mode", priority=True),
        Binding("ctrl+o", "toggle_tool_blocks", "Toggle tools", priority=True),
    ]


    def __init__(
        self,
        providers: list[ProviderConfig],
        permission_mode: PermissionMode = PermissionMode.DEFAULT,
        mcp_servers: list[MCPServerConfig] | None = None,
        mcp_policy_config: MCPPolicyConfig | None = None,
        hook_engine: HookEngine | None = None,
        enable_fork: bool = False,
        enable_verification_agent: bool = False,
        worktree_config: Any = None,
        teammate_mode: str = "",
        enable_coordinator_mode: bool = False,
        driver_class: type | None = None,
        shell_dialect: ShellDialect | str | None = None,
        sandbox_manager: SandboxManager | None = None,
        file_worker: FileWorkerClient | None = None,
        max_iterations: int = 50,
    ) -> None:
        super().__init__(driver_class=driver_class)
        self.providers = providers
        self._initial_permission_mode = permission_mode
        self._shell_dialect = shell_dialect
        self._sandbox_manager = sandbox_manager
        self._file_worker = file_worker
        self._mcp_server_configs = mcp_servers or []
        self._mcp_policy = MCPToolPolicy(mcp_policy_config)
        self.hook_engine = hook_engine
        self.task_supervisor = BackgroundTaskSupervisor()
        if self.hook_engine is not None:
            self.hook_engine.set_task_supervisor(self.task_supervisor)
        self._enable_fork = enable_fork
        self._enable_verification_agent = enable_verification_agent
        self._worktree_config = worktree_config
        self._teammate_mode = teammate_mode
        self._enable_coordinator_mode = enable_coordinator_mode
        self._max_iterations = max_iterations
        self.file_cache = FileCache()
        self.client: LLMClient | None = None
        self.conversation = ConversationManager()
        process_executor = (
            self._sandbox_manager.executor
            if self._sandbox_manager is not None
            else SandboxExecutor()
        )
        self.process_task_manager = ProcessTaskManager(process_executor)
        self.registry: ToolRegistry = create_default_registry(
            file_cache=self.file_cache,
            shell_dialect=self._shell_dialect,
            process_executor=process_executor,
            process_task_manager=self.process_task_manager,
            file_worker=self._file_worker,
        )
        self.agent: LangChainRuntimeAgent | None = None
        self.mcp_manager: MCPManager | None = None
        self._mcp_init_task: asyncio.Task[None] | None = None
        self._mcp_boundary_task: asyncio.Task[None] | None = None
        self._file_worker_boundary_task: asyncio.Task[None] | None = None
        self._pending_mcp_boundary: tuple[str, PermissionMode] | None = None
        self._selected_provider: ProviderConfig | None = None
        self._streaming = False
        self._thinking_start: float = 0.0
        self._last_activity_at: float = 0.0
        self._thinking_verb: str = ""
        self._spinner_idx: int = 0
        self._spinner_timer = None
        self._spinner_label: Static | None = None
        self._mcp_server_info: str = ""
        self._agent_task: asyncio.Task[None] | None = None
        self._cancelling_agent_tasks: set[asyncio.Task[Any]] = set()
        self._pending_chat_messages: deque[tuple[str, bool]] = deque()
        self._active_tool_name = ""
        self._subagent_start_time: float | None = None
        self.session_manager: SessionManager | None = None
        self.session: Session | None = None
        self.memory_manager: MemoryManager | None = None
        self._instructions_content: str = ""
        self.command_registry = CommandRegistry()
        register_all_commands(self.command_registry)
        self.skill_loader: SkillLoader | None = None
        self.skill_executor: SkillExecutor | None = None
        self._load_skill_tool: LoadSkill | None = None
        self.agent_loader: AgentLoader | None = None
        self.task_manager: TaskManager = TaskManager(self.task_supervisor)
        self.trace_manager: TraceManager = TraceManager()
        self._notification_check_task: asyncio.Task[None] | None = None
        self.worktree_manager: WorktreeManager | None = None
        self._stale_cleanup_task: asyncio.Task[None] | None = None
        self._current_streaming_label: Static | None = None
        self._current_ai_row: Vertical | None = None
        self._current_accumulated_text: str = ""
        self._mcp_instructions: str = ""
        self._mcp_instructions_ok: bool = False
        self._mcp_connecting: bool = False
        self._teammate_tree: TeammateTree | None = None
        self._teammate_timer = None

    def _start_background_task(
        self,
        factory: Any,
        *,
        name: str,
        kind: TaskKind = TaskKind.SYSTEM,
        key: str | None = None,
    ) -> asyncio.Task[Any]:
        record = self.task_supervisor.start(
            factory,
            kind=kind,
            name=name,
            owner="app",
            key=key,
        )
        task = record.asyncio_task
        assert task is not None
        return task

    @staticmethod
    def _make_banner(model: str = "", work_dir: str = "") -> RichText:
        t = RichText()
        t.append(" /\\_/\\    ", style="bold color(99)")
        t.append("MewCode v0.1.0\n", style="color(242)")
        t.append("( o.o )   ", style="bold color(99)")
        t.append(f"{model}\n" if model else "\n", style="color(242)")
        t.append(" > ^ <    ", style="bold color(99)")
        t.append(work_dir, style="color(242)")
        return t

    def compose(self) -> ComposeResult:
        yield Static(self._make_banner(), id="title-bar")

        if len(self.providers) > 1:
            with Vertical(id="provider-select"):
                yield Static("Select a Provider", id="select-label")
                yield OptionList(
                    *[
                        Option(f"{p.name}  [{p.model}]", id=p.name)
                        for p in self.providers
                    ],
                    id="provider-list",
                )
        yield VerticalScroll(id="chat-area")
        with Vertical(id="input-area"):
            yield ChatInput(id="chat-input")
            with Horizontal(id="status-bar"):
                yield Static("  default", id="mode-label")
                yield Static("", id="teammates-label")
                yield Static("", id="model-label")
            yield CompletionPopup()

    def on_mount(self) -> None:
        self.register_theme(_MEWCODE_THEME)
        self.theme = "mewcode"
        if len(self.providers) == 1:
            self._select_provider(self.providers[0])
        else:
            self.query_one("#chat-area").display = False
            self.query_one("#input-area").display = False

    def _select_provider(self, provider: ProviderConfig) -> None:
        self._selected_provider = provider
        try:
            self.client = create_client(provider)
        except AuthenticationError as e:
            self._show_error(str(e))
            return

        work_dir = os.getcwd()
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(work_dir),
            rule_engine=RuleEngine(
                project_rules_path=Path(work_dir) / ".mewcode" / "permissions.yaml",
                local_rules_path=Path(work_dir) / ".mewcode" / "permissions.local.yaml",
            ),
            mode=self._initial_permission_mode,
            shell_dialect=self._shell_dialect,
            mcp_policy=self._mcp_policy,
            sandbox_manager=self._sandbox_manager,
        )

        self._instructions_content = load_instructions(work_dir)
        self.memory_manager = MemoryManager(work_dir)
        self.session_manager = SessionManager(work_dir)
        self.session = self.session_manager.create()

        sandbox_manager = self._sandbox_manager
        if self._file_worker is not None and sandbox_manager is not None:
            self.file_history = RemoteFileHistory(
                self._file_worker,
                context_provider=lambda: ToolExecutionContext(
                    working_directory=work_dir,
                    sandbox_policy=sandbox_manager.policy_for(
                        self._initial_permission_mode,
                        workspace_root=work_dir,
                    ),
                ),
            )
            self.file_history.configure(
                workspace_root=work_dir,
                session_id=self.session.session_id,
                storage_root=sandbox_manager.session_tmp,
            )
        else:
            from mewcode.filehistory import FileHistory
            self.file_history = FileHistory(work_dir, self.session.session_id)
        for tool in self.registry.list_tools():
            if hasattr(tool, "file_history"):
                cast(Any, tool).file_history = self.file_history

        load_skill_tool = LoadSkill()
        self.registry.register(load_skill_tool)
        self._load_skill_tool = load_skill_tool
        load_skill_tools_tool = LoadSkillTools(
            project_root=work_dir,
            process_executor=(
                self._sandbox_manager.executor
                if self._sandbox_manager is not None
                else None
            ),
        )
        self.registry.register(load_skill_tools_tool)
        self._load_skill_tools_tool = load_skill_tools_tool

        self.registry.register(
            ToolSearchTool(self.registry, protocol=provider.protocol)
        )
        self.registry.register(AskUserTool())

        from mewcode.tools.exit_plan_mode import ExitPlanModeTool
        self._exit_plan_tool = ExitPlanModeTool()
        self.registry.register(self._exit_plan_tool)

        from mewcode.langgraph_runtime.models import create_langchain_chat_model

        agent = LangChainRuntimeAgent(
            model=create_langchain_chat_model(provider),
            client=self.client,
            registry=self.registry,
            protocol=provider.protocol,
            work_dir=work_dir,
            permission_checker=checker,
            context_window=provider.get_context_window(),
            instructions_content=self._instructions_content,
            memory_manager=self.memory_manager,
            hook_engine=self.hook_engine,
            task_supervisor=self.task_supervisor,
            session_id=self.session.session_id,
            max_iterations=self._max_iterations,
        )
        self.agent = agent
        self.run_worker(
            cleanup_expired_sessions(self.session_manager, agent),
            exclusive=False,
        )
        agent.execution_boundary_changed = self._schedule_mcp_boundary_sync
        runtime = rebind_session_file_runtime(
            agent=agent,
            registry=self.registry,
            workspace_root=work_dir,
            session_id=self.session.session_id,
            file_worker=self._file_worker,
            context_provider=(
                lambda: ToolExecutionContext(
                    working_directory=agent.work_dir,
                    sandbox_policy=sandbox_manager.policy_for(
                        agent.permission_mode,
                        workspace_root=agent.work_dir,
                    ),
                )
            )
            if self._file_worker is not None and sandbox_manager is not None
            else None,
        )
        self.file_history = runtime.root_history

        self._exit_plan_tool._is_plan_mode = lambda: agent.plan_mode
        self._exit_plan_tool._plan_exists = lambda: agent._get_plan_path().exists()

        # Layer 2: 在后台异步拉取模型的 context window，不阻塞启动流程。
        # agent 已经有一个同步解析的窗口值（来自配置 / 映射表 / 默认值）；
        # 如果异步拉取成功，就原地升级为更准确的值。
        self.run_worker(
            self._resolve_context_window(provider), exclusive=False
        )

        self.skill_loader = SkillLoader(work_dir)
        self.skill_loader.load_all()

        load_skill_tool.set_loader(self.skill_loader)
        load_skill_tool.set_agent(self.agent)
        load_skill_tools_tool.set_loader(self.skill_loader)
        load_skill_tools_tool.set_agent(self.agent)

        self.skill_executor = SkillExecutor(
            agent=self.agent,
            client=self.client,
            protocol=provider.protocol,
        )

        catalog = self.skill_loader.get_catalog()
        if catalog:
            lines = [
                "You can use the following Skills:",
                "",
            ]
            for name, desc in catalog:
                lines.append(f"- {name}: {desc}")
            lines.append("")
            lines.append(
                "If the user's request matches a Skill, call LoadSkill to activate it."
            )
            self.agent.set_skill_catalog("\n".join(lines))

        register_skill_commands(
            self.command_registry, self.skill_loader, self.skill_executor
        )

        # --- Worktree 系统初始化 ---
        from mewcode.config import WorktreeConfig
        wt_cfg = self._worktree_config or WorktreeConfig()
        worktree_manager = WorktreeManager(
            repo_root=work_dir,
            file_cache=self.file_cache,
            symlink_directories=wt_cfg.symlink_directories,
        )
        self.worktree_manager = worktree_manager
        restored = worktree_manager.restore_session()
        if restored:
            self.agent.set_work_dir(restored.worktree_path)

        wt_command = create_worktree_command(worktree_manager)
        self.command_registry.register_sync(wt_command)

        from mewcode.tools.enter_worktree import EnterWorktreeTool
        from mewcode.tools.exit_worktree import ExitWorktreeTool
        self.registry.register(EnterWorktreeTool(
            worktree_manager=worktree_manager,
            on_work_dir_changed=agent.set_work_dir,
        ))
        self.registry.register(ExitWorktreeTool(
            worktree_manager=worktree_manager,
            on_work_dir_changed=agent.set_work_dir,
        ))

        self._stale_cleanup_task = self._start_background_task(
            lambda: start_stale_cleanup_task(
                worktree_manager,
                wt_cfg.stale_cleanup_interval,
                wt_cfg.stale_cutoff_hours,
            ),
            name="worktree-stale-cleanup",
            key="system:worktree-stale-cleanup",
        )

        # --- 子 agent 系统初始化 ---
        self.agent_loader = AgentLoader(
            work_dir, enable_verification=self._enable_verification_agent
        )
        self.agent_loader.load_all()

        # --- Agent 团队系统初始化 ---
        from mewcode.teams.manager import TeamManager
        from mewcode.tools.team_create import TeamCreateTool
        from mewcode.tools.team_delete import TeamDeleteTool

        self.team_manager = TeamManager(
            worktree_manager=worktree_manager, trace_manager=self.trace_manager
        )

        agent_tool = AgentTool(
            agent_loader=self.agent_loader,
            task_manager=self.task_manager,
            trace_manager=self.trace_manager,
            parent_agent=agent,
            enable_fork=self._enable_fork,
            provider_config=provider,
            worktree_manager=worktree_manager,
            team_manager=self.team_manager,
        )
        self.registry.register(agent_tool)

        team_create_tool = TeamCreateTool(
            team_manager=self.team_manager,
            parent_agent=agent,
            teammate_mode=self._teammate_mode,
            is_interactive=True,
            enable_coordinator_mode=self._enable_coordinator_mode,
        )
        self.registry.register(team_create_tool)

        team_delete_tool = TeamDeleteTool(
            team_manager=self.team_manager,
            parent_agent=agent,
        )
        self.registry.register(team_delete_tool)

        agent_catalog = self.agent_loader.list_agents()
        if agent_catalog:
            lines = [
                "## Available Sub-Agent Types",
                "",
                "Use the Agent tool with subagent_type to select a role and "
                "context_mode to select its context:",
                "",
            ]
            for agent_type, when_to_use in agent_catalog:
                lines.append(f"- **{agent_type}**: {when_to_use}")
            lines.append("")
            lines.append(
                "context_mode='fresh' (default) starts an independent conversation; "
                "context_mode='fork' inherits the current conversation and requires "
                "enable_fork=true."
            )
            lines.append("")
            lines.append(
                "context_mode='fork' only inherits the current conversation; it "
                "does not choose background execution. run_in_background is "
                "tri-state: when omitted, it follows the role's background "
                "default; true or false explicitly choose background or "
                "foreground. Foreground fresh or fork agents return their result "
                "inline; background agents return a task ID immediately. When a task ID is "
                "returned, do not wait, sleep, or poll; report it to the user and "
                "let the system deliver the completion notification."
            )
            agent.set_agent_catalog("\n".join(lines), catalog_list=agent_catalog)

        tasks_cmd = create_tasks_command(self.task_manager)
        self.command_registry.register_sync(tasks_cmd)

        from mewcode.commands.handlers.trace import create_trace_command
        trace_cmd = create_trace_command(self.trace_manager, agent.agent_id)
        self.command_registry.register_sync(trace_cmd)

        # --- 协调者模式初始化（工具已注册，激活推迟到 TeamCreate 时） ---
        from mewcode.tools.synthetic_output import SyntheticOutputTool

        self.registry.register(SyntheticOutputTool())
        agent._team_manager = self.team_manager

        if self._mcp_server_configs:
            self._mcp_init_task = self._start_background_task(
                self._init_mcp,
                name="mcp-initialization",
                key="system:mcp-initialization",
            )

        self.query_one("#model-label", Static).update(provider.model)
        work_dir = os.getcwd()
        self.query_one("#title-bar", Static).update(
            self._make_banner(provider.model, work_dir)
        )
        self._update_mode_label()

        select = self.query("#provider-select")
        if select:
            select.first().display = False
        self.query_one("#chat-area").display = True
        self.query_one("#input-area").display = True
        chat_input = self.query_one("#chat-input", ChatInput)
        chat_input.placeholder = "Send a message..."
        chat_input.load_history(work_dir)
        chat_input.focus()

        self._notification_check_task = self._start_background_task(
            self._start_notification_polling,
            name="notification-polling",
            key="system:notification-polling",
        )

    async def _resolve_context_window(self, provider: ProviderConfig) -> None:
        """Layer 2 后台 worker：异步拉取模型的 context window，
        拉到就原地升级 agent 的窗口值。

        尽力而为 — resolve_context_window 不会抛异常；如果拉不到，
        agent 继续使用同步解析得到的窗口值。
        """
        await resolve_context_window(provider)
        if self.agent is not None:
            self.agent.context_window = provider.get_context_window()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "provider-list":
            provider = self.providers[event.option_index]
            self._select_provider(provider)

    # -----------------------------------------------------------------
    # UIController 协议实现
    # -----------------------------------------------------------------

    def add_system_message(self, text: str) -> None:
        self._show_system_message(text)

    def send_user_message(self, text: str) -> None:
        if self.agent is None:
            return
        self._queue_agent_message(text)

    def set_plan_mode(self, enabled: bool) -> None:
        if self.agent is None:
            return
        if enabled:
            self._pre_plan_mode = self.agent.permission_mode
            self.agent.set_permission_mode(PermissionMode.PLAN)
        else:
            restore = getattr(self, "_pre_plan_mode", PermissionMode.DEFAULT)
            self.agent.set_permission_mode(restore)
        self._update_mode_label()

    def get_token_count(self) -> tuple[int, int]:
        if self.agent:
            return self.agent.total_input_tokens, self.agent.total_output_tokens
        return 0, 0

    def refresh_status(self) -> None:
        self._update_mode_label()

    # -----------------------------------------------------------------
    # 命令分发
    # -----------------------------------------------------------------


    def _build_command_context(self, args: str) -> CommandContext:
        return CommandContext(
            args=args,
            agent=self.agent,
            conversation=self.conversation,
            session=self.session,
            session_manager=self.session_manager,
            memory_manager=self.memory_manager,
            ui=self,
            config={
                "registry": self.command_registry,
                "set_session": self._set_session,
                "set_conversation": self._set_conversation,
                "clear_chat": self._clear_chat,
                "render_restored": self._render_restored_messages,
                "resume_interrupted": self._resume_interrupted_session,
                "skill_loader": self.skill_loader,
                "skill_executor": self.skill_executor,
                "task_supervisor": self.task_supervisor,
            },
        )

    def _set_session(self, session: Session) -> None:
        self.session = session
        agent = self.agent
        if agent:
            work_dir = agent.work_dir
            sandbox_manager = self._sandbox_manager
            runtime = rebind_session_file_runtime(
                agent=agent,
                registry=self.registry,
                workspace_root=work_dir,
                session_id=session.session_id,
                file_worker=self._file_worker,
                context_provider=(
                    lambda: ToolExecutionContext(
                        working_directory=agent.work_dir,
                        sandbox_policy=sandbox_manager.policy_for(
                            agent.permission_mode,
                            workspace_root=agent.work_dir,
                        ),
                    )
                )
                if self._file_worker is not None
                and sandbox_manager is not None
                else None,
            )
            self.file_history = runtime.root_history

    def _persist_compact_boundary(self, notification: CompactNotification) -> None:
        """Compaction is persisted atomically in the LangGraph checkpoint."""
        del notification

    def _set_conversation(self, conv: ConversationManager) -> None:
        self.conversation = conv

    async def _resume_interrupted_session(
        self, conversation: ConversationManager
    ) -> None:
        self.conversation = conversation
        await self._send_message("", is_notification=True)

    def _clear_chat(self) -> None:
        chat = self.query_one("#chat-area", VerticalScroll)
        chat.remove_children()

    async def _dispatch_command(self, text: str) -> None:
        name, args, is_command = parse_command(text)

        if not is_command:
            if self.agent is None:
                return
            self._queue_agent_message(text)
            return

        if name == "":
            commands = self.command_registry.list_commands()
            lines = ["可用命令："]
            for cmd in commands:
                aliases_str = ", ".join(f"/{a}" for a in cmd.aliases)
                name_part = f"/{cmd.name}"
                if aliases_str:
                    name_part += f", {aliases_str}"
                lines.append(f"  {name_part:<24} {cmd.description}")
            self._show_system_message("\n".join(lines))
            return

        cmd = self.command_registry.find(name)
        if cmd is None:
            self._show_system_message(f"未知命令：/{name}，输入 /help 查看可用命令")
            return

        if not args and cmd.arg_prompt:
            self._show_system_message(cmd.arg_prompt)
            return

        ctx = self._build_command_context(args)
        try:
            await cmd.handler(ctx)
        except Exception as e:
            self._show_error(f"命令执行失败: {e}")

    # -----------------------------------------------------------------
    # 输入处理
    # -----------------------------------------------------------------

    async def on_chat_input_submitted(self, event: ChatInput.Submitted) -> None:
        text = event.text.strip()
        await self._dispatch_command(text)

    def _queue_agent_message(
        self, text: str, *, is_notification: bool = False
    ) -> None:
        active = self._agent_task
        if (
            active is not None and not active.done()
        ) or self._cancelling_agent_tasks:
            self._pending_chat_messages.append((text, is_notification))
            return
        self._start_agent_message(text, is_notification=is_notification)

    def _start_agent_message(
        self, text: str, *, is_notification: bool = False
    ) -> None:
        self._agent_task = self._start_background_task(
            lambda: self._send_message(text, is_notification=is_notification),
            name=(
                "agent-notification-response"
                if is_notification
                else "agent-response"
            ),
        )

    def _drain_pending_chat_messages(self) -> None:
        if self.agent is None or self._cancelling_agent_tasks:
            return
        active = self._agent_task
        if active is not None and not active.done():
            return
        if not self._pending_chat_messages:
            return
        text, is_notification = self._pending_chat_messages.popleft()
        self._start_agent_message(text, is_notification=is_notification)

    def _cancel_cleanup_finished(self, task: asyncio.Task[Any]) -> None:
        self._cancelling_agent_tasks.discard(task)
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            pass
        self.call_later(self._drain_pending_chat_messages)

    def on_chat_input_tab_complete(self, event: ChatInput.TabComplete) -> None:
        matches = complete(self.command_registry, event.text)
        if not matches:
            return
        popup = self.query_one(CompletionPopup)
        if len(matches) == 1:
            input_widget = self.query_one("#chat-input", ChatInput)
            input_widget.clear()
            input_widget.insert(matches[0][1] + " ")
        else:
            popup.show_pairs(matches)

    def on_chat_input_slash_menu_update(self, event: ChatInput.SlashMenuUpdate) -> None:
        popup = self.query_one(CompletionPopup)
        if event.prefix is None:
            popup.hide()
            return
        matches = complete(self.command_registry, event.prefix)
        if not matches:
            popup.hide()
            return
        popup.show_pairs(matches)

    def on_chat_input_at_file_request(self, event: ChatInput.AtFileRequest) -> None:
        work_dir = self.agent.work_dir if self.agent else os.getcwd()
        matches = scan_files_for_at(event.prefix, work_dir)
        if matches:
            popup = self.query_one(CompletionPopup)
            popup.show([f"@{m}" for m in matches])

    def on_completion_popup_selected(self, event: CompletionPopup.Selected) -> None:
        input_widget = self.query_one("#chat-input", ChatInput)
        selected = event.value
        text = input_widget.text
        if selected.startswith("@"):
            at_idx = text.rfind("@")
            if at_idx >= 0:
                input_widget.clear()
                input_widget.insert(text[:at_idx] + selected + " ")
                input_widget.focus()
                return
        input_widget.clear()
        input_widget.insert(selected + " ")
        input_widget.focus()

    def action_cycle_mode(self) -> None:
        if self.agent is None:
            return
        current = self.agent.permission_mode
        try:
            idx = _MODE_CYCLE.index(current)
        except ValueError:
            idx = 0
        next_mode = _MODE_CYCLE[(idx + 1) % len(_MODE_CYCLE)]
        try:
            self.agent.set_permission_mode(next_mode)
        except SandboxUnavailableError as exc:
            self._show_error(f"权限模式未切换，沙箱不可用：{exc}")
            return
        self._update_mode_label()

    def action_toggle_tool_blocks(self) -> None:
        for block in self.query(ToolCallBlock):
            if block._loading:
                continue
            block._collapsed = not block._collapsed
            if block._collapsed:
                block._render_collapsed()
            else:
                block._render_expanded()

        for summary in self.query(ToolGroupSummary):
            summary.toggle()
            parent = summary.parent
            if parent:
                for child in parent.children:
                    if isinstance(child, ToolCallBlock) and child.tool_name in COLLAPSIBLE_TOOLS:
                        child.display = summary._expanded

        for block in self.query(SubAgentBlock):
            if block._done:
                block._collapsed = not block._collapsed
                block._render_done()

    def action_cancel(self) -> None:
        if self._agent_task and not self._agent_task.done():
            task = self._agent_task
            has_live_turn_state = hasattr(self, "_active_tool_name")
            tool_name = getattr(self, "_active_tool_name", "") or "当前回合"
            self._agent_task = None
            cancelling = getattr(self, "_cancelling_agent_tasks", None)
            if cancelling is not None:
                cancelling.add(task)
            add_done_callback = getattr(task, "add_done_callback", None)
            if cancelling is not None and callable(add_done_callback):
                add_done_callback(self._cancel_cleanup_finished)
            task.cancel()
            if has_live_turn_state:
                self._finish_streaming()
            self._clear_pending_interaction_ui()
            if has_live_turn_state:
                self._show_system_message(f"{tool_name} · 已停止等待")
            return
        popup = self.query_one(CompletionPopup)
        if popup.is_visible:
            popup.hide()
            self.query_one("#chat-input", ChatInput).focus()
            return
        if getattr(self, "_managed_exit_confirmation", False):
            self._managed_exit_confirmation = False
            self._show_system_message("已返回，托管后台任务继续运行")

    def _clear_pending_interaction_ui(self) -> None:
        """Clear every inline interrupt surface after response or cancellation."""

        from mewcode.askuser_dialog import InlineAskUserWidget
        from mewcode.permission_dialog import InlinePermissionWidget
        from mewcode.plan_dialog import InlinePlanWidget

        self._pending_perm_request = None
        self._pending_askuser_event = None
        self._pending_plan_request = None
        for selector, widget_type in (
            ("#perm-inline", InlinePermissionWidget),
            ("#askuser-inline", InlineAskUserWidget),
            ("#plan-inline", InlinePlanWidget),
        ):
            try:
                self.query_one(selector, widget_type).remove()
            except Exception:  # noqa: BLE001 - cancellation cleanup is best effort
                continue
        try:
            input_widget = self.query_one("#chat-input")
            input_widget.disabled = False
            input_widget.focus()
        except Exception:  # noqa: BLE001 - cancellation cleanup is best effort
            return

    async def _prefetch_relevant_memories(self, query: str) -> str:
        """Run the recall selector as a side-query with an 8s timeout.

        Creates a fresh LLM client so the selector's system prompt is
        independent of the main conversation's system prompt. Returns the
        rendered system-reminder body, or "" on any failure / timeout.
        """
        if self.memory_manager is None or self._selected_provider is None:
            return ""

        provider = self._selected_provider
        user_dir = self.memory_manager.user_mem_dir
        project_dir = self.memory_manager.project_mem_dir

        async def selector(system_prompt: str, user_message: str) -> str:
            from mewcode.tools.base import StreamEnd, TextDelta

            side_client = create_client(provider)
            mini_conv = ConversationManager()
            mini_conv.history = [Message(role="user", content=user_message)]
            collected = ""
            async for event in side_client.stream(mini_conv, system=system_prompt):
                if isinstance(event, TextDelta):
                    collected += event.text
                elif isinstance(event, StreamEnd):
                    pass
            return collected

        try:
            results = await asyncio.wait_for(
                find_relevant_memories(
                    query=query,
                    user_mem_dir=user_dir,
                    project_mem_dir=project_dir,
                    recent_tools=None,
                    already_surfaced=None,
                    selector=selector,
                ),
                timeout=8.0,
            )
            return render_reminder(results)
        except (asyncio.TimeoutError, Exception):
            return ""

    async def _send_message(self, text: str, is_notification: bool = False) -> None:
        assert self.agent is not None

        if self._mcp_init_task and not self._mcp_init_task.done():
            self._show_system_message("Waiting for MCP servers to connect...")
            await self._mcp_init_task

        self._streaming = True
        chat = self.query_one("#chat-area", VerticalScroll)
        input_widget = self.query_one("#chat-input", ChatInput)

        if text and "@" in text:
            text = expand_at_refs(text, self.agent.work_dir)

        # Start memory recall prefetch before UI work.
        prefetch_task = asyncio.create_task(
            self._prefetch_relevant_memories(text)
        ) if text else None

        if text:
            user_row = Vertical(classes="user-row")
            await chat.mount(user_row)
            from rich.text import Text as RichText
            user_rich = RichText()
            user_rich.append("❯ ", style="bold color(80)")
            user_rich.append(text, style="bold color(255)")
            user_bubble = Static(user_rich, classes="message user-message")
            await user_row.mount(user_bubble)
            self.call_after_refresh(chat.scroll_end, animate=False)

            self.conversation.add_user_message(text)
            if self.session:
                self.session.append(Message(role="user", content=text))

        if self._mcp_instructions and not self._mcp_instructions_ok:
            self.conversation.add_system_reminder(self._mcp_instructions)
            self._mcp_instructions_ok = True

        # Collect prefetched recall with 3s timeout, inject as system-reminder.
        if prefetch_task is not None:
            try:
                reminder = await asyncio.wait_for(prefetch_task, timeout=3.0)
                if reminder:
                    self.conversation.add_system_reminder(reminder)
            except (asyncio.TimeoutError, Exception):
                pass

        history_cursor = len(self.conversation.history)

        # 准备 AI 回复区域
        ai_row = Vertical(classes="ai-row")
        await chat.mount(ai_row)
        streaming_label = Static("", classes="message ai-message")
        await ai_row.mount(streaming_label)

        accumulated_text = ""
        tool_blocks: dict[str, ToolCallBlock | SubAgentBlock] = {}

        # 在聊天区底部启动持续旋转的加载动画
        self._thinking_start = _time.monotonic()
        self._last_activity_at = self._thinking_start
        self._thinking_verb = random.choice(THINKING_VERBS)
        self._spinner_idx = 0
        self._spinner_label = Static(
            f"  {SPINNER_FRAMES[0]} {self._thinking_verb}…",
            id="spinner-live",
        )
        await chat.mount(self._spinner_label)

        # Mount teammate tree (initially hidden) below the spinner
        self._teammate_tree = TeammateTree(id="teammate-tree")
        self._teammate_tree.display = False
        await chat.mount(self._teammate_tree)
        self._start_teammate_polling()

        self.call_after_refresh(chat.scroll_end, animate=False)
        self._start_spinner()

        await asyncio.sleep(0)

        try:
            async for event in self.agent.run(self.conversation):
                if isinstance(
                    event,
                    (
                        ThinkingText,
                        StreamText,
                        ToolUseEvent,
                        ToolActivityEvent,
                        ToolResultEvent,
                    ),
                ):
                    self._last_activity_at = _time.monotonic()
                if isinstance(event, ThinkingText):
                    self.call_after_refresh(chat.scroll_end, animate=False)

                elif isinstance(event, StreamText):
                    if streaming_label is not None and not accumulated_text:
                        await streaming_label.remove()
                        streaming_label = Static("", classes="message ai-message")
                        await ai_row.mount(streaming_label)
                    accumulated_text += event.text
                    assert streaming_label is not None
                    from rich.text import Text as RichText
                    t = RichText()
                    t.append("● ", style="bold color(99)")
                    t.append(accumulated_text)
                    streaming_label.update(t)
                    self.call_after_refresh(chat.scroll_end, animate=False)

                elif isinstance(event, RetryEvent):
                    self._show_system_message(f"↻ Retrying: {event.reason}")

                elif isinstance(event, ToolUseEvent):
                    self._active_tool_name = event.tool_name
                    if accumulated_text:
                        if streaming_label is not None:
                            await streaming_label.remove()
                        from rich.text import Text as RichText
                        prefix = Static(RichText("●  ", style="bold color(99)"), classes="message")
                        await ai_row.mount(prefix)
                        md = Markdown(accumulated_text, classes="message ai-message")
                        await ai_row.mount(md)
                        streaming_label = None
                        accumulated_text = ""
                    elif streaming_label is not None:
                        await streaming_label.remove()
                        streaming_label = None

                    if _is_subagent_tool(event.tool_name):
                        agent_type = event.arguments.get("subagent_type", "")
                        desc = event.arguments.get("description", "")
                        block = SubAgentBlock(
                            agent_type or "agent",
                            desc,
                            classes="tool-block subagent-block",
                        )
                    else:
                        block = ToolCallBlock(
                            event.tool_name, event.arguments, classes="tool-block"
                        )
                    await ai_row.mount(block)
                    tool_blocks[event.tool_id] = block
                    self.call_after_refresh(chat.scroll_end, animate=False)

                elif isinstance(event, PermissionRequest):
                    await self._handle_permission_request(event)

                elif isinstance(event, AskUserEvent):
                    await self._handle_askuser(event)

                elif isinstance(event, PlanApprovalRequest):
                    await self._handle_plan_approval(event)

                elif isinstance(event, ToolResultEvent):
                    block = tool_blocks.get(event.tool_id)
                    if block:
                        block.set_result(event.output, event.is_error, event.elapsed)
                    self._active_tool_name = ""
                    self.call_after_refresh(chat.scroll_end, animate=False)

                elif isinstance(event, ToolActivityEvent):
                    block = tool_blocks.get(event.tool_id)
                    if isinstance(block, ToolCallBlock):
                        block.mark_activity(event.message)


                elif isinstance(event, TurnComplete):
                    if self.session:
                        for msg in self.conversation.history[history_cursor:]:
                            self.session.append(msg)
                        history_cursor = len(self.conversation.history)

                    collapsible = [
                        (tid, blk) for tid, blk in tool_blocks.items()
                        if isinstance(blk, ToolCallBlock)
                        and blk.tool_name in COLLAPSIBLE_TOOLS
                        and not blk._loading
                    ]
                    if len(collapsible) >= 2:
                        total_elapsed = sum(b._elapsed for _, b in collapsible)
                        summary = ToolGroupSummary(
                            len(collapsible), total_elapsed,
                            classes="tool-block tool-group-summary",
                        )
                        for _, blk in collapsible:
                            blk.display = False
                        await ai_row.mount(summary)

                    tool_blocks.clear()
                    ai_row = Vertical(classes="ai-row")
                    await chat.mount(ai_row)
                    streaming_label = Static("", classes="message ai-message")
                    await ai_row.mount(streaming_label)
                    accumulated_text = ""
                    self.call_after_refresh(chat.scroll_end, animate=False)

                elif isinstance(event, UsageEvent):
                    pass  # token 展示已移除

                elif isinstance(event, HookEvent):
                    status = "✓" if event.success else "✗"
                    self._show_system_message(
                        f"Hook [{event.hook_id}] {status} {event.output}"
                    )

                elif isinstance(event, CompactNotification):
                    self._show_system_message(event.message)
                    # auto_compact 已重写 conversation.history（摘要 +
                    # boundary + 保留尾部）。先持久化 boundary 记录，然后
                    # 将游标推进到重建后的历史末尾，这样 TurnComplete/LoopComplete
                    # 刷盘时只追加 boundary 之后的新消息，不会把已压缩的
                    # 前缀作为普通记录重复写入。
                    self._persist_compact_boundary(event)
                    history_cursor = len(self.conversation.history)

                elif isinstance(event, ErrorEvent):
                    self._show_error(event.message)

                elif isinstance(event, LoopComplete):
                    total_time = _time.monotonic() - self._thinking_start
                    done_label = Static(
                        f"✻ {_to_past_tense(self._thinking_verb)} for {total_time:.1f}s",
                        classes="message thinking-done",
                    )
                    await ai_row.mount(done_label)
                    if self.session:
                        for msg in self.conversation.history[history_cursor:]:
                            self.session.append(msg)
                        history_cursor = len(self.conversation.history)
                        self.session.update_usage(
                            input_tokens=self.agent.total_input_tokens,
                            output_tokens=self.agent.total_output_tokens,
                        )
                        self._start_background_task(
                            self._update_session_summary,
                            name="session-summary",
                            key="system:session-summary",
                        )

            # 收尾：渲染剩余的累积文本
            if accumulated_text and streaming_label is not None:
                await streaming_label.remove()
                md = Markdown(accumulated_text, classes="message ai-message")
                await ai_row.mount(md)
            elif streaming_label is not None:
                await streaming_label.remove()

            self.call_after_refresh(chat.scroll_end, animate=False)

        except asyncio.CancelledError:
            if self.session:
                for msg in self.conversation.history[history_cursor:]:
                    self.session.append(msg)
                history_cursor = len(self.conversation.history)
            if accumulated_text:
                if streaming_label is not None:
                    await streaming_label.remove()
                md = Markdown(
                    accumulated_text + "\n\n*[cancelled]*",
                    classes="message ai-message",
                )
                await ai_row.mount(md)
            if self.agent is not None:
                for tool_name, outcome in self.agent.take_cancellation_notifications():
                    self._show_system_message(outcome.user_text(tool_name))
            self._clear_pending_interaction_ui()
        except LLMError as e:
            self._show_error(str(e))
        finally:
            self._finish_streaming()
            input_widget.focus()

            await self._process_task_notifications()
            self.call_later(self._drain_pending_chat_messages)

    async def _process_task_notifications(self) -> None:
        completed = self.task_manager.poll_completed()
        if not completed or self.agent is None:
            return

        inject_task_notifications(self.conversation, completed)

        for task in completed:
            status_icon = "✓" if task.status == "completed" else "✗"
            self._show_system_message(
                f"{status_icon} 后台任务完成: [{task.id}] {task.name} — {task.status}"
            )

        self._queue_agent_message("", is_notification=True)

    async def _start_notification_polling(self) -> None:
        while True:
            await asyncio.sleep(2)
            if not self._streaming and self.agent is not None:
                await self._process_task_notifications()
                await self._process_mailbox_notifications()

    async def _process_mailbox_notifications(self) -> None:
        if not hasattr(self, "team_manager") or self.team_manager is None:
            return
        if self._streaming or self.agent is None:
            return
        notes = self.team_manager.drain_lead_mailbox()
        if not notes:
            return
        for note in notes:
            self.conversation.add_system_reminder(note)
        self._queue_agent_message("", is_notification=True)

    async def _handle_plan_approval(self, request: PlanApprovalRequest) -> None:
        from mewcode.plan_dialog import InlinePlanWidget

        chat = self.query_one("#chat-area", VerticalScroll)
        widget = InlinePlanWidget()
        self._pending_plan_request = request
        await chat.mount(widget)
        self.call_after_refresh(chat.scroll_end, animate=False)

    def on_inline_plan_widget_responded(
        self, event: InlinePlanWidget.Responded
    ) -> None:
        request = getattr(self, "_pending_plan_request", None)
        try:
            if request is not None and self.agent is not None:
                self.agent.submit_plan_approval(
                    request.request_id, event.permission_mode
                )
                self._update_mode_label()
        except ValueError:
            return
        finally:
            self._clear_pending_interaction_ui()

    async def _handle_askuser(self, event: AskUserEvent) -> None:
        from mewcode.askuser_dialog import InlineAskUserWidget

        chat = self.query_one("#chat-area", VerticalScroll)
        widget = InlineAskUserWidget(event.questions)
        self._pending_askuser_event = event
        await chat.mount(widget)
        self.call_after_refresh(chat.scroll_end, animate=False)

    def on_inline_ask_user_widget_responded(
        self, event: InlineAskUserWidget.Responded
    ) -> None:
        req = getattr(self, "_pending_askuser_event", None)
        try:
            if req is not None and self.agent is not None:
                self.agent.submit_interrupt_response(
                    req.request_id, event.answers if event.answers else {}
                )
        except ValueError:
            return
        finally:
            self._clear_pending_interaction_ui()

    def _start_spinner(self) -> None:
        """启动 braille spinner 动画（每帧 80ms）。"""
        if self._spinner_timer is not None:
            return
        self._spinner_timer = self.set_interval(0.08, self._tick_spinner)

    def _stop_spinner(self) -> None:
        """停止 spinner 动画。"""
        if self._spinner_timer is not None:
            self._spinner_timer.stop()
            self._spinner_timer = None

    def _finish_streaming(self) -> None:
        """清理所有 streaming 状态（取消或完成时调用）。"""
        self._streaming = False
        self._active_tool_name = ""
        self._stop_spinner()
        self._stop_teammate_polling()
        self._agent_task = None
        if self._teammate_tree is not None:
            self._teammate_tree.remove()
            self._teammate_tree = None
        if self._spinner_label is not None:
            self._spinner_label.remove()
            self._spinner_label = None

    def _tick_spinner(self) -> None:
        """推进持久 spinner 标签上的动画帧。"""
        self._spinner_idx += 1
        frame = SPINNER_FRAMES[self._spinner_idx % len(SPINNER_FRAMES)]
        elapsed = _time.monotonic() - self._thinking_start
        idle = _time.monotonic() - self._last_activity_at
        if self._spinner_label is not None:
            self._spinner_label.update(
                f"  {frame} {self._thinking_verb}…  "
                f"运行 {_format_elapsed(elapsed)} · "
                f"最近活动 {_format_elapsed(idle)}前 · Esc 取消"
            )
            if self._spinner_idx % 5 == 0:
                try:
                    self.query_one("#chat-area", VerticalScroll).scroll_end(animate=False)
                except Exception:
                    pass

    def _start_teammate_polling(self) -> None:
        """Start polling teammate progress every 0.5s."""
        if self._teammate_timer is not None:
            return
        self._teammate_timer = self.set_interval(0.5, self._tick_teammate_tree)

    def _stop_teammate_polling(self) -> None:
        """Stop the teammate progress polling timer."""
        if self._teammate_timer is not None:
            self._teammate_timer.stop()
            self._teammate_timer = None

    def _tick_teammate_tree(self) -> None:
        """Poll team_manager for teammate progress and update the tree widget."""
        if not hasattr(self, "team_manager") or self.team_manager is None:
            return
        if self._teammate_tree is None:
            return

        progress_list = self.team_manager.get_all_teammate_progress()

        if not progress_list:
            self._teammate_tree.display = False
            self._update_teammates_label(0)
            return

        # Update the reactive properties via mutate_reactive for list
        self._teammate_tree.teammates = list(progress_list)

        # Update leader tokens from main agent
        if self.agent:
            self._teammate_tree.leader_tokens = (
                self.agent.total_input_tokens + self.agent.total_output_tokens
            )

        self._teammate_tree.display = True
        active_count = sum(1 for p in progress_list if p.status == "running")
        self._update_teammates_label(active_count)

    def _update_teammates_label(self, count: int) -> None:
        """Update the teammates count in the status bar."""
        try:
            label = self.query_one("#teammates-label", Static)
            if count > 0:
                label.update(f"[cyan]● {count} teammate{'s' if count != 1 else ''}[/cyan]  ")
            else:
                label.update("")
        except Exception:
            pass

    async def _handle_permission_request(self, request: PermissionRequest) -> None:
        from mewcode.permission_dialog import InlinePermissionWidget

        chat = self.query_one("#chat-area", VerticalScroll)
        widget = InlinePermissionWidget(
            request.tool_name,
            request.description,
            allow_session=request.allow_session,
            allow_always=request.allow_always,
        )
        self._pending_perm_request = request
        await chat.mount(widget)
        self.call_after_refresh(chat.scroll_end, animate=False)

    def on_inline_permission_widget_responded(
        self, event: InlinePermissionWidget.Responded
    ) -> None:
        req = getattr(self, "_pending_perm_request", None)
        try:
            if req is not None and self.agent is not None:
                self.agent.submit_interrupt_response(req.request_id, event.response)
        except ValueError:
            return
        finally:
            self._clear_pending_interaction_ui()

    # -----------------------------------------------------------------
    # 恢复 session 的消息渲染
    # -----------------------------------------------------------------

    async def _render_restored_messages(self, messages: list[Message]) -> None:
        chat = self.query_one("#chat-area", VerticalScroll)
        await chat.remove_children()

        for msg in messages:
            if msg.tool_results or not msg.content:
                continue
            if msg.role == "user":
                row = Vertical(classes="user-row")
                await chat.mount(row)
                user_rich = RichText()
                user_rich.append("❯ ", style="bold color(80)")
                user_rich.append(msg.content, style="bold color(255)")
                bubble = Static(user_rich, classes="message user-message")
                await row.mount(bubble)
            elif msg.role == "assistant":
                row = Vertical(classes="ai-row")
                await chat.mount(row)
                md = Markdown(msg.content, classes="message ai-message")
                await row.mount(md)

        self.call_after_refresh(chat.scroll_end, animate=False)

    # -----------------------------------------------------------------
    # Session 摘要（异步后台生成）
    # -----------------------------------------------------------------

    async def _update_session_summary(self) -> None:
        if not self.session or not self.client or not self.agent:
            return
        try:
            summary = await generate_session_summary(
                self.client, self.conversation, self.agent.protocol
            )
            if summary:
                self.session.meta.summary = summary
                self.session.meta.save(
                    self.session._sessions_dir / f"{self.session.session_id}.meta"
                )
        except Exception:
            pass

    # -----------------------------------------------------------------
    # MCP
    # -----------------------------------------------------------------

    @staticmethod
    def _describe_mcp_connection(config: MCPServerConfig) -> str:
        if config.is_stdio:
            return "STDIO " + shlex.join([config.command or "", *config.args])
        return f"HTTP {config.url or ''}"

    def _describe_mcp_sandbox(self, config: MCPServerConfig) -> str:
        if not config.is_stdio:
            return "not applicable (remote HTTP service)"
        if self._sandbox_manager is None or self.agent is None:
            return "unavailable"
        policy = self._sandbox_manager.policy_for(
            self.agent.permission_mode,
            workspace_root=self.agent.work_dir,
        )
        status = self._sandbox_manager.status
        enforcement = "enforced" if status.enforced else "not enforced"
        network = "allowed" if policy.network_access else "denied"
        return (
            f"{status.backend} {enforcement}; mode={policy.mode.value}; "
            f"network={network}"
        )

    async def _request_mcp_server_trust(
        self,
        server_name: str,
        config: MCPServerConfig,
        fingerprint: str,
    ) -> bool:
        del fingerprint  # Bound by MCPServerTrustStore; not useful in the prompt text.
        from mewcode.permission_dialog import InlineMCPServerTrustWidget

        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()
        self._pending_mcp_trust_future = future
        chat = self.query_one("#chat-area", VerticalScroll)
        widget = InlineMCPServerTrustWidget(
            server_name=server_name,
            connection=self._describe_mcp_connection(config),
            sandbox=self._describe_mcp_sandbox(config),
        )
        await chat.mount(widget)
        self.call_after_refresh(chat.scroll_end, animate=False)
        return await future

    def on_inline_mcpserver_trust_widget_responded(
        self, event: InlineMCPServerTrustWidget.Responded
    ) -> None:
        from mewcode.permission_dialog import InlineMCPServerTrustWidget

        future = getattr(self, "_pending_mcp_trust_future", None)
        if future is not None and not future.done():
            future.set_result(event.approved)
        self._pending_mcp_trust_future = None
        try:
            self.query_one(
                "#mcp-trust-inline", InlineMCPServerTrustWidget
            ).remove()
        except Exception:
            pass
        try:
            self.query_one("#chat-input").disabled = False
        except Exception:
            pass

    async def _init_mcp(self) -> None:
        self._mcp_connecting = True
        self._update_mode_label()
        manager = MCPManager(
            self._mcp_policy,
            sandbox_backend=(
                self._sandbox_manager.backend
                if self._sandbox_manager is not None
                else None
            ),
            sandbox_policy=(
                self._sandbox_manager.policy_for(
                    self.agent.permission_mode,
                    workspace_root=self.agent.work_dir,
                )
                if self._sandbox_manager is not None and self.agent is not None
                else None
            ),
        )
        manager.load_configs(self._mcp_server_configs)
        tools_before = len(self.registry.list_tools())
        errors = await manager.register_all_tools(
            self.registry,
            request_server_trust=self._request_mcp_server_trust,
        )
        self.mcp_manager = manager
        if self._sandbox_manager is not None and self.agent is not None:
            await manager.rebind_sandbox(
                self._sandbox_manager.policy_for(
                    self.agent.permission_mode,
                    workspace_root=self.agent.work_dir,
                )
            )
        self._mcp_connecting = False
        self._update_mode_label()
        for err in errors:
            self._show_system_message(f"MCP warning: {err}")
        tools_after = len(self.registry.list_tools())
        mcp_tools = tools_after - tools_before
        server_count = len(manager._clients)
        if server_count > 0:
            self._mcp_server_info = (
                f"Connected to {server_count} MCP server(s), {mcp_tools} tools registered"
            )
        if server_count > 0 and mcp_tools > 0:
            parts = []
            for cfg in self._mcp_server_configs:
                srv_name = cfg.name if hasattr(cfg, 'name') else str(cfg)
                tool_names = []
                for tool in self.registry.list_tools():
                    identity = getattr(tool, "mcp_identity", None)
                    if (
                        getattr(tool, "authorization_kind", "") == "mcp"
                        and identity is not None
                        and identity.server == srv_name
                    ):
                        tool_names.append(tool.name)
                section = f"## {srv_name}\n"
                if tool_names:
                    section += "Available tools: " + ", ".join(tool_names)
                parts.append(section)
            self._mcp_instructions = (
                "# MCP Server Instructions\n\n"
                "The following MCP servers are connected. "
                "Use their tools when the user asks.\n\n"
                + "\n\n".join(parts)
            )

    def _schedule_mcp_boundary_sync(
        self,
        work_dir: str,
        mode: PermissionMode,
    ) -> None:
        self._pending_mcp_boundary = (work_dir, mode)
        file_worker = self._file_worker
        if file_worker is not None:
            if (
                self._file_worker_boundary_task is None
                or self._file_worker_boundary_task.done()
            ):
                self._file_worker_boundary_task = self._start_background_task(
                    lambda: file_worker.rebind(
                        ToolExecutionContext(
                            working_directory=work_dir,
                            sandbox_policy=(
                                self._sandbox_manager.policy_for(
                                    mode, workspace_root=work_dir
                                )
                                if self._sandbox_manager is not None
                                else None
                            ),
                        )
                    ),
                    name="file-worker-boundary-sync",
                    key="system:file-worker-boundary-sync",
                )
        if self.mcp_manager is None or self._sandbox_manager is None:
            return
        if self._mcp_boundary_task is None or self._mcp_boundary_task.done():
            self._mcp_boundary_task = self._start_background_task(
                self._sync_mcp_execution_boundary,
                name="mcp-boundary-sync",
                key="system:mcp-boundary-sync",
            )

    async def _sync_mcp_execution_boundary(self) -> None:
        while self._pending_mcp_boundary is not None:
            work_dir, mode = self._pending_mcp_boundary
            self._pending_mcp_boundary = None
            manager = self.mcp_manager
            sandbox = self._sandbox_manager
            if manager is None or sandbox is None:
                return
            try:
                await manager.rebind_sandbox(
                    sandbox.policy_for(mode, workspace_root=work_dir)
                )
            except Exception as exc:
                self._show_error(f"Failed to update MCP sandbox boundary: {exc}")
                return

    async def _shutdown_mcp(self) -> None:
        if self._mcp_boundary_task is not None:
            self._mcp_boundary_task.cancel()
            try:
                await self._mcp_boundary_task
            except (asyncio.CancelledError, Exception):
                pass
            self._mcp_boundary_task = None
        if self._mcp_init_task is not None:
            self._mcp_init_task.cancel()
            try:
                await self._mcp_init_task
            except (asyncio.CancelledError, Exception):
                pass
            self._mcp_init_task = None
        if self.mcp_manager is not None:
            await self.mcp_manager.shutdown()
            self.mcp_manager = None

    async def _shutdown_background_tasks(self, *, timeout: float = 3.0) -> None:
        pending = await self.task_supervisor.shutdown(timeout=timeout)
        for record in pending:
            log.warning(
                "Background task still running during exit: %s (%s)",
                record.name,
                record.id,
            )

    async def _run_shutdown_task(
        self,
        factory: Any,
        *,
        kind: TaskKind,
        name: str,
        timeout: float,
    ) -> None:
        record = self.task_supervisor.start(
            factory,
            kind=kind,
            name=name,
            owner="app-shutdown",
            allow_during_shutdown=True,
        )
        try:
            await asyncio.wait_for(
                self.task_supervisor.wait(record.id), timeout=timeout
            )
        except asyncio.TimeoutError:
            self.task_supervisor.cancel(record.id)
            try:
                await asyncio.wait_for(
                    self.task_supervisor.wait(record.id), timeout=1.0
                )
            except asyncio.TimeoutError:
                pass
            log.warning("%s timed out during exit", name)

    # -----------------------------------------------------------------
    # 退出
    # -----------------------------------------------------------------

    async def action_handle_ctrl_c(self) -> None:
        if self._streaming:
            self.action_cancel()
            return

        if getattr(self, "_managed_exit_confirmation", False):
            self._managed_exit_confirmation = False
        elif self.process_task_manager.active_tasks:
            lines = [
                f"仍有 {len(self.process_task_manager.active_tasks)} 个托管后台任务正在运行："
            ]
            for index, task in enumerate(
                self.process_task_manager.active_tasks, start=1
            ):
                elapsed = (datetime.now(UTC) - task.started_at).total_seconds()
                lines.append(f"{index}. {task.name} 已运行 {elapsed:.0f} 秒")
            lines.extend(
                (
                    "退出将终止这些任务及其子进程。",
                    "[再次按 Ctrl+C：终止任务并退出] [Esc：返回]",
                )
            )
            self._managed_exit_confirmation = True
            self._show_system_message("\n".join(lines))
            return

        if getattr(self, "_exit_requested", False):
            self.exit()
            return
        self._exit_requested = True

        async def _cleanup() -> None:
            pending_processes = await self.process_task_manager.shutdown()
            for task in pending_processes:
                log.warning(
                    "Managed process did not stop during exit: %s (%s)",
                    task.name,
                    task.id,
                )
            pending_subagents = await self.task_manager.shutdown(timeout=1.0)
            for task_id in pending_subagents:
                log.warning("Sub-agent did not stop during exit: %s", task_id)

            # Stop internal producers before finalizers.
            await self._shutdown_background_tasks(timeout=2.0)

            agent = self.agent
            if agent and agent.memory_manager:
                await self._run_shutdown_task(
                    lambda: agent._extract_memories(self.conversation),
                    kind=TaskKind.MEMORY,
                    name="final-memory-extraction",
                    timeout=2.0,
                )

            if self.agent:
                await self.agent.close()

            await self._shutdown_mcp()

            if hasattr(self, 'team_manager'):
                for name in list(self.team_manager._teams):
                    try:
                        team = self.team_manager._teams[name]
                        for m in team.members:
                            team.set_member_active(m.name, False)
                        self.team_manager.delete_team(name)
                    except Exception:
                        log.exception("Failed to clean up team '%s'", name)

            if self.session:
                self.session.close()

            if self._file_worker_boundary_task is not None:
                self._file_worker_boundary_task.cancel()
                try:
                    await self._file_worker_boundary_task
                except (asyncio.CancelledError, Exception):
                    pass
            if self._file_worker is not None:
                await self._file_worker.close()

            if self._sandbox_manager is not None:
                self._sandbox_manager.close()

        try:
            await asyncio.wait_for(_cleanup(), timeout=15.0)
        except asyncio.TimeoutError:
            if self._file_worker is not None:
                self._file_worker.terminate_nowait()
            log.error("Application cleanup timed out after 15 seconds")
        except Exception:
            log.exception("Application cleanup failed")
        self.exit()

    def _show_error(self, text: str) -> None:
        chat = self.query_one("#chat-area", VerticalScroll)
        error_widget = Static(f"✖ {text}", classes="message error-message")
        chat.mount(error_widget)
        self.call_after_refresh(chat.scroll_end, animate=False)

    def _show_system_message(self, text: str) -> None:
        chat = self.query_one("#chat-area", VerticalScroll)
        msg = Static(f"  {text}", classes="message system-message")
        chat.mount(msg)
        self.call_after_refresh(chat.scroll_end, animate=False)

    _MODE_DISPLAY = {
        PermissionMode.DEFAULT: "default",
        PermissionMode.ACCEPT_EDITS: "accept-edits",
        PermissionMode.PLAN: "plan",
        PermissionMode.BYPASS: "bypassPermissions",
    }

    def _update_mode_label(self) -> None:
        if self.agent:
            perm = self.agent.permission_mode
            display = self._MODE_DISPLAY.get(perm, perm.value)
            color = _MODE_COLORS.get(perm, "dim")
            label = self.query_one("#mode-label", Static)
            if perm == PermissionMode.DEFAULT:
                label.update(f"[{color}]{display}[/{color}]")
            else:
                label.update(f"[{color}]{display}[/{color}]  (shift+tab to cycle)")
        try:
            model_label = self.query_one("#model-label", Static)
            model_text = self._selected_provider.model if self._selected_provider else ""
            if self._mcp_connecting:
                model_label.update(f"[yellow]MCP connecting…[/yellow]  {model_text}")
            else:
                model_label.update(model_text)
        except Exception:
            pass

    def _update_token_label(self, input_tokens: int, output_tokens: int) -> None:
        pass  # token 标签已从 UI 中移除
