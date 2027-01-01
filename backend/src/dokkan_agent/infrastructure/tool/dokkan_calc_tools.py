"""dokkan-web 确定性数值计算工具：面板/多动计算与伤害/承伤结算。"""

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.runtime.scenario_compiler import ScenarioCompiler
from dokkan_agent.application.tool.function_tool import ExecutableTool, FunctionTool, ToolParameters
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient, DokkanWebError
from dokkan_agent.infrastructure.tool.dokkan_tools import CardParameters

# 面板求值与语义请求翻译由同一接口完成。
EVALUATE_PATH = '/agent/calc/evaluate'


STRESS_PATH = '/agent/calc/stress-evaluate'
STRESS_TOOL = 'stress_test_card'
MAX_STRESS_CALLS_PER_TURN = 2

# 注册名与每轮独立成功计数共用同一键。
PANEL_TOOL = 'calc_card_panel'
DAMAGE_TOOL = 'calc_battle_damage'
MAX_PANEL_CALLS_PER_TURN = 2
MAX_DAMAGE_CALLS_PER_TURN = 2
PROP_DESCRIPTION = '必须包含阵营与五色，直接传中文：超速/超技/超知/超力/超体/极速/极技/极知/极力/极体'


class TargetParameters(CardParameters):
    card_id: Annotated[int | None, Field(ge=1)] = None
    boss_map_id: int | None = None
    enemy_attack_panel: float | None = None
    enemy_prop_type: str | None = Field(default=None, description=PROP_DESCRIPTION)
    enemy_attack_type: Literal['NORMAL', 'SUPER'] | None = None
    enemy_critical: bool | None = None
    display_focus: Literal['taken', 'defense', 'attack', 'dealt', 'both'] | None = Field(default=None, description='卡片展示焦点：问抗伤/吃必杀传 taken，问防御/站位传 defense，问输出传 attack，问打Boss伤害传 dealt，全面看面板传 both')
    boss_name: str | None = None
    battle_number: int | None = None
    phase_number: int | None = None

    @field_validator('enemy_prop_type', mode='before')
    @classmethod
    def normalize_prop_type(cls, value: Any) -> Any:
        """在字符串长度校验前统一属性写法。"""
        normalized = ScenarioCompiler.normalize_prop_type(value)
        return normalized

    @field_validator('boss_map_id', mode='before')
    @classmethod
    def parse_boss_id(cls, value: Any) -> object:
        parsed = CardParameters.parse_id(value)
        return parsed

    @field_validator('enemy_attack_panel', mode='before')
    @classmethod
    def parse_attack_panel(cls, value: Any) -> object:
        text = isinstance(value, str)
        if text:
            decimal = re.fullmatch(r'[0-9]+(?:[.][0-9]+)?', value)
            if decimal:
                value = float(value)
        return value


