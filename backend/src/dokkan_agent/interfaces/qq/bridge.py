"""将 OneBot 事件映射为隔离的群成员或私聊会话。"""

import asyncio
import hashlib
import hmac
import logging
import re
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from dokkan_agent.application.conversation.service import ChatResult, ConversationService
from dokkan_agent.application.runtime.memory_harvester import (
    apply_clarification_reply,
    record_pending_clarification,
)
from dokkan_agent.application.runtime.models import ClarificationConflict, ClarificationRequested
from dokkan_agent.bootstrap.settings import QqSettings
from dokkan_agent.domain.conversation.models import ConversationCommand
from dokkan_agent.domain.conversation.ports import ConversationRepository
from dokkan_agent.domain.memory.models import SessionWorkingMemory
from dokkan_agent.infrastructure.qq.onebot_client import (
    OneBotClient,
    Segment,
    image_base64_segment,
    reply_segment,
    text_segment,
)
from dokkan_agent.infrastructure.qq.panel_renderer import (
    clarification_hint,
    describe_exclusive_groups,
    format_panel_text_fallback,
    render_clarification_png,
    render_panel_png,
    render_text_png,
)

LOGGER = logging.getLogger(__name__)
CQ_CODE = re.compile(r'\[CQ:([^,\]]+)([^\]]*)\]')
BUSY = '上一条还在计算中，请稍等片刻～'
HELP = '群聊请 @机器人，私聊直接提问。例如：计算悟空的攻防。回复编号选择条件，发送 /新对话 清空上下文。'


@dataclass(frozen=True, slots=True)
class IncomingQqMessage:
    session_id: str
    user_id: int
    group_id: int | None
    message_id: int
    text: str


def _extract(message: Any, target: int) -> tuple[str, bool]:
    mentioned = False
    parts: list[str] = []
    match message:
        case str():
            codes = CQ_CODE.finditer(message)
            for code in codes:
                kind, params = code.groups()
                fields = params.split(',')
                if kind == 'at' and f'qq={target}' in fields:
                    mentioned = True
            # 先识别真实 CQ 段，再还原转义的普通文本。
            plain = CQ_CODE.sub('', message)
            plain = plain.replace('&#91;', '[')
            plain = plain.replace('&#93;', ']')
            plain = plain.replace('&amp;', '&')
        case list():
            for segment in message:
                match segment:
                    case {'type': 'at', 'data': {'qq': qq}} if f'{qq}' == f'{target}':
                        mentioned = True
                    case {'type': 'text', 'data': {'text': str() as text}}:
                        parts.append(text)
            plain = ''.join(parts)
        case _:
            return '', False
    stripped = plain.strip()
    return stripped, mentioned


def _number(value: Any) -> int | None:
    match value:
        case bool():
            return None
        case int():
            return value
        case str():
            numeric = re.fullmatch(r'-?[0-9]{1,19}', value)
            if numeric:
                number = int(value)
                return number
    return None


def _choose(text: str, pending: ClarificationRequested | None) -> tuple[str, str | None]:
    if pending is None:
        return text, None
    memory = SessionWorkingMemory()
    record_pending_clarification(pending, memory)
    result = apply_clarification_reply(text, memory)
    return result


def _question(event: ClarificationRequested) -> str:
    groups = describe_exclusive_groups(event)
    lines = [f'【{event.title}】', event.question]
    options = enumerate(event.options, start=1)
    for number, option in options:
        detail = f'：{option.description}' if option.description else ''
        badge = groups.get(option.exclusive_group or '')
        prefix = f'[{badge}] ' if badge else ''
        lines.append(f'{number}. {prefix}{option.label}{detail}')
    has_groups = bool(groups)
    hint = clarification_hint(event, has_groups)
    lines.append(hint)
    question = '\n'.join(lines)
    return question


