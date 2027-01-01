"""验证单轮工具护栏、模型投影及提交时的输出校验。"""

import json

import pytest

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.runtime.hooks import (
    check_assistant_output,
    run_post_tool_hooks,
    run_pre_tool_hooks,
)
from dokkan_agent.application.runtime.intent_router import RoutingPlan, TurnIntent
from dokkan_agent.application.runtime.runner import (
    _argument_preview,
    _calculation_result_event,
    _finish_run,
)
from dokkan_agent.application.runtime.tool_projector import project_tool_result_for_model
from dokkan_agent.domain.agent.budget import RunBudget, RunLimits
from dokkan_agent.domain.conversation.models import AssistantReply, ConversationCommand
from dokkan_agent.domain.memory.models import TopicThread
from dokkan_agent.domain.tool.models import JsonValue, ToolCall, ToolErrorCode, ToolResult


@pytest.fixture
def context() -> RunContext:
    limits = RunLimits()
    budget = RunBudget(limits)
    run = RunContext(budget)
    thread = TopicThread('t', subject_card_id=42, confirmed_patch={'card_id': 42})
    run.working_memory.active_thread = thread
    return run


@pytest.mark.parametrize('name', ['get_card_detail', 'calc_card_panel', 'stress_test_card'])
def test_drift_requires_current_search(context: RunContext, name: str) -> None:
    call = ToolCall('a', name, '{"cardId":"99"}')
    denied = run_pre_tool_hooks(call, context)
    assert denied.result and denied.result.error
    assert denied.result.error.code == ToolErrorCode.INVALID_ARGUMENTS
    assert context.guard_warnings == ['blocked_card_drift:42->99']
    search = ToolCall('s', 'search_cards', '{}')
    result = ToolResult('s', search.name, {'ok': True, 'data': {'items': [{'cardId': 99}]}})
    run_post_tool_hooks(search, result, context)
    allowed = run_pre_tool_hooks(call, context)
    args = json.loads(allowed.call.arguments)
    assert allowed.result is None and args == {'cardId': 99}


@pytest.mark.parametrize('raw', ['{', '[]', '{"card_id":42,"card_id":99}'])
def test_invalid_json_passes_to_registry(context: RunContext, raw: str) -> None:
    call = ToolCall('c', 'get_card_detail', raw)
    outcome = run_pre_tool_hooks(call, context)
    assert outcome.call == call and outcome.result is None


@pytest.mark.parametrize('name', ['calc_battle_damage', 'stress_test_card'])
def test_pure_panel(context: RunContext, name: str) -> None:
    plan = RoutingPlan(TurnIntent.PURE_PANEL)
    context.routing_plan = plan
    panel = ToolCall('p', 'calc_card_panel', '{"mode":"TAKEN","display_focus":"taken","enemy_attack_panel":1,"boss_map_id":7,"ki":18}')
    outcome = run_pre_tool_hooks(panel, context)
    args = json.loads(outcome.call.arguments)
    assert outcome.result is None and args == {'ki': 18, 'display_focus': 'both'}
    damage = ToolCall('d', name, '{}')
    blocked = run_pre_tool_hooks(damage, context)
    assert blocked.result and blocked.result.error
    assert context.guard_warnings == ['stripped_enemy_in_pure_panel', 'blocked_damage_in_pure_panel']


@pytest.mark.parametrize('name', ['calc_card_panel', 'stress_test_card'])
def test_patch_before_local_validation(context: RunContext, name: str) -> None:
    call = ToolCall('p', name, '{"enemy_attack_panel":20000000}')
    blocked = run_pre_tool_hooks(call, context)
    assert blocked.result and blocked.result.error and 'enemy_prop_type' in blocked.result.error.message
    checked = check_assistant_output('计算服务报错', context)
    assert checked.severe_issues == ['missing_input_misstated_as_service_error']
    thread = context.working_memory.active_thread
    assert thread
    thread.confirmed_patch['enemy_prop_type'] = '极体'
    allowed = run_pre_tool_hooks(call, context)
    args = json.loads(allowed.call.arguments)
    assert allowed.result is None and args == {'card_id': 42, 'enemy_attack_panel': 20000000, 'enemy_prop_type': '极体'}


