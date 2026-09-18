# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

from pydantic import BaseModel, Field

from mewcode.tools.base import Tool, ToolCategory, ToolResult


class QuestionItem(BaseModel):
    type: str = Field(description="Question type: text, radio, select, checkbox")
    name: str = Field(description="Question identifier")
    message: str = Field(description="Question text to display")
    options: list[str] = Field(
        default_factory=list,
        description="Options for radio/select/checkbox types",
    )


class AskUserParams(BaseModel):
    questions: list[QuestionItem] = Field(
        description="List of questions to ask the user"
    )


class AskUserTool(Tool[AskUserParams]):
    name = "AskUserQuestion"
    description = (
        "Ask the user one or more questions when you need information "
        "that cannot be determined from code or context alone. Supports "
        "text input, radio (single select), select, and checkbox (multi select) "
        "question types."
    )
    params_model = AskUserParams
    category: ToolCategory = "read"
    is_system_tool = True
    should_defer = True


    async def execute(self, params: AskUserParams) -> ToolResult:
        del params
        return ToolResult(
            output=(
                "AskUserQuestion must be executed inside the LangGraph runtime "
                "so the request can be checkpointed and resumed."
            ),
            is_error=True,
        )
