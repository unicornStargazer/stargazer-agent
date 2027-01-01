"""使用临时配置和替身验证 QQ 接入，不依赖真实帐号或模型。"""

import asyncio
import hmac
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, create_autospec

import httpx
import pytest
from pydantic import ValidationError

from dokkan_agent.application.conversation.profiles import ProfileCatalog
from dokkan_agent.application.conversation.service import ChatResult, ConversationService
from dokkan_agent.application.runtime.models import (
    CalculationResultReady,
    ClarificationOption,
    ClarificationRequested,
    RunProfile,
)
from dokkan_agent.bootstrap.application import create_app
from dokkan_agent.bootstrap.runtime import create_agent_runner
from dokkan_agent.bootstrap.settings import QqSettings, Settings
from dokkan_agent.domain.agent.budget import RunLimits
from dokkan_agent.domain.agent.models import (
    ContentDelta,
    ModelCompleted,
    ModelEvent,
    ModelRequest,
    ToolCallReady,
)
from dokkan_agent.domain.conversation.models import AssistantReply, ConversationCommand
from dokkan_agent.domain.tool.models import ToolCall
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient
from dokkan_agent.infrastructure.memory.migration import migrate_database
from dokkan_agent.infrastructure.memory.sqlite_repository import SqliteConversationRepository
from dokkan_agent.infrastructure.qq.onebot_client import OneBotClient, at_segment, text_segment
from dokkan_agent.infrastructure.qq.panel_renderer import (
    format_panel_text_fallback,
    render_clarification_html,
    render_panel_html,
    render_text_html,
)
from dokkan_agent.infrastructure.skill.filesystem_catalog import FilesystemSkillCatalog
from dokkan_agent.interfaces.qq.bridge import IncomingQqMessage, QqBridge, _choose, _question

BASE = 'http://127.0.0.1:3001'
PATH = '/api/qq/onebot/event'
EVENT = {'post_type': 'message', 'self_id': 99, 'user_id': 12, 'message_id': -3, 'message_type': 'group', 'group_id': 8, 'message': '[CQ:at,qq=99] 面板'}


def _bridge(**overrides: Any) -> tuple[QqBridge, AsyncMock, AsyncMock]:
    config = {'onebotApiBaseUrl': BASE, **overrides}
    settings = QqSettings.model_validate(config)
    service = AsyncMock(spec=ConversationService)
    client = AsyncMock(spec=OneBotClient)
    bridge = QqBridge(service, client, settings)
    return bridge, service, client


def _incoming(text: str) -> IncomingQqMessage:
    message = IncomingQqMessage('qq_private_12', 12, None, 3, text)
    return message


def _card(focus: str) -> CalculationResultReady:
    data: dict[str, Any] = {
        'resolvedCard': {'cardName': '<测试&>', 'propType': 'STR', 'stateKey': 'seza', 'potentialPercent': 79},
        'displayFocus': focus, 'attackResult': {'finalValue': 123456, 'criticalValue': 345678},
        'turnSummary': {'totalCritRatePct': 30, 'expectedTurn': {'superAttackCount': 2, 'totalRawAttack': 600000}},
        'defenseBreakdown': {'preAction': {'finalValue': 45000}, 'postActionMax': {'finalValue': 78000}},
        'combatSnapshot': {'guardAll': True, 'damageReductionPct': 20, 'activeLinkSummary': '链接<7>', 'appliedConditions': ['<条件>'] * 9},
    }
    if focus in ('taken', 'both', 'dealt'):
        data['bossContext'] = {'bossName': '目标', 'enemyAttackPanel': 100000}
        data['damageResult'] = {'preActionTakenResult': {'damage': 90}, 'takenResult': {'minDamage': 12, 'maxDamage': 34}, 'dealtResult': {'damage': 987}}
    card = CalculationResultReady('panel', data, {})
    return card


@pytest.mark.parametrize('url', ['ftp://test', 'http://user@test', 'https://test?x', 'https://test#x', 'http://test:99999'])
def test_settings(url: str, configuration: dict[str, Any]) -> None:
    invalid = pytest.raises(ValidationError)
    with invalid:
        QqSettings.model_validate({'onebotApiBaseUrl': url})
    configuration['qq'] = {'onebotApiBaseUrl': BASE + '/', 'profileId': 'missing'}
    missing = pytest.raises(ValidationError)
    with missing:
        Settings.model_validate(configuration)
    configuration['qq']['profileId'] = 'default'
    settings = Settings.model_validate(configuration)
    assert settings.qq and settings.qq.onebot_api_base_url == BASE and not settings.qq.enabled


