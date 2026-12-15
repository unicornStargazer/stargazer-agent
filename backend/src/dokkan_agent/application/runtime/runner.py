"""单 Agent 有界循环；只处理统一模型事件和工具结果，不硬编码领域 Skill 流程。"""

import json
import re
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import cast

from dokkan_agent.application.runtime.aggregation import RunAggregation
from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.runtime.context_builder import ContextBuilder, tool_result_message
from dokkan_agent.application.runtime.model_call import ModelCallCollector
from dokkan_agent.application.runtime.models import (
    ClarificationOption,
    CalculationResultReady,
    ClarificationRequested,
    ModelProtocolError,
    RunEvent,
    RunFinished,
    RunInput,
    RunResult,
    ToolExecutionFinished,
    ToolExecutionStarted,
)
from dokkan_agent.application.tool.registry import ToolRegistry
from dokkan_agent.domain.agent.budget import RunBudget, RunLimits
from dokkan_agent.domain.agent.errors import ModelCapabilityError
from dokkan_agent.domain.agent.models import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    UsageReported,
)
from dokkan_agent.domain.agent.ports import ModelGateway
from dokkan_agent.domain.conversation.models import AssistantReply
from dokkan_agent.domain.tool.models import JsonValue, ToolCall, ToolResult

CLARIFICATION_TOOL_NAME = "ask_user_clarification"
CARD_ID_PATTERN = re.compile(r"\b(\d{6,8})\b")
TITLE_ICON_PREFIX = "title:"


def _record_card_icon(record: object, icon_map: dict[str, str]) -> None:
    """从单张卡片数据中记录 cardId 与称号对应的头像地址。"""
    is_dict = isinstance(record, dict)
    if not is_dict:
        return
    raw_id = record.get("cardId")
    raw_icon = record.get("cardIcon")
    icon_ok = isinstance(raw_icon, str)
    if raw_id is None or not icon_ok:
        return
    icon_url = raw_icon.strip()
    if not icon_url:
        return
    card_id = str(raw_id)
    icon_map[card_id] = icon_url
    raw_title = record.get("title")
    title_ok = isinstance(raw_title, str)
    if not title_ok:
        return
    title_text = raw_title.strip()
    title_len = len(title_text)
    if title_len >= 2:
        icon_map[f"{TITLE_ICON_PREFIX}{title_text}"] = icon_url


def _collect_card_icons(tool_name: str, payload: object, icon_map: dict[str, str]) -> None:
    """收集本轮查卡工具返回中的卡片头像，供澄清选项自动回填。"""
    is_card_tool = tool_name in {"search_cards", "get_card_detail"}
    is_dict = isinstance(payload, dict)
    if not (is_card_tool and is_dict):
        return
    data = payload.get("data")
    data_is_dict = isinstance(data, dict)
    if not data_is_dict:
        return
    if tool_name == "get_card_detail":
        _record_card_icon(data, icon_map)
        return
    items = data.get("items")
    items_is_list = isinstance(items, list)
    if not items_is_list:
        return
    for item in items:
        _record_card_icon(item, icon_map)


def _resolve_option_icon(raw_icon: object, candidates: tuple[str, ...], icon_map: dict[str, str]) -> str | None:
    """优先使用显式头像，否则按 cardId 或卡片称号从本轮查卡结果自动匹配。"""
    icon_ok = isinstance(raw_icon, str)
    if icon_ok:
        cleaned = raw_icon.strip()
        if cleaned:
            return cleaned
    if not icon_map:
        return None
    for text in candidates:
        matches = CARD_ID_PATTERN.findall(text)
        for card_id in matches:
            matched = icon_map.get(card_id)
            if matched:
                return matched
    prefix_len = len(TITLE_ICON_PREFIX)
    joined = " ".join(candidates)
    entries = icon_map.items()
    for key, icon_url in entries:
        is_title_key = key.startswith(TITLE_ICON_PREFIX)
        if not is_title_key:
            continue
        title_text = key[prefix_len:]
        if title_text and title_text in joined:
            return icon_url
    return None


