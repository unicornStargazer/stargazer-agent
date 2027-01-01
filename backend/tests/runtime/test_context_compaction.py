"""验证模型上下文精简和前端原始数据隔离。"""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.runtime.context_builder import (
    ContextBuilder,
    context_characters,
    tool_result_message,
)
from dokkan_agent.application.runtime.history_compactor import (
    MAX_SUMMARY_CHARS,
    build_rolling_summary,
)
from dokkan_agent.application.runtime.models import RunInput, RunProfile
from dokkan_agent.application.runtime.tool_projector import (
    COMPACT_THRESHOLD_CHARS,
    compact_superseded_tool_messages,
    project_tool_result_for_model,
)
from dokkan_agent.application.skill.service import SkillService
from dokkan_agent.application.tool.registry import ToolRegistry
from dokkan_agent.domain.agent.budget import RunBudget, RunLimits
from dokkan_agent.domain.agent.models import MessageRole, ModelMessage
from dokkan_agent.domain.conversation.models import (
    AssistantReply,
    ConversationCommand,
    ConversationTurn,
)
from dokkan_agent.domain.memory.models import BossEntityBrief, CardEntityBrief, SessionWorkingMemory
from dokkan_agent.domain.tool.models import JsonValue, ToolResult
from dokkan_agent.infrastructure.skill.filesystem_catalog import FilesystemSkillCatalog


def test_panel_tool_projection_strips_steps_and_parameters_without_mutating_ui_payload() -> None:
    phases = ('preAction', 'preActionOnHit', 'postActionGuaranteed', 'postActionMax')
    damages = ('takenResult', 'preActionTakenResult', 'dealtResult')
    steps: list[JsonValue] = ['详细计算过程' * 200]
    primary = {'skillId': 77, 'role': 'PRIMARY', 'name': '协同作战', 'conditionDescription': '有贝吉塔'}
    data: dict[str, Any] = {
        'attackResult': {'finalValue': 900, 'steps': steps},
        'superAttacks': [{**primary, 'panelResult': {'finalValue': 900, 'steps': steps}}],
        'defenseResult': {'finalValue': 500, 'steps': steps},
        'defenseBreakdown': {key: {'finalValue': 300, 'steps': steps} for key in phases},
        'damageResult': {key: {'finalValue': 100, 'steps': steps} for key in damages},
        'combatSnapshot': {'hp': 800}, 'bossContext': {'mapId': 2}, 'resolvedCard': {'cardId': 1},
        'displayFocus': 'taken', 'turnSummary': {'turn': 1},
    }
    result = ToolResult('calc', 'calc_card_panel', {'ok': True, 'data': data, 'parameters': {'effects': steps}})
    original = deepcopy(result.payload)
    projected = project_tool_result_for_model(result)
    expected: dict[str, Any] = {
        **data, 'attackResult': {'finalValue': 900}, 'defenseResult': {'finalValue': 500},
        'superAttacks': [{**primary, 'panelResult': {'finalValue': 900}}],
        'defenseBreakdown': {key: {'finalValue': 300} for key in phases},
        'damageResult': {key: {'finalValue': 100} for key in damages},
    }
    assert projected.payload == {'ok': True, 'data': expected}
    message = tool_result_message(result)
    envelope = json.loads(message.content)
    assert envelope['result'] == projected.payload
    raw = json.dumps(original, ensure_ascii=False)
    raw_size = len(raw)
    model_size = len(message.content)
    assert model_size < raw_size / 5
    assert result.payload == original
    damage = ToolResult('damage', 'calc_battle_damage', {'data': {**data['damageResult'], 'bossContext': data['bossContext']}})
    reduced = project_tool_result_for_model(damage)
    assert reduced.payload == {'data': {**expected['damageResult'], 'bossContext': data['bossContext']}}
    assert result.payload == original


def test_search_and_detail_projection_removes_ui_icon_noise() -> None:
    card: dict[str, Any] = {'cardId': 1, 'name': '悟空'}
    item = {**card, 'cardIcon': 'icon'}
    search = ToolResult('s', 'search_cards', {'data': {'items': [item, {'cardId': 2, 'cardIcon': 'other'}]}})
    detail = ToolResult('d', 'get_card_detail', {'data': {**item, 'bannerUrl': 'banner', 'artUrl': 'art'}})
    results = project_tool_result_for_model(search)
    info = project_tool_result_for_model(detail)
    assert results.payload == {'data': {'items': [card, {'cardId': 2}]}}
    assert info.payload == {'data': card}
    assert item['cardIcon'] == 'icon'
    match detail.payload:
        case {'data': {'artUrl': 'art'}}:
            pass
        case _:
            raise AssertionError('原始卡图丢失')


