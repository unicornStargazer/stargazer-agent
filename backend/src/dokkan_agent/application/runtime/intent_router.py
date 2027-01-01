"""按本轮显式信号确定 Skill、可见工具和记忆范围。"""

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Protocol

from dokkan_agent.application.runtime.models import RunInput, RunProfile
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
    isolate_history: bool = False


class BoundaryDecision(StrEnum):
    CONTINUE_BOSS = 'CONTINUE_BOSS'
    CONTINUE_PANEL = 'CONTINUE_PANEL'
    NEW_PURE_PANEL = 'NEW_PURE_PANEL'
    NEW_BOSS_CHECK = 'NEW_BOSS_CHECK'
    TEAM_BUILD = 'TEAM_BUILD'
    PULL_ADVICE = 'PULL_ADVICE'
    BOSS_TACTICS = 'BOSS_TACTICS'
    GENERAL_CHAT = 'GENERAL_CHAT'


@dataclass(frozen=True, slots=True)
class BoundaryInput:
    message: str
    last_assistant: str
    memory: SessionWorkingMemory
    profile: RunProfile


class IntentClassifier(Protocol):
    async def classify(self, boundary: BoundaryInput) -> BoundaryDecision | None: ...


_PROP_TYPES = ('超速', '超技', '超知', '超力', '超体', '极速', '极技', '极知', '极力', '极体')
_CARD_TOOLS = ('activate_skill', 'read_skill_resource', 'search_cards', 'get_card_detail')
_BOSS_TOOLS = ('search_challenges', 'get_boss_detail')
_CLARIFY = 'ask_user_clarification'
PURE_PANEL_TOOLS = (*_CARD_TOOLS, 'calc_card_panel', _CLARIFY)
BOSS_CHECK_TOOLS = (*_CARD_TOOLS, *_BOSS_TOOLS, 'calc_card_panel', 'calc_battle_damage', 'stress_test_card', _CLARIFY)
BOSS_TACTICS_TOOLS = BOSS_CHECK_TOOLS
TEAM_BUILD_TOOLS = (*_CARD_TOOLS, 'search_categories', *_BOSS_TOOLS, _CLARIFY)
PULL_ADVICE_TOOLS = (*_CARD_TOOLS, _CLARIFY)
DOKKAN_TOOLS = {'search_cards', 'get_card_detail', 'search_categories', *_BOSS_TOOLS, 'calc_card_panel', 'calc_battle_damage', 'stress_test_card'}
EXPLICIT_SKILL_PATTERN = re.compile(r'(?<![\w$])\$([\w-]+)(?![\w./\\-])', re.UNICODE)
_PANEL_ONLY = ('排除boss', '纯算面板', '纯面板', '只看面板', '单看面板', '只算面板', '不算boss', '不用看boss', '不用看什么boss', '不要boss', '不看boss', '不谈boss')
_BOSS_IDS = ('eventid=', 'mapid=')
_CHOICE = ('cardid=', *_BOSS_IDS, 'effectid', 'p-', '测算')
_SHORT_CHOICE_LIMIT = 40
_BOSS = ('红区', '蓝区', '究极的危险地带', '至高的壮阔战役', 'boss', '古拉', '克维拉', '沙鲁', '赛鲁', '比鲁斯', '比尔斯', '布欧', '普乌', '弗利萨', '弗力札', '大魔', 'daima', '关卡', '阶段')
_TAKEN = ('扛', '抗', '承伤', '掉血', '破防')
_BATTLE = (*_TAKEN, '接', '吃', '必杀', '平a', '普攻', '暴击', '伤害', '打多少', '一号位', '1号位')
_NUMERIC_AMOUNT = re.compile(r'\d+(?:\.\d+)?\s*(?:w|万|百万|千万|亿|e)', re.IGNORECASE)
_STRESS_TAKEN = ('不死', '能活', '扛住', '抗住', '接住', '吃住', '吃下', '接下', '硬接', '硬扛', '硬抗', '动前吃', '动后吃', '动前接', '动后接')
_STRESS_DEALT = ('打死', '秒杀', '秒掉', '一回杀', '一回合打', '单回合打', '回合输出', '总输出', '总伤害', '打多少', '能打')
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


def _team_plan() -> RoutingPlan:
    scope = MemorySlice(include_cards=True)
    plan = RoutingPlan(TurnIntent.TEAM_BUILD, ('dokkan-team-builder',), TEAM_BUILD_TOOLS, scope, reason='配队')
    return plan


def _pull_plan() -> RoutingPlan:
    plan = RoutingPlan(TurnIntent.PULL_ADVICE, ('dokkan-pull-advice',), PULL_ADVICE_TOOLS, reason='抽卡换币')
    return plan


def _tactics_plan(memory: SessionWorkingMemory) -> RoutingPlan:
    fresh = memory.is_boss_fresh()
    scope = MemorySlice(include_bosses=True, include_active_boss=fresh)
    plan = RoutingPlan(TurnIntent.BOSS_TACTICS, ('dokkan-boss-tactics',), BOSS_TACTICS_TOOLS, scope, reason='高难对策')
    return plan


def _fallback_plan(boundary: BoundaryInput, original: RoutingPlan) -> RoutingPlan:
    memory = boundary.memory
    message = boundary.message
    parts = message.split()
    compact = ''.join(parts)
    length = len(compact)
    if length > 24 or memory.last_intent not in {TurnIntent.BOSS_CHECK, TurnIntent.PURE_PANEL, TurnIntent.FOLLOWUP_TWEAK}:
        return original
    fresh = memory.is_boss_fresh()
    boss = memory.last_intent == TurnIntent.BOSS_CHECK and fresh
    plan = _calc_plan(boss, '判别兜底-延续上轮', tweak=True)
    return plan


