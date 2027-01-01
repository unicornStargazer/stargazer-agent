"""单轮工具护栏与答复校验，事实和缓存不跨轮。"""

import json
import re
from dataclasses import dataclass, replace

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.runtime.intent_router import TurnIntent
from dokkan_agent.application.runtime.scenario_compiler import ScenarioCompiler
from dokkan_agent.application.tool.registry import parse_tool_arguments
from dokkan_agent.domain.memory.models import TopicThread
from dokkan_agent.domain.tool.models import (
    JsonValue,
    ToolCall,
    ToolErrorCode,
    ToolFailure,
    ToolResult,
)

STRESS = 'stress_test_card'
PANEL = 'calc_card_panel'
DETAIL = 'get_card_detail'
PATCH_KEYS = {'card_id': 'cardId', 'enemy_prop_type': 'enemyPropType', 'boss_map_id': 'bossMapId',
              'battle_number': 'battleNumber', 'phase_number': 'phaseNumber'}
DAMAGE_ONLY_SPILLOVER = {
    'player_prop_type', 'playerPropType', 'player_attack_panel', 'playerAttackPanel',
    'enemy_damage_reduction_pct', 'enemyDamageReductionPct', 'enemy_defense', 'enemyDefense', 'critical',
    'effective_against_all_types', 'effectiveAgainstAllTypes', 'counter_multiplier', 'counterMultiplier',
    'player_defense_panel', 'playerDefensePanel', 'player_damage_reduction_pcts', 'playerDamageReductionPcts',
    'guard_all', 'guardAll', 'pre_action_defense_panel', 'preActionDefensePanel',
    'pre_action_damage_reduction_pcts', 'preActionDamageReductionPcts', 'pre_action_guard_all', 'preActionGuardAll',
}
PANEL_ENEMY_INPUTS = {
    'enemy_attack_panel', 'enemyAttackPanel', 'enemy_prop_type', 'enemyPropType', 'enemy_attack_type', 'enemyAttackType',
    'enemy_critical', 'enemyCritical', 'enemy_def_down_pct', 'enemyDefDownPct', 'enemy_crit_def_ignore_pct', 'enemyCritDefIgnorePct',
    'enemy_base_normal_atk', 'enemyBaseNormalAtk', 'enemy_base_super_atk', 'enemyBaseSuperAtk', 'enemy_super_atk_raise_pct', 'enemySuperAtkRaisePct',
    'enemy_has_supered_this_turn', 'enemyHasSuperedThisTurn', 'enemy_mechanism_boost_pcts', 'enemyMechanismBoostPcts',
}
OPTIONAL_TEXT = {'state_key', 'stateKey', 'link_preset', 'linkPreset', 'turn_phase_key', 'turnPhaseKey', 'display_focus', 'displayFocus',
                 'focus_mode', 'focusMode', 'boss_name', 'bossName', 'enemy_attack_type', 'enemyAttackType', 'mode'}
MISSING_PROP = '缺少敌方属性 enemy_prop_type（如 极体/极技/极知/极力/极速）。严禁说计算服务报错，请调用 ask_user_clarification 或用自然中文请用户补充具体属性。'


@dataclass(frozen=True, slots=True)
class PreToolOutcome:
    call: ToolCall
    result: ToolResult | None = None


@dataclass(frozen=True, slots=True)
class OutputCheckResult:
    content: str
    severe_issues: list[str]


def strip_enemy_inputs(args: dict[str, JsonValue]) -> None:
    # 已确认条件和本次工具入参共用同一隔离边界。
    keys = tuple(args)
    for key in keys:
        if key in PANEL_ENEMY_INPUTS or key in ('boss_map_id', 'bossMapId', 'boss_name', 'bossName', 'battle_number', 'battleNumber', 'phase_number', 'phaseNumber'):
            del args[key]
    mode = args.get('mode')
    if mode in ('TAKEN', 'DEALT', 'BOTH'):
        del args['mode']
    focus = args.get('display_focus')
    if focus in ('taken', 'dealt'):
        args['display_focus'] = 'both'