def test_signature_and_parse() -> None:
    bridge, _, _ = _bridge(webhookSecret='fixture', allowedGroupIds=[8])
    digest = hmac.digest(b'fixture', b'{}', 'sha1')
    encoded = digest.hex()
    valid = bridge.verify_signature(b'{}', f'sha1={encoded}')
    missing = bridge.verify_signature(b'{}', None)
    invalid = bridge.verify_signature(b'{ }', f'sha1={encoded}')
    assert valid and not missing and not invalid
    cq = bridge.parse_incoming(EVENT)
    assert cq and cq.session_id == 'qq_group_8_12' and cq.text == '面板'
    mention = at_segment(99)
    text = text_segment(' 面板')
    array = bridge.parse_incoming({**EVENT, 'message': [mention, text]})
    assert array == cq
    for change in ({'group_id': 3}, {'user_id': 99}, {'message': [text]}, {'message': '[CQ:at,qq=999]'}, {'post_type': 'notice'}):
        ignored = bridge.parse_incoming({**EVENT, **change})
        assert ignored is None
    private = {**EVENT, 'message_type': 'private', 'message': '你好'}
    direct = bridge.parse_incoming(private)
    assert direct and direct.session_id == 'qq_private_12' and direct.text == '你好'
    restricted, _, _ = _bridge(allowPrivate=False, botQq=77)
    blocked = restricted.parse_incoming(private)
    override = restricted.parse_incoming({**EVENT, 'message': '[CQ:at,qq=77]'})
    allowed = restricted.verify_signature(b'', None)
    assert allowed and blocked is None and override and not override.text


@pytest.mark.parametrize('text,expected', [('1', '甲'), ('1 3', '甲；丙'), ('1,3', '甲；丙'), ('1、3', '甲；丙'), ('自定义', '自定义')])
async def test_clarify_and_reset(text: str, expected: str) -> None:
    bridge, service, client = _bridge(renderImage=False)
    first = ClarificationOption('一', '甲')
    second = ClarificationOption('二', '乙')
    third = ClarificationOption('三', '丙')
    question = ClarificationRequested('选择', '条件？', (first, second, third), selection_mode='multiple')
    reply = AssistantReply('结论')
    ask = ChatResult(reply, clarification=question)
    answer = ChatResult(reply)
    chat = service.chat_with_calculations
    chat.side_effect = [ask, ask, answer]
    sent = client.send_private_message
    for item in ('计算', text, '/新对话', '1'):
        incoming = _incoming(item)
        await bridge._process_message(incoming)
    assert '3. 三' in sent.await_args_list[0].args[1][1]['data']['text']
    assert chat.await_args_list[1].args[0].message == expected
    assert chat.await_args_list[2].args[0].message == '1'
    delete = service.delete
    delete.assert_awaited_once_with('qq_private_12')


async def test_busy_and_shutdown() -> None:
    bridge, service, client = _bridge()
    started = asyncio.Event()
    gate = asyncio.Event()

    async def slow(command: ConversationCommand) -> ChatResult:
        started.set()
        await gate.wait()
        raise AssertionError('不应完成')

    chat = service.chat_with_calculations
    chat.side_effect = slow
    accepted = bridge.submit_event(EVENT)
    wait = started.wait()
    await asyncio.wait_for(wait, 2)
    incoming = bridge.parse_incoming(EVENT)
    assert accepted and incoming
    await bridge._process_message(incoming)
    sent = client.send_group_message
    assert sent.await_args.args[1][1]['data']['text'] == '上一条还在计算中，请稍等片刻～'
    await bridge.aclose()
    assert not bridge._tasks and not bridge._active_sessions and chat.await_count == 1


