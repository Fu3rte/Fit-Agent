import json
import sqlite3
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any

import aiosqlite

from app.domain.business.models import (
    CatalogExercise,
    PlanRecord,
    PlanSaveRecord,
    PlanSnapshot,
    ProfileContent,
    ProfileRecord,
    ProfileSaveRecord,
    ProfileSnapshot,
    SaveConfirmationOperation,
    WorkoutContent,
    WorkoutListArguments,
    WorkoutListResult,
    WorkoutRecord,
    WorkoutSaveRecord,
    WorkoutSnapshot,
)
from app.infrastructure.persistence.sqlite.database import CommitVeto, Database

_PROFILE_COLS = "version, content, updated_at"
_WORKOUT_COLS = "id, performed_on, version, content, created_at, updated_at"
_PLAN_COLS = "id, is_current, content, created_at"
_CONFIRM_COLS = "operation_id, session_id, business_kind, proposal_id, display_entry_id, confirmation_entry_id, status, result, error, created_at, updated_at"

def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))

def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)

def _decode(model_cls: Any, row: sqlite3.Row, *json_cols: str, bool_cols: tuple[str, ...] = ()) -> Any:
    data = dict(row)
    for col in json_cols:
        if data[col] is not None:
            data[col] = json.loads(data[col])
    for col in bool_cols:
        data[col] = bool(data[col])
    return model_cls.model_validate(data)

@dataclass(frozen=True)
class _SnapshotSpec:
    table: str
    save_table: str
    cols: tuple[str, ...]
    save_cols: tuple[str, ...]
    model: Any
    save_model: Any
    dump_row: Callable[[Any], tuple]
    dump_save: Callable[[Any], tuple]

_SPECS = {
    "profile": _SnapshotSpec(
        "profile_snapshots", "profile_save_records",
        ("proposal_id", "session_id", "request_entry_id", "source_entry_id", "profile_id", "base_profile_version", "payload", "display_entry_id", "confirmation_entry_id", "status", "created_at"),
        ("proposal_id", "session_id", "profile_id", "display_entry_id", "confirmation_entry_id", "result", "saved_at"),
        ProfileSnapshot, ProfileSaveRecord,
        lambda s: (s.proposal_id, s.session_id, s.request_entry_id, s.source_entry_id, s.profile_id, s.base_profile_version, _dump(s.payload.model_dump()), s.display_entry_id, s.confirmation_entry_id, s.status, s.created_at),
        lambda r: (r.proposal_id, r.session_id, r.profile_id, r.display_entry_id, r.confirmation_entry_id, _dump(r.result.model_dump()), r.saved_at),
    ),
    "workout": _SnapshotSpec(
        "workout_snapshots", "workout_save_records",
        ("proposal_id", "session_id", "request_entry_id", "source_entry_id", "performed_on", "base_workout_id", "base_workout_version", "payload", "display_entry_id", "confirmation_entry_id", "status", "created_at"),
        ("proposal_id", "session_id", "display_entry_id", "confirmation_entry_id", "result", "saved_at"),
        WorkoutSnapshot, WorkoutSaveRecord,
        lambda s: (s.proposal_id, s.session_id, s.request_entry_id, s.source_entry_id, s.performed_on, s.base_workout_id, s.base_workout_version, _dump(s.payload.model_dump()), s.display_entry_id, s.confirmation_entry_id, s.status, s.created_at),
        lambda r: (r.proposal_id, r.session_id, r.display_entry_id, r.confirmation_entry_id, _dump(r.result.model_dump()), r.saved_at),
    ),
    "plan": _SnapshotSpec(
        "plan_snapshots", "plan_save_records",
        ("proposal_id", "session_id", "request_entry_id", "source_entry_id", "base_profile_version", "base_plan_id", "payload", "display_entry_id", "confirmation_entry_id", "status", "created_at", "preparation_kind"),
        ("proposal_id", "session_id", "display_entry_id", "confirmation_entry_id", "result", "saved_at"),
        PlanSnapshot, PlanSaveRecord,
        lambda s: (s.proposal_id, s.session_id, s.request_entry_id, s.source_entry_id, s.base_profile_version, s.base_plan_id, _dump(s.payload.model_dump()), s.display_entry_id, s.confirmation_entry_id, s.status, s.created_at, s.preparation_kind),
        lambda r: (r.proposal_id, r.session_id, r.display_entry_id, r.confirmation_entry_id, _dump(r.result.model_dump()), r.saved_at),
    ),
}

class SqliteBusinessRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def transaction(self, veto: CommitVeto | None = None) -> AbstractAsyncContextManager[None]:
        return self._database.transaction_scope(veto)

    async def _exec(self, sql: str, params: tuple, mode: str) -> Any:
        async def run(conn: aiosqlite.Connection) -> Any:
            cur = await conn.execute(sql, params)
            try:
                if mode == "write":
                    return cur.rowcount
                return await (cur.fetchone() if mode == "one" else cur.fetchall())
            finally:
                await cur.close()
        return await self._database.read(run)

    async def _write(self, sql: str, params: tuple = ()) -> int:
        return await self._exec(sql, params, "write")
    async def _fetch_one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        return await self._exec(sql, params, "one")
    async def _fetch_all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return await self._exec(sql, params, "all")

    async def _ins_snap(self, k: str, snap: Any) -> None:
        sp = _SPECS[k]
        await self._write(f"INSERT INTO {sp.table} ({', '.join(sp.cols)}) VALUES ({_marks(len(sp.cols))})", sp.dump_row(snap))
    async def _get_snap(self, k: str, proposal_id: str) -> Any:
        sp = _SPECS[k]
        row = await self._fetch_one(f"SELECT {', '.join(sp.cols)} FROM {sp.table} WHERE proposal_id = ?", (proposal_id,))
        return None if row is None else _decode(sp.model, row, "payload")
    async def _list_snaps(self, k: str, session_id: str) -> list:
        sp = _SPECS[k]
        return [_decode(sp.model, r, "payload") for r in await self._fetch_all(f"SELECT {', '.join(sp.cols)} FROM {sp.table} WHERE session_id = ? ORDER BY created_at, proposal_id", (session_id,))]
    async def _find_snap_conf(self, k: str, session_id: str, conf_id: str) -> Any:
        sp = _SPECS[k]
        row = await self._fetch_one(f"SELECT {', '.join(sp.cols)} FROM {sp.table} WHERE session_id = ? AND confirmation_entry_id = ?", (session_id, conf_id))
        return None if row is None else _decode(sp.model, row, "payload")
    async def _bind_disp(self, k: str, proposal_id: str, display_id: str) -> None:
        await self._write(f"UPDATE {_SPECS[k].table} SET display_entry_id = ? WHERE proposal_id = ?", (display_id, proposal_id))
    async def _begin(self, k: str, proposal_id: str, conf_id: str) -> None:
        await self._write(f"UPDATE {_SPECS[k].table} SET confirmation_entry_id = ?, status = 'processing' WHERE proposal_id = ?", (conf_id, proposal_id))
    async def _set_status(self, k: str, proposal_id: str, status: str) -> None:
        await self._write(f"UPDATE {_SPECS[k].table} SET status = ? WHERE proposal_id = ?", (status, proposal_id))
    async def _complete(self, k: str, record: Any) -> None:
        sp = _SPECS[k]
        await self._write(f"UPDATE {sp.table} SET status = 'saved' WHERE proposal_id = ?", (record.proposal_id,))
        await self._write(f"INSERT INTO {sp.save_table} ({', '.join(sp.save_cols)}) VALUES ({_marks(len(sp.save_cols))})", sp.dump_save(record))
    async def _get_save(self, k: str, proposal_id: str) -> Any:
        sp = _SPECS[k]
        row = await self._fetch_one(f"SELECT {', '.join(sp.save_cols)} FROM {sp.save_table} WHERE proposal_id = ?", (proposal_id,))
        return None if row is None else _decode(sp.save_model, row, "result")
    async def _list_saves(self, k: str, session_id: str) -> list:
        sp = _SPECS[k]
        return [_decode(sp.save_model, r, "result") for r in await self._fetch_all(f"SELECT {', '.join(sp.save_cols)} FROM {sp.save_table} WHERE session_id = ? ORDER BY saved_at, proposal_id", (session_id,))]
    async def _find_save_conf(self, k: str, session_id: str, conf_id: str) -> Any:
        sp = _SPECS[k]
        row = await self._fetch_one(f"SELECT {', '.join(sp.save_cols)} FROM {sp.save_table} WHERE session_id = ? AND confirmation_entry_id = ?", (session_id, conf_id))
        return None if row is None else _decode(sp.save_model, row, "result")
    async def _del_entries(self, k: str, session_id: str, entry_ids: set[str]) -> None:
        if entry_ids:
            ids, m = tuple(entry_ids), _marks(len(entry_ids))
            await self._write(f"DELETE FROM {_SPECS[k].table} WHERE session_id = ? AND (request_entry_id IN ({m}) OR source_entry_id IN ({m}) OR display_entry_id IN ({m}) OR confirmation_entry_id IN ({m}))", (session_id, *ids, *ids, *ids, *ids))
    async def _del_session(self, k: str, session_id: str) -> None:
        await self._write(f"DELETE FROM {_SPECS[k].table} WHERE session_id = ?", (session_id,))
    async def _recover(self, k: str) -> int:
        return await self._write(f"UPDATE {_SPECS[k].table} SET status = 'pending' WHERE status = 'processing'")
    async def _release(self, k: str, proposal_id: str, conf_id: str) -> None:
        await self._write(f"UPDATE {_SPECS[k].table} SET confirmation_entry_id = NULL, status = CASE WHEN status = 'processing' THEN 'pending' ELSE status END WHERE proposal_id = ? AND confirmation_entry_id = ?", (proposal_id, conf_id))

    async def get_profile(self) -> ProfileRecord | None:
        row = await self._fetch_one(f"SELECT {_PROFILE_COLS} FROM profile WHERE id = 1")
        return None if row is None else _decode(ProfileRecord, row, "content")
    async def save_profile(self, content: ProfileContent, version: int, updated_at: int) -> None:
        await self._write("INSERT INTO profile (id, version, content, updated_at) VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET version = excluded.version, content = excluded.content, updated_at = excluded.updated_at", (version, _dump(content.model_dump()), updated_at))
    async def invalidate_pending(self, session_id: str, profile_id: int, keep_proposal_id: str) -> None:
        await self._write("UPDATE profile_snapshots SET status = 'invalidated' WHERE session_id = ? AND profile_id = ? AND status = 'pending' AND proposal_id <> ?", (session_id, profile_id, keep_proposal_id))
    async def invalidate_pending_workouts(self, session_id: str, performed_on: str, keep_proposal_id: str) -> None:
        await self._write("UPDATE workout_snapshots SET status = 'invalidated' WHERE session_id = ? AND performed_on = ? AND status = 'pending' AND proposal_id <> ?", (session_id, performed_on, keep_proposal_id))
    async def invalidate_pending_plans(self, session_id: str, keep_proposal_id: str) -> None:
        await self._write("UPDATE plan_snapshots SET status = 'invalidated' WHERE session_id = ? AND status = 'pending' AND proposal_id <> ?", (session_id, keep_proposal_id))

    async def get_workout(self, workout_id: str) -> WorkoutRecord | None:
        row = await self._fetch_one(f"SELECT {_WORKOUT_COLS} FROM workouts WHERE id = ?", (workout_id,))
        return None if row is None else _decode(WorkoutRecord, row, "content")
    async def get_workout_by_date(self, performed_on: str) -> WorkoutRecord | None:
        row = await self._fetch_one(f"SELECT {_WORKOUT_COLS} FROM workouts WHERE performed_on = ?", (performed_on,))
        return None if row is None else _decode(WorkoutRecord, row, "content")
    async def list_workouts(self, arguments: WorkoutListArguments) -> WorkoutListResult:
        pairs = [(op, v) for op, v in ((">=", arguments.date_from), ("<=", arguments.date_to)) if v is not None]
        where = " WHERE " + " AND ".join(f"performed_on {op} ?" for op, _ in pairs) if pairs else ""
        params = tuple(v for _, v in pairs)
        async with self.transaction():
            count = await self._fetch_one("SELECT COUNT(*) FROM workouts" + where, params)
            assert count is not None
            total, offset = int(count[0]), (arguments.page - 1) * arguments.page_size
            rows = [] if offset >= total else await self._fetch_all(f"SELECT {_WORKOUT_COLS} FROM workouts{where} ORDER BY performed_on DESC, id DESC LIMIT ? OFFSET ?", (*params, arguments.page_size, offset))
            return WorkoutListResult(items=[_decode(WorkoutRecord, r, "content") for r in rows], page=arguments.page, page_size=arguments.page_size, total=total)
    async def insert_workout(self, record: WorkoutRecord) -> None:
        if record.version != 1 or record.created_at != record.updated_at:
            raise ValueError("首次训练记录版本必须为 1，创建与更新时间必须一致。")
        await self._write(f"INSERT INTO workouts ({_WORKOUT_COLS}) VALUES (?, ?, ?, ?, ?, ?)", (record.id, record.performed_on, record.version, _dump(record.content.model_dump()), record.created_at, record.updated_at))
    async def update_workout(self, workout_id: str, base_version: int, content: WorkoutContent, updated_at: int) -> bool:
        return await self._write("UPDATE workouts SET content = ?, version = version + 1, updated_at = ? WHERE id = ? AND version = ?", (_dump(content.model_dump()), updated_at, workout_id, base_version)) == 1

    async def get_current_plan(self) -> PlanRecord | None:
        row = await self._fetch_one(f"SELECT {_PLAN_COLS} FROM plans WHERE is_current = 1")
        return None if row is None else _decode(PlanRecord, row, "content", bool_cols=("is_current",))
    async def get_plan(self, plan_id: str) -> PlanRecord | None:
        row = await self._fetch_one(f"SELECT {_PLAN_COLS} FROM plans WHERE id = ?", (plan_id,))
        return None if row is None else _decode(PlanRecord, row, "content", bool_cols=("is_current",))
    async def list_plans(self) -> list[PlanRecord]:
        return [_decode(PlanRecord, r, "content", bool_cols=("is_current",)) for r in await self._fetch_all(f"SELECT {_PLAN_COLS} FROM plans ORDER BY created_at DESC, id DESC")]
    async def insert_plan(self, record: PlanRecord) -> None:
        async with self.transaction():
            if record.is_current:
                await self._write("UPDATE plans SET is_current = 0 WHERE is_current = 1")
            await self._write(f"INSERT INTO plans ({_PLAN_COLS}) VALUES (?, ?, ?, ?)", (record.id, int(record.is_current), _dump(record.content.model_dump()), record.created_at))

    async def insert_confirmation_operation(self, op: SaveConfirmationOperation) -> None:
        await self._write(f"INSERT INTO save_confirmation_operations ({_CONFIRM_COLS}) VALUES ({_marks(11)})", (op.operation_id, op.session_id, op.business_kind, op.proposal_id, op.display_entry_id, op.confirmation_entry_id, op.status, None if op.result is None else _dump(op.result.model_dump()), None if op.error is None else _dump(op.error.model_dump()), op.created_at, op.updated_at))
    async def get_confirmation_operation(self, operation_id: str) -> SaveConfirmationOperation | None:
        row = await self._fetch_one(f"SELECT {_CONFIRM_COLS} FROM save_confirmation_operations WHERE operation_id = ?", (operation_id,))
        return None if row is None else _decode(SaveConfirmationOperation, row, "result", "error")
    async def list_confirmation_operations_by_entry(self, session_id: str, confirmation_entry_id: str) -> list[SaveConfirmationOperation]:
        return [_decode(SaveConfirmationOperation, r, "result", "error") for r in await self._fetch_all(f"SELECT {_CONFIRM_COLS} FROM save_confirmation_operations WHERE session_id = ? AND confirmation_entry_id = ? ORDER BY created_at, operation_id", (session_id, confirmation_entry_id))]
    async def set_confirmation_operation_outcome(self, operation_id: str, status: str, result: str | None, error: str | None, updated_at: int) -> None:
        await self._write("UPDATE save_confirmation_operations SET status = ?, result = ?, error = ?, updated_at = ? WHERE operation_id = ?", (status, result, error, updated_at, operation_id))
    async def list_confirmation_operations(self, session_id: str) -> list[SaveConfirmationOperation]:
        return [_decode(SaveConfirmationOperation, r, "result", "error") for r in await self._fetch_all(f"SELECT {_CONFIRM_COLS} FROM save_confirmation_operations WHERE session_id = ? ORDER BY created_at, operation_id", (session_id,))]
    async def list_processing_confirmation_operations(self) -> list[SaveConfirmationOperation]:
        return [_decode(SaveConfirmationOperation, r, "result", "error") for r in await self._fetch_all(f"SELECT {_CONFIRM_COLS} FROM save_confirmation_operations WHERE status = 'processing' ORDER BY created_at, operation_id")]
    async def delete_confirmation_operations_for_entries(self, session_id: str, entry_ids: set[str]) -> None:
        if entry_ids:
            ids = tuple(entry_ids)
            where = f"WHERE session_id = ? AND status <> 'saved' AND confirmation_entry_id IN ({_marks(len(ids))})"
            await self._write("INSERT INTO session_operation_invalidations (operation_id, session_id) SELECT operation_id, session_id FROM save_confirmation_operations " + where, (session_id, *ids))
            await self._write("DELETE FROM save_confirmation_operations " + where, (session_id, *ids))
    async def delete_confirmation_operations_for_session(self, session_id: str) -> None:
        await self._write("DELETE FROM save_confirmation_operations WHERE session_id = ? AND status <> 'saved'", (session_id,))

    async def replace_exercises(self, exercises: list[CatalogExercise]) -> None:
        await self._write("DELETE FROM exercises")
        for ex in exercises:
            await self._write("INSERT INTO exercises (id, name, body_part, equipment, target, muscle_group, secondary_muscles, load_convention, steps) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (ex.id, ex.name, ex.body_part, ex.equipment, ex.target, ex.muscle_group, _dump(ex.secondary_muscles), ex.load_convention, _dump(ex.steps.model_dump())))
    async def count_exercises(self) -> int:
        row = await self._fetch_one("SELECT COUNT(*) FROM exercises")
        assert row is not None
        return int(row[0])

def _bind_snapshot_methods() -> None:
    def make(impl: str, kind: str):
        async def method(self, *args):
            return await getattr(self, impl)(kind, *args)
        return method
    for kind, mid, plural in (("profile", "", "saves"), ("workout", "_workout", "workout_saves"), ("plan", "_plan", "plan_saves")):
        for name, impl in (
            (f"insert{mid}_snapshot", "_ins_snap"), (f"get{mid}_snapshot", "_get_snap"),
            (f"list{mid}_snapshots", "_list_snaps"), (f"find{mid}_snapshot_by_confirmation", "_find_snap_conf"),
            (f"bind{mid}_display_entry", "_bind_disp"), (f"begin{mid}_save", "_begin"),
            (f"set{mid}_snapshot_status", "_set_status"), (f"complete{mid}_save", "_complete"),
            (f"get{mid}_save_record", "_get_save"), (f"list{mid}_save_records", "_list_saves"),
            (f"find{mid}_save_record_by_confirmation", "_find_save_conf"),
            (f"delete{mid}_snapshots_for_entries", "_del_entries"),
            (f"delete{mid}_snapshots_for_session", "_del_session"),
            (f"recover_interrupted_{plural}", "_recover"),
            (f"release_{kind}_processing", "_release"),
        ):
            setattr(SqliteBusinessRepository, name, make(impl, kind))

_bind_snapshot_methods()