class CalcPanelParameters(TargetParameters):
    """仅声明用户选择的条件，未指定的默认值由求值服务解析。"""

    patch_previous: bool = False
    primary_super_skill_id: Annotated[int | None, Field(ge=1, description='选用协同/联动/条件必杀作为首动主必杀时传入其 skillId（来自 get_card_detail.extraSupers）')] = None
    clear_boss: bool = Field(default=False, description='仅沿用上轮卡片条件、清除上轮 Boss 承伤/伤害条件时传 true')
    state_key: Literal['base', 'eza', 'seza'] | None = None
    potential_percent: Annotated[int | None, Field(ge=0, le=100)] = None
    sa_boost_nodes: Annotated[int | None, Field(ge=0, le=15, description='满破默认 15，55% 默认 6，0% 默认 0')] = None
    potential_aa_level: Annotated[int | None, Field(ge=0, le=35, description='潜力连击等级（含连击技能玉；每级 +2% 追击概率）')] = None
    potential_crit_level: Annotated[int | None, Field(ge=0, le=35, description='潜力暴击等级（含暴击技能玉；每级 +2% 暴击概率）')] = None
    skill_orb_atk: int | None = Field(default=None, description='技能玉/珠子提供的攻击白值加成（如「+900攻珠子」传 900）')
    skill_orb_def: int | None = Field(default=None, description='技能玉/珠子提供的防御白值加成（如「+400防珠子」传 400）')
    leader_atk_pct: float | None = None
    sub_leader_atk_pct: float | None = None
    leader_def_pct: float | None = None
    sub_leader_def_pct: float | None = None
    ki: Annotated[int | None, Field(ge=1, le=24)] = None
    link_preset: Literal['COMMON_5', 'FULL', 'NONE'] | None = None
    active_link_ids: list[int] | None = None
    turn_phase_key: str | None = None
    enabled_effect_ids: list[str] | None = None
    disabled_effect_ids: list[str] | None = None
    effect_stacks: dict[str, int] | None = None
    sa_stack_count: int | None = None
    sa_def_stack_count: Annotated[int | None, Field(ge=0, description='行动前已叠加的跨回合必杀叠防层数（例如前 4 回合每回合 2 发追击叠防则传 8）；属常驻必杀防御乘区，动前即可吃到，0 表示行动前无叠防')] = None
    pre_action_effect_ids: list[str] | None = Field(default=None, description='行动前已从前序回合触发并保留的持续被动编号（isForever=true 或持续 >=2 回合，如 6回合内）；传 [] 表示行动前均未触发')
    pre_action_effect_stacks: dict[str, int] | None = Field(default=None, description='行动前已叠加的永久/多回合被动层数（键为 effectId）；不传时第 3 回合及以后默认延续已启用层数，第 1 回合默认 0')
    include_active_skill: bool | None = None
    active_domain_ids: list[int] | None = Field(default=None, description='主卡自身开启的领域 ID 列表（来自 get_card_detail.domains）；队友/外部领域传 domain_support_atk_pct / domain_support_def_pct')
    counter_count: int | None = None
    support_atk_pct: float | None = Field(default=None, description='前置被动辅助 ATK%（如队友「我方全体/某类别 ATK+50%」，无需先手）')
    support_def_pct: float | None = Field(default=None, description='前置被动辅助 DEF%（无需先手）')
    post_support_atk_pct: float | None = Field(default=None, description='后置被动辅助 ATK%（攻击/必杀/受击触发的队友增益；须辅助在主卡前行动或跨回合持续）')
    post_support_def_pct: float | None = Field(default=None, description='后置被动辅助 DEF%（须辅助在主卡前行动或跨回合持续，动前即在后置乘区生效）')
    sa_support_atk_pct: float | None = Field(default=None, description='队友必杀辅助 ATK%（须辅助在主卡前放必杀或 ≥2 回合跨回合，直接加到必杀乘区无惩罚）')
    sa_support_def_pct: float | None = Field(default=None, description='队友必杀辅助 DEF%（须辅助在主卡前放必杀或 ≥2 回合跨回合，动前即在必杀防御乘区生效）')
    active_support_atk_pct: float | None = Field(default=None, description='队友主动技辅助 ATK%（独立主动乘区，与自身主动加算）')
    active_support_def_pct: float | None = Field(default=None, description='队友主动技辅助 DEF%（独立主动乘区，全时段生效）')
    domain_support_atk_pct: float | None = Field(default=None, description='队友领域辅助 ATK%（独立领域乘区）')
    domain_support_def_pct: float | None = Field(default=None, description='队友领域辅助 DEF%（独立领域乘区）')
    item_atk_pct: float | None = Field(default=None, description='道具攻击加成%（独立道具乘区）')
    item_def_pct: float | None = Field(default=None, description='道具防御加成%（独立道具乘区）')
    item_dr_pct: float | None = Field(default=None, description='道具减伤%（与被动减伤加算，如维斯 40、依卡洛斯 35）')
    enemy_def_down_pct: float | None = Field(default=None, description='敌方必杀施加的降防%（在必杀防御乘区扣除）')
    enemy_crit_def_ignore_pct: float | None = Field(default=None, description='敌方暴击直接扣除我方最终防御的百分比（0~100）')
    mode: Literal['DEALT', 'TAKEN', 'BOTH'] | None = None
    enemy_base_normal_atk: float | None = None
    enemy_base_super_atk: float | None = None
    enemy_super_atk_raise_pct: float | None = None
    enemy_has_supered_this_turn: bool | None = None
    enemy_mechanism_boost_pcts: list[float] | None = None

    @field_validator('primary_super_skill_id', mode='before')
    @classmethod
    def parse_panel_id(cls, value: Any) -> object:
        parsed = CardParameters.parse_id(value)
        return parsed


class StressTestParameters(CalcPanelParameters):
    focus_mode: Literal['SURVIVAL', 'KILL_CHECK'] = 'SURVIVAL'
    stack_count_hint: Annotated[int | None, Field(ge=1, le=20)] = None
    patch_previous: bool = True


