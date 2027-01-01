"""薄 HTTP 路由：只做 DTO 转换和协议事件映射，会话事务交给应用服务。"""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import cast

from fastapi import APIRouter, Request
from pydantic import ValidationError

from dokkan_agent.application.conversation.service import PreparedConversation
from dokkan_agent.application.runtime.models import (
    CalculationResultReady,
    ClarificationRequested,
    ToolExecutionFinished,
    ToolExecutionStarted,
)
from dokkan_agent.domain.agent.models import ContentDelta, ReasoningDelta, UsageReported
from dokkan_agent.domain.conversation.models import AssistantReply
from dokkan_agent.interfaces.http.error_mapper import ApiError, map_error
from dokkan_agent.interfaces.http.errors import ErrorCode
from dokkan_agent.interfaces.http.schemas import (
    CalculationResultResponse,
    ChatResponse,
    DeleteHistoryResponse,
    HistoryResponse,
    MessageResponse,
    ProfilesResponse,
    StatusResponse,
    TokenUsageResponse,
    TraceLookup,
    TraceQuery,
    TraceResponse,
    TracesResponse,
)
from dokkan_agent.interfaces.http.services import get_services
from dokkan_agent.interfaces.http.sse import (
    CalculationResultEvent,
    ChunkEvent,
    ClarificationEvent,
    ClarificationOptionDto,
    DoneEvent,
    ErrorEvent,
    ReasoningEvent,
    ToolEndEvent,
    ToolStartEvent,
    UsageEvent,
    encode_event,
)
from dokkan_agent.interfaces.http.streaming_response import (
    ConversationStreamingResponse,
    until_disconnect,
)
from dokkan_agent.interfaces.http.validation import read_chat_request, read_session_query

router = APIRouter(prefix="/api")


@router.get("/status", response_model=StatusResponse, response_model_exclude_none=True)
async def status(request: Request) -> StatusResponse:
    services = get_services(request)
    response = StatusResponse(ready=True, model=services.default_profile.model, conversation_storage="sqlite", default_profile=services.default_profile)
    return response


@router.get("/profiles", response_model=ProfilesResponse, response_model_exclude_none=True)
async def profiles(request: Request) -> ProfilesResponse:
    services = get_services(request)
    available = list(services.profiles)
    response = ProfilesResponse(profiles=available)
    return response


@router.get("/history", response_model=HistoryResponse, response_model_exclude_none=True)
async def history(request: Request) -> HistoryResponse:
    query = read_session_query(request)
    services = get_services(request)
    conversations = services.conversations
    messages = await conversations.history(query.session_id)
    responses: list[MessageResponse] = []
    for message in messages:
        if message.reply:
            response_message = MessageResponse.from_reply(message.reply)
        else:
            response_message = MessageResponse(role="user", content=message.content)
        responses.append(response_message)
    response = HistoryResponse(messages=responses)
    return response


@router.delete("/history", response_model=DeleteHistoryResponse, response_model_exclude_none=True)
async def delete_history(request: Request) -> DeleteHistoryResponse:
    query = read_session_query(request)
    services = get_services(request)
    conversations = services.conversations
    await conversations.delete(query.session_id)
    response = DeleteHistoryResponse()
    return response


@router.post("/chat", response_model=ChatResponse, response_model_exclude_none=True)
async def chat(request: Request) -> ChatResponse:
    body = await read_chat_request(request)
    services = get_services(request)
    conversations = services.conversations
    command = body.to_command()
    operation = conversations.chat_with_calculations(command)
    chat_result = await until_disconnect(request, operation)
    message = MessageResponse.from_reply(chat_result.reply)
    calculation_results: list[CalculationResultResponse] = []
    for item in chat_result.calculation_results:
        result_card = CalculationResultResponse(calculation_type=item.calculation_type, data=item.data, parameters=item.parameters)
        calculation_results.append(result_card)
    response = ChatResponse(message=message, calculation_results=calculation_results)
    return response


@router.post("/chat/stream")
async def stream_chat(request: Request) -> ConversationStreamingResponse:
    body = await read_chat_request(request)
    services = get_services(request)
    conversations = services.conversations
    command = body.to_command()
    operation = conversations.prepare(command)
    prepared = await until_disconnect(request, operation, PreparedConversation.aclose)
    events = _stream_events(prepared)
    response = ConversationStreamingResponse(events, prepared)
    return response


