"""按本轮显式信号确定 Skill、可见工具和记忆范围。"""

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from dokkan_agent.domain.memory.models import SessionWorkingMemory


class TurnIntent(StrEnum):
    PURE_PANEL = 'pure_panel'
    BOSS_CHECK = 'boss_check'
    FOLLOWUP_TWEAK = 'followup_tweak'
    BOSS_TACTICS = 'boss_tactics'
    TEAM_BUILD = 'team_build'
    PULL_ADVICE = 'pull_advice'
    GENERAL_CHAT = 'general_chat'


@dataclass(frozen=True, slots=True)
class MemorySlice:
    include_cards: bool = False
    include_bosses: bool = False
    include_card_calc: bool = False
    include_active_boss: bool = False


@dataclass(frozen=True, slots=True)
class RoutingPlan:
    intent: TurnIntent
    preload_skills: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] | None = None
    memory_slice: MemorySlice = field(default_factory=MemorySlice)
    effective_boss_check: bool = False
    reason: str = ''


class IntentClassifier(Protocol):
    async def classify(self, message: str, memory: SessionWorkingMemory) -> TurnIntent | None: ...


_CARD_TOOLS = ('activate_skill', 'read_skill_resource', 'search_cards', 'get_card_detail')
_BOSS_TOOLS = ('search_challenges', 'get_boss_detail')
_CLARIFY = 'ask_user_clarification'
PURE_PANEL_TOOLS = (*_CARD_TOOLS, 'calc_card_panel', _CLARIFY)
BOSS_CHECK_TOOLS = (*_CARD_TOOLS, *_BOSS_TOOLS, 'calc_card_panel', 'calc_battle_damage', _CLARIFY)
BOSS_TACTICS_TOOLS = BOSS_CHECK_TOOLS
TEAM_BUILD_TOOLS = (*_CARD_TOOLS, 'search_categories', *_BOSS_TOOLS, _CLARIFY)
PULL_ADVICE_TOOLS = (*_CARD_TOOLS, _CLARIFY)
DOKKAN_TOOLS = {'search_cards', 'get_card_detail', 'search_categories', *_BOSS_TOOLS, 'calc_card_panel', 'calc_battle_damage'}
EXPLICIT_SKILL_PATTERN = re.compile(r'(?<![\w$])\$([\w-]+)(?![\w./\\-])', re.UNICODE)
_PANEL_ONLY = ('纯算面板', '纯面板', '只看面板', '单看面板', '只算面板', '不算boss', '不用看boss', '不用看什么boss', '不要boss', '不看boss', '不谈boss')
_BOSS_IDS = ('eventid=', 'mapid=')
_CHOICE = ('cardid=', *_BOSS_IDS, 'effectid', 'p-', '测算')
_SHORT_CHOICE_LIMIT = 40
_BOSS = ('红区', '蓝区', '究极的危险地带', '至高的壮阔战役', 'boss', '古拉', '克维拉', '沙鲁', '赛鲁', '比鲁斯', '比尔斯', '布欧', '普乌', '弗利萨', '弗力札', '大魔', 'daima', '关卡', '阶段')
_TAKEN = ('扛', '抗', '承伤', '掉血', '破防')
_BATTLE = (*_TAKEN, '接', '吃', '必杀', '平a', '普攻', '暴击', '伤害', '打多少', '一号位', '1号位')
_PANEL = ('面板', '攻防', '动前防', '动后防', '输出', '追击', '算一下', '测一下')
_TWEAK = ('55%', '0破', '零破', '满破', '100%', '全链接', '无链接', '链接', '主动', '叠满', '叠层', '层', '潜能', '节点', '换成', '改成', '继续', '如果', '再算', '重算', '漏了', '后置被动', '不暴击', '开道具', '维斯')
_BOSS_TWEAK = ('不暴击', '维斯', '开道具', '扛', '接', '吃')
_TEAM = ('配队', '组队', '阵容', '轮转', '替换位', '队长带')
_PULL = ('抽卡', '值不值得抽', '红币', '绿币', '蓝币', '换币', '兑换', '留石', '抽不抽')
_TACTICS = ('怎么打', '攻略', '对策', '机制', '封必杀', '锁位', '打法', '通关')


