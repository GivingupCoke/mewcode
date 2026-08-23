"""Append-only terminal frontend for the interactive Agent.

This module deliberately has no Textual dependency.  It is a small transport
layer around ``Agent.run``: events remain the source of truth and all output is
written as complete lines so the terminal's normal scrollback is usable.
"""

from __future__ import annotations

import asyncio
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, TextIO

from mewcode.agent import (
    Agent,
    CompactNotification,
    ErrorEvent,
    HookEvent,
    LoopComplete,
    PermissionRequest,
    PermissionResponse,
    RetryEvent,
    StreamText,
    ToolResultEvent,
    ToolUseEvent,
)
from mewcode.commands import CommandContext, CommandRegistry, parse_command
from mewcode.commands.handlers import register_all_commands
from mewcode.conversation import ConversationManager
from mewcode.memory.session import make_compact_boundary
from mewcode.permissions import PermissionMode
from mewcode.tools.ask_user import AskUserEvent, AskUserTool


_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")


def composer_display_rows(text: str, terminal_width: int) -> int:
    """Return the number of visual composer rows at a fixed terminal width."""
    from prompt_toolkit.utils import get_cwidth

    width = max(1, terminal_width)
    rows = 0
    for logical_line in text.split("\n"):
        display_width = sum(max(0, get_cwidth(char)) for char in logical_line)
        rows += max(1, (display_width + width - 1) // width)
    return max(1, rows)


def _write_terminal_sequence(stream, sequence: str) -> None:
    writer = getattr(stream, "write_raw", None) or stream.write
    try:
        writer(sequence)
    except TypeError:
        writer(sequence.encode())
    stream.flush()


@contextmanager
def _keyboard_enhancement(stream) -> Iterator[None]:
    """Temporarily enable Kitty keyboard reporting on a real terminal."""
    tty_stream = getattr(stream, "stdout", stream)
    isatty = getattr(tty_stream, "isatty", None)
    if not callable(isatty) or not isatty():
        yield
        return

    try:
        _write_terminal_sequence(stream, "\x1b[>5u")
    except (AttributeError, OSError, TypeError, ValueError):
        # A terminal that rejects Kitty reporting remains usable with the
        # existing ANSI compatibility mappings.
        yield
        return
    try:
        yield
    finally:
        try:
            _write_terminal_sequence(stream, "\x1b[<u")
        except (AttributeError, OSError, TypeError, ValueError):
            pass


def _truncate_display(text: str, width: int) -> str:
    from prompt_toolkit.utils import get_cwidth

    if width <= 0:
        return ""
    if get_cwidth(text) <= width:
        return text
    if width == 1:
        return "…"
    result = ""
    for character in text:
        candidate = result + character
        if get_cwidth(candidate + "…") > width:
            break
        result = candidate
    return result + "…"


class _SlashCommandMenu:
    """Pure state and rendering for the inline slash-command menu."""

    def __init__(
        self,
        values: list[str] | tuple[str, ...],
        descriptions: dict[str, str],
        max_visible: int = 8,
    ) -> None:
        self._all_values = tuple(values)
        self._descriptions = descriptions
        self.max_visible = max_visible
        self.candidates: list[str] = []
        self.selected_index = 0
        self.scroll_offset = 0
        self.active = False
        self._query: str | None = None

    @property
    def visible_candidates(self) -> list[str]:
        return self.candidates[self.scroll_offset : self.scroll_offset + self.max_visible]

    def update(self, text: str) -> bool:
        if not text.startswith("/") or " " in text or "\n" in text:
            self.active = False
            self.candidates = []
            self._query = text
            return False
        if text == self._query:
            return self.active
        candidates = [value for value in self._all_values if value.startswith(text)]
        if not candidates:
            self.active = False
            self.candidates = []
            self._query = text
            return False
        self.candidates = candidates
        self.selected_index = 0
        self.scroll_offset = 0
        self.active = True
        self._query = text
        return True

    def move(self, delta: int) -> bool:
        if not self.active or not self.candidates:
            return False
        self.selected_index = max(0, min(self.selected_index + delta, len(self.candidates) - 1))
        if self.selected_index < self.scroll_offset:
            self.scroll_offset = self.selected_index
        elif self.selected_index >= self.scroll_offset + self.max_visible:
            self.scroll_offset = self.selected_index - self.max_visible + 1
        return True

    def complete(self) -> str | None:
        if not self.active or not self.candidates:
            return None
        return self.candidates[self.selected_index]

    def render(self, width: int) -> list[tuple[str, str]]:
        if not self.active:
            return []
        from prompt_toolkit.utils import get_cwidth

        names_width = max((get_cwidth(value) for value in self.visible_candidates), default=1)
        names_width = min(names_width, max(1, width // 2))
        description_width = max(0, width - names_width - 2)
        fragments: list[tuple[str, str]] = []
        for row, value in enumerate(self.visible_candidates):
            index = self.scroll_offset + row
            selected = index == self.selected_index
            style = "fg:ansicyan bold" if selected else "bold"
            description_style = "fg:ansicyan dim" if selected else "dim"
            name = _truncate_display(value, names_width)
            name += " " * max(0, names_width - get_cwidth(name))
            description = _truncate_display(self._descriptions.get(value, ""), description_width)
            fragments.extend(((style, name), ("", "  "), (description_style, description)))
            if row != len(self.visible_candidates) - 1:
                fragments.append(("", "\n"))
        return fragments


def _create_prompt_application(
    command_values: list[str] | tuple[str, ...],
    command_descriptions: dict[str, str],
    *,
    history=None,
    prompt: str = "",
    input=None,
    output=None,
    statusline: Callable[[], str] | None = None,
):
    """Construct the line editor with only the custom composer and menu layout."""
    _register_terminal_newline_sequences()
    from prompt_toolkit.application import Application, get_app
    from prompt_toolkit.application.current import get_app_session
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.cursor_shapes import CursorShape
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.history import InMemoryHistory
    from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
    from prompt_toolkit.layout import BufferControl, HSplit, Layout, VSplit, Window
    from prompt_toolkit.layout.containers import ConditionalContainer
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.processors import Processor, Transformation
    from prompt_toolkit.styles import Style

    menu = _SlashCommandMenu(command_values, command_descriptions)
    history = history or InMemoryHistory()

    def on_text_changed(buffer) -> None:
        menu.update(buffer.document.text)
        get_app().invalidate()

    def accept(buffer) -> None:
        if buffer.text.strip():
            get_app().exit(result=buffer.text)

    buffer = Buffer(history=history, multiline=True, on_text_changed=on_text_changed, accept_handler=accept)

    class PlaceholderProcessor(Processor):
        def apply_transformation(self, ti):
            if ti.document.text:
                return Transformation(ti.fragments)
            return Transformation([("class:composer.placeholder", "Ask MewCode to do anything")])

    buffer_control = BufferControl(buffer=buffer, input_processors=[PlaceholderProcessor()])
    prompt_control = FormattedTextControl(lambda: prompt, focusable=False)

    def render_menu():
        width = get_app().output.get_size().columns
        return menu.render(width)

    menu_control = FormattedTextControl(render_menu, focusable=False)
    menu_window = ConditionalContainer(
        Window(menu_control, height=lambda: len(menu.visible_candidates), wrap_lines=False),
        Condition(lambda: menu.active),
    )
    def composer_height() -> int:
        width = get_app().output.get_size().columns
        return composer_display_rows(buffer.text, max(1, width - 4))

    composer = VSplit(
        (
            Window(width=1, style="class:composer.surface"),
            Window(
                prompt_control,
                height=1,
                dont_extend_width=True,
                style="class:composer.surface class:composer.prompt",
            ),
            Window(buffer_control, style="class:composer.surface"),
            Window(width=1, style="class:composer.surface"),
        ),
        height=composer_height,
    )
    layout_children = [composer, menu_window]
    if statusline is not None:
        layout_children.append(
            Window(FormattedTextControl(statusline), height=1, style="class:statusline")
        )
    layout = Layout(HSplit(tuple(layout_children)), focused_element=buffer_control)

    menu_active = Condition(lambda: menu.active)
    menu_bindings = KeyBindings()

    # Keep c-j/LF as a terminal newline compatibility fallback. Kitty keyboard
    # protocol Ctrl+Shift+Enter is mapped to the same handler when emitted.
    @menu_bindings.add("c-j", eager=True)
    def _insert_newline(event) -> None:
        event.current_buffer.insert_text("\n")

    @menu_bindings.add("enter", filter=~menu_active, eager=True)
    def _submit_composer(event) -> None:
        event.current_buffer.validate_and_handle()

    @menu_bindings.add("up", filter=menu_active, eager=True)
    def _menu_up(event) -> None:
        menu.move(-1)
        event.app.invalidate()

    @menu_bindings.add("down", filter=menu_active, eager=True)
    def _menu_down(event) -> None:
        menu.move(1)
        event.app.invalidate()

    @menu_bindings.add("tab", filter=menu_active, eager=True)
    def _menu_complete(event) -> None:
        value = menu.complete()
        if value is not None:
            event.current_buffer.text = value
            event.current_buffer.cursor_position = len(value)

    @menu_bindings.add("enter", filter=menu_active, eager=True)
    def _menu_accept(event) -> None:
        value = menu.complete()
        if value is not None:
            event.current_buffer.text = value
        event.current_buffer.validate_and_handle()

    from prompt_toolkit.key_binding.defaults import load_key_bindings

    key_bindings = merge_key_bindings([load_key_bindings(), menu_bindings])
    app_session = get_app_session()
    style = Style.from_dict(
        {
            "composer.surface": "bg:#1f1f1f fg:#f2f2f2",
            "composer.prompt": "fg:#a0a0a0 bold",
            "slash-command.name": "bold",
            "slash-command.description": "dim",
            "slash-command.selected-name": "fg:ansicyan bold",
            "slash-command.selected-description": "fg:ansicyan dim",
        }
    )
    application = Application(
        layout=layout,
        style=style,
        key_bindings=key_bindings,
        full_screen=False,
        cursor=CursorShape.BEAM,
        input=input or app_session.input,
        output=output or app_session.output,
    )
    return application, buffer, menu


def _register_terminal_newline_sequences() -> None:
    """Register unclaimed modified-Enter sequences before input parsing starts."""
    from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
    from prompt_toolkit.keys import Keys

    for sequence in ("\x1b[13;2u", "\x1b[27;6;13~"):
        # Do not replace prompt_toolkit's existing mapping. In terminals that
        # emit no distinct sequence, ordinary Enter cannot be distinguished.
        ANSI_SEQUENCES.setdefault(sequence, Keys.ControlJ)


@dataclass
class LineTranscript:
    """Write terminal-safe, append-only records to a stream."""

    stream: TextIO = sys.stdout

    def append(self, kind: str | None, text: str = "") -> None:
        clean = _ANSI_RE.sub("", str(text)).replace("\r", "")
        lines = clean.splitlines() or [""]
        for line in lines:
            prefix = f"[{kind}] " if kind else ""
            self.stream.write(f"{prefix}{line}\n")
        self.stream.flush()

    def stream_text(self, text: str) -> None:
        """Write an in-progress model response without adding a log prefix."""
        clean = _ANSI_RE.sub("", str(text)).replace("\r", "")
        self.stream.write(clean)
        self.stream.flush()

    def end_stream(self) -> None:
        self.stream.write("\n")
        self.stream.flush()


class _LineInput:
    def __init__(
        self,
        transcript: LineTranscript,
        input_fn=input,
        command_values: list[str] | None = None,
        command_descriptions: dict[str, str] | None = None,
        statusline: Callable[[], str] | None = None,
    ) -> None:
        self.transcript = transcript
        self.input_fn = input_fn
        self.command_values = command_values or []
        self.command_descriptions = command_descriptions or {}
        self.statusline = statusline
        self._readline_configured = False
        from prompt_toolkit.history import InMemoryHistory

        self._history = InMemoryHistory()

    def _configure_completion(self) -> None:
        if self._readline_configured or self.input_fn is not input:
            return
        try:
            import readline
        except ImportError:
            return

        values = tuple(self.command_values)

        def completer(text: str, state: int) -> str | None:
            buffer = readline.get_line_buffer()
            if not buffer.startswith("/") or " " in buffer:
                return None
            matches = [value for value in values if value.startswith(text)]
            return matches[state] if state < len(matches) else None

        readline.set_completer(completer)
        readline.parse_and_bind("tab: complete")
        self._readline_configured = True

    async def read(self, label: str) -> str | None:
        prompt = f"{label} "
        try:
            if self.input_fn is input:
                application, buffer, _menu = _create_prompt_application(
                    self.command_values,
                    self.command_descriptions,
                    history=self._history,
                    prompt=prompt,
                    statusline=self.statusline,
                )
                try:
                    with _keyboard_enhancement(application.output):
                        return await application.run_async()
                finally:
                    try:
                        get_app().exit()
                    except Exception:
                        pass
            self._configure_completion()
            return await asyncio.to_thread(self.input_fn, prompt)
        except (EOFError, KeyboardInterrupt):
            return None


def _compact_path(path: str) -> str:
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        return "~" + path[len(home):]
    return path


def render_welcome(project_path: str, model: str, permission_mode: str) -> str:
    """Render the compact, stable welcome card shown once at startup."""
    width = 58
    inner = width - 3
    title = "╭─ MewCode " + "─" * (width - len("╭─ MewCode ") - 1) + "╮"
    path_line = f"│ {_compact_path(project_path):<{inner}}│"
    mode_line = f"│ {model} · {permission_mode} permissions"[: width - 1]
    mode_line = mode_line + " " * (width - 1 - len(mode_line)) + "│"
    bottom = "╰" + "─" * (width - 2) + "╯"
    return "\n".join((title, path_line, mode_line, bottom))


class LineTerminalRunner:
    """Run an already-configured Agent without taking over the terminal."""

    def __init__(
        self,
        agent: Agent,
        *,
        transcript: LineTranscript | None = None,
        input_fn=input,
        session=None,
        project_path: str = "",
        model: str = "",
        permission_mode: str = "default",
        command_values: list[str] | None = None,
        command_registry: CommandRegistry | None = None,
        session_manager=None,
        memory_manager=None,
        config=None,
        mcp_manager=None,
        file_worker=None,
        hook_engine=None,
    ) -> None:
        self.agent = agent
        self.transcript = transcript or LineTranscript()
        self.command_registry = command_registry or CommandRegistry()
        if command_registry is None:
            register_all_commands(self.command_registry)
        values = command_values or self._command_values()
        self.input = _LineInput(
            self.transcript,
            input_fn,
            command_values=values,
            command_descriptions=self._command_descriptions(),
            statusline=self._render_statusline,
        )
        self.session = session
        self.session_manager = session_manager
        self.memory_manager = memory_manager
        self.mcp_manager = mcp_manager
        self.file_worker = file_worker
        self.hook_engine = hook_engine
        self.config = config or {}
        self.project_path = project_path
        self.model = model
        self.permission_mode = permission_mode
        self._pending_user_message: str | None = None
        self._turn_active = False
        self._stream_active = False
        self._cancel_turn_requested = False

    def _render_statusline(self) -> str:
        from mewcode.statusline import StatusLine, load_statusline_config

        checker = getattr(self.agent, "permission_checker", None)
        manager = getattr(checker, "sandbox_manager", None)
        enforced = False
        if manager is not None:
            try:
                enforced = bool(manager.status.enforced)
            except (AttributeError, RuntimeError):
                enforced = False
        conversation = getattr(self, "_conversation", None)
        config = load_statusline_config(self.config.get("statusline_path"))
        return StatusLine(
            model=self.model,
            current_dir=self.project_path,
            conversation=conversation,
            context_window=getattr(self.agent, "context_window", 0),
            permissions="Workspace" if enforced else "No sandbox",
            approval_mode="Ask for approval",
            items=config.items,
        ).render()

    def _command_values(self) -> list[str]:
        values = [
            "/" + name
            for command in self.command_registry.list_commands()
            for name in [command.name]
        ]
        if "/quit" not in values:
            values.append("/quit")
        return values

    def _command_descriptions(self) -> dict[str, str]:
        descriptions = {
            "/" + command.name: command.description
            for command in self.command_registry.list_commands()
        }
        descriptions.setdefault("/quit", "退出 MewCode")
        return descriptions

    # Minimal UIController adapter used by the existing command handlers.
    def add_system_message(self, text: str) -> None:
        self._finish_stream()
        self.transcript.append(None, text)

    def send_user_message(self, text: str) -> None:
        self._pending_user_message = text

    def set_plan_mode(self, enabled: bool) -> None:
        self.permission_mode = PermissionMode.PLAN.value if enabled else PermissionMode.DEFAULT.value
        if hasattr(self.agent, "set_permission_mode"):
            self.agent.set_permission_mode(PermissionMode.PLAN if enabled else PermissionMode.DEFAULT)

    def get_token_count(self) -> tuple[int, int]:
        return self.agent.total_input_tokens, self.agent.total_output_tokens

    def refresh_status(self) -> None:
        return None

    async def configure_statusline(self) -> None:
        from mewcode.statusline import StatusLineConfigSession

        session = StatusLineConfigSession(self.config.get("statusline_path"))
        self.add_system_message(
            "状态栏配置：输入 space 切换当前项，left/right 调序，enter 保存，esc 取消。"
        )
        while True:
            self.add_system_message(f"预览: {session.preview() or '(hidden)'}")
            key = await self.input.read("statusline key")
            if key is None:
                return
            normalized = key.strip().lower()
            if normalized in {"esc", "escape"}:
                session.handle_key("escape")
                self.add_system_message("状态栏配置已取消")
                return
            if normalized in {"space", "left", "right"}:
                session.handle_key(normalized)
                continue
            if normalized in {"enter", "return", ""}:
                session.handle_key("enter")
                self.add_system_message("状态栏配置已保存")
                return

    @property
    def _mcp_server_info(self) -> str:
        return "connected" if self.mcp_manager is not None else ""

    def _command_context(self, args: str, conversation: ConversationManager) -> CommandContext:
        async def _render_restored(_messages) -> None:
            return None

        config = {
            **self.config,
            "registry": self.command_registry,
            "set_session": self._set_session,
            "set_conversation": self._set_conversation,
            "clear_chat": lambda: None,
            "render_restored": _render_restored,
            "skill_loader": self.config.get("skill_loader"),
            "skill_executor": self.config.get("skill_executor"),
        }
        return CommandContext(
            args=args,
            agent=self.agent,
            conversation=conversation,
            session=self.session,
            session_manager=self.session_manager,
            memory_manager=self.memory_manager,
            ui=self,
            config=config,
        )

    def _set_session(self, session) -> None:
        self.session = session
        self.agent.session_id = session.session_id

    def _set_conversation(self, conversation: ConversationManager) -> None:
        self._conversation = conversation

    def _finish_stream(self) -> None:
        if self._stream_active:
            self.transcript.end_stream()
            self._stream_active = False

    async def _dispatch_command(self, text: str, conversation: ConversationManager) -> bool:
        name, args, is_command = parse_command(text)
        if not is_command:
            return False
        if not name:
            name = "help"
        command = self.command_registry.find(name)
        if command is None:
            self.add_system_message(f"未知命令：/{name}，输入 /help 查看可用命令")
            return True
        self._pending_user_message = None
        try:
            await command.handler(self._command_context(args, conversation))
        except Exception as exc:
            self.add_system_message(f"命令执行失败: {exc}")
        if self._pending_user_message:
            prompt = self._pending_user_message
            self._pending_user_message = None
            await self._run_turn(prompt, conversation)
        return True

    async def run(self) -> None:
        self.transcript.stream.write(
            render_welcome(self.project_path, self.model, self.permission_mode)
            + "\n\n"
        )
        self.transcript.stream.flush()
        conversation = ConversationManager()
        self._conversation = conversation
        while True:
            text = await self.input.read("❯")
            if text is None:
                self.transcript.append(None, "Input closed; exiting")
                return
            text = text.strip()
            if not text:
                continue
            if text in {"/exit", "/quit", "/q"}:
                self.transcript.append(None, "Goodbye")
                return
            if await self._dispatch_command(text, conversation):
                conversation = getattr(self, "_conversation", conversation)
                continue
            await self._run_turn(text, conversation)

    async def _run_turn(self, text: str, conversation: ConversationManager) -> None:
        from mewcode.conversation import Message

        user_message = Message(role="user", content=text)
        conversation.add_user_message(text)
        if self.session is not None:
            self.session.append(user_message)
        persisted_ids = {id(message) for message in conversation.history}
        # The just-added user object is represented by the equivalent object in history.
        persisted_ids.add(id(conversation.history[-1]))

        self._turn_active = True
        try:
            self._cancel_turn_requested = False
            async for event in self.agent.run(conversation):
                if isinstance(event, StreamText):
                    self.transcript.stream_text(event.text)
                    self._stream_active = True
                elif isinstance(event, ToolUseEvent):
                    self._finish_stream()
                    self.transcript.append("tool", f"{event.tool_name} {event.arguments}")
                elif isinstance(event, PermissionRequest):
                    if not event.future.done():
                        event.future.set_result(await self._permission(event))
                    if self._cancel_turn_requested:
                        raise asyncio.CancelledError
                elif isinstance(event, ToolResultEvent):
                    self._finish_stream()
                    status = "error" if event.is_error else "ok"
                    self.transcript.append("tool", self._format_tool_result(event, status))
                    await self._ask_user_if_needed()
                elif isinstance(event, HookEvent):
                    self._finish_stream()
                    status = "ok" if event.success else "error"
                    self.transcript.append("hook", f"{event.hook_id} [{status}] {event.output}")
                elif isinstance(event, RetryEvent):
                    self._finish_stream()
                    self.transcript.append(None, f"retry: {event.reason}")
                elif isinstance(event, ErrorEvent):
                    self._finish_stream()
                    self.transcript.append("error", event.message)
                elif isinstance(event, CompactNotification):
                    self._finish_stream()
                    if self.session is not None and event.boundary is not None:
                        self.session.append_record(
                            make_compact_boundary(event.boundary.summary, event.boundary.keep)
                        )
                elif isinstance(event, LoopComplete):
                    self._finish_stream()
                    self._persist_new_messages(conversation, persisted_ids)
        except asyncio.CancelledError:
            self._finish_stream()
            self.transcript.append(None, "Turn cancelled")
        except Exception as exc:
            self._finish_stream()
            self.transcript.append("error", str(exc))
        finally:
            self._persist_new_messages(conversation, persisted_ids)
            if self.session is not None:
                self.session.meta.total_tokens = (
                    self.agent.total_input_tokens + self.agent.total_output_tokens
                )
            self._turn_active = False

    def _persist_new_messages(self, conversation, persisted_ids: set[int]) -> None:
        if self.session is None:
            return
        for message in conversation.history:
            if id(message) in persisted_ids:
                continue
            if message.role == "user" and message.content.startswith("<system-reminder>"):
                persisted_ids.add(id(message))
                continue
            self.session.append(message)
            persisted_ids.add(id(message))

    @staticmethod
    def _format_tool_result(event: ToolResultEvent, status: str) -> str:
        output = event.output.strip()
        if len(output) > 1200:
            output = output[:1200] + "…"
        indented = "\n".join(f"  {line}" for line in output.splitlines())
        return f"{event.tool_name} [{status}]\n{indented}" if indented else f"{event.tool_name} [{status}]"

    async def _permission(self, request: PermissionRequest) -> PermissionResponse:
        self.transcript.append("permission", request.description)
        answer = await self.input.read("Allow? [y]es/[s]ession/[a]lways/[n]o")
        if answer is None:
            self.transcript.append("permission", "denied (input closed)")
            self._cancel_turn_requested = True
            return PermissionResponse.DENY
        choice = answer.strip().lower()
        if choice in {"y", "yes"}:
            return PermissionResponse.ALLOW
        if choice in {"s", "session"} and request.allow_session:
            return PermissionResponse.ALLOW_SESSION
        if choice in {"a", "always"} and request.allow_always:
            return PermissionResponse.ALLOW_ALWAYS
        return PermissionResponse.DENY

    async def _ask_user_if_needed(self) -> None:
        tool = self.agent.registry.get("AskUserQuestion")
        if not isinstance(tool, AskUserTool) or tool._pending_event is None:
            return
        event: AskUserEvent = tool._pending_event
        answers: dict[str, str] = {}
        for question in event.questions:
            answer = await self.input.read(question.get("message", question.get("name", "Answer:")))
            if answer is None:
                event.future.set_result(answers)
                return
            answers[question.get("name", "answer")] = answer
        event.future.set_result(answers)
