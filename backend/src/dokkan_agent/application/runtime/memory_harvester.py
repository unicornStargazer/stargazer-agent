"""从已成功的工具结果中提取简短实体信息。"""

import re
from dataclasses import asdict
from typing import Any

from dokkan_agent.application.runtime.models import ClarificationRequested
from dokkan_agent.domain.memory.models import (
    BossEntityBrief,
    CardEntityBrief,
    PendingClarification,
    SessionWorkingMemory,
    TopicThread,
)
from dokkan_agent.domain.tool.models import JsonValue

MAX_SUMMARY_CHARS = 160  # 每类摘要的字符上限
MAX_EFFECTS = 3  # 每类只保留前几项效果


# 旧协议的具名效果映射为可读语义，不透传任意内部编号。
_LEGACY_EFFECT_LABELS = {'hit': '受击（hit）'}


def _effect_summary(effects: object) -> str:
    match effects:
        case list():
            pass
        case _:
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
        case {'cardId': int() as card_id, 'name': str() as name} if id_type is int and name:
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
    memory.bind_subject_card(card_id, name)


def _rows(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    rows = data.get(key)
    match rows:
        case list():
            pass
        case _:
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
    if map_id is None or id_type is not int:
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
        match map_id:
            case int() if id_type is int:
                pending.boss_map_id = map_id
    options = []
    for option in clarification.options:
        item = asdict(option)
        if option.state_patch is None:
            patch: dict[str, JsonValue] = {}
            ids = re.findall(r'(?i)(?<![a-z0-9_])(card_?id|(?:boss_?)?map_?id)\s*[=:：]\s*(\d{1,12})(?![a-z0-9_])', option.reply_text)
            for key, value in ids:
                name = key.lower()
                field = 'card_id' if 'card' in name else 'boss_map_id'
                patch[field] = int(value)
            item['state_patch'] = patch
        options.append(item)
    pending.options = tuple(options)
    pending.title = clarification.title
    pending.selection_mode = clarification.selection_mode
    memory.pending_clarification = pending


def _choice_numbers(text: str, pending: PendingClarification) -> list[int]:
    numeric = re.fullmatch(r'[0-9]{1,9}(?:[\s,，、]+[0-9]{1,9})*', text)
    size = len(pending.options)
    numbers: dict[int, None] = {}
    if numeric:
        parts = re.split(r'[\s,，、]+', text)
        for part in parts:
            number = int(part)
            if not 1 <= number <= size:
                return []
            numbers[number] = None
    else:
        indexed = enumerate(pending.options, 1)
        mapping: dict[str, int] = {}
        for number, item in indexed:
            match item:
                case {'reply_text': str() as reply}:
                    key = reply.strip()
                    mapping[key] = number
        parts = text.split('；')
        if text in mapping:
            parts = [text]
        for part in parts:
            key = part.strip()
            if key not in mapping:
                return []
            numbers[mapping[key]] = None
    selected = list(numbers)
    return selected


def _apply_patch(patch: dict[str, JsonValue], memory: SessionWorkingMemory) -> None:
    match patch:
        case {'card_id': int() as card_id} if card_id > 0 and card_id is not True:
            memory.bind_subject_card(card_id)
    thread = memory.active_thread
    if thread is None:
        thread = TopicThread(f't_{memory.turn_index}', subject_card_id=memory.active_card_id)
        memory.active_thread = thread
    confirmed = thread.confirmed_patch
    target = memory.active_boss
    if target and 'boss_map_id' in patch:
        previous = target.damage_check
        old_map = previous.get('bossMapId')
        if old_map is not None and old_map != patch['boss_map_id']:
            # 新关卡不能继承旧关卡的属性与阶段。
            target = None
            for key in ('enemy_prop_type', 'battle_number', 'phase_number'):
                confirmed.pop(key, None)
    confirmed.update(patch)
    damage: dict[str, JsonValue] = {}
    if target:
        damage = dict(target.damage_check)
    fields = {'boss_map_id': 'bossMapId', 'enemy_prop_type': 'enemyPropType', 'battle_number': 'battleNumber', 'phase_number': 'phaseNumber'}
    entries = fields.items()
    changed = False
    for key, name in entries:
        if key in patch:
            damage[name] = patch[key]
            changed = True
    if changed:
        memory.record_active_boss(damage, target.boss_name if target else None)


def apply_clarification_reply(text: str, memory: SessionWorkingMemory) -> tuple[str, str | None]:
    """先校验整组选项，冲突时保留原问题且不写入部分状态。"""
    pending = memory.pending_clarification
    if pending is None:
        return text, None
    stripped = text.strip()
    numbers = _choice_numbers(stripped, pending)
    count = len(numbers)
    if pending.selection_mode == 'single' and count > 1:
        return text, '当前为单选，请只回复 1 个编号。'
    seen: dict[str, int] = {}
    replies = []
    patch: dict[str, JsonValue] = {}
    for number in numbers:
        item = pending.options[number - 1]
        match item:
            case {'exclusive_group': str() as group} if group:
                if group in seen:
                    first = seen[group]
                    return text, f'编号 {first} 和 {number} 属于互斥条件，只能选其中 1 项，请重新回复编号。'
                seen[group] = number
        match item:
            case {'reply_text': str() as reply}:
                replies.append(reply)
        match item:
            case {'state_patch': dict() as changes}:
                effects = patch.get('enabled_effect_ids')
                patch.update(changes)
                selected = changes.get('enabled_effect_ids')
                match effects, selected:
                    case list(), list():
                        patch['enabled_effect_ids'] = effects + selected
    if patch:
        _apply_patch(patch, memory)
    memory.pending_clarification = None
    if not replies:
        return text, None
    resolved = '；'.join(replies)
    return resolved, None
