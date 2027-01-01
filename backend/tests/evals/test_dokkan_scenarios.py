"""离线回放线上事故，仅替换模型、Dokkan HTTP 和 QQ 发送端。"""
import json
import time
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from dokkan_agent.application.conversation.profiles import ProfileCatalog
from dokkan_agent.application.conversation.service import ChatResult, ConversationService
from dokkan_agent.application.runtime.models import RunProfile
from dokkan_agent.bootstrap.runtime import create_agent_runner
from dokkan_agent.bootstrap.settings import QqSettings
from dokkan_agent.domain.agent.budget import RunLimits
from dokkan_agent.domain.agent.models import (
    ContentDelta,
    ModelCompleted,
    ModelEvent,
    ModelRequest,
    ToolCallReady,
)
from dokkan_agent.domain.conversation.models import ConversationCommand
from dokkan_agent.domain.memory.models import SessionWorkingMemory, TurnTraceRecord
from dokkan_agent.domain.tool.models import ToolCall
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient
from dokkan_agent.infrastructure.memory.migration import migrate_database
from dokkan_agent.infrastructure.memory.sqlite_repository import SqliteConversationRepository
from dokkan_agent.infrastructure.qq.onebot_client import OneBotClient
from dokkan_agent.infrastructure.skill.filesystem_catalog import FilesystemSkillCatalog
from dokkan_agent.interfaces.qq.bridge import IncomingQqMessage, QqBridge

# 事故中先后出现的旧卡、新卡及群会话。
OLD = 1034201
NEW = 1034901
SESSION = 'qq_group_88'
CARD = {'cardId': NEW, 'cardName': '乙', 'rarity': 'UR', 'cost': 58}
ATTACK = {'card_id': NEW, 'enemy_attack_panel': 20000000}
TARGET = {**ATTACK, 'enemy_prop_type': '极体'}
PANEL = '/agent/calc/evaluate'
STRESS = '/agent/calc/stress-evaluate'
DETAIL = '/agent/cards/calc-profile'


class Script:
    """每次模型调用消费一个工具动作或一段最终答复。"""

    def __init__(self) -> None:
        self.actions: list[ToolCall | str] = []
        self.requests: list[ModelRequest] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.detail_status = 200
        self.business_error = False

    def tool(self, name: str, args: dict[str, Any]) -> None:
        encoded = json.dumps(args)
        index = len(self.actions)
        call = ToolCall(f'call-{index}', name, encoded)
        actions = self.actions
        actions.append(call)

    def ask(self, options: list[dict[str, Any]]) -> None:
        self.tool('ask_user_clarification', {'title': '确认条件', 'question': '选哪项？', 'selection_mode': 'multiple', 'options': options})

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        requests = self.requests
        requests.append(request)
        actions = self.actions
        action = actions.pop(0)
        match action:
            case ToolCall():
                ready = ToolCallReady(action)
                yield ready
                end = ModelCompleted('tool_calls')
            case str():
                answer = ContentDelta(action)
                yield answer
                end = ModelCompleted('stop')
        yield end

    def respond(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content)
        calls = self.calls
        calls.append((path, body))
        status = 200
        model: dict[str, Any]
        if path == '/agent/cards/resolve':
            model = {'items': [CARD], 'total': 1}
        elif path == DETAIL:
            status = self.detail_status
            model = CARD
        else:
            assert path in (PANEL, STRESS)
            base = body.get('baseRequest', body)
            card = {**CARD, 'cardId': base['cardId']}
            model = {'semanticRequest': base, 'translatedPanelRequest': base, 'panelResult': {'resolvedCard': card, 'attackResult': {}}, 'combatSnapshot': {}}
            if 'damageCheck' in base:
                model['damageResult'] = {'mode': 'TAKEN'}
            if path == STRESS:
                model = {'baseline': model, 'tiers': [{'tierKey': 'BASELINE'}], 'countermeasures': [{'name': '闪避'}], 'supportsDefStacking': False, 'stressSummary': '致死'}
        if self.business_error:
            response = httpx.Response(200, json={'errorCode': 'CALC_PARAM_ERROR'})
            return response
        response = httpx.Response(status, json={'model': model})
        return response


