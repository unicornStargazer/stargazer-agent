"""每次运行独立的暂存状态；禁止把 Skill 正文或工具结果放入跨轮缓存。"""

import time
from dataclasses import dataclass, field

from dokkan_agent.application.runtime.intent_router import RoutingPlan
from dokkan_agent.domain.agent.budget import RunBudget
from dokkan_agent.domain.memory.models import (
    SessionWorkingMemory,
    TraceStep,
    TranscriptCallItem,
    TurnTraceRecord,
)
from dokkan_agent.domain.skill.models import ActivatedSkill, LoadedSkillResource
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
    prefix_size: int = 0
    memory_index: int = 0
    has_memory_message: bool = False
    transcript_calls: list[TranscriptCallItem] = field(default_factory=list)
    trace_steps: list[TraceStep] = field(default_factory=list)
    guard_warnings: list[str] = field(default_factory=list)
    searched_card_ids: set[int] = field(default_factory=set)
    card_detail_cache: dict[tuple[int, str | None], JsonValue] = field(default_factory=dict)
    last_fact_anchors: list[dict[str, str]] = field(default_factory=list)
    had_service_error: bool = False
    had_missing_input_error: bool = False
    started_at: float = field(default_factory=time.monotonic)

    def trace(self, session_id: str, request_id: str, status: str, error_type: str | None = None) -> TurnTraceRecord:
        memory = self.working_memory
        thread = memory.active_thread
        plan = self.routing_plan
        topic_id = thread.thread_id if thread else None
        subject_id = thread.subject_card_id if thread else memory.active_card_id
        intent = plan.intent.value if plan else None
        reason = plan.reason if plan else None
        steps = tuple(self.trace_steps)
        warnings = tuple(self.guard_warnings)
        now = time.monotonic()
        duration = int((now - self.started_at) * 1000)
        timestamp = time.time_ns()
        budget = self.budget
        record = TurnTraceRecord(session_id, request_id, memory.turn_index, status, intent, reason, topic_id, subject_id, budget.model_calls, budget.tool_executions, duration, error_type, warnings, steps, timestamp // 1_000_000)
        return record
