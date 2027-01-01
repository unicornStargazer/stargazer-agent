"""静态注册、输入/输出校验、按需披露和各类工具预算的可观测行为。"""
import json
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, create_autospec

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.runtime.hooks import run_pre_tool_hooks
from dokkan_agent.application.runtime.intent_router import IntentRouter
from dokkan_agent.application.runtime.scenario_compiler import ScenarioCompiler
from dokkan_agent.application.skill.service import SkillService
from dokkan_agent.application.tool.function_tool import FunctionTool, ToolParameters
from dokkan_agent.application.tool.registry import ToolRegistry, serialize_tool_result
from dokkan_agent.domain.agent.budget import BudgetExceeded, RunBudget, RunLimits
from dokkan_agent.domain.tool.models import JsonValue, ToolCall, ToolErrorCode
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient, DokkanWebError, _unpack
from dokkan_agent.infrastructure.dokkan.mappers import summarize_challenge_map
from dokkan_agent.infrastructure.skill.filesystem_catalog import FilesystemSkillCatalog
from dokkan_agent.infrastructure.tool.dokkan_calc_tools import (
    CalcDamageParameters,
    CalcPanelParameters,
    create_dokkan_calc_tools,
)
from dokkan_agent.infrastructure.tool.dokkan_tools import (
    GetCardDetailParameters,
    create_dokkan_query_tools,
)
from dokkan_agent.infrastructure.tool.echo_tool import create_echo_tool
from dokkan_agent.infrastructure.tool.skill_tools import create_skill_tools


@pytest.fixture
def tools(skill_directory: Path) -> ToolRegistry:
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    skill_service = SkillService(catalog)
    skill_tools = create_skill_tools(skill_service)
    echo_tool = create_echo_tool()
    tool_registry = ToolRegistry((*skill_tools, echo_tool))
    return tool_registry


@pytest.mark.parametrize('arguments', ['not json', '"string"', '[]', '{"text":1}', '{"text":"a","text":"b"}', '{"text":"a","extra":true}', '{"text":NaN}', '{"text":""}'])
async def test_invalid_tool_arguments_are_safe_and_counted(tools: ToolRegistry, arguments: str) -> None:
    run_limits = RunLimits()
    run_budget = RunBudget(run_limits)
    context = RunContext(run_budget)
    tool_call = ToolCall('id1', 'echo_text', arguments)
    result = await tools.execute(tool_call, context)
    assert result.error and result.error.code == ToolErrorCode.INVALID_ARGUMENTS
    assert context.budget.tool_executions == 1


async def test_only_registered_tools_execute(tools: ToolRegistry) -> None:
    run_limits = RunLimits()
    run_budget = RunBudget(run_limits)
    context = RunContext(run_budget)
    tool_call = ToolCall('id1', 'Bash', '{}')
    result = await tools.execute(tool_call, context)
    assert result.error and result.error.code == ToolErrorCode.UNKNOWN_TOOL
    tool_call_2 = ToolCall('id2', 'echo_text', '{"text":"你好"}')
    result = await tools.execute(tool_call_2, context)
    assert result.payload == {'text': '你好'}


async def test_activation_and_resource_deduplication(tools: ToolRegistry) -> None:
    run_limits = RunLimits()
    run_budget = RunBudget(run_limits)
    context = RunContext(run_budget)
    activate = ToolCall('a', 'activate_skill', '{"name":"analysis-test"}')
    read = ToolCall('b', 'read_skill_resource', '{"name":"analysis-test","relative_path":"references/selected.md"}')
    not_active = await tools.execute(read, context)
    assert not_active.error and not_active.error.code == ToolErrorCode.SKILL_NOT_ACTIVE
    execution_result = await tools.execute(activate, context)
    serialized_result = serialize_tool_result(execution_result)
    assert 'ANALYSIS_BODY' in serialized_result
    execution_result_2 = await tools.execute(activate, context)
    repeated = serialize_tool_result(execution_result_2)
    assert '"already_active":true' in repeated and 'ANALYSIS_BODY' not in repeated
    execution_result_3 = await tools.execute(read, context)
    serialized_result_2 = serialize_tool_result(execution_result_3)
    assert 'SELECTED_RESOURCE' in serialized_result_2
    execution_result_4 = await tools.execute(read, context)
    repeated_resource = serialize_tool_result(execution_result_4)
    assert '"already_loaded":true' in repeated_resource and 'SELECTED_RESOURCE' not in repeated_resource
    assert context.budget.activated_skills == 1
    assert context.budget.resource_reads == 3


async def test_resource_limit_returns_error_without_partial_content(skill_directory: Path) -> None:
    path = skill_directory / 'analysis-test/references/selected.md'
    path.write_text('secret-long-resource' * 100, encoding='utf-8')
    catalog = FilesystemSkillCatalog.discover(skill_directory)
    skill_service = SkillService(catalog)
    skill_tools = create_skill_tools(skill_service)
    registry = ToolRegistry(skill_tools)
    run_limits = RunLimits(max_resource_characters=10)
    run_budget = RunBudget(run_limits)
    context = RunContext(run_budget)
    tool_call = ToolCall('a', 'activate_skill', '{"name":"analysis-test"}')
    await registry.execute(tool_call, context)
    tool_call_2 = ToolCall('b', 'read_skill_resource', '{"name":"analysis-test","relative_path":"references/selected.md"}')
    result = await registry.execute(tool_call_2, context)
    assert result.error and result.error.code == ToolErrorCode.RESOURCE_TOO_LARGE
    serialized_result = serialize_tool_result(result)
    assert 'secret-long-resource' not in serialized_result
    assert context.loaded_resources == {}


