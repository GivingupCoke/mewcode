# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

from pathlib import Path

from mewcode.path_security import UnsafePathError, absolute_path, secure_read_text

MAX_INCLUDE_DEPTH = 5
INCLUDE_PREFIX = "@include "


def process_includes(
    content: str,
    base_dir: Path,
    project_root: Path,
    depth: int = 0,
) -> str:
    if depth >= MAX_INCLUDE_DEPTH:
        return content

    lines = content.split("\n")
    result: list[str] = []


    for line in lines:
        stripped = line.strip()
        if not stripped.startswith(INCLUDE_PREFIX):
            result.append(line)
            continue

        rel_path = stripped[len(INCLUDE_PREFIX) :].strip()
        try:
            abs_path = absolute_path(base_dir / rel_path)
            included = secure_read_text(abs_path, root=project_root)
        except (UnsafePathError, ValueError):
            result.append("<!-- @include blocked: path outside project -->")
            continue
        except (FileNotFoundError, IsADirectoryError, OSError, UnicodeError):
            result.append("<!-- @include skipped: file not found -->")
            continue
        processed = process_includes(included, abs_path.parent, project_root, depth + 1)
        result.append(processed)

    return "\n".join(result)


def load_instructions(
    project_root: str, *, fallback_root: str | None = None
) -> str:
    root = absolute_path(project_root)
    home = Path.home()

    project_paths = [
        (root / "MEWCODE.md", root),
        (root / ".mewcode" / "MEWCODE.md", root),
    ]
    if fallback_root is not None:
        fallback = absolute_path(fallback_root)
        if fallback != root:
            for relative in (Path("MEWCODE.md"), Path(".mewcode/MEWCODE.md")):
                try:
                    secure_read_text(root / relative, root=root)
                except (OSError, UnicodeError):
                    project_paths.append((fallback / relative, fallback))
    paths = project_paths + [(home / ".mewcode" / "MEWCODE.md", home)]

    sections: list[str] = []
    for path, include_root in paths:
        try:
            content = secure_read_text(path, root=include_root)
        except (OSError, UnicodeError):
            continue
        processed = process_includes(content, path.parent, include_root)
        sections.append(processed)

    return "\n---\n".join(sections)
