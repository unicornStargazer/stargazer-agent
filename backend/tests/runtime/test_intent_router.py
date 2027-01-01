"""覆盖意图优先级、记忆隔离与 HTTP 模式契约。"""

import asyncio
import hashlib
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.runtime.context_builder import ContextBuilder, _memory_context_message
from dokkan_agent.application.runtime.intent_classifier import ModelIntentClassifier
from dokkan_agent.application.runtime.intent_router import (
    BOSS_CHECK_TOOLS,
    DOKKAN_TOOLS,
    PURE_PANEL_TOOLS,
    BoundaryDecision,
    BoundaryInput,
    IntentRouter,
    MemorySlice,
    TurnIntent,
)
from dokkan_agent.application.runtime.memory_harvester import _effect_summary
from dokkan_agent.application.runtime.models import RunInput, RunProfile
from dokkan_agent.domain.agent.budget import RunBudget, RunLimits
from dokkan_agent.domain.agent.models import ContentDelta, ModelEvent, ModelRequest
from dokkan_agent.domain.conversation.models import (
    AssistantReply,
    ConversationCommand,
    ConversationTurn,
)
from dokkan_agent.domain.memory.models import (
    BOSS_TTL_TURNS,
    CardEntityBrief,
    PendingClarification,
    SessionWorkingMemory,
)
from dokkan_agent.domain.tool.models import ToolDefinition
from dokkan_agent.interfaces.http.schemas import ChatRequest


@pytest.fixture
def memory() -> SessionWorkingMemory:
    state = SessionWorkingMemory(last_intent='boss_check')
    state.record_card_calc(42, {'cardId': 42, 'potentialPercent': 55})
    state.record_active_boss({'bossMapId': 7, 'phaseNumber': None}, '旧目标')
    return state


def test_priority_and_boss_exit(memory: SessionWorkingMemory) -> None:
    router = IntentRouter()
    boss = router.route('测力巴扛红区古拉必杀', 'team', memory)
    assert boss.intent == TurnIntent.BOSS_CHECK and boss.effective_boss_check
    assert boss.allowed_tools == BOSS_CHECK_TOOLS and boss.memory_slice.include_active_boss
    assert 'stress_test_card' in boss.allowed_tools and 'stress_test_card' in DOKKAN_TOOLS
    assert 'stress_test_card' not in PURE_PANEL_TOOLS
    assert boss.preload_skills == ('dokkan-stat-calc',)
    message = _memory_context_message(memory, boss)
    assert message is not None
    assert '旧目标' in message.content and 'phaseNumber' not in message.content
    for text in ('你帮我算一下新力巴的面板呗', '我只想看看面板，不用看什么bo s s', '纯算面板，古拉必杀'):
        plan = router.route(text, 'boss', memory)
        assert plan.intent == TurnIntent.PURE_PANEL and not plan.effective_boss_check
        assert plan.allowed_tools == PURE_PANEL_TOOLS and not plan.memory_slice.include_active_boss
        assert plan.preload_skills == ('dokkan-stat-calc',)
    explicit = router.route('$dokkan-team-builder 纯面板', 'calc', memory)
    assert explicit.intent == TurnIntent.GENERAL_CHAT and explicit.allowed_tools is None and not explicit.preload_skills


STRESS_CASES = [
    '这张卡能不能动前吃2000w必杀不死',
    '五周年技贝吉特能不能一回合打2亿伤害',
    '这张卡能不能一回合打死红区弗利萨',
    '接 500w 平A',
    '这张卡单回合总输出多少',
]


@pytest.mark.parametrize('text', STRESS_CASES)
def test_stress_routing(text: str) -> None:
    router = IntentRouter()
    memory = SessionWorkingMemory()
    plan = router.route(text, None, memory)
    assert plan.intent == TurnIntent.BOSS_CHECK
    assert plan.preload_skills == ('dokkan-stat-calc',)
    assert plan.allowed_tools == BOSS_CHECK_TOOLS


RESUME_CASES = [
    ('boss_check', 'cardId=1034901', 'boss_check'), ('pure_panel', 'eventId=1785', 'boss_check'),
    ('pure_panel', 'cardId=1034901', 'pure_panel'), ('boss_check', '只看面板', 'pure_panel'),
    ('boss_check', '第二个', 'boss_check'), ('pure_panel', '确认' * 30 + 'mapId=7', 'boss_check'),
]


