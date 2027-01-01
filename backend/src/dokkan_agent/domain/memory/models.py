"""会话工作记忆只保留实体摘要和可复用的语义条件。"""

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from typing import Any, Self

from dokkan_agent.domain.tool.models import JsonValue

WORKING_MEMORY_VERSION = 1  # 记忆结构版本，独立于数据库版本
MAX_CARD_ENTITIES = 6  # 最近提及的卡片数
MAX_BOSS_ENTITIES = 4  # 最近提及的关卡数
MAX_CARD_CALC_STATES = 4  # 可恢复计算条件的卡片数
MAX_ARCHIVED_THREADS = 4
QQ_IDLE_ARCHIVE_MS = 7_200_000  # QQ 闲置两小时后归档
BOSS_TTL_TURNS = 2  # 当前目标的有效轮数


@dataclass(slots=True)
class CardEntityBrief:
    card_id: int
    name: str
    title: str | None = None
    prop_type: str | None = None
    rarity: str | None = None
    highest_state_key: str | None = None
    key_summary: str | None = None
    last_turn: int = 0


@dataclass(slots=True)
class BossEntityBrief:
    map_id: int
    event_id: int | None = None
    boss_name: str = ''
    phases_brief: str | None = None
    last_turn: int = 0


@dataclass(slots=True)
class CardCalcRecord:
    card_id: int
    semantic_request: dict[str, JsonValue]
    result_summary: str | None = None
    updated_turn: int = 0


@dataclass(slots=True)
class ActiveBossTarget:
    damage_check: dict[str, JsonValue]
    boss_name: str | None = None
    updated_turn: int = 0


@dataclass(slots=True)
class TopicThread:
    thread_id: str
    intent_mode: str = 'battle_eval'
    subject_card_id: int | None = None
    subject_card_name: str | None = None
    target_enemy: ActiveBossTarget | None = None
    last_activity_ms: int = 0
    confirmed_patch: dict[str, JsonValue] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TranscriptCallItem:
    call_id: str
    tool_name: str
    ok: bool
    error_code: str | None = None
    summary: str = ''
    arg_keys: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, JsonValue]:
        data = asdict(self)
        data['arg_keys'] = list(self.arg_keys)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, JsonValue]) -> Self:
        data: dict[str, Any] = dict(raw)
        keys = data.get('arg_keys', ())
        data['arg_keys'] = tuple(keys)
        item = cls(**data)
        return item


@dataclass(frozen=True, slots=True)
class TurnTranscriptRecord:
    session_id: str
    turn_index: int
    topic_id: str | None
    user_text: str
    calls: tuple[TranscriptCallItem, ...] = ()
    assistant_text: str = ''
    created_at_ms: int = 0

    def to_dict(self) -> dict[str, JsonValue]:
        data = asdict(self)
        calls = []
        for call in self.calls:
            item = call.to_dict()
            calls.append(item)
        data['calls'] = calls
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, JsonValue]) -> Self:
        data: dict[str, Any] = dict(raw)
        items = data.get('calls', ())
        calls = []
        for item in items:
            call = TranscriptCallItem.from_dict(item)
            calls.append(call)
        data['calls'] = tuple(calls)
        record = cls(**data)
        return record


@dataclass(frozen=True, slots=True)
class TraceStep:
    """只记录工具元数据，禁止写入参数值、响应和异常正文。"""

    tool_name: str
    ok: bool
    duration_ms: int
    error_code: str | None = None
    detail: str | None = None
    arg_keys: tuple[str, ...] = ()
    card_id: int | None = None

    def to_dict(self) -> dict[str, JsonValue]:
        data = asdict(self)
        data['arg_keys'] = list(self.arg_keys)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, JsonValue]) -> Self:
        data: dict[str, Any] = dict(raw)
        keys = data.get('arg_keys', ())
        data['arg_keys'] = tuple(keys)
        step = cls(**data)
        return step