def _extract_clarification(payload: object, icon_map: dict[str, str] | None = None) -> ClarificationRequested | None:
    """校验澄清工具输出并构造前端所需的选择事件。"""
    is_dict = isinstance(payload, dict)
    if not is_dict:
        return None
    title = payload.get("title")
    question = payload.get("question")
    raw_options = payload.get("options")
    allow_custom = payload.get("allow_custom_input", True)
    selection_mode = payload.get("selection_mode", "single")
    title_ok = isinstance(title, str)
    question_ok = isinstance(question, str)
    options_ok = isinstance(raw_options, list)
    if not (title_ok and question_ok and options_ok):
        return None
    icons = icon_map if icon_map is not None else {}
    options: list[ClarificationOption] = []
    for item in raw_options:
        item_ok = isinstance(item, dict)
        if not item_ok:
            continue
        label = item.get("label")
        reply_text = item.get("reply_text")
        description = item.get("description")
        exclusive_group = item.get("exclusive_group")
        raw_icon = item.get("card_icon")
        label_ok = isinstance(label, str)
        reply_ok = isinstance(reply_text, str)
        if label_ok and reply_ok:
            desc_ok = isinstance(description, str)
            desc_str = description if desc_ok else None
            group_ok = isinstance(exclusive_group, str)
            group_value = exclusive_group if group_ok else None
            candidates = (reply_text, label, desc_str or "")
            card_icon = _resolve_option_icon(raw_icon, candidates, icons)
            option = ClarificationOption(label=label, reply_text=reply_text, description=desc_str, exclusive_group=group_value, card_icon=card_icon)
            options.append(option)
    if not options:
        return None
    allow_flag = bool(allow_custom)
    option_tuple = tuple(options)
    mode = selection_mode if selection_mode in {"single", "multiple"} else "single"
    event = ClarificationRequested(title=title, question=question, options=option_tuple, allow_custom_input=allow_flag, selection_mode=mode)
    return event


def _calculation_result_event(call: ToolCall, result: ToolResult) -> CalculationResultReady | None:
    """提取成功的面板计算输出与调用参数，生成前端结果卡片事件。"""
    is_panel_call = call.name == "calc_card_panel"
    tool_success = result.success
    result_payload = result.payload
    payload_is_dict = isinstance(result_payload, dict)
    if not is_panel_call or not tool_success or not payload_is_dict:
        return None
    payload = cast(dict[str, JsonValue], result_payload)
    success_value = payload.get("ok")
    is_success = success_value is True
    raw_data = payload.get("data")
    data_is_dict = isinstance(raw_data, dict)
    if not is_success or not data_is_dict:
        return None
    raw_card_data = cast(dict[str, JsonValue], raw_data)
    has_attack = "attackResult" in raw_card_data
    has_defense = "defenseBreakdown" in raw_card_data
    has_panel_output = has_attack or has_defense
    if not has_panel_output:
        return None
    raw_parameters = payload.get("parameters")
    parameters_are_dict = isinstance(raw_parameters, dict)
    if not parameters_are_dict:
        try:
            raw_parameters = json.loads(call.arguments)
        except (json.JSONDecodeError, TypeError):
            return None
    parameters_are_dict = isinstance(raw_parameters, dict)
    if not parameters_are_dict:
        return None
    card_data = raw_card_data
    calculation_parameters = cast(dict[str, JsonValue], raw_parameters)
    event = CalculationResultReady(calculation_type="panel", data=card_data, parameters=calculation_parameters)
    return event


def _format_clarification_summary(event: ClarificationRequested) -> str:
    lines = [event.title, event.question]
    numbered = enumerate(event.options, start=1)
    for idx, option in numbered:
        suffix = f"（{option.description}）" if option.description else ""
        lines.append(f"{idx}. {option.label}{suffix}")
    summary = "\n".join(lines)
    return summary


