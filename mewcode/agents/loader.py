# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import importlib.resources
import hashlib
import logging
from pathlib import Path

from mewcode.agents.parser import AgentDef, AgentParseError, parse_agent_file

log = logging.getLogger(__name__)

PROJECT_AGENTS_DIR = ".mewcode/agents"
USER_AGENTS_DIR = "~/.mewcode/agents"


class AgentLoader:
    def __init__(self, work_dir: str, enable_verification: bool = False) -> None:
        self._work_dir = work_dir
        self._enable_verification = enable_verification
        self._project_dir = Path(work_dir) / PROJECT_AGENTS_DIR
        self._user_dir = Path(USER_AGENTS_DIR).expanduser()
        self._agents: dict[str, AgentDef] = {}
        self._cache: dict[str, AgentDef] = {}
        self._path_cache: dict[Path, AgentDef] = {}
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
            paths.update(
                entry.resolve(strict=False)
                for entry in directory.iterdir()
                if entry.is_file() and entry.suffix == ".md"
            )
        return frozenset(self._version(path) for path in paths)

    def _refresh_if_sources_changed(self) -> None:
        if self._source_snapshot() != self._source_versions:
            self.load_all()

    def _scan_directory(self, path: Path, source: str) -> list[AgentDef]:
        results: list[AgentDef] = []
        if not path.is_dir():
            return results
        for entry in sorted(path.iterdir()):
            if not entry.is_file() or entry.suffix != ".md":
                continue
            try:
                agent = parse_agent_file(entry)
                agent.source = source
                agent.file_path = entry
                self._path_cache[entry.resolve(strict=False)] = agent
                results.append(agent)
            except AgentParseError as error:
                log.warning("Skipping agent file %s: %s", entry, error)
                cached = self._path_cache.get(entry.resolve(strict=False))
                if cached is not None:
                    results.append(cached)
        return results

    def _load_builtins(self) -> list[AgentDef]:
        results: list[AgentDef] = []
        try:
            builtins_pkg = importlib.resources.files("mewcode.agents.builtins")
        except (ModuleNotFoundError, TypeError):
            log.warning("Could not load built-in agents package")
            return results
        for item in builtins_pkg.iterdir():
            if not item.name.endswith(".md"):
                continue
            try:
                raw = item.read_text(encoding="utf-8")
                from mewcode.agents.parser import _validate_agent_meta, parse_frontmatter

                meta, body = parse_frontmatter(raw)
                _validate_agent_meta(meta, item.name)
                agent = AgentDef(
                    agent_type=meta["name"],
                    when_to_use=meta["description"],
                    system_prompt=body,
                    tools=meta.get("tools", []),
                    disallowed_tools=meta.get("disallowedTools", []),
                    model=str(meta.get("model", "inherit")),
                    max_turns=meta.get("maxTurns", 50),
                    permission_mode=str(meta.get("permissionMode", "default")),
                    background=bool(meta.get("background", False)),
                    file_path=None,
                    source="builtin",
                )
                if agent.agent_type == "Verification" and not self._enable_verification:
                    continue
                results.append(agent)
            except Exception as error:
                log.warning("Skipping built-in agent %s: %s", item.name, error)
        return results

    def load_all(self) -> dict[str, AgentDef]:
        seen: dict[str, AgentDef] = {}
        for agent in self._scan_directory(self._project_dir, "project"):
            seen.setdefault(agent.agent_type, agent)
        for agent in self._scan_directory(self._user_dir, "user"):
            seen.setdefault(agent.agent_type, agent)
        for agent in self._load_builtins():
            seen.setdefault(agent.agent_type, agent)
        self._agents = seen
        self._cache.update(seen)
        self._source_versions = self._source_snapshot()
        return seen

    def get(self, agent_type: str) -> AgentDef | None:
        self._refresh_if_sources_changed()
        cached = self._agents.get(agent_type)
        if cached is None:
            self.load_all()
            cached = self._agents.get(agent_type)
            if cached is None:
                return None
        if cached.file_path is None:
            return cached
        if not cached.file_path.is_file():
            self.load_all()
            return self._agents.get(agent_type)
        try:
            reloaded = parse_agent_file(cached.file_path)
            reloaded.source = cached.source
            reloaded.file_path = cached.file_path
        except AgentParseError as error:
            log.warning("Hot reload failed for %s, using cached: %s", agent_type, error)
            return self._cache.get(agent_type, cached)
        if reloaded.agent_type != agent_type:
            self.load_all()
            return self._agents.get(agent_type)
        self._agents[agent_type] = reloaded
        self._cache[agent_type] = reloaded
        self._path_cache[cached.file_path.resolve(strict=False)] = reloaded
        return reloaded

    def list_agents(self) -> list[tuple[str, str]]:
        self._refresh_if_sources_changed()
        return [(agent.agent_type, agent.when_to_use) for agent in self._agents.values()]

    def register_plugin_source(self, path: Path) -> None:
        pass