@dataclass(frozen=True, slots=True)
class TurnTraceRecord:
    session_id: str
    request_id: str
    turn_index: int
    status: str
    routing_intent: str | None = None
    routing_reason: str | None = None
    active_topic_id: str | None = None
    subject_card_id: int | None = None
    model_calls: int = 0
    tool_executions: int = 0
    duration_ms: int = 0
    error_type: str | None = None
    guard_warnings: tuple[str, ...] = ()
    steps: tuple[TraceStep, ...] = ()
    created_at_ms: int = 0

    def to_dict(self) -> dict[str, JsonValue]:
        data = asdict(self)
        data['guard_warnings'] = list(self.guard_warnings)
        steps = []
        for step in self.steps:
            item = step.to_dict()
            steps.append(item)
        data['steps'] = steps
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, JsonValue]) -> Self:
        data: dict[str, Any] = dict(raw)
        warnings = data.get('guard_warnings', ())
        data['guard_warnings'] = tuple(warnings)
        items = data.get('steps', ())
        steps = []
        for item in items:
            step = TraceStep.from_dict(item)
            steps.append(step)
        data['steps'] = tuple(steps)
        trace = cls(**data)
        return trace


@dataclass(slots=True)
class PendingClarification:
    original_intent: str
    question: str
    card_id: int | None = None
    boss_map_id: int | None = None
    created_turn: int = 0
    title: str = ''
    selection_mode: str = 'single'
    options: tuple[dict[str, JsonValue], ...] = ()


@dataclass(slots=True)
class RollingSummary:
    covered_turns: int
    text: str


def strip_damage_check(semantic_request: dict[str, JsonValue]) -> dict[str, JsonValue]:
    state = deepcopy(semantic_request)
    state.pop('damageCheck', None)
    return state


def _record[T: (CardEntityBrief, BossEntityBrief, CardCalcRecord)](records: dict[int, T], key: int, record: T, limit: int) -> None:
    # 同轮更新时按最后写入顺序打破平局。
    records.pop(key, None)
    records[key] = record
    count = len(records)
    if count > limit:
        turns = {}
        entries = records.items()
        for idx, item in entries:
            match item:
                case CardCalcRecord():
                    turns[idx] = item.updated_turn
                case _:
                    turns[idx] = item.last_turn
        oldest = min(turns, key=turns.__getitem__)
        del records[oldest]


_INDEXED_SLOTS = {'cards': CardEntityBrief, 'bosses': BossEntityBrief, 'card_calc_states': CardCalcRecord}
_OPTIONAL_SLOTS = {'active_boss': ActiveBossTarget, 'pending_clarification': PendingClarification, 'rolling_summary': RollingSummary}


