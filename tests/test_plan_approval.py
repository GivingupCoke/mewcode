from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel

from mewcode.app import MewCodeApp
from mewcode.conversation import ConversationManager
from mewcode.langgraph_runtime.agent import LangChainRuntimeAgent
from mewcode.line_terminal import LineTerminalRunner
from mewcode.permissions import (
    DangerousCommandDetector,
    PathSandbox,
    PermissionChecker,
    PermissionMode,
    RuleEngine,
)
from mewcode.plan_dialog import _OPTIONS, InlinePlanWidget
from mewcode.runtime.events import PlanApprovalRequest, StreamText, ToolResultEvent
from mewcode.tools import ToolRegistry
from mewcode.tools.base import Tool, ToolResult
from mewcode.tools.exit_plan_mode import ExitPlanModeTool


class _PlanAgent:
    def __init__(self) -> None:
        self.registry = SimpleNamespace(get=lambda _name: None)
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.permission_mode = PermissionMode.PLAN
        self.permission_checker = None
        self.session_id = "plan-session"
        self.file_history = None
        self.plan_responses: list[tuple[str, PermissionMode | None]] = []

    def submit_plan_approval(
        self, request_id: str, permission_mode: PermissionMode | None
    ) -> None:
        self.plan_responses.append((request_id, permission_mode))


class _WriteParams(BaseModel):
    value: int


class _WriteTool(Tool):
    name = "Write"
    description = "write a value"
    params_model = _WriteParams
    category = "write"

    def __init__(self, calls: list[int]) -> None:
        self.calls = calls

    async def execute(self, params: BaseModel) -> ToolResult:
        assert isinstance(params, _WriteParams)
        self.calls.append(params.value)
        return ToolResult(f"wrote:{params.value}")


class _PlanContentParams(BaseModel):
    content: str


class _PlanContentTool(Tool):
    name = "WritePlan"
    description = "write the current plan"
    params_model = _PlanContentParams
    category = "read"

    def __init__(self, path: Path, writes: list[str]) -> None:
        self.path = path
        self.writes = writes

    async def execute(self, params: BaseModel) -> ToolResult:
        assert isinstance(params, _PlanContentParams)
        self.path.write_text(params.content, encoding="utf-8")
        self.writes.append(params.content)
        return ToolResult("plan written")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected_mode"),
    [
        ("1", PermissionMode.DONT_ASK),
        ("dontAsk", PermissionMode.DONT_ASK),
        ("2", PermissionMode.BYPASS),
        ("bypassPermissions", PermissionMode.BYPASS),
        ("cancel", None),
        (None, None),
    ],
)
async def test_line_plan_approval_uses_shared_permission_modes(
    answer: str | None, expected_mode: PermissionMode | None
) -> None:
    agent = _PlanAgent()
    runner = LineTerminalRunner(agent, input_fn=lambda _prompt: answer)  # type: ignore[arg-type]
    event = PlanApprovalRequest("plan-request", "plan.md", "Write the feature")

    await runner._approve_plan(event)

    assert agent.plan_responses == [("plan-request", expected_mode)]


@pytest.mark.asyncio
async def test_line_plan_approval_warns_about_bypass_scope() -> None:
    prompts: list[str] = []

    def read_input(prompt: str) -> str:
        prompts.append(prompt)
        return "cancel"

    runner = LineTerminalRunner(_PlanAgent(), input_fn=read_input)  # type: ignore[arg-type]

    await runner._approve_plan(
        PlanApprovalRequest("plan-request", "plan.md", "Write the feature")
    )

    assert "bypassPermissions" in prompts[0]
    assert "bypasses permission rules and sandbox restrictions" in prompts[0]


def test_graphical_plan_dialog_exposes_only_existing_permission_modes() -> None:
    assert [permission_mode for _label, permission_mode in _OPTIONS] == [
        PermissionMode.DONT_ASK,
        PermissionMode.BYPASS,
    ]
    assert "dontAsk" in _OPTIONS[0][0]
    assert "bypassPermissions" in _OPTIONS[1][0]
    assert "bypass" in _OPTIONS[1][0].lower()


def test_graphical_status_uses_canonical_bypass_permission_name() -> None:
    assert (
        MewCodeApp._MODE_DISPLAY[PermissionMode.BYPASS] == PermissionMode.BYPASS.value
    )


def test_graphical_cancel_clears_all_pending_interaction_state() -> None:
    class _Popup:
        is_visible = False

    class _Task:
        def __init__(self) -> None:
            self.cancel_called = False

        def done(self) -> bool:
            return False

        def cancel(self) -> None:
            self.cancel_called = True

    class _Removable:
        def __init__(self) -> None:
            self.removed = False

        def remove(self) -> None:
            self.removed = True

    class _Input:
        def __init__(self) -> None:
            self.disabled = True
            self.focused = False

        def focus(self) -> None:
            self.focused = True

    app = MewCodeApp.__new__(MewCodeApp)
    task = _Task()
    input_widget = _Input()
    widgets = {
        "#perm-inline": _Removable(),
        "#askuser-inline": _Removable(),
        "#plan-inline": _Removable(),
    }
    app._agent_task = task  # type: ignore[assignment]
    app._pending_perm_request = object()
    app._pending_askuser_event = object()
    app._pending_plan_request = object()

    def query_one(selector, *_args):
        if not isinstance(selector, str):
            return _Popup()
        if selector == "#chat-input":
            return input_widget
        return widgets[selector]

    app.query_one = query_one  # type: ignore[method-assign]

    app.action_cancel()

    assert task.cancel_called is True
    assert app._pending_perm_request is None
    assert app._pending_askuser_event is None
    assert app._pending_plan_request is None
    assert all(widget.removed for widget in widgets.values())
    assert input_widget.disabled is False
    assert input_widget.focused is True


