"""覆盖意图优先级、记忆隔离与 HTTP 模式契约。"""

import hashlib

import pytest
from pydantic import ValidationError

from dokkan_agent.application.runtime.context_builder import _memory_context_message
from dokkan_agent.application.runtime.intent_router import BOSS_CHECK_TOOLS, PURE_PANEL_TOOLS, IntentRouter, TurnIntent
from dokkan_agent.application.runtime.memory_harvester import _effect_summary
from dokkan_agent.domain.memory.models import BOSS_TTL_TURNS, CardEntityBrief, PendingClarification, SessionWorkingMemory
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
    assert boss.preload_skills == ('dokkan-stat-calc',)
    message = _memory_context_message(memory, boss)
    assert '旧目标' in message.content and 'phaseNumber' not in message.content
    for text in ('你帮我算一下新力巴的面板呗', '我只想看看面板，不用看什么bo s s', '纯算面板，古拉必杀'):
        plan = router.route(text, 'boss', memory)
        assert plan.intent == TurnIntent.PURE_PANEL and not plan.effective_boss_check
        assert plan.allowed_tools == PURE_PANEL_TOOLS and not plan.memory_slice.include_active_boss
        assert plan.preload_skills == ('dokkan-stat-calc',)
    explicit = router.route('$dokkan-team-builder 纯面板', 'calc', memory)
    assert explicit.intent == TurnIntent.GENERAL_CHAT and explicit.allowed_tools is None and not explicit.preload_skills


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