@dataclass(slots=True)
class SessionWorkingMemory:
    version: int = WORKING_MEMORY_VERSION
    turn_index: int = 0
    last_intent: str | None = None
    cards: dict[int, CardEntityBrief] = field(default_factory=dict)
    bosses: dict[int, BossEntityBrief] = field(default_factory=dict)
    card_calc_states: dict[int, CardCalcRecord] = field(default_factory=dict)
    active_card_id: int | None = None
    active_boss: ActiveBossTarget | None = None
    pending_clarification: PendingClarification | None = None
    rolling_summary: RollingSummary | None = None
    active_thread: TopicThread | None = None
    archived_threads: list[dict[str, JsonValue]] = field(default_factory=list)

    def _archive_thread(self) -> None:
        thread = self.active_thread
        if thread is None or thread.subject_card_id is None:
            return
        summary = asdict(thread)
        archives = self.archived_threads
        archives.append(summary)
        del archives[:-MAX_ARCHIVED_THREADS]

    def bind_subject_card(self, card_id: int, card_name: str | None = None, reset_enemy: bool = False) -> None:
        thread = self.active_thread
        if thread is None or thread.subject_card_id != card_id:
            self._archive_thread()
            self.active_thread = TopicThread(f't_{self.turn_index}_{card_id}', subject_card_id=card_id, subject_card_name=card_name)
            self.pending_clarification = None
            self.active_boss = None
        else:
            if card_name:
                thread.subject_card_name = card_name
            if reset_enemy:
                self.clear_active_boss()
        self.active_card_id = card_id

    def archive_if_idle(self, now_ms: int, max_idle_ms: int = QQ_IDLE_ARCHIVE_MS) -> bool:
        thread = self.active_thread
        if thread is None or thread.last_activity_ms <= 0 or now_ms - thread.last_activity_ms <= max_idle_ms:
            return False
        self._archive_thread()
        self.active_thread = None
        self.active_card_id = None
        self.active_boss = None
        self.pending_clarification = None
        self.rolling_summary = None
        return True

    def record_card_entity(self, entity: CardEntityBrief) -> None:
        _record(self.cards, entity.card_id, entity, MAX_CARD_ENTITIES)

    def record_boss_entity(self, entity: BossEntityBrief) -> None:
        _record(self.bosses, entity.map_id, entity, MAX_BOSS_ENTITIES)

    def record_card_calc(self, card_id: int, semantic_request: dict[str, JsonValue], result_summary: str | None = None) -> None:
        state = strip_damage_check(semantic_request)
        record = CardCalcRecord(card_id, state, result_summary, self.turn_index)
        _record(self.card_calc_states, card_id, record, MAX_CARD_CALC_STATES)
        self.active_card_id = card_id

    def record_active_boss(self, damage_check: dict[str, JsonValue], boss_name: str | None = None) -> None:
        conditions = deepcopy(damage_check)
        target = ActiveBossTarget(conditions, boss_name, self.turn_index)
        self.active_boss = target
        if self.active_thread:
            self.active_thread.target_enemy = target

    def clear_active_boss(self) -> None:
        self.active_boss = None
        if self.active_thread:
            self.active_thread.target_enemy = None

    def is_boss_fresh(self) -> bool:
        if self.active_thread and self.active_thread.target_enemy:
            return self.active_boss is not None
        return self.active_boss is not None and self.turn_index - self.active_boss.updated_turn <= BOSS_TTL_TURNS

    def card_calc_state(self, card_id: int | None = None) -> dict[str, JsonValue] | None:
        key = self.active_card_id if card_id is None else card_id
        if key is None:
            return None
        states = self.card_calc_states
        record = states.get(key)
        if record is None:
            return None
        state = deepcopy(record.semantic_request)
        return state

    def to_dict(self) -> dict[str, JsonValue]:
        data = asdict(self)
        for slot in _INDEXED_SLOTS:
            entries = data[slot].items()
            encoded = {}
            for key, value in entries:
                text = str(key)
                encoded[text] = value
            data[slot] = encoded
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, JsonValue]) -> Self:
        data: dict[str, Any] = deepcopy(raw)
        indexed = _INDEXED_SLOTS.items()
        for slot, model in indexed:
            records = data.get(slot, {})
            entries = records.items()
            decoded = {}
            for key, value in entries:
                index = int(key)
                record = model(**value)
                decoded[index] = record
            data[slot] = decoded
        optional = _OPTIONAL_SLOTS.items()
        for slot, model in optional:
            value = data.get(slot)
            if value is not None:
                if slot == 'pending_clarification':
                    options = value.get('options', ())
                    value['options'] = tuple(options)
                data[slot] = model(**value)
        thread = data.get('active_thread')
        if thread is not None:
            enemy = thread.get('target_enemy')
            if enemy is not None:
                thread['target_enemy'] = ActiveBossTarget(**enemy)
            data['active_thread'] = TopicThread(**thread)
        memory = cls(**data)
        records = memory.card_calc_states
        states = records.values()
        for record in states:
            request = record.semantic_request
            request.pop('damageCheck', None)
        return memory

    @classmethod
    def from_legacy_calc_state(cls, legacy: dict[str, JsonValue]) -> Self:
        memory = cls()
        card_id = legacy.get('cardId')
        id_type = type(card_id)
        match card_id:
            case int() if id_type is int:
                memory.record_card_calc(card_id, legacy)
        match legacy:
            case {'damageCheck': dict() as damage} if damage:
                memory.record_active_boss(damage)
        return memory
