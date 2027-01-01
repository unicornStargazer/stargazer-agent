"""用明确标记的模型替身检查真实请求内容，不用替身表现推断领域准确率。"""
import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import asdict
from pathlib import Path
from typing import cast
from unittest.mock import create_autospec

import pytest

from dokkan_agent.application.runtime.context_builder import ContextBuilder
from dokkan_agent.application.runtime.models import (
    CalculationResultReady,
    ExplicitSkillError,
    ModelProtocolError,
    RunFinished,
    RunInput,
    RunProfile,
    ToolExecutionFinished,
)
from dokkan_agent.application.runtime.runner import (
    AgentRunner,
    _calculation_result_event,
    _collect_card_icons,
    _extract_clarification,
)
from dokkan_agent.application.skill.service import SkillService
from dokkan_agent.application.tool.registry import ToolRegistry
from dokkan_agent.bootstrap.runtime import create_agent_runner
from dokkan_agent.domain.agent.budget import BudgetExceeded, RunLimits
from dokkan_agent.domain.agent.models import (
    ContentDelta,
    MessageRole,
    ModelCompleted,
    ModelEvent,
    ModelRequest,
    ReasoningDelta,
    TokenUsage,
    ToolCallReady,
    UsageReported,
)
from dokkan_agent.domain.conversation.models import (
    AssistantReply,
    ConversationCommand,
    ConversationTurn,
)
from dokkan_agent.domain.memory.models import BOSS_TTL_TURNS, SessionWorkingMemory
from dokkan_agent.domain.tool.models import JsonValue, ToolCall, ToolResult
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient, DokkanWebError
from dokkan_agent.infrastructure.skill.filesystem_catalog import FilesystemSkillCatalog
from dokkan_agent.infrastructure.tool.echo_tool import create_echo_tool
from dokkan_agent.infrastructure.tool.skill_tools import create_skill_tools


class ScriptedModel:
    """只回放测试脚本，不执行真实推理；记录实际模型输入供披露断言。"""

    def __init__(self, responses: list[list[ModelEvent]]) -> None:
        self.responses = responses
        self.requests: list[ModelRequest] = []
        self.closed_calls = 0

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        index = len(self.requests)
        requests = self.requests
        requests.append(request)
        try:
            for event in self.responses[index]:
                yield event
        finally:
            self.closed_calls += 1


def run_input(message: str='请分析材料', *, model: str='test-model') -> RunInput:
    conversation_command = ConversationCommand('same-session', 'request-1', message)
    run_profile = RunProfile('test-profile', model)
    input_value = RunInput(conversation_command, run_profile)
    return input_value


def activation(call_id: str='activate-1') -> list[ModelEvent]:
    tool_call = ToolCall(call_id, 'activate_skill', '{"name":"analysis-test"}')
    tool_call_ready = ToolCallReady(tool_call)
    model_completed = ModelCompleted('tool_calls')
    return [tool_call_ready, model_completed]


async def test_progressive_disclosure_closed_loop_preserves_visible_text_and_usage(skill_directory: Path) -> None:
    content_delta = ContentDelta('先检查材料。')
    reasoning_delta = ReasoningDelta('公开说明1')
    token_usage = TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2)
    usage_reported = UsageReported(token_usage)
    token_usage_2 = TokenUsage(input_tokens=3, output_tokens=2, reasoning_tokens=1, total_tokens=5)
    usage_reported_2 = UsageReported(token_usage_2)
    activation_2 = activation()
    tool_call = ToolCall('read-1', 'read_skill_resource', '{"name":"analysis-test","relative_path":"references/selected.md"}')
    tool_call_ready = ToolCallReady(tool_call)
    token_usage_3 = TokenUsage(input_tokens=4, output_tokens=3, reasoning_tokens=1, total_tokens=7)
    usage_reported_3 = UsageReported(token_usage_3)
    model_completed = ModelCompleted('tool_calls')
    reasoning_delta_2 = ReasoningDelta('公开说明2')
    content_delta_2 = ContentDelta('根据材料得出结论。')
    token_usage_4 = TokenUsage(input_tokens=5, output_tokens=4, reasoning_tokens=2, total_tokens=9)
    usage_reported_4 = UsageReported(token_usage_4)
    token_usage_5 = TokenUsage()
    usage_reported_5 = UsageReported(token_usage_5)
    model_completed_2 = ModelCompleted('stop')
    responses: list[list[ModelEvent]] = [
        [content_delta, reasoning_delta, usage_reported, usage_reported_2, *activation_2],
        [tool_call_ready, usage_reported_3, model_completed],
        [reasoning_delta_2, content_delta_2, usage_reported_4, usage_reported_5, model_completed_2],
    ]
    model = ScriptedModel(responses)
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    runner = create_agent_runner(model, catalog)
    input_value = run_input()
    stream = runner.stream(input_value)
    events = [event async for event in stream]
    matches_type = isinstance(events[-1], RunFinished)
    assert matches_type
    finished = cast(RunFinished, events[-1])
    result = finished.result
    assert result.reply.content == '先检查材料。根据材料得出结论。'
    assert result.reply.reasoning == '公开说明1公开说明2'
    token_usage_6 = TokenUsage(input_tokens=12, output_tokens=9, reasoning_tokens=4, total_tokens=21)
    assert result.reply.usage == token_usage_6
    assert result.model_calls == 3 and result.tool_executions == 2
    snapshots = []
    for request in model.requests:
        request_data = asdict(request)
        snapshot = repr(request_data)
        snapshots.append(snapshot)
    first, second, third = snapshots
    assert 'analysis-test' in first and 'mechanics-test' in first
    assert 'ANALYSIS_BODY' not in first and 'SELECTED_RESOURCE' not in first
    assert 'ANALYSIS_BODY' in second and 'SELECTED_RESOURCE' not in second
    assert 'SELECTED_RESOURCE' in third and 'UNUSED_RESOURCE' not in third
    all_result = all('MECHANICS_BODY' not in snapshot for snapshot in (first, second, third))
    assert all_result
    tool_messages = [message for message in model.requests[-1].messages if message.role == MessageRole.TOOL]
    assert [message.tool_call_id for message in tool_messages] == ['activate-1', 'read-1']
    assert model.closed_calls == 3