def _card_id(args: dict[str, JsonValue]) -> int | None:
    """按工具别名读取卡号。"""
    fallback = args.get('cardId')
    raw = args.get('card_id', fallback)
    number = _positive_id(raw)
    return number


def _positive_id(raw: JsonValue) -> int | None:
    """拒绝布尔值、非整数和超长数字，避免错误绑定话题。"""
    match raw:
        case bool():
            return None
        case int() if raw > 0:
            return raw
        case float():
            integral = raw.is_integer()
            if not integral or raw <= 0:
                return None
            number = int(raw)
            return number
        case str():
            raw = raw.strip()
            digits = raw.isdecimal()
            if digits:
                try:
                    number = int(raw)
                except ValueError:
                    return None
                return number or None
    return None


def _reject(call: ToolCall, message: str) -> PreToolOutcome:
    failure = ToolFailure(ToolErrorCode.INVALID_ARGUMENTS, message)
    result = ToolResult(call.id, call.name, error=failure)
    outcome = PreToolOutcome(call, result)
    return outcome


def _cached_detail(args: dict[str, JsonValue], card_id: int, context: RunContext) -> JsonValue:
    # 未知字段、重复别名和非法觉醒状态仍须经过工具校验。
    keys = args.keys()
    extra = keys - {'card_id', 'cardId', 'state_key', 'stateKey'}
    if extra or ('card_id' in args and 'cardId' in args) or ('state_key' in args and 'stateKey' in args):
        return None
    fallback = args.get('stateKey')
    state = args.get('state_key', fallback)
    match state:
        case str() | None:
            pass
        case _:
            return None
    cache = context.card_detail_cache
    payload = cache.get((card_id, state))
    return payload


def _placeholder(key: str, value: JsonValue) -> bool:
    """只清理明确占位，保留合法的 NONE 链接预设和需要报错的真实输入。"""
    match value:
        case None | bool():
            return key in PATCH_KEYS
        case int():
            return key in PATCH_KEYS and value <= 0
        case str():
            text = value.strip()
            if key in ('link_preset', 'linkPreset') and text == 'NONE':
                return False
            lower = text.lower()
            if lower in ('', 'null', 'none'):
                return True
            if key in PATCH_KEYS and key != 'enemy_prop_type':
                invalid = re.fullmatch(r'-[0-9]+|0+', text)
                return invalid is not None
    return False


def _clean_placeholders(args: dict[str, JsonValue], confirmed_card: int | None) -> None:
    """回填前同时检查两种拼写，重复有效参数仍由工具拒绝。"""
    fields = PATCH_KEYS.items()
    for key, alias in fields:
        for name in (key, alias):
            if name not in args:
                continue
            if key != 'enemy_prop_type':
                number = _positive_id(args[name])
                if number is not None:
                    args[name] = number
                    continue
            if key == 'card_id':
                empty = confirmed_card is not None
            else:
                empty = _placeholder(key, args[name])
            if empty:
                del args[name]
        if key != 'card_id' and alias in args and key not in args:
            original = args.pop(alias)
            args[key] = original
    optional = OPTIONAL_TEXT.intersection(args)
    for key in optional:
        empty = _placeholder(key, args[key])
        if empty:
            del args[key]


def _apply_confirmed_patch(name: str, args: dict[str, JsonValue], thread: TopicThread | None, pure: bool) -> None:
    """先剔除占位，再按工具范围补齐已确认条件。"""
    patch = thread.confirmed_patch if thread else {}
    confirmed_card = _card_id(patch)
    if thread and confirmed_card is None:
        confirmed_card = _positive_id(thread.subject_card_id)
    had_card = 'card_id' in args or 'cardId' in args
    _clean_placeholders(args, confirmed_card)
    # 纯面板只修复显式传入的破损卡号，不引入上一轮条件。
    if confirmed_card and (had_card or not pure or name == DETAIL) and 'card_id' not in args and 'cardId' not in args:
        args['card_id'] = confirmed_card
    if name == DETAIL or pure:
        return
    fields = PATCH_KEYS.items()
    for key, alias in fields:
        if key != 'card_id' and key not in args and alias not in args and key in patch:
            value = patch[key]
            if key != 'enemy_prop_type':
                number = _positive_id(value)
                value = number or value
            args[key] = value


