"""Presentation state for the terminal's permission selector."""

from dataclasses import dataclass, field
import json

from prompt_toolkit.utils import get_cwidth

from mewcode.runtime.events import PermissionRequest, PermissionResponse


@dataclass
class ApprovalPanel:
    request: PermissionRequest
    directory: str
    selected: int = 0
    scroll: int = 0
    choices: list[tuple[str, str, PermissionResponse]] = field(init=False)

    def __post_init__(self) -> None:
        self.choices = [("允许这一次", "y", PermissionResponse.ALLOW)]
        if self.request.allow_session:
            self.choices.append(("本次会话允许", "s", PermissionResponse.ALLOW_SESSION))
        if self.request.allow_always:
            self.choices.append(("保存允许规则", "a", PermissionResponse.ALLOW_ALWAYS))
        self.choices.append(("拒绝", "n", PermissionResponse.DENY))

    def answer(self, key: str) -> PermissionResponse | None:
        if key in {"up", "down"}:
            self.selected = (self.selected + (1 if key == "down" else -1)) % len(self.choices)
        elif key == "enter":
            return self.choices[self.selected][2]
        elif key == "escape":
            return PermissionResponse.DENY
        else:
            for index, (_, shortcut, response) in enumerate(self.choices):
                if key == shortcut or key == str(index + 1):
                    return response
        return None

    def details(self, width: int) -> list[str]:
        # Render terminal controls as visible text, never as escape sequences.
        def clean(value: object) -> str:
            return "".join(c if c == "\n" or c.isprintable() else " " for c in str(value))

        command = self.request.arguments.get("command")
        argument_text = "$ " + command if isinstance(command, str) else (
            self.request.tool_name + " " + json.dumps(self.request.arguments, ensure_ascii=False, indent=2)
        )
        description = self.request.description.strip()
        if isinstance(command, str) and description == command.strip():
            description = ""
        text = clean(f"工作目录：{self.directory}\n{description}\n\n{argument_text}")
        rows = []
        for line in text.split("\n"):
            row, cells = "", 0
            for char in line:
                size = max(0, get_cwidth(char))
                if row and cells + size > max(1, width):
                    rows.append(row)
                    row, cells = "", 0
                row += char
                cells += size
            rows.append(row)
        return rows

    def options(self) -> list[tuple[str, str]]:
        fragments = []
        for index, (label, shortcut, _) in enumerate(self.choices):
            selected = index == self.selected
            fragments.append(("class:approval.selected" if selected else "", (
                f"{'❯' if selected else ' '} {index + 1}. {label}  [{shortcut}]\n"
            )))
        fragments.append(("dim", "↑↓ 选择 · Enter 确认 · Esc 拒绝\nPgUp/PgDn 查看完整内容"))
        return fragments
