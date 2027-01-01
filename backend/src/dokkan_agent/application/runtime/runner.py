"""单 Agent 有界循环；只处理统一模型事件和工具结果，不硬编码领域 Skill 流程。"""

import json
import logging
import re
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from copy import deepcopy
from dataclasses import replace
from typing import Any

from dokkan_agent.application.runtime.aggregation import RunAggregation
from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.runtime.context_builder import (
    ContextBuilder,
    _visible_tools,
    context_characters,
    tool_result_message,
)
from dokkan_agent.application.runtime.hooks import (
    check_assistant_output,
    run_post_tool_hooks,
    run_pre_tool_hooks,
)
from dokkan_agent.application.runtime.intent_router import TurnIntent
from dokkan_agent.application.runtime.memory_harvester import (
    apply_clarification_reply,
    harvest_tool_result,
    record_pending_clarification,
)
from dokkan_agent.application.runtime.model_call import ModelCallCollector
from dokkan_agent.application.runtime.models import (
    CalculationResultReady,
    ClarificationConflict,
    ClarificationOption,
    ClarificationRequested,
    ModelProtocolError,
    RunEvent,
    RunFinished,
    RunInput,
    RunResult,
    ToolExecutionFinished,
    ToolExecutionStarted,
)
from dokkan_agent.application.runtime.tool_projector import compact_superseded_tool_messages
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
from dokkan_agent.domain.conversation.models import (
    AssistantReply,
    ConversationCommand,
    RequestStatus,
)
from dokkan_agent.domain.memory.models import (
    SessionWorkingMemory,
    TraceStep,
    TranscriptCallItem,
    TurnTranscriptRecord,
)
from dokkan_agent.domain.tool.models import ToolCall, ToolDefinition, ToolResult

LOGGER = logging.getLogger(__name__)
LOG_TEXT_LIMIT = 160
SAFE_NUMERIC_ARGS = ('cardId', 'card_id', 'page', 'pageSize', 'limit', 'offset')
CLARIFICATION_TOOL_NAME = "ask_user_clarification"
CARD_ID_PATTERN = re.compile(r"\b(\d{6,8})\b")
TITLE_ICON_PREFIX = "title:"


def _argument_preview(arguments: str) -> str:
    # 未校验参数可能含凭据，不回退到原文。
    try:
        data = json.loads(arguments)
    except (ValueError, RecursionError):
        return '[invalid]'
    mapping = isinstance(data, dict)
    if not mapping:
        return '[redacted]'
    safe = {}
    types = {}
    for key in SAFE_NUMERIC_ARGS:
        value = data.get(key)
        kind = type(value)
        if kind is int:
            safe[key] = value
        elif key in ('card_id', 'cardId') and key in data:
            types[key] = kind.__name__
    preview = json.dumps(safe)
    if types:
        preview += f' types={types}'
    # 其他参数只展示字段名，不回显内容。
    keys = []
    for key in data:
        identifier = key.isidentifier()
        if key not in safe and identifier:
            keys.append(key)
        count = len(keys)
        if count == 8:
            break
    if keys:
        preview += f' keys={keys}'
    return preview[:LOG_TEXT_LIMIT]


def _record_card_icon(record: object, icon_map: dict[str, str]) -> None:
    """从单张卡片数据中记录 cardId 与称号对应的头像地址。"""
    match record:
        case {"cardId": raw_id, "cardIcon": str() as raw_icon, **metadata} if raw_id is not None:
            raw_title = metadata.get("title")
        case _:
            return
    icon_url = raw_icon.strip()
    if not icon_url:
        return
    card_id = str(raw_id)
    icon_map[card_id] = icon_url
    match raw_title:
        case str():
            title_text = raw_title.strip()
        case _:
            return
    title_len = len(title_text)
    if title_len >= 2:
        icon_map[f"{TITLE_ICON_PREFIX}{title_text}"] = icon_url


