import json
import sqlite3
from contextlib import AbstractAsyncContextManager
from typing import Any

import aiosqlite

from app.domain.session.attachments import AttachmentMetadata, attachment_storage_ref
from app.domain.session.models import (
    BusinessContextEntry,
    CompactionEntry,
    Session,
    SessionEntry,
    SessionMessageEntry,
    SessionOperation,
    SessionRun,
    SteeringInput,
)
from app.infrastructure.persistence.sqlite.database import Database

_ATTACHMENT_COLS = "attachment_id, session_id, file_name, size_bytes, storage_ref, created_at"
_RUN_COLS = "session_id, id, request_entry_id, last_entry_id, status, started_at, finished_at, error_code, error_message, stop_reason, stop_diagnostic"
_STEERING_COLS = "session_id, id, run_id, message, status, entry_id, reason, created_at, updated_at"
_OP_COLS = "operation_id, session_id, kind, request, run_id, steering_id, created_at"
_SESSION_COLS = "id, title, active_leaf_id, created_at, updated_at"
_CHILD_TABLES = ("steering_inputs", "session_operations", "session_operation_invalidations", "session_runs", "session_entries", "session_attachments")

def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))
def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)
def _decode(model_cls: Any, row: sqlite3.Row, *json_cols: str) -> Any:
    data = dict(row)
    for col in json_cols:
        if data[col] is not None:
            data[col] = json.loads(data[col])
    return model_cls.model_validate(data)
def _row_to_attachment(row: sqlite3.Row) -> AttachmentMetadata:
    meta = AttachmentMetadata.model_validate(dict(row), strict=True)
    if meta.storage_ref != attachment_storage_ref(meta.session_id, meta.attachment_id, meta.file_name):
        raise ValueError("附件存储引用不兼容")
    return meta
def _row_to_entry(row: sqlite3.Row) -> SessionEntry:
    d = dict(row)
    base = {"session_id": d["session_id"], "id": d["id"], "parent_id": d["parent_id"], "run_id": d["run_id"], "type": d["type"], "created_at": d["created_at"]}
    if d["type"] == "compaction":
        return CompactionEntry.model_validate({**base, "summary": d["summary"], "first_kept_entry_id": d["first_kept_entry_id"], "tokens_before": d["tokens_before"], "usage": json.loads(d["usage"]), "system_message": json.loads(d["system_message"]), "details": None if d["details"] is None else json.loads(d["details"])})
    if d["type"] == "custom_message":
        return BusinessContextEntry.model_validate({**base, "message": json.loads(d["message"])})
    return SessionMessageEntry.model_validate({**base, "messages": json.loads(d["messages"]), "model_omitted": bool(d["model_omitted"]), "confirmation": None if d["confirmation"] is None else json.loads(d["confirmation"])})

