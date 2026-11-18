"""Exercise redraws against terminal cells, not just the bytes written."""

from pathlib import Path
import asyncio
from types import SimpleNamespace

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth

from mewcode.line_terminal import LineTerminalRunner, LineTranscript, _LineInput
from mewcode.conversation import ConversationManager
from mewcode.runtime.events import LoopComplete, PermissionRequest, PermissionResponse, StreamText, ToolResultEvent, ToolUseEvent


class CellOutput(DummyOutput):
    """Small terminal surface implementing the renderer's cursor/erase calls."""

    def __init__(self):
        self.x = 0
        self.y = 0
        self.cells = {}

    def get_size(self):
        return Size(rows=30, columns=60)

    def write(self, text):
        for char in text:
            if char == "\r":
                self.x = 0
            elif char == "\n":
                self.y += 1
                self.x = 0
            else:
                width = get_cwidth(char)
                if self.x + width > self.get_size().columns:
                    self.y += 1
                    self.x = 0
                self.cells[self.y, self.x] = char
                for offset in range(1, width):
                    self.cells[self.y, self.x + offset] = ""
                self.x += width

    def cursor_backward(self, amount):
        self.x = max(0, self.x - amount)

    def cursor_forward(self, amount):
        self.x += amount

    def cursor_up(self, amount):
        self.y = max(0, self.y - amount)

    def cursor_down(self, amount):
        self.y += amount

    def erase_down(self):
        self.cells = {
            pos: value for pos, value in self.cells.items()
            if pos < (self.y, self.x)
        }

    def erase_end_of_line(self):
        self.cells = {
            pos: value for pos, value in self.cells.items()
            if pos[0] != self.y or pos[1] < self.x
        }

    def visible(self):
        last_row = max((pos[0] for pos in self.cells), default=0)
        return "\n".join(
            "".join(self.cells.get((y, x), " ") for x in range(60)).rstrip()
            for y in range(last_row + 1)
        ).rstrip()


@pytest.mark.asyncio
@pytest.mark.parametrize("chunks", [
    ["Hello", " world", "."],
    ["你好", "！我是 MewCode", "。"],
    ["第一行\n\n第", "二行", "。\n最后", "一行。"],
    ["中文回复" * 8, "，换行之前也应该保留", "。"],
])
async def test_stream_survives_real_application_redraws(chunks):
    surface = CellOutput()
    runner = LineTerminalRunner.__new__(LineTerminalRunner)
    runner.transcript = LineTranscript(surface)
    runner._output_queue = asyncio.Queue()
    runner._output_worker_task = None
    runner._stream_active = False
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=surface):
        runner.input = _LineInput(
            runner.transcript, statusline=lambda: "Ready",
            pre_run=runner._start_output_worker,
        )
        await runner.input.start()
        # Tasks created by the application's pre_run inherit its context.
        await asyncio.sleep(0)
        runner._append_transcript(None, "USER hello")
        await runner.drain_output()
        expected = ""
        try:
            pipe.send_text("next question")
            await asyncio.sleep(0.03)
            for chunk in chunks:
                expected += chunk
                runner._stream_transcript(chunk)
                runner._stream_active = True
                await runner.drain_output()
                runner.input._application.invalidate()
                await asyncio.sleep(0.03)
                # Normalize visual wrapping while retaining logical blank lines.
                visible = surface.visible().replace("\n", "")
                assert expected.replace("\n", "") in visible
                assert "next question" in visible
                assert runner.input._buffer.text == "next question"
            runner._finish_stream()
            runner._append_transcript("tool", "done")
            await runner.drain_output()
            visible = surface.visible().replace("\n", "")
            assert expected.replace("\n", "") in visible
            assert visible.count(expected.replace("\n", "")) == 1
            assert visible.index(expected.replace("\n", "")) < visible.index("[tool] done")
        finally:
            await runner._stop_output_worker()
            await runner.input.close()
        # The response must remain in scrollback after the editor disappears.
        assert expected.replace("\n", "") in surface.visible().replace("\n", "")
        if all(sum(get_cwidth(char) for char in line) <= 60 for line in expected.split("\n")):
            assert expected in surface.visible()


