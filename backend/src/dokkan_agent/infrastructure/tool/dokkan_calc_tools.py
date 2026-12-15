"""dokkan-web 确定性数值计算工具：面板/多动计算与伤害/承伤结算。"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.tool.function_tool import ExecutableTool, FunctionTool, ToolParameters
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient, DokkanWebError


class CalcPanelParameters(ToolParameters):
    """卡片面板与回合多动计算入参（百分比按百分数传入，如 220 表示 +220%）。"""

    card_id: Annotated[int | None, Field(ge=1)] = None
    state_key: Literal["base", "eza", "seza"] | None = None
    potential_percent: Annotated[int, Field(ge=0, le=100)] = 100
    leader_atk_pct: float = 220.0
    sub_leader_atk_pct: float = 220.0
    leader_def_pct: float = 220.0
    sub_leader_def_pct: float = 220.0
    start_passive_atk_pct: float = 0.0
    start_passive_def_pct: float = 0.0
    pre_action_only_def_pcts: list[float] | None = None
    action_passive_atk_pct: float = 0.0
    single_attack_only_atk_pcts: list[float] | None = None
    action_passive_def_pct: float = 0.0
    link_atk_pct: float = 0.0
    link_def_pct: float = 0.0
    ki_multiplier_pct: float | None = None
    sa_base_multiplier_pct: float | None = None
    sa_atk_temp_pct: float | None = None
    sa_def_temp_pct: float | None = None
    sa_stack_count: Annotated[int, Field(ge=0, le=50)] = 0
    follow_up_sa_base_multiplier_pct: float | None = None
    follow_up_sa_temp_atk_pct: float | None = None
    follow_up_sa_def_pct: float | None = None
    guaranteed_follow_up_supers: Annotated[int, Field(ge=0, le=10)] = 0
    prob_follow_up_supers: Annotated[int, Field(ge=0, le=10)] = 0
    potential_aa_level: Annotated[int, Field(ge=0, le=32)] = 0
    domain_atk_pct: float = 0.0
    domain_def_pct: float = 0.0
    counter_multiplier: float | None = None
    counter_count: Annotated[int, Field(ge=0, le=20)] = 0
    extra_params: dict[str, Any] | None = None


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


class DokkanCalcOutput(BaseModel):
    ok: bool
    data: dict[str, Any] | None = None
    parameters: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None


def _non_zero_list(value: float) -> list[float]:
    if value:
        return [value]
    return []


def _build_panel_payload(parameters: CalcPanelParameters) -> dict[str, Any]:
    start_atk = _non_zero_list(parameters.start_passive_atk_pct)
    start_def = _non_zero_list(parameters.start_passive_def_pct)
    when_atk = _non_zero_list(parameters.action_passive_atk_pct)
    when_def = _non_zero_list(parameters.action_passive_def_pct)
    link_atk = _non_zero_list(parameters.link_atk_pct)
    link_def = _non_zero_list(parameters.link_def_pct)
    payload: dict[str, Any] = {
        "potentialPercent": parameters.potential_percent,
        "leaderAtkPct": parameters.leader_atk_pct,
        "friendLeaderAtkPct": parameters.sub_leader_atk_pct,
        "leaderDefPct": parameters.leader_def_pct,
        "friendLeaderDefPct": parameters.sub_leader_def_pct,
        "startOfTurnAtkPcts": start_atk,
        "startOfTurnDefPcts": start_def,
        "whenAttackingAtkPcts": when_atk,
        "whenAttackingDefPcts": when_def,
        "linkAtkPcts": link_atk,
        "linkDefPcts": link_def,
        "domainAtkPct": parameters.domain_atk_pct,
        "domainDefPct": parameters.domain_def_pct,
    }
    if parameters.ki_multiplier_pct is not None:
        payload["kiMultiplierPct"] = parameters.ki_multiplier_pct
    if parameters.sa_base_multiplier_pct is not None:
        payload["saBaseMultiplierPct"] = parameters.sa_base_multiplier_pct
    if parameters.sa_atk_temp_pct is not None:
        payload["saTempAtkPct"] = parameters.sa_atk_temp_pct
    if parameters.sa_def_temp_pct is not None:
        sa_def = _non_zero_list(parameters.sa_def_temp_pct)
        payload["saDefBoostPcts"] = sa_def
    if parameters.sa_stack_count > 0:
        payload["saStackCount"] = parameters.sa_stack_count
    if parameters.card_id is not None:
        payload["cardId"] = parameters.card_id
    if parameters.pre_action_only_def_pcts is not None:
        payload["preActionOnlyDefPcts"] = parameters.pre_action_only_def_pcts
    if parameters.single_attack_only_atk_pcts is not None:
        payload["singleAttackOnlyAtkPcts"] = parameters.single_attack_only_atk_pcts
    if parameters.state_key is not None:
        payload["stateKey"] = parameters.state_key
    turn_config = _build_turn_config(parameters)
    if turn_config is not None:
        payload["turnConfig"] = turn_config
    if parameters.extra_params:
        payload.update(parameters.extra_params)
    return payload


def _build_turn_config(parameters: CalcPanelParameters) -> dict[str, Any] | None:
    has_follow_ups = (
        parameters.guaranteed_follow_up_supers > 0
        or parameters.prob_follow_up_supers > 0
        or parameters.potential_aa_level > 0
        or parameters.counter_count > 0
    )
    if not has_follow_ups:
        return None
    follow_ups: list[dict[str, Any]] = []
    if parameters.guaranteed_follow_up_supers > 0:
        guaranteed_slot = {
            "triggerChancePct": 100,
            "superChancePct": 100,
            "count": parameters.guaranteed_follow_up_supers,
        }
        follow_ups.append(guaranteed_slot)
    if parameters.prob_follow_up_supers > 0:
        prob_slot = {
            "triggerChancePct": 70,
            "superChancePct": 70,
            "count": parameters.prob_follow_up_supers,
        }
        follow_ups.append(prob_slot)
    config: dict[str, Any] = {
        "enabled": True,
        "passiveFollowUps": follow_ups,
        "potentialAaLevel": parameters.potential_aa_level,
        "normalCounterCount": parameters.counter_count,
    }
    if parameters.sa_def_temp_pct is not None:
        config["primarySaDefRaisePct"] = parameters.sa_def_temp_pct
    if parameters.follow_up_sa_def_pct is not None:
        config["followUpSaDefRaisePct"] = parameters.follow_up_sa_def_pct
    if parameters.follow_up_sa_base_multiplier_pct is not None:
        config["followUpSaBaseMultiplierPct"] = parameters.follow_up_sa_base_multiplier_pct
    if parameters.follow_up_sa_temp_atk_pct is not None:
        config["followUpSaTempAtkPct"] = parameters.follow_up_sa_temp_atk_pct
    return config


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


MAX_PANEL_CALLS_PER_TURN = 2
MAX_DAMAGE_CALLS_PER_TURN = 2


def create_dokkan_calc_tools(client: DokkanWebClient) -> tuple[ExecutableTool, ...]:
    """创建面板计算与伤害/承伤计算两个确定性工具，并内置单轮调用次数熔断防止死循环。"""
    panel_counts: dict[int, int] = {}
    damage_counts: dict[int, int] = {}

    async def calc_card_panel(parameters: CalcPanelParameters, context: RunContext) -> DokkanCalcOutput:
        ctx_key = id(context)
        used_count = panel_counts.get(ctx_key, 0)
        if used_count >= MAX_PANEL_CALLS_PER_TURN:
            blocked = DokkanCalcOutput(ok=False, error_code="CALC_LIMIT_REACHED", error_message="本轮已完成面板计算（单次结果已包含动前/动后防与回合多动），请直接基于已有结果向用户作答，不要继续重复调用。")
            return blocked
        payload = _build_panel_payload(parameters)
        try:
            model = await client.post("/calc/panel", payload)
        except DokkanWebError as error:
            failed = DokkanCalcOutput(ok=False, error_code=error.code, error_message=error.message)
            return failed
        size = len(panel_counts)
        if size > 256:
            panel_counts.clear()
        panel_counts[ctx_key] = used_count + 1
        is_dict = isinstance(model, dict)
        data = model if is_dict else {"result": model}
        output = DokkanCalcOutput(ok=True, data=data, parameters=payload)
        return output

    async def calc_battle_damage(parameters: CalcDamageParameters, context: RunContext) -> DokkanCalcOutput:
        ctx_key = id(context)
        used_count = damage_counts.get(ctx_key, 0)
        if used_count >= MAX_DAMAGE_CALLS_PER_TURN:
            blocked = DokkanCalcOutput(ok=False, error_code="CALC_LIMIT_REACHED", error_message="本轮已完成伤害/承伤计算，请直接基于已有结果向用户作答，不要继续重复调用。")
            return blocked
        payload = _build_damage_payload(parameters)
        try:
            model = await client.post("/calc/damage", payload)
        except DokkanWebError as error:
            failed = DokkanCalcOutput(ok=False, error_code=error.code, error_message=error.message)
            return failed
        size = len(damage_counts)
        if size > 256:
            damage_counts.clear()
        damage_counts[ctx_key] = used_count + 1
        is_dict = isinstance(model, dict)
        data = model if is_dict else {"result": model}
        output = DokkanCalcOutput(ok=True, data=data)
        return output

    panel_desc = (
        "调用 dokkan-web 面板引擎，单次调用即可一次性返回单发攻击面板、全克/暴击等效、回合多动/反击总和以及动前/动前受击/动后保底/动后极限四档防御。"
        "普通测算每轮只调用 1 次即可，严禁为拆分动前/动后或追击而反复调用。"
    )
    damage_desc = (
        "调用 dokkan-web 伤害引擎，单次调用即可同时计算我方造成伤害、动前承受伤害（pre_action_defense_panel）与动后承受伤害（player_defense_panel）。"
        "每轮通常只需调用 1 次，禁止反复重试。"
    )
    tool_panel = FunctionTool(name="calc_card_panel", description=panel_desc, parameters=CalcPanelParameters, output=DokkanCalcOutput, handler=calc_card_panel)
    tool_damage = FunctionTool(name="calc_battle_damage", description=damage_desc, parameters=CalcDamageParameters, output=DokkanCalcOutput, handler=calc_battle_damage)
    return tool_panel, tool_damage
