"""临时真实 SQLite 与运行器集成：原子性、跨重启幂等、并发和中断恢复。"""
import asyncio
import sqlite3
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from dokkan_agent.application.conversation.profiles import ProfileCatalog
from dokkan_agent.application.conversation.service import ConversationService
from dokkan_agent.application.conversation.session_locks import SessionLease, SessionLocks
from dokkan_agent.application.runtime.models import RunProfile
from dokkan_agent.bootstrap.runtime import create_agent_runner
from dokkan_agent.domain.agent.budget import RunLimits
from dokkan_agent.domain.agent.errors import ModelUnavailableError
from dokkan_agent.domain.agent.models import (
    ContentDelta,
    MessageRole,
    ModelCompleted,
    ModelEvent,
    ModelRequest,
    ReasoningDelta,
    TokenUsage,
    ToolCallReady,
    UsageReported,
)
from dokkan_agent.domain.conversation.errors import (
    ConversationStorageError,
    RequestAttemptsExceeded,
    RequestConflictError,
    SessionBusyError,
)
from dokkan_agent.domain.conversation.models import (
    AssistantReply,
    ConversationCommand,
    RequestStatus,
)
from dokkan_agent.domain.tool.models import JsonValue, ToolCall
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient
from dokkan_agent.infrastructure.memory.migration import migrate_database
from dokkan_agent.infrastructure.memory.sqlite_repository import SqliteConversationRepository
from dokkan_agent.infrastructure.skill.filesystem_catalog import FilesystemSkillCatalog


class ControlledModel:

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []
        self.entered = asyncio.Event()
        self.second_entered = asyncio.Event()
        self.release = asyncio.Event()
        release = self.release
        release.set()
        self.unavailable: set[str] = set()
        self.fail = False
        self.closed = 0

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        requests = self.requests
        requests.append(request)
        entered = self.entered
        entered.set()
        item_count = len(self.requests)
        if item_count >= 2:
            second_entered = self.second_entered
            second_entered.set()
        try:
            release = self.release
            await release.wait()
            reasoning_delta = ReasoningDelta('公开摘要')
            yield reasoning_delta
            if request.model in self.unavailable:
                raise ModelUnavailableError('额度耗尽')
            content_delta = ContentDelta('回答')
            yield content_delta
            if self.fail:
                model_unavailable_error = ModelUnavailableError('模拟网络失败')
                raise model_unavailable_error
            token_usage = TokenUsage(2, 3, 1, 5)
            usage_reported = UsageReported(token_usage)
            yield usage_reported
            model_completed = ModelCompleted('stop')
            yield model_completed
        finally:
            self.closed += 1


def build_service(repository: SqliteConversationRepository, model: ControlledModel, client: DokkanWebClient | None = None, fallback: str | None = None) -> ConversationService:
    run_profile = RunProfile('a', 'model-a', fallback_profile_id=fallback)
    run_profile_2 = RunProfile('b', 'model-b')
    profiles = ProfileCatalog((run_profile, run_profile_2), 'a')
    catalog = FilesystemSkillCatalog(())
    generated_runner = create_agent_runner(model, catalog, client)
    run_limits = RunLimits()
    service = ConversationService(repository, generated_runner, profiles, run_limits)
    return service


async def test_replay_survives_restart_switch_keeps_history_and_delete_cascades(tmp_path: Path) -> None:
    database = tmp_path / 'sessions.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    model = ControlledModel()
    service = build_service(repository, model)
    first = ConversationCommand('s', 'r1', '问题', 'a')
    reply = await service.chat(first)
    token_usage = TokenUsage(2, 3, 1, 5)
    assistant_reply = AssistantReply('回答', '公开摘要', token_usage)
    assert reply == assistant_reply
    restarted_repository = SqliteConversationRepository(database)
    restarted = build_service(restarted_repository, model)
    chat = await restarted.chat(first)
    assert chat == reply
    item_count = len(model.requests)
    assert item_count == 1
    expected_error = pytest.raises(RequestConflictError)
    with expected_error:
        conversation_command = ConversationCommand('s', 'r1', '不同问题', 'a')
        await restarted.chat(conversation_command)
    conversation_command_2 = ConversationCommand('s', 'r2', '继续', 'b')
    await restarted.chat(conversation_command_2)
    conversation_command_3 = ConversationCommand('s', 'r3', '继续')
    await restarted.chat(conversation_command_3)
    assert [request.model for request in model.requests] == ['model-a', 'model-b', 'model-b']
    any_result = any(message.content == '问题' for message in model.requests[1].messages)
    assert any_result
    history = await service.history('s')
    item_count_2 = len(history)
    assert item_count_2 == 6
    await restarted.delete('s')
    history_2 = await service.history('s')
    assert history_2 == ()
    stored_request = await repository.get_request(first)
    assert stored_request is None