@pytest.mark.asyncio
async def test_compact_tool_record_and_reply_survive_redraw_and_completion():
    started = asyncio.Event()
    release = asyncio.Event()

    class Agent:
        registry = SimpleNamespace(get=lambda name: None)
        permission_mode = SimpleNamespace(value="default")
        permission_checker = None
        total_input_tokens = total_output_tokens = 0

        async def run(self, conversation):
            yield StreamText("我来查看目录。")
            yield ToolUseEvent("Bash", "one", {"command": "ls -la"})
            started.set()
            await release.wait()
            yield ToolResultEvent("one", "Bash", "STDOUT:\nraw file list", False, 0.1)
            yield StreamText("目录包含")
            await asyncio.sleep(0.03)
            yield StreamText("项目和配置文件。")
            yield LoopComplete(1)

    surface = CellOutput()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=surface):
        runner = LineTerminalRunner(Agent(), transcript=LineTranscript(surface))
        runner.input.statusline = lambda: runner._run_state
        await runner.input.start()
        await asyncio.sleep(0)
        turn = asyncio.create_task(runner._run_turn("查看目录", ConversationManager()))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            await runner.drain_output()
            await asyncio.sleep(0.03)
            assert "命令 · ls -la" in surface.visible()
            assert "✓" not in surface.visible()
            release.set()
            await asyncio.wait_for(turn, timeout=1)
            await runner.drain_output()
            visible = surface.visible()
            assert visible.count("✓ 命令 · ls -la") == 1
            assert "raw file list" not in visible and "[tool]" not in visible
            assert "目录包含项目和配置文件。" in visible
            assert visible.index("我来查看目录。") < visible.index("✓") < visible.index("目录包含")
        finally:
            release.set()
            await turn
            await runner._stop_output_worker()
            await runner.input.close()
        assert "目录包含项目和配置文件。" in surface.visible()


@pytest.mark.asyncio
@pytest.mark.parametrize("rows,columns", [(30, 60), (16, 32)])
async def test_working_animation_approval_scroll_and_reply_use_real_cells(rows, columns):
    started = asyncio.Event()
    release = asyncio.Event()
    response = []
    steered = []
    command = f"find {Path.home() / 'projects'} " + " -name 'a-very-long-document-name.md'" * 15 + " END_OF_COMMAND"

    class Surface(CellOutput):
        def get_size(self):
            return Size(rows=rows, columns=columns)

    class Agent:
        registry = SimpleNamespace(get=lambda name: None)
        permission_mode = SimpleNamespace(value="default")
        permission_checker = None
        total_input_tokens = total_output_tokens = 0
        work_dir = str(Path.home())

        async def run(self, conversation):
            started.set()
            await release.wait()
            yield StreamText("查看文档。")
            yield ToolUseEvent("Bash", "one", {"command": command})
            yield PermissionRequest("req", "Bash", "搜索项目文档", {"command": command}, allow_session=True)
            yield ToolResultEvent("one", "Bash", "raw output", False, 0.1)
            yield StreamText("文档搜索完成。")
            yield LoopComplete(1)

        def submit_interrupt_response(self, request_id, answer):
            response.append(answer)

        def steer(self, text):
            steered.append(text)

    surface = Surface()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=surface):
        runner = LineTerminalRunner(Agent(), transcript=LineTranscript(surface))
        await runner.input.start()
        await asyncio.sleep(0)
        turn = asyncio.create_task(runner._run_turn("查看文档", ConversationManager()))
        try:
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.sleep(0.05)
            first_tick = runner._working_tick
            assert "Working" in surface.visible()
            pipe.send_text("queued\rdraft")
            await asyncio.sleep(0.15)
            assert runner._working_tick > first_tick
            release.set()
            for _ in range(30):
                if runner.input._approval is not None:
                    break
                await asyncio.sleep(0.02)
            assert runner.input._approval is not None
            paused_tick = runner._working_tick
            await asyncio.sleep(0.15)
            assert runner._working_tick == paused_tick
            visible = surface.visible()
            assert "需要批准操作" in visible
            assert "允许这一次" in visible and "拒绝" in visible
            assert "Working" not in visible
            assert "Ask MewCode" not in visible and "[permission]" not in visible
            pipe.send_text("\x1b[6~" * 25)
            await asyncio.sleep(0.1)
            assert "END_OF_COMMAND" in surface.visible().replace("\n", "")
            assert "允许这一次" in surface.visible()
            pipe.send_text("y")
            await asyncio.wait_for(turn, 1)
            await runner.drain_output()
            assert response == [PermissionResponse.ALLOW]
            # Text sent while the model works is steering for this turn; the
            # unsent draft stays in the editor through the approval.
            assert steered == ["queued"]
            assert runner.input._buffer.text == "draft"
            assert "文档搜索完成。" in surface.visible()
            assert "[permission]" not in surface.visible()
            assert runner._tool_status_task is None
            assert runner._render_working() == ""
        finally:
            release.set()
            if not turn.done():
                turn.cancel()
            await turn
            await runner._stop_output_worker()
            await runner.input.close()


