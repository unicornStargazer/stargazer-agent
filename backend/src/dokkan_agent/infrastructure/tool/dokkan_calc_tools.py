"""dokkan-web 确定性数值计算工具：面板/多动计算与伤害/承伤结算。"""

from copy import deepcopy
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field
from pydantic.alias_generators import to_camel

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.tool.function_tool import ExecutableTool, FunctionTool, ToolParameters
from dokkan_agent.domain.tool.models import JsonValue
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient, DokkanWebError

# 面板求值与语义请求翻译由同一接口完成。
EVALUATE_PATH = '/agent/calc/evaluate'


# 新计算和沿用默认节点的微调共用潜能档位。
DEFAULT_SA_NODES = {0: 0, 55: 6, 100: 15}

# 面板求值契约中的特殊别名和嵌套字段。
LEADER_KEYS = {'sub_leader_atk_pct': 'friendLeaderAtkPct', 'sub_leader_def_pct': 'friendLeaderDefPct'}
MANUAL_FIELDS = {
    'postSupportAtkPct', 'postSupportDefPct', 'saSupportAtkPct', 'saSupportDefPct',
    'activeSupportAtkPct', 'activeSupportDefPct', 'domainSupportAtkPct', 'domainSupportDefPct',
    'supportAtkPct', 'supportDefPct', 'itemAtkPct', 'itemDefPct', 'itemDrPct', 'enemyDefDownPct', 'enemyCritDefIgnorePct',
}
DAMAGE_FIELDS = {'bossMapId', 'battleNumber', 'phaseNumber', 'enemyAttackPanel', 'enemyBaseNormalAtk', 'enemyBaseSuperAtk', 'enemySuperAtkRaisePct', 'enemyHasSuperedThisTurn', 'enemyMechanismBoostPcts', 'enemyPropType', 'enemyAttackType', 'enemyCritical', 'mode'}
BOSS_FOCUSES = {'taken', 'dealt'}
# 未指定伤害方向时按承伤求值。
DEFAULT_DAMAGE_MODE = 'TAKEN'

# 注册名与每轮独立成功计数共用同一键。
PANEL_TOOL = 'calc_card_panel'
DAMAGE_TOOL = 'calc_battle_damage'
MAX_PANEL_CALLS_PER_TURN = 2
MAX_DAMAGE_CALLS_PER_TURN = 2


class CalcPanelParameters(ToolParameters):
    """仅声明用户选择的条件，未指定的默认值由求值服务解析。"""

    patch_previous: bool = False
    primary_super_skill_id: Annotated[int | None, Field(ge=1, description='选用协同/联动/条件必杀作为首动主必杀时传入其 skillId（来自 get_card_detail.extraSupers）')] = None
    clear_boss: bool = Field(default=False, description='仅沿用上轮卡片条件、清除上轮 Boss 承伤/伤害条件时传 true')
    card_id: Annotated[int | None, Field(ge=1)] = None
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
    boss_map_id: int | None = None
    enemy_attack_panel: float | None = None
    enemy_prop_type: str | None = None
    enemy_attack_type: Literal['NORMAL', 'SUPER'] | None = None
    enemy_critical: bool | None = None
    display_focus: Literal['taken', 'defense', 'attack', 'dealt', 'both'] | None = Field(default=None, description='卡片展示焦点：问抗伤/吃必杀传 taken，问防御/站位传 defense，问输出传 attack，问打Boss伤害传 dealt，全面看面板传 both')
    boss_name: str | None = None
    battle_number: int | None = None
    phase_number: int | None = None
    enemy_base_normal_atk: float | None = None
    enemy_base_super_atk: float | None = None
    enemy_super_atk_raise_pct: float | None = None
    enemy_has_supered_this_turn: bool | None = None
    enemy_mechanism_boost_pcts: list[float] | None = None


class CalcDamageParameters(ToolParameters):
    """我方造成伤害与防御承受伤害结算入参。"""

    mode: Literal["DEALT", "TAKEN", "BOTH"] = "TAKEN"
    card_id: Annotated[int | None, Field(ge=1)] = None
    player_prop_type: Annotated[str | None, Field(min_length=1, max_length=16)] = None
    enemy_prop_type: Annotated[str | None, Field(min_length=1, max_length=16)] = None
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