class QqBridge:
    def __init__(self, conversations: ConversationService, client: OneBotClient, settings: QqSettings, repository: ConversationRepository | None = None) -> None:
        self._repository = repository
        self._conversations = conversations
        self._client = client
        self._settings = settings
        self._tasks: set[asyncio.Task[None]] = set()
        self._active_sessions: set[str] = set()
        self._pending: dict[str, ClarificationRequested] = {}
        self._closed = False

    def verify_signature(self, raw_body: bytes, signature: str | None) -> bool:
        secret = self._settings.webhook_secret
        if secret is None:
            return True
        if not signature:
            return False
        value = secret.get_secret_value()
        key = value.encode()
        mac = hmac.new(key, raw_body, hashlib.sha1)
        digest = mac.hexdigest()
        expected = f'sha1={digest}'.encode()
        received = signature.encode()
        valid = hmac.compare_digest(expected, received)
        return valid

    def parse_incoming(self, payload: dict[str, Any]) -> IncomingQqMessage | None:
        match payload:
            case {'post_type': 'message', 'message_type': kind, 'user_id': sender, 'self_id': bot}:
                user = _number(sender)
                self_id = _number(bot)
            case _:
                return None
        settings = self._settings
        target = settings.bot_qq or self_id
        if not user or user < 0 or not target or user in (self_id, target):
            return None
        raw_id = payload.get('message_id', 0)
        message_id = _number(raw_id)
        raw = payload.get('raw_message')
        message = payload.get('message', raw)
        if message_id is None or message is None:
            return None
        text, mentioned = _extract(message, target)
        group = None
        if kind == 'group' and mentioned:
            group_value = payload.get('group_id')
            group = _number(group_value)
            allowed = settings.allowed_group_ids
            if not group or group < 0 or (allowed and group not in allowed):
                return None
            session = f'qq_group_{group}_{user}'
        elif kind == 'private' and settings.allow_private:
            session = f'qq_private_{user}'
        else:
            return None
        incoming = IncomingQqMessage(session, user, group, message_id, text)
        return incoming

    def submit_event(self, payload: dict[str, Any]) -> bool:
        incoming = self.parse_incoming(payload)
        if incoming is None or self._closed:
            return False
        work = self._process_message(incoming)
        task = asyncio.create_task(work)
        tasks = self._tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return True

    async def aclose(self) -> None:
        self._closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        pending = self._pending
        pending.clear()

    async def _send(self, incoming: IncomingQqMessage, text: str | None = None, png: bytes | None = None) -> None:
        client = self._client
        reply = reply_segment(incoming.message_id)
        segments: list[Segment] = [reply]
        if png:
            image = image_base64_segment(png)
            segments.append(image)
        if text:
            content = text_segment(text)
            segments.append(content)
        if incoming.group_id is not None:
            await client.send_group_message(incoming.group_id, segments)
        else:
            await client.send_private_message(incoming.user_id, segments)

    async def _process_message(self, incoming: IncomingQqMessage) -> None:
        session = incoming.session_id
        active = self._active_sessions
        try:
            if session in active:
                await self._send(incoming, BUSY)
                return
            # 检查和登记之间不让出事件循环，避免同一会话并发消费澄清。
            active.add(session)
            try:
                await self._handle(incoming)
            finally:
                active.discard(session)
        except Exception as error:
            LOGGER.warning('QQ 消息处理失败：%s', error.__class__.__name__)
            try:
                await self._send(incoming, '本次请求未能完成，请稍后重试。')
            except Exception as failure:
                LOGGER.warning('QQ 错误提示发送失败：%s', failure.__class__.__name__)

    async def _handle(self, incoming: IncomingQqMessage) -> None:
        session = incoming.session_id
        text = incoming.text
        conversations = self._conversations
        pending = self._pending
        if not text or text in ('/help', '帮助'):
            await self._send(incoming, HELP)
            return
        if text in ('/reset', '/新对话', '新对话', '重置对话'):
            await conversations.delete(session)
            pending.pop(session, None)
            await self._send(incoming, '已开启新对话。')
            return
        previous = pending.pop(session, None)
        message, conflict_error = _choose(text, previous)
        if conflict_error and previous is not None:
            pending[session] = previous
            await self._send(incoming, conflict_error)
            return
        # 重启后只读预检编号冲突，合法选项仍由 Runner 在会话锁内确认。
        repository = self._repository
        numbered = re.fullmatch(r'[0-9,，、\s]+', text)
        if previous is None and repository and numbered:
            memory = await repository.get_working_memory(session)
            if memory and memory.pending_clarification:
                now = time.time_ns()
                expired = memory.archive_if_idle(now // 1_000_000)
                if not expired:
                    _, conflict_error = apply_clarification_reply(text, memory)
                    if conflict_error:
                        await self._send(incoming, conflict_error)
                        return
        request = uuid4()
        settings = self._settings
        command = ConversationCommand(session, request.hex, message, settings.profile_id)
        work = conversations.chat_with_calculations(command)
        # 重启后缓存为空，Runner 在会话锁内用持久化选项解析原始编号。
        try:
            result = await asyncio.wait_for(work, timeout=settings.request_timeout_seconds)
        except ClarificationConflict as error:
            hint = str(error)
            await self._send(incoming, hint)
            return
        if result.clarification is not None:
            pending[session] = result.clarification
            if settings.render_image:
                png = await render_clarification_png(result.clarification, settings.chrome_path)
                if png:
                    await self._send(incoming, png=png)
                    return
            question = _question(result.clarification)
            await self._send(incoming, question)
            return
        await self._respond(incoming, result)

    async def _respond(self, incoming: IncomingQqMessage, result: ChatResult) -> None:
        content = result.reply.content
        settings = self._settings
        if not result.calculation_results:
            if settings.render_image:
                png = await render_text_png(content, settings.chrome_path)
                if png:
                    await self._send(incoming, png=png)
                    return
            await self._send(incoming, content)
            return
        card = result.calculation_results[-1]
        if settings.render_image:
            png = await render_panel_png(card, settings.chrome_path, commentary=content)
            if png:
                await self._send(incoming, png=png)
                return
        fallback = format_panel_text_fallback(card)
        await self._send(incoming, f'{fallback}\n\n{content}')
