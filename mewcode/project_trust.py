"""Persist explicit trust for project-controlled executable configuration."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path


class UntrustedProjectError(RuntimeError):
    """Raised before project-controlled configuration is interpreted."""


_TRUST_SURFACES = (
    ".mewcode/config.yaml",
    ".mewcode/config.local.yaml",
    ".mewcode/permissions.yaml",
    ".mewcode/permissions.local.yaml",
)
_TRUST_GLOBS = (
    ".mewcode/rules/*.rules",
    ".mewcode/skills/**/*.md",
    ".mewcode/skills/**/tool.json",
    ".mewcode/skills/**/*.py",
    ".mewcode/agents/**/*",
)


def _canonical_project(project_root: str | Path) -> Path:
    return Path(project_root).expanduser().resolve(strict=True)


def _trust_files(root: Path) -> list[Path]:
    candidates = {root / relative for relative in _TRUST_SURFACES}
    for pattern in _TRUST_GLOBS:
        candidates.update(root.glob(pattern))
    return sorted((p for p in candidates if p.is_file()), key=lambda p: str(p))


def project_requires_trust(project_root: str | Path) -> bool:
    return bool(_trust_files(_canonical_project(project_root)))


def project_trust_manifest(project_root: str | Path) -> str:
    """Hash every project surface that can alter execution or authorization."""
    root = _canonical_project(project_root)

    digest = hashlib.sha256()
    for path in _trust_files(root):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        data = path.read_bytes()
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


class ProjectTrustStore:
    """User-owned trust database kept outside the project repository."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or (Path.home() / ".mewcode" / "trusted-projects.json"))

    def _load(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        projects = raw.get("projects", {}) if isinstance(raw, dict) else {}
        if not isinstance(projects, dict):
            return {}
        return {
            str(key): str(value)
            for key, value in projects.items()
            if isinstance(key, str) and isinstance(value, str)
        }

    def is_trusted(self, project_root: str | Path) -> bool:
        root = _canonical_project(project_root)
        return self._load().get(os.path.normcase(str(root))) == project_trust_manifest(root)

    def trust(self, project_root: str | Path) -> None:
        root = _canonical_project(project_root)
        projects = self._load()
        projects[os.path.normcase(str(root))] = project_trust_manifest(root)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"version": 1, "projects": projects}, indent=2, sort_keys=True)
        fd, temporary = tempfile.mkstemp(
            prefix="trusted-projects-", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