class CalcDamageParameters(ToolParameters):
    """我方造成伤害与防御承受伤害结算入参。"""

    mode: Literal["DEALT", "TAKEN", "BOTH"] = "TAKEN"
    card_id: Annotated[int | None, Field(ge=1)] = None
    player_prop_type: Annotated[str | None, Field(min_length=1, max_length=16, description=PROP_DESCRIPTION)] = None
    enemy_prop_type: Annotated[str | None, Field(min_length=1, max_length=16, description=PROP_DESCRIPTION)] = None
    player_attack_panel: float | None = None
    enemy_damage_reduction_pct: float = 0.0
    enemy_defense: float = 0.0
    critical: bool = False
    effective_against_all_types: bool = False
    counter_multiplier: float | None = None
    counter_count: Annotated[int, Field(ge=1, le=20)] = 1
    player_defense_panel: float | None = None
    player_damage_reduction_pcts: list[float] | None = None
    guard_all: bool = False
    pre_action_defense_panel: float | None = None
    pre_action_damage_reduction_pcts: list[float] | None = None
    pre_action_guard_all: bool | None = None
    enemy_attack_panel: float | None = None
    enemy_attack_type: Literal["NORMAL", "SUPER"] = "SUPER"
    enemy_base_normal_atk: float | None = None
    enemy_base_super_atk: float | None = None
    enemy_mechanism_boost_pcts: list[float] | None = None
    enemy_critical: bool = False
    boss_name: str | None = None
    enemy_super_atk_raise_pct: float | None = None
    enemy_has_supered_this_turn: bool | None = None
    enemy_crit_def_ignore_pct: float | None = None

    @field_validator('player_prop_type', 'enemy_prop_type', mode='before')
    @classmethod
    def normalize_prop_type(cls, value: Any) -> Any:
        """在字符串长度校验前统一属性写法。"""
        normalized = ScenarioCompiler.normalize_prop_type(value)
        return normalized


class DokkanCalcOutput(BaseModel):
    ok: bool
    data: dict[str, Any] | None = None
    parameters: dict[str, Any] | None = None
    service_error: bool = False
    error_code: str | None = None
    error_message: str | None = None


def _build_panel_payload(parameters: CalcPanelParameters, context: RunContext) -> dict[str, Any]:
    memory = context.working_memory
    previous = context.calc_state
    if memory.card_calc_states:
        previous = memory.card_calc_state(parameters.card_id)
    plan = context.routing_plan
    allow_boss = plan is None or plan.memory_slice.include_active_boss
    stress = isinstance(parameters, StressTestParameters)
    if allow_boss and memory.active_boss is not None and (stress or previous is not None):
        previous = {**(previous or {}), 'damageCheck': memory.active_boss.damage_check}
    controls = {'patch_previous', 'display_focus', 'boss_name', 'clear_boss', 'focus_mode', 'stack_count_hint'}
    options = parameters.model_dump(include=controls)
    changes = parameters.model_dump(exclude_none=True, exclude=controls)
    if stress:
        focus = options.get('focus_mode')
        changes['mode'] = 'DEALT' if focus == 'KILL_CHECK' else 'TAKEN'
    payload = ScenarioCompiler.compile_panel_payload(changes, options, previous)
    return payload


def _apply_persistent_effects(payload: dict[str, Any], context: RunContext) -> list[str]:
    cache = context.card_detail_cache
    state = payload.get('stateKey')
    profile = cache.get((payload['cardId'], state))
    ids = ScenarioCompiler.derive_persistent_pre_action(profile, payload)
    if ids:
        payload['preActionEffectIds'] = ids
    return ids


def build_boss_context(boss_name: str | None, damage_check: Any, damage_result: Any) -> dict[str, Any]:
    """仅展示敌方条件，缺失属性时使用结算结果。"""
    context: dict[str, Any] = {}
    if boss_name:
        context['bossName'] = boss_name
    fields = (
        'enemyPropType', 'enemyAttackType', 'enemyAttackPanel', 'enemyBaseNormalAtk', 'enemyBaseSuperAtk',
        'enemySuperAtkRaisePct', 'enemyHasSuperedThisTurn', 'enemyMechanismBoostPcts', 'enemyCritical', 'enemyCritDefIgnorePct',
    )
    has_check = isinstance(damage_check, dict)
    if has_check:
        for key in fields:
            value = damage_check.get(key)
            if value is not None:
                context[key] = value
    has_result = isinstance(damage_result, dict)
    if has_result and 'enemyPropType' not in context:
        prop_type = damage_result.get('enemyPropType')
        if prop_type is not None:
            context['enemyPropType'] = prop_type
    return context