def test_detail_cache_by_state(context: RunContext) -> None:
    call = ToolCall('d', 'get_card_detail', '{"state_key":"eza"}')
    prepared = run_pre_tool_hooks(call, context)
    args = json.loads(prepared.call.arguments)
    assert args == {'card_id': 42, 'state_key': 'eza'}
    detail = ToolResult('d', call.name, {'ok': True, 'data': {'cardId': 42, 'name': '悟空', 'cost': 58, 'rarity': 'UR'}})
    run_post_tool_hooks(prepared.call, detail, context)
    assert context.last_fact_anchors[0]['name'] == '悟空'
    for raw in ('{}', '{"cardId":42,"stateKey":"eza"}'):
        repeat = ToolCall('r', call.name, raw)
        hit = run_pre_tool_hooks(repeat, context)
        assert hit.result and hit.result.payload == detail.payload and hit.result.call_id == 'r'
    other = ToolCall('b', call.name, '{"state_key":"base"}')
    miss = run_pre_tool_hooks(other, context)
    assert miss.result is None and context.guard_warnings == ['cache_hit:get_card_detail:42'] * 2


@pytest.mark.parametrize('name', ['calc_card_panel', 'stress_test_card'])
def test_panel_anchor_projection_and_trace(context: RunContext, name: str) -> None:
    call = ToolCall('p', name, '{}')
    card: dict[str, JsonValue] = {'cardId': 42, 'cardName': '悟空', 'propType': '超力', 'rarity': 'UR', 'cost': 58}
    data: dict[str, JsonValue] = {'resolvedCard': card, 'attackResult': {}}
    payload: dict[str, JsonValue] = {'ok': True, 'data': data, 'parameters': {}}
    raw = ToolResult('p', call.name, payload)
    result = run_post_tool_hooks(call, raw, context)
    projected = project_tool_result_for_model(result)
    assert projected.payload == {'ok': True, 'data': data, '_factAnchor': '超力 58费 UR（严禁写成 LR）'}
    event = _calculation_result_event(call, result)
    assert event and event.data == data and '_factAnchor' not in payload
    reply = AssistantReply('58 费 LR COMMON_5 SAFE_MIN LETHAL boss_map_id cardId=42 p-2 skip-3')
    command = ConversationCommand('s', 'r', '面板')
    finished = _finish_run(reply, context, command)
    trace = finished.result.turn_trace
    assert trace and trace.guard_warnings == ('sanitized_internal_tokens', 'ur_lr_mismatch')
    assert finished.result.reply.content == '58 费 LR 常用五链接 保底安全 致死 关卡编号 该卡 被动效果 skip-3'
    checked = check_assistant_output('LR悟空', context)
    assert checked.severe_issues == ['ur_lr_mismatch']
    anchors = context.last_fact_anchors
    anchors.append({'rarity': 'LR'})
    mixed = check_assistant_output('58费 LR', context)
    assert not mixed.severe_issues


@pytest.mark.parametrize('service', [True, False])
def test_guard_note(context: RunContext, service: bool) -> None:
    call = ToolCall('p', 'calc_card_panel', '{}')
    raw = ToolResult('p', call.name, {'ok': False, 'error_code': 'ERR', 'service_error': service})
    result = run_post_tool_hooks(call, raw, context)
    projected = project_tool_result_for_model(result)
    payload = projected.payload
    match payload:
        case {'_guardNote': str(), 'service_error': flag, 'error_code': 'ERR'}:
            assert flag is service
        case _:
            pytest.fail('模型投影丢失错误注记')
    assert context.had_service_error == service and context.had_missing_input_error != service
    checked = check_assistant_output('查无此卡', context)
    expected = ['service_error_misstated_as_not_found'] if service else []
    assert checked.severe_issues == expected


@pytest.mark.parametrize(('name', 'text'), [('get_card_detail', '没有这张卡'), ('calc_card_panel', '库里没有'), ('stress_test_card', '查无此卡')])
def test_search_does_not_hide_downstream_failure(context: RunContext, name: str, text: str) -> None:
    context.searched_card_ids = {1034901}
    call = ToolCall('failed', name, '{}')
    failure = ToolResult(call.id, name, {'ok': False, 'service_error': True})
    run_post_tool_hooks(call, failure, context)
    checked = check_assistant_output(text, context)
    assert checked.severe_issues == ['service_error_misstated_as_not_found']