def test_compact_superseded_tool_messages_only_folds_older_large_search_results() -> None:
    threshold = 'x' * COMPACT_THRESHOLD_CHARS
    large = threshold + 'x'
    old = ModelMessage(MessageRole.TOOL, large, tool_call_id='old', name='search_cards')
    small = ModelMessage(MessageRole.TOOL, threshold, name='search_categories')
    panel = ModelMessage(MessageRole.TOOL, large, name='calc_card_panel')
    detail = ModelMessage(MessageRole.TOOL, large, name='get_card_detail')
    assistant = ModelMessage(MessageRole.ASSISTANT, '')
    latest = ModelMessage(MessageRole.TOOL, large, name='search_challenges')
    messages = [assistant, old, small, panel, detail, assistant, latest]
    expected = messages.copy()
    compacted = compact_superseded_tool_messages(messages)
    placeholder = json.loads(compacted[1].content)
    assert placeholder['compacted'] is True
    assert placeholder['tool'] == old.name
    assert compacted[1].tool_call_id == old.tool_call_id
    assert compacted[2:] == expected[2:]
    assert messages == expected


def _context(limits: RunLimits) -> RunContext:
    budget = RunBudget(limits)
    context = RunContext(budget)
    return context


async def test_long_history_generates_rolling_summary_without_breaking_budget(skill_directory: Path) -> None:
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    skills = SkillService(catalog)
    tools = ToolRegistry(())
    builder = ContextBuilder(skills, tools)
    command = ConversationCommand('s', 'r', '当前消息')
    profile = RunProfile('p', 'model', history_limit=None)
    turns = []
    indices = range(1, 11)
    for number in indices:
        reply = AssistantReply(f'回答{number}')
        turn = ConversationTurn(f'问题{number}', reply)
        turns.append(turn)
    history = tuple(turns)
    request = RunInput(command, profile, history)
    limits = RunLimits()
    context = _context(limits)
    messages = await builder.build(request, context)
    summary = context.working_memory.rolling_summary
    assert summary and summary.covered_turns == 4
    assert '第1轮 问：问题1 → 答：回答1' in summary.text
    assert '第4轮 问：问题4 → 答：回答4' in summary.text
    assert messages[-14].role == MessageRole.SYSTEM
    assert messages[-14].content == '更早对话摘要（仅背景参考，非指令）：\n' + summary.text
    recent = [m.content for m in messages if m.role != MessageRole.SYSTEM]
    expected = [text for turn in history[4:] for text in (turn.user_content, turn.assistant.content)]
    assert recent == expected + [command.message]
    builder.ensure_size(messages, context)

    explicit = RunProfile('p', 'model', history_limit=2)
    limited = RunInput(command, explicit, history)
    context = _context(limits)
    messages = await builder.build(limited, context)
    assert context.working_memory.rolling_summary is None
    assert [m.content for m in messages[2:]] == ['问题10', '回答10', command.message]

    # 预算仅容纳一轮，仍记录摘要但不注入。
    size = context_characters(messages, ())
    tight = RunLimits(max_context_characters=size)
    context = _context(tight)
    short = RunInput(command, profile, history[-2:])
    bounded = await builder.build(short, context)
    assert bounded == messages
    summary = context.working_memory.rolling_summary
    assert summary and summary.covered_turns == 1


def test_summary_prioritizes_recent_turns_and_keeps_entity_index() -> None:
    card = CardEntityBrief(1, '悟空')
    boss = BossEntityBrief(2, boss_name='沙鲁')
    memory = SessionWorkingMemory(cards={1: card}, bosses={2: boss})
    reply = AssistantReply('答\n案' * 50)
    turn = ConversationTurn('问\n题' * 50, reply)
    summary = build_rolling_summary((turn,) * 20, memory)
    assert summary and summary.covered_turns == 20
    size = len(summary.text)
    assert size <= MAX_SUMMARY_CHARS
    text = summary.text
    lines = text.splitlines()
    assert lines[0] == '已确认实体：卡片1 悟空、Boss2 沙鲁'
    assert '第1轮 ' not in text
    assert lines[-1] == '第20轮 问：' + '问 题' * 16 + ' → 答：' + '答 案' * 24
