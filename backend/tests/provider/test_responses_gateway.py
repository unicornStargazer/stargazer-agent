import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from dokkan_agent.bootstrap.settings import ProfileSettings, ProviderSettings
from dokkan_agent.domain.agent.errors import ModelUnavailableError
from dokkan_agent.domain.agent.models import (
    ContentDelta,
    MessageRole,
    ModelCompleted,
    ModelEvent,
    ModelMessage,
    ModelRequest,
    ReasoningDelta,
    TokenUsage,
    ToolCallReady,
    UsageReported,
)
from dokkan_agent.domain.tool.models import ToolCall, ToolDefinition
from dokkan_agent.infrastructure.provider.openai_compatible import ProviderOptions
from dokkan_agent.infrastructure.provider.responses_codec import (
    ResponsesDecoder,
    encode_responses_request,
)
from dokkan_agent.infrastructure.provider.responses_gateway import (
    OpenAIResponsesGateway,
    responses_endpoint,
)


@pytest.mark.parametrize('suffix, expected', [('/v1/', '/v1/responses'), ('/v1/responses', '/v1/responses'), ('/v1/response/', '/v1/response')])
def test_endpoint(suffix: str, expected: str) -> None:
    endpoint = responses_endpoint('https://test' + suffix)
    assert endpoint == 'https://test' + expected


def test_request() -> None:
    first = ModelMessage(MessageRole.SYSTEM, '甲')
    second = ModelMessage(MessageRole.SYSTEM, '乙')
    user = ModelMessage(MessageRole.USER, '查询')
    reply = ModelMessage(MessageRole.ASSISTANT, '好的')
    call = ToolCall('c', 'lookup', '{}')
    assistant = ModelMessage(MessageRole.ASSISTANT, '', (call,))
    result = ModelMessage(MessageRole.TOOL, '结果', tool_call_id='c')
    tool = ToolDefinition('lookup', '查询', {'type': 'object'})
    request = ModelRequest('m', (first, user, second, reply, assistant, result), (tool,))
    payload = encode_responses_request(request)
    assert payload == {
        'model': 'm', 'stream': True, 'store': False, 'instructions': '甲\n\n乙',
        'input': [
            {'role': 'user', 'content': '查询'},
            {'role': 'assistant', 'content': '好的'},
            {'type': 'function_call', 'call_id': 'c', 'name': 'lookup', 'arguments': '{}'},
            {'type': 'function_call_output', 'call_id': 'c', 'output': '结果'},
        ],
        'tools': [{'type': 'function', 'name': 'lookup', 'description': '查询', 'parameters': {'type': 'object'}}],
    }


def test_reasoning_effort() -> None:
    values: dict[str, Any] = {'id': 'm', 'name': 'M', 'model': 'm', 'reasoningEffort': 'medium'}
    profile = ProfileSettings.model_validate(values)
    assert profile.reasoning_effort == 'medium'
    request = ModelRequest('m', (), reasoning_effort=profile.reasoning_effort)
    payload = encode_responses_request(request)
    assert payload['reasoning'] == {'effort': 'medium'}
    for invalid in ('invalid', None):
        values['reasoningEffort'] = invalid
        error = pytest.raises(ValidationError)
        with error:
            ProfileSettings.model_validate(values)


def test_wire_api() -> None:
    values: dict[str, Any] = {'baseUrl': 'https://test/v1', 'apiKey': 'mock', 'includeStreamUsage': True}
    default = ProviderSettings.model_validate(values)
    assert default.wire_api == 'chat_completions'
    values['wireApi'] = 'responses'
    configured = ProviderSettings.model_validate(values)
    assert configured.wire_api == 'responses'
    values['wireApi'] = 'invalid'
    error = pytest.raises(ValidationError)
    with error:
        ProviderSettings.model_validate(values)


async def collect(frames: list[dict[str, Any]], status: int = 200, mime: str = 'text/event-stream', attempts: int = 1) -> list[ModelEvent]:
    parts = []
    for frame in frames:
        data = json.dumps(frame)
        parts.append(f'data: {data}\n\n')
    body = ''.join(parts)
    count = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        assert request.method == 'POST'
        assert request.url.path == '/v1/responses'
        assert request.headers['authorization'] == 'Bearer mock'
        assert request.headers['accept'] == 'text/event-stream'
        payload = json.loads(request.content)
        assert payload == {'model': 'm', 'input': [], 'stream': True, 'store': False}
        response = httpx.Response(status, headers={'content-type': mime}, text=body)
        return response

    transport = httpx.MockTransport(handle)
    client = httpx.AsyncClient(transport=transport)
    async with client:
        options = ProviderOptions('https://test/v1', 'mock', max_attempts=attempts)
        gateway = OpenAIResponsesGateway(client, options)
        request = ModelRequest('m', ())
        stream = gateway.stream(request)
        try:
            events = [event async for event in stream]
        finally:
            expected = attempts if status in (429, 500) else 1
            assert count == expected
        return events