def _record_stage(stage: object, map_id: object, icons: dict[str, str]) -> None:
    match stage:
        case {'enemies': list() as enemies}:
            pass
        case _:
            return
    for enemy in enemies:
        match enemy:
            case {'thumbnail': str() as raw, **fields}:
                url = raw.strip()
                if not url:
                    continue
                if map_id is not None:
                    icons.setdefault(f'boss_map:{map_id}', url)
                name = fields.get('name')
                match name:
                    case str():
                        pass
                    case _:
                        continue
                title = name.strip()
                size = len(title)
                if size >= 2:
                    icons[f'{TITLE_ICON_PREFIX}{title}'] = url


def _collect_card_icons(tool_name: str, payload: object, icon_map: dict[str, str]) -> None:
    """收集本轮查卡工具返回中的卡片头像，供澄清选项自动回填。"""
    match tool_name, payload:
        case 'get_boss_detail', {'data': {'battles': list() as battles, **fields}}:
            # 副本摘要通常按回合嵌套，也兼容直接返回敌人的战斗。
            map_id = fields.get('mapId')
            for battle in battles:
                _record_stage(battle, map_id, icon_map)
                match battle:
                    case {'rounds': list() as rounds}:
                        for stage in rounds:
                            _record_stage(stage, map_id, icon_map)
        case "get_card_detail", {"data": data}:
            _record_card_icon(data, icon_map)
        case "search_cards", {"data": {"items": list() as items}}:
            for item in items:
                _record_card_icon(item, icon_map)


def _resolve_option_icon(raw_icon: object, candidates: tuple[str, ...], icon_map: dict[str, str]) -> str | None:
    """优先使用显式头像，否则按 cardId 或卡片称号从本轮查卡结果自动匹配。"""
    match raw_icon:
        case str():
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
    match payload:
        case {"title": str() as title, "question": str() as question, "options": list() as raw_options, **settings}:
            allow_custom = settings.get("allow_custom_input", True)
            selection_mode = settings.get("selection_mode", "single")
        case _:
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
            patch = item.get('state_patch')
            patch_ok = isinstance(patch, dict)
            option = ClarificationOption(state_patch=patch if patch_ok else None, label=label, reply_text=reply_text, description=desc_str, exclusive_group=group_value, card_icon=card_icon)
            options.append(option)
    if not options:
        return None
    allow_flag = bool(allow_custom)
    option_tuple = tuple(options)
    mode = selection_mode if selection_mode in {"single", "multiple"} else "single"
    event = ClarificationRequested(title=title, question=question, options=option_tuple, allow_custom_input=allow_flag, selection_mode=mode)
    return event


def _resolve_tool_outcome(tool_result: ToolResult) -> tuple[bool, str | None]:
    # 工具正常返回时，仍需检查业务结果。
    if not tool_result.success:
        code = tool_result.error.code.value if tool_result.error else None
        return False, code
    match tool_result.payload:
        case {'ok': False, **payload}:
            raw_code = payload.get('error_code')
            code = 'TOOL_FAILED'
            if raw_code:
                code = str(raw_code)
            return False, code
    return True, None


def _icon_fields(value: object) -> dict[str, Any]:
    match value:
        case dict():
            return value
    return {}


def _fill_icons(data: dict[str, Any], params: dict[str, Any], icons: dict[str, str]) -> None:
    resolved = data.get('resolvedCard')
    resolved = _icon_fields(resolved)
    primary = params.get('cardId')
    alternate = params.get('card_id')
    fallback = resolved.get('cardId')
    card_id = primary or alternate or fallback
    key = str(card_id)
    direct = data.get('cardIcon')
    portrait = resolved.get('cardIcon')
    if not direct and not portrait and key in icons:
        data['cardIcon'] = icons[key]
    if 'bossContext' not in data and 'damageResult' not in data:
        return
    damage = data.get('damageResult')
    damage = _icon_fields(damage)
    nested = damage.get('bossContext')
    direct_context = data.get('bossContext')
    context = _icon_fields(direct_context or nested)
    name = context.get('bossName')
    url = context.get('bossIcon')
    if not url:
        url = data.get('bossIcon')
    named = isinstance(name, str)
    if not url and named and name:
        url = icons.get(f'{TITLE_ICON_PREFIX}{name}')
        if not url:
            url = _resolve_option_icon(None, (name,), icons)
    map_id = params.get('boss_map_id')
    if not url:
        url = icons.get(f'boss_map:{map_id}')
    if url:
        data['bossContext'] = {**context, 'bossIcon': url}
        data['bossIcon'] = url