@pytest.mark.parametrize(
    "permission_mode", [PermissionMode.DONT_ASK, PermissionMode.BYPASS]
)
def test_graphical_plan_approval_uses_shared_runtime_method(
    permission_mode: PermissionMode,
) -> None:
    class _Removable:
        def remove(self) -> None:
            return None

    class _Input:
        disabled = True

        def focus(self) -> None:
            return None

    agent = _PlanAgent()
    app = MewCodeApp.__new__(MewCodeApp)
    app.agent = agent  # type: ignore[assignment]
    app._pending_plan_request = PlanApprovalRequest(
        "graphical-plan-request", "plan.md", "Write the feature"
    )
    app.query_one = lambda selector, *_args: (  # type: ignore[method-assign]
        _Removable() if selector == "#plan-inline" else _Input()
    )
    app._update_mode_label = lambda: None  # type: ignore[method-assign]

    app.on_inline_plan_widget_responded(InlinePlanWidget.Responded(permission_mode))

    assert agent.plan_responses == [("graphical-plan-request", permission_mode)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "permission_mode", [PermissionMode.DONT_ASK, PermissionMode.BYPASS]
)
async def test_runtime_applies_plan_permission_mode_before_resuming(
    permission_mode: PermissionMode,
) -> None:
    checker = SimpleNamespace(
        mode=PermissionMode.PLAN,
        plan_file_path="plan.md",
        sandbox_manager=None,
    )
    runtime = LangChainRuntimeAgent(
        registry=ToolRegistry(),
        protocol="anthropic",
        permission_checker=checker,  # type: ignore[arg-type]
    )
    future = asyncio.get_running_loop().create_future()
    runtime._pending_responses["plan-request"] = future

    runtime.submit_plan_approval("plan-request", permission_mode)

    assert runtime.permission_mode is permission_mode
    assert checker.mode is permission_mode
    assert await future == {
        "approved": True,
        "permission_mode": permission_mode.value,
    }


@pytest.mark.asyncio
async def test_runtime_plan_cancellation_stays_in_plan_mode() -> None:
    checker = SimpleNamespace(
        mode=PermissionMode.PLAN,
        plan_file_path="plan.md",
        sandbox_manager=None,
    )
    runtime = LangChainRuntimeAgent(
        registry=ToolRegistry(),
        protocol="anthropic",
        permission_checker=checker,  # type: ignore[arg-type]
    )
    future = asyncio.get_running_loop().create_future()
    runtime._pending_responses["plan-request"] = future

    runtime.submit_plan_approval("plan-request", None)

    assert runtime.permission_mode is PermissionMode.PLAN
    assert checker.mode is PermissionMode.PLAN
    assert await future == {"approved": False}


@pytest.mark.asyncio
async def test_runtime_rejects_unapproved_plan_target_mode() -> None:
    runtime = LangChainRuntimeAgent(
        registry=ToolRegistry(),
        protocol="anthropic",
    )
    runtime.set_permission_mode(PermissionMode.PLAN)
    future = asyncio.get_running_loop().create_future()
    runtime._pending_responses["plan-request"] = future

    with pytest.raises(ValueError, match="dontAsk or bypassPermissions"):
        runtime.submit_plan_approval("plan-request", PermissionMode.DEFAULT)

    assert runtime.permission_mode is PermissionMode.PLAN
    assert future.done() is False


