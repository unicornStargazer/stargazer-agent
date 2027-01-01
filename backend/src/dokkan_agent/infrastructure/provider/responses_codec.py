import json
import logging
import re
from dataclasses import dataclass
from typing import Any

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
from dokkan_agent.domain.tool.models import ToolCall

LOGGER = logging.getLogger(__name__)
INVALID = '模型返回了无效的流式数据。'
INCOMPLETE = '模型流提前结束或工具调用不完整。'


def encode_responses_request(request: ModelRequest) -> dict[str, Any]:
    systems: list[str] = []
    items: list[dict[str, Any]] = []
    for msg in request.messages:
        if msg.role == MessageRole.SYSTEM:
            systems.append(msg.content)
        elif msg.role == MessageRole.USER:
            items.append({'role': 'user', 'content': msg.content})
        elif msg.role == MessageRole.ASSISTANT:
            if msg.content or not msg.tool_calls:
                items.append({'role': 'assistant', 'content': msg.content})
            for call in msg.tool_calls:
                items.append({'type': 'function_call', 'call_id': call.id, 'name': call.name, 'arguments': call.arguments})
        elif msg.role == MessageRole.TOOL:
            items.append({'type': 'function_call_output', 'call_id': msg.tool_call_id, 'output': msg.content})
    payload: dict[str, Any] = {'model': request.model, 'stream': True, 'store': False, 'input': items}
    instructions = '\n\n'.join(systems)
    if instructions:
        payload['instructions'] = instructions
    if request.reasoning_effort:
        payload['reasoning'] = {'effort': request.reasoning_effort}
    if request.tools:
        payload['tools'] = [
            {'type': 'function', 'name': tool.name, 'description': tool.description, 'parameters': tool.parameters}
            for tool in request.tools
        ]
    return payload


def _error_label(value: object) -> str:
    # 仅记录短标识，不展开上游错误正文。
    match value:
        case str():
            valid = re.fullmatch(r'(?!sk-)[a-zA-Z0-9_.-]{1,64}', value)
            if valid:
                return value
    return '-'


def _log_error(kind: str, payload: dict[str, Any]) -> None:
    match payload:
        case {'error': dict() as error} | {'response': {'error': dict() as error}}:
            raw_type = error.get('type')
            raw_code = error.get('code')
        case _:
            raw_type = None
            raw_code = payload.get('code')
    err_type = _error_label(raw_type)
    err_code = _error_label(raw_code)
    LOGGER.warning('Responses 上游错误 event=%s type=%s code=%s', kind, err_type, err_code)


def _object(value: Any, reason: str = 'invalid_object') -> dict[str, Any]:
    match value:
        case dict():
            return value
    LOGGER.warning('Responses 流异常 reason=%s', reason)
    raise ModelUnavailableError(INVALID)


def _usage(response: Any) -> list[ModelEvent]:
    if response is None:
        return []
    body = _object(response, 'invalid_usage')
    raw = body.get('usage')
    if raw is None:
        return []
    usage = _object(raw, 'invalid_usage')
    detail = usage.get('output_tokens_details')
    details = _object({} if detail is None else detail, 'invalid_usage')
    inputs = usage.get('input_tokens')
    outputs = usage.get('output_tokens')
    reasoning = details.get('reasoning_tokens')
    total = usage.get('total_tokens')
    for count in (inputs, outputs, reasoning, total):
        kind = type(count)
        if count is not None and (kind is not int or count < 0):
            LOGGER.warning('Responses 流异常 reason=invalid_usage')
            raise ModelUnavailableError(INVALID)
    tokens = TokenUsage(inputs, outputs, reasoning, total)
    event = UsageReported(tokens)
    return [event]


@dataclass(slots=True)
class _Call:
    call_id: str
    name: str = ''
    args: str = ''
    emitted: bool = False