@pytest.mark.parametrize('budget', ['tools', 'disclosure', 'activations', 'reads'])
async def test_hard_budgets_abort_instead_of_becoming_recoverable_errors(tools: ToolRegistry, budget: str) -> None:
    if budget == 'tools':
        selected_value = RunLimits(max_tool_executions=1)
    else:
        selected_value = RunLimits()
    limits = selected_value
    if budget == 'disclosure':
        limits = RunLimits(max_disclosure_characters=1)
    elif budget == 'activations':
        limits = RunLimits(max_activated_skills=1)
    elif budget == 'reads':
        limits = RunLimits(max_resource_reads=1)
    run_budget = RunBudget(limits)
    context = RunContext(run_budget)
    first = ToolCall('a', 'activate_skill', '{"name":"analysis-test"}')
    if budget == 'disclosure':
        expected_error = pytest.raises(BudgetExceeded)
        with expected_error:
            await tools.execute(first, context)
        return
    await tools.execute(first, context)
    second = ToolCall('b', 'activate_skill', '{"name":"mechanics-test"}')
    if budget == 'reads':
        second = ToolCall('b', 'read_skill_resource', '{"name":"analysis-test","relative_path":"references/selected.md"}')
        await tools.execute(second, context)
    expected_error_2 = pytest.raises(BudgetExceeded)
    with expected_error_2:
        await tools.execute(second, context)


@pytest.mark.parametrize('invalid_instance', [False, True])
async def test_broken_tool_output_is_not_reported_as_invalid_user_arguments(invalid_instance: bool) -> None:

    class Parameters(ToolParameters):
        text: str

    class Output(BaseModel):
        text: str

    async def broken(parameters: Parameters, context: RunContext) -> Output:
        if invalid_instance:
            model_construct = Output.model_construct(text=123)
            return model_construct
        typed_value = cast(Output, {'text': 123})
        return typed_value
    tool = FunctionTool(name='broken', description='仅用于测试错误输出', parameters=Parameters, output=Output, handler=broken)
    tool_registry = ToolRegistry([tool])
    tool_call = ToolCall('a', 'broken', '{"text":"valid"}')
    run_limits = RunLimits()
    run_budget = RunBudget(run_limits)
    run_context = RunContext(run_budget)
    result = await tool_registry.execute(tool_call, run_context)
    assert result.error and result.error.code == ToolErrorCode.EXECUTION_FAILED


def test_clarification_supports_multiple_selection_mode() -> None:
    from dokkan_agent.application.runtime.runner import _extract_clarification
    from dokkan_agent.infrastructure.tool.clarification_tool import AskClarificationParameters

    raw_payload = {
        'title': '选择面板条件',
        'question': '启用哪些被动？',
        'options': [{'label': '第 1-3 回合', 'reply_text': '前置防御 +100%', 'exclusive_group': '回合窗口'}, {'label': '第 4 回合起', 'reply_text': '永久防御 +150%', 'exclusive_group': '回合窗口'}],
        'selection_mode': 'multiple',
    }
    parameters = AskClarificationParameters.model_validate(raw_payload)
    serialized_parameters = parameters.model_dump()
    event = _extract_clarification(serialized_parameters)

    assert event is not None
    assert event.selection_mode == 'multiple'
    assert event.options[0].exclusive_group == '回合窗口'
    raw_entries = raw_payload.items()
    legacy_payload = {key: value for key, value in raw_entries if key != 'selection_mode'}
    legacy_event = _extract_clarification(legacy_payload)
    assert legacy_event is not None
    assert legacy_event.selection_mode == 'single'


def test_clarification_sse_preserves_selection_mode() -> None:
    from dokkan_agent.interfaces.http.sse import ClarificationEvent, encode_event

    event_payload = {
        'title': '选择 Boss 机制',
        'question': '启用哪些机制？',
        'options': [{'label': '攻击提升', 'replyText': '+30% ATK', 'description': '按阶段机制叠加', 'exclusiveGroup': '攻击阶段'}],
        'selectionMode': 'multiple',
    }
    event = ClarificationEvent.model_validate(event_payload)
    encoded_event = encode_event(event)

    assert b'"selectionMode":"multiple"' in encoded_event
    expected_group = '"exclusiveGroup":"攻击阶段"'.encode()
    assert expected_group in encoded_event


def test_panel_calculation_emits_structured_result_card_data() -> None:
    from dokkan_agent.application.runtime.runner import _calculation_result_event
    from dokkan_agent.domain.tool.models import ToolCall, ToolResult

    call = ToolCall('panel-1', 'calc_card_panel', '{"card_id":42,"potential_percent":100}')
    tool_payload: dict[str, JsonValue] = {'ok': True, 'data': {'attackResult': {'finalValue': 123456}, 'defenseBreakdown': {'preAction': {'finalValue': 654321}}}, 'parameters': {'potentialPercent': 100, 'leaderAtkPct': 200}}
    result = ToolResult('panel-1', 'calc_card_panel', payload=tool_payload)
    event = _calculation_result_event(call, result)

    assert event is not None
    assert event.calculation_type == 'panel'
    assert event.data['attackResult'] == {'finalValue': 123456}
    assert event.parameters['potentialPercent'] == 100
    assert event.parameters['leaderAtkPct'] == 200


def test_panel_calculation_sse_event_uses_frontend_card_contract() -> None:
    from dokkan_agent.interfaces.http.sse import CalculationResultEvent, encode_event

    event_payload = {
        'calculationType': 'panel',
        'data': {'attackResult': {'finalValue': 123456}, 'combatSnapshot': {'slot1Verdict': 'risk'}},
        'parameters': {'potentialPercent': 100},
    }
    event = CalculationResultEvent.model_validate(event_payload)
    encoded_event = encode_event(event)

    assert b'event: calculation_result' in encoded_event
    assert b'"calculationType":"panel"' in encoded_event
    assert b'"finalValue":123456' in encoded_event
    assert b'"combatSnapshot":{"slot1Verdict":"risk"}' in encoded_event
    assert b'"parameters":{"potentialPercent":100}' in encoded_event


@pytest.fixture
def dokkan() -> tuple[ToolRegistry, RunContext, AsyncMock]:
    client = create_autospec(DokkanWebClient, instance=True)
    queries = create_dokkan_query_tools(client)
    calculations = create_dokkan_calc_tools(client)
    registry = ToolRegistry((*queries, *calculations))
    limits = RunLimits()
    budget = RunBudget(limits)
    context = RunContext(budget)
    return registry, context, client.post


