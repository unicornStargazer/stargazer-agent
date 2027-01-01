"""运行输入和结果；与 HTTP、Profile 配置解析及会话提交解耦。"""

from dataclasses import dataclass
from typing import Literal

from dokkan_agent.domain.agent.models import ContentDelta, ReasoningDelta, UsageReported
from dokkan_agent.domain.conversation.models import (
    AssistantReply,
    ConversationCommand,
    ConversationTurn,
)
from dokkan_agent.domain.memory.models import (
    SessionWorkingMemory,
    TurnTraceRecord,
    TurnTranscriptRecord,
)
from dokkan_agent.domain.tool.models import JsonValue


@dataclass(frozen=True, slots=True)
class RunProfile:
    """由后续对话应用解析的本轮模型；这里没有 Skill ID。"""

    id: str
    model: str
    system_prompt: str | None = None
    history_limit: int | None = None
    supports_tools: bool = True  # 文件声明的工具能力；关闭时明确报错，不绕过 Skill 流程。
    provider_id: str | None = None
    reasoning_effort: str | None = None
    fallback_profile_id: str | None = None

    def __post_init__(self) -> None:
        if self.history_limit is not None and self.history_limit < 1:
            raise ValueError("history_limit 必须为正整数或省略")


@dataclass(frozen=True, slots=True)
class RunInput:
    command: ConversationCommand
    profile: RunProfile
    history: tuple[ConversationTurn, ...] = ()
    last_calc_state: dict[str, JsonValue] | None = None
    working_memory: SessionWorkingMemory | None = None
    transcripts: tuple[TurnTranscriptRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class RunResult:
    """运行成功仍未落库；ConversationService 提交后才能向 Web 发送 done。"""

    reply: AssistantReply
    model_calls: int
    tool_executions: int
    activated_skills: tuple[str, ...]
    updated_calc_state: dict[str, JsonValue] | None = None
    updated_working_memory: SessionWorkingMemory | None = None
    turn_trace: TurnTraceRecord | None = None
    turn_transcript: TurnTranscriptRecord | None = None


@dataclass(frozen=True, slots=True)
class ToolExecutionStarted:
    """工具开始执行的实时展示事件；不进入模型上下文也不落库。"""

    call_id: str
    tool_name: str


@dataclass(frozen=True, slots=True)
class ToolExecutionFinished:
    """工具执行结束的实时展示事件；包含成功标记与耗时。"""

    call_id: str
    tool_name: str
    success: bool
    duration_ms: int
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class ClarificationOption:
    """问答决策卡片中的单个可点选选项。"""

    label: str
    reply_text: str
    description: str | None = None
    exclusive_group: str | None = None
    card_icon: str | None = None
    state_patch: dict[str, JsonValue] | None = None


@dataclass(frozen=True, slots=True)
class ClarificationRequested:
    """主动中断推理并向前端发送问答决策卡片的事件。"""

    title: str
    question: str
    options: tuple[ClarificationOption, ...]
    allow_custom_input: bool = True
    selection_mode: str = "single"


@dataclass(frozen=True, slots=True)
class CalculationResultReady:
    """确定性面板计算结果，供前端以结构化卡片呈现。"""

    calculation_type: Literal["panel", "damage"]
    data: dict[str, JsonValue]
    parameters: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class RunFinished:
    result: RunResult


type RunEvent = (
    ContentDelta
    | ReasoningDelta
    | UsageReported
    | ToolExecutionStarted
    | ToolExecutionFinished
    | ClarificationRequested
    | CalculationResultReady
    | RunFinished
)


class ModelProtocolError(RuntimeError):
    """模型事件不完整或重复；禁止执行尚未完整结束的工具调用。"""


class ClarificationConflict(ValueError):
    """编号冲突，只携带本地生成的重选提示。"""


class ExplicitSkillError(ValueError):
    """用户显式选择了未知或无法激活的 Skill；不是可当文件路径处理的输入。"""