class Scenario:
    def __init__(self, repository: SqliteConversationRepository, client: DokkanWebClient) -> None:
        self.repo = repository
        self.script = Script()
        catalog = FilesystemSkillCatalog(())
        runner = create_agent_runner(self.script, catalog, client)
        profile = RunProfile('test', 'offline')
        profiles = ProfileCatalog((profile,), 'test')
        limits = RunLimits()
        self.service = ConversationService(repository, runner, profiles, limits)
        self.round = 0

    async def turn(self, text: str, answer: str | None = '完成') -> ChatResult:
        actions = self.script.actions
        if answer:
            actions.append(answer)
        self.round += 1
        command = ConversationCommand(SESSION, f'r{self.round}', text)
        service = self.service
        result = await service.chat_with_calculations(command)
        assert not actions
        return result

    async def memory(self) -> SessionWorkingMemory:
        repo = self.repo
        memory = await repo.get_working_memory(SESSION)
        assert memory
        return memory

    async def trace(self) -> TurnTraceRecord:
        repo = self.repo
        trace = await repo.get_turn_trace(f'r{self.round}')
        assert trace
        return trace


@pytest.fixture
async def scene(tmp_path: Path) -> AsyncIterator[Scenario]:
    database = tmp_path / 'eval.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)

    def handler(request: httpx.Request) -> httpx.Response:
        script = scenario.script
        response = script.respond(request)
        return response

    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport)
    async with http:
        client = DokkanWebClient(http, 'http://offline')
        scenario = Scenario(repository, client)
        yield scenario


async def test_qq_2305_switch_survives_invalid_detail(scene: Scenario) -> None:
    script = scene.script
    script.tool('calc_card_panel', {'card_id': OLD})
    await scene.turn('算甲的面板')
    first = await scene.memory()
    assert first.active_card_id == OLD
    script.tool('search_cards', {'query': '乙'})
    script.ask([{'label': '乙', 'reply_text': '确认乙', 'state_patch': {'card_id': NEW}}])
    ask = await scene.turn('换成乙', None)
    assert ask.clarification
    script.tool('get_card_detail', {'state_key': 'bad'})
    await scene.turn('1', '参数有误')
    failed = await scene.trace()
    assert failed.subject_card_id == NEW and failed.steps[0].error_code == 'INVALID_ARGUMENTS'
    script.tool('get_card_detail', {'card_id': OLD})
    script.tool('get_card_detail', {})
    await scene.turn('再查一下')
    trace = await scene.trace()
    assert trace.subject_card_id == NEW and f'blocked_card_drift:{NEW}->{OLD}' in trace.guard_warnings
    assert [body for path, body in script.calls if path == DETAIL] == [{'cardId': NEW}]
    repo = scene.repo
    traces = await repo.list_turn_traces(SESSION)
    transcripts = await repo.list_transcripts(SESSION)
    assert {t.turn_index for t in traces} == {t.turn_index for t in transcripts} == {1, 2, 3, 4}


async def test_pure_panel_isolates_boss(scene: Scenario) -> None:
    script = scene.script
    script.tool('calc_card_panel', TARGET)
    await scene.turn('测 Boss 必杀承伤')
    before = await scene.memory()
    repo = scene.repo
    previous = await repo.get_calc_state(SESSION)
    assert before.active_boss and previous and 'damageCheck' in previous
    script.tool('calc_battle_damage', TARGET)
    script.tool('stress_test_card', TARGET)
    script.tool('calc_card_panel', TARGET)
    await scene.turn('只算纯防御面板，不算 Boss')
    trace = await scene.trace()
    assert trace.routing_intent == 'pure_panel'
    assert [step.ok for step in trace.steps] == [False, False, True]
    assert 'stripped_enemy_in_pure_panel' in trace.guard_warnings
    assert 'blocked_damage_in_pure_panel' in trace.guard_warnings
    assert script.calls[1:] == [(PANEL, {'cardId': NEW})]
    after = await scene.memory()
    current = await repo.get_calc_state(SESSION)
    assert after.active_boss is None and current and 'damageCheck' not in current


