"""对话应用入口；幂等和提交属于会话用例，模型/工具循环由 AgentRunner 承担。"""

import asyncio
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, replace

import anyio

from dokkan_agent.application.conversation.history import complete_turns
from dokkan_agent.application.conversation.profiles import ProfileCatalog
from dokkan_agent.application.conversation.session_locks import SessionLease, SessionLocks
from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.runtime.models import (
    CalculationResultReady,
    ClarificationRequested,
    RunEvent,
    RunFinished,
    RunInput,
    ToolExecutionFinished,
    ToolExecutionStarted,
)
from dokkan_agent.application.runtime.runner import AgentRunner
from dokkan_agent.domain.agent.budget import BudgetExceeded, RunLimits
from dokkan_agent.domain.agent.errors import ModelUnavailableError
from dokkan_agent.domain.agent.models import ContentDelta, ReasoningDelta, UsageReported
from dokkan_agent.domain.conversation.errors import (
    ConversationStorageError,
    InterruptedRequestError,
    RequestConflictError,
)
from dokkan_agent.domain.conversation.models import (
    AssistantReply,
    ConversationCommand,
    ConversationTurn,
    RequestStatus,
)
from dokkan_agent.domain.conversation.ports import (
    ConversationRepository,
    HistoryMessage,
    ReplyState,
)
from dokkan_agent.domain.memory.models import TurnTraceRecord, TurnTranscriptRecord

LOGGER = logging.getLogger(__name__)
type ConversationEvent = ContentDelta | ReasoningDelta | UsageReported | ToolExecutionStarted | ToolExecutionFinished | ClarificationRequested | CalculationResultReady | AssistantReply


@dataclass(frozen=True, slots=True)
class ChatResult:
    """非流式聊天响应中用于立即渲染的附加确定性计算卡片。"""

    reply: AssistantReply
    calculation_results: tuple[CalculationResultReady, ...] = ()
    clarification: ClarificationRequested | None = None


