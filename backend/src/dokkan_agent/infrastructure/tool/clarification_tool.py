"""主动澄清工具：当实体歧义、检索无果或条件缺失时立即中断并向用户返回问答决策卡片。"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.tool.function_tool import ExecutableTool, FunctionTool, ToolParameters
from dokkan_agent.domain.tool.models import JsonValue

CLARIFICATION_TOOL_NAME = "ask_user_clarification"


class ClarificationOptionInput(BaseModel):
    label: Annotated[str, Field(min_length=1, max_length=80)]
    reply_text: Annotated[str, Field(min_length=1, max_length=240)]
    description: Annotated[str | None, Field(min_length=1, max_length=800)] = None
    exclusive_group: Annotated[str | None, Field(min_length=1, max_length=60)] = None
    card_icon: Annotated[str | None, Field(min_length=1, max_length=512)] = None
    state_patch: dict[str, JsonValue] | None = None


class AskClarificationParameters(ToolParameters):
    title: Annotated[str, Field(min_length=1, max_length=80)]
    question: Annotated[str, Field(min_length=1, max_length=400)]
    options: Annotated[list[ClarificationOptionInput], Field(min_length=1, max_length=48)]
    allow_custom_input: bool = True
    selection_mode: Literal["single", "multiple"] = "single"


class ClarificationOutput(BaseModel):
    title: str
    question: str
    options: list[ClarificationOptionInput]
    allow_custom_input: bool
    selection_mode: Literal["single", "multiple"] = "single"


def create_clarification_tool() -> ExecutableTool:
    """注册主动澄清工具；由 AgentRunner 在执行成功后立即中断本轮循环。"""

    async def ask_clarification(parameters: AskClarificationParameters, context: RunContext) -> ClarificationOutput:
        output = ClarificationOutput(title=parameters.title, question=parameters.question, options=parameters.options, allow_custom_input=parameters.allow_custom_input, selection_mode=parameters.selection_mode)
        return output

    description = (
        "用于两种场景并立即中断推理返回精简问答卡片（建议 2~6 项，前端每个选项均自带输入框供用户补充数值）："
        "1) 卡片或 Boss 检索 1~2 次仍无唯一明确结果（0 条或同名歧义）；"
        "2) 面板/承伤测算时卡片存在强外部条件被动（如特定类别队友、特定敌人、吃珠/叠层数、互斥回合窗口、领域或低血量）且用户未说明，此时仅列出这 1~4 个强条件项（互斥项设相同 exclusive_group）；"
        "禁止把潜力、双 220% 队长、常规 Link、基本效果、攻击时/必杀时等默认生效的简单被动塞进卡片打扰用户。"
        "每个选项的 reply_text 应包含明确的 cardId/eventId/mapId 或清晰条件。已知字段请通过 state_patch 提交 card_id、boss_map_id、enemy_prop_type 或 enabled_effect_ids。"
    )
    tool = FunctionTool(name=CLARIFICATION_TOOL_NAME, description=description, parameters=AskClarificationParameters, output=ClarificationOutput, handler=ask_clarification)
    return tool