type DokkanFixture = tuple[ToolRegistry, RunContext, AsyncMock]


def _mapping(value: JsonValue) -> dict[str, JsonValue]:
    match value:
        case dict():
            return value
        case _:
            raise AssertionError('工具响应缺少对象')

async def invoke(dokkan: DokkanFixture, name: str, arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
    registry, context, _ = dokkan
    raw = json.dumps(arguments)
    call = ToolCall(name, name, raw)
    result = await registry.execute(call, context)
    assert result.error is None
    match result.payload:
        case dict() as payload:
            return payload
        case _:
            raise AssertionError('工具未返回结构化结果')


async def test_resolve_preserves_hints_and_profile_including_empty_forms(dokkan: DokkanFixture) -> None:
    _, _, post = dokkan
    candidate = {'cardId': 42, 'aliases': ['小空'], 'highestStateKey': 'eza', 'baseForm': False, 'baseCardId': 41, 'matchScore': 90}
    metadata = {'parsedHints': {'rarity': 'LR'}, 'exactMatch': False, 'total': 1}
    post.return_value = {**metadata, 'items': [{**candidate, 'internal': 'omit'}]}
    search = await invoke(dokkan, 'search_cards', {'keyword': 'LR 小空'})
    post.assert_awaited_once_with('/agent/cards/resolve', {'query': 'LR 小空', 'includeTransformedForms': True, 'limit': 8})
    assert search['data'] == {**metadata, 'items': [candidate]}
    effect = {'effectId': 'hit', 'defaultEnabled': False, 'needsClarification': True, 'clarificationGroup': 'phase', 'stacking': {'max': 3}}
    profile = {
        'cardId': 42, 'rarity': 'LR', 'highestStateKey': 'eza', 'forms': [], 'passiveEffects': [effect],
        'turnPhases': [{'turnPhaseKey': 'early'}], 'antiSuperCountermeasures': ['dodge'], 'links': [{'linkId': 1}],
        'linkPresets': {'FULL': [1]}, 'domains': [], 'normalCounters': [], 'primarySuper': {'ki': 18}, 'followUpSuper': {'ki': 12},
    }
    post.return_value = profile
    detail = await invoke(dokkan, 'get_card_detail', {'card_id': 42, 'state_key': 'eza'})
    post.assert_awaited_with('/agent/cards/calc-profile', {'cardId': 42, 'stateKey': 'eza'})
    assert detail['data'] == profile


async def test_empty_resolve_does_not_retry_or_drop_filters(dokkan: DokkanFixture) -> None:
    _, _, post = dokkan
    post.return_value = {'items': [], 'total': 0, 'exactMatch': False, 'parsedHints': {}}
    arguments: dict[str, JsonValue] = {'query': '原词', 'prop_type': 'AGL', 'rarity': 'LR', 'category_id': 7, 'include_transformed_forms': False, 'page_size': 3}
    expected = {'query': '原词', 'propType': 'AGL', 'rarity': 'LR', 'categoryId': 7, 'includeTransformedForms': False, 'limit': 3}
    output = await invoke(dokkan, 'search_cards', arguments)
    post.assert_awaited_once_with('/agent/cards/resolve', expected)
    assert output['data'] == post.return_value


@pytest.mark.parametrize(('percent', 'nodes'), [(0, 0), (55, 6), (100, 15)])
async def test_new_card_uses_semantic_defaults_not_previous_conditions(dokkan: DokkanFixture, percent: int, nodes: int) -> None:
    _, context, post = dokkan
    context.calc_state = {'cardId': 1, 'enabledEffectIds': ['old']}
    expected = {'cardId': 42, 'potentialPercent': percent, 'saBoostNodes': nodes}
    translated = {**expected, 'leaderAtkPct': 220, 'friendLeaderAtkPct': 220, 'leaderDefPct': 220, 'friendLeaderDefPct': 220, 'startOfTurnDefPcts': []}
    post.return_value = {'semanticRequest': {**expected, 'ki': 24}, 'translatedPanelRequest': translated, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    output = await invoke(dokkan, 'calc_card_panel', {'card_id': 42, 'potential_percent': percent})
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)
    assert output['parameters'] == translated
    assert context.calc_state == {**expected, 'ki': 24}


async def test_panel_maps_orbs_domains_and_potential(dokkan: DokkanFixture) -> None:
    """校验技能玉、领域与潜力字段映射。"""
    _, _, post = dokkan
    arguments: dict[str, JsonValue] = {
        'card_id': 42,
        'skill_orb_atk': 900, 'skill_orb_def': 400, 'active_domain_ids': [7],
        'potential_aa_level': 12, 'potential_crit_level': 15,
    }
    expected = {
        'cardId': 42, 'skillOrbAtk': 900, 'skillOrbDef': 400, 'activeDomainIds': [7],
        'potentialAaLevel': 12, 'potentialCritLevel': 15,
    }
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    await invoke(dokkan, 'calc_card_panel', arguments)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)


async def test_panel_maps_all_support_groups(dokkan: DokkanFixture) -> None:
    """校验五类队友辅助均进入手动调整。"""
    _, _, post = dokkan
    arguments: dict[str, JsonValue] = {
        'card_id': 42,
        'support_atk_pct': 1, 'support_def_pct': 2,
        'post_support_atk_pct': 3, 'post_support_def_pct': 4,
        'sa_support_atk_pct': 5, 'sa_support_def_pct': 6,
        'active_support_atk_pct': 7, 'active_support_def_pct': 8,
        'domain_support_atk_pct': 9, 'domain_support_def_pct': 10,
    }
    adjustments = {
        'supportAtkPct': 1, 'supportDefPct': 2,
        'postSupportAtkPct': 3, 'postSupportDefPct': 4,
        'saSupportAtkPct': 5, 'saSupportDefPct': 6,
        'activeSupportAtkPct': 7, 'activeSupportDefPct': 8,
        'domainSupportAtkPct': 9, 'domainSupportDefPct': 10,
    }
    expected = {'cardId': 42, 'manualAdjustments': adjustments}
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    await invoke(dokkan, 'calc_card_panel', arguments)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)


