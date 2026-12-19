"""会话工作记忆只保留实体摘要和可复用的语义条件。"""

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from typing import Any, Self

from dokkan_agent.domain.tool.models import JsonValue

WORKING_MEMORY_VERSION = 1  # 记忆结构版本，独立于数据库版本
MAX_CARD_ENTITIES = 6  # 最近提及的卡片数
MAX_BOSS_ENTITIES = 4  # 最近提及的关卡数
MAX_CARD_CALC_STATES = 4  # 可恢复计算条件的卡片数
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
class PendingClarification:
    original_intent: str
    question: str
    card_id: int | None = None
    boss_map_id: int | None = None
    created_turn: int = 0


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
            is_calc = isinstance(item, CardCalcRecord)
            turns[idx] = item.updated_turn if is_calc else item.last_turn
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

    def clear_active_boss(self) -> None:
        self.active_boss = None

    def is_boss_fresh(self) -> bool:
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
                data[slot] = model(**value)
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
        if id_type is int:
            memory.record_card_calc(card_id, legacy)
        match legacy:
            case {'damageCheck': dict() as damage} if damage:
                memory.record_active_boss(damage)
        return memory