async def test_qq_restart_rejects_conflict_before_chat(scene: Scenario) -> None:
    script = scene.script
    options = [
        {'label': '[唯一组:A] 乙', 'exclusive_group': 'A', 'reply_text': '选乙', 'state_patch': {'card_id': NEW}},
        {'label': '[唯一组:A] 甲', 'exclusive_group': 'A', 'reply_text': '选甲', 'state_patch': {'card_id': OLD}},
        {'label': '属性', 'reply_text': '极体', 'state_patch': {'enemy_prop_type': '极体'}},
    ]
    script.ask(options)
    settings = QqSettings.model_validate({'onebotApiBaseUrl': 'http://offline', 'renderImage': False})
    client = AsyncMock(spec=OneBotClient)
    service = scene.service
    bridge = QqBridge(service, client, settings, scene.repo)
    ask = IncomingQqMessage(SESSION, 12, 88, 1, '选卡')
    await bridge._process_message(ask)
    await bridge.aclose()
    sent = client.send_group_message
    assert '[唯一组:A]' in sent.await_args_list[-1].args[1][1]['data']['text']
    restarted = QqBridge(service, client, settings, scene.repo)
    invalid = IncomingQqMessage(SESSION, 12, 88, 2, '1 2')
    spy = patch.object(service, 'chat_with_calculations', wraps=service.chat_with_calculations)
    with spy as chat:
        await restarted._process_message(invalid)
        chat.assert_not_called()
    assert '互斥条件' in sent.await_args_list[-1].args[1][1]['data']['text']
    valid = IncomingQqMessage(SESSION, 12, 88, 3, '1 3')
    script.actions = ['已确认']
    await restarted._process_message(valid)
    await restarted.aclose()
    _, follow = script.requests
    assert follow.messages[-1].content == '选乙；极体'
    memory = await scene.memory()
    assert memory.pending_clarification is None and memory.active_thread
    assert memory.active_thread.confirmed_patch == {'card_id': NEW, 'enemy_prop_type': '极体'}


async def test_qq_idle_archive(scene: Scenario) -> None:
    script = scene.script
    script.tool('calc_card_panel', {**TARGET, 'card_id': OLD})
    await scene.turn('测 Boss 必杀承伤')
    memory = await scene.memory()
    thread = memory.active_thread
    assert thread and thread.subject_card_id == OLD and memory.active_boss
    now = time.time_ns()
    thread.last_activity_ms = now // 1_000_000 - 7_200_001
    repo = scene.repo
    await repo.save_working_memory(SESSION, memory)
    await scene.turn('你好')
    fresh = await scene.memory()
    assert fresh.archived_threads[-1]['subject_card_id'] == OLD
    assert fresh.active_card_id is None and fresh.active_boss is None and fresh.active_thread is None
    prompt = str(script.requests[-1].messages)
    assert '1034201' not in prompt and '20000000' not in prompt


async def test_stress_after_enemy_clarification(scene: Scenario) -> None:
    script = scene.script
    script.tool('stress_test_card', ATTACK)
    script.ask([{'label': '极体', 'reply_text': '敌方极体', 'state_patch': {'enemy_prop_type': '极体'}}])
    ask = await scene.turn('能不能动前吃 2000w 必杀', None)
    blocked = await scene.trace()
    assert ask.clarification and not script.calls and blocked.steps[0].error_code == 'INVALID_ARGUMENTS'
    script.tool('stress_test_card', ATTACK)
    result = await scene.turn('1')
    (path, body), = script.calls
    assert path == STRESS and body['baseRequest']['damageCheck']['enemyPropType'] == '极体'
    calculation, = result.calculation_results
    data = calculation.data
    assert data['stressTiers'] == [{'tierKey': 'BASELINE'}]
    assert data['countermeasures'] == [{'name': '闪避'}] and data['stressSummary'] == '致死'