@pytest.mark.parametrize(('original', 'text', 'expected'), RESUME_CASES)
def test_resume(memory: SessionWorkingMemory, original: str, text: str, expected: str) -> None:
    memory.pending_clarification = PendingClarification(original, '请选择')
    router = IntentRouter()
    plan = router.route(text, 'team', memory)
    assert plan.intent == expected


def test_tweak_and_stale_boss(memory: SessionWorkingMemory) -> None:
    router = IntentRouter()
    plan = router.route('改成55%', None, memory)
    assert plan.intent == TurnIntent.FOLLOWUP_TWEAK and plan.effective_boss_check
    memory.turn_index += BOSS_TTL_TURNS + 1
    stale = router.route('改成55%', None, memory)
    assert stale.allowed_tools == PURE_PANEL_TOOLS and not stale.memory_slice.include_active_boss
    override = router.route('不暴击', None, memory)
    assert override.effective_boss_check
    message = _memory_context_message(memory, override)
    assert message is not None
    assert '旧目标' not in message.content


MODE_CASES = [
    ('请帮忙', 'team', 'team_build'), ('轮转', None, 'team_build'), ('红币', None, 'pull_advice'),
    ('请帮忙', 'advice', 'pull_advice'), ('锁位', None, 'boss_tactics'), ('请帮忙', 'boss', 'boss_tactics'),
    ('红区', 'calc', 'boss_check'), ('请帮忙', 'calc', 'pure_panel'), ('你好', 'chat', 'general_chat'),
]


@pytest.mark.parametrize(('text', 'mode', 'expected'), MODE_CASES)
def test_modes(memory: SessionWorkingMemory, text: str, mode: str | None, expected: str) -> None:
    router = IntentRouter()
    plan = router.route(text, mode, memory)
    assert plan.intent == expected


def test_general_chat_only_has_cards(memory: SessionWorkingMemory) -> None:
    router = IntentRouter()
    plan = router.route('你好', None, memory)
    message = _memory_context_message(memory, plan)
    assert message is None and plan.allowed_tools is None
    card = CardEntityBrief(42, '力巴', key_summary='受击')
    memory.record_card_entity(card)
    plan = router.route('你好', None, memory)
    message = _memory_context_message(memory, plan)
    assert message is not None
    assert '受击' in message.content and '旧目标' not in message.content and 'potentialPercent' not in message.content


def test_effect_priority() -> None:
    effects = [{'condition': '动前', 'name': '被动', 'effectId': 'p-1'}, {'effectId': 'p-2'}]
    summary = _effect_summary(effects)
    assert summary == '动前'


def test_mode_contract() -> None:
    payload = {'sessionId': 'session', 'requestId': 'request', 'message': 'hello'}
    request = ChatRequest.model_validate(payload)
    legacy = request.to_command()
    fingerprint = legacy.fingerprint()
    digest = hashlib.sha256(b'{"message":"hello","profileId":null,"version":1}')
    expected = digest.hexdigest()
    assert fingerprint == 'v1:' + expected
    for mode in ('chat', 'team', 'calc', 'boss', 'advice'):
        request = ChatRequest.model_validate({**payload, 'mode': mode})
        command = request.to_command()
        updated = command.fingerprint()
        assert command.mode == mode and updated != fingerprint
    for invalid in (None, 'auto', 'other'):
        rejected = pytest.raises(ValidationError)
        with rejected:
            ChatRequest.model_validate({**payload, 'mode': invalid})


def test_enemy_prop_reply_resumes_calculation() -> None:
    memory = SessionWorkingMemory()
    memory.turn_index = 2
    router = IntentRouter()
    plan = router.route('极体', 'auto', memory)
    assert plan.intent == TurnIntent.FOLLOWUP_TWEAK
    assert plan.effective_boss_check is True
    assert plan.preload_skills == ('dokkan-stat-calc',)
    assert plan.allowed_tools == BOSS_CHECK_TOOLS


def _run_input(text: str, mode: str | None = None) -> RunInput:
    command = ConversationCommand('session', 'request', text, mode=mode)
    profile = RunProfile('profile', 'current', provider_id='provider', reasoning_effort='high')
    request = RunInput(command, profile)
    return request