async def _stream_events(prepared: PreparedConversation) -> AsyncGenerator[bytes, None]:
    """将 Agent 运行事件转码为稳定的 SSE 前端协议。"""
    try:
        stream = prepared.stream()
        stream_context = aclosing(stream)
        async with stream_context as events:
            async for event in events:
                is_content = isinstance(event, ContentDelta)
                if is_content:
                    content_delta = cast(ContentDelta, event)
                    chunk_event = ChunkEvent(content=content_delta.content)
                    encoded = encode_event(chunk_event)
                    yield encoded
                    continue
                is_reasoning = isinstance(event, ReasoningDelta)
                if is_reasoning:
                    reasoning_delta = cast(ReasoningDelta, event)
                    reasoning_event = ReasoningEvent(content=reasoning_delta.content)
                    encoded = encode_event(reasoning_event)
                    yield encoded
                    continue
                is_usage = isinstance(event, UsageReported)
                if is_usage:
                    usage_report = cast(UsageReported, event)
                    usage = usage_report.usage
                    usage_response = TokenUsageResponse(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens, reasoning_tokens=usage.reasoning_tokens, total_tokens=usage.total_tokens)
                    usage_event = UsageEvent(usage=usage_response)
                    encoded = encode_event(usage_event)
                    yield encoded
                    continue
                is_tool_start = isinstance(event, ToolExecutionStarted)
                if is_tool_start:
                    tool_started = cast(ToolExecutionStarted, event)
                    start_event = ToolStartEvent(call_id=tool_started.call_id, tool_name=tool_started.tool_name)
                    encoded = encode_event(start_event)
                    yield encoded
                    continue
                is_tool_end = isinstance(event, ToolExecutionFinished)
                if is_tool_end:
                    tool_finished = cast(ToolExecutionFinished, event)
                    end_event = ToolEndEvent(call_id=tool_finished.call_id, tool_name=tool_finished.tool_name, success=tool_finished.success, duration_ms=tool_finished.duration_ms, error_code=tool_finished.error_code)
                    encoded = encode_event(end_event)
                    yield encoded
                    continue
                is_clarification = isinstance(event, ClarificationRequested)
                if is_clarification:
                    clarify = cast(ClarificationRequested, event)
                    option_dtos: list[ClarificationOptionDto] = []
                    for opt in clarify.options:
                        dto = ClarificationOptionDto(label=opt.label, reply_text=opt.reply_text, description=opt.description, exclusive_group=opt.exclusive_group, card_icon=opt.card_icon, state_patch=opt.state_patch)
                        option_dtos.append(dto)
                    clarify_event = ClarificationEvent(title=clarify.title, question=clarify.question, options=option_dtos, allow_custom_input=clarify.allow_custom_input, selection_mode=clarify.selection_mode)
                    encoded = encode_event(clarify_event)
                    yield encoded
                    continue
                is_calculation_result = isinstance(event, CalculationResultReady)
                if is_calculation_result:
                    calculation = cast(CalculationResultReady, event)
                    result_event = CalculationResultEvent(calculation_type=calculation.calculation_type, data=calculation.data, parameters=calculation.parameters)
                    encoded = encode_event(result_event)
                    yield encoded
                    continue
                is_reply = isinstance(event, AssistantReply)
                if is_reply:
                    done_event = DoneEvent()
                    encoded = encode_event(done_event)
                    yield encoded
    except Exception as error:
        mapped = map_error(error)
        error_event = ErrorEvent(code=mapped.code, message=mapped.message)
        encoded = encode_event(error_event)
        yield encoded


@router.get('/debug/traces')
@router.get('/debug/traces/', include_in_schema=False)
async def traces(request: Request) -> TracesResponse:
    params = request.query_params
    sessions = params.getlist('sessionId')
    if not sessions or sessions == ['']:
        raise ApiError(404, ErrorCode.TRACE_NOT_FOUND, '未找到轮次诊断记录。')
    session = read_session_query(request)
    limits = params.getlist('limit')
    try:
        count = len(limits)
        if count > 1:
            raise ValueError
        raw_limit = limits[0] if limits else '10'
        digits = raw_limit.isdecimal()
        if not digits:
            raise ValueError
        limit = int(raw_limit)
        query = TraceQuery(session_id=session.session_id, limit=limit)
    except ValueError:
        raise ApiError(400, ErrorCode.INVALID_REQUEST, 'limit 必须为 1 至 50 的整数。') from None
    services = get_services(request)
    conversations = services.conversations
    records = await conversations.traces(query.session_id, query.limit)
    items = []
    for record in records:
        item = TraceResponse.model_validate(record, from_attributes=True)
        items.append(item)
    response = TracesResponse(traces=items)
    return response


@router.get('/debug/traces/{request_id}')
async def trace(request: Request, request_id: str) -> TraceResponse:
    try:
        query = TraceLookup(request_id=request_id)
    except ValidationError:
        raise ApiError(400, ErrorCode.INVALID_REQUEST, 'requestId 无效。') from None
    services = get_services(request)
    conversations = services.conversations
    record = await conversations.trace(query.request_id)
    if record is None:
        raise ApiError(404, ErrorCode.TRACE_NOT_FOUND, '未找到轮次诊断记录。')
    response = TraceResponse.model_validate(record, from_attributes=True)
    return response
