"""把语义条件编译为独立的面板求值底稿。"""

import re
from copy import deepcopy
from typing import Any

from pydantic.alias_generators import to_camel

from dokkan_agent.domain.tool.models import JsonValue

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


PROP_ALIGNMENTS = {'E': '极', 'EXT': '极', 'EXTREME': '极', '极': '极', '极系': '极', 'S': '超', 'SUP': '超', 'SUPER': '超', '超': '超', '超系': '超'}
PROP_COLORS = {'AGL': '速', 'TEQ': '技', 'INT': '知', 'STR': '力', 'PHY': '体', '速': '速', '技': '技', '知': '知', '力': '力', '体': '体'}


class ScenarioCompiler:
    @staticmethod
    def normalize_prop_type(value: Any) -> Any:
        """只转换唯一完整中文属性或明确的阵营与五色组合，其余原样交给下游校验。"""
        text = isinstance(value, str)
        if not text:
            return value
        matches = re.findall('[超极][速技知力体]', value)
        if matches:
            unique = set(matches)
            count = len(unique)
            return matches[0] if count == 1 else value
        stripped = value.strip()
        upper = stripped.upper()
        parts = re.split(r'[\s,，_-]+', upper)
        size = len(parts)
        if size != 2:
            return value
        first, second = parts
        if first in PROP_COLORS:
            first, second = second, first
        if first in PROP_ALIGNMENTS and second in PROP_COLORS:
            return PROP_ALIGNMENTS[first] + PROP_COLORS[second]
        return value

    @staticmethod
    def sync_sa_boost_nodes(payload: dict[str, Any], changes: dict[str, Any]) -> None:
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

    @staticmethod
    def compile_panel_payload(raw_changes: dict[str, Any], options: dict[str, Any], previous: dict[str, JsonValue] | None) -> dict[str, Any]:
        """从语义底稿生成独立请求，保留显式零值、空列表和 False。"""
        changes = {}
        entries = raw_changes.items()
        for name, value in entries:
            if value is None:
                continue
            key = LEADER_KEYS.get(name)
            if key is None:
                key = to_camel(name)
            changes[key] = value
        payload: dict[str, Any] = {}
        patch = options.get('patch_previous')
        card_id = changes.get('cardId')
        previous_id = None
        if previous:
            previous_id = previous.get('cardId')
        if patch and previous and (card_id is None or previous_id is None or card_id == previous_id):
            payload = deepcopy(previous)
            no_damage = DAMAGE_FIELDS.isdisjoint(changes)
            boss_name = options.get('boss_name')
            clear = options.get('clear_boss')
            focus = options.get('display_focus')
            keep_boss = not clear and (boss_name or not no_damage or focus in BOSS_FOCUSES)
            if not keep_boss:
                payload.pop('damageCheck', None)
            _merge_effects(payload, changes)
        # 在覆盖旧潜能前判断节点来源，并把分组字段移出顶层。
        ScenarioCompiler.sync_sa_boost_nodes(payload, changes)
        _merge_panel_group(payload, changes, 'manualAdjustments', MANUAL_FIELDS)
        _merge_panel_group(payload, changes, 'damageCheck', DAMAGE_FIELDS)
        payload.update(changes)
        # 精确选择优先，避免旧预设和精确列表同时参与求值。
        if 'activeLinkIds' in changes:
            payload.pop('linkPreset', None)
        elif 'linkPreset' in changes:
            payload.pop('activeLinkIds', None)
        return payload

    @staticmethod
    def derive_persistent_pre_action(profile: object, payload: dict[str, Any]) -> list[str]:
        """仅补齐中后期已启用的永久效果，显式空列表也视为用户选择。"""
        explicit = payload.get('preActionEffectIds')
        if explicit is not None:
            return []
        phase = payload.get('turnPhaseKey')
        match phase:
            case str():
                key = phase.lower()
            case _:
                return []
        late = any(marker in key for marker in ('late', 'turn3', 'turn_3', 'after_3'))
        if not late:
            return []
        match profile:
            case {'data': {'passiveEffects': list() as effects}} | {'passiveEffects': list() as effects}:
                pass
            case _:
                return []
        enabled = payload.get('enabledEffectIds')
        disabled = payload.get('disabledEffectIds')
        enabled = enabled or []
        disabled = disabled or []
        ids: list[str] = []
        for effect in effects:
            match effect:
                case {'effectId': str() as effect_id, 'isForever': True}:
                    default = effect.get('defaultEnabled')
                    if effect_id not in disabled and (effect_id in enabled or default is True):
                        ids.append(effect_id)
        return ids

    @staticmethod
    def infer_display_focus(explicit: str | None, damage_result: Any, has_damage_check: bool) -> str:
        if explicit:
            return explicit
        match damage_result:
            case {'mode': 'DEALT'}:
                return 'dealt'
            case {'mode': 'BOTH'}:
                return 'both'
            case {'mode': 'TAKEN'}:
                return 'taken'
        return 'taken' if has_damage_check else 'both'