async def test_duplicate_waits_without_second_generation_and_other_session_runs(tmp_path: Path) -> None:
    database = tmp_path / 'sessions.sqlite'
    await migrate_database(database)
    model = ControlledModel()
    release = model.release
    release.clear()
    restarted_repository = SqliteConversationRepository(database)
    service = build_service(restarted_repository, model)
    command = ConversationCommand('s', 'r', '问题')
    chat = service.chat(command)
    first = asyncio.create_task(chat)
    entered = model.entered
    await entered.wait()
    chat_2 = service.chat(command)
    duplicate = asyncio.create_task(chat_2)
    conversation_command = ConversationCommand('other', 'r', '问题')
    chat_3 = service.chat(conversation_command)
    other = asyncio.create_task(chat_3)
    expected_error = pytest.raises(SessionBusyError)
    with expected_error:
        await service.delete('s')
    timeout = asyncio.timeout(5)
    async with timeout:
        second_entered = model.second_entered
        await second_entered.wait()
    release_2 = model.release
    release_2.set()
    results = await asyncio.gather(first, duplicate, other)
    assert results[0] == results[1]
    item_count = len(model.requests)
    assert item_count == 2
    assert service.locks._entries == {}


async def test_failed_waiter_does_not_automatically_retry_and_later_attempts_are_bounded(tmp_path: Path) -> None:
    database = tmp_path / 'sessions.sqlite'
    await migrate_database(database)
    model = ControlledModel()
    model.fail = True
    release = model.release
    release.clear()
    repository = SqliteConversationRepository(database)
    service = build_service(repository, model)

    class ObservedLocks(SessionLocks):

        def __init__(self) -> None:
            SessionLocks.__init__(self)
            self.waiter_entered = asyncio.Event()

        async def acquire(self, session_id: str, *, reject_busy: bool=False) -> SessionLease:
            if session_id in self._entries:
                waiter_entered = self.waiter_entered
                waiter_entered.set()
            acquire = await SessionLocks.acquire(self, session_id, reject_busy=reject_busy)
            return acquire
    observed = ObservedLocks()
    service.locks = observed
    command = ConversationCommand('s', 'r', '问题')
    chat = service.chat(command)
    first = asyncio.create_task(chat)
    entered = model.entered
    await entered.wait()
    chat_2 = service.chat(command)
    duplicate = asyncio.create_task(chat_2)
    timeout = asyncio.timeout(5)
    async with timeout:
        waiter_entered = observed.waiter_entered
        await waiter_entered.wait()
    release_2 = model.release
    release_2.set()
    results = await asyncio.gather(first, duplicate, return_exceptions=True)
    unavailable_results = []
    for result in results:
        unavailable = isinstance(result, ModelUnavailableError)
        unavailable_results.append(unavailable)
    all_unavailable = all(unavailable_results)
    assert all_unavailable
    item_count = len(model.requests)
    assert item_count == 1
    range_result = range(2)
    for _ in range_result:
        expected_error = pytest.raises(ModelUnavailableError)
        with expected_error:
            await service.chat(command)
    expected_error_2 = pytest.raises(RequestAttemptsExceeded)
    with expected_error_2:
        await service.chat(command)
    history = await service.history('s')
    assert history == ()
    record = await repository.get_request(command)
    assert record and record.attempt == 3 and (record.status == RequestStatus.FAILED)


async def test_cancel_closes_upstream_releases_lock_and_restart_recovers_running(tmp_path: Path) -> None:
    database = tmp_path / 'sessions.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    model = ControlledModel()
    release = model.release
    release.clear()
    service = build_service(repository, model)
    command = ConversationCommand('s', 'r', '问题')
    chat = service.chat(command)
    running = asyncio.create_task(chat)
    entered = model.entered
    await entered.wait()
    running.cancel()
    expected_error = pytest.raises(asyncio.CancelledError)
    with expected_error:
        await running
    assert model.closed == 1
    assert service.locks._entries == {}
    record = await repository.get_request(command)
    assert record and record.status == RequestStatus.INTERRUPTED
    history = await repository.history('s')
    assert history == ()
    await repository.begin_request(command, 'a')
    recovered_count = await repository.recover_interrupted()
    assert recovered_count == 1
    release_2 = model.release
    release_2.set()
    await service.chat(command)
    succeeded = await repository.get_request(command)
    assert succeeded and succeeded.status == RequestStatus.SUCCEEDED