@pytest.mark.asyncio
async def test_escape_settles_parallel_tools_with_one_cancel_message():
    ready = asyncio.Event()

    class Agent:
        registry = SimpleNamespace(get=lambda name: None)
        permission_mode = SimpleNamespace(value="default")
        permission_checker = None
        total_input_tokens = total_output_tokens = 0

        async def run(self, conversation):
            yield ToolUseEvent("Bash", "one", {"command": "sleep 30"})
            yield ToolUseEvent("Bash", "two", {"command": "sleep 60"})
            ready.set()
            await asyncio.Event().wait()

    surface = CellOutput()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=surface):
        runner = LineTerminalRunner(Agent(), transcript=LineTranscript(surface))
        await runner.input.start()
        turn = asyncio.create_task(runner._run_turn("run", ConversationManager()))
        try:
            await asyncio.wait_for(ready.wait(), 1)
            pipe.send_text("draft\x1b")
            await asyncio.wait_for(turn, 1)
            await runner.drain_output()
            assert surface.visible().count("本回合已取消。") == 1
            assert "已停止等待" not in surface.visible()
            assert "×" not in surface.visible() and "✓" not in surface.visible()
            assert all(record.state == "已取消" for record in runner._tool_records)
            assert runner.input._buffer.text == "draft"
            assert not runner._pending_tools
            assert runner._tool_status_task is None
        finally:
            if not turn.done():
                turn.cancel()
            await turn
            await runner._stop_output_worker()
            await runner.input.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("rows,columns", [(30, 60), (16, 32), (6, 60)])
async def test_mode_selector_repaints_without_changing_mode_before_confirmation(rows, columns):
    from mewcode.permissions import PermissionMode

    class Surface(CellOutput):
        def get_size(self):
            return Size(rows=rows, columns=columns)

    class Agent:
        registry = SimpleNamespace(get=lambda name: None)
        permission_mode = PermissionMode.DEFAULT
        permission_checker = None
        total_input_tokens = total_output_tokens = 0

        def set_permission_mode(self, mode):
            self.permission_mode = mode

    surface = Surface()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=surface):
        agent = Agent()
        runner = LineTerminalRunner(agent, transcript=LineTranscript(surface))
        await runner.input.start()
        await asyncio.sleep(0)
        pipe.send_text("draft")
        await asyncio.sleep(0.05)
        command = asyncio.create_task(runner._dispatch_command("/permissions", ConversationManager()))
        try:
            await asyncio.sleep(0.1)
            assert "选择权限模式" in surface.visible()
            assert "Default （当前）" in surface.visible()
            assert "draft" not in surface.visible()
            pipe.send_text("\x1b[B" * 4)
            await asyncio.sleep(0.1)
            assert agent.permission_mode is PermissionMode.DEFAULT
            assert "Full Access" in surface.visible()
            assert "沙箱限制" in surface.visible()
            pipe.send_text("\r")
            await asyncio.wait_for(command, 1)
            await runner.drain_output()
            await asyncio.sleep(0.05)
            assert agent.permission_mode is PermissionMode.BYPASS
            assert runner.input._buffer.text == "draft"
            assert "draft" in surface.visible()
            assert "Full Access" in surface.visible()
            assert "选择权限模式" not in surface.visible()
            assert "[permission]" not in surface.visible()
        finally:
            if not command.done():
                command.cancel()
            await runner._stop_output_worker()
            await runner.input.close()