async def test_panel_groups_adjustments_and_damage_and_maps_friend_leader(dokkan: DokkanFixture) -> None:
    """校验完整求值请求，禁止分组字段重复出现在顶层。"""
    _, _, post = dokkan
    arguments: dict[str, JsonValue] = {
        'card_id': 42, 'sub_leader_atk_pct': 200, 'sub_leader_def_pct': 170,
        'support_atk_pct': 10, 'support_def_pct': 20, 'item_atk_pct': 30, 'item_def_pct': 40,
        'item_dr_pct': 0, 'enemy_def_down_pct': 50, 'enemy_crit_def_ignore_pct': 60,
        'boss_map_id': 7, 'enemy_attack_panel': 90000, 'enemy_prop_type': 'STR',
        'enemy_attack_type': 'SUPER', 'enemy_critical': False,
    }
    expected = {
        'cardId': 42, 'friendLeaderAtkPct': 200, 'friendLeaderDefPct': 170,
        'manualAdjustments': {
            'supportAtkPct': 10, 'supportDefPct': 20, 'itemAtkPct': 30, 'itemDefPct': 40,
            'itemDrPct': 0, 'enemyDefDownPct': 50, 'enemyCritDefIgnorePct': 60,
        },
        'damageCheck': {
            'mode': 'TAKEN', 'bossMapId': 7, 'enemyAttackPanel': 90000, 'enemyPropType': 'STR',
            'enemyAttackType': 'SUPER', 'enemyCritical': False,
        },
    }
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    await invoke(dokkan, 'calc_card_panel', arguments)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)


@pytest.mark.parametrize(('mode', 'expected_mode'), [(None, 'BOTH'), ('TAKEN', 'TAKEN')])
async def test_patch_merges_panel_groups(dokkan: DokkanFixture, mode: str | None, expected_mode: str) -> None:
    """分组合并保留未修改条件，允许显式覆盖模式和假值。"""
    _, context, post = dokkan
    context.calc_state = {
        'cardId': 42, 'manualAdjustments': {'itemDrPct': 30, 'supportAtkPct': 20},
        'damageCheck': {'mode': 'BOTH', 'bossMapId': 7, 'enemyCritical': True},
    }
    changes: dict[str, JsonValue] = {'patch_previous': True, 'item_dr_pct': 0, 'support_atk_pct': None, 'enemy_critical': False, 'mode': mode}
    expected = {
        'cardId': 42, 'manualAdjustments': {'itemDrPct': 0, 'supportAtkPct': 20},
        'damageCheck': {'mode': expected_mode, 'bossMapId': 7, 'enemyCritical': False},
    }
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    await invoke(dokkan, 'calc_card_panel', changes)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)


@pytest.mark.parametrize(('old_nodes', 'explicit', 'expected_nodes'), [(15, None, 6), (None, None, 6), (9, None, 9), (15, 0, 0)])
async def test_patch_potential_only_replaces_default_nodes(dokkan: DokkanFixture, old_nodes: int | None, explicit: int | None, expected_nodes: int) -> None:
    """从满破切换至 55% 时区分默认、缺失、自定义和显式节点。"""
    _, context, post = dokkan
    context.calc_state = {'cardId': 42, 'potentialPercent': 100}
    if old_nodes is not None:
        context.calc_state['saBoostNodes'] = old_nodes
    changes: dict[str, JsonValue] = {'patch_previous': True, 'potential_percent': 55}
    if explicit is not None:
        changes['sa_boost_nodes'] = explicit
    expected = {'cardId': 42, 'potentialPercent': 55, 'saBoostNodes': expected_nodes}
    changes['primary_super_skill_id'] = 77
    expected['primarySuperSkillId'] = 77
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    await invoke(dokkan, 'calc_card_panel', changes)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)


async def test_patch_merges_switches_stacks_and_replaces_link_selection(dokkan: DokkanFixture) -> None:
    _, context, post = dokkan
    context.calc_state = {
        'cardId': 42, 'activeLinkIds': [2], 'enabledEffectIds': ['keep', 'off'], 'disabledEffectIds': ['on'],
        'effectStacks': {'a': 1, 'b': 2}, 'includeActiveSkill': True, 'saBoostNodes': 15, 'ki': 24,
    }
    changes: dict[str, JsonValue] = {
        'patch_previous': True, 'link_preset': 'FULL', 'enabled_effect_ids': ['keep', 'on'], 'disabled_effect_ids': ['off'],
        'effect_stacks': {'a': 3}, 'include_active_skill': False, 'sa_boost_nodes': 0, 'ki': None,
    }
    expected = {
        'cardId': 42, 'linkPreset': 'FULL', 'enabledEffectIds': ['keep', 'on'], 'disabledEffectIds': ['off'],
        'effectStacks': {'a': 3, 'b': 2}, 'includeActiveSkill': False, 'saBoostNodes': 0, 'ki': 24,
    }
    response = {'translatedPanelRequest': {'cardId': 42}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    post.return_value = {**response, 'semanticRequest': expected}
    await invoke(dokkan, 'calc_card_panel', changes)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)
    exact = {**expected, 'activeLinkIds': []}
    del exact['linkPreset']
    post.return_value = {**response, 'semanticRequest': exact}
    await invoke(dokkan, 'calc_card_panel', {'patch_previous': True, 'active_link_ids': []})
    post.assert_awaited_with('/agent/calc/evaluate', exact)
    assert context.calc_state == exact


@pytest.mark.parametrize('patch', [False, True])
async def test_missing_card_never_calls_evaluate(dokkan: DokkanFixture, patch: bool) -> None:
    _, context, post = dokkan
    output = await invoke(dokkan, 'calc_card_panel', {'patch_previous': patch})
    assert output['ok'] is False and context.calc_state is None
    post.assert_not_awaited()


