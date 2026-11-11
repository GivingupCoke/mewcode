# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.content import Content
from textual.widgets import Static

from mewcode.runtime.events import PermissionResponse
from mewcode.ui_markup import SafeMarkup


_PERM_OPTIONS = [
    ("Yes", PermissionResponse.ALLOW),
    ("Yes, and don't ask again for this pattern", PermissionResponse.ALLOW_ALWAYS),
    ("No", PermissionResponse.DENY),
]

_MCP_PERM_OPTIONS = [
    ("Yes, once", PermissionResponse.ALLOW),
    ("Yes, for this session", PermissionResponse.ALLOW_SESSION),
    ("Yes, always for this server and tool", PermissionResponse.ALLOW_ALWAYS),
    ("No", PermissionResponse.DENY),
]

_ONCE_PERM_OPTIONS = [
    ("Yes, once", PermissionResponse.ALLOW),
    ("No", PermissionResponse.DENY),
]


class InlinePermissionWidget(Vertical, can_focus=True):
    """渲染在聊天区域内部的内联权限确认提示。

    与 Go 版 TUI 的权限对话框一致：工具名 + 描述 + 带编号的
    选项，支持方向键导航 + 回车确认。
    """

    BINDINGS = [
        Binding("up", "cursor_up", "Up", priority=True),
        Binding("down", "cursor_down", "Down", priority=True),
        Binding("enter", "select", "Select", priority=True),
        Binding("escape", "deny", "Deny", priority=True),
    ]

    class Responded(Message):


        def __init__(self, response: PermissionResponse) -> None:
            super().__init__()
            self.response = response

    def __init__(
        self,
        tool_name: str,
        description: str,
        *,
        allow_session: bool = False,
        allow_always: bool = True,
        **kwargs,
    ) -> None:
        super().__init__(id="perm-inline", **kwargs)
        self._tool_name = tool_name
        self._description = description
        if allow_session:
            self._options = _MCP_PERM_OPTIONS
        elif not allow_always:
            self._options = _ONCE_PERM_OPTIONS
        else:
            self._options = _PERM_OPTIONS
        self._cursor = 0

    def compose(self) -> ComposeResult:
        yield Static(self._build_content(), id="perm-content")


    def on_mount(self) -> None:
        self.focus()

    def _build_content(self) -> Content:
        # Tool names and descriptions come from the model: insert them as
        # template values so brackets cannot restyle or hide the command.
        markup = SafeMarkup()
        lines = []
        lines.append(f"\n  [bold yellow]{markup.text(self._tool_name)} operation[/bold yellow]\n")
        lines.append(f"    {markup.text(self._description)}\n")
        lines.append("  [dim]This command requires approval[/dim]\n")
        lines.append("  Do you want to proceed?\n")

        for i, (label, _resp) in enumerate(self._options):
            if i == self._cursor:
                lines.append(f" [bold cyan]❯[/bold cyan] {i + 1}. [bold]{label}[/bold]")
            else:
                lines.append(f"   {i + 1}. [dim]{label}[/dim]")

        return markup.build("\n".join(lines))


    def _refresh(self) -> None:
        content = self.query_one("#perm-content", Static)
        content.update(self._build_content())

    def action_cursor_up(self) -> None:
        if self._cursor > 0:
            self._cursor -= 1
            self._refresh()

    def action_cursor_down(self) -> None:
        if self._cursor < len(self._options) - 1:
            self._cursor += 1
            self._refresh()

    def action_select(self) -> None:
        _, response = self._options[self._cursor]
        self.post_message(self.Responded(response))


    def action_deny(self) -> None:
        self.post_message(self.Responded(PermissionResponse.DENY))


class InlineMCPServerTrustWidget(Vertical, can_focus=True):
    """First-connection confirmation shown before an MCP transport is opened."""

    BINDINGS = [
        Binding("up", "cursor_up", "Up", priority=True),
        Binding("down", "cursor_down", "Down", priority=True),
        Binding("enter", "select", "Select", priority=True),
        Binding("escape", "deny", "Deny", priority=True),
    ]
    _OPTIONS = (("Trust and connect", True), ("Don't connect", False))

    class Responded(Message):
        def __init__(self, approved: bool) -> None:
            super().__init__()
            self.approved = approved

    def __init__(
        self,
        *,
        server_name: str,
        connection: str,
        sandbox: str = "not applicable (remote HTTP service)",
        **kwargs,
    ) -> None:
        super().__init__(id="mcp-trust-inline", **kwargs)
        self._server_name = server_name
        self._connection = connection
        self._sandbox = sandbox
        self._cursor = 0

    def compose(self) -> ComposeResult:
        yield Static(self._build_content(), id="mcp-trust-content")

    def on_mount(self) -> None:
        self.focus()

    def _build_content(self) -> Content:
        markup = SafeMarkup()
        lines = [
            "\n  [bold yellow]Trust MCP server?[/bold yellow]\n",
            f"    Server: [bold]{markup.text(self._server_name)}[/bold]",
            f"    Connection: {markup.text(self._connection)}\n",
            f"    Sandbox: {markup.text(self._sandbox)}\n",
            "  [dim]The server is started only after approval. "
            "Header and environment values are not shown.[/dim]\n",
        ]
        for index, (label, _approved) in enumerate(self._OPTIONS):
            if index == self._cursor:
                lines.append(
                    f" [bold cyan]❯[/bold cyan] {index + 1}. [bold]{label}[/bold]"
                )
            else:
                lines.append(f"   {index + 1}. [dim]{label}[/dim]")
        return markup.build("\n".join(lines))

    def _refresh(self) -> None:
        self.query_one("#mcp-trust-content", Static).update(self._build_content())

    def action_cursor_up(self) -> None:
        if self._cursor > 0:
            self._cursor -= 1
            self._refresh()

    def action_cursor_down(self) -> None:
        if self._cursor < len(self._OPTIONS) - 1:
            self._cursor += 1
            self._refresh()

    def action_select(self) -> None:
        _, approved = self._OPTIONS[self._cursor]
        self.post_message(self.Responded(approved))

    def action_deny(self) -> None:
        self.post_message(self.Responded(False))