class DokkanCalcOutput(BaseModel):
    ok: bool
    data: dict[str, Any] | None = None
    parameters: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None


def _merge_effects(payload: dict[str, Any], changes: dict[str, Any]) -> None:
    """按效果 ID 合并开关；本次切换时撤销旧的相反选择。"""
    enabled = 'enabledEffectIds'
    disabled = 'disabledEffectIds'
    if enabled in changes or disabled in changes:
        switches: dict[str, bool] = {}
        for source in (payload, changes):
            for key in (enabled, disabled):
                ids = source.get(key)
                if not ids:
                    continue
                for effect_id in ids:
                    switches[effect_id] = key == enabled
        entries = switches.items()
        for key in (enabled, disabled):
            if key in payload or key in changes:
                changes[key] = [effect_id for effect_id, active in entries if active == (key == enabled)]
    if 'effectStacks' in changes:
        previous = payload.get('effectStacks')
        if previous is None:
            previous = {}
        changes['effectStacks'] = {**previous, **changes['effectStacks']}


def _should_inherit_previous(parameters: CalcPanelParameters, previous: dict[str, JsonValue] | None) -> bool:
    """换卡时同时重置卡片和 Boss 条件。"""
    if not parameters.patch_previous or not previous:
        return False
    previous_id = previous.get('cardId')
    return parameters.card_id is None or previous_id is None or parameters.card_id == previous_id


def _has_boss_input(parameters: CalcPanelParameters, changes: dict[str, Any]) -> bool:
    """按键判断，保留显式关闭暴击等操作。"""
    if parameters.boss_name:
        return True
    no_damage_fields = DAMAGE_FIELDS.isdisjoint(changes)
    return not no_damage_fields


def _is_switching_boss(previous: Any, updates: dict[str, Any]) -> bool:
    """仅在新旧关卡均已指定时判断切换。"""
    has_previous = isinstance(previous, dict)
    if not has_previous:
        return False
    old_map = previous.get('bossMapId')
    new_map = updates.get('bossMapId')
    return old_map is not None and new_map is not None and old_map != new_map


def _merge_panel_group(payload: dict[str, Any], changes: dict[str, Any], group: str, keys: set[str]) -> None:
    """仅在本次提供组内字段时合并底稿，避免生成空对象。"""
    updates = {}
    for key in keys:
        if key in changes:
            updates[key] = changes.pop(key)
    if not updates:
        return
    previous = payload.get(group)
    if group == 'damageCheck':
        switching = _is_switching_boss(previous, updates)
        if switching:
            previous = None
    merged = {**(previous or {}), **updates}
    if group == 'damageCheck':
        merged.setdefault('mode', DEFAULT_DAMAGE_MODE)
    payload[group] = merged


def _apply_sa_default(payload: dict[str, Any], changes: dict[str, Any]) -> None:
    """潜能档位变化时仅联动默认节点，保留自定义值。"""
    if 'potentialPercent' not in changes or 'saBoostNodes' in changes:
        return
    old_percent = payload.get('potentialPercent')
    old_nodes = payload.get('saBoostNodes')
    old_default = None
    if old_percent is not None:
        old_default = DEFAULT_SA_NODES.get(old_percent)
    if old_percent == changes['potentialPercent'] or (old_nodes is not None and old_nodes != old_default):
        return
    nodes = DEFAULT_SA_NODES.get(changes['potentialPercent'])
    if nodes is not None:
        changes['saBoostNodes'] = nodes


