"""每次运行独立的暂存状态；禁止把 Skill 正文或工具结果放入跨轮缓存。"""

from dataclasses import dataclass, field

from dokkan_agent.application.runtime.intent_router import RoutingPlan
from dokkan_agent.domain.agent.budget import RunBudget
from dokkan_agent.domain.skill.models import ActivatedSkill, LoadedSkillResource
from dokkan_agent.domain.memory.models import SessionWorkingMemory
from dokkan_agent.domain.tool.models import JsonValue


@dataclass(slots=True)
class RunContext:
    """由 Runner 每轮创建；仅共享不可变目录，激活、资源和预算属于当前请求。"""

    budget: RunBudget
    activated_skills: dict[str, ActivatedSkill] = field(default_factory=dict)
    loaded_resources: dict[tuple[str, str], LoadedSkillResource] = field(default_factory=dict)
    calc_state: dict[str, JsonValue] | None = None
    tool_success_counts: dict[str, int] = field(default_factory=dict)
    working_memory: SessionWorkingMemory = field(default_factory=SessionWorkingMemory)
    routing_plan: RoutingPlan | None = None