async def test_second_message_failure_rolls_back_whole_turn(tmp_path: Path) -> None:
    database = tmp_path / 'sessions.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    command = ConversationCommand('s', 'r', '问题')
    await repository.begin_request(command, 'a')
    database_connection = sqlite3.connect(database)
    with database_connection as connection:
        connection.execute("CREATE TRIGGER fail_assistant BEFORE INSERT ON conversation_messages WHEN NEW.role='assistant' BEGIN SELECT RAISE(ABORT, 'test failure'); END")
    expected_error = pytest.raises(ConversationStorageError)
    with expected_error:
        assistant_reply = AssistantReply('回答')
        await repository.commit_reply(command, assistant_reply)
    history = await repository.history('s')
    assert history == ()
    stored_profile = await repository.get_profile('s')
    assert stored_profile is None
    record = await repository.get_request(command)
    assert record and record.status == RequestStatus.RUNNING


async def test_cancel_after_running_commit_during_prepare_marks_interrupted(tmp_path: Path) -> None:
    database = tmp_path / 'sessions.sqlite'
    await migrate_database(database)
    registered = asyncio.Event()

    class PausedRepository(SqliteConversationRepository):

        async def begin_request(self, command: ConversationCommand, profile_id: str) -> None:
            await SqliteConversationRepository.begin_request(self, command, profile_id)
            registered.set()
            event = asyncio.Event()
            await event.wait()
    repository = PausedRepository(database)
    model = ControlledModel()
    service = build_service(repository, model)
    command = ConversationCommand('s', 'r', '问题')
    prepare = service.prepare(command)
    task = asyncio.create_task(prepare)
    await registered.wait()
    task.cancel()
    expected_error = pytest.raises(asyncio.CancelledError)
    with expected_error:
        await task
    record = await repository.get_request(command)
    assert record and record.status == RequestStatus.INTERRUPTED
    assert service.locks._entries == {}
    assert model.requests == []


async def test_abandoned_prepared_request_can_release_without_starting_generator(tmp_path: Path) -> None:
    database = tmp_path / 'sessions.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    model = ControlledModel()
    service = build_service(repository, model)
    command = ConversationCommand('s', 'r', '问题')
    prepared = await service.prepare(command)
    await prepared.aclose()
    await prepared.aclose()
    record = await repository.get_request(command)
    assert record and record.status == RequestStatus.INTERRUPTED
    assert service.locks._entries == {}
    assert model.requests == []


async def test_calc_state_failure_rolls_back_reply_profile_and_request(tmp_path: Path) -> None:
    database = tmp_path / 'atomic.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    first = ConversationCommand('s', 'r1', '首算')
    reply = AssistantReply('面板')
    original: dict[str, JsonValue] = {'cardId': 42, 'effectStacks': {'hit': 2}}
    await repository.begin_request(first, 'a')
    await repository.commit_reply(first, reply, calc_state=original)
    history = await repository.history('s')
    second = ConversationCommand('s', 'r2', '改为三层', 'b')
    await repository.begin_request(second, 'b')
    connection = sqlite3.connect(database)
    with connection:
        connection.execute("CREATE TRIGGER reject_state BEFORE INSERT ON conversation_calc_states BEGIN SELECT RAISE(ABORT, 'state failure'); END")
    connection.close()
    failure = pytest.raises(ConversationStorageError)
    with failure:
        await repository.commit_reply(second, reply, calc_state={'cardId': 42, 'effectStacks': {'hit': 3}})
    reopened = SqliteConversationRepository(database)
    after = await reopened.history('s')
    profile = await reopened.get_profile('s')
    record = await reopened.get_request(second)
    state = await reopened.get_calc_state('s')
    assert after == history and profile == 'a'
    assert record and record.status == RequestStatus.RUNNING
    assert state == original


class PanelModel(ControlledModel):
    tool_name = 'calc_card_panel'
    search_first = False

    def __init__(self, arguments: str) -> None:
        ControlledModel.__init__(self)
        self.arguments = arguments

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        requests = self.requests
        requests.append(request)
        if request.messages[-1].role == MessageRole.USER:
            if self.search_first:
                search = ToolCall('search', 'search_cards', '{"keyword":"目标卡"}')
                search_ready = ToolCallReady(search)
                yield search_ready
            call = ToolCall('panel', self.tool_name, self.arguments)
            ready = ToolCallReady(call)
            yield ready
            end = ModelCompleted('tool_calls')
        else:
            text = ContentDelta('已计算')
            yield text
            end = ModelCompleted('stop')
        yield end