@pytest.mark.parametrize('failure', ['timeout', 'missing_snapshot', 'invalid_panel'])
async def test_failed_evaluate_keeps_previous_state_and_emits_no_card(dokkan: DokkanFixture, failure: str) -> None:
    from dokkan_agent.application.runtime.runner import _calculation_result_event

    registry, context, post = dokkan
    context.calc_state = {'cardId': 42, 'effectStacks': {'hit': 2}}
    if failure == 'timeout':
        post.side_effect = DokkanWebError('DOKKAN_TIMEOUT', 'timeout')
    elif failure == 'invalid_panel':
        post.return_value = {'semanticRequest': {'cardId': 42}, 'panelResult': {'turnSummary': {}}, 'translatedPanelRequest': {}, 'combatSnapshot': {}}
    else:
        post.return_value = {'semanticRequest': {'cardId': 43}, 'panelResult': {'attackResult': {}}, 'translatedPanelRequest': {}}
    call = ToolCall('failed', 'calc_card_panel', '{"patch_previous":true,"effect_stacks":{"hit":4}}')
    result = await registry.execute(call, context)
    post.assert_awaited_once()
    event = _calculation_result_event(call, result)
    assert event is None and result.error is None
    assert context.calc_state == {'cardId': 42, 'effectStacks': {'hit': 2}}


@pytest.mark.parametrize('field', [{'ki': 25}, {'potential_percent': -1}, {'sa_boost_nodes': 16}, {'potential_aa_level': 36}, {'potential_crit_level': -1}, {'start_passive_atk_pct': 100}])
async def test_invalid_semantic_conditions_rejected_before_post(dokkan: DokkanFixture, field: dict[str, int]) -> None:
    registry, context, post = dokkan
    raw = json.dumps({'card_id': 42, **field})
    call = ToolCall('invalid', 'calc_card_panel', raw)
    result = await registry.execute(call, context)
    assert result.error and result.error.code == ToolErrorCode.INVALID_ARGUMENTS
    post.assert_not_awaited()


async def test_standalone_damage_keeps_existing_route_and_state(dokkan: DokkanFixture) -> None:
    _, context, post = dokkan
    context.calc_state = {'cardId': 42}
    post.return_value = {'taken': 50000}
    output = await invoke(dokkan, 'calc_battle_damage', {'player_defense_panel': 100000, 'enemy_attack_panel': 150000})
    post.assert_awaited_once()
    assert post.await_args is not None and post.await_args.args[0] == '/calc/damage'
    data = _mapping(output['data'])
    assert data['taken'] == 50000
    assert data['displayFocus'] == 'taken'
    boss = _mapping(data['bossContext'])
    assert boss['enemyAttackType'] == 'SUPER'
    assert output['parameters'] == post.await_args.args[1]
    assert context.calc_state == {'cardId': 42}
    assert post.return_value == {'taken': 50000}


async def test_standalone_damage_shares_boss_conditions_before_and_after_action(dokkan: DokkanFixture) -> None:
    _, _, post = dokkan
    post.return_value = {'takenResult': {}}
    arguments: dict[str, JsonValue] = {
        'boss_name': '克维拉', 'enemy_prop_type': 'STR', 'enemy_attack_panel': 150000,
        'enemy_base_normal_atk': 50000, 'enemy_base_super_atk': 100000, 'enemy_mechanism_boost_pcts': [50],
        'enemy_super_atk_raise_pct': 50, 'enemy_has_supered_this_turn': False, 'enemy_crit_def_ignore_pct': 0,
        'enemy_critical': True, 'pre_action_defense_panel': 80000, 'player_defense_panel': 100000,
    }
    enemy = {
        'enemyAttackType': 'SUPER', 'enemyCritical': True, 'enemyAttackPanel': 150000,
        'enemyBaseNormalAtk': 50000, 'enemyBaseSuperAtk': 100000, 'enemyMechanismBoostPcts': [50],
        'enemySuperAtkRaisePct': 50, 'enemyHasSuperedThisTurn': False, 'enemyCritDefIgnorePct': 0,
    }
    expected = {
        'mode': 'TAKEN', 'enemyPropType': 'STR',
        'preActionTaken': {**enemy, 'guardAll': False, 'playerDefensePanel': 80000},
        'taken': {**enemy, 'guardAll': False, 'playerDefensePanel': 100000},
    }
    output = await invoke(dokkan, 'calc_battle_damage', arguments)
    post.assert_awaited_once_with('/calc/damage', expected)
    data = _mapping(output['data'])
    assert data['bossContext'] == {**enemy, 'bossName': '克维拉', 'enemyPropType': 'STR'}


async def test_panel_keeps_display_fields_local_and_uses_semantic_boss_conditions(dokkan: DokkanFixture) -> None:
    _, _, post = dokkan
    arguments: dict[str, JsonValue] = {
        'card_id': 42, 'display_focus': 'taken', 'boss_name': '克维拉(最终型态)', 'phase_number': 2,
        'enemy_mechanism_boost_pcts': [50], 'enemy_super_atk_raise_pct': 50, 'enemy_critical': True,
    }
    enemy = {'enemyMechanismBoostPcts': [50], 'enemySuperAtkRaisePct': 50, 'enemyCritical': True}
    check = {'mode': 'TAKEN', 'phaseNumber': 2, **enemy}
    expected = {'cardId': 42, 'damageCheck': check}
    semantic = {'cardId': 42, 'damageCheck': {**check, 'enemyAttackType': 'SUPER'}}
    post.return_value = {'semanticRequest': semantic, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    output = await invoke(dokkan, 'calc_card_panel', arguments)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)
    data = _mapping(output['data'])
    assert data['displayFocus'] == 'taken'
    assert data['bossContext'] == {**enemy, 'bossName': '克维拉(最终型态)', 'enemyAttackType': 'SUPER'}
    boss = _mapping(data['bossContext'])
    assert boss['enemyCritical'] is True


async def test_panel_infers_focus_and_enemy_type_from_damage_result(dokkan: DokkanFixture) -> None:
    _, _, post = dokkan
    post.return_value = {
        'semanticRequest': {'cardId': 42}, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}},
        'combatSnapshot': {}, 'damageResult': {'mode': 'TAKEN', 'enemyPropType': 'STR'},
    }
    output = await invoke(dokkan, 'calc_card_panel', {'card_id': 42})
    data = _mapping(output['data'])
    assert data['displayFocus'] == 'taken'
    assert data['bossContext'] == {'enemyPropType': 'STR'}