def run_pre_tool_hooks(call: ToolCall, context: RunContext) -> PreToolOutcome:
    original = PreToolOutcome(call)
    if call.name not in (DETAIL, PANEL, STRESS, 'calc_battle_damage'):
        return original
    try:
        args = parse_tool_arguments(call.arguments)
    except (ValueError, RecursionError):
        return original
    plan = context.routing_plan
    pure = plan is not None and plan.intent == TurnIntent.PURE_PANEL
    warnings = context.guard_warnings
    if pure and call.name in ('calc_battle_damage', STRESS):
        warnings.append('blocked_damage_in_pure_panel')
        outcome = _reject(call, '当前为纯面板测算，禁止计算 Boss 伤害或承伤。')
        return outcome
    before = args.copy()
    thread = context.working_memory.active_thread
    if call.name in (PANEL, STRESS):
        # 只忽略伤害工具的无效果默认值，其他额外参数仍由注册表拒绝。
        spillover = DAMAGE_ONLY_SPILLOVER.intersection(args)
        for key in spillover:
            if args[key] in (None, False, 0, 0.0, '', []):
                del args[key]
    if call.name != 'calc_battle_damage':
        _apply_confirmed_patch(call.name, args, thread, pure)
    if 'enemy_prop_type' in args:
        args['enemy_prop_type'] = ScenarioCompiler.normalize_prop_type(args['enemy_prop_type'])
    if call.name == 'calc_battle_damage':
        if before == args:
            return original
        encoded = json.dumps(args, ensure_ascii=False)
        call = ToolCall(call.id, call.name, encoded)
        outcome = PreToolOutcome(call)
        return outcome
    card_id = _card_id(args)
    subject = thread.subject_card_id if thread else None
    if card_id and subject and card_id != subject and card_id not in context.searched_card_ids:
        warnings.append(f'blocked_card_drift:{subject}->{card_id}')
        outcome = _reject(call, f'当前话题已锁定卡片 {subject}，禁止擅自切换为旧卡 {card_id}。请针对卡片 {subject} 执行操作。')
        return outcome
    if pure and call.name == PANEL:
        strip_enemy_inputs(args)
        if before != args:
            warnings.append('stripped_enemy_in_pure_panel')
    # 字典相等无法区分 42.0 和 42，类型变化也要写回工具调用。
    changed = before != args
    if not changed:
        for key in args:
            previous_type = type(before[key])
            current_type = type(args[key])
            if previous_type is not current_type:
                changed = True
                break
    if changed:
        encoded = json.dumps(args, ensure_ascii=False)
        call = ToolCall(call.id, call.name, encoded)
    if call.name in (PANEL, STRESS):
        fallback = args.get('bossMapId')
        attack = args.get('enemy_attack_panel')
        boss = args.get('boss_map_id', fallback)
        prop = args.get('enemy_prop_type')
        if attack is not None and not boss and not prop:
            context.had_missing_input_error = True
            outcome = _reject(call, MISSING_PROP)
            return outcome
    elif card_id:
        cached = _cached_detail(args, card_id, context)
        if cached is not None:
            warnings.append(f'cache_hit:get_card_detail:{card_id}')
            result = ToolResult(call.id, call.name, payload=cached)
            outcome = PreToolOutcome(call, result)
            return outcome
    outcome = PreToolOutcome(call)
    return outcome


