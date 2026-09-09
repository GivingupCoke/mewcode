# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

from typing import ClassVar

from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import Static

from mewcode.permissions import PermissionMode

_OPTIONS = [
    (
        "Yes, use dontAsk (no prompts; safety checks still apply)",
        PermissionMode.DONT_ASK,
    ),
    (
        "Yes, use bypassPermissions (full access; bypasses permission rules and sandbox restrictions)",
        PermissionMode.BYPASS,
    ),
]


class InlinePlanWidget(Vertical, can_focus=True):
    """内联的计划审批组件，格式与 Go 版 TUI 保持一致。"""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("up", "cursor_up", "Up", priority=True),
        Binding("down", "cursor_down", "Down", priority=True),
        Binding("enter", "select", "Select", priority=True),
        Binding("escape", "cancel", "Cancel", priority=True),
    ]

    class Responded(Message):
        def __init__(self, permission_mode: PermissionMode | None) -> None:
            super().__init__()
            self.permission_mode = permission_mode

    def __init__(self, **kwargs) -> None:
        super().__init__(id="plan-inline", **kwargs)
        self._cursor = 0

    def compose(self) -> ComposeResult:
        yield Static(self._build_content(), id="plan-content")

    def on_mount(self) -> None:
        self.focus()

    def _build_content(self) -> str:
        lines = [
            (
                "\n [bold #875fff]MewCode has written up a plan and is ready "
                "to execute. Would you like to proceed?[/bold #875fff]\n"
            )
        ]
        for i, (label, _choice) in enumerate(_OPTIONS):
            if i == self._cursor:
                lines.append(f" [bold cyan]❯[/bold cyan] {i + 1}. [bold]{label}[/bold]")
            else:
                lines.append(f"   {i + 1}. [dim]{label}[/dim]")

        return "\n".join(lines)

    def _refresh(self) -> None:
        self.query_one("#plan-content", Static).update(self._build_content())

    def action_cursor_up(self) -> None:
        if self._cursor > 0:
            self._cursor -= 1
            self._refresh()

    def action_cursor_down(self) -> None:
        if self._cursor < len(_OPTIONS) - 1:
            self._cursor += 1
            self._refresh()

    def action_select(self) -> None:
        self.post_message(self.Responded(_OPTIONS[self._cursor][1]))

    def action_cancel(self) -> None:
        self.post_message(self.Responded(None))