def test_summarize_challenge_map_merges_enemy_and_round_skills() -> None:
    enemy = {'skills': ['免疫眩晕'], 'round_skill': [{'name': '强化', 'effect': '攻击提升50%'}]}
    model = {'battles': [{'rounds': [{'enemies': [enemy]}]}]}
    summary = summarize_challenge_map(model)
    result = summary['battles'][0]['rounds'][0]['enemies'][0]
    assert result['skills'] == ['免疫眩晕', '强化: 攻击提升50%']


@pytest.mark.parametrize(('focus', 'clear_boss'), [('both', False), ('attack', False), ('defense', False), (None, False), ('taken', True)])
async def test_patch_pure_panel_drops_previous_boss_target(dokkan: DokkanFixture, focus: str | None, clear_boss: bool) -> None:
    _, context, post = dokkan
    expected: dict[str, JsonValue] = {'cardId': 42, 'linkPreset': 'FULL', 'enabledEffectIds': ['guard']}
    context.calc_state = {**expected, 'damageCheck': {'mode': 'TAKEN', 'bossMapId': 7, 'enemyCritical': True}}
    changes: dict[str, JsonValue] = {'patch_previous': True, 'display_focus': focus, 'clear_boss': clear_boss}
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    output = await invoke(dokkan, 'calc_card_panel', changes)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)
    data = _mapping(output['data'])
    assert 'bossContext' not in data
    assert context.calc_state == expected
    assert 'damageCheck' not in context.calc_state


async def test_patch_keeps_previous_boss_when_continuing_taken_focus(dokkan: DokkanFixture) -> None:
    """继续测红区古拉承伤时只调整潜能和默认节点。"""
    _, context, post = dokkan
    check: dict[str, JsonValue] = {'mode': 'TAKEN', 'bossMapId': 7, 'phaseNumber': 2, 'enemyCritical': True}
    context.calc_state = {'cardId': 42, 'potentialPercent': 100, 'damageCheck': check}
    expected = {'cardId': 42, 'potentialPercent': 55, 'saBoostNodes': 6, 'damageCheck': check}
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    await invoke(dokkan, 'calc_card_panel', {'patch_previous': True, 'potential_percent': 55, 'display_focus': 'taken'})
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)


@pytest.mark.parametrize('count', [0, 8])
async def test_panel_maps_defense_stacks_independently(dokkan: DokkanFixture, count: int) -> None:
    _, _, post = dokkan
    expected = {'cardId': 42, 'saStackCount': 4, 'saDefStackCount': count}
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    params: dict[str, JsonValue] = {'card_id': 42, 'sa_stack_count': 4, 'sa_def_stack_count': count}
    await invoke(dokkan, 'calc_card_panel', params)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)


PRE_ACTION_CASES = [
    ({'pre_action_effect_ids': []}, {'preActionEffectIds': []}),
    ({'pre_action_effect_ids': ['p-12']}, {'preActionEffectIds': ['p-12']}),
    ({'pre_action_effect_stacks': {'p-12': 1}}, {'preActionEffectStacks': {'p-12': 1}}),
]


@pytest.mark.parametrize('inputs, mapped', PRE_ACTION_CASES)
async def test_panel_maps_pre_action_effects(dokkan: DokkanFixture, inputs: dict[str, JsonValue], mapped: dict[str, JsonValue]) -> None:
    _, _, post = dokkan
    expected = {'cardId': 42, **mapped}
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    params = {'card_id': 42, **inputs}
    await invoke(dokkan, 'calc_card_panel', params)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)


async def test_patch_switching_boss_map_discards_stale_boss_modifiers(dokkan: DokkanFixture) -> None:
    _, context, post = dokkan
    check: dict[str, JsonValue] = {'mode': 'TAKEN', 'bossMapId': 7, 'enemyCritical': True, 'enemySuperAtkRaisePct': 50}
    context.calc_state = {'cardId': 42, 'damageCheck': check}
    expected = {'cardId': 42, 'damageCheck': {'mode': 'TAKEN', 'bossMapId': 9}}
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    await invoke(dokkan, 'calc_card_panel', {'patch_previous': True, 'boss_map_id': 9, 'display_focus': 'taken'})
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)


async def test_patch_with_different_card_id_ignores_previous_state(dokkan: DokkanFixture) -> None:
    _, context, post = dokkan
    context.calc_state = {'cardId': 42, 'enabledEffectIds': ['guard'], 'damageCheck': {'mode': 'TAKEN', 'bossMapId': 7}}
    expected = {'cardId': 99}
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    await invoke(dokkan, 'calc_card_panel', {'patch_previous': True, 'card_id': 99, 'display_focus': 'both'})
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)


@pytest.mark.parametrize('target', [None, 7, 9])
async def test_routed_panel_isolates_boss_and_preserves_matching_name(dokkan: DokkanFixture, target: int | None) -> None:
    _, context, post = dokkan
    memory = context.working_memory
    memory.record_card_calc(42, {'cardId': 42})
    memory.record_active_boss({'mode': 'TAKEN', 'bossMapId': 7}, '旧目标')
    router = IntentRouter()
    text = '只看面板' if target is None else '扛红区必杀'
    context.routing_plan = router.route(text, None, memory)
    expected: dict[str, JsonValue] = {'cardId': 42}
    changes: dict[str, JsonValue] = {'patch_previous': True, 'display_focus': 'taken'}
    if target:
        expected['damageCheck'] = {'mode': 'TAKEN', 'bossMapId': target}
        if target != 7:
            changes['boss_map_id'] = target
    post.return_value = {'semanticRequest': expected, 'translatedPanelRequest': {}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}}
    output = await invoke(dokkan, 'calc_card_panel', changes)
    post.assert_awaited_once_with('/agent/calc/evaluate', expected)
    if target == 7:
        assert memory.active_boss is not None
        assert memory.active_boss.boss_name == '旧目标'
        data = _mapping(output['data'])
        boss = _mapping(data['bossContext'])
        assert boss['bossName'] == '旧目标'
    else:
        assert memory.active_boss is None or memory.active_boss.boss_name is None