def _panel_summary(panel: dict[str, Any], focus: str) -> str:
    parts = [f'面板焦点：{focus}']
    match panel:
        case {'attackResult': {'finalValue': int() | float() as attack}}:
            parts.append(f'攻击：{attack}')
    match panel:
        case {'defenseBreakdown': {'preAction': {'finalValue': int() | float() as defense}}}:
            parts.append(f'动前防御：{defense}')
    summary = '；'.join(parts)
    return summary


def _panel_output(model: Any, context: RunContext, parameters: TargetParameters) -> DokkanCalcOutput:
    """保持前端面板结构，仅在求值响应完整时更新语义底稿。"""
    match model:
        case {
            'semanticRequest': {'cardId': card_id} as state,
            'translatedPanelRequest': dict() as translated,
            'panelResult': dict() as panel,
            'combatSnapshot': dict() as snapshot,
        } if card_id and ('attackResult' in panel or 'defenseBreakdown' in panel):
            data = {**panel, 'combatSnapshot': snapshot}
            damage = model.get('damageResult')
            if damage is not None:
                data['damageResult'] = damage
            damage_check = state.get('damageCheck')
            memory = context.working_memory
            has_damage = isinstance(damage_check, dict)
            # 结算未回显方向时，按语义底稿区分输出和承伤。
            match damage:
                case {'mode': 'TAKEN' | 'DEALT' | 'BOTH'}:
                    direction = damage
                case _:
                    direction = damage_check
            display_focus = ScenarioCompiler.infer_display_focus(parameters.display_focus, direction, has_damage)
            data['displayFocus'] = display_focus
            boss_name = parameters.boss_name
            target = memory.active_boss
            if has_damage and damage_check and boss_name is None and target is not None:
                old_damage = target.damage_check
                previous_map = old_damage.get('bossMapId')
                current_map = damage_check.get('bossMapId', previous_map)
                if previous_map == current_map:
                    boss_name = target.boss_name
            boss_context = build_boss_context(boss_name, damage_check, damage)
            if boss_context:
                data['bossContext'] = boss_context
            output = DokkanCalcOutput(ok=True, data=data, parameters=translated)
            summary = _panel_summary(panel, display_focus)
            memory.record_card_calc(card_id, state, summary)
            if has_damage and damage_check:
                memory.record_active_boss(damage_check, boss_name)
            else:
                memory.clear_active_boss()
            context.calc_state = state
            return output
    failed = DokkanCalcOutput(ok=False, error_code='INVALID_RESPONSE', error_message='面板求值响应不完整，已保留上次计算条件。')
    return failed


def _shared_enemy(parameters: CalcDamageParameters) -> dict[str, Any]:
    """动前、动后承伤与结果展示共用敌方条件。"""
    shared_enemy: dict[str, Any] = {
        "enemyAttackType": parameters.enemy_attack_type,
        "enemyCritical": parameters.enemy_critical,
    }
    if parameters.enemy_attack_panel is not None:
        shared_enemy["enemyAttackPanel"] = parameters.enemy_attack_panel
    if parameters.enemy_base_normal_atk is not None:
        shared_enemy["enemyBaseNormalAtk"] = parameters.enemy_base_normal_atk
    if parameters.enemy_base_super_atk is not None:
        shared_enemy["enemyBaseSuperAtk"] = parameters.enemy_base_super_atk
    if parameters.enemy_mechanism_boost_pcts is not None:
        shared_enemy["enemyMechanismBoostPcts"] = parameters.enemy_mechanism_boost_pcts
    if parameters.enemy_super_atk_raise_pct is not None:
        shared_enemy["enemySuperAtkRaisePct"] = parameters.enemy_super_atk_raise_pct
    if parameters.enemy_has_supered_this_turn is not None:
        shared_enemy["enemyHasSuperedThisTurn"] = parameters.enemy_has_supered_this_turn
    if parameters.enemy_crit_def_ignore_pct is not None:
        shared_enemy["enemyCritDefIgnorePct"] = parameters.enemy_crit_def_ignore_pct
    return shared_enemy