async def test_boundary_fast_paths(memory: SessionWorkingMemory) -> None:
    classifier = AsyncMock()
    router = IntentRouter(classifier)
    request = _run_input('你好')
    for index in (0, 1):
        empty = SessionWorkingMemory(turn_index=index)
        await router.resolve(request, empty, True)
    await router.resolve(request, memory, False)
    chat = _run_input('你好', 'chat')
    await router.resolve(chat, memory, True)
    for text in ('纯算面板', '红区古拉扛必杀', '开个主动再看看', '$dokkan-stat-calc'):
        request = _run_input(text)
        await router.resolve(request, memory, True)
    classify = classifier.classify
    classify.assert_not_awaited()


async def test_boundary_continue_boss(memory: SessionWorkingMemory) -> None:
    # 有主动关键词但还没有计算记录，不触发同步微调规则。
    memory.card_calc_states = {}
    memory.active_card_id = None
    classifier = AsyncMock()
    classify = classifier.classify
    classify.return_value = BoundaryDecision.CONTINUE_BOSS
    router = IntentRouter(classifier)
    request = _run_input('开个主动再看看')
    plan = await router.resolve(request, memory, True)
    classify.assert_awaited_once()
    assert plan.intent == TurnIntent.FOLLOWUP_TWEAK and plan.effective_boss_check
    assert plan.memory_slice.include_cards and plan.memory_slice.include_active_boss
    assert plan.preload_skills == ('dokkan-stat-calc',)


ISOLATED_CASES = [
    (BoundaryDecision.NEW_PURE_PANEL, TurnIntent.PURE_PANEL),
    (BoundaryDecision.NEW_BOSS_CHECK, TurnIntent.BOSS_CHECK),
    (BoundaryDecision.GENERAL_CHAT, TurnIntent.GENERAL_CHAT),
    (BoundaryDecision.CONTINUE_PANEL, TurnIntent.FOLLOWUP_TWEAK),
]


@pytest.mark.parametrize(('decision', 'intent'), ISOLATED_CASES)
async def test_boundary_context_isolation(memory: SessionWorkingMemory, decision: BoundaryDecision, intent: TurnIntent) -> None:
    card = CardEntityBrief(42, '旧卡片')
    memory.record_card_entity(card)
    classifier = AsyncMock()
    classify = classifier.classify
    classify.return_value = decision
    router = IntentRouter(classifier)
    skills = Mock()
    skills.descriptors.return_value = ()
    tools = Mock()
    definition = ToolDefinition('search_cards', '查询', {})
    tools.definitions.return_value = (definition,)
    builder = ContextBuilder(skills, tools, router)
    limits = RunLimits()
    budget = RunBudget(limits)
    context = RunContext(budget, working_memory=memory, calc_state={'cardId': 42, 'damageCheck': {'bossMapId': 7}})
    base = _run_input('算了不看他了，大魔悟空防御行不行')
    reply = AssistantReply('旧目标' * 60)
    turn = ConversationTurn('上轮原文', reply)
    request = RunInput(base.command, base.profile, (turn,))
    messages = await builder.build(request, context)
    expected = BoundaryInput(base.command.message, reply.content[:120], memory, base.profile)
    classify.assert_awaited_once_with(expected)
    plan = context.routing_plan
    assert plan and plan.intent == intent
    content = ''.join(message.content for message in messages)
    assert '旧目标' not in content and '上轮原文' not in content
    assert memory.active_boss is None and not memory.bosses
    if decision == BoundaryDecision.CONTINUE_PANEL:
        assert '旧卡片' in content and memory.card_calc_states
        assert context.calc_state == {'cardId': 42}
    else:
        empty = MemorySlice()
        assert plan.memory_slice == empty and '旧卡片' not in content
        assert not memory.cards and not memory.card_calc_states and context.calc_state is None


