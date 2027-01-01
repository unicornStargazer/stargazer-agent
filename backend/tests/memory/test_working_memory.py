"""分槽记忆、旧库兼容与事务边界。"""

import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path

import pytest

from dokkan_agent.application.runtime.memory_harvester import (
    apply_clarification_reply,
    harvest_tool_result,
    record_pending_clarification,
)
from dokkan_agent.application.runtime.models import ClarificationOption, ClarificationRequested
from dokkan_agent.domain.conversation.errors import ConversationStorageError
from dokkan_agent.domain.conversation.models import (
    AssistantReply,
    ConversationCommand,
    RequestStatus,
)
from dokkan_agent.domain.conversation.ports import ReplyState
from dokkan_agent.domain.memory.models import (
    BOSS_TTL_TURNS,
    MAX_ARCHIVED_THREADS,
    MAX_BOSS_ENTITIES,
    MAX_CARD_CALC_STATES,
    MAX_CARD_ENTITIES,
    QQ_IDLE_ARCHIVE_MS,
    BossEntityBrief,
    CardEntityBrief,
    RollingSummary,
    SessionWorkingMemory,
)
from dokkan_agent.domain.tool.models import JsonValue
from dokkan_agent.infrastructure.memory.migration import migrate_database
from dokkan_agent.infrastructure.memory.sqlite_repository import SqliteConversationRepository


def test_legacy_split_copy_and_boss_expiry() -> None:
    damage: dict[str, JsonValue] = {'bossMapId': 7}
    stacks: dict[str, JsonValue] = {'hit': 2}
    legacy: dict[str, JsonValue] = {'cardId': 42, 'effectStacks': stacks, 'damageCheck': damage}
    memory = SessionWorkingMemory.from_legacy_calc_state(legacy)
    assert 'damageCheck' in legacy
    stacks['hit'] = 8
    damage['bossMapId'] = 9
    assert memory.active_boss is not None
    assert memory.active_boss.damage_check == {'bossMapId': 7}
    state = memory.card_calc_state()
    assert state == {'cardId': 42, 'effectStacks': {'hit': 2}}
    match state['effectStacks']:
        case dict() as effects:
            effects['hit'] = 9
        case _:
            pytest.fail('缺少叠层')

    restored = memory.card_calc_state(42)
    assert restored is not None
    assert restored['effectStacks'] == {'hit': 2}
    memory.turn_index = BOSS_TTL_TURNS
    fresh = memory.is_boss_fresh()
    assert fresh
    memory.turn_index += 1
    expired = memory.is_boss_fresh()
    assert not expired


def test_bounded_slots_evict_by_turn() -> None:
    memory = SessionWorkingMemory()
    largest = max(MAX_CARD_ENTITIES, MAX_BOSS_ENTITIES, MAX_CARD_CALC_STATES)
    turns = range(largest + 1)
    for turn in turns:
        memory.turn_index = turn
        card = CardEntityBrief(turn, '卡', last_turn=turn)
        boss = BossEntityBrief(turn, last_turn=turn)
        memory.record_card_entity(card)
        memory.record_boss_entity(boss)
        memory.record_card_calc(turn, {'cardId': turn, 'damageCheck': {'bossMapId': turn}})
    stale = CardEntityBrief(99, '旧卡', last_turn=0)
    memory.record_card_entity(stale)
    slots: list[tuple[Mapping[int, object], int]] = [(memory.cards, MAX_CARD_ENTITIES), (memory.bosses, MAX_BOSS_ENTITIES), (memory.card_calc_states, MAX_CARD_CALC_STATES)]
    for records, limit in slots:
        keys = list(records)
        expected = list(turns[-limit:])
        assert keys == expected
    states = memory.card_calc_states
    entries = states.values()
    for entry in entries:
        assert 'damageCheck' not in entry.semantic_request


def test_harvest_and_json_roundtrip() -> None:
    memory = SessionWorkingMemory(turn_index=3, last_intent='计算')
    card = {'cardId': 42, 'name': '小空'}
    search: dict[str, object] = {'items': [card, {'cardId': 43, 'name': '大空'}]}
    harvest_tool_result('search_cards', {'data': search}, memory)
    assert not memory.cards
    search['exactMatch'] = True
    harvest_tool_result('search_cards', {'data': search}, memory)
    assert memory.cards[42].last_turn == 3 and 43 not in memory.cards
    profile = {**card, 'passiveEffects': [{'effectId': 'hit'}], 'antiSuperCountermeasures': ['闪避']}
    harvest_tool_result('get_card_detail', {'data': profile}, memory)
    summary = memory.cards[42].key_summary
    assert summary is not None
    assert 'hit' in summary and '闪避' in summary
    phase = {'phaseNumber': 2, 'enemies': [{'name': '古拉'}]}
    boss = {'mapId': 7, 'eventId': 1, 'battles': [{'rounds': [phase]}]}
    harvest_tool_result('get_boss_detail', {'data': boss}, memory)
    assert memory.bosses[7].phases_brief is not None
    assert memory.bosses[7].boss_name == '古拉' and '2' in memory.bosses[7].phases_brief
    memory.record_card_calc(42, {'cardId': 42}, '结果')
    memory.record_active_boss({'bossMapId': 7}, '古拉')
    clarification = ClarificationRequested('选择', '几层？', ())
    record_pending_clarification(clarification, memory)
    assert memory.pending_clarification is not None
    assert memory.pending_clarification.boss_map_id == 7
    memory.rolling_summary = RollingSummary(2, '已选卡')
    data = memory.to_dict()
    for key, identifier in (('cards', '42'), ('bosses', '7'), ('card_calc_states', '42')):
        match data[key]:
            case dict() as entries:
                assert identifier in entries
            case _:
                pytest.fail('缺少记忆槽')
    text = json.dumps(data)
    raw = json.loads(text)
    raw['card_calc_states']['42']['semantic_request']['damageCheck'] = {'bossMapId': 99}
    restored = SessionWorkingMemory.from_dict(raw)
    assert restored == memory