def _calculation_result_event(call: ToolCall, result: ToolResult, icon_map: dict[str, str] | None = None) -> CalculationResultReady | None:
    """提取成功的面板或伤害输出与调用参数，生成前端结果卡片事件。"""
    if call.name not in {"calc_card_panel", "stress_test_card", "calc_battle_damage"} or not result.success:
        return None
    match result.payload:
        case {"ok": True, "data": dict() as data, "parameters": dict() as parameters}:
            if icon_map:
                data = data.copy()
                _fill_icons(data, parameters, icon_map)
            if call.name in {"calc_card_panel", "stress_test_card"}:
                if "attackResult" not in data and "defenseBreakdown" not in data:
                    return None
                event = CalculationResultReady(calculation_type="panel", data=data, parameters=parameters)
                return event
            valid_keys = {"takenResult", "preActionTakenResult", "dealtResult"}
            matching_keys = valid_keys.intersection(data)
            if not matching_keys:
                return None
            event = CalculationResultReady(calculation_type="damage", data=data, parameters=parameters)
            return event
        case _:
            return None


def _format_clarification_summary(event: ClarificationRequested) -> str:
    lines = [event.title, event.question]
    numbered = enumerate(event.options, start=1)
    for idx, option in numbered:
        suffix = f"（{option.description}）" if option.description else ""
        lines.append(f"{idx}. {option.label}{suffix}")
    summary = "\n".join(lines)
    return summary


def _card_id(value: object) -> int | None:
    match value:
        case bool():
            return None
        case int() if value > 0:
            return value
        case str():
            digits = re.fullmatch(r'[0-9]{1,18}', value)
            if digits:
                number = int(value)
                return number or None
    return None


def _prepare_step(call: ToolCall, schemas: dict[str, ToolDefinition]) -> TraceStep:
    try:
        args = json.loads(call.arguments)
    except (ValueError, RecursionError):
        args = {}
    valid = isinstance(args, dict)
    if not valid:
        args = {}
    card_id = None
    if call.name in {'get_card_detail', 'calc_card_panel', 'stress_test_card'}:
        for key in ('card_id', 'cardId'):
            value = args.get(key)
            card_id = _card_id(value)
            if card_id is not None:
                break
    # 只接受注册表提供的名称，避免未知工具或参数键携带正文。
    schema = schemas.get(call.name)
    name = schema.name if schema else 'unknown'
    keys: tuple[str, ...] = ()
    if schema:
        parameters = schema.parameters
        properties = parameters.get('properties')
        match properties:
            case dict():
                keys = tuple(key for key in properties if key in args)
    step = TraceStep(name, False, 0, arg_keys=keys, card_id=card_id)
    return step