def _build_damage_payload(parameters: CalcDamageParameters) -> dict[str, Any]:
    payload: dict[str, Any] = {"mode": parameters.mode}
    if parameters.card_id is not None:
        payload["cardId"] = parameters.card_id
    if parameters.player_prop_type is not None:
        payload["playerPropType"] = parameters.player_prop_type
    if parameters.enemy_prop_type is not None:
        payload["enemyPropType"] = parameters.enemy_prop_type
    if parameters.mode in {"DEALT", "BOTH"}:
        dealt: dict[str, Any] = {
            "enemyDamageReductionPct": parameters.enemy_damage_reduction_pct,
            "enemyDefense": parameters.enemy_defense,
            "critical": parameters.critical,
            "effectiveAgainstAllTypes": parameters.effective_against_all_types,
            "counterCount": parameters.counter_count,
        }
        if parameters.player_attack_panel is not None:
            dealt["playerAttackPanel"] = parameters.player_attack_panel
        if parameters.counter_multiplier is not None:
            dealt["counterMultiplier"] = parameters.counter_multiplier
        payload["dealt"] = dealt
    if parameters.mode in {"TAKEN", "BOTH"}:
        shared_enemy = _shared_enemy(parameters)
        if parameters.pre_action_defense_panel is not None:
            pre_taken: dict[str, Any] = dict(shared_enemy)
            pre_taken["playerDefensePanel"] = parameters.pre_action_defense_panel
            pre_guard = parameters.pre_action_guard_all if parameters.pre_action_guard_all is not None else parameters.guard_all
            pre_taken["guardAll"] = pre_guard
            pre_dr = parameters.pre_action_damage_reduction_pcts if parameters.pre_action_damage_reduction_pcts is not None else parameters.player_damage_reduction_pcts
            if pre_dr is not None:
                pre_taken["playerDamageReductionPcts"] = pre_dr
            payload["preActionTaken"] = pre_taken
        if parameters.player_defense_panel is not None or parameters.pre_action_defense_panel is None:
            taken: dict[str, Any] = dict(shared_enemy)
            taken["guardAll"] = parameters.guard_all
            if parameters.player_defense_panel is not None:
                taken["playerDefensePanel"] = parameters.player_defense_panel
            if parameters.player_damage_reduction_pcts is not None:
                taken["playerDamageReductionPcts"] = parameters.player_damage_reduction_pcts
            payload["taken"] = taken
    return payload