async def test_panel_patch_restores_server_state_across_restart_and_plain_chat(tmp_path: Path) -> None:
    database = tmp_path / 'restore.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    client = create_autospec(DokkanWebClient, instance=True)
    post = client.post
    original = {'cardId': 42, 'stateKey': 'eza', 'saBoostNodes': 15, 'effectStacks': {'hit': 2}, 'ki': 24}
    updated = {**original, 'ki': 18}
    response = {'panelResult': {'attackResult': {'finalValue': 100}}, 'translatedPanelRequest': {'leaderAtkPct': 220}, 'combatSnapshot': {}}
    post.side_effect = [{**response, 'semanticRequest': original}, {**response, 'semanticRequest': updated}]
    first_model = PanelModel('{"card_id":42}')
    service = build_service(repository, first_model, client)
    first = ConversationCommand('s', 'r1', '首算')
    await service.chat(first)
    stored = await repository.get_calc_state('s')
    assert stored == original
    plain = ControlledModel()
    chat_service = build_service(repository, plain)
    chat = ConversationCommand('s', 'r2', '谢谢')
    await chat_service.chat(chat)
    reopened = SqliteConversationRepository(database)
    model = PanelModel('{"patch_previous":true,"ki":18}')
    restarted = build_service(reopened, model, client)
    patch = ConversationCommand('s', 'r3', '改成18气')
    await restarted.chat(patch)
    post.assert_awaited_with('/agent/calc/evaluate', updated)
    summaries = [message.content for message in model.requests[0].messages if message.role == MessageRole.SYSTEM and 'patch_previous=True' in message.content]
    summary, = summaries
    assert 'effectStacks' in summary and 'hit' in summary and 'saBoostNodes' in summary and '42' in summary
    await restarted.chat(first)
    latest = await reopened.get_calc_state('s')
    other = await reopened.get_calc_state('other')
    assert latest == updated and other is None
    assert post.await_count == 2
    await restarted.delete('s')
    deleted = await reopened.get_calc_state('s')
    assert deleted is None


async def test_panel_switch_restores_card_without_previous_boss(tmp_path: Path) -> None:
    database = tmp_path / 'switch.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    client = create_autospec(DokkanWebClient, instance=True)
    post = client.post
    card_a = {'cardId': 42, 'effectStacks': {'hit': 2}, 'ki': 24}
    card_b = {'cardId': 99, 'effectStacks': {'avoid': 3}, 'ki': 12}
    updated = {**card_a, 'ki': 18}
    response = {'panelResult': {'attackResult': {'finalValue': 100}}, 'translatedPanelRequest': {}, 'combatSnapshot': {}}
    first = {**card_a, 'damageCheck': {'bossMapId': 7}}
    # 换卡先查到目标，再验证各卡面板独立恢复。
    post.side_effect = [
        {**response, 'semanticRequest': first}, {'items': [{'cardId': 99, 'cardName': '乙'}]},
        {**response, 'semanticRequest': card_b}, {'items': [{'cardId': 42, 'cardName': '甲'}]},
        {**response, 'semanticRequest': updated},
    ]
    arguments = ['{"card_id":42,"boss_map_id":7}', '{"card_id":99,"patch_previous":true}', '{"card_id":42,"patch_previous":true,"ki":18}']
    turns = enumerate(arguments, start=1)
    for index, raw in turns:
        model = PanelModel(raw)
        model.search_first = index > 1
        service = build_service(repository, model, client)
        command = ConversationCommand('s', f'r{index}', '计算')
        await service.chat(command)
    assert post.await_args_list[2].args[1] == {'cardId': 99}
    post.assert_awaited_with('/agent/calc/evaluate', updated)
    memory = await repository.get_working_memory('s')
    assert memory is not None
    assert memory.turn_index == 3 and memory.active_card_id == 42
    assert memory.active_boss is None
    assert memory.card_calc_states[42].semantic_request == updated
    assert memory.card_calc_states[99].semantic_request == card_b


async def test_fallback_after_reasoning_commits_once(tmp_path: Path) -> None:
    database = tmp_path / 'sessions.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    model = ControlledModel()
    model.unavailable = {'model-a'}
    service = build_service(repository, model, fallback='b')
    command = ConversationCommand('s', 'r1', '问题', 'a')
    reply = await service.chat(command)
    replay = await service.chat(command)
    assert reply.content == '回答'
    assert replay == reply
    models = [request.model for request in model.requests]
    assert models == ['model-a', 'model-b']