async def test_legacy_fallback_save_commit_and_delete(tmp_path: Path) -> None:
    database = tmp_path / 'memory.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    command = ConversationCommand('s', 'r1', '旧会话')
    reply = AssistantReply('完成')
    await repository.begin_request(command, 'a')
    await repository.commit_reply(command, reply, {'cardId': 42, 'damageCheck': {'bossMapId': 7}})
    memory = await repository.get_working_memory('s')
    assert memory is not None and memory.active_boss is not None
    assert memory.active_boss.damage_check == {'bossMapId': 7}
    assert memory.card_calc_states[42].semantic_request == {'cardId': 42}
    memory.clear_active_boss()
    await repository.save_working_memory('s', memory)
    next_command = ConversationCommand('s', 'r2', '继续')
    await repository.begin_request(next_command, 'a')
    await repository.commit_reply(next_command, reply)
    saved = await repository.get_working_memory('s')
    assert saved == memory
    await repository.delete('s')
    connection = sqlite3.connect(database)
    cursor = connection.execute('SELECT * FROM conversation_working_memory')
    rows = cursor.fetchall()
    connection.close()
    assert rows == []


async def test_memory_failure_rolls_back_reply_and_calc_state(tmp_path: Path) -> None:
    database = tmp_path / 'atomic.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    command = ConversationCommand('s', 'r1', '面板')
    await repository.begin_request(command, 'a')
    connection = sqlite3.connect(database)
    with connection:
        connection.execute("CREATE TRIGGER reject_memory BEFORE INSERT ON conversation_working_memory BEGIN SELECT RAISE(ABORT, 'failed'); END")
    connection.close()
    reply = AssistantReply('完成')
    memory = SessionWorkingMemory(turn_index=1)
    failure = pytest.raises(ConversationStorageError)
    with failure:
        state_update = ReplyState({'cardId': 42}, memory)
        await repository.commit_reply(command, reply, state_update)
    record = await repository.get_request(command)
    history = await repository.history('s')
    state = await repository.get_calc_state('s')
    assert record is not None
    assert record.status == RequestStatus.RUNNING and not history and state is None


def test_thread_pins_enemy_and_archives_only_after_idle_threshold() -> None:
    memory = SessionWorkingMemory.from_dict({'turn_index': 1})
    assert memory.active_thread is None and not memory.archived_threads
    memory.bind_subject_card(42)
    memory.record_active_boss({'bossMapId': 7})
    memory.turn_index += BOSS_TTL_TURNS + 1
    memory.bind_subject_card(42, '悟空')
    raw = memory.to_dict()
    restored = SessionWorkingMemory.from_dict(raw)
    fresh = restored.is_boss_fresh()
    assert fresh and restored == memory
    restored.bind_subject_card(42, reset_enemy=True)
    thread = restored.active_thread
    assert thread and thread.target_enemy is None and restored.active_boss is None
    thread.last_activity_ms = 1
    at_limit = restored.archive_if_idle(QQ_IDLE_ARCHIVE_MS + 1)
    expired = restored.archive_if_idle(QQ_IDLE_ARCHIVE_MS + 2)
    assert not at_limit and expired
    assert restored.active_thread is None and restored.active_card_id is None
    assert restored.archived_threads[0]['subject_card_name'] == '悟空'
    card_ids = range(1, 8)
    for card_id in card_ids:
        restored.bind_subject_card(card_id)
    count = len(restored.archived_threads)
    assert count == MAX_ARCHIVED_THREADS and restored.archived_threads[-1]['subject_card_id'] == 6


def test_structured_confirmation_binds_card_and_isolates_enemy() -> None:
    memory = SessionWorkingMemory()
    card = ClarificationOption('甲', '第一张', state_patch={'card_id': 1034901})
    enemy = ClarificationOption('乙', '极体', state_patch={'enemy_prop_type': '极体', 'enabled_effect_ids': [1]})
    boss = ClarificationOption('丙', '选择mapId=77')
    event = ClarificationRequested('确认', '选哪张？', (card, enemy, boss), selection_mode='multiple')
    record_pending_clarification(event, memory)
    resolved, conflict = apply_clarification_reply('第一张；极体；选择mapId=77', memory)
    assert not conflict and resolved == '第一张；极体；选择mapId=77'
    thread = memory.active_thread
    assert thread and thread.subject_card_id == 1034901 and memory.pending_clarification is None
    assert thread.confirmed_patch['enabled_effect_ids'] == [1]
    assert thread.target_enemy and thread.target_enemy == memory.active_boss
    assert thread.target_enemy.damage_check == {'enemyPropType': '极体', 'bossMapId': 77}
    memory.bind_subject_card(42)
    assert memory.active_thread and not memory.active_thread.confirmed_patch and memory.active_boss is None