def _has(text: str, words: tuple[str, ...]) -> bool:
    matched = any(word in text for word in words)
    return matched


def _calc_plan(boss: bool, reason: str, tweak: bool = False) -> RoutingPlan:
    intent = TurnIntent.BOSS_CHECK if boss else TurnIntent.PURE_PANEL
    if tweak:
        intent = TurnIntent.FOLLOWUP_TWEAK
    tools = BOSS_CHECK_TOOLS if boss else PURE_PANEL_TOOLS
    scope = MemorySlice(include_cards=True, include_bosses=boss, include_card_calc=True, include_active_boss=boss)
    plan = RoutingPlan(intent, ('dokkan-stat-calc',), tools, scope, effective_boss_check=boss, reason=reason)
    return plan


class IntentRouter:
    def route(self, message: str, mode: str | None, memory: SessionWorkingMemory) -> RoutingPlan:
        parts = message.split()
        compact = ''.join(parts)
        text = compact.lower()
        cards = bool(memory.cards)
        scope = MemorySlice(include_cards=cards)
        explicit = EXPLICIT_SKILL_PATTERN.search(message)
        if explicit:
            plan = RoutingPlan(TurnIntent.GENERAL_CHAT, memory_slice=scope, reason='显式 Skill')
            return plan
        panel_only = _has(text, _PANEL_ONLY)
        if panel_only:
            plan = _calc_plan(False, '排除 Boss')
            return plan
        pending = memory.pending_clarification
        if pending:
            length = len(text)
            choice = _has(text, _CHOICE)
            if length <= _SHORT_CHOICE_LIMIT or choice:
                boss_id = _has(text, _BOSS_IDS)
                boss = pending.original_intent == TurnIntent.BOSS_CHECK or boss_id
                plan = _calc_plan(boss, '恢复澄清')
                return plan
        has_boss = _has(text, _BOSS)
        if has_boss:
            battle = _has(text, _BATTLE)
            if battle:
                plan = _calc_plan(True, '战斗测算')
                return plan
        else:
            panel = _has(text, _PANEL)
            taken = _has(text, _TAKEN)
            if panel and not taken:
                plan = _calc_plan(False, '面板测算')
                return plan
        tweak = _has(text, _TWEAK)
        if memory.card_calc_states and tweak:
            fresh = memory.is_boss_fresh()
            boss = memory.last_intent == TurnIntent.BOSS_CHECK and fresh
            explicit_boss = _has(text, _BOSS_TWEAK)
            if memory.active_boss and explicit_boss:
                boss = True
            plan = _calc_plan(boss, '条件微调', tweak=True)
            return plan
        team = _has(text, _TEAM)
        pull = _has(text, _PULL)
        tactics = _has(text, _TACTICS)
        if mode == 'team' or team:
            scope = MemorySlice(include_cards=True)
            plan = RoutingPlan(TurnIntent.TEAM_BUILD, ('dokkan-team-builder',), TEAM_BUILD_TOOLS, scope, reason='配队')
        elif mode == 'advice' or pull:
            plan = RoutingPlan(TurnIntent.PULL_ADVICE, ('dokkan-pull-advice',), PULL_ADVICE_TOOLS, reason='抽卡换币')
        elif mode == 'boss' or tactics:
            fresh = memory.is_boss_fresh()
            scope = MemorySlice(include_bosses=True, include_active_boss=fresh)
            plan = RoutingPlan(TurnIntent.BOSS_TACTICS, ('dokkan-boss-tactics',), BOSS_TACTICS_TOOLS, scope, reason='高难对策')
        elif mode == 'calc':
            plan = _calc_plan(has_boss, '计算模式')
        else:
            plan = RoutingPlan(TurnIntent.GENERAL_CHAT, memory_slice=scope, reason='通用对话')
        return plan