class PreparedConversation:
    """持有一条会话租约；调用方必须消费 stream 或调用 aclose，HTTP 头前即可完成校验。"""

    def __init__(self, service: "ConversationService", lease: SessionLease, request: RunInput, replay: AssistantReply | None) -> None:
        self._service = service
        self._lease = lease
        self._request = request
        self._replay = replay
        self._settled = replay is not None
        self._closed = False
        self._started = False
        self._started_at = time.monotonic()
        self._context: RunContext | None = None

    def _observe(self, context: RunContext) -> None:
        # 失败时没有 RunFinished，保留本次尝试已采集的诊断字段。
        self._context = context

    async def stream(self) -> AsyncGenerator[ConversationEvent, None]:
        """仅提交后产生 AssistantReply 终止结果；它不等于模型的 finish_reason。"""
        if self._started or self._closed:
            raise RuntimeError("会话流只能消费一次")
        self._started = True
        request = self._request
        service = self._service
        repository = service.repository
        try:
            if self._replay is not None:
                if self._replay.reasoning:
                    reasoning = ReasoningDelta(self._replay.reasoning)
                    yield reasoning
                if self._replay.usage is not None:
                    usage = UsageReported(self._replay.usage)
                    yield usage
                content = ContentDelta(self._replay.content)
                yield content
                yield self._replay
                return
            stream = self._run_with_fallback(request)
            closing = aclosing(stream)
            async with closing as events:
                async for profile_id, event in events:
                    match event:
                        case RunFinished():
                            # 回复与变更后的语义请求一起提交，普通聊天不刷新计算态。
                            state = event.result.updated_calc_state
                            if state == request.last_calc_state:
                                state = None
                            memory = event.result.updated_working_memory
                            if memory and memory.active_thread:
                                timestamp = time.time_ns()
                                memory.active_thread.last_activity_ms = timestamp // 1_000_000
                            if memory == request.working_memory:
                                memory = None
                            update = ReplyState(state, memory, event.result.turn_transcript)
                            await repository.commit_reply(request.command, event.result.reply, update, trace=event.result.turn_trace)
                            self._settled = True
                            now = time.monotonic()
                            duration_ms = int((now - self._started_at) * 1000)
                            message = (
                                "会话提交成功 session=%s request=%s profile=%s model_calls=%d "
                                "tool_executions=%d duration_ms=%d"
                            )
                            LOGGER.info(message, request.command.session_id, request.command.request_id, profile_id, event.result.model_calls, event.result.tool_executions, duration_ms)
                            yield event.result.reply
                            return
                        case _:
                            yield event
            raise RuntimeError("Agent 未返回完整结果")
        except Exception as error:
            error_type = type(error)
            code = error_type.__name__
            has_safe_detail = isinstance(error, (BudgetExceeded, ModelUnavailableError))
            if has_safe_detail:
                detail = str(error)
                LOGGER.warning("会话运行失败 session=%s request=%s error_type=%s detail=%s", request.command.session_id, request.command.request_id, code, detail)
            else:
                LOGGER.warning("会话运行失败 session=%s request=%s error_type=%s", request.command.session_id, request.command.request_id, code)
            lease = self._lease
            entry = lease.entry
            command = request.command
            fingerprint = command.fingerprint()
            entry.failures[request.command.request_id] = (fingerprint, error)
            await self._mark_failure(RequestStatus.FAILED, code)
            raise
        finally:
            await self.aclose()

    async def _run_with_fallback(self, active_request: RunInput) -> AsyncGenerator[tuple[str, RunEvent], None]:
        service = self._service
        runner = service.runner
        profiles = service.profiles
        command = active_request.command
        emitted_output = False
        for attempt in (0, 1):
            profile = active_request.profile
            try:
                stream = runner.stream(active_request, service.limits, self._observe)
                closing = aclosing(stream)
                async with closing as events:
                    async for event in events:
                        # 正文或卡片已交付后，不能再拼接另一份回复。
                        visible = isinstance(event, (ContentDelta, ClarificationRequested, CalculationResultReady))
                        if visible:
                            emitted_output = True
                        yield profile.id, event
                return
            except ModelUnavailableError as error:
                fallback_id = profile.fallback_profile_id
                if emitted_output or attempt or not fallback_id:
                    raise
                fallback = profiles.select(fallback_id)
                message = "主模型不可用，自动切换备用模型 session=%s request=%s from=%s to=%s detail=%s"
                LOGGER.warning(message, command.session_id, command.request_id, profile.id, fallback.id, error)
                active_request = replace(active_request, profile=fallback)

    async def _mark_failure(self, status: RequestStatus, code: str) -> None:
        if self._settled:
            return
        service = self._service
        repository = service.repository
        request = self._request
        try:
            command = request.command
            await repository.fail_request(command, status, code)
            context = self._context
            if context:
                trace = context.trace(command.session_id, command.request_id, status.value, code)
            else:
                memory = request.working_memory
                index = memory.turn_index + 1 if memory else 1
                timestamp = time.time_ns()
                trace = TurnTraceRecord(command.session_id, command.request_id, index, status.value, error_type=code, created_at_ms=timestamp // 1_000_000)
            await repository.save_turn_trace(trace)
        except ConversationStorageError:
            # 故障不覆盖原始异常；遗留 running 将在下次启动收敛。
            LOGGER.error("请求状态写回失败 session=%s request=%s", request.command.session_id, request.command.request_id)
        self._settled = True

    async def aclose(self) -> None:
        """放弃或取消运行时标记 interrupted；成功后的重复关闭无副作用。"""
        if self._closed:
            return
        self._closed = True
        try:
            if not self._settled:
                lease = self._lease
                entry = lease.entry
                request = self._request
                command = request.command
                fingerprint = command.fingerprint()
                error = InterruptedRequestError("原请求已中断。")
                entry.failures[command.request_id] = (fingerprint, error)
                # 独立任务防止 asyncio 取消打断状态清理；调用方仍负责关闭上游生成器。
                # ASGI 使用层级取消作用域；仅 asyncio.shield 不能保护其子任务。
                scope = anyio.CancelScope(shield=True)
                with scope:
                    failure = self._mark_failure(RequestStatus.INTERRUPTED, "INTERRUPTED")
                    cleanup = asyncio.create_task(failure)
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        await cleanup
                        raise
        finally:
            service = self._service
            locks = service.locks
            locks.release(self._lease)


class ConversationService:
    def __init__(self, repository: ConversationRepository, runner: AgentRunner, profiles: ProfileCatalog, limits: RunLimits) -> None:
        self.repository = repository
        self.runner = runner
        self.profiles = profiles
        self.limits = limits
        self.locks = SessionLocks()

    async def prepare(self, command: ConversationCommand) -> PreparedConversation:
        """先串行、去重、选择模型再登记 running；失败时释放租约，不执行网络请求。"""
        locks = self.locks
        lease = await locks.acquire(command.session_id)
        repository = self.repository
        profiles = self.profiles
        try:
            failure = None
            if lease.waited:
                entry = lease.entry
                failures = entry.failures
                failure = failures.get(command.request_id)
            if failure:
                fingerprint = command.fingerprint()
                if failure[0] != fingerprint:
                    raise RequestConflictError("请求 ID 已用于其他输入。")
                raise failure[1]
            existing = await repository.get_request(command)
            replay = (
                existing.response
                if existing and existing.status == RequestStatus.SUCCEEDED
                else None
            )
            if replay:
                # 重放不要求旧模型配置仍存在，更不应连接 Provider。
                profile = profiles.default
            else:
                profile_id = command.profile_id
                if not profile_id:
                    profile_id = await repository.get_profile(command.session_id)
                profile = profiles.select(profile_id)
            history: tuple[ConversationTurn, ...] = ()
            last_calc_state = None
            working_memory = None
            transcripts: tuple[TurnTranscriptRecord, ...] = ()
            if replay is None:
                last_calc_state = await repository.get_calc_state(command.session_id)
                working_memory = await repository.get_working_memory(command.session_id)
                session_id = command.session_id
                qq_session = session_id.startswith('qq_')
                archived = False
                if qq_session and working_memory:
                    timestamp = time.time_ns()
                    archived = working_memory.archive_if_idle(timestamp // 1_000_000)
                    if archived:
                        # 先持久化归档，即使本轮模型失败也不恢复旧话题。
                        await repository.save_working_memory(session_id, working_memory)
                        last_calc_state = None
                        LOGGER.info('QQ 闲置话题已归档 session=%s', session_id)
                if working_memory and working_memory.active_thread:
                    topic_id = working_memory.active_thread.thread_id
                    transcripts = await repository.list_transcripts(session_id, topic_id)
                elif working_memory and working_memory.archived_threads and not archived:
                    # QQ 归档后尚未选新卡，只回放最后一个话题之后的消息。
                    last_calc_state = None
                    recent = await repository.list_transcripts(session_id)
                    start = 0
                    indexed = enumerate(recent, 1)
                    for index, item in indexed:
                        if item.topic_id is not None:
                            start = index
                    transcripts = recent[start:]
                    archived = True
                if transcripts:
                    # 规范记录只回放本话题，历史查询接口仍保留完整会话。
                    turns_for_topic = []
                    for record in transcripts:
                        assistant = AssistantReply(record.assistant_text)
                        turn = ConversationTurn(record.user_text, assistant)
                        turns_for_topic.append(turn)
                    history = tuple(turns_for_topic)
                elif not archived:
                    messages = await repository.history(session_id)
                    history = complete_turns(messages)
            request = RunInput(command, profile, history, last_calc_state, working_memory, transcripts=transcripts)
            if replay is None:
                await repository.begin_request(command, profile.id)
                turns = len(history)
                length = len(command.message)
                LOGGER.info('会话请求开始 session=%s request=%s mode=%s profile=%s history_turns=%d msg_len=%d', command.session_id, command.request_id, command.mode, profile.id, turns, length)
            prepared = PreparedConversation(self, lease, request, replay)
            return prepared
        except BaseException:
            try:
                # begin_request 可能已提交但返回前被取消；只收敛同指纹 running，
                # 不会修改已成功记录，也不把尚未创建的请求插入数据库。
                scope = anyio.CancelScope(shield=True)
                with scope:
                    await repository.fail_request(command, RequestStatus.INTERRUPTED, "INTERRUPTED")
            except ConversationStorageError:
                LOGGER.error("准备阶段状态清理失败 session=%s request=%s", command.session_id, command.request_id)
            finally:
                locks.release(lease)
            raise

    async def chat(self, command: ConversationCommand) -> AssistantReply:
        """执行非流式聊天，并保持原有只返回文本答复的接口。"""
        chat_result = await self.chat_with_calculations(command)
        reply = chat_result.reply
        return reply

    async def chat_with_calculations(self, command: ConversationCommand) -> ChatResult:
        """执行非流式对话并保留本轮产生的结构化面板结果。"""
        prepared = await self.prepare(command)
        stream = prepared.stream()
        closing = aclosing(stream)
        calculation_results: list[CalculationResultReady] = []
        clarification: ClarificationRequested | None = None
        async with closing as events:
            async for event in events:
                match event:
                    case ClarificationRequested():
                        clarification = event
                    case CalculationResultReady():
                        calculation = event
                        calculation_results.append(calculation)
                    case AssistantReply():
                        attached_calculations = tuple(calculation_results)
                        result = ChatResult(event, attached_calculations, clarification)
                        return result
        raise RuntimeError("会话未完成")

    async def history(self, session_id: str) -> tuple[HistoryMessage, ...]:
        repository = self.repository
        history = await repository.history(session_id)
        return history

    async def traces(self, session_id: str, limit: int = 10) -> tuple[TurnTraceRecord, ...]:
        repository = self.repository
        records = await repository.list_turn_traces(session_id, limit)
        return records

    async def trace(self, request_id: str) -> TurnTraceRecord | None:
        repository = self.repository
        record = await repository.get_turn_trace(request_id)
        return record

    async def delete(self, session_id: str) -> None:
        locks = self.locks
        lease = await locks.acquire(session_id, reject_busy=True)
        repository = self.repository
        try:
            await repository.delete(session_id)
        finally:
            locks.release(lease)