def _finish_run(reply: AssistantReply, context: RunContext, command: ConversationCommand) -> RunFinished:
    """正常答复和主动澄清都提交本轮最后一次成功计算的语义请求。"""
    budget = context.budget
    # 已发送的流式文本不重放，仅清洗提交内容并记录告警。
    checked = check_assistant_output(reply.content, context)
    reply = replace(reply, content=checked.content)
    activated_skills = tuple(context.activated_skills)
    trace = context.trace(command.session_id, command.request_id, RequestStatus.SUCCEEDED.value)
    calls = tuple(context.transcript_calls)
    transcript = TurnTranscriptRecord(command.session_id, trace.turn_index, trace.active_topic_id, command.message, calls, reply.content, trace.created_at_ms)
    result = RunResult(reply, budget.model_calls, budget.tool_executions, activated_skills, updated_calc_state=context.calc_state, updated_working_memory=context.working_memory, turn_trace=trace, turn_transcript=transcript)
    finished = RunFinished(result)
    return finished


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

    async def stream(self, request: RunInput, limits: RunLimits | None = None, observe: Callable[[RunContext], None] | None = None) -> AsyncGenerator[RunEvent, None]:
        """每轮独立上下文；调用方关闭/取消事件流会关闭当前上游生成器。"""
        if not limits:
            limits = RunLimits()
        tools = self._tools
        definitions = tools.definitions()
        if definitions and not request.profile.supports_tools:
            raise ModelCapabilityError("所选模型未启用工具能力。")
        budget = RunBudget(limits)
        calc_state = deepcopy(request.last_calc_state)
        if request.working_memory is not None:
            memory = deepcopy(request.working_memory)
        elif calc_state:
            memory = SessionWorkingMemory.from_legacy_calc_state(calc_state)
        else:
            memory = SessionWorkingMemory()
        memory.turn_index += 1
        context = RunContext(budget, calc_state=calc_state, working_memory=memory)
        if observe:
            observe(context)
        schemas = {definition.name: definition for definition in definitions}
        pending = memory.pending_clarification
        resolved, conflict = apply_clarification_reply(request.command.message, memory)
        if conflict:
            raise ClarificationConflict(conflict)
        command = replace(request.command, message=resolved)
        request = replace(request, command=command)
        explicit = re.search(r'(?<![a-zA-Z0-9_])cardId\s*=\s*([0-9]+)(?![a-zA-Z0-9_])', request.command.message)
        # 结构化选卡优先，避免选项正文中提及的另一张卡覆盖确认结果。
        thread = memory.active_thread
        confirmed = thread.confirmed_patch if thread else {}
        selected_patch = False
        if pending and 'card_id' in confirmed:
            replies = resolved.split('；')
            for option in pending.options:
                match option:
                    case {'reply_text': str() as reply_text, 'state_patch': {'card_id': int()}} if reply_text == resolved or reply_text in replies:
                        selected_patch = True
                        break
        if explicit and not selected_patch:
            value = explicit.group(1)
            selected = _card_id(value)
            if selected is not None:
                memory.bind_subject_card(selected)
        builder = self._builder
        messages = await builder.build(request, context)
        plan = context.routing_plan
        if plan:
            intent = plan.intent
            if intent == TurnIntent.FOLLOWUP_TWEAK:
                intent = TurnIntent.BOSS_CHECK if plan.effective_boss_check else TurnIntent.PURE_PANEL
            memory.last_intent = intent.value
        aggregate = RunAggregation(limits.max_context_characters)
        used_call_ids = {call.id for message in messages for call in message.tool_calls}
        card_icons: dict[str, str] = {}
        model = self._model
        while True:
            compacted_messages = compact_superseded_tool_messages(messages)
            builder.ensure_size(compacted_messages, context)
            budget.consume_model_call()
            state = ModelCallCollector(context, aggregate, used_call_ids)
            model_messages = tuple(compacted_messages)
            definitions = _visible_tools(tools, context.routing_plan)
            model_request = ModelRequest(request.profile.model, model_messages, definitions, request.profile.provider_id, request.profile.reasoning_effort)
            chars = context_characters(compacted_messages, definitions)
            message_count = len(model_messages)
            tool_count = len(definitions)
            LOGGER.info('模型调用开始 model=%s call=%d messages=%d tools=%d chars=%d', model_request.model, budget.model_calls, message_count, tool_count, chars)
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
                memory.pending_clarification = None
                reply = aggregate.reply()
                finished_event = _finish_run(reply, context, request.command)
                yield finished_event
                return
            contents = "".join(state.contents)
            calls = tuple(state.calls)
            assistant = ModelMessage(MessageRole.ASSISTANT, contents, tool_calls=calls)
            messages.append(assistant)
            for call in state.calls:
                previous_thread = memory.active_thread
                outcome = run_pre_tool_hooks(call, context)
                call = outcome.call
                step = _prepare_step(call, schemas)
                # 预检拒绝的调用仅留痕，不能把旧卡重新绑定为主题。
                if outcome.result is None and step.card_id is not None:
                    memory.bind_subject_card(step.card_id)
                steps = context.trace_steps
                steps.append(step)
                started_event = ToolExecutionStarted(call.id, call.name)
                yield started_event
                started_at = time.monotonic()
                tool_result = await tools.execute(call, context, outcome.result, run_post_tool_hooks)
                finished_at = time.monotonic()
                elapsed = finished_at - started_at
                duration_ms = int(elapsed * 1000)
                tool_ok, error_code = _resolve_tool_outcome(tool_result)
                # 业务响应可能含任意文本，追踪只接收短错误码。
                safe_code = tool_result.error.code.value if tool_result.error else None
                if not tool_ok:
                    if safe_code is None:
                        valid = re.fullmatch(r'[A-Z0-9_]{1,64}', error_code or '')
                        safe_code = valid[0] if valid else 'TOOL_FAILED'
                    warnings = context.guard_warnings
                    warnings.append(safe_code)
                steps[-1] = replace(step, ok=tool_ok, duration_ms=duration_ms, error_code=safe_code)
                summary = '成功' if tool_ok else f'失败：{safe_code}'
                item = TranscriptCallItem(call.id, step.tool_name, tool_ok, safe_code, summary, step.arg_keys)
                transcript_calls = context.transcript_calls
                transcript_calls.append(item)
                preview = _argument_preview(call.arguments)
                log_format = '工具执行完成 tool=%s ok=%s duration_ms=%d error=%s args=%s'
                if tool_result.error:
                    lines = tool_result.error.message[:LOG_TEXT_LIMIT].splitlines()
                    detail = ' '.join(lines)
                    LOGGER.info(log_format + ' detail=%s', call.name, tool_ok, duration_ms, error_code, preview, detail)
                else:
                    LOGGER.info(log_format, call.name, tool_ok, duration_ms, error_code, preview)
                tool_finished = ToolExecutionFinished(call.id, call.name, tool_ok, duration_ms, error_code)
                yield tool_finished
                if tool_ok:
                    harvest_tool_result(call.name, tool_result.payload, memory)
                    _collect_card_icons(call.name, tool_result.payload, card_icons)
                if previous_thread is not memory.active_thread:
                    builder.refresh_topic(messages, context)
                calculation_event = _calculation_result_event(call, tool_result, card_icons)
                if calculation_event is not None:
                    yield calculation_event
                if call.name == CLARIFICATION_TOOL_NAME and tool_ok:
                    clarification = _extract_clarification(tool_result.payload, card_icons)
                    if clarification is not None:
                        option_count = len(clarification.options)
                        lines = clarification.title[:LOG_TEXT_LIMIT].splitlines()
                        title = ' '.join(lines)
                        LOGGER.info('触发澄清中断 title=%s options=%d mode=%s', title, option_count, clarification.selection_mode)
                        record_pending_clarification(clarification, memory)
                        yield clarification
                        existing_content = "".join(aggregate.contents)
                        visible_content = existing_content.strip()
                        fallback_text = _format_clarification_summary(clarification)
                        final_content = existing_content if visible_content else fallback_text
                        reasoning_text = "".join(aggregate.reasoning)
                        final_reasoning = reasoning_text if reasoning_text else None
                        final_usage = aggregate.usage()
                        clarify_reply = AssistantReply(final_content, final_reasoning, final_usage)
                        finished = _finish_run(clarify_reply, context, request.command)
                        yield finished
                        return
                message = tool_result_message(tool_result)
                messages.append(message)
