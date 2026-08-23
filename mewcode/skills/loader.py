# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import importlib.resources
import hashlib
import logging
from pathlib import Path

from mewcode.skills.parser import SkillDef, SkillParseError, parse_frontmatter, parse_skill_file

log = logging.getLogger(__name__)

PROJECT_SKILLS_DIR = ".mewcode/skills"
USER_SKILLS_DIR = "~/.mewcode/skills"


class SkillLoader:
    def __init__(self, work_dir: str) -> None:
        self._work_dir = work_dir
        self._project_dir = Path(work_dir) / PROJECT_SKILLS_DIR
        self._user_dir = Path(USER_SKILLS_DIR).expanduser()
        self._skills: dict[str, SkillDef] = {}
        self._cache: dict[str, SkillDef] = {}
        self._path_cache: dict[Path, SkillDef] = {}
        self._source_versions: frozenset[tuple[Path, str]] = frozenset()

    @staticmethod
    def _version(path: Path) -> tuple[Path, str]:
        resolved = path.resolve(strict=False)
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            digest = "unreadable"
        return resolved, digest

    def _source_snapshot(self) -> frozenset[tuple[Path, str]]:
        paths: set[Path] = set()
        for directory in (self._project_dir, self._user_dir):
            if not directory.is_dir():
                continue
            for entry in directory.iterdir():
                if entry.is_file() and entry.suffix == ".md":
                    paths.add(entry.resolve(strict=False))
                elif entry.is_dir():
                    skill_md = entry / "SKILL.md"
                    if skill_md.is_file():
                        paths.add(skill_md.resolve(strict=False))
        return frozenset(self._version(path) for path in paths)

    def _refresh_if_sources_changed(self) -> None:
        if self._source_snapshot() != self._source_versions:
            self.load_all()

    def load_all(self) -> dict[str, SkillDef]:
        seen: dict[str, SkillDef] = {}
        for skill in self._scan_directory(self._project_dir, "project"):
            seen.setdefault(skill.name, skill)
        for skill in self._scan_directory(self._user_dir, "user"):
            seen.setdefault(skill.name, skill)
        for skill in self._load_builtins():
            seen.setdefault(skill.name, skill)
        self._skills = seen
        self._cache.update(seen)
        self._source_versions = self._source_snapshot()
        return seen

    def _scan_directory(self, path: Path, source: str) -> list[SkillDef]:
        results: list[SkillDef] = []
        if not path.is_dir():
            return results
        for entry in sorted(path.iterdir()):
            try:
                if entry.is_file() and entry.suffix == ".md":
                    skill = parse_skill_file(entry)
                    skill.source_path = entry
                    self._path_cache[entry.resolve(strict=False)] = skill
                    results.append(skill)
                elif entry.is_dir():
                    skill_md = entry / "SKILL.md"
                    if skill_md.is_file():
                        skill = parse_skill_file(skill_md)
                        skill.source_path = skill_md
                        skill.is_directory = True
                        self._path_cache[skill_md.resolve(strict=False)] = skill
                        results.append(skill)
            except SkillParseError as error:
                log.warning("Skipping %s skill '%s': %s", source, entry.name, error)
                source_path = entry if entry.is_file() else entry / "SKILL.md"
                cached = self._path_cache.get(source_path.resolve(strict=False))
                if cached is not None:
                    results.append(cached)
        return results

    def _load_builtins(self) -> list[SkillDef]:
        results: list[SkillDef] = []
        builtins_pkg = importlib.resources.files("mewcode.skills.builtins")
        for resource in builtins_pkg.iterdir():
            skill_md = resource / "SKILL.md" if resource.is_dir() else None
            if skill_md is None or not skill_md.is_file():
                continue
            try:
                raw = skill_md.read_text(encoding="utf-8")
                meta, body = parse_frontmatter(raw)
                from mewcode.skills.parser import _validate_meta

                _validate_meta(meta, f"builtin:{resource.name}")
                try:
                    source = Path(str(skill_md))
                except Exception:
                    source = None
                results.append(
                    SkillDef(
                        name=meta["name"],
                        description=meta["description"],
                        prompt_body=body,
                        allowed_tools=meta.get("allowedTools", []),
                        mode=meta.get("mode", "inline"),
                        model=meta.get("model"),
                        context=meta.get("context", "full"),
                        source_path=source,
                        is_directory=True,
                    )
                )
            except Exception as error:
                log.warning("Skipping builtin skill '%s': %s", resource.name, error)
        return results

    def get(self, name: str) -> SkillDef | None:
        self._refresh_if_sources_changed()
        skill = self._skills.get(name)
        if skill is None:
            self.load_all()
            skill = self._skills.get(name)
            if skill is None:
                return None

        if skill.source_path is None:
            return skill
        if not skill.source_path.is_file():
            self.load_all()
            return self._skills.get(name)
        try:
            fresh = parse_skill_file(skill.source_path)
            fresh.is_directory = skill.is_directory
            fresh.source_path = skill.source_path
        except SkillParseError as error:
            log.warning(
                "Hot-reload failed for skill '%s', using cached version: %s",
                name,
                error,
            )
            return self._cache.get(name, skill)
        if fresh.name != name:
            self.load_all()
            return self._skills.get(name)
        self._skills[name] = fresh
        self._cache[name] = fresh
        self._path_cache[skill.source_path.resolve(strict=False)] = fresh
        return fresh

    def get_catalog(self) -> list[tuple[str, str]]:
        self._refresh_if_sources_changed()
        return [(skill.name, skill.description) for skill in self._skills.values()]

    def reload(self) -> dict[str, SkillDef]:
        return self.load_all()

    def get_source_label(self, name: str) -> str:
        skill = self._skills.get(name)
        if skill is None:
            return "unknown"
        if skill.source_path is None:
            return "builtin"
        path_str = str(skill.source_path)
        if path_str.startswith(str(self._project_dir)):
            return "project"
        if path_str.startswith(str(self._user_dir)):
            return "user"
        return "builtin"