def _record_anchor(card: dict[str, JsonValue], context: RunContext) -> str:
    fields = {'card_id': 'cardId', 'name': 'cardName', 'rarity': 'rarity', 'cost': 'cost', 'prop_type': 'propType'}
    anchor: dict[str, str] = {}
    pairs = fields.items()
    for key, alias in pairs:
        fallback = card.get(key)
        value = card.get(alias, fallback)
        text = str(value)
        anchor[key] = text if value is not None else ''
    anchors = context.last_fact_anchors
    if anchor not in anchors:
        anchors.append(anchor)
    cost = anchor['cost']
    rarity = anchor['rarity']
    parts = (anchor['prop_type'], f'{cost}费' if cost else '', rarity)
    text = ' '.join(part for part in parts if part)
    if rarity == 'UR' and cost == '58':
        text += '（严禁写成 LR）'
    return text


def run_post_tool_hooks(call: ToolCall, result: ToolResult, context: RunContext) -> ToolResult:
    match result.payload:
        case dict() as payload:
            pass
        case _:
            return result
    ok = payload.get('ok')
    if ok is False:
        service = payload.get('service_error')
        if service:
            context.had_service_error = True
            note = '服务异常，请稍后重试，不能判定无卡。'
        else:
            context.had_missing_input_error = True
            note = '核对输入并按需澄清，勿称服务报错。'
        outcome = replace(result, payload={**payload, '_guardNote': note})
        return outcome
    data = payload.get('data', payload)
    match call.name, data:
        case 'search_cards', {'items': list() as items}:
            searched = context.searched_card_ids
            for item in items:
                match item:
                    case dict():
                        card_id = _card_id(item)
                        if card_id:
                            searched.add(card_id)
        case 'get_card_detail', dict():
            card_id = _card_id(data)
            if card_id:
                args = parse_tool_arguments(call.arguments)
                cache = context.card_detail_cache
                match args:
                    case {'state_key': str() as state} | {'stateKey': str() as state}:
                        cache[card_id, state] = payload
                cache[card_id, None] = payload
                _record_anchor(data, context)
        case 'calc_card_panel' | 'stress_test_card', {'resolvedCard': dict() as card}:
            text = _record_anchor(card, context)
            if text:
                outcome = replace(result, payload={**payload, '_factAnchor': text})
                return outcome
    return result


def _rarity_mismatch(content: str, anchors: list[dict[str, str]]) -> bool:
    names = []
    for anchor in anchors:
        rarity = anchor.get('rarity')
        if rarity == 'LR':
            return False
        cost = anchor.get('cost')
        if rarity == 'UR' and cost == '58':
            name = anchor.get('name', '')
            names.append(name)
    if not names:
        return False
    mismatch = re.search(r'58\s*费\s*LR', content)
    if mismatch:
        return True
    for name in names:
        if name:
            escaped = re.escape(name)
            match = re.search(rf'LR\s*{escaped}|{escaped}\s*[（(是：:]?\s*LR', content)
            if match:
                return True
    return False


def check_assistant_output(content: str, context: RunContext) -> OutputCheckResult:
    original = content
    tokens = {'COMMON_5': '常用五链接', 'SAFE_MIN': '保底安全', 'LETHAL': '致死', 'boss_map_id': '关卡编号'}
    pairs = tokens.items()
    for token, label in pairs:
        content = content.replace(token, label)
    content = re.sub(r'cardId=\d*', '该卡', content)
    content = re.sub(r'(?<![a-zA-Z0-9])p-\d+(?!\d)', '被动效果', content)
    warnings = context.guard_warnings
    if content != original:
        warnings.append('sanitized_internal_tokens')
    issues = []
    mismatch = _rarity_mismatch(content, context.last_fact_anchors)
    if mismatch:
        issues.append('ur_lr_mismatch')
    # 搜索候选不能证明详情或计算已成功。
    success = context.last_fact_anchors or context.tool_success_counts
    if context.had_service_error and not success:
        if '没有这张卡' in content or '库里没有' in content or '查无此卡' in content:
            issues.append('service_error_misstated_as_not_found')
    if context.had_missing_input_error and not context.had_service_error:
        if '计算服务报错' in content or '计算接口报错' in content or '服务异常' in content:
            issues.append('missing_input_misstated_as_service_error')
    warnings.extend(issues)
    checked = OutputCheckResult(content, issues)
    return checked
