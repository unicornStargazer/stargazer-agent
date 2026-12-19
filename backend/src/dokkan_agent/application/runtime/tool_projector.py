"""只精简模型输入，保留前端和工作记忆使用的原始结果。"""

import json
from copy import deepcopy
from dataclasses import replace

from dokkan_agent.domain.agent.models import MessageRole, ModelMessage
from dokkan_agent.domain.tool.models import JsonValue, ToolResult

COMPACT_SEARCH_TOOLS = {'search_cards', 'search_challenges', 'search_categories'}
COMPACT_THRESHOLD_CHARS = 1200
PROJECTED_TOOLS = {'calc_card_panel', 'calc_battle_damage', 'get_card_detail', 'search_cards'}
PANEL_RESULTS = ('attackResult', 'defenseResult')
DEFENSE_RESULTS = ('preAction', 'preActionOnHit', 'postActionGuaranteed', 'postActionMax')
DAMAGE_RESULTS = ('takenResult', 'preActionTakenResult', 'dealtResult')
CARD_IMAGES = ('cardIcon', 'bannerUrl', 'artUrl')


def _strip_steps(group: JsonValue, fields: tuple[str, ...]) -> None:
    valid = isinstance(group, dict)
    if not valid:
        return
    for field in fields:
        node = group.get(field)
        valid_node = isinstance(node, dict)
        if valid_node:
            node.pop('steps', None)


def _project_data(name: str, data: dict[str, JsonValue]) -> None:
    if name == 'calc_card_panel':
        _strip_steps(data, PANEL_RESULTS)
        attacks = data.get('superAttacks')
        is_list = isinstance(attacks, list)
        if is_list:
            for item in attacks:
                is_attack = isinstance(item, dict)
                if is_attack:
                    _strip_steps(item, ('panelResult',))
        defense = data.get('defenseBreakdown')
        damage = data.get('damageResult')
        _strip_steps(defense, DEFENSE_RESULTS)
        _strip_steps(damage, DAMAGE_RESULTS)
    elif name == 'calc_battle_damage':
        _strip_steps(data, DAMAGE_RESULTS)
    elif name == 'get_card_detail':
        for field in CARD_IMAGES:
            data.pop(field, None)
    elif name == 'search_cards':
        items = data.get('items')
        valid_list = isinstance(items, list)
        if valid_list:
            for item in items:
                valid_item = isinstance(item, dict)
                if valid_item:
                    item.pop('cardIcon', None)


def project_tool_result_for_model(result: ToolResult) -> ToolResult:
    valid_payload = isinstance(result.payload, dict)
    if not result.success or not valid_payload or result.name not in PROJECTED_TOOLS:
        return result
    payload = deepcopy(result.payload)
    if result.name == 'calc_card_panel':
        payload.pop('parameters', None)
    data = payload.get('data')
    valid_data = isinstance(data, dict)
    if valid_data:
        _project_data(result.name, data)
    projected = replace(result, payload=payload)
    return projected


def compact_superseded_tool_messages(messages: list[ModelMessage]) -> list[ModelMessage]:
    indexed = enumerate(messages)
    last_assistant_idx = max((i for i, msg in indexed if msg.role == MessageRole.ASSISTANT), default=-1)
    compacted = messages.copy()
    indexed = enumerate(messages)
    for index, message in indexed:
        if index >= last_assistant_idx:
            break
        if message.role != MessageRole.TOOL or message.name not in COMPACT_SEARCH_TOOLS:
            continue
        size = len(message.content)
        if size > COMPACT_THRESHOLD_CHARS:
            placeholder = {'compacted': True, 'tool': message.name, 'note': '前序检索列表已折叠，请使用已获取的详情或会话记忆'}
            content = json.dumps(placeholder, ensure_ascii=False, separators=(',', ':'))
            compacted[index] = replace(message, content=content)
    return compacted