class AgentRunner:
    def __init__(self, model: ModelGateway, tools: ToolRegistry, builder: ContextBuilder) -> None:
        self._model = model
        self._tools = tools
        self._builder = builder

    async def run(self, request: RunInput, limits: RunLimits | None = None) -> RunResult:
        """非流调用复用同一执行内核；成功返回结果但不落库。"""
        stream = self.stream(request, limits)
        closing = aclosing(stream)
        async with closing as events:
            async for event in events:
                match event:
                    case RunFinished():
                        return event.result
        raise ModelProtocolError("Agent 未完成运行。")

    async def stream(self, request: RunInput, limits: RunLimits | None = None) -> AsyncGenerator[RunEvent, None]:
        """每轮独立上下文；调用方关闭/取消事件流会关闭当前上游生成器。"""
        if not limits:
            limits = RunLimits()
        tools = self._tools
        definitions = tools.definitions()
        if definitions and not request.profile.supports_tools:
            raise ModelCapabilityError("所选模型未启用工具能力。")
        budget = RunBudget(limits)
        context = RunContext(budget)
        builder = self._builder
        messages = await builder.build(request, context)
        aggregate = RunAggregation(limits.max_context_characters)
        used_call_ids = {call.id for message in messages for call in message.tool_calls}
        card_icons: dict[str, str] = {}
        model = self._model
        while True:
            builder.ensure_size(messages, context)
            budget.consume_model_call()
            state = ModelCallCollector(context, aggregate, used_call_ids)
            model_messages = tuple(messages)
            definitions = tools.definitions()
            model_request = ModelRequest(request.profile.model, model_messages, definitions)
            stream = model.stream(model_request)
            closing = aclosing(stream)
            async with closing as events:
                async for event in events:
                    forwarded = state.accept(event)
                    if forwarded is not None:
                        yield forwarded
            if not state.completed:
                raise ModelProtocolError("模型流未完整结束。")
            usages = aggregate.usages
            usages.append(state.usage)
            confirmed_usage = aggregate.usage()
            if state.usage is None and confirmed_usage is not None:
                # 后续调用缺少统计时撤回不完整合计，不能让页面继续显示前几次的部分和。
                usage_event = UsageReported(confirmed_usage)
                yield usage_event
            if not state.calls:
                reply = aggregate.reply()
                activated_skills = tuple(context.activated_skills)
                result = RunResult(reply, budget.model_calls, budget.tool_executions, activated_skills)
                finished_event = RunFinished(result)
                yield finished_event
                return
            contents = "".join(state.contents)
            calls = tuple(state.calls)
            assistant = ModelMessage(MessageRole.ASSISTANT, contents, tool_calls=calls)
            messages.append(assistant)
            for call in state.calls:
                started_event = ToolExecutionStarted(call.id, call.name)
                yield started_event
                started_at = time.monotonic()
                tool_result = await tools.execute(call, context)
                finished_at = time.monotonic()
                elapsed = finished_at - started_at
                duration_ms = int(elapsed * 1000)
                error_code = tool_result.error.code.value if tool_result.error else None
                finished_event = ToolExecutionFinished(call.id, call.name, tool_result.success, duration_ms, error_code)
                yield finished_event
                if tool_result.success:
                    _collect_card_icons(call.name, tool_result.payload, card_icons)
                calculation_event = _calculation_result_event(call, tool_result)
                if calculation_event is not None:
                    yield calculation_event
                if call.name == CLARIFICATION_TOOL_NAME and tool_result.success:
                    clarification = _extract_clarification(tool_result.payload, card_icons)
                    if clarification is not None:
                        yield clarification
                        existing_content = "".join(aggregate.contents)
                        visible_content = existing_content.strip()
                        fallback_text = _format_clarification_summary(clarification)
                        final_content = existing_content if visible_content else fallback_text
                        reasoning_text = "".join(aggregate.reasoning)
                        final_reasoning = reasoning_text if reasoning_text else None
                        final_usage = aggregate.usage()
                        clarify_reply = AssistantReply(final_content, final_reasoning, final_usage)
                        activated_skills = tuple(context.activated_skills)
                        result = RunResult(clarify_reply, budget.model_calls, budget.tool_executions, activated_skills)
                        finished = RunFinished(result)
                        yield finished
                        return
                message = tool_result_message(tool_result)
                messages.append(message)
