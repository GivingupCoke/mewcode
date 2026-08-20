# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from mewcode.tools.base import Tool, ToolResult

if TYPE_CHECKING:
    from mewcode.agent import Agent
    from mewcode.skills.directory import register_skill_tools
    from mewcode.skills.loader import SkillLoader


class LoadSkillParams(BaseModel):
    name: str = Field(description="The name of the skill to load")


class LoadSkill(Tool):
    name = "LoadSkill"
    description = (
        "Load and activate a skill's text SOP by name. "
        "This action never imports Python or registers executable tools."
    )
    params_model = LoadSkillParams
    category = "read"
    is_concurrency_safe = False
    is_system_tool = True


    def __init__(self) -> None:
        self._loader: SkillLoader | None = None
        self._agent: Agent | None = None


    def set_loader(self, loader: SkillLoader) -> None:
        self._loader = loader

    def set_agent(self, agent: Agent) -> None:
        self._agent = agent


    async def execute(self, params: BaseModel) -> ToolResult:
        assert isinstance(params, LoadSkillParams)

        if self._loader is None or self._agent is None:
            return ToolResult(
                output="Error: LoadSkill not properly initialized",
                is_error=True,
            )

        skill = self._loader.get(params.name)
        if skill is None:
            available = ", ".join(n for n, _ in self._loader.get_catalog())
            return ToolResult(
                output=f"Error: unknown skill '{params.name}'. Available skills: {available}",
                is_error=True,
            )

        self._agent.activate_skill(skill.name, skill.prompt_body)

        return ToolResult(
            output=f"Skill '{skill.name}' activated. SOP pinned to environment context."
        )


class LoadSkillToolsParams(BaseModel):
    name: str = Field(description="The directory skill whose Python tools to load")


class LoadSkillTools(Tool):
    """Explicit code-loading boundary, separate from reading a skill SOP."""

    name = "LoadSkillTools"
    description = (
        "Import and register Python tools provided by a trusted directory skill. "
        "This executes project code and therefore requires command permission."
    )
    params_model = LoadSkillToolsParams
    category = "command"
    is_concurrency_safe = False
    is_system_tool = True

    def __init__(
        self,
        *,
        project_root: str | Path | None = None,
        trust_store: Any = None,
    ) -> None:
        self._loader: SkillLoader | None = None
        self._agent: Agent | None = None
        self._project_root = (
            Path(project_root).expanduser().resolve() if project_root is not None else None
        )
        self._trust_store = trust_store

    def set_loader(self, loader: SkillLoader) -> None:
        self._loader = loader

    def set_agent(self, agent: Agent) -> None:
        self._agent = agent

    async def execute(self, params: BaseModel) -> ToolResult:
        assert isinstance(params, LoadSkillToolsParams)
        if self._loader is None or self._agent is None:
            return ToolResult(
                output="Error: LoadSkillTools not properly initialized",
                is_error=True,
            )

        skill = self._loader.get(params.name)
        if skill is None:
            return ToolResult(output=f"Error: unknown skill '{params.name}'", is_error=True)
        if not skill.is_directory or skill.source_path is None:
            return ToolResult(
                output=f"Skill '{skill.name}' does not provide executable tools.",
                is_error=True,
            )

        if self._project_root is not None:
            project_skills = (self._project_root / ".mewcode" / "skills").resolve()
            source = skill.source_path.resolve()
            try:
                source.relative_to(project_skills)
            except ValueError:
                pass
            else:
                from mewcode.project_trust import ProjectTrustStore

                store = self._trust_store or ProjectTrustStore()
                if not store.is_trusted(self._project_root):
                    return ToolResult(
                        output=(
                            "Permission denied: project skill code is not trusted. "
                            "Review the project and run mewcode --trust-project."
                        ),
                        is_error=True,
                    )

        from mewcode.skills.directory import register_skill_tools

        count = register_skill_tools(skill.source_path.parent, self._agent.registry)
        return ToolResult(
            output=f"{count} specialized tool(s) registered for skill '{skill.name}'."
        )