async def test_stream() -> None:
    item = {'type': 'function_call', 'id': 'i', 'call_id': 'c', 'name': 'lookup'}
    usage = {'input_tokens': 5, 'output_tokens': 4, 'output_tokens_details': {'reasoning_tokens': 2}, 'total_tokens': 9}
    frames: list[dict[str, Any]] = [
        {'type': 'response.created'},
        {'type': 'response.reasoning_summary_text.delta', 'delta': '摘要'},
        {'type': 'response.reasoning_text.delta', 'delta': '推理'},
        {'type': 'response.output_text.delta', 'delta': '查询'},
        {'type': 'response.output_item.added', 'item': item},
        {'type': 'response.function_call_arguments.delta', 'item_id': 'i', 'delta': '{'},
        {'type': 'response.function_call_arguments.delta', 'item_id': 'i', 'delta': '}'},
        {'type': 'response.function_call_arguments.done', 'item_id': 'i'},
        {'type': 'response.output_item.done', 'item': item},
        {'type': 'response.completed', 'response': {'usage': usage}},
    ]
    events = await collect(frames)
    summary = ReasoningDelta('摘要')
    reasoning = ReasoningDelta('推理')
    text = ContentDelta('查询')
    call = ToolCall('c', 'lookup', '{}')
    ready = ToolCallReady(call)
    tokens = TokenUsage(5, 4, 2, 9)
    reported = UsageReported(tokens)
    completed = ModelCompleted('tool_calls')
    assert events == [summary, reasoning, text, ready, reported, completed]


async def test_output_item_done() -> None:
    item = {'type': 'function_call', 'id': 'i', 'name': 'lookup', 'arguments': '{}'}
    events = await collect([{'type': 'response.output_item.done', 'item': item}, {'type': 'response.done'}])
    call = ToolCall('i', 'lookup', '{}')
    ready = ToolCallReady(call)
    completed = ModelCompleted('tool_calls')
    assert events == [ready, completed]


@pytest.mark.parametrize('status', [404, 429, 500, 200])
async def test_http_error_or_non_sse(status: int) -> None:
    error = pytest.raises(ModelUnavailableError)
    with error:
        await collect([], status, 'application/json', 2)


@pytest.mark.parametrize('data', ['[DONE]', '[]', '{', '{"type":"response.failed"}', '{"type":"error"}'])
def test_invalid_stream(data: str) -> None:
    decoder = ResponsesDecoder()
    error = pytest.raises(ModelUnavailableError)
    with error:
        decoder.accept(data)


async def test_name_from_arguments_done() -> None:
    frame = {'type': 'response.function_call_arguments.done', 'item_id': 'i', 'name': 'lookup', 'arguments': '{}'}
    events = await collect([frame, {'type': 'response.completed'}])
    call = ToolCall('i', 'lookup', '{}')
    ready = ToolCallReady(call)
    assert events[0] == ready


async def test_failed_diagnostics(caplog: pytest.LogCaptureFixture) -> None:
    upstream = {'type': 'server_error', 'code': 'overloaded', 'message': 'private message'}
    frame = {'type': 'response.failed', 'response': {'error': upstream}}
    error = pytest.raises(ModelUnavailableError)
    with error:
        await collect([frame], attempts=2)
    assert 'event=response.failed type=server_error code=overloaded' in caplog.text
    assert 'private message' not in caplog.text


@pytest.mark.parametrize('merged', [False, True])
def test_heartbeat_or_merged_frames(merged: bool) -> None:
    decoder = ResponsesDecoder()
    delta = '{"type":"response.output_text.delta","delta":"查询"}'
    done = '{"type":"response.completed"}'
    if merged:
        events = decoder.accept(f'{delta}\n{done}')
    else:
        events = decoder.accept(delta)
        heartbeat = decoder.accept('')
        assert heartbeat == []
        final = decoder.accept(done)
        events.extend(final)
    text = ContentDelta('查询')
    completed = ModelCompleted('stop')
    assert events == [text, completed]


def test_invalid_json_diagnostics(caplog: pytest.LogCaptureFixture) -> None:
    decoder = ResponsesDecoder()
    error = pytest.raises(ModelUnavailableError)
    with error:
        decoder.accept('<html>secret-body</html>')
    assert 'reason=invalid_json len=24 lines=1 shape=html err=Expecting value' in caplog.text
    assert 'secret-body' not in caplog.text


@pytest.mark.parametrize('placeholder', ['{}', ' {} ', '   '])
async def test_empty_done_preserves_arguments(placeholder: str) -> None:
    arguments = '{"card_id":1034901}'
    delta = {'type': 'response.function_call_arguments.delta', 'item_id': 'i', 'delta': arguments}
    done = {'type': 'response.function_call_arguments.done', 'item_id': 'i', 'name': 'get_card_detail', 'arguments': placeholder}
    events = await collect([delta, done, {'type': 'response.completed'}])
    call = ToolCall('i', 'get_card_detail', arguments)
    ready = ToolCallReady(call)
    assert events[0] == ready