class ResponsesDecoder:
    def __init__(self) -> None:
        self.done = False
        self.had_calls = False
        self._calls: dict[str, _Call] = {}

    def accept(self, data: str) -> list[ModelEvent]:
        text = data.strip()
        if not text:
            return []
        if self.done:
            return []
        if text == '[DONE]':
            events = self.complete_at_eof()
            return events
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as error:
            rows = text.splitlines()
            if '\n' in text:
                lines: list[str] = []
                for row in rows:
                    line = row.strip()
                    if not line:
                        continue
                    if line != '[DONE]' and line[0] != '{':
                        lines.clear()
                        break
                    lines.append(line)
                frame_count = len(lines)
                if frame_count > 1:
                    events = []
                    for line in lines:
                        decoded = self.accept(line)
                        events.extend(decoded)
                    return events
            shapes = {'<': 'html', '{': 'object', '[': 'array'}
            shape = shapes.get(text[0], 'text')
            size = len(text)
            count = len(rows)
            err_msg = error.msg
            LOGGER.warning('Responses 流异常 reason=invalid_json len=%d lines=%d shape=%s err=%s', size, count, shape, err_msg)
            raise ModelUnavailableError(INVALID) from None
        except (ValueError, RecursionError):
            LOGGER.warning('Responses 流异常 reason=invalid_json')
            raise ModelUnavailableError(INVALID) from None
        payload = _object(raw)
        kind = payload.get('type')
        if kind in ('response.failed', 'error'):
            _log_error(kind, payload)
            raise ModelUnavailableError('模型上游请求失败。')
        if kind in ('response.completed', 'response.done', 'response.incomplete'):
            response = payload.get('response')
            events = self._finish(response, kind == 'response.incomplete')
            return events
        if kind in ('response.output_item.added', 'response.output_item.done'):
            raw_item = payload.get('item')
            match raw_item:
                case {'type': 'function_call'}:
                    item = _object(raw_item)
                    item_id = item.get('id')
                    call = self._call(item_id)
                    call_id = item.get('call_id')
                    name = item.get('name')
                    if call_id:
                        call.call_id = call_id
                    if name:
                        call.name = name
                    if kind == 'response.output_item.done':
                        arguments = item.get('arguments')
                        events = self._emit(call, arguments)
                        return events
            return []
        if kind in ('response.function_call_arguments.delta', 'response.function_call_arguments.done'):
            item_id = payload.get('item_id')
            call = self._call(item_id)
            if kind == 'response.function_call_arguments.done':
                payload_name = payload.get('name')
                is_name = isinstance(payload_name, str)
                if is_name and payload_name and not call.name:
                    call.name = payload_name
                arguments = payload.get('arguments')
                events = self._emit(call, arguments)
                return events
            fragment = payload.get('delta', '')
            valid = isinstance(fragment, str)
            if not valid:
                LOGGER.warning('Responses 流异常 reason=invalid_delta')
                raise ModelUnavailableError(INVALID)
            call.args += fragment
            return []
        delta = payload.get('delta')
        is_text = isinstance(delta, str)
        if not is_text or not delta:
            return []
        if kind == 'response.output_text.delta':
            content = ContentDelta(delta)
            return [content]
        if kind in ('response.reasoning_summary_text.delta', 'response.reasoning_text.delta'):
            reasoning = ReasoningDelta(delta)
            return [reasoning]
        return []

    def _call(self, item_id: Any) -> _Call:
        valid = isinstance(item_id, str)
        if not valid or not item_id:
            LOGGER.warning('Responses 流异常 reason=invalid_item_id')
            raise ModelUnavailableError(INVALID)
        calls = self._calls
        call = calls.get(item_id)
        if call is None:
            call = _Call(item_id)
            calls[item_id] = call
        return call

    def _emit(self, call: _Call, arguments: Any) -> list[ModelEvent]:
        # 参数完成和输出项完成可能先后到达。
        if call.emitted:
            return []
        args = arguments or call.args
        # 中转完成帧的空占位不能覆盖真实增量。
        text = isinstance(arguments, str)
        if call.args and text:
            final = arguments.strip()
            buffer = call.args
            fragments = buffer.strip()
            if fragments and final in ('', '{}'):
                args = call.args
        for value in (call.call_id, call.name, args):
            valid = isinstance(value, str)
            if not valid:
                LOGGER.warning('Responses 流异常 reason=non_str_field')
                raise ModelUnavailableError(INVALID)
        if not call.name:
            LOGGER.warning('Responses 流异常 reason=missing_call_name')
            raise ModelUnavailableError(INCOMPLETE)
        tool = ToolCall(call.call_id, call.name, args)
        event = ToolCallReady(tool)
        call.emitted = True
        self.had_calls = True
        return [event]

    def _finish(self, response: Any, incomplete: bool) -> list[ModelEvent]:
        events = _usage(response)
        reason = 'length'
        if not incomplete:
            calls = self._calls
            pending = calls.values()
            for call in pending:
                if call.name and not call.emitted:
                    ready = self._emit(call, call.args)
                    events.extend(ready)
            reason = 'tool_calls' if self.had_calls else 'stop'
        completed = ModelCompleted(reason)
        events.append(completed)
        self.done = True
        return events

    def complete_at_eof(self) -> list[ModelEvent]:
        if self.done:
            return []
        LOGGER.warning('Responses 流异常 reason=eof_before_completed')
        raise ModelUnavailableError(INCOMPLETE)