def _boundary_plan(decision: BoundaryDecision, memory: SessionWorkingMemory) -> RoutingPlan:
    if decision == BoundaryDecision.CONTINUE_BOSS:
        plan = _calc_plan(True, '模型判别-延续承伤', tweak=True)
    elif decision == BoundaryDecision.CONTINUE_PANEL:
        panel = _calc_plan(False, '模型判别-延续面板', tweak=True)
        plan = replace(panel, isolate_history=True)
    elif decision == BoundaryDecision.NEW_PURE_PANEL:
        plan = RoutingPlan(TurnIntent.PURE_PANEL, ('dokkan-stat-calc',), PURE_PANEL_TOOLS, reason='模型判别-新面板', isolate_history=True)
    elif decision == BoundaryDecision.NEW_BOSS_CHECK:
        plan = RoutingPlan(TurnIntent.BOSS_CHECK, ('dokkan-stat-calc',), BOSS_CHECK_TOOLS, effective_boss_check=True, reason='模型判别-新战斗测算', isolate_history=True)
    elif decision == BoundaryDecision.TEAM_BUILD:
        plan = _team_plan()
    elif decision == BoundaryDecision.PULL_ADVICE:
        plan = _pull_plan()
    elif decision == BoundaryDecision.BOSS_TACTICS:
        plan = _tactics_plan(memory)
    else:
        plan = RoutingPlan(TurnIntent.GENERAL_CHAT, reason='模型判别-新话题', isolate_history=True)
    return plan


class IntentRouter:
    def __init__(self, classifier: IntentClassifier | None = None) -> None:
        self._classifier = classifier

    async def resolve(self, request: RunInput, memory: SessionWorkingMemory, has_dokkan_tools: bool) -> RoutingPlan:
        command = request.command
        plan = self.route(command.message, command.mode, memory)
        classifier = self._classifier
        if classifier is None and has_dokkan_tools and command.mode in (None, 'auto', 'chat'):
            if plan.reason in ('排除 Boss', '显式 Skill'):
                return plan
            # 普通对话只提示主模型，不根据猜测缩减工具集。
            inherit_boss = plan.intent not in (TurnIntent.PURE_PANEL, TurnIntent.TEAM_BUILD, TurnIntent.PULL_ADVICE)
            scope = MemorySlice(True, inherit_boss, True, inherit_boss)
            preload = plan.preload_skills
            numeric = _has(command.message, ('计算', '测算', '攻击力', '防御力', '首算', '攻防', '数值', '算算', '再算', '满破', '潜能'))
            if not preload and (memory.active_thread or numeric):
                preload = ('dokkan-stat-calc',)
            fresh = memory.is_boss_fresh()
            boss = inherit_boss and (plan.effective_boss_check or fresh)
            intent = plan.intent
            if intent == TurnIntent.GENERAL_CHAT and memory.active_thread:
                intent = TurnIntent.FOLLOWUP_TWEAK
            stable = replace(plan, intent=intent, allowed_tools=None, memory_slice=scope, preload_skills=preload, effective_boss_check=boss)
            return stable
        if plan.intent != TurnIntent.GENERAL_CHAT or not has_dokkan_tools or classifier is None or command.mode is not None:
            return plan
        explicit = EXPLICIT_SKILL_PATTERN.search(command.message)
        if explicit:
            return plan
        # Runner 已递增轮次；仅由旧版底稿初始化的首轮没有上轮对话。
        first = memory.turn_index == 1 and not request.history and not memory.last_intent
        if first and request.working_memory is None and request.last_calc_state:
            return plan
        # 纯闲聊也会累计轮次，不应因此增加模型请求。
        chat_only = memory.last_intent == TurnIntent.GENERAL_CHAT and not memory.bosses and not memory.pending_clarification
        if (memory.turn_index == 0 or first or chat_only) and not memory.cards and not memory.card_calc_states and not memory.active_boss:
            return plan
        last = request.history[-1].assistant.content[:120] if request.history else ''
        boundary = BoundaryInput(command.message, last, memory, request.profile)
        decision = await classifier.classify(boundary)
        if decision is None:
            resolved = _fallback_plan(boundary, plan)
        else:
            resolved = _boundary_plan(decision, memory)
        return resolved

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
        battle = _has(text, _BATTLE)
        stress_taken = _has(text, _STRESS_TAKEN)
        stress_dealt = _has(text, _STRESS_DEALT)
        stress = stress_taken or stress_dealt
        if has_boss:
            if battle or stress:
                plan = _calc_plan(True, '战斗测算')
                return plan
            # 卡名也可能包含“大魔”等 Boss 关键词。
            if '面板' in text:
                plan = _calc_plan(False, '面板测算')
                return plan
        else:
            panel = _has(text, _PANEL)
            taken = _has(text, _TAKEN)
            # “总输出”等压测词也会命中面板词，不能提前截断。
            if panel and not taken and not stress:
                plan = _calc_plan(False, '面板测算')
                return plan
            amount = _NUMERIC_AMOUNT.search(text)
            if stress or (amount and battle):
                plan = _calc_plan(True, '数值压测')
                return plan
        # 补充属性时可能尚未产生计算记录。
        has_prop = _has(text, _PROP_TYPES)
        if has_prop and (memory.turn_index > 0 or memory.card_calc_states or memory.cards):
            plan = _calc_plan(True, '补充敌方属性', tweak=True)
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
            plan = _team_plan()
        elif mode == 'advice' or pull:
            plan = _pull_plan()
        elif mode == 'boss' or tactics:
            plan = _tactics_plan(memory)
        elif mode == 'calc':
            plan = _calc_plan(has_boss, '计算模式')
        else:
            plan = RoutingPlan(TurnIntent.GENERAL_CHAT, memory_slice=scope, reason='通用对话')
        return plan