def test_http_database_error() -> None:
    body = {'errorCode': 'DB_SERVICE_ERROR', 'errorMessage': '数据库查询异常，请稍后重试'}
    response = httpx.Response(500, json=body)
    expected = pytest.raises(DokkanWebError)
    with expected as caught:
        _unpack(response)
    assert caught.value.code == 'DB_SERVICE_ERROR'
    assert '数据库查询异常，请稍后重试' in caught.value.message


async def test_service_error_and_missing_card(dokkan: DokkanFixture) -> None:
    _, _, post = dokkan
    failure = DokkanWebError('DB_SERVICE_ERROR', '数据库查询异常')
    post.side_effect = [failure, None]
    search = await invoke(dokkan, 'search_cards', {'keyword': '悟空'})
    assert search['ok'] is False
    assert search['service_error'] is True
    detail = await invoke(dokkan, 'get_card_detail', {'card_id': 42})
    assert detail['ok'] is False
    assert detail['error_code'] == 'NOT_FOUND'
    assert detail['service_error'] is False


TOOL_ERROR_CASES = [
    ('DOKKAN_BUSINESS_ERROR', '敌方属性不能为空', False),
    ('DB_SERVICE_ERROR', '数据库查询异常', True),
]


@pytest.mark.parametrize(('code', 'message', 'expected'), TOOL_ERROR_CASES)
async def test_tool_error_classification(dokkan: DokkanFixture, code: str, message: str, expected: bool) -> None:
    _, _, post = dokkan
    post.side_effect = DokkanWebError(code, message)
    panel = await invoke(dokkan, 'calc_card_panel', {'card_id': 42})
    search = await invoke(dokkan, 'search_cards', {'keyword': '悟空'})
    for result in (panel, search):
        assert result['ok'] is False
        assert result['service_error'] is expected
        assert result['error_code'] == code
        assert result['error_message'] == message


async def test_validation_error_reports_field_without_value(tools: ToolRegistry) -> None:
    limits = RunLimits()
    budget = RunBudget(limits)
    context = RunContext(budget)
    raw = json.dumps({'text': 'ok', 'extra': 'private-value'})
    call = ToolCall('invalid', 'echo_text', raw)
    result = await tools.execute(call, context)
    assert result.error and result.error.code == ToolErrorCode.INVALID_ARGUMENTS
    assert 'extra: extra_forbidden' in result.error.message
    assert 'private-value' not in result.error.message


@pytest.mark.parametrize('model', [GetCardDetailParameters, CalcPanelParameters])
@pytest.mark.parametrize('data', [{'card_id': '1034901'}, {'cardId': 1034901}, {'card_id': 1034901.0}, {'card_id': ' 1034901 '}])
def test_card_argument_compatibility(model: type[GetCardDetailParameters | CalcPanelParameters], data: dict[str, object]) -> None:
    params = model.model_validate({**data, 'stateKey': 'eza'})
    assert params.card_id == 1034901
    assert params.state_key == 'eza'


@pytest.mark.parametrize('model', [GetCardDetailParameters, CalcPanelParameters])
def test_invalid_card_argument(model: type[GetCardDetailParameters | CalcPanelParameters]) -> None:
    error = pytest.raises(ValidationError)
    with error:
        model.model_validate({'card_id': 'abc'})


def test_scenario_compiler_resets_target_and_syncs_default_nodes() -> None:
    previous: dict[str, JsonValue] = {'cardId': 42, 'potentialPercent': 100, 'saBoostNodes': 15, 'damageCheck': {'bossMapId': 7, 'phaseNumber': 3}}
    changes = {'potential_percent': 55, 'boss_map_id': 8}
    payload = ScenarioCompiler.compile_panel_payload(changes, {'patch_previous': True}, previous)
    assert payload == {'cardId': 42, 'potentialPercent': 55, 'saBoostNodes': 6, 'damageCheck': {'bossMapId': 8, 'mode': 'TAKEN'}}
    assert previous['damageCheck'] == {'bossMapId': 7, 'phaseNumber': 3}


@pytest.mark.parametrize('phase', ['late', 'turn3', 'turn_3_on', 'after_3'])
def test_persistent_effects_respect_switches_and_explicit_empty(phase: str) -> None:
    profile = {'passiveEffects': [{'effectId': 'a', 'isForever': True}, {'effectId': 'b', 'isForever': True, 'defaultEnabled': True}, {'effectId': 'c', 'isForever': False}]}
    payload = {'turnPhaseKey': phase, 'enabledEffectIds': ['a', 'c'], 'disabledEffectIds': ['b']}
    ids = ScenarioCompiler.derive_persistent_pre_action(profile, payload)
    assert ids == ['a']
    explicit = ScenarioCompiler.derive_persistent_pre_action(profile, {**payload, 'preActionEffectIds': []})
    early = ScenarioCompiler.derive_persistent_pre_action(profile, {**payload, 'turnPhaseKey': 'turn1'})
    assert explicit == early == []