def _build_panel_payload(parameters: CalcPanelParameters, previous: dict[str, JsonValue] | None = None) -> dict[str, Any]:
    """从语义底稿生成独立请求，保留显式零值、空列表和 False。"""
    excluded = {'patch_previous', 'display_focus', 'boss_name', 'clear_boss'}
    fields = parameters.model_dump(exclude_none=True, exclude=excluded)
    changes = {}
    entries = fields.items()
    for name, value in entries:
        key = LEADER_KEYS.get(name)
        if key is None:
            key = to_camel(name)
        changes[key] = value
    payload: dict[str, Any] = {}
    inherited = _should_inherit_previous(parameters, previous)
    if inherited and previous is not None:
        payload = deepcopy(previous)
        has_boss_input = _has_boss_input(parameters, changes)
        keep_boss = not parameters.clear_boss and (has_boss_input or parameters.display_focus in BOSS_FOCUSES)
        if not keep_boss:
            payload.pop('damageCheck', None)
        _merge_effects(payload, changes)
    # 在覆盖旧潜能前判断节点来源，并把分组字段移出顶层。
    _apply_sa_default(payload, changes)
    _merge_panel_group(payload, changes, 'manualAdjustments', MANUAL_FIELDS)
    _merge_panel_group(payload, changes, 'damageCheck', DAMAGE_FIELDS)
    payload.update(changes)
    # 精确选择优先，避免旧预设和精确列表同时参与求值。
    if parameters.active_link_ids is not None:
        payload.pop('linkPreset', None)
    elif parameters.link_preset is not None:
        payload.pop('activeLinkIds', None)
    return payload


def context_display_focus(parameters: CalcPanelParameters, data: dict[str, Any]) -> str:
    if parameters.display_focus:
        return parameters.display_focus
    damage = data.get('damageResult')
    mode = None
    damage_is_dict = isinstance(damage, dict)
    if damage_is_dict:
        mode = damage.get('mode')
    if mode == 'TAKEN':
        return 'taken'
    if mode == 'DEALT':
        return 'dealt'
    return 'both'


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


def _panel_output(model: Any, context: RunContext, parameters: CalcPanelParameters) -> DokkanCalcOutput:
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
            display_focus = context_display_focus(parameters, data)
            data['displayFocus'] = display_focus
            damage_check = state.get('damageCheck')
            memory = context.working_memory
            has_damage = isinstance(damage_check, dict)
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
    """创建面板计算与伤害/承伤计算两个确定性工具，并内置单轮调用次数熔断防止死循环。"""

    async def calc_card_panel(parameters: CalcPanelParameters, context: RunContext) -> DokkanCalcOutput:
        """基于当前会话条件求值，不把底层面板请求当作下轮输入。"""
        counts = context.tool_success_counts
        used_count = counts.get(PANEL_TOOL, 0)
        if used_count >= MAX_PANEL_CALLS_PER_TURN:
            blocked = DokkanCalcOutput(ok=False, error_code="CALC_LIMIT_REACHED", error_message="本轮已完成面板计算（单次结果已包含动前/动后防与回合多动），请直接基于已有结果向用户作答，不要继续重复调用。")
            return blocked
        memory = context.working_memory
        previous = context.calc_state
        if memory.card_calc_states:
            previous = memory.card_calc_state(parameters.card_id)
            plan = context.routing_plan
            allow_boss = plan is None or plan.memory_slice.include_active_boss
            if allow_boss and previous is not None and memory.active_boss is not None:
                previous['damageCheck'] = memory.active_boss.damage_check
        payload = _build_panel_payload(parameters, previous)
        if 'cardId' not in payload:
            missing = DokkanCalcOutput(ok=False, error_code='MISSING_CARD_ID', error_message='首次计算或没有可沿用的卡片时必须提供 card_id。')
            return missing
        try:
            model = await client.post(EVALUATE_PATH, payload)
        except DokkanWebError as error:
            failed = DokkanCalcOutput(ok=False, error_code=error.code, error_message=error.message)
            return failed
        output = _panel_output(model, context, parameters)
        if not output.ok:
            return output
        counts[PANEL_TOOL] = used_count + 1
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
            failed = DokkanCalcOutput(ok=False, error_code=error.code, error_message=error.message)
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
    tool_panel = FunctionTool(name=PANEL_TOOL, description=panel_desc, parameters=CalcPanelParameters, output=DokkanCalcOutput, handler=calc_card_panel)
    tool_damage = FunctionTool(name=DAMAGE_TOOL, description=damage_desc, parameters=CalcDamageParameters, output=DokkanCalcOutput, handler=calc_battle_damage)
    return tool_panel, tool_damage