@pytest.mark.parametrize('raw', ['{"card_id":null,"state_key":""}', '{"cardId":false,"stateKey":"  "}', '{"card_id":-1,"stateKey":"none"}'])
def test_confirmed_detail_replaces_placeholders(context: RunContext, raw: str) -> None:
    """详情空参先恢复主体，再按默认形态命中缓存。"""
    context.working_memory.active_thread = TopicThread('t', subject_card_id=1034901, confirmed_patch={'card_id': 1034901})
    call = ToolCall('d', 'get_card_detail', raw)
    prepared = run_pre_tool_hooks(call, context)
    args = json.loads(prepared.call.arguments)
    assert args == {'card_id': 1034901} and prepared.result is None
    detail = ToolResult('d', call.name, {'ok': True, 'data': {'cardId': 1034901}})
    run_post_tool_hooks(prepared.call, detail, context)
    cached = run_pre_tool_hooks(call, context)
    assert cached.result and cached.result.payload == detail.payload


@pytest.mark.parametrize('raw', ['AGL,e', '极速（极系 AGL）'])
def test_stress_patch_aliases_and_empty_options(context: RunContext, raw: str) -> None:
    """占位别名不阻塞回填，保留显式关闭链接的合法预设。"""
    patch: dict[str, JsonValue] = {'card_id': 42, 'boss_map_id': 7, 'battle_number': 1, 'phase_number': 2, 'enemy_prop_type': raw}
    context.working_memory.active_thread = TopicThread('t', confirmed_patch=patch)
    fields = {'cardId': 0, 'bossMapId': False, 'battle_number': -2, 'phaseNumber': ' ', 'enemyPropType': None, 'link_preset': 'NONE', 'turn_phase_key': 'null', 'display_focus': '', 'focus_mode': 'none'}
    encoded = json.dumps(fields)
    call = ToolCall('s', 'stress_test_card', encoded)
    prepared = run_pre_tool_hooks(call, context)
    args = json.loads(prepared.call.arguments)
    assert args == {**patch, 'enemy_prop_type': '极速', 'link_preset': 'NONE'}


@pytest.mark.parametrize('value', ['超级赛亚人巴达克', [], {}, 1.5, None, ''])
def test_subject_repairs_invalid_alias(context: RunContext, value: JsonValue) -> None:
    """仅靠话题卡号也能恢复破损别名。"""
    context.working_memory.active_thread = TopicThread('t', subject_card_id=1034901)
    raw = json.dumps({'cardId': value})
    call = ToolCall('d', 'get_card_detail', raw)
    prepared = run_pre_tool_hooks(call, context)
    args = json.loads(prepared.call.arguments)
    assert prepared.result is None and args == {'card_id': 1034901}


@pytest.mark.parametrize('name', ['calc_card_panel', 'stress_test_card'])
def test_numeric_patch_and_spillover_aliases(context: RunContext, name: str) -> None:
    """同时规范关卡参数并只移除无效果的伤害别名。"""
    raw = '{"cardId":" 42 ","bossMapId":7.0,"battle_number":" 1 ","phaseNumber":2.0,"counterMultiplier":"","playerDamageReductionPcts":[],"enemyDefense":0.0,"guardAll":true}'
    call = ToolCall('c', name, raw)
    prepared = run_pre_tool_hooks(call, context)
    args = json.loads(prepared.call.arguments)
    assert args == {'cardId': 42, 'boss_map_id': 7, 'battle_number': 1, 'phase_number': 2, 'guardAll': True}
    assert '.0' not in prepared.call.arguments


def test_card_preview_redacts_non_integers() -> None:
    """日志只记录非整数卡号的类型。"""
    preview = _argument_preview('{"card_id":"private-value","cardId":1034901.0}')
    assert "types={'cardId': 'float', 'card_id': 'str'}" in preview
    assert 'private-value' not in preview and '1034901' not in preview


@pytest.mark.parametrize('raw', ['{"card_id":1034901.0}', '{"card_id":" 1034901 "}'])
def test_detail_normalizes_id_without_thread(context: RunContext, raw: str) -> None:
    """仅卡号类型变化时也必须写回整数。"""
    context.working_memory.active_thread = None
    call = ToolCall('d', 'get_card_detail', raw)
    prepared = run_pre_tool_hooks(call, context)
    args = json.loads(prepared.call.arguments)
    kind = type(args['card_id'])
    assert prepared.result is None and kind is int and args['card_id'] == 1034901
