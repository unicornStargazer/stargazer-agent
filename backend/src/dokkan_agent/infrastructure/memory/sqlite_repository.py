"""适配旧 SQLite 会话表；连接按操作关闭，网络执行期间不持有写事务。"""

import json
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from dokkan_agent.domain.agent.models import MessageRole
from dokkan_agent.domain.conversation.errors import (
    ConversationStorageError,
    RequestAttemptsExceeded,
    RequestConflictError,
)
from dokkan_agent.domain.conversation.models import (
    AssistantReply,
    ConversationCommand,
    RequestStatus,
)
from dokkan_agent.domain.conversation.ports import HistoryMessage, ReplyState, RequestRecord
from dokkan_agent.domain.memory.models import (
    SessionWorkingMemory,
    TurnTraceRecord,
    TurnTranscriptRecord,
)
from dokkan_agent.domain.tool.models import JsonValue
from dokkan_agent.infrastructure.memory.codec import (
    decode_reply,
    decode_usage,
    encode_reply,
    usage_payload,
)

MAX_REQUEST_ATTEMPTS = 3


class SqliteConversationRepository:
    """单 worker 的持久化适配；每次写入仍用事务和状态条件防止误覆盖。"""

    def __init__(self, database_path: Path) -> None:
        self._path = database_path

    @asynccontextmanager
    async def _connection(self, *, write: bool = False) -> AsyncIterator[aiosqlite.Connection]:
        try:
            connection_context = aiosqlite.connect(self._path, isolation_level=None, timeout=5)
            async with connection_context as connection:
                connection.row_factory = aiosqlite.Row
                await connection.execute("PRAGMA foreign_keys = ON")
                if write:
                    await connection.execute("BEGIN IMMEDIATE")
                try:
                    yield connection
                    if write:
                        await connection.commit()
                except BaseException:
                    if write:
                        await connection.rollback()
                    raise
        except sqlite3.Error:
            raise ConversationStorageError("会话存储暂时不可用。") from None

    async def recover_interrupted(self) -> int:
        """仅服务启动时调用；不恢复网络操作，不自动重跑请求。"""
        connection_context = self._connection(write=True)
        async with connection_context as connection:
            sql = (
                "UPDATE agent_requests SET status='interrupted', error_code='INTERRUPTED', "
                "updated_at_ms=? WHERE status='running'"
            )
            timestamp = _now_ms()
            cursor = await connection.execute(sql, (timestamp,))
            return cursor.rowcount

    async def get_profile(self, session_id: str) -> str | None:
        connection_context = self._connection()
        async with connection_context as connection:
            cursor_context = connection.execute("SELECT profile_id FROM conversation_sessions WHERE session_id=?", (session_id,))
            async with cursor_context as cursor:
                row = await cursor.fetchone()
                return row[0] if row else None

    async def history(self, session_id: str) -> tuple[HistoryMessage, ...]:
        connection_context = self._connection()
        async with connection_context as connection:
            sql = (
                "SELECT role, content, reasoning, usage_json FROM conversation_messages "
                "WHERE session_id=? ORDER BY sequence"
            )
            cursor_context = connection.execute(sql, (session_id,))
            async with cursor_context as cursor:
                rows = await cursor.fetchall()
        messages: list[HistoryMessage] = []
        for row in rows:
            role = MessageRole(row["role"])
            reply = None
            if role == MessageRole.ASSISTANT:
                usage = decode_usage(row["usage_json"])
                reply = AssistantReply(row["content"], row["reasoning"], usage)
            message = HistoryMessage(role, row["content"], reply)
            messages.append(message)
        history = tuple(messages)
        return history

    async def get_request(self, command: ConversationCommand) -> RequestRecord | None:
        connection_context = self._connection()
        async with connection_context as connection:
            record = await self._read_request(connection, command)
            return record

    async def _read_request(self, connection: aiosqlite.Connection, command: ConversationCommand) -> RequestRecord | None:
        sql = (
            "SELECT request_fingerprint, status, attempt, profile_id, response_json "
            "FROM agent_requests WHERE session_id=? AND request_id=?"
        )
        cursor_context = connection.execute(sql, (command.session_id, command.request_id))
        async with cursor_context as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        fingerprint = command.fingerprint()
        if row["request_fingerprint"] != fingerprint:
            raise RequestConflictError("请求 ID 已用于其他输入。")
        status = RequestStatus(row["status"])
        reply = None
        if row["response_json"]:
            reply = decode_reply(row["response_json"])
        record = RequestRecord(row["request_fingerprint"], status, row["attempt"], row["profile_id"], reply)
        return record

    async def begin_request(self, command: ConversationCommand, profile_id: str) -> None:
        connection_context = self._connection(write=True)
        async with connection_context as connection:
            existing = await self._read_request(connection, command)
            if existing and existing.status in {RequestStatus.RUNNING, RequestStatus.SUCCEEDED}:
                raise RequestConflictError("请求不能重复进入运行状态。")
            if existing and existing.attempt >= MAX_REQUEST_ATTEMPTS:
                raise RequestAttemptsExceeded("同一请求最多尝试三次。")
            timestamp = _now_ms()
            sql = (
                "INSERT INTO conversation_sessions(session_id, created_at_ms, updated_at_ms) "
                "VALUES (?, ?, ?) ON CONFLICT(session_id) DO NOTHING"
            )
            await connection.execute(sql, (command.session_id, timestamp, timestamp))
            sql = (
                "INSERT INTO agent_requests(session_id, request_id, request_fingerprint, status, "
                "attempt, profile_id, created_at_ms, updated_at_ms) "
                "VALUES (?, ?, ?, 'running', 1, ?, ?, ?) "
                "ON CONFLICT(session_id, request_id) DO UPDATE SET status='running', "
                "attempt=agent_requests.attempt+1, profile_id=excluded.profile_id, "
                "response_json=NULL, error_code=NULL, updated_at_ms=excluded.updated_at_ms"
            )
            fingerprint = command.fingerprint()
            parameters = (command.session_id, command.request_id, fingerprint, profile_id, timestamp, timestamp)
            await connection.execute(sql, parameters)

    async def get_calc_state(self, session_id: str) -> dict[str, JsonValue] | None:
        """读取最近一次计算语义请求，未保存时返回 None。"""
        connection_context = self._connection()
        async with connection_context as connection:
            sql = "SELECT state_json FROM conversation_calc_states WHERE session_id=?"
            cursor_context = connection.execute(sql, (session_id,))
            async with cursor_context as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        try:
            state: dict[str, JsonValue] = json.loads(row[0])
            is_mapping = isinstance(state, dict)
            if not is_mapping:
                raise ValueError
            return state
        except (ValueError, TypeError, RecursionError):
            raise ConversationStorageError("会话计算态无效。") from None

    async def save_calc_state(self, session_id: str, state: dict[str, JsonValue]) -> None:
        """独立替换已有会话的计算态。"""
        connection_context = self._connection(write=True)
        async with connection_context as connection:
            await self._write_calc_state(connection, session_id, state)

    async def _write_calc_state(self, connection: aiosqlite.Connection, session_id: str, state: dict[str, JsonValue]) -> None:
        """复用调用方事务，序列化或写入失败时由外层统一回滚。"""
        try:
            payload = json.dumps(state, allow_nan=False, separators=(",", ":"))
        except (ValueError, TypeError, RecursionError):
            raise ConversationStorageError("会话计算态无效。") from None
        timestamp = _now_ms()
        sql = "INSERT OR REPLACE INTO conversation_calc_states(session_id, state_json, updated_at_ms) VALUES (?, ?, ?)"
        await connection.execute(sql, (session_id, payload, timestamp))

    async def get_working_memory(self, session_id: str) -> SessionWorkingMemory | None:
        # 同一快照读取两个版本，旧数据在下一次成功提交时升级。
        sql = """SELECT memory_json, state_json FROM conversation_sessions
                 LEFT JOIN conversation_working_memory USING(session_id)
                 LEFT JOIN conversation_calc_states USING(session_id) WHERE session_id=?"""
        connection_context = self._connection()
        async with connection_context as connection:
            cursor_context = connection.execute(sql, (session_id,))
            async with cursor_context as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        current, legacy = row
        payload = current if current is not None else legacy
        if payload is None:
            return None
        try:
            data = json.loads(payload)
            valid = isinstance(data, dict)
            if not valid:
                raise ValueError
            if current is None:
                memory = SessionWorkingMemory.from_legacy_calc_state(data)
            else:
                memory = SessionWorkingMemory.from_dict(data)
            return memory
        except (ValueError, TypeError, AttributeError, RecursionError, OverflowError):
            raise ConversationStorageError("会话工作记忆无效。") from None

    async def save_working_memory(self, session_id: str, memory: SessionWorkingMemory) -> None:
        connection_context = self._connection(write=True)
        async with connection_context as connection:
            await self._write_working_memory(connection, session_id, memory)

    async def _write_working_memory(self, connection: aiosqlite.Connection, session_id: str, memory: SessionWorkingMemory) -> None:
        try:
            data = memory.to_dict()
            payload = json.dumps(data, allow_nan=False, separators=(",", ":"))
        except (ValueError, TypeError, RecursionError):
            raise ConversationStorageError("会话工作记忆无效。") from None
        timestamp = _now_ms()
        sql = "INSERT OR REPLACE INTO conversation_working_memory(session_id, memory_json, updated_at_ms) VALUES (?, ?, ?)"
        await connection.execute(sql, (session_id, payload, timestamp))

    async def _write_trace(self, connection: aiosqlite.Connection, trace: TurnTraceRecord) -> None:
        data = trace.to_dict()
        payload = json.dumps(data, allow_nan=False, separators=(',', ':'))
        sql = 'INSERT OR REPLACE INTO agent_turn_traces(session_id, request_id, turn_index, trace_json, created_at_ms) VALUES (?, ?, ?, ?, ?)'
        values = (trace.session_id, trace.request_id, trace.turn_index, payload, trace.created_at_ms)
        await connection.execute(sql, values)

    async def save_turn_trace(self, trace: TurnTraceRecord) -> None:
        transaction = self._connection(write=True)
        async with transaction as connection:
            await self._write_trace(connection, trace)

    async def _read_traces(self, sql: str, params: tuple[str, ...] | tuple[str, int]) -> tuple[TurnTraceRecord, ...]:
        reader = self._connection()
        async with reader as connection:
            rows = await connection.execute_fetchall(sql, params)
        records = []
        try:
            for row in rows:
                data = json.loads(row[0])
                trace = TurnTraceRecord.from_dict(data)
                records.append(trace)
        except (ValueError, TypeError, RecursionError):
            raise ConversationStorageError('轮次诊断记录无效。') from None
        result = tuple(records)
        return result

    async def list_turn_traces(self, session_id: str, limit: int = 10) -> tuple[TurnTraceRecord, ...]:
        sql = 'SELECT trace_json FROM agent_turn_traces WHERE session_id=? ORDER BY created_at_ms DESC, rowid DESC LIMIT ?'
        records = await self._read_traces(sql, (session_id, limit))
        return records

    async def get_turn_trace(self, request_id: str) -> TurnTraceRecord | None:
        sql = 'SELECT trace_json FROM agent_turn_traces WHERE request_id=? ORDER BY created_at_ms DESC, rowid DESC LIMIT 1'
        records = await self._read_traces(sql, (request_id,))
        return records[0] if records else None

    async def list_transcripts(self, session_id: str, topic_id: str | None = None, limit: int = 6) -> tuple[TurnTranscriptRecord, ...]:
        # 先按话题取最新若干轮，再按时间正序交给上下文。
        sql = 'SELECT transcript_json FROM agent_turn_transcripts WHERE session_id=?'
        params: tuple[str | int, ...] = (session_id,)
        if topic_id is not None:
            sql += ' AND topic_id=?'
            params += (topic_id,)
        sql += ' ORDER BY turn_index DESC LIMIT ?'
        reader = self._connection()
        async with reader as connection:
            rows = await connection.execute_fetchall(sql, params + (limit,))
        records = []
        try:
            fetched = list(rows)
            ordered = reversed(fetched)
            for row in ordered:
                data = json.loads(row[0])
                record = TurnTranscriptRecord.from_dict(data)
                records.append(record)
        except (ValueError, TypeError, RecursionError):
            raise ConversationStorageError('规范轮次记录无效。') from None
        result = tuple(records)
        return result

    async def _write_transcript(self, connection: aiosqlite.Connection, record: TurnTranscriptRecord) -> None:
        data = record.to_dict()
        payload = json.dumps(data, ensure_ascii=False)
        sql = 'INSERT INTO agent_turn_transcripts(session_id, turn_index, topic_id, transcript_json, created_at_ms) VALUES (?, ?, ?, ?, ?)'
        values = (record.session_id, record.turn_index, record.topic_id, payload, record.created_at_ms)
        await connection.execute(sql, values)

    async def commit_reply(self, command: ConversationCommand, reply: AssistantReply, calc_state: ReplyState | dict[str, JsonValue] | None = None, trace: TurnTraceRecord | None = None) -> None:
        """原子保存消息、Profile、可重放结果、计算态和工作记忆；None 保留原值。"""
        working_memory = None
        transcript = None
        match calc_state:
            case ReplyState():
                transcript = calc_state.transcript
                working_memory = calc_state.working_memory
                calc_state = calc_state.calc_state
        connection_context = self._connection(write=True)
        async with connection_context as connection:
            record = await self._read_request(connection, command)
            if record is None or record.status != RequestStatus.RUNNING:
                raise ConversationStorageError("请求不在可提交状态。")
            sql = (
                "SELECT COALESCE(MAX(sequence), -1)+1 FROM conversation_messages "
                "WHERE session_id=?"
            )
            cursor_context = connection.execute(sql, (command.session_id,))
            async with cursor_context as cursor:
                row = await cursor.fetchone()
            assert row is not None
            sequence = row[0]
            timestamp = _now_ms()
            usage = None
            if reply.usage is not None:
                payload = usage_payload(reply.usage)
                usage = json.dumps(payload)
            sql = (
                "INSERT INTO conversation_messages(session_id, sequence, role, content, reasoning, "
                "usage_json, created_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?)"
            )
            messages = [
                (command.session_id, sequence, "user", command.message, None, None, timestamp),
                (command.session_id, sequence + 1, "assistant", reply.content, reply.reasoning, usage, timestamp),
            ]
            await connection.executemany(sql, messages)
            await connection.execute("UPDATE conversation_sessions SET profile_id=?, updated_at_ms=? WHERE session_id=?", (record.profile_id, timestamp, command.session_id))
            sql = (
                "UPDATE agent_requests SET status='succeeded', response_json=?, error_code=NULL, "
                "updated_at_ms=? WHERE session_id=? AND request_id=? AND status='running'"
            )
            response = encode_reply(reply)
            parameters = (response, timestamp, command.session_id, command.request_id)
            await connection.execute(sql, parameters)
            # 计算态写入失败时一并撤销消息与请求成功标记。
            if calc_state is not None:
                await self._write_calc_state(connection, command.session_id, calc_state)
            if working_memory is not None:
                await self._write_working_memory(connection, command.session_id, working_memory)

            if transcript is not None:
                if transcript.session_id != command.session_id:
                    raise ConversationStorageError('规范轮次会话不匹配。')
                await self._write_transcript(connection, transcript)
            if trace is not None:
                if trace.session_id != command.session_id or trace.request_id != command.request_id:
                    raise ConversationStorageError('诊断记录与请求不匹配。')
                await self._write_trace(connection, trace)

    async def fail_request(self, command: ConversationCommand, status: RequestStatus, error_code: str) -> None:
        if status not in {RequestStatus.FAILED, RequestStatus.INTERRUPTED}:
            raise ValueError("失败状态无效")
        connection_context = self._connection(write=True)
        async with connection_context as connection:
            sql = (
                "UPDATE agent_requests SET status=?, error_code=?, updated_at_ms=? "
                "WHERE session_id=? AND request_id=? AND request_fingerprint=? "
                "AND status='running'"
            )
            timestamp = _now_ms()
            fingerprint = command.fingerprint()
            parameters = (status.value, error_code, timestamp, command.session_id, command.request_id, fingerprint)
            await connection.execute(sql, parameters)

    async def delete(self, session_id: str) -> None:
        connection_context = self._connection(write=True)
        async with connection_context as connection:
            await connection.execute("DELETE FROM conversation_sessions WHERE session_id=?", (session_id,))


def _now_ms() -> int:
    timestamp_ns = time.time_ns()
    return timestamp_ns // 1_000_000