async def test_boundary_fallback(memory: SessionWorkingMemory) -> None:
    classifier = AsyncMock()
    classifier.classify.return_value = None
    router = IntentRouter(classifier)
    short = _run_input('看 ' * 24)
    long = _run_input('看' * 25)
    plan = await router.resolve(short, memory, True)
    assert plan.intent == TurnIntent.FOLLOWUP_TWEAK and plan.effective_boss_check
    memory.turn_index += BOSS_TTL_TURNS + 1
    stale = await router.resolve(short, memory, True)
    assert stale.intent == TurnIntent.FOLLOWUP_TWEAK and not stale.effective_boss_check
    original = await router.resolve(long, memory, True)
    assert original.intent == TurnIntent.GENERAL_CHAT


class BoundaryGateway:
    def __init__(self, response: str) -> None:
        self.response = response
        self.requests: list[ModelRequest] = []

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        requests = self.requests
        requests.append(request)
        if self.response == 'error':
            raise ConnectionError
        if self.response == 'timeout':
            await asyncio.sleep(5)
        first = ContentDelta(self.response[:5])
        second = ContentDelta(self.response[5:])
        yield first
        yield second


CLASSIFIER_CASES = [
    ('{"intent":"NEW_PURE_PANEL"}', BoundaryDecision.NEW_PURE_PANEL),
    ('CONTINUE_BOSS', BoundaryDecision.CONTINUE_BOSS),
    ('CONTINUE_BOSS GENERAL_CHAT', None),
    ('{"intent":"invalid"}', None),
    ('error', None),
    ('timeout', None),
]


@pytest.mark.parametrize(('response', 'expected'), CLASSIFIER_CASES)
async def test_model_classifier(memory: SessionWorkingMemory, response: str, expected: BoundaryDecision | None) -> None:
    gateway = BoundaryGateway(response)
    classifier = ModelIntentClassifier(gateway, timeout_seconds=0.05)
    request = _run_input('那这张呢')
    boundary = BoundaryInput(request.command.message, '上次回答', memory, request.profile)
    decision = await classifier.classify(boundary)
    assert decision == expected
    sent, = gateway.requests
    assert sent.model == 'current' and sent.provider_id == 'provider'
    assert sent.reasoning_effort == 'low' and sent.tools == ()
    system, user = sent.messages
    assert system.role == 'system' and user.role == 'user'
    assert '上次回答' in user.content and '那这张呢' in user.content


@pytest.mark.parametrize('message', ['极体', '再查一下'])
async def test_natural_followup_keeps_core_tools(message: str, memory: SessionWorkingMemory) -> None:
    memory.bind_subject_card(42)
    command = ConversationCommand('s', 'r', message)
    profile = RunProfile('test', 'model')
    request = RunInput(command, profile, working_memory=memory)
    router = IntentRouter()
    plan = await router.resolve(request, memory, True)
    assert plan.allowed_tools is None and plan.preload_skills == ('dokkan-stat-calc',)
    assert plan.memory_slice.include_card_calc and not plan.isolate_history


async def test_natural_panel_ignores_fresh_boss(memory: SessionWorkingMemory) -> None:
    router = IntentRouter()
    request = _run_input('算大魔悟空面板')
    plan = await router.resolve(request, memory, True)
    assert plan.intent == TurnIntent.PURE_PANEL and plan.allowed_tools is None
    assert not plan.effective_boss_check
    assert not plan.memory_slice.include_bosses and not plan.memory_slice.include_active_boss


async def test_panel_with_unrestricted_tools_clears_enemy(memory: SessionWorkingMemory) -> None:
    memory.bind_subject_card(42)
    memory.record_active_boss({'bossMapId': 7}, '旧目标')
    thread = memory.active_thread
    assert thread
    thread.confirmed_patch = {'card_id': 42, 'boss_map_id': 7, 'enemy_attack_panel': 500, 'phase_number': 1}
    skills = Mock()
    skills.descriptors.return_value = ()
    tools = Mock()
    definition = ToolDefinition('calc_card_panel', '面板', {})
    tools.definitions.return_value = (definition,)
    router = IntentRouter()
    builder = ContextBuilder(skills, tools, router)
    limits = RunLimits()
    budget = RunBudget(limits)
    context = RunContext(budget, working_memory=memory, calc_state={'cardId': 42, 'damageCheck': {'bossMapId': 7}})
    request = _run_input('算大魔悟空面板')
    await builder.build(request, context)
    assert memory.active_boss is None and thread.target_enemy is None
    assert thread.confirmed_patch == {'card_id': 42} and context.calc_state == {'cardId': 42}