async def test_guard_sanitizes_and_records_rarity(scene: Scenario) -> None:
    script = scene.script
    script.tool('get_card_detail', {'card_id': NEW})
    result = await scene.turn('查乙的详情', '58 费 LR + COMMON_5 + p-2 + SAFE_MIN')
    for token in ('COMMON_5', 'p-2', 'SAFE_MIN'):
        assert token not in result.reply.content
    trace = await scene.trace()
    warnings = set(trace.guard_warnings)
    assert {'sanitized_internal_tokens', 'ur_lr_mismatch'} <= warnings


async def test_guard_search_then_service_error(scene: Scenario) -> None:
    script = scene.script
    script.detail_status = 503
    script.tool('search_cards', {'query': '乙'})
    script.tool('get_card_detail', {'card_id': NEW})
    await scene.turn('查乙的详情', '库里没有这张卡')
    trace = await scene.trace()
    assert [step.ok for step in trace.steps] == [True, False]
    assert 'service_error_misstated_as_not_found' in trace.guard_warnings


@pytest.mark.parametrize('raw', ['AGL,e', '极速（极系 AGL）'])
async def test_turn_four_stress_prop(scene: Scenario, raw: str) -> None:
    """压测请求中的敌方属性在进入 HTTP 前已归一。"""
    script = scene.script
    script.tool('stress_test_card', {**ATTACK, 'enemy_prop_type': raw})
    result = await scene.turn('能不能动前吃 2000w 必杀')
    (path, body), = script.calls
    assert path == STRESS and body['baseRequest']['damageCheck']['enemyPropType'] == '极速'
    trace = await scene.trace()
    assert trace.steps[0].ok and result.calculation_results


@pytest.mark.parametrize('value', [None, '超级赛亚人巴达克', []])
async def test_confirmed_detail_placeholder(scene: Scenario, value: object) -> None:
    """确认卡片后，空占位详情请求可成功查询并复用。"""
    script = scene.script
    script.ask([{'label': '乙', 'reply_text': '确认乙', 'state_patch': {'card_id': NEW}}])
    await scene.turn('查乙的详情', None)
    for _ in (1, 2):
        script.tool('get_card_detail', {'card_id': value, 'state_key': ''})
    await scene.turn('1')
    (path, body), = script.calls
    assert path == DETAIL and body['cardId'] == NEW
    trace = await scene.trace()
    assert [step.ok for step in trace.steps] == [True, True]
    assert f'cache_hit:get_card_detail:{NEW}' in trace.guard_warnings


async def test_business_error_trace(scene: Scenario) -> None:
    """业务失败经过工具封装和 SQLite 落库后仍可区分。"""
    script = scene.script
    script.business_error = True
    script.tool('stress_test_card', TARGET)
    await scene.turn('能不能动前吃 2000w 必杀', '计算服务报错')
    trace = await scene.trace()
    assert not trace.steps[0].ok and trace.steps[0].error_code == 'DOKKAN_BUSINESS_ERROR'


async def test_task_2452_stress_spillover(scene: Scenario) -> None:
    """回放 Luna 压测混入的默认伤害参数，验证请求确实到达压测接口。"""
    script = scene.script
    payload = {
        **TARGET, 'counter_multiplier': None, 'critical': False, 'effective_against_all_types': False,
        'guard_all': False, 'enemy_damage_reduction_pct': 0, 'enemy_defense': 0,
        'player_prop_type': None, 'player_attack_panel': None, 'player_defense_panel': None,
        'player_damage_reduction_pcts': None, 'pre_action_defense_panel': None,
        'pre_action_damage_reduction_pcts': None, 'pre_action_guard_all': None,
    }
    script.tool('stress_test_card', payload)
    result = await scene.turn('能不能动前吃 2000w 必杀')
    (path, body), = script.calls
    assert path == STRESS and body['baseRequest']['cardId'] == NEW
    trace = await scene.trace()
    assert trace.steps[0].ok and result.calculation_results
