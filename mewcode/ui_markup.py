"""Build Textual markup where external text is always shown verbatim.

Model output, commands, file names and session titles often contain
brackets (``[a-z]``, ``[/]``, ``app/[id]/page.tsx``).  Interpolating them into a
markup string lets them restyle or hide the surrounding text, and an
unbalanced tag raises ``MarkupError`` and stops the application.  String
escaping cannot cover every case: a value ending in a backslash escapes the
next tag.  Template variables are substituted as plain text and never parsed.
"""

from __future__ import annotations

from typing import Any

from textual.content import Content


class SafeMarkup:
    """Collect a markup template; external values are inserted as variables."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}

    def text(self, value: Any) -> str:
        """Return a placeholder that renders ``value`` verbatim."""
        name = f"mewcode_value_{len(self._values)}"
        self._values[name] = str(value)
        return f"${name}"

    def build(self, template: str) -> Content:
        return Content.from_markup(template, **self._values)