@pytest.mark.asyncio
async def test_plan_approval_reads_plan_after_preceding_tool_finishes(
    tmp_path: Path,
) -> None:
    class _WriteThenExitModel:
        def __init__(self) -> None:
            self.invocations = 0

        def bind(self, **_kwargs):
            return self

        def bind_tools(self, _tools, **_kwargs):
            return self

        async def ainvoke(self, _messages, **_kwargs):
            self.invocations += 1
            if self.invocations == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "write-plan",
                            "name": "WritePlan",
                            "args": {"content": "NEW PLAN"},
                        },
                        {"id": "exit-plan", "name": "ExitPlanMode", "args": {}},
                    ],
                )
            return AIMessage(content="done")

    writes: list[str] = []
    registry = ToolRegistry()
    runtime = LangChainRuntimeAgent(
        model=_WriteThenExitModel(),
        registry=registry,
        protocol="anthropic",
        checkpointer=InMemorySaver(),
        work_dir=str(tmp_path),
        session_id="ordered-plan-approval",
    )
    runtime.set_permission_mode(PermissionMode.PLAN)
    plan_path = runtime._get_plan_path()
    plan_path.write_text("OLD PLAN", encoding="utf-8")
    registry.register(_PlanContentTool(plan_path, writes))
    registry.register(
        ExitPlanModeTool(
            is_plan_mode=lambda: runtime.plan_mode,
            plan_exists=plan_path.exists,
        )
    )
    conversation = ConversationManager()
    conversation.add_user_message("finish the plan")

    approvals: list[tuple[str, list[str]]] = []
    plan_results: list[ToolResultEvent] = []
    async for event in runtime.run(conversation):
        if isinstance(event, PlanApprovalRequest):
            approvals.append((event.plan_content, list(writes)))
            runtime.submit_plan_approval(event.request_id, PermissionMode.DONT_ASK)
        elif isinstance(event, ToolResultEvent) and event.tool_name == "ExitPlanMode":
            plan_results.append(event)

    assert approvals == [("NEW PLAN", ["NEW PLAN"])]
    assert writes == ["NEW PLAN"]
    assert plan_path.read_text(encoding="utf-8") == "NEW PLAN"
    assert len(plan_results) == 1
    assert plan_results[0].is_error is False
    assert plan_results[0].output == "Plan approved. Continue with implementation."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_in_plan_mode", "create_plan", "expected_error"),
    [
        (False, True, "You are not in plan mode"),
        (True, False, "No plan file found"),
    ],
)
async def test_exit_plan_mode_checks_preconditions_before_requesting_approval(
    tmp_path: Path,
    start_in_plan_mode: bool,
    create_plan: bool,
    expected_error: str,
) -> None:
    class _ExitModel:
        def __init__(self) -> None:
            self.invocations = 0

        def bind(self, **_kwargs):
            return self

        def bind_tools(self, _tools, **_kwargs):
            return self

        async def ainvoke(self, _messages, **_kwargs):
            self.invocations += 1
            if self.invocations == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "exit-plan", "name": "ExitPlanMode", "args": {}}
                    ],
                )
            return AIMessage(content="done")

    registry = ToolRegistry()
    runtime = LangChainRuntimeAgent(
        model=_ExitModel(),
        registry=registry,
        protocol="anthropic",
        checkpointer=InMemorySaver(),
        work_dir=str(tmp_path),
        session_id=f"plan-precondition-{start_in_plan_mode}-{create_plan}",
    )
    if start_in_plan_mode:
        runtime.set_permission_mode(PermissionMode.PLAN)
    plan_path = runtime._get_plan_path()
    if create_plan:
        plan_path.write_text("PLAN", encoding="utf-8")
    registry.register(
        ExitPlanModeTool(
            is_plan_mode=lambda: runtime.plan_mode,
            plan_exists=plan_path.exists,
        )
    )
    conversation = ConversationManager()
    conversation.add_user_message("exit plan mode")

    approval_requests = 0
    results: list[ToolResultEvent] = []
    async for event in runtime.run(conversation):
        if isinstance(event, PlanApprovalRequest):
            approval_requests += 1
            runtime.submit_interrupt_response(event.request_id, {"approved": False})
        elif isinstance(event, ToolResultEvent):
            results.append(event)

    assert approval_requests == 0
    assert any(result.is_error and expected_error in result.output for result in results)


@pytest.mark.asyncio
async def test_dont_ask_plan_approval_allows_following_write(tmp_path) -> None:
    class _PlanThenWriteModel:
        def __init__(self) -> None:
            self.invocations = 0

        def bind(self, **_kwargs):
            return self

        def bind_tools(self, _tools, **_kwargs):
            return self

        async def ainvoke(self, _messages, **_kwargs):
            self.invocations += 1
            if self.invocations == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "exit-plan", "name": "ExitPlanMode", "args": {}}
                    ],
                )
            if self.invocations == 2:
                return AIMessage(
                    content="",
                    tool_calls=[{"id": "write", "name": "Write", "args": {"value": 7}}],
                )
            return AIMessage(content="done")

    calls: list[int] = []
    registry = ToolRegistry()
    registry.register(ExitPlanModeTool())
    registry.register(_WriteTool(calls))
    checker = PermissionChecker(
        detector=DangerousCommandDetector(),
        sandbox=PathSandbox(str(tmp_path)),
        rule_engine=RuleEngine(),
        mode=PermissionMode.PLAN,
    )
    runtime = LangChainRuntimeAgent(
        model=_PlanThenWriteModel(),
        registry=registry,
        protocol="anthropic",
        permission_checker=checker,
        checkpointer=InMemorySaver(),
        work_dir=str(tmp_path),
        session_id="approved-plan-write",
    )
    conversation = ConversationManager()
    conversation.add_user_message("implement the plan")

    events = []
    async for event in runtime.run(conversation):
        events.append(event)
        if isinstance(event, PlanApprovalRequest):
            runtime.submit_plan_approval(event.request_id, PermissionMode.DONT_ASK)

    assert calls == [7]
    assert runtime.permission_mode is PermissionMode.DONT_ASK
    assert "done" in "".join(
        event.text for event in events if isinstance(event, StreamText)
    )