@pytest.mark.parametrize(('focus', 'mode'), [('SURVIVAL', 'TAKEN'), ('KILL_CHECK', 'DEALT')])
async def test_stress_reuses_card_and_target(dokkan: DokkanFixture, focus: str, mode: str) -> None:
    _, context, post = dokkan
    memory = context.working_memory
    memory.record_card_calc(42, {'cardId': 42, 'turnPhaseKey': 'late', 'ki': 18})
    memory.record_active_boss({'bossMapId': 7, 'mode': 'BOTH'}, '旧目标')
    context.card_detail_cache[42, None] = {'data': {'passiveEffects': [{'effectId': 'hit', 'isForever': True, 'defaultEnabled': True}]}}
    damage = {'bossMapId': 7, 'mode': mode, 'enemyAttackPanel': 123.5, 'enemyPropType': '极体'}
    base = {'cardId': 42, 'turnPhaseKey': 'late', 'ki': 18, 'preActionEffectIds': ['hit'], 'damageCheck': damage}
    baseline = {'semanticRequest': base, 'translatedPanelRequest': {'cardId': 42}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}, 'damageResult': {}}
    post.return_value = {'baseline': baseline, 'tiers': [{'tier': 1}], 'countermeasures': ['闪避'], 'supportsDefStacking': True, 'stressSummary': '可接'}
    args: dict[str, JsonValue] = {'cardId': '42', 'enemy_attack_panel': '123.5', 'enemy_prop_type': '极体', 'focus_mode': focus, 'stack_count_hint': 4}
    output = await invoke(dokkan, 'stress_test_card', args)
    post.assert_awaited_once_with('/agent/calc/stress-evaluate', {'baseRequest': base, 'focusMode': focus, 'stackCountHint': 4})
    data = _mapping(output['data'])
    expected_focus = mode.lower()
    assert data['displayFocus'] == expected_focus
    assert data['stressTiers'] == [{'tier': 1}] and data['supportsDefStacking'] is True
    assert data['preActionNote'] == '中后期默认以下永久被动已在动前触发：hit'
    assert memory.active_boss and memory.active_boss.damage_check == damage
    assert context.tool_success_counts == {'stress_test_card': 1}
    await invoke(dokkan, 'stress_test_card', args)
    blocked = await invoke(dokkan, 'stress_test_card', args)
    assert blocked['error_code'] == 'CALC_LIMIT_REACHED' and post.await_count == 2


@pytest.mark.parametrize(('code', 'service'), [('DOKKAN_BUSINESS_ERROR', False), ('DOKKAN_TIMEOUT', True)])
async def test_stress_failure_does_not_consume_budget(dokkan: DokkanFixture, code: str, service: bool) -> None:
    _, context, post = dokkan
    post.side_effect = DokkanWebError(code, '失败')
    output = await invoke(dokkan, 'stress_test_card', {'card_id': 42})
    assert output['service_error'] is service and not context.tool_success_counts


async def test_first_stress_with_panel_options_and_null_counters(dokkan: DokkanFixture) -> None:
    _, _, post = dokkan
    args: dict[str, JsonValue] = {
        'card_id': 42, 'state_key': 'eza', 'potential_percent': 79, 'link_preset': 'FULL',
        'sa_def_stack_count': 4, 'skill_orb_def': 400, 'support_def_pct': 20, 'active_domain_ids': [7],
        'item_dr_pct': 40, 'enemy_base_super_atk': 20000000, 'enemy_prop_type': '极体',
    }
    base = {
        'cardId': 42, 'stateKey': 'eza', 'potentialPercent': 79, 'linkPreset': 'FULL',
        'saDefStackCount': 4, 'skillOrbDef': 400, 'activeDomainIds': [7],
        'manualAdjustments': {'supportDefPct': 20, 'itemDrPct': 40},
        'damageCheck': {'mode': 'TAKEN', 'enemyBaseSuperAtk': 20000000, 'enemyPropType': '极体'},
    }
    baseline = {'semanticRequest': base, 'translatedPanelRequest': {'cardId': 42}, 'panelResult': {'attackResult': {}}, 'combatSnapshot': {}, 'damageResult': {}}
    post.return_value = {'baseline': baseline, 'tiers': [], 'countermeasures': None, 'supportsDefStacking': False, 'stressSummary': '无反制'}
    output = await invoke(dokkan, 'stress_test_card', args)
    post.assert_awaited_once_with('/agent/calc/stress-evaluate', {'baseRequest': base, 'focusMode': 'SURVIVAL', 'stackCountHint': None})
    data = _mapping(output['data'])
    assert data['countermeasures'] == []


@pytest.mark.parametrize('raw', ['AGL,e', 'e,AGL', 'EXT AGL', 'EXT-AGL', 'EXTREME AGL', 'EXTREME_AGL', '极系 AGL', '极 AGL', '极速（极系 AGL）'])
def test_prop_normalization_before_validation(raw: str) -> None:
    """面板、伤害双方都使用统一属性名。"""
    panel = CalcPanelParameters(enemy_prop_type=raw)
    damage = CalcDamageParameters(player_prop_type='STR,s', enemy_prop_type=raw)
    assert damage.player_prop_type == '超力'
    assert panel.enemy_prop_type == damage.enemy_prop_type == '极速'


@pytest.mark.parametrize('raw', ['速', '极系', 'AGL', '极速/超力', 'EXT AGL STR', '20', None, 20])
def test_ambiguous_or_incomplete_prop_unchanged(raw: object) -> None:
    """单边、冲突及非文本输入不推断阵营。"""
    normalized = ScenarioCompiler.normalize_prop_type(raw)
    assert normalized == raw


@pytest.mark.parametrize('name', ['stress_test_card', 'calc_card_panel'])
@pytest.mark.parametrize('field,value', [('api_key', None), ('player_defense_panel', 500000), ('enemy_defense', 1)])
async def test_spillover_keeps_extra_errors(dokkan: DokkanFixture, name: str, field: str, value: JsonValue) -> None:
    """未知键与有实际效果的伤害参数必须交由注册表拒绝。"""
    registry, context, post = dokkan
    raw = json.dumps({'card_id': 1034901, 'critical': False, field: value})
    call = ToolCall('c', name, raw)
    prepared = run_pre_tool_hooks(call, context)
    result = await registry.execute(prepared.call, context)
    assert result.error and f'{field}: extra_forbidden' in result.error.message
    post.assert_not_awaited()


async def test_unconfirmed_invalid_detail(dokkan: DokkanFixture) -> None:
    """无锁定卡号时保留原值，由工具报告类型错误。"""
    registry, context, post = dokkan
    call = ToolCall('d', 'get_card_detail', '{"card_id":"abc"}')
    prepared = run_pre_tool_hooks(call, context)
    assert prepared.call == call
    result = await registry.execute(prepared.call, context)
    assert result.error and 'card_id: int_type' in result.error.message
    post.assert_not_awaited()
