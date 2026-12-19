"""从已成功的工具结果中提取简短实体信息。"""

from typing import Any

from dokkan_agent.application.runtime.models import ClarificationRequested
from dokkan_agent.domain.memory.models import BossEntityBrief, CardEntityBrief, PendingClarification, SessionWorkingMemory

MAX_SUMMARY_CHARS = 160  # 每类摘要的字符上限
MAX_EFFECTS = 3  # 每类只保留前几项效果


# 旧协议的具名效果映射为可读语义，不透传任意内部编号。
_LEGACY_EFFECT_LABELS = {'hit': '受击（hit）'}


def _effect_summary(effects: object) -> str:
    valid = isinstance(effects, list)
    if not valid:
        return ''
    names = []
    for effect in effects[:MAX_EFFECTS]:
        structured = isinstance(effect, dict)
        if structured:
            for key in ('condition', 'name', 'label', 'description', 'type'):
                value = effect.get(key)
                text_value = isinstance(value, str)
                if text_value and value:
                    effect = value
                    break
            else:
                legacy = effect.get('effectId')
                is_label = isinstance(legacy, str)
                if is_label:
                    effect = _LEGACY_EFFECT_LABELS.get(legacy)
        is_text = isinstance(effect, str)
        if is_text:
            names.append(effect)
    text = '、'.join(names)
    return text[:MAX_SUMMARY_CHARS]


def _record_card(data: dict[str, Any], memory: SessionWorkingMemory) -> None:
    card_id = data.get('cardId')
    id_type = type(card_id)
    match data:
        case {'name': str() as name} if id_type is int and name:
            card = CardEntityBrief(card_id, name, last_turn=memory.turn_index)
        case _:
            return
    card.title = data.get('title')
    card.prop_type = data.get('propType')
    card.rarity = data.get('rarity')
    card.highest_state_key = data.get('highestStateKey')
    effects = data.get('passiveEffects')
    counters = data.get('antiSuperCountermeasures')
    passive = _effect_summary(effects)
    anti_super = _effect_summary(counters)
    parts = []
    if passive:
        parts.append(f'被动：{passive}')
    if anti_super:
        parts.append(f'反必杀：{anti_super}')
    if parts:
        card.key_summary = '；'.join(parts)
    memory.record_card_entity(card)


def _rows(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    rows = data.get(key)
    valid = isinstance(rows, list)
    if not valid:
        return []
    objects = []
    for row in rows:
        match row:
            case dict():
                objects.append(row)
    return objects


def _record_boss(data: dict[str, Any], memory: SessionWorkingMemory) -> None:
    map_id = data.get('mapId')
    id_type = type(map_id)
    if id_type is not int:
        return
    event_id = data.get('eventId')
    name = data.get('bossName')
    boss = BossEntityBrief(map_id, event_id, name or '', last_turn=memory.turn_index)
    phases = _rows(data, 'phases')
    battles = _rows(data, 'battles')
    for battle in battles:
        rounds = _rows(battle, 'rounds')
        phases.extend(rounds)
    labels = []
    numbered = enumerate(phases, start=1)
    for index, phase in numbered:
        number = phase.get('phaseNumber', index)
        enemies = _rows(phase, 'enemies')
        names = []
        for enemy in enemies:
            match enemy:
                case {'name': str() as enemy_name}:
                    names.append(enemy_name)
        text = '、'.join(names)
        if not boss.boss_name and names:
            boss.boss_name = names[0]
        labels.append(f'第{number}阶段 {text}')
    if labels:
        summary = '；'.join(labels)
        boss.phases_brief = summary[:MAX_SUMMARY_CHARS]
    memory.record_boss_entity(boss)


def harvest_tool_result(tool_name: str, payload: object, memory: SessionWorkingMemory) -> None:
    match payload:
        case {'ok': False}:
            return
        case {'data': dict() as data} | (dict() as data):
            pass
        case _:
            return
    if tool_name == 'search_cards':
        items = data.get('items')
        valid = isinstance(items, list)
        if not valid or not items:
            return
        count = len(items)
        exact = data.get('exactMatch')
        first_valid = isinstance(items[0], dict)
        if (count == 1 or exact is True) and first_valid:
            _record_card(items[0], memory)
    elif tool_name == 'get_card_detail':
        _record_card(data, memory)
    elif tool_name == 'get_boss_detail':
        _record_boss(data, memory)


def record_pending_clarification(clarification: ClarificationRequested, memory: SessionWorkingMemory) -> None:
    intent = memory.last_intent or clarification.title
    pending = PendingClarification(intent, clarification.question, memory.active_card_id, created_turn=memory.turn_index)
    if memory.active_boss is not None:
        damage = memory.active_boss.damage_check
        map_id = damage.get('bossMapId')
        id_type = type(map_id)
        if id_type is int:
            pending.boss_map_id = map_id
    memory.pending_clarification = pending
