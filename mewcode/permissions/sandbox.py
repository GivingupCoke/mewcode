# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

import os
import re
from pathlib import Path


class PathAccessPolicy:


    def __init__(
        self,
        project_root: str,
        extra_allowed: list[str] | None = None,
    ) -> None:
        root = Path(project_root).resolve()
        self._allowed_roots: list[Path] = [root]
        if extra_allowed:
            for p in extra_allowed:
                self._allowed_roots.append(Path(p).resolve())


    @property
    def project_root(self) -> Path:
        return self._allowed_roots[0]


    def check(self, path: str, dialect: str | None = None) -> tuple[bool, str]:
        if os.name == "nt" and dialect == "bash":
            match = re.match(r"^/([A-Za-z])(?:/(.*))?$", path)
            if match:
                suffix = match.group(2) or ""
                path = f"{match.group(1)}:/{suffix}"
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = self.project_root / p
        abs_path = p.absolute()

        try:
            real_path = abs_path.resolve(strict=True)
        except OSError:
            ancestor = abs_path
            while not ancestor.exists():
                parent = ancestor.parent
                if parent == ancestor:
                    return False, f"无法解析路径: {path}"
                ancestor = parent
            try:
                resolved_ancestor = ancestor.resolve(strict=True)
            except OSError:
                return False, f"无法解析路径: {path}"
            real_path = resolved_ancestor / abs_path.relative_to(ancestor)

        for root in self._allowed_roots:
            try:
                real_path.relative_to(root)
                return True, ""
            except ValueError:
                continue

        return False, f"路径 {path} 超出沙箱范围"


    def is_sensitive(self, path: str, dialect: str | None = None) -> bool:
        if os.name == "nt" and dialect == "bash":
            match = re.match(r"^/([A-Za-z])(?:/(.*))?$", path)
            if match:
                path = f"{match.group(1)}:/{match.group(2) or ''}"
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = self.project_root / p
        names = {part.lower() for part in p.parts}
        basename = p.name.lower()
        if basename == ".env" or basename.startswith(".env."):
            return True
        if basename in {"id_rsa", "id_ed25519", ".npmrc", ".pypirc", "credentials"}:
            return True
        if p.suffix.lower() in {".key", ".pem", ".p12", ".pfx"}:
            return True
        return bool(names & {".ssh", ".aws", ".kube", ".gnupg"})


# 向后兼容已有插件与配置；新代码应使用能准确表达职责的名称。
PathSandbox = PathAccessPolicy
