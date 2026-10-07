"""Append-only terminal frontend for the interactive Agent.

This module deliberately has no Textual dependency.  It is a small transport
layer around ``Agent.run``: events remain the source of truth and all output is
written as complete lines so the terminal's normal scrollback is usable.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator, TextIO

from mewcode.commands import CommandContext, CommandRegistry, parse_command
from mewcode.commands.handlers import register_all_commands
from mewcode.conversation import ConversationManager
from mewcode.permissions import PermissionMode
from mewcode.runtime.agent_protocol import RuntimeAgent
from mewcode.runtime.events import (
    AskUserEvent,
    CompactNotification,
    ErrorEvent,
    HookEvent,
    LoopComplete,
    PermissionRequest,
    PermissionResponse,
    PlanApprovalRequest,
    RetryEvent,
    StreamText,
    ToolActivityEvent,
    ToolResultEvent,
    ToolUseEvent,
)
from mewcode.tools.base import ToolExecutionContext

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
log = logging.getLogger(__name__)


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

    kitty_enabled = False
    try:
        writer = getattr(stream, "write_raw", None) or stream.write
        try:
            writer("\x1b[>5u")
        except TypeError:
            writer(b"\x1b[>5u")
        kitty_enabled = True
        stream.flush()
    except (AttributeError, OSError, TypeError, ValueError):
        # The parser mappings and Ctrl+J fallback remain available when the
        # terminal rejects Kitty reporting or flushing fails.
        pass
    try:
        yield
    finally:
        if kitty_enabled:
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

    def render(self, width: int, available_rows: int | None = None) -> list[tuple[str, str]]:
        if not self.active:
            return []
        from prompt_toolkit.utils import get_cwidth

        row_limit = (
            self.max_visible
            if available_rows is None
            else min(self.max_visible, max(0, available_rows))
        )
        if row_limit == 0:
            return []
        visible_candidates = self.candidates[
            self.scroll_offset : self.scroll_offset + row_limit
        ]
        names_width = max((get_cwidth(value) for value in visible_candidates), default=1)
        names_width = min(names_width, max(1, width // 2))
        description_width = max(0, width - names_width - 2)
        fragments: list[tuple[str, str]] = []
        for row, value in enumerate(visible_candidates):
            index = self.scroll_offset + row
            selected = index == self.selected_index
            style = "fg:ansicyan bold" if selected else "bold"
            description_style = "fg:ansicyan dim" if selected else "dim"
            name = _truncate_display(value, names_width)
            name += " " * max(0, names_width - get_cwidth(name))
            description = _truncate_display(self._descriptions.get(value, ""), description_width)
            fragments.extend(((style, name), ("", "  "), (description_style, description)))
            if row != len(visible_candidates) - 1:
                fragments.append(("", "\n"))
        return fragments


def _create_prompt_application(
    command_values: list[str] | tuple[str, ...],
    command_descriptions: dict[str, str],
    *,
    history: Any = None,
    prompt: str | Callable[[], str] = "",
    input: Any = None,
    output: Any = None,
    statusline: Callable[[], str] | None = None,
    picker_getter: Callable[[], Any | None] | None = None,
    picker_preview: Callable[[Any], str] | None = None,
    pre_run: Callable[[], None] | None = None,
    input_enabled: Callable[[], bool] | None = None,
    on_submit: Callable[[str], None] | None = None,
    on_picker_result: Callable[[object], None] | None = None,
    on_cancel: Callable[[], None] | None = None,
    cancel_enabled: Callable[[], bool] | None = None,
) -> tuple[Any, Any, Any]:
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

    def accept(buffer: Any) -> bool:
        if buffer.text.strip():
            if on_submit is not None:
                on_submit(buffer.text)
            else:
                get_app().exit(result=buffer.text)
        return False

    buffer = Buffer(
        history=history,
        multiline=True,
        read_only=Condition(lambda: input_enabled is not None and not input_enabled()),
        on_text_changed=on_text_changed,
        accept_handler=accept,
    )

    class PlaceholderProcessor(Processor):
        def apply_transformation(self, transformation_input: Any):
            if transformation_input.document.text:
                return Transformation(transformation_input.fragments)
            return Transformation([("class:composer.placeholder", "Ask MewCode to do anything")])

    buffer_control = BufferControl(buffer=buffer, input_processors=[PlaceholderProcessor()])
    prompt_control = FormattedTextControl(
        lambda: prompt() if callable(prompt) else prompt,
        focusable=False,
    )

    def statusline_visible() -> bool:
        return statusline is not None and bool(statusline())

    def available_menu_rows() -> int:
        size = (output or get_app().output).get_size()
        reserved = composer_height() + (1 if statusline_visible() else 0)
        if picker_getter is not None and picker_getter() is not None:
            reserved += 7
        return max(0, size.rows - reserved)

    def render_menu() -> Any:
        size = (output or get_app().output).get_size()
        return menu.render(size.columns, available_rows=available_menu_rows())

    def menu_height() -> int:
        return min(len(menu.visible_candidates), available_menu_rows())

    menu_control = FormattedTextControl(render_menu, focusable=False)
    menu_window = ConditionalContainer(
        Window(menu_control, height=menu_height, wrap_lines=False),
        Condition(lambda: menu.active),
    )

    def render_picker() -> Any:
        picker = picker_getter() if picker_getter is not None else None
        if picker is None:
            return []
        snapshot = picker.snapshot()
        size = (output or get_app().output).get_size()
        list_limit = max(1, size.rows - 1 - (1 if statusline_visible() else 0))
        start = max(0, min(picker.cursor - list_limit // 2, len(snapshot.rows) - list_limit))
        visible_rows = snapshot.rows[start : start + list_limit]
        fragments: list[tuple[str, str]] = []
        for index, row in enumerate(visible_rows):
            marker = "❯ " if row.key == snapshot.selected_key else "  "
            checked = "[x]" if row.enabled else "[ ]"
            fragments.append(
                ("bold" if row.key == snapshot.selected_key else "", f"{marker}{checked} {row.key}")
            )
            fragments.append(("", "\n" if index < len(visible_rows) - 1 else "\n"))
        preview = picker_preview(picker) if picker_preview is not None else snapshot.preview
        fragments.append(("dim", "Preview: " + preview))
        return fragments

    picker_active = Condition(
        lambda: picker_getter is not None
        and picker_getter() is not None
        and getattr(picker_getter(), "open", False)
    )

    def picker_height() -> int:
        size = (output or get_app().output).get_size()
        return max(1, size.rows - (1 if statusline_visible() else 0))

    picker_window = ConditionalContainer(
        Window(FormattedTextControl(render_picker), height=picker_height, wrap_lines=False),
        picker_active,
    )
    def composer_content_height() -> int:
        width = get_app().output.get_size().columns
        return composer_display_rows(buffer.text, max(1, width - 4))

    def composer_height() -> int:
        return composer_content_height() + 2

    composer_content = VSplit(
        (
            Window(width=1, style="class:composer.surface"),
            Window(
                prompt_control,
                height=1,
                dont_extend_width=True,
                style="class:composer.surface class:composer.prompt",
            ),
            Window(buffer_control, wrap_lines=True, style="class:composer.surface"),
            Window(width=1, style="class:composer.surface"),
        ),
        height=composer_content_height,
    )
    composer = HSplit(
        (
            Window(height=1, style="class:composer.surface"),
            composer_content,
            Window(height=1, style="class:composer.surface"),
        ),
        height=composer_height,
    )
    if picker_getter is not None:
        composer_container = ConditionalContainer(composer, ~picker_active)
        menu_container = ConditionalContainer(menu_window, ~picker_active)
    else:
        composer_container = composer
        menu_container = menu_window
    layout_children = [composer_container, menu_container]
    if picker_getter is not None:
        layout_children.insert(1, picker_window)
    if statusline is not None:
        layout_children.append(
            ConditionalContainer(
                Window(FormattedTextControl(statusline), height=lambda: 1 if statusline_visible() else 0, style="class:statusline"),
                Condition(statusline_visible),
            )
        )
    layout = Layout(HSplit(tuple(layout_children)), focused_element=buffer_control)

    menu_active = Condition(lambda: menu.active)
    menu_bindings = KeyBindings()

    def dispatch_picker_key(key: str, event) -> None:
        picker = picker_getter() if picker_getter is not None else None
        if picker is None:
            return
        result = picker.handle_key(key)
        event.app.invalidate()
        if key == "escape" or (key == "enter" and not getattr(picker, "open", True)):
            if on_picker_result is not None:
                on_picker_result(result)
            else:
                event.app.exit(result=result)

    for key_name, picker_key in (("up", "up"), ("down", "down"), ("left", "left"), ("right", "right"), ("space", "space"), ("escape", "escape"), ("enter", "enter")):
        @menu_bindings.add(key_name, filter=picker_active, eager=True)
        def _picker_binding(event, bound_key=picker_key) -> None:
            dispatch_picker_key(bound_key, event)

    @menu_bindings.add("c-m", filter=picker_active, eager=True)
    def _picker_return(event) -> None:
        dispatch_picker_key("enter", event)

    # Keep c-j/LF as a terminal newline compatibility fallback. Kitty keyboard
    # protocol Shift+Enter is mapped to the same handler when emitted.
    @menu_bindings.add("c-j", eager=True)
    def _insert_newline(event) -> None:
        event.current_buffer.insert_text("\n")

    @menu_bindings.add(
        "escape",
        filter=Condition(
            lambda: cancel_enabled is not None and cancel_enabled()
        ),
        eager=True,
    )
    def _cancel_active_turn(event) -> None:
        if on_cancel is not None:
            on_cancel()
        event.app.invalidate()

    @menu_bindings.add("enter", filter=~menu_active & ~picker_active, eager=True)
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

    @menu_bindings.add("enter", filter=menu_active & ~picker_active, eager=True)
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
        erase_when_done=True,
        cursor=CursorShape.BEAM,
        input=input or app_session.input,
        output=output or app_session.output,
    )
    return application, buffer, menu


def _register_terminal_newline_sequences() -> None:
    """Register unclaimed modified-Enter sequences before input parsing starts."""
    from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
    from prompt_toolkit.keys import Keys

    for sequence in ("\x1b[13;2u", "\x1b[27;2;13~", "\x1b[27;6;13~"):
        # Do not replace prompt_toolkit's existing mapping. In terminals that
        # emit no distinct sequence, ordinary Enter cannot be distinguished.
        if sequence == "\x1b[27;2;13~":
            ANSI_SEQUENCES[sequence] = Keys.ControlJ
        else:
            ANSI_SEQUENCES.setdefault(
                sequence, Keys.ControlJ if sequence != "\x1b[27;6;13~" else Keys.ControlM
            )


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
        picker_preview: Callable[[object], str] | None = None,
        pre_run: Callable[[], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
        cancel_enabled: Callable[[], bool] | None = None,
    ) -> None:
        self.transcript = transcript
        self.input_fn = input_fn
        self.command_values = command_values or []
        self.command_descriptions = command_descriptions or {}
        self.statusline = statusline
        self.picker_preview = picker_preview
        self.pre_run = pre_run
        self.on_cancel = on_cancel
        self.cancel_enabled = cancel_enabled
        self._readline_configured = False
        self._application: Any = None
        self._application_task: Any = None
        self._buffer: Any = None
        self._picker: Any = None
        self._input_future: Any = None
        self._picker_future: Any = None
        self._input_enabled = True
        self._pending_submissions: deque[str] = deque()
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
                application, buffer = self._get_application(prompt)
                self._input_enabled = True
                self._current_label = label
                if self._pending_submissions:
                    application.invalidate()
                    return self._pending_submissions.popleft()
                loop = asyncio.get_running_loop()
                future = loop.create_future()
                self._input_future = future
                application.invalidate()
                try:
                    return await future
                finally:
                    if self._input_future is future:
                        self._input_future = None
            self._configure_completion()
            return await asyncio.to_thread(self.input_fn, prompt)
        except (EOFError, KeyboardInterrupt):
            return None

    def _get_application(self, prompt: str):
        if self._application is None:
            self._application, self._buffer, _menu = _create_prompt_application(
                self.command_values,
                self.command_descriptions,
                history=self._history,
                prompt=lambda: f"{self._current_label} ",
                statusline=self.statusline,
                picker_getter=lambda: self._picker,
                picker_preview=self.picker_preview,
                on_submit=self._resolve_input,
                on_picker_result=self._resolve_picker,
                input_enabled=lambda: self._input_enabled,
                on_cancel=self.on_cancel,
                cancel_enabled=self.cancel_enabled,
            )
        self._current_label = prompt.rstrip()
        if self._application_task is None:
            self._application_task = asyncio.create_task(self._run_application())
        return self._application, self._buffer

    async def _run_application(self) -> None:
        with _keyboard_enhancement(self._application.output):
            await self._application.run_async(pre_run=self.pre_run)

    def _resolve_input(self, value: str) -> None:
        self._buffer.text = ""
        if self._application is not None:
            self._application.invalidate()
        if self._input_future is not None and not self._input_future.done():
            self._input_future.set_result(value)
        else:
            self._pending_submissions.append(value)

    def _resolve_picker(self, value: object) -> None:
        if self._picker_future is not None and not self._picker_future.done():
            self._picker_future.set_result(value)

    async def start(self) -> None:
        if self.input_fn is input:
            self._get_application("❯")

    @property
    def application_running(self) -> bool:
        return self._application_task is not None and not self._application_task.done()

    async def run_picker(self, picker: Any) -> object:
        if self.input_fn is not input:
            return picker.handle_key("enter")
        application, buffer = self._get_application("statusline")
        self._picker = picker
        self._input_enabled = True
        buffer.text = ""
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._picker_future = future
        application.invalidate()
        try:
            return await future
        finally:
            if self._picker_future is future:
                self._picker_future = None
            self._picker = None

    async def close(self) -> None:
        if self._application is not None and self._application_task is not None:
            self._application.exit()
            await self._application_task
            self._application_task = None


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
        agent: RuntimeAgent,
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
        if self.command_registry.find("statusline") is None:
            from mewcode.commands.handlers.statusline import STATUSLINE_COMMAND
            self.command_registry.register_sync(STATUSLINE_COMMAND)
        values = command_values or self._command_values()
        self.input = _LineInput(
            self.transcript,
            input_fn,
            command_values=values,
            command_descriptions=self._command_descriptions(),
            statusline=self._render_statusline,
            picker_preview=self._render_picker_preview,
            pre_run=self._start_output_worker,
            on_cancel=self._cancel_active_turn,
            cancel_enabled=lambda: (
                self._turn_task is not None and not self._turn_task.done()
            ),
        )
        self.session = session
        self.session_manager = session_manager
        self.memory_manager = memory_manager
        self.mcp_manager = mcp_manager
        self.file_worker = file_worker
        self.hook_engine = hook_engine
        self.config = config or {}
        self.process_task_manager = self.config.get("process_task_manager")
        from mewcode.statusline import load_statusline_config
        self._statusline_config = load_statusline_config(self.config.get("statusline_path"))
        self.project_path = project_path
        self.model = model
        self.permission_mode = permission_mode
        self._pending_user_message: str | None = None
        self._turn_active = False
        self._stream_active = False
        self._cancel_turn_requested = False
        self._run_state = "Ready"
        self._output_queue: asyncio.Queue[Callable[[], object] | None] = asyncio.Queue()
        self._output_worker_task: asyncio.Task | None = None
        self._notification_task: asyncio.Task[None] | None = None
        self._turn_task: asyncio.Task[None] | None = None
        self._tool_status_task: asyncio.Task[None] | None = None
        self._active_tool_name = ""
        self._active_tool_started = 0.0
        self._active_tool_activity = 0.0
        self._turn_lock = asyncio.Lock()
        self._permission_mode_before_plan: str | None = None
        self._statusline_warning_shown = bool(self._statusline_config.warnings)
        if self._statusline_config.warnings:
            self.transcript.append(None, "状态栏配置提示: " + "; ".join(self._statusline_config.warnings))

    @property
    def _live_surface_active(self) -> bool:
        return getattr(self, "input", None) is not None and self.input.application_running

    def _append_transcript(self, kind: str | None, text: str = "") -> None:
        if not self._live_surface_active:
            self.transcript.append(kind, text)
            return
        self._enqueue_output(lambda: self.transcript.append(kind, text))

    def _stream_transcript(self, text: str) -> None:
        if not self._live_surface_active:
            self.transcript.stream_text(text)
            return
        self._enqueue_output(lambda: self.transcript.stream_text(text))

    def _enqueue_output(self, operation: Callable[[], object]) -> None:
        self._output_queue.put_nowait(operation)

    def _start_output_worker(self) -> None:
        if self._output_worker_task is None:
            self._output_worker_task = asyncio.create_task(self._output_worker())

    async def _output_worker(self) -> None:
        from prompt_toolkit.application import run_in_terminal

        while True:
            operation = await self._output_queue.get()
            try:
                if operation is None:
                    return
                try:
                    await asyncio.wait_for(
                        run_in_terminal(operation), timeout=5.0
                    )
                except Exception:
                    log.exception("Terminal output operation failed")
            finally:
                self._output_queue.task_done()

    async def drain_output(self) -> None:
        await asyncio.wait_for(self._output_queue.join(), timeout=10.0)

    async def _stop_output_worker(self) -> None:
        if self._output_worker_task is None:
            return
        await self.drain_output()
        self._output_queue.put_nowait(None)
        await asyncio.wait_for(self._output_worker_task, timeout=5.0)
        self._output_worker_task = None

    def _set_run_state(self, state: str) -> None:
        self._run_state = state
        if self.input._application is not None:
            self.input._application.invalidate()

    def _cancel_active_turn(self) -> None:
        task = self._turn_task
        if task is not None and not task.done():
            self._cancel_turn_requested = True
            tool_name = self._active_tool_name or "当前回合"
            task.cancel()
            self._stop_tool_status()
            self._set_run_state("Ready")
            self._append_transcript(None, f"{tool_name} · 已停止等待")

    def _start_tool_status(self, tool_name: str) -> None:
        self._stop_tool_status()
        now = time.monotonic()
        self._active_tool_name = tool_name
        self._active_tool_started = now
        self._active_tool_activity = now

        async def refresh() -> None:
            while True:
                elapsed = int(time.monotonic() - self._active_tool_started)
                idle = int(time.monotonic() - self._active_tool_activity)
                self._set_run_state(
                    f"{self._active_tool_name} · 运行 {elapsed}s · 最近活动 {idle}s前 · Esc 取消"
                )
                await asyncio.sleep(1)

        self._tool_status_task = asyncio.create_task(refresh())

    def _stop_tool_status(self) -> None:
        if self._tool_status_task is not None:
            self._tool_status_task.cancel()
            self._tool_status_task = None
        self._active_tool_name = ""

    def _render_statusline(self) -> str:
        from mewcode.statusline import StatusLine

        checker = getattr(self.agent, "permission_checker", None)
        manager = getattr(checker, "sandbox_manager", None)
        enforced = False
        if manager is not None:
            try:
                enforced = bool(manager.status.enforced)
            except (AttributeError, RuntimeError):
                enforced = False
        conversation = getattr(self, "_conversation", None)
        config = self._statusline_config
        picker = self.input._picker
        items = picker.enabled_items() if picker is not None else config.items
        from prompt_toolkit.application import get_app
        width = get_app().output.get_size().columns
        return StatusLine(
            model=self.model,
            current_dir=getattr(self.agent, "work_dir", self.project_path),
            conversation=conversation,
            context_window=getattr(self.agent, "context_window", 0),
            permissions="Workspace" if enforced else "No sandbox",
            approval_mode="Ask for approval",
            run_state=self._run_state,
            items=items,
            agent=self.agent,
        ).render(width=width)

    def _render_picker_preview(self, picker: Any) -> str:
        from prompt_toolkit.application import get_app

        from mewcode.statusline import StatusLine
        width = get_app().output.get_size().columns
        return StatusLine(
            model=self.model,
            current_dir=getattr(self.agent, "work_dir", self.project_path),
            conversation=getattr(self, "_conversation", None),
            context_window=getattr(self.agent, "context_window", 0),
            run_state=self._run_state,
            agent=self.agent,
            items=picker.enabled_items(),
        ).render(width=width)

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
        self._append_transcript(None, text)

    def send_user_message(self, text: str) -> None:
        self._pending_user_message = text

    def set_plan_mode(self, enabled: bool) -> None:
        current = getattr(getattr(self.agent, "permission_mode", None), "value", self.permission_mode)
        if enabled:
            if current != PermissionMode.PLAN.value:
                self._permission_mode_before_plan = current
            target = PermissionMode.PLAN
        else:
            target = PermissionMode(
                self._permission_mode_before_plan or PermissionMode.DEFAULT.value
            )
            self._permission_mode_before_plan = None
        if hasattr(self.agent, "set_permission_mode"):
            self.agent.set_permission_mode(target)
        self.permission_mode = target.value

    def get_token_count(self) -> tuple[int, int]:
        return self.agent.total_input_tokens, self.agent.total_output_tokens

    def refresh_status(self) -> None:
        return None

    async def configure_statusline(self) -> None:
        from mewcode.statusline import StatusLinePicker

        picker = StatusLinePicker(self.config.get("statusline_path"))
        result = await self.input.run_picker(picker)
        if picker.error:
            self.add_system_message(f"状态栏配置保存失败: {picker.error}")
        elif result is False:
            self.add_system_message("状态栏配置已取消")
        else:
            from mewcode.statusline import load_statusline_config
            self._statusline_config = load_statusline_config(self.config.get("statusline_path"))
            self.add_system_message("状态栏配置已保存")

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
            "resume_interrupted": self._resume_interrupted_session,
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
        from mewcode.filehistory import rebind_session_file_runtime

        self.session = session
        runtime = rebind_session_file_runtime(
            agent=self.agent,
            registry=self.agent.registry,
            workspace_root=self.agent.work_dir,
            session_id=session.session_id,
            file_worker=self.file_worker,
            context_provider=(
                lambda: ToolExecutionContext(
                    working_directory=self.agent.work_dir,
                    sandbox_policy=self.agent.permission_checker.sandbox_manager.policy_for(
                        self.agent.permission_mode,
                        workspace_root=self.agent.work_dir,
                    ),
                )
            )
            if self.file_worker is not None
            else None,
        )
        self.file_history = runtime.root_history

    def _set_conversation(self, conversation: ConversationManager) -> None:
        self._conversation = conversation

    async def _resume_interrupted_session(
        self, conversation: ConversationManager
    ) -> None:
        self._conversation = conversation
        await self._run_turn("", conversation)

    def _finish_stream(self) -> None:
        if self._stream_active:
            if not self._live_surface_active:
                self.transcript.end_stream()
            else:
                self._enqueue_output(self.transcript.end_stream)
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
        await self.input.start()
        self._notification_task = asyncio.create_task(
            self._notification_loop(conversation),
            name="mewcode:line-notifications",
        )
        try:
            while True:
                text = await self.input.read("❯")
                if text is None:
                    if not await self._confirm_managed_process_exit():
                        continue
                    self.add_system_message("Input closed; exiting")
                    return
                text = text.strip()
                if not text:
                    continue
                if text in {"/exit", "/quit", "/q"}:
                    if not await self._confirm_managed_process_exit():
                        continue
                    self.add_system_message("Goodbye")
                    return
                if await self._dispatch_command(text, conversation):
                    conversation = getattr(self, "_conversation", conversation)
                    continue
                await self._run_turn(text, conversation)
        finally:
            try:
                if self._notification_task is not None:
                    self._notification_task.cancel()
                    try:
                        await self._notification_task
                    except asyncio.CancelledError:
                        pass
                    self._notification_task = None
                await self._stop_output_worker()
            finally:
                await self.input.close()

    async def _confirm_managed_process_exit(self) -> bool:
        manager = getattr(self, "process_task_manager", None)
        active = list(manager.active_tasks) if manager is not None else []
        if not active:
            return True
        lines = [f"仍有 {len(active)} 个托管后台任务正在运行："]
        now = datetime.now(UTC)
        for index, task in enumerate(active, start=1):
            elapsed = max(0, int((now - task.started_at).total_seconds()))
            lines.append(f"{index}. {task.name} 已运行 {elapsed} 秒")
        lines.append("退出将终止这些任务及其子进程。")
        self.add_system_message("\n".join(lines))
        answer = await self.input.read("终止任务并退出？[y/N]")
        return answer is not None and answer.strip().lower() in {"y", "yes"}

    async def _run_turn(self, text: str, conversation: ConversationManager) -> None:
        async with self._turn_lock:
            await self._run_turn_locked(text, conversation)

    async def _run_turn_locked(
        self, text: str, conversation: ConversationManager
    ) -> None:
        from mewcode.conversation import Message

        if text:
            user_message = Message(role="user", content=text)
            conversation.add_user_message(text)
            if self.session is not None:
                self.session.append(user_message)
        persisted_ids = {id(message) for message in conversation.history}

        self._turn_active = True
        self._turn_task = asyncio.current_task()
        self._set_run_state("Working")
        try:
            self._cancel_turn_requested = False
            async for event in self.agent.run(conversation):
                if isinstance(event, StreamText):
                    self._stream_transcript(event.text)
                    self._stream_active = True
                elif isinstance(event, ToolUseEvent):
                    self._finish_stream()
                    self._append_transcript("tool", f"{event.tool_name} {event.arguments}")
                    self._start_tool_status(event.tool_name)
                elif isinstance(event, ToolActivityEvent):
                    self._active_tool_activity = time.monotonic()
                elif isinstance(event, PermissionRequest):
                    self.agent.submit_interrupt_response(
                        event.request_id, await self._permission(event)
                    )
                    if self._cancel_turn_requested:
                        raise asyncio.CancelledError
                elif isinstance(event, AskUserEvent):
                    await self._ask_user(event)
                elif isinstance(event, PlanApprovalRequest):
                    await self._approve_plan(event)
                elif isinstance(event, ToolResultEvent):
                    self._stop_tool_status()
                    self._finish_stream()
                    status = "error" if event.is_error else "ok"
                    self._append_transcript("tool", self._format_tool_result(event, status))
                elif isinstance(event, HookEvent):
                    self._finish_stream()
                    status = "ok" if event.success else "error"
                    self._append_transcript("hook", f"{event.hook_id} [{status}] {event.output}")
                elif isinstance(event, RetryEvent):
                    self._finish_stream()
                    self._append_transcript(None, f"retry: {event.reason}")
                elif isinstance(event, ErrorEvent):
                    self._finish_stream()
                    self._append_transcript("error", event.message)
                elif isinstance(event, CompactNotification):
                    self._finish_stream()
                elif isinstance(event, LoopComplete):
                    self._finish_stream()
                    self._persist_new_messages(conversation, persisted_ids)
        except asyncio.CancelledError:
            self._finish_stream()
            take_notifications: Any = getattr(
                self.agent, "take_cancellation_notifications", None
            )
            if callable(take_notifications):
                notifications: Any = take_notifications()
                for tool_name, outcome in notifications:
                    self._append_transcript(None, outcome.user_text(tool_name))
        except Exception as exc:
            self._finish_stream()
            self._append_transcript("error", str(exc))
        finally:
            self._stop_tool_status()
            self._persist_new_messages(conversation, persisted_ids)
            if self.session is not None:
                self.session.update_usage(
                    input_tokens=self.agent.total_input_tokens,
                    output_tokens=self.agent.total_output_tokens,
                )
            self._turn_active = False
            self._turn_task = None
            self._set_run_state("Ready")

    async def _notification_loop(
        self, conversation: ConversationManager
    ) -> None:
        while True:
            await asyncio.sleep(2)
            await self._process_pending_notifications(conversation)

    async def _process_pending_notifications(
        self, conversation: ConversationManager
    ) -> bool:
        notification_fn: Any = getattr(self.agent, "notification_fn", None)
        if not callable(notification_fn) or self._turn_active or self._turn_lock.locked():
            return False
        async with self._turn_lock:
            if self._turn_active:
                return False
            notes: Any = notification_fn()
            if not notes:
                return False
            for note in notes:
                conversation.add_system_reminder(note)
            self.add_system_message("收到团队或后台任务通知，正在处理。")
            await self._run_turn_locked("", conversation)
            return True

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
        self._set_run_state("Approval required")
        self._append_transcript("permission", request.description)
        answer = await self.input.read("Allow? [y]es/[s]ession/[a]lways/[n]o")
        self._set_run_state("Working")
        if answer is None:
            self._append_transcript("permission", "denied (input closed)")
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

    async def _ask_user(self, event: AskUserEvent) -> None:
        self._set_run_state("Input required")
        answers: dict[str, str] = {}
        for question in event.questions:
            answer = await self.input.read(question.get("message", question.get("name", "Answer:")))
            if answer is None:
                self.agent.submit_interrupt_response(event.request_id, answers)
                self._set_run_state("Working")
                return
            answers[question.get("name", "answer")] = answer
        self.agent.submit_interrupt_response(event.request_id, answers)
        self._set_run_state("Working")

    async def _approve_plan(self, event: PlanApprovalRequest) -> None:
        self._set_run_state("Approval required")
        if event.plan_content:
            self._append_transcript("plan", event.plan_content)
        answer = await self.input.read(
            "Execute plan with [1] dontAsk (safety checks still apply) / "
            "[2] bypassPermissions (full access; bypasses permission rules "
            "and sandbox restrictions) / [c]ancel"
        )
        normalized = answer.strip().lower() if answer is not None else "cancel"
        permission_mode = {
            "1": PermissionMode.DONT_ASK,
            "dontask": PermissionMode.DONT_ASK,
            "2": PermissionMode.BYPASS,
            "bypasspermissions": PermissionMode.BYPASS,
        }.get(normalized)
        self.agent.submit_plan_approval(event.request_id, permission_mode)
        self._set_run_state("Working")