@pytest.mark.parametrize('focus', ['attack', 'defense', 'taken', 'dealt', 'both'])
def test_panel(focus: str) -> None:
    card = _card(focus)
    document, height = render_panel_html(card)
    summary = format_panel_text_fallback(card)
    assert 420 <= height <= 980 and '&lt;测试&amp;&gt;' in document and '<测试&>' not in document
    assert '&lt;条件&gt;' in document and '链接&lt;7&gt;' in document
    count = summary.count('<条件>')
    assert count == 8 and '超极限Z' in summary and '79%' in summary
    for result in (document, summary):
        assert ('123,456' in result) == (focus in ('attack', 'both', 'dealt'))
        assert ('45,000' in result) == (focus in ('defense', 'both', 'taken'))
        assert ('12~34' in result) == (focus in ('taken', 'both', 'dealt'))
        if focus == 'both':
            assert '600,000' in result and '全属性格挡' in result and '20%' in result and '987' in result


@pytest.mark.parametrize('enabled', [True, False])
async def test_webhook(tmp_path: Path, configuration: dict[str, Any], monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    configuration.pop('skillsDirectory', None)
    configuration['qq'] = {'enabled': enabled, 'onebotApiBaseUrl': BASE, 'webhookSecret': 'fixture'}
    config = tmp_path / 'settings.json'
    document = json.dumps(configuration)
    config.write_text(document)
    app = create_app(config, tmp_path)
    first = _card('attack')
    last = _card('both')
    reply = AssistantReply('结论')
    result = ChatResult(reply, (first, last))
    chat = AsyncMock(return_value=result)
    render = AsyncMock(return_value=b'png')
    sent = AsyncMock()
    monkeypatch.setattr(ConversationService, 'chat_with_calculations', chat)
    monkeypatch.setattr(OneBotClient, 'send_group_message', sent)
    monkeypatch.setattr('dokkan_agent.interfaces.qq.bridge.render_panel_png', render)
    router = app.router
    lifespan = router.lifespan_context(app)
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url='http://test')
    async with lifespan, client:
        rejected = await client.post(PATH, json=EVENT)
        if not enabled:
            assert rejected.status_code == 503
            return
        assert rejected.status_code == 401
        text = json.dumps(EVENT)
        body = text.encode()
        digest = hmac.digest(b'fixture', body, 'sha1')
        encoded = digest.hex()
        response = await client.post(PATH, content=body, headers={'X-Signature': f'sha1={encoded}'})
        assert response.status_code == 204 and not response.content
        bridge: QqBridge = app.state.qq_bridge
        await asyncio.gather(*bridge._tasks)
        render.assert_awaited_once_with(last, None, commentary='结论')
        sent.assert_awaited_once()
        assert sent.await_args is not None
        group, segments = sent.await_args.args
        assert group == 8 and segments == [
            {'type': 'reply', 'data': {'id': '-3'}},
            {'type': 'image', 'data': {'file': 'base64://cG5n'}},
        ]
    assert app.state.qq_bridge is None