async def test_qq_idle_archives_topic_and_omits_old_history(tmp_path: Path) -> None:
    database = tmp_path / 'qq.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    model = ControlledModel()
    service = build_service(repository, model)
    first = ConversationCommand('qq_123', 'first', '旧消息 cardId=1034201')
    await service.chat(first)
    memory = await repository.get_working_memory('qq_123')
    assert memory and memory.active_thread and memory.active_thread.last_activity_ms > 0
    memory.active_thread.last_activity_ms = 1
    await repository.save_working_memory('qq_123', memory)
    second = ConversationCommand('qq_123', 'second', '新消息')
    await service.chat(second)
    updated = await repository.get_working_memory('qq_123')
    assert updated and updated.active_thread is None
    assert updated.archived_threads[0]['subject_card_id'] == 1034201
    sent = ''.join(message.content for message in model.requests[-1].messages)
    assert '旧消息' not in sent and '1034201' not in sent
    history = await service.history('qq_123')
    assert history[0].content == first.message
    model.fail = True
    failed = ConversationCommand('qq_123', 'failed', '私密内容')
    failure = pytest.raises(ModelUnavailableError)
    with failure:
        await service.chat(failed)
    trace = await service.trace('failed')
    assert trace and trace.status == 'failed' and trace.error_type == 'ModelUnavailableError'
    assert trace.model_calls == 1 and trace.turn_index == 3
    text = str(trace)
    assert '私密内容' not in text and '模拟网络失败' not in text


async def test_trace_failure_rolls_back_whole_reply(tmp_path: Path) -> None:
    database = tmp_path / 'trace-atomic.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    connection = sqlite3.connect(database)
    with connection:
        connection.execute("CREATE TRIGGER reject_success BEFORE INSERT ON agent_turn_traces WHEN json_extract(NEW.trace_json, '$.status') = 'succeeded' BEGIN SELECT RAISE(ABORT, 'trace failure'); END")
    connection.close()
    model = ControlledModel()
    service = build_service(repository, model)
    command = ConversationCommand('s', 'r', 'cardId=1034901')
    failure = pytest.raises(ConversationStorageError)
    with failure:
        await service.chat(command)
    messages = await service.history('s')
    memory = await repository.get_working_memory('s')
    trace = await service.trace('r')
    transcripts = await repository.list_transcripts('s')
    assert not transcripts
    assert not messages and memory is None
    assert trace and trace.status == 'failed' and trace.subject_card_id == 1034901


async def test_failed_tool_transcript_follows_only_current_topic(tmp_path: Path) -> None:
    database = tmp_path / 'transcripts.sqlite'
    await migrate_database(database)
    repository = SqliteConversationRepository(database)
    client = create_autospec(DokkanWebClient, instance=True)
    model = PanelModel('{"card_id":"1034901","unexpected":"private"}')
    model.tool_name = 'get_card_detail'
    service = build_service(repository, model, client)
    first = ConversationCommand('s', 'first', '查这张卡')
    await service.chat(first)
    reopened = SqliteConversationRepository(database)
    records = await reopened.list_transcripts('s')
    record, = records
    call, = record.calls
    assert record.topic_id and record.user_text == first.message and record.assistant_text == '已计算'
    assert call.tool_name == 'get_card_detail' and not call.ok and call.error_code == 'INVALID_ARGUMENTS'
    assert call.arg_keys == ('card_id',)
    retry_model = ControlledModel()
    restarted = build_service(reopened, retry_model, client)
    retry = ConversationCommand('s', 'retry', '再查一下')
    await restarted.chat(retry)
    sent, = retry_model.requests
    assert sent.messages[:2] == model.requests[0].messages[:2]
    assert sent.messages[2].content == first.message
    assert 'INVALID_ARGUMENTS' in sent.messages[-2].content and 'get_card_detail' in sent.messages[-2].content
    assert sent.messages[-1].content == retry.message
    switch = ConversationCommand('s', 'switch', 'cardId=42')
    await restarted.chat(switch)
    follow = ConversationCommand('s', 'follow', '再查一下')
    await restarted.chat(follow)
    for request in retry_model.requests[1:]:
        contents = ''.join(message.content for message in request.messages)
        assert 'INVALID_ARGUMENTS' not in contents and first.message not in contents
    previous = await reopened.list_transcripts('s', record.topic_id, limit=1)
    assert previous[0].turn_index == 2