async def test_explicit_skill_activation_precedes_first_call_and_deduplicates(skill_directory: Path) -> None:
    content_delta = ContentDelta('已分析')
    model_completed = ModelCompleted('stop')
    model = ScriptedModel([[content_delta, model_completed]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    generated_runner = create_agent_runner(model, catalog)
    input_value = run_input('请使用 $analysis-test 再次指定 $analysis-test')
    result = await generated_runner.run(input_value)
    assert result.activated_skills == ('analysis-test',)
    assert result.tool_executions == 1
    asdict_2 = asdict(model.requests[0])
    snapshot = repr(asdict_2)
    count = snapshot.count('ANALYSIS_BODY')
    assert count == 1
    asdict_3 = asdict(model.requests[0])
    snapshot_2 = repr(asdict_3)
    assert 'SELECTED_RESOURCE' not in snapshot_2


async def test_unknown_explicit_skill_fails_before_model_call(skill_directory: Path) -> None:
    model = ScriptedModel([])
    expected_error = pytest.raises(ExplicitSkillError, match='不在可用目录')
    with expected_error:
        catalog = FilesystemSkillCatalog.discover(skill_directory)
        generated_runner = create_agent_runner(model, catalog)
        input_value = run_input('使用 $unknown-skill')
        await generated_runner.run(input_value)
    assert model.requests == []


async def test_explicit_activation_obeys_same_disclosure_budget(skill_directory: Path) -> None:
    model = ScriptedModel([])
    expected_error = pytest.raises(BudgetExceeded, match='披露')
    with expected_error:
        catalog = FilesystemSkillCatalog.discover(skill_directory)
        generated_runner = create_agent_runner(model, catalog)
        input_value = run_input('$analysis-test')
        run_limits = RunLimits(max_disclosure_characters=1)
        await generated_runner.run(input_value, run_limits)
    assert model.requests == []


async def test_next_message_and_model_switch_do_not_retain_skill_bodies(skill_directory: Path) -> None:
    content_delta = ContentDelta('旧轮回答')
    model_completed = ModelCompleted('stop')
    content_delta_2 = ContentDelta('新轮回答')
    model_completed_2 = ModelCompleted('stop')
    model = ScriptedModel([[content_delta, model_completed], [content_delta_2, model_completed_2]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    runner = create_agent_runner(model, catalog)
    first_input = run_input('$analysis-test 帮我分析', model='model-a')
    first = await runner.run(first_input)
    conversation_command = ConversationCommand('same-session', 'request-2', '换个话题')
    run_profile = RunProfile('other', 'model-b')
    conversation_turn = ConversationTurn(first_input.command.message, first.reply)
    second_input = RunInput(conversation_command, run_profile, (conversation_turn,))
    second = await runner.run(second_input)
    asdict_2 = asdict(model.requests[1])
    snapshot = repr(asdict_2)
    assert model.requests[1].model == 'model-b'
    assert '旧轮回答' in snapshot and 'analysis-test' in snapshot
    assert 'ANALYSIS_BODY' not in snapshot
    assert second.activated_skills == ()


@pytest.mark.parametrize('limit,expected', [(1, []), (3, ['user-3']), (4, ['user-2', 'user-3'])])
async def test_history_limit_is_message_count_and_preserves_full_turns(skill_directory: Path, limit: int, expected: list[str]) -> None:
    content_delta = ContentDelta('回答')
    model_completed = ModelCompleted('stop')
    model = ScriptedModel([[content_delta, model_completed]])
    turns = []
    indices = range(1, 4)
    for index in indices:
        reply = AssistantReply(f'assistant-{index}')
        turn = ConversationTurn(f'user-{index}', reply)
        turns.append(turn)
    history = tuple(turns)
    conversation_command = ConversationCommand('s', 'r', '当前消息')
    run_profile = RunProfile('p', 'model', history_limit=limit)
    request = RunInput(conversation_command, run_profile, history)
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    generated_runner = create_agent_runner(model, catalog)
    await generated_runner.run(request)
    users = [message.content for message in model.requests[0].messages if message.role == MessageRole.USER]
    assert users == expected + ['当前消息']


async def test_unknown_tool_error_allows_model_to_correct_it(skill_directory: Path) -> None:
    tool_call = ToolCall('a', 'unregistered', '{}')
    tool_call_ready = ToolCallReady(tool_call)
    model_completed = ModelCompleted('tool_calls')
    content_delta = ContentDelta('当前没有该查询能力，请提供材料。')
    model_completed_2 = ModelCompleted('stop')
    model = ScriptedModel([[tool_call_ready, model_completed], [content_delta, model_completed_2]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    generated_runner = create_agent_runner(model, catalog)
    input_value = run_input()
    result = await generated_runner.run(input_value)
    assert 'UNKNOWN_TOOL' in model.requests[1].messages[-1].content
    assert result.tool_executions == 1


@pytest.mark.parametrize('responses', [[[ToolCallReady(ToolCall('a', 'echo_text', '{"text":"x"}'))]], [[*activation(), ContentDelta('unexpected-after-completion')]], [[ContentDelta('截断'), ModelCompleted('length')]], [[*activation()], [*activation()]]])
async def test_incomplete_or_repeated_model_protocol_is_rejected(skill_directory: Path, responses: list[list[ModelEvent]]) -> None:
    model = ScriptedModel(responses)
    expected_error = pytest.raises(ModelProtocolError)
    with expected_error:
        catalog = FilesystemSkillCatalog.discover(skill_directory)
        generated_runner = create_agent_runner(model, catalog)
        input_value = run_input()
        await generated_runner.run(input_value)


async def test_infinite_tool_requests_stop_at_model_budget(skill_directory: Path) -> None:
    activation_2 = activation('a')
    activation_3 = activation('b')
    activation_4 = activation('c')
    model = ScriptedModel([activation_2, activation_3, activation_4])
    expected_error = pytest.raises(BudgetExceeded, match='模型调用次数')
    with expected_error:
        catalog = FilesystemSkillCatalog.discover(skill_directory)
        generated_runner = create_agent_runner(model, catalog)
        input_value = run_input()
        run_limits = RunLimits(max_model_calls=2)
        await generated_runner.run(input_value, run_limits)
    item_count = len(model.requests)
    assert item_count == 2


async def test_context_budget_fails_before_model_call(skill_directory: Path) -> None:
    model = ScriptedModel([])
    expected_error = pytest.raises(BudgetExceeded, match='上下文')
    with expected_error:
        catalog = FilesystemSkillCatalog.discover(skill_directory)
        generated_runner = create_agent_runner(model, catalog)
        input_value = run_input()
        run_limits = RunLimits(max_context_characters=20)
        await generated_runner.run(input_value, run_limits)
    assert model.requests == []


async def test_missing_usage_is_unknown_instead_of_incomplete_sum(skill_directory: Path) -> None:
    token_usage = TokenUsage(input_tokens=5, total_tokens=8)
    usage_reported = UsageReported(token_usage)
    activation_2 = activation()
    content_delta = ContentDelta('回答')
    model_completed = ModelCompleted('stop')
    model = ScriptedModel([[usage_reported, *activation_2], [content_delta, model_completed]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    generated_runner = create_agent_runner(model, catalog)
    input_value = run_input()
    result = await generated_runner.run(input_value)
    token_usage_2 = TokenUsage()
    assert result.reply.usage == token_usage_2


async def test_closing_consumer_closes_model_stream(skill_directory: Path) -> None:
    content_delta = ContentDelta('partial')
    content_delta_2 = ContentDelta('never-read')
    model_completed = ModelCompleted('stop')
    model = ScriptedModel([[content_delta, content_delta_2, model_completed]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    runner = create_agent_runner(model, catalog)
    input_value = run_input()
    stream = runner.stream(input_value)
    aclosing_2 = aclosing(stream)
    async with aclosing_2 as stream_2:
        anext_result = await anext(stream_2)
        content_delta_3 = ContentDelta('partial')
        assert anext_result == content_delta_3
    assert model.closed_calls == 1


async def test_cancellation_propagates_and_closes_upstream(skill_directory: Path) -> None:
    started = asyncio.Event()
    closed = asyncio.Event()

    class WaitingModel:

        async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
            try:
                started.set()
                event = asyncio.Event()
                await event.wait()
                content_delta = ContentDelta('unreachable')
                yield content_delta
            finally:
                closed.set()
    waiting_model = WaitingModel()
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    runner = create_agent_runner(waiting_model, catalog)
    input_value = run_input()
    run = runner.run(input_value)
    task = asyncio.create_task(run)
    wait = started.wait()
    await asyncio.wait_for(wait, timeout=2)
    task.cancel()
    expected_error = pytest.raises(asyncio.CancelledError)
    with expected_error:
        await task
    is_set = closed.is_set()
    assert is_set


async def test_echo_sample_runs_through_same_tool_loop(skill_directory: Path) -> None:
    tool_call = ToolCall('echo', 'echo_text', '{"text":"用户材料"}')
    tool_call_ready = ToolCallReady(tool_call)
    model_completed = ModelCompleted('tool_calls')
    content_delta = ContentDelta('处理成功')
    model_completed_2 = ModelCompleted('stop')
    model = ScriptedModel([[tool_call_ready, model_completed], [content_delta, model_completed_2]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    skills = SkillService(catalog)
    skill_tools = create_skill_tools(skills)
    echo_tool = create_echo_tool()
    tools = ToolRegistry((*skill_tools, echo_tool))
    context_builder = ContextBuilder(skills, tools)
    runner = AgentRunner(model, tools, context_builder)
    input_value = run_input()
    result = await runner.run(input_value)
    assert result.reply.content == '处理成功'
    assert '用户材料' in model.requests[1].messages[-1].content


async def test_multiple_tools_run_in_order_after_complete_call(skill_directory: Path) -> None:
    tool_call = ToolCall('a', 'activate_skill', '{"name":"analysis-test"}')
    tool_call_ready = ToolCallReady(tool_call)
    tool_call_2 = ToolCall('b', 'read_skill_resource', '{"name":"analysis-test","relative_path":"references/selected.md"}')
    tool_call_ready_2 = ToolCallReady(tool_call_2)
    model_completed = ModelCompleted('tool_calls')
    content_delta = ContentDelta('完整分析')
    model_completed_2 = ModelCompleted('stop')
    responses: list[list[ModelEvent]] = [[tool_call_ready, tool_call_ready_2, model_completed], [content_delta, model_completed_2]]
    model = ScriptedModel(responses)
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    generated_runner = create_agent_runner(model, catalog)
    input_value = run_input()
    result = await generated_runner.run(input_value)
    assert result.tool_executions == 2
    messages = model.requests[1].messages[-2:]
    assert [message.tool_call_id for message in messages] == ['a', 'b']
    assert '"success":true' in messages[0].content
    assert 'SELECTED_RESOURCE' in messages[1].content


@pytest.mark.parametrize('message', ['价格是 $100', '$analysis-test/../../config.json'])
async def test_currency_and_path_expressions_are_not_partial_skill_names(skill_directory: Path, message: str) -> None:
    content_delta = ContentDelta('正常回答')
    model_completed = ModelCompleted('stop')
    model = ScriptedModel([[content_delta, model_completed]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    generated_runner = create_agent_runner(model, catalog)
    input_value = run_input(message)
    result = await generated_runner.run(input_value)
    assert result.activated_skills == ()


async def test_model_output_character_budget_terminates_run(skill_directory: Path) -> None:
    content_delta = ContentDelta('x' * 128001)
    model_completed = ModelCompleted('stop')
    model = ScriptedModel([[content_delta, model_completed]])
    expected_error = pytest.raises(BudgetExceeded, match='输出字符')
    with expected_error:
        catalog = FilesystemSkillCatalog.discover(skill_directory)
        generated_runner = create_agent_runner(model, catalog)
        input_value = run_input()
        await generated_runner.run(input_value)


async def test_excessive_tool_batch_terminates_before_execution(skill_directory: Path) -> None:
    tool_call = ToolCall('a', 'activate_skill', '{"name":"analysis-test"}')
    tool_call_ready = ToolCallReady(tool_call)
    tool_call_2 = ToolCall('b', 'activate_skill', '{"name":"mechanics-test"}')
    tool_call_ready_2 = ToolCallReady(tool_call_2)
    model_completed = ModelCompleted('tool_calls')
    model = ScriptedModel([[tool_call_ready, tool_call_ready_2, model_completed]])
    expected_error = pytest.raises(BudgetExceeded, match='剩余预算')
    with expected_error:
        catalog = FilesystemSkillCatalog.discover(skill_directory)
        generated_runner = create_agent_runner(model, catalog)
        input_value = run_input()
        run_limits = RunLimits(max_tool_executions=1)
        await generated_runner.run(input_value, run_limits)
    assert model.closed_calls == 1


async def test_panel_tool_emits_frontend_calculation_result_event(skill_directory: Path) -> None:
    client = create_autospec(DokkanWebClient, instance=True)
    panel = {
        'attackResult': {'finalValue': 345678},
        'defenseBreakdown': {'preAction': {'finalValue': 456789}},
        'turnSummary': {'attacks': 2}, 'resolvedCard': {'cardId': 42},
    }
    snapshot = {'slot1Verdict': '危险', 'slot23Verdict': '可接', 'benchmarkVerdicts': [{'damage': 700000}], 'antiSuperCountermeasures': ['闪避']}
    translated = {'cardId': 42, 'leaderAtkPct': 200.0, 'friendLeaderAtkPct': 220, 'startOfTurnDefPcts': [150]}
    semantic = {'cardId': 42, 'stateKey': 'seza', 'leaderAtkPct': 200, 'saBoostNodes': 15}
    damage = {'taken': 700000}
    post = client.post
    post.return_value = {'panelResult': panel, 'combatSnapshot': snapshot, 'damageResult': damage, 'translatedPanelRequest': translated, 'semanticRequest': semantic}
    panel_call = ToolCall('panel-1', 'calc_card_panel', '{"patch_previous":true,"leader_atk_pct":200}')
    call_event = ToolCallReady(panel_call)
    first_complete = ModelCompleted('tool_calls')
    final_content = ContentDelta('面板卡片已生成。')
    second_complete = ModelCompleted('stop')
    model = ScriptedModel([[call_event, first_complete], [final_content, second_complete]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    runner = create_agent_runner(model, catalog, client)
    base = run_input('只改队长')
    previous: dict[str, JsonValue] = {'cardId': 42, 'stateKey': 'seza'}
    request = RunInput(base.command, base.profile, last_calc_state=previous)
    stream = runner.stream(request)
    cards: list[CalculationResultReady] = []
    finished: list[RunFinished] = []
    async for event in stream:
        match event:
            case CalculationResultReady():
                cards.append(event)
            case RunFinished():
                finished.append(event)
    card, = cards
    final, = finished
    assert card.calculation_type == 'panel'
    assert card.data == {**panel, 'combatSnapshot': snapshot, 'damageResult': damage, 'displayFocus': 'both'}
    assert card.parameters == translated
    assert final.result.updated_calc_state == semantic
    assert previous == {'cardId': 42, 'stateKey': 'seza'}
    messages = [message.content for message in model.requests[1].messages if message.role == MessageRole.TOOL]
    tool_message, = messages
    envelope = json.loads(tool_message)
    assert envelope['result']['data']['combatSnapshot'] == snapshot


async def test_damage_tool_emits_frontend_calculation_result_event(skill_directory: Path) -> None:
    client = create_autospec(DokkanWebClient, instance=True)
    post = client.post
    post.return_value = {'takenResult': {'damage': 50000}}
    call = ToolCall('damage-1', 'calc_battle_damage', '{"player_defense_panel":100000,"enemy_attack_panel":150000}')
    call_event = ToolCallReady(call)
    first_complete = ModelCompleted('tool_calls')
    content = ContentDelta('承伤为 50000。')
    stop = ModelCompleted('stop')
    model = ScriptedModel([[call_event, first_complete], [content, stop]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    runner = create_agent_runner(model, catalog, client)
    request = run_input('计算承伤')
    stream = runner.stream(request)
    cards: list[CalculationResultReady] = []
    async for event in stream:
        match event:
            case CalculationResultReady():
                cards.append(event)
    card, = cards
    assert card.calculation_type == 'damage'
    assert card.data['takenResult'] == {'damage': 50000}
    assert card.data['displayFocus'] == 'taken'
    assert post.await_args is not None and card.parameters == post.await_args.args[1]


async def test_unchanged_calc_state_is_deep_copied_and_summary_is_limited() -> None:
    text = ContentDelta('继续')
    stop = ModelCompleted('stop')
    model = ScriptedModel([[text, stop]])
    catalog = FilesystemSkillCatalog(())
    runner = create_agent_runner(model, catalog)
    base = run_input()
    previous: dict[str, JsonValue] = {
        'cardId': 42, 'stateKey': 'base', 'potentialPercent': 55, 'saBoostNodes': 6, 'linkPreset': 'FULL',
        'activeLinkIds': [4], 'turnPhaseKey': 'early', 'enabledEffectIds': ['guard'], 'effectStacks': {'hit': 3},
        'saStackCount': 2, 'extra': 'not-for-summary',
    }
    request = RunInput(base.command, base.profile, last_calc_state=previous)
    result = await runner.run(request)
    state = result.updated_calc_state
    assert state is not None and state == previous and state is not previous
    assert state['effectStacks'] is not previous['effectStacks']
    summaries = [message.content for message in model.requests[0].messages if message.role == MessageRole.SYSTEM and 'patch_previous=True' in message.content]
    summary, = summaries
    for key in previous:
        if key != 'extra':
            assert key in summary
    assert 'not-for-summary' not in summary


async def test_clarification_memory_survives_interrupt_and_clears_on_answer() -> None:
    client = create_autospec(DokkanWebClient, instance=True)
    arguments = '{"title":"选层数","question":"几层？","options":[{"label":"两层","reply_text":"两层"}]}'
    call = ToolCall('ask', 'ask_user_clarification', arguments)
    ready = ToolCallReady(call)
    interrupted = ModelCompleted('tool_calls')
    answer = ContentDelta('已确认')
    stop = ModelCompleted('stop')
    model = ScriptedModel([[ready, interrupted], [answer, stop]])
    catalog = FilesystemSkillCatalog(())
    runner = create_agent_runner(model, catalog, client)
    base = run_input('计算')
    request = RunInput(base.command, base.profile, last_calc_state={'cardId': 42})
    result = await runner.run(request)
    memory = result.updated_working_memory
    assert memory is not None
    pending = memory.pending_clarification
    assert pending is not None
    assert pending.card_id == 42 and pending.created_turn == 1 and pending.question == '几层？'
    command = ConversationCommand('same-session', 'request-2', '两层')
    follow_up = RunInput(command, base.profile, working_memory=memory)
    finished = await runner.run(follow_up)
    updated = finished.updated_working_memory
    assert updated is not None
    assert updated.turn_index == 2 and updated.pending_clarification is None
    assert memory.turn_index == 1 and memory.pending_clarification == pending


PRELOAD_CASES = [
    ('calc', 'dokkan-stat-calc'), ('team', 'dokkan-team-builder'),
    ('boss', 'dokkan-boss-tactics'), ('advice', 'dokkan-pull-advice'),
]


@pytest.mark.parametrize(('mode', 'skill'), PRELOAD_CASES)
async def test_first_request_preloads_once_and_limits_memory(mode: str, skill: str) -> None:
    client = create_autospec(DokkanWebClient, instance=True)
    arguments = json.dumps({'name': skill})
    call = ToolCall('repeat', 'activate_skill', arguments)
    ready = ToolCallReady(call)
    first = ModelCompleted('tool_calls')
    answer = ContentDelta('完成')
    stop = ModelCompleted('stop')
    model = ScriptedModel([[ready, first], [answer, stop]])
    here = Path(__file__)
    catalog = FilesystemSkillCatalog.discover(here.parents[2] / 'skills')
    runner = create_agent_runner(model, catalog, client)
    memory = SessionWorkingMemory(last_intent='boss_check')
    memory.record_card_calc(42, {'cardId': 42, 'stateKey': 'cached-state'})
    memory.record_active_boss({'bossMapId': 77777}, '旧目标')
    if mode == 'boss':
        memory.turn_index += BOSS_TTL_TURNS
    prompt = '只看面板' if mode == 'calc' else '请帮忙'
    command = ConversationCommand('session', 'request', prompt, mode=mode)
    profile = RunProfile('test', 'test-model')
    request = RunInput(command, profile, working_memory=memory)
    limits = RunLimits(max_activated_skills=1)
    result = await runner.run(request, limits)
    assert result.activated_skills == (skill,)
    initial = model.requests[0]
    activations = [m.content for m in initial.messages if m.role == MessageRole.TOOL]
    activation_body, = activations
    assert skill in activation_body and 'instructions' in activation_body
    contents = ''.join(m.content for m in initial.messages)
    assert '旧目标' not in contents and '77777' not in contents
    if mode == 'calc':
        assert 'cached-state' in contents
        for sent in model.requests:
            names = {tool.name for tool in sent.tools}
            assert 'calc_card_panel' in names
            assert not names & {'search_challenges', 'get_boss_detail', 'calc_battle_damage'}
    else:
        assert 'cached-state' not in contents


async def test_service_error_event(skill_directory: Path) -> None:
    client = create_autospec(DokkanWebClient, instance=True)
    post = client.post
    failure = DokkanWebError('DB_SERVICE_ERROR', '数据库查询异常')
    post.side_effect = failure
    call = ToolCall('search-1', 'search_cards', '{"keyword":"悟空"}')
    ready = ToolCallReady(call)
    first = ModelCompleted('tool_calls')
    reply = ContentDelta('数据库查询异常，请稍后重试。')
    stop = ModelCompleted('stop')
    model = ScriptedModel([[ready, first], [reply, stop]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    runner = create_agent_runner(model, catalog, client)
    request = run_input('查询悟空')
    stream = runner.stream(request)
    events: list[ToolExecutionFinished] = []
    async for event in stream:
        match event:
            case ToolExecutionFinished():
                events.append(event)
    finished, = events
    assert finished.success is False
    assert finished.error_code == 'DB_SERVICE_ERROR'


def test_boss_thumbnail_reaches_calculation_and_choices() -> None:
    from dokkan_agent.infrastructure.dokkan.mappers import summarize_challenge_map

    url = 'https://example.org/boss'
    enemy = {'name': '弗利萨', 'thumbnail': url}
    model = {'mapId': 42, 'battles': [{'rounds': [{'enemies': [enemy]}]}]}
    summary = summarize_challenge_map(model)
    icons = {'123': 'hero'}
    payload = {'data': summary}
    _collect_card_icons('get_boss_detail', payload, icons)
    assert icons['boss_map:42'] == url
    call = ToolCall('1', 'calc_card_panel', '{}')
    data: dict[str, JsonValue] = {'attackResult': {}, 'bossContext': {'bossName': '弗利萨'}}
    result = ToolResult('1', call.name, {'ok': True, 'parameters': {'cardId': 123}, 'data': data})
    event = _calculation_result_event(call, result, icons)
    assert event is not None
    assert event.data['bossIcon'] == url and event.data['cardIcon'] == 'hero'
    assert event.data['bossContext'] == {'bossName': '弗利萨', 'bossIcon': url}
    choices = {'title': '选择', 'question': '阶段', 'options': [{'label': '阶段一 弗利萨', 'reply_text': '甲'}]}
    question = _extract_clarification(choices, icons)
    assert question is not None and question.options[0].card_icon == url


async def test_failed_card_detail_locks_new_subject_before_validation() -> None:
    client = create_autospec(DokkanWebClient, instance=True)
    post = client.post
    post.return_value = {
        'panelResult': {'attackResult': {'finalValue': 100}}, 'combatSnapshot': {},
        'translatedPanelRequest': {'cardId': 1034201}, 'semanticRequest': {'cardId': 1034201},
    }
    panel = ToolCall('a', 'calc_card_panel', '{"card_id":1034201}')
    detail = ToolCall('b', 'get_card_detail', '{"card_id":"1034901","api_key":"private-token"}')
    # 先返回本轮候选，让详情失败来自参数校验，而非跨卡预检。
    search = ToolCall('s', 'search_cards', '{"query":"力巴"}')
    searched = ToolCallReady(search)
    post.side_effect = [post.return_value, {'items': [{'cardId': 1034901}]}]
    first = ToolCallReady(panel)
    second = ToolCallReady(detail)
    end = ModelCompleted('tool_calls')
    answer = ContentDelta('完成')
    stop = ModelCompleted('stop')
    model = ScriptedModel([[first, end], [answer, stop], [searched, second, end], [answer, stop], [answer, stop]])
    here = Path(__file__)
    catalog = FilesystemSkillCatalog.discover(here.parents[2] / 'skills')
    runner = create_agent_runner(model, catalog, client)
    base = run_input('首算')
    result = await runner.run(base)
    memory = result.updated_working_memory
    assert memory and 1034201 in memory.card_calc_states
    switch = ConversationCommand('same-session', 'r2', '选第二张', mode='calc')
    request = RunInput(switch, base.profile, last_calc_state=result.updated_calc_state, working_memory=memory)
    switched = await runner.run(request)
    trace = switched.turn_trace
    assert trace and trace.steps[0].ok and trace.steps[1].error_code == 'INVALID_ARGUMENTS'
    assert trace.steps[1].card_id == trace.subject_card_id == 1034901
    diagnostic = str(trace)
    assert 'private-token' not in diagnostic and 'api_key' not in diagnostic
    memory = switched.updated_working_memory
    assert memory and memory.active_thread and memory.active_thread.subject_card_id == 1034901
    retry = ConversationCommand('same-session', 'r3', '再查一下')
    request = RunInput(retry, base.profile, last_calc_state=result.updated_calc_state, working_memory=memory)
    transcript = switched.turn_transcript
    assert transcript and transcript.calls[-1].call_id == 'b'
    assert transcript.calls[-1].error_code == 'INVALID_ARGUMENTS'
    retried = await runner.run(request)
    assert retried.activated_skills == ('dokkan-stat-calc',)
    assert retried.model_calls == 1
    updated = retried.updated_working_memory
    assert updated and updated.active_thread and updated.active_thread.subject_card_id == 1034901
    for sent in model.requests[3:]:
        contents = ''.join(message.content for message in sent.messages if message.role == MessageRole.SYSTEM)
        assert '"subjectCardId":1034901' in contents
        assert '1034201' not in contents and 'otherCardIds' not in contents and '"cardCalc"' not in contents


async def test_pure_panel_clears_confirmed_enemy_and_legacy_damage() -> None:
    client = create_autospec(DokkanWebClient, instance=True)
    answer = ContentDelta('面板')
    stop = ModelCompleted('stop')
    model = ScriptedModel([[answer, stop]])
    catalog = FilesystemSkillCatalog(())
    runner = create_agent_runner(model, catalog, client)
    memory = SessionWorkingMemory()
    memory.bind_subject_card(42)
    memory.record_active_boss({'bossMapId': 123}, '旧目标')
    assert memory.active_thread
    memory.active_thread.confirmed_patch = {'card_id': 42, 'boss_map_id': 123, 'enemy_prop_type': '极体'}
    base = run_input('排除 Boss')
    request = RunInput(base.command, base.profile, last_calc_state={'cardId': 42, 'damageCheck': {'bossMapId': 123}}, working_memory=memory)
    result = await runner.run(request)
    updated = result.updated_working_memory
    assert updated and updated.active_thread and updated.active_boss is None
    assert updated.active_thread.target_enemy is None and updated.active_thread.confirmed_patch == {'card_id': 42}
    assert result.updated_calc_state == {'cardId': 42}
    sent, = model.requests
    names = {tool.name for tool in sent.tools}
    assert 'calc_battle_damage' not in names and '纯面板' in sent.messages[-2].content


async def test_stress_emits_full_panel_and_projects_tiers(skill_directory: Path) -> None:
    client = create_autospec(DokkanWebClient, instance=True)
    post = client.post
    semantic = {'cardId': 42, 'damageCheck': {'bossMapId': 7, 'mode': 'TAKEN'}}
    panel = {'attackResult': {'finalValue': 123, 'steps': ['细节']}}
    baseline = {'semanticRequest': semantic, 'translatedPanelRequest': {'cardId': 42}, 'panelResult': panel, 'combatSnapshot': {}}
    tiers = [{'name': '单维斯', 'steps': ['保留']}]
    post.return_value = {'baseline': baseline, 'tiers': tiers, 'countermeasures': ['闪避'], 'supportsDefStacking': False, 'stressSummary': '可接'}
    call = ToolCall('stress', 'stress_test_card', '{"card_id":42,"boss_map_id":7}')
    ready = ToolCallReady(call)
    first = ModelCompleted('tool_calls')
    content = ContentDelta('可以吃住。')
    stop = ModelCompleted('stop')
    model = ScriptedModel([[ready, first], [content, stop]])
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    runner = create_agent_runner(model, catalog, client)
    request = run_input('怎么吃住红区古拉必杀')
    stream = runner.stream(request)
    cards: list[CalculationResultReady] = []
    async for event in stream:
        match event:
            case CalculationResultReady():
                cards.append(event)
    card, = cards
    assert card.calculation_type == 'panel' and card.parameters == {'cardId': 42}
    assert card.data['attackResult'] == panel['attackResult'] and card.data['displayFocus'] == 'taken'
    message, = [item.content for item in model.requests[1].messages if item.role == MessageRole.TOOL]
    envelope = json.loads(message)
    result = envelope['result']
    data = result['data']
    assert 'parameters' not in result and 'steps' not in data['attackResult']
    assert data['stressTiers'] == tiers and data['countermeasures'] == ['闪避'] and data['stressSummary'] == '可接'
    post.assert_awaited_once_with('/agent/calc/stress-evaluate', {'baseRequest': semantic, 'focusMode': 'SURVIVAL', 'stackCountHint': None})