def create_dokkan_calc_tools(client: DokkanWebClient) -> tuple[ExecutableTool, ...]:
    """面板、独立伤害与批量压测分别按轮限制成功次数。"""

    async def evaluate(parameters: CalcPanelParameters, context: RunContext) -> DokkanCalcOutput:
        stress = isinstance(parameters, StressTestParameters)
        name = STRESS_TOOL if stress else PANEL_TOOL
        limit = MAX_STRESS_CALLS_PER_TURN if stress else MAX_PANEL_CALLS_PER_TURN
        counts = context.tool_success_counts
        used_count = counts.get(name, 0)
        if used_count >= limit:
            blocked = DokkanCalcOutput(ok=False, error_code='CALC_LIMIT_REACHED', error_message='本轮已完成计算，请直接基于已有结果向用户作答，不要继续重复调用。')
            return blocked
        payload = _build_panel_payload(parameters, context)
        if 'cardId' not in payload:
            missing = DokkanCalcOutput(ok=False, error_code='MISSING_CARD_ID', error_message='首次计算或没有可沿用的卡片时必须提供 card_id。')
            return missing
        inferred = _apply_persistent_effects(payload, context)
        path = EVALUATE_PATH
        match parameters:
            case StressTestParameters():
                path = STRESS_PATH
                payload = {'baseRequest': payload, 'focusMode': parameters.focus_mode, 'stackCountHint': parameters.stack_count_hint}
        try:
            model = await client.post(path, payload)
        except DokkanWebError as error:
            service_error = error.code != 'DOKKAN_BUSINESS_ERROR'
            failed = DokkanCalcOutput(ok=False, service_error=service_error, error_code=error.code, error_message=error.message)
            return failed
        extras: dict[str, Any] = {}
        if stress:
            # 先校验批量结果，避免残缺响应改写底稿。
            match model:
                case {'baseline': baseline, 'tiers': list() as tiers, 'countermeasures': (list() | None) as counters, 'supportsDefStacking': bool() as stacking, 'stressSummary': str() as summary}:
                    extras = {'stressTiers': tiers, 'countermeasures': counters or [], 'supportsDefStacking': stacking, 'stressSummary': summary}
                    model = baseline
                case _:
                    failed = DokkanCalcOutput(ok=False, error_code='INVALID_RESPONSE', error_message='压测响应不完整，已保留上次计算条件。')
                    return failed
        output = _panel_output(model, context, parameters)
        if output.ok and output.data is not None:
            if inferred:
                effects = '、'.join(inferred)
                extras['preActionNote'] = f'中后期默认以下永久被动已在动前触发：{effects}'
            data = output.data
            data.update(extras)
            counts[name] = used_count + 1
        return output

    async def calc_battle_damage(parameters: CalcDamageParameters, context: RunContext) -> DokkanCalcOutput:
        """保留独立伤害接口，仅在本轮成功结算后计数。"""
        counts = context.tool_success_counts
        used_count = counts.get(DAMAGE_TOOL, 0)
        if used_count >= MAX_DAMAGE_CALLS_PER_TURN:
            blocked = DokkanCalcOutput(ok=False, error_code="CALC_LIMIT_REACHED", error_message="本轮已完成伤害/承伤计算，请直接基于已有结果向用户作答，不要继续重复调用。")
            return blocked
        payload = _build_damage_payload(parameters)
        try:
            model = await client.post("/calc/damage", payload)
        except DokkanWebError as error:
            # 业务校验失败不代表服务异常。
            service_error = error.code != "DOKKAN_BUSINESS_ERROR"
            failed = DokkanCalcOutput(ok=False, service_error=service_error, error_code=error.code, error_message=error.message)
            return failed
        counts[DAMAGE_TOOL] = used_count + 1
        is_dict = isinstance(model, dict)
        data = {**model} if is_dict else {"result": model}
        display_focus = {'TAKEN': 'taken', 'DEALT': 'dealt', 'BOTH': 'both'}[parameters.mode]
        data['displayFocus'] = display_focus
        boss_context = _shared_enemy(parameters)
        if parameters.boss_name:
            boss_context['bossName'] = parameters.boss_name
        if parameters.enemy_prop_type is not None:
            boss_context['enemyPropType'] = parameters.enemy_prop_type
        data['bossContext'] = boss_context
        output = DokkanCalcOutput(ok=True, data=data, parameters=payload)
        return output

    panel_desc = '以 card_id 和战斗档案中的语义条件计算面板。按提问设置 display_focus：扛必杀/承伤传 taken，防御/站位传 defense，输出传 attack，打伤害传 dealt，全面面板传 both。仅同卡同场景局部微调时传 patch_previous=true。从测 Boss 切回纯面板时用 patch_previous=false 重新起算，或传 display_focus=both/attack/defense 且不填 Boss 参数，自动清除上轮 Boss。'
    panel_desc += '若用户触发协同/条件必杀，传 primary_super_skill_id 重算。'
    panel_desc += '跨回合必杀叠防层数传 sa_def_stack_count（与攻击叠层 sa_stack_count 独立）。'
    panel_desc += '永久（isForever）或多回合（>=2回合）的后置被动若前序回合已触发，下一次登场动前仍在后置乘区生效，可用 pre_action_effect_ids / pre_action_effect_stacks 显式指定。'
    panel_desc += '同队计算只针对主卡传入：共享链接传 active_link_ids，5 类队友辅助分别传 support_*/post_support_*/sa_support_*/active_support_*/domain_support_*。'
    panel_desc += '技能玉白值传 skill_orb_atk/skill_orb_def，自身领域传 active_domain_ids，道具减伤传 item_dr_pct。'
    damage_desc = (
        "调用 dokkan-web 伤害引擎，单次调用即可同时计算我方造成伤害、动前承受伤害（pre_action_defense_panel）与动后承受伤害（player_defense_panel）。"
        "按提问方向设置 display_focus：扛必杀/承伤传 taken，防御传 defense，输出传 attack，伤害传 dealt。每轮通常只需调用 1 次。"
    )
    tool_panel = FunctionTool(name=PANEL_TOOL, description=panel_desc, parameters=CalcPanelParameters, output=DokkanCalcOutput, handler=evaluate)
    tool_damage = FunctionTool(name=DAMAGE_TOOL, description=damage_desc, parameters=CalcDamageParameters, output=DokkanCalcOutput, handler=calc_battle_damage)
    stress_desc = '一次批量压测能否吃住攻击（SURVIVAL）或一回合击杀 Boss（KILL_CHECK）。沿用同卡底稿，直接依据各档结果和对策作答。'
    tool_stress = FunctionTool(name=STRESS_TOOL, description=stress_desc, parameters=StressTestParameters, output=DokkanCalcOutput, handler=evaluate)
    return tool_panel, tool_damage, tool_stress