class SqliteSessionRepository:
    def __init__(self, database: Database) -> None:
        self._database = database
    def transaction(self) -> AbstractAsyncContextManager[None]:
        return self._database.transaction_scope()
    async def defer_foreign_keys(self) -> None:
        await self._exec("PRAGMA defer_foreign_keys = ON", (), "write")
    async def _exec(self, sql: str, params: tuple = (), mode: str = "write") -> Any:
        async def run(conn: aiosqlite.Connection) -> Any:
            cur = await conn.execute(sql, params)
            try:
                return None if mode == "write" else await (cur.fetchone() if mode == "one" else cur.fetchall())
            finally:
                await cur.close()
        return await self._database.read(run)
    async def _write(self, sql: str, params: tuple = ()) -> None:
        await self._exec(sql, params, "write")
    async def _one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        return await self._exec(sql, params, "one")
    async def _all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return await self._exec(sql, params, "all")
    async def _bind_att(self, table: str, col: str, sid: str, oid: str, aids: list[str]) -> None:
        async with self.transaction():
            for pos, aid in enumerate(aids):
                await self._write(f"INSERT INTO {table} (session_id, {col}, attachment_id, position) VALUES (?, ?, ?, ?)", (sid, oid, aid, pos))
    async def _list_att(self, table: str, col: str, sid: str, oid: str) -> list[AttachmentMetadata]:
        rows = await self._all(f"SELECT a.* FROM {table} AS r LEFT JOIN session_attachments AS a ON a.session_id = r.session_id AND a.attachment_id = r.attachment_id WHERE r.session_id = ? AND r.{col} = ? ORDER BY r.position", (sid, oid))
        return [_row_to_attachment(r) for r in rows]
    async def _del_ids(self, sid: str, table: str, ids: list[str]) -> None:
        if ids:
            await self._write(f"DELETE FROM {table} WHERE session_id = ? AND id IN ({_marks(len(ids))})", (sid, *ids))

    async def get_attachments(self, attachment_ids: list[str]) -> dict[str, AttachmentMetadata]:
        if not attachment_ids:
            return {}
        return {m.attachment_id: m for m in (_row_to_attachment(r) for r in await self._all(f"SELECT {_ATTACHMENT_COLS} FROM session_attachments WHERE attachment_id IN ({_marks(len(attachment_ids))})", tuple(attachment_ids)))}
    async def insert_attachment(self, metadata: AttachmentMetadata) -> None:
        m = AttachmentMetadata.model_validate(metadata.model_dump(), strict=True)
        if m.storage_ref != attachment_storage_ref(m.session_id, m.attachment_id, m.file_name):
            raise ValueError("附件存储引用不兼容")
        await self._write(f"INSERT INTO session_attachments ({_ATTACHMENT_COLS}) VALUES (?, ?, ?, ?, ?, ?)", (m.attachment_id, m.session_id, m.file_name, m.size_bytes, m.storage_ref, m.created_at))
    async def bind_entry_attachments(self, session_id: str, entry_id: str, attachment_ids: list[str]) -> None:
        await self._bind_att("session_entry_attachments", "entry_id", session_id, entry_id, attachment_ids)
    async def bind_steering_attachments(self, session_id: str, steering_id: str, attachment_ids: list[str]) -> None:
        await self._bind_att("steering_input_attachments", "steering_id", session_id, steering_id, attachment_ids)
    async def list_entry_attachments(self, session_id: str, entry_id: str) -> list[AttachmentMetadata]:
        return await self._list_att("session_entry_attachments", "entry_id", session_id, entry_id)
    async def list_steering_attachments(self, session_id: str, steering_id: str) -> list[AttachmentMetadata]:
        return await self._list_att("steering_input_attachments", "steering_id", session_id, steering_id)

    async def insert_session(self, session: Session) -> None:
        await self._write(f"INSERT INTO sessions ({_SESSION_COLS}) VALUES (?, ?, ?, ?, ?)", (session.id, session.title, session.active_leaf_id, session.created_at, session.updated_at))
    async def update_session(self, session: Session) -> None:
        await self._write("UPDATE sessions SET title = ?, active_leaf_id = ?, updated_at = ? WHERE id = ?", (session.title, session.active_leaf_id, session.updated_at, session.id))
    async def get_session(self, session_id: str) -> Session | None:
        r = await self._one(f"SELECT {_SESSION_COLS} FROM sessions WHERE id = ?", (session_id,))
        return None if r is None else _decode(Session, r)
    async def list_sessions(self) -> list[Session]:
        return [_decode(Session, r) for r in await self._all(f"SELECT {_SESSION_COLS} FROM sessions ORDER BY created_at, id")]
    async def delete_session(self, session_id: str) -> None:
        for t in _CHILD_TABLES:
            await self._write(f"DELETE FROM {t} WHERE session_id = ?", (session_id,))
        await self._write("DELETE FROM sessions WHERE id = ?", (session_id,))

    async def insert_entry(self, entry: SessionEntry) -> None:
        if isinstance(entry, BusinessContextEntry):
            await self._write("INSERT INTO session_entries (session_id, id, parent_id, run_id, type, message, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (entry.session_id, entry.id, entry.parent_id, entry.run_id, entry.type, _dump(entry.message.model_dump(exclude_unset=True)), entry.created_at))
        elif isinstance(entry, CompactionEntry):
            await self._write("INSERT INTO session_entries (session_id, id, parent_id, run_id, type, messages, summary, first_kept_entry_id, tokens_before, usage, system_message, details, created_at) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)", (entry.session_id, entry.id, entry.parent_id, entry.run_id, entry.type, entry.summary, entry.first_kept_entry_id, entry.tokens_before, _dump(entry.usage.model_dump(exclude_unset=True)), _dump(entry.system_message.model_dump(exclude_unset=True)), None if entry.details is None else _dump(entry.details.model_dump(exclude_unset=True)), entry.created_at))
        else:
            await self._write("INSERT INTO session_entries (session_id, id, parent_id, run_id, type, messages, created_at, model_omitted, confirmation) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (entry.session_id, entry.id, entry.parent_id, entry.run_id, entry.type, _dump([m.model_dump(exclude_unset=True) for m in entry.messages]), entry.created_at, int(entry.model_omitted), None if entry.confirmation is None else _dump(entry.confirmation.model_dump())))
    async def delete_entries(self, session_id: str, entry_ids: list[str]) -> None:
        await self._del_ids(session_id, "session_entries", entry_ids)
    async def get_entry(self, session_id: str, entry_id: str) -> SessionEntry | None:
        r = await self._one("SELECT * FROM session_entries WHERE session_id = ? AND id = ?", (session_id, entry_id))
        return None if r is None else _row_to_entry(r)
    async def list_entries(self, session_id: str) -> list[SessionEntry]:
        return [_row_to_entry(r) for r in await self._all("SELECT * FROM session_entries WHERE session_id = ? ORDER BY created_at, id", (session_id,))]

    async def insert_run(self, run: SessionRun) -> None:
        await self._write(f"INSERT INTO session_runs ({_RUN_COLS}) VALUES ({_marks(11)})", (run.session_id, run.id, run.request_entry_id, run.last_entry_id, run.status, run.started_at, run.finished_at, run.error_code, run.error_message, run.stop_reason, run.stop_diagnostic))
    async def delete_runs(self, session_id: str, run_ids: list[str]) -> None:
        await self._del_ids(session_id, "session_runs", run_ids)
    async def update_run(self, run: SessionRun) -> None:
        await self._write("UPDATE session_runs SET request_entry_id = ?, last_entry_id = ?, status = ?, started_at = ?, finished_at = ?, error_code = ?, error_message = ?, stop_reason = ?, stop_diagnostic = ? WHERE session_id = ? AND id = ?", (run.request_entry_id, run.last_entry_id, run.status, run.started_at, run.finished_at, run.error_code, run.error_message, run.stop_reason, run.stop_diagnostic, run.session_id, run.id))
    async def get_run(self, session_id: str, run_id: str) -> SessionRun | None:
        r = await self._one(f"SELECT {_RUN_COLS} FROM session_runs WHERE session_id = ? AND id = ?", (session_id, run_id))
        return None if r is None else _decode(SessionRun, r)
    async def get_run_by_id(self, run_id: str) -> SessionRun | None:
        r = await self._one(f"SELECT {_RUN_COLS} FROM session_runs WHERE id = ?", (run_id,))
        return None if r is None else _decode(SessionRun, r)
    async def list_runs(self, session_id: str) -> list[SessionRun]:
        return [_decode(SessionRun, r) for r in await self._all(f"SELECT {_RUN_COLS} FROM session_runs WHERE session_id = ? ORDER BY started_at, id", (session_id,))]
    async def find_running_run(self) -> SessionRun | None:
        r = await self._one(f"SELECT {_RUN_COLS} FROM session_runs WHERE status = 'running' ORDER BY started_at, id LIMIT 1")
        return None if r is None else _decode(SessionRun, r)
    async def find_running_run_for_session(self, session_id: str) -> SessionRun | None:
        r = await self._one(f"SELECT {_RUN_COLS} FROM session_runs WHERE session_id = ? AND status = 'running' ORDER BY started_at, id LIMIT 1", (session_id,))
        return None if r is None else _decode(SessionRun, r)
    async def list_running_runs(self) -> list[SessionRun]:
        return [_decode(SessionRun, r) for r in await self._all(f"SELECT {_RUN_COLS} FROM session_runs WHERE status = 'running' ORDER BY started_at, id")]

    async def insert_steering(self, s: SteeringInput) -> None:
        await self._write(f"INSERT INTO steering_inputs ({_STEERING_COLS}) VALUES ({_marks(9)})", (s.session_id, s.id, s.run_id, _dump(s.message.model_dump(exclude_unset=True)), s.status, s.entry_id, s.reason, s.created_at, s.updated_at))
    async def delete_steering(self, session_id: str, steering_ids: list[str]) -> None:
        await self._del_ids(session_id, "steering_inputs", steering_ids)
    async def update_steering(self, s: SteeringInput) -> None:
        await self._write("UPDATE steering_inputs SET status = ?, entry_id = ?, reason = ?, updated_at = ? WHERE session_id = ? AND id = ?", (s.status, s.entry_id, s.reason, s.updated_at, s.session_id, s.id))
    async def get_steering(self, session_id: str, steering_id: str) -> SteeringInput | None:
        r = await self._one(f"SELECT {_STEERING_COLS} FROM steering_inputs WHERE session_id = ? AND id = ?", (session_id, steering_id))
        return None if r is None else _decode(SteeringInput, r, "message")
    async def list_steering(self, session_id: str, run_id: str) -> list[SteeringInput]:
        return [_decode(SteeringInput, r, "message") for r in await self._all(f"SELECT {_STEERING_COLS} FROM steering_inputs WHERE session_id = ? AND run_id = ? ORDER BY created_at, id", (session_id, run_id))]
    async def list_pending_steering(self, session_id: str, run_id: str) -> list[SteeringInput]:
        return [_decode(SteeringInput, r, "message") for r in await self._all(f"SELECT {_STEERING_COLS} FROM steering_inputs WHERE session_id = ? AND run_id = ? AND status = 'pending' ORDER BY created_at, id", (session_id, run_id))]

    async def insert_operation(self, op: SessionOperation) -> None:
        await self._write(f"INSERT INTO session_operations ({_OP_COLS}) VALUES ({_marks(7)})", (op.operation_id, op.session_id, op.kind, _dump(op.request), op.run_id, op.steering_id, op.created_at))
    async def delete_operations(self, operation_ids: list[str]) -> None:
        if operation_ids:
            await self._write(f"DELETE FROM session_operations WHERE operation_id IN ({_marks(len(operation_ids))})", tuple(operation_ids))
    async def list_operations(self, session_id: str) -> list[SessionOperation]:
        return [_decode(SessionOperation, r, "request") for r in await self._all(f"SELECT {_OP_COLS} FROM session_operations WHERE session_id = ? ORDER BY created_at, operation_id", (session_id,))]
    async def get_operation(self, operation_id: str) -> SessionOperation | None:
        r = await self._one(f"SELECT {_OP_COLS} FROM session_operations WHERE operation_id = ?", (operation_id,))
        return None if r is None else _decode(SessionOperation, r, "request")
    async def insert_operation_invalidation(self, operation_id: str, session_id: str) -> None:
        await self._write("INSERT INTO session_operation_invalidations (operation_id, session_id) VALUES (?, ?)", (operation_id, session_id))
    async def get_operation_invalidation(self, operation_id: str) -> str | None:
        r = await self._one("SELECT session_id FROM session_operation_invalidations WHERE operation_id = ?", (operation_id,))
        return None if r is None else r[0]
    async def confirmation_operation_exists(self, operation_id: str) -> bool:
        return await self._one("SELECT 1 FROM save_confirmation_operations WHERE operation_id = ?", (operation_id,)) is not None