@pytest.mark.parametrize('enabled', [True, False])
async def test_text_fallback_and_error(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    bridge, service, client = _bridge(renderImage=enabled)
    card = _card('defense')
    reply = AssistantReply('结论')
    result = ChatResult(reply, (card,))
    chat = service.chat_with_calculations
    error = RuntimeError('内部错误细节')
    chat.side_effect = [result, error]
    render = AsyncMock(return_value=None)
    monkeypatch.setattr('dokkan_agent.interfaces.qq.bridge.render_panel_png', render)
    message = _incoming('计算')
    await bridge._process_message(message)
    await bridge._process_message(message)
    sent = client.send_private_message
    fallback = sent.await_args_list[0].args[1][1]['data']['text']
    assert '45,000' in fallback and '结论' in fallback and render.await_count == (1 if enabled else 0)
    assert '内部错误细节' not in sent.await_args_list[1].args[1][1]['data']['text']


async def test_onebot_http() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        response = httpx.Response(200, json={'status': 'ok', 'retcode': 0})
        return response

    transport = httpx.MockTransport(handle)
    http = httpx.AsyncClient(transport=transport)
    async with http:
        client = OneBotClient(http, BASE, 'fixture')
        segment = text_segment('测试')
        await client.send_private_message(12, [segment])
        await client.send_group_message(8, [segment])
    paths = [item.url.path for item in requests]
    assert paths == ['/send_private_msg', '/send_group_msg']
    for request in requests:
        assert request.headers['Authorization'] == 'Bearer fixture'
        payload = json.loads(request.content)
        assert payload['message'] == [segment]


@pytest.mark.parametrize('png', [None, b'png'])
async def test_formal_replies(monkeypatch: pytest.MonkeyPatch, png: bytes | None) -> None:
    bridge, service, client = _bridge(renderImage=True)
    option = ClarificationOption('条件', '甲')
    event = ClarificationRequested('选择', '哪个？', (option,))
    reply = AssistantReply('完整解读')
    ask = ChatResult(reply, clarification=event)
    answer = ChatResult(reply)
    chat = service.chat_with_calculations
    chat.side_effect = [ask, answer]
    clarify = AsyncMock(return_value=png)
    text = AsyncMock(return_value=png)
    monkeypatch.setattr('dokkan_agent.interfaces.qq.bridge.render_clarification_png', clarify)
    monkeypatch.setattr('dokkan_agent.interfaces.qq.bridge.render_text_png', text)
    for value in ('计算', '1'):
        incoming = _incoming(value)
        await bridge._process_message(incoming)
    clarify.assert_awaited_once_with(event, None)
    text.assert_awaited_once_with('完整解读', None)
    sent = client.send_private_message
    assert sent.await_count == 2
    calls = zip(sent.await_args_list, ('1. 条件', '完整解读'), strict=True)
    for call, expected in calls:
        segments = call.args[1]
        kinds = [segment['type'] for segment in segments]
        assert kinds == ['reply', 'image' if png else 'text']
        if not png:
            assert expected in segments[1]['data']['text']


def test_card_html() -> None:
    card = _card('both')
    card.data['turnSummary'] = {'expectedTurn': {'totalRawAtk': 53097638.0, 'totalExpectedEffectiveAtk': 12345}}
    card.data['combatSnapshot'] = {'preActionDrPct': 31, 'postActionDrPct': 42, 'preActionGuardAll': False, 'postActionGuardAll': True}
    _, base = render_panel_html(card)
    panel, height = render_panel_html(card, commentary='**建议** <script>')
    assert base < height < 3600 and '战术解读与建议' in panel
    for token in ('53,097,638', '12,345', '31%', '42%', '动前格挡', '动后格挡', '关闭', '开启', '&lt;script&gt;', '<strong>建议</strong>'):
        assert token in panel
    content = '# 标题\n- `技能`\n1. <危险>\n' + '战术' * 170
    page, size = render_text_html(content, '<标题>')
    assert 500 < size < 900 and '&lt;标题&gt;' in page and '&lt;危险&gt;' in page
    assert '<ul><li><code>技能</code>' in page and '<ol><li>' in page
    option = ClarificationOption('<甲>', '甲', '说明&')
    event = ClarificationRequested('<选择>', '<哪个>', (option,) * 3)
    choices, viewport = render_clarification_html(event)
    assert 400 < viewport < 800 and '<mark>3</mark>' in choices and '请回复编号' in choices
    assert '&lt;选择&gt;' in choices and '&lt;哪个&gt;' in choices and '&lt;甲&gt;' in choices and '说明&amp;' in choices


def test_embedded_avatars_only_when_available() -> None:
    card = _card('both')
    card.data['cardIcon'] = 'hero'
    card.data['bossIcon'] = 'boss'
    avatars = {'hero': 'data:image/png;base64,YQ==', 'boss': 'data:image/png;base64,Yg=='}
    option = ClarificationOption('阶段', '甲', card_icon='boss')
    event = ClarificationRequested('选择', '哪个', (option,))
    panel, _ = render_panel_html(card, avatars=avatars)
    choices, _ = render_clarification_html(event, avatars)
    assert '<img class="hero" src="data:image/png;base64,YQ==' in panel
    assert '<img class="boss" src="data:image/png;base64,Yg==' in panel
    assert '</mark><img class="choice" src="data:image/png;base64,Yg==' in choices
    plain, _ = render_panel_html(card)
    fallback, _ = render_clarification_html(event)
    assert '<img' not in plain and '<img' not in fallback


def test_exclusive_labels() -> None:
    first = ClarificationOption('甲', '甲', exclusive_group='internal_first')
    second = ClarificationOption('乙', '乙', exclusive_group='internal_second')
    options = (first, second, first, second, second)
    event = ClarificationRequested('选择', '条件？', options, selection_mode='multiple')
    page, _ = render_clarification_html(event)
    text = _question(event)
    for content in (page, text):
        occurrences = content.count('互斥组1 · 二选一')
        assert occurrences == 2
        occurrences = content.count('互斥组2 · 3选一')
        assert occurrences == 3
        assert 'internal_' not in content
        assert '同组互斥项仅选 1 个' in content
    single = ClarificationRequested('选择', '条件？', options)
    result = _choose('1 2', single)
    assert result == ('1 2', '当前为单选，请只回复 1 个编号。')
    repeated = _choose('1 1', single)
    assert repeated == ('甲', None)


async def test_exclusive_retry() -> None:
    bridge, service, client = _bridge(renderImage=False)
    first = ClarificationOption('一', '甲', exclusive_group='internal_pair')
    second = ClarificationOption('二', '乙', exclusive_group='internal_pair')
    third = ClarificationOption('三', '丙', exclusive_group='internal_lone')
    event = ClarificationRequested('选择', '条件？', (first, second, third), selection_mode='multiple')
    page, _ = render_clarification_html(event)
    text = _question(event)
    occurrences = page.count('<em class="mutex">互斥 · 二选一</em>')
    assert occurrences == 2
    occurrences = text.count('[互斥 · 二选一] ')
    assert occurrences == 2
    assert 'internal_' not in page and 'internal_' not in text
    reply = AssistantReply('结论')
    ask = ChatResult(reply, clarification=event)
    answer = ChatResult(reply)
    chat = service.chat_with_calculations
    chat.side_effect = [ask, answer]
    for item in ('计算', '1 2'):
        incoming = _incoming(item)
        await bridge._process_message(incoming)
    assert chat.await_count == 1
    sent = client.send_private_message
    error = sent.await_args_list[1].args[1][1]['data']['text']
    assert error == '编号 1 和 2 属于互斥条件，只能选其中 1 项，请重新回复编号。'
    retry = _incoming('1 3')
    await bridge._process_message(retry)
    assert chat.await_args_list[1].args[0].message == '甲；丙'


class ClarificationModel:
    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        requests = self.requests
        requests.append(request)
        if request.messages[-1].content == '选卡':
            options = [
                {'label': '甲', 'reply_text': '选甲', 'exclusive_group': 'card', 'state_patch': {'card_id': 1034901}},
                {'label': '乙', 'reply_text': '选乙', 'exclusive_group': 'card', 'state_patch': {'card_id': 42}},
            ]
            args = json.dumps({'title': '选卡', 'question': '哪张？', 'selection_mode': 'multiple', 'options': options})
            call = ToolCall('ask', 'ask_user_clarification', args)
            ready = ToolCallReady(call)
            yield ready
            end = ModelCompleted('tool_calls')
        else:
            answer = ContentDelta('已确认')
            yield answer
            end = ModelCompleted('stop')
        yield end


def _persistent_bridge(database: Path, model: ClarificationModel, client: OneBotClient) -> QqBridge:
    repository = SqliteConversationRepository(database)
    catalog = FilesystemSkillCatalog(())
    dokkan = create_autospec(DokkanWebClient, instance=True)
    runner = create_agent_runner(model, catalog, dokkan)
    profile = RunProfile('test', 'test')
    profiles = ProfileCatalog((profile,), 'test')
    limits = RunLimits()
    service = ConversationService(repository, runner, profiles, limits)
    settings = QqSettings.model_validate({'onebotApiBaseUrl': BASE, 'renderImage': False})
    bridge = QqBridge(service, client, settings)
    return bridge


async def test_restart_recovers_numbered_choices_and_rejects_conflicts(tmp_path: Path) -> None:
    database = tmp_path / 'qq.sqlite'
    await migrate_database(database)
    model = ClarificationModel()
    client = AsyncMock(spec=OneBotClient)
    first = _persistent_bridge(database, model, client)
    ask = _incoming('选卡')
    await first._process_message(ask)
    await first.aclose()
    restarted = _persistent_bridge(database, model, client)
    invalid = _incoming('1 2')
    await restarted._process_message(invalid)
    sent = client.send_private_message
    assert '互斥条件' in sent.await_args_list[-1].args[1][1]['data']['text']
    valid = _incoming('1')
    await restarted._process_message(valid)
    _, follow = model.requests
    assert follow.messages[-1].content == '选甲'
    assert '1034901' in follow.messages[-2].content
    repository = SqliteConversationRepository(database)
    memory = await repository.get_working_memory(ask.session_id)
    assert memory and memory.active_thread and memory.active_thread.subject_card_id == 1034901
    assert memory.pending_clarification is None
    await restarted.aclose()
