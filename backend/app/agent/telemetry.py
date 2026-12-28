import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import CancelledError as FutureCancelledError
from contextlib import suppress
from dataclasses import make_dataclass
from enum import StrEnum
from pathlib import Path
from threading import Lock
from time import perf_counter, time_ns
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self
from uuid import uuid4

import aiosqlite
import pydantic as P

if TYPE_CHECKING:
    from app.agent.cloud_trace import SpanExportSink

ROOT_SPAN_NAMES, RETENTION_DAYS, SCHEMA_VERSION = ("agent_run", "confirmation"), 30, 1
_RETENTION_MS = RETENTION_DAYS * 86_400_000
_CONTROLLED_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_Measure = Annotated[float, P.Field(ge=0, allow_inf_nan=False)]
_Temp = Annotated[float, P.Field(allow_inf_nan=False)]
_Token = Annotated[int, P.Field(ge=0)]
_Count = Annotated[int, P.Field(ge=0)]
_Text = Annotated[str, P.Field(min_length=1)]
_TraceId = Annotated[str, P.Field(pattern=r"^[0-9a-f]{32}$")]
_Uuid = Annotated[str, P.Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]
_ErrorCode = Annotated[str, P.Field(pattern=_CONTROLLED_CODE.pattern)]

SpanName = StrEnum("SpanName", {n: n for n in ("agent_run", "turn", "model", "tool", "compaction", "confirmation")})
SpanStatus = StrEnum("SpanStatus", {n: n for n in ("completed", "failed", "cancelled")})

class _Attrs(P.BaseModel):
    model_config = P.ConfigDict(extra="forbid", frozen=True)

def _attr_model(name: str, **fields):
    return P.create_model(name, __base__=_Attrs, **{k: (v, None) for k, v in fields.items()})

AgentRunAttributes = _attr_model(
    "AgentRunAttributes",
    first_text_ms=_Measure | None,
    request_budget_used=_Count | None,
    recovery_budget_used=_Count | None,
    context_window=_Token | None,
    model_calls=_Count | None,
    turn_count=_Count | None,
    origin=_Text | None,
    first_tool_name=_Text | None,
    skills_read=list[_Text] | None,
    tool_error_count=_Count | None,
)
TurnAttributes = _attr_model(
    "TurnAttributes",
    turn_id=_Text | None,
    turn_index=_Count | None,
    tool_batch_wait_ms=_Measure | None,
    tool_prepare_started_at_ms=_Measure | None,
    tool_first_result_ms=_Measure | None,
    tool_finalized_ms=_Measure | None,
)
ModelAttributes = _attr_model(
    "ModelAttributes",
    provider=_Text | None,
    model=_Text | None,
    call_kind=Literal["normal", "history_summary", "turn_prefix_summary"] | None,
    stop_reason=Literal["stop", "length", "toolUse", "error", "aborted"] | None,
    first_text_ms=_Measure | None,
    input_tokens=_Token | None,
    output_tokens=_Token | None,
    cache_read_tokens=_Token | None,
    cache_write_tokens=_Token | None,
    message_id=_Text | None,
    compaction_id=_Text | None,
    attempt_count=_Count | None,
    max_tokens=_Token | None,
    temperature=_Temp | None,
    # reasoning_tokens is a subset of output_tokens; cache_write_1h_tokens is a subset of cache_write_tokens.
    reasoning_tokens=_Token | None,
    cache_write_1h_tokens=_Token | None,
    total_tokens=_Token | None,
    raw_stop_reason=_Text | None,
    response_model=_Text | None,
    response_id=_Text | None,
    context_window=_Token | None,
    reserve_tokens=_Token | None,
    context_tokens_estimated=_Token | None,
    instructions_and_tools_tokens=_Token | None,
    conversation_tokens=_Token | None,
    cache_category=Literal["first", "append", "summary", "reset"] | None,
    first_difference_index=_Count | None,
    cache_events=list[str] | None,
    observation_id=_Text | None,
)
ToolAttributes = _attr_model(
    "ToolAttributes",
    tool_call_id=_Text | None,
    tool_name=_Text | None,
    execution_ms=_Measure | None,
    postprocess_ms=_Measure | None,
    execution_mode=Literal["parallel", "sequential"] | None,
    is_error=bool | None,
    error_code=_ErrorCode | None,
    truncated=bool | None,
    output_chars=_Count | None,
    permission_decision=Literal["allow", "block", "check_failed", "not_required"] | None,
    block_reason=_Text | None,
)
CompactionAttributes = _attr_model(
    "CompactionAttributes",
    reason=Literal["threshold", "overflow"] | None,
    compaction_id=_Text | None,
    tokens_before=_Token | None,
    tokens_after=_Token | None,
    context_window=_Token | None,
    reserve_tokens=_Token | None,
    keep_recent_tokens=_Token | None,
    is_split_turn=bool | None,
    first_kept_entry_id=_Text | None,
    summarized_entry_count=_Count | None,
    previous_compaction_id=_Text | None,
)
ConfirmationAttributes = _attr_model("ConfirmationAttributes", business_kind=Literal["profile", "plan", "workout"] | None)

_ATTRIBUTE_MODELS: dict[SpanName, type[P.BaseModel]] = {
    SpanName.agent_run: AgentRunAttributes, SpanName.turn: TurnAttributes,
    SpanName.model: ModelAttributes, SpanName.tool: ToolAttributes,
    SpanName.compaction: CompactionAttributes, SpanName.confirmation: ConfirmationAttributes,
}
_START_REQUIRED: dict[SpanName, frozenset[str]] = {
    SpanName.agent_run: frozenset(), SpanName.turn: frozenset(),
    SpanName.model: frozenset({"provider", "model", "call_kind"}), SpanName.tool: frozenset({"tool_call_id"}),
    SpanName.compaction: frozenset({"reason"}), SpanName.confirmation: frozenset({"business_kind"}),
}

def uuid4_hex() -> str:
    return uuid4().hex

def uuid4_canonical() -> str:
    return str(uuid4())

class SpanRecord(P.BaseModel):
    model_config = P.ConfigDict(extra="forbid", frozen=True)
    trace_id: _TraceId
    span_id: int = P.Field(ge=1)
    parent_span_id: int | None = P.Field(ge=1)
    session_id: _Uuid
    run_id: _Uuid | None
    operation_id: _Uuid
    name: SpanName
    started_at: int = P.Field(ge=0)
    finished_at: int = P.Field(ge=0)
    duration_ms: _Measure
    status: SpanStatus
    error_code: _ErrorCode | None
    attributes: dict[str, Any]

    @P.field_validator("trace_id")
    @classmethod
    def _trace_is_uuidv4(cls, value: str) -> str:
        if int(value[12], 16) != 4:
            raise ValueError("trace_id 必须是 UUIDv4 的小写 hex")
        return value

    @P.model_validator(mode="after")
    def _check_identity(self) -> Self:
        _ATTRIBUTE_MODELS[self.name].model_validate(self.attributes)
        if self.parent_span_id == self.span_id:
            raise ValueError("Span 不能是自己的父节点")
        root = self.name.value in ROOT_SPAN_NAMES
        if root and self.parent_span_id is not None:
            raise ValueError(f"{self.name.value} 只能是根 Span")
        if self.parent_span_id is None and not root:
            raise ValueError(f"{self.name.value} 必须挂在父 Span 下")
        if self.parent_span_id is None and (self.name is SpanName.agent_run) != (self.run_id is not None):
            raise ValueError("Agent 根记录携带 run_id，确认根记录 run_id 为 null")
        return self

    def to_row(self) -> tuple:
        return (self.trace_id, self.span_id, self.parent_span_id, self.session_id, self.run_id, self.operation_id, self.name.value, self.started_at, self.finished_at, self.duration_ms, self.status.value, self.error_code, json.dumps(self.attributes, ensure_ascii=False, allow_nan=False, sort_keys=True))

def trace_database_path() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "trace.db"

_SpanState = make_dataclass("_SpanState", [("span_id", int), ("parent_span_id", int | None), ("name", SpanName), ("attributes", dict[str, Any]), ("status", SpanStatus), ("error_code", str | None), ("explicit_status", bool), ("started_at", int), ("started_perf", float), ("finished_at", int | None, None), ("duration_ms", float | None, None), ("settled", bool, False)])

class TraceSpan:
    __slots__ = ("_trace", "_state")
    def __init__(self, trace: "RunTrace | None" = None, state: _SpanState | None = None) -> None:
        self._trace, self._state = trace, state
    def start_span(self, name: str, attributes: Mapping[str, Any] | None, callback: Callable[["TraceSpan"], Any]) -> Any:
        return callback(self) if self._state is None else self._trace._begin(self._state, name, attributes, callback)
    def open(self, name: str, attributes: Mapping[str, Any] | None = None) -> "TraceSpan":
        if self._state is None or self._trace is None:
            return TraceSpan(self._trace)
        created: _SpanState | None = None
        with suppress(Exception):
            created = self._trace._create(self._state, name, attributes)
        return TraceSpan(self._trace, created)
    def settle(self, error: BaseException | None = None) -> None:
        if self._state is not None:
            self._trace._settle(self._state, error)
    def set_attributes(self, attributes: Mapping[str, Any]) -> None:
        if self._state is not None:
            with suppress(Exception):
                self._trace._merge_attributes(self._state, attributes)
    def set_status(self, status: str, error_code: str | None = None) -> None:
        if self._state is not None:
            with suppress(Exception):
                self._trace._record_status(self._state, status, error_code)
    @property
    def trace_id(self) -> str:
        return self._trace.trace_id if self._trace is not None else ""
    def record_first_text(self) -> None:
        if self._state is not None:
            with suppress(Exception):
                self._trace._merge_attributes(self._state, {"first_text_ms": max(0.0, (perf_counter() - self._state.started_perf) * 1000)}, once="first_text_ms")

class RunTrace:
    def __init__(self, *, session_id: str, operation_id: str, run_id: str | None = None, trace_id: str | None = None, contains: Callable[[object], bool] | None = None, accepted_at: int | None = None, accepted_perf: float | None = None) -> None:
        self.trace_id = uuid4_hex() if trace_id is None else trace_id
        self.session_id, self.run_id, self.operation_id = session_id, run_id, operation_id
        self._contains, self._accepted_at, self._accepted_perf = contains, accepted_at, accepted_perf
        self._lock, self._spans, self._root, self._next_span_id, self._released = Lock(), [], None, 1, False
    @property
    def root_span_id(self) -> int | None:
        with self._lock:
            return None if self._root is None else self._root.span_id
    @property
    def released(self) -> bool:
        with self._lock:
            return self._released
    def start_span(self, name: str, attributes: Mapping[str, Any] | None, callback: Callable[[TraceSpan], Any]) -> Any:
        return self._begin(None, name, attributes, callback)
    def _begin(self, parent: _SpanState | None, name: str, attributes: Mapping[str, Any] | None, callback: Callable[[TraceSpan], Any]) -> Any:
        state: _SpanState | None = None
        with suppress(Exception):
            state = self._create(parent, name, attributes)
        if state is None:
            return callback(TraceSpan(self))
        try:
            result = callback(TraceSpan(self, state))
        except BaseException as error:
            self._settle(state, error)
            raise
        if isinstance(result, Awaitable):
            return _await_and_settle(self, state, result)
        self._settle(state, None)
        return result
    def _create(self, parent: _SpanState | None, name: str, attributes: Mapping[str, Any] | None) -> _SpanState:
        with self._lock:
            if self._released:
                raise RuntimeError("记录器已释放")
            span_name = SpanName(name)
            if parent is not None and parent.settled:
                raise RuntimeError("父 Span 已结算")
            root = parent is None
            if root and (self._root is not None or span_name.value not in ROOT_SPAN_NAMES):
                raise RuntimeError("根 Span 身份不符合数据契约")
            payload = dict(attributes or {})
            if missing := _START_REQUIRED[span_name] - {k for k, v in payload.items() if v is not None}:
                raise ValueError(f"缺少必填属性: {sorted(missing)}")
            state = _SpanState(
                self._next_span_id, None if root else parent.span_id, span_name,
                _ATTRIBUTE_MODELS[span_name].model_validate(payload).model_dump(exclude_none=True),
                SpanStatus.completed, None, False,
                self._accepted_at if root and self._accepted_at is not None else time_ns() // 1_000_000,
                self._accepted_perf if root and self._accepted_perf is not None else perf_counter(),
            )
            self._next_span_id += 1
            self._spans.append(state)
            if root:
                self._root = state
            return state
    def _merge_attributes(self, state: _SpanState, attributes: Mapping[str, Any], *, once: str | None = None) -> None:
        with self._lock:
            if self._released or state.settled or (once and once in state.attributes):
                return
            state.attributes = {**state.attributes, **_ATTRIBUTE_MODELS[state.name].model_validate(dict(attributes)).model_dump(exclude_none=True)}
    def _record_status(self, state: _SpanState, status: str, error_code: str | None) -> None:
        with self._lock:
            if self._released or state.settled:
                return
            value = SpanStatus(status)
            if error_code is not None and not _CONTROLLED_CODE.fullmatch(error_code):
                raise ValueError("error_code 必须是受控错误码")
            state.status, state.error_code, state.explicit_status = value, error_code, True
    def _settle(self, state: _SpanState, error: BaseException | None) -> None:
        with suppress(Exception):
            with self._lock:
                if self._released or state.settled:
                    return
                if not state.explicit_status:
                    state.status = SpanStatus.completed if error is None else SpanStatus.cancelled if isinstance(error, (asyncio.CancelledError, FutureCancelledError)) else SpanStatus.failed
                state.finished_at, state.duration_ms, state.settled = time_ns() // 1_000_000, max(0.0, (perf_counter() - state.started_perf) * 1000), True
    def records(self) -> list[SpanRecord]:
        with self._lock:
            states = sorted(self._spans, key=lambda item: item.span_id)
        kept, rejected = [], set()
        for st in states:
            if st.parent_span_id in rejected:
                rejected.add(st.span_id)
                continue
            try:
                rec = SpanRecord(trace_id=self.trace_id, span_id=st.span_id, parent_span_id=st.parent_span_id, session_id=self.session_id, run_id=self.run_id, operation_id=self.operation_id, name=st.name, started_at=st.started_at, finished_at=st.finished_at, duration_ms=st.duration_ms, status=st.status, error_code=st.error_code, attributes=dict(st.attributes))
            except Exception:
                rejected.add(st.span_id)
                continue
            if self._contains is not None and self._contains(rec.model_dump()):
                rejected.add(st.span_id)
                continue
            kept.append(rec)
        return kept
    def release(self) -> None:
        with self._lock:
            self._spans, self._released = [], True
    async def finish(self, store: "TraceStore | None", sink: "SpanExportSink | None" = None) -> None:
        with suppress(Exception):
            if records := self.records():
                if store is not None:
                    with suppress(Exception):
                        await store.save(records)
                if sink is not None:
                    with suppress(Exception):
                        sink.submit(records)
        self.release()

async def _await_and_settle(trace: RunTrace, state: _SpanState, awaitable: Awaitable[Any]) -> Any:
    try:
        result = await awaitable
    except BaseException as error:
        trace._settle(state, error)
        raise
    trace._settle(state, None)
    return result

_COLUMNS = ("trace_id", "span_id", "parent_span_id", "session_id", "run_id", "operation_id", "name", "started_at", "finished_at", "duration_ms", "status", "error_code", "attributes")
_INDEXES = frozenset({"spans_agent_root", "spans_confirmation_root"})
_COLS_SQL = ", ".join(_COLUMNS)
_INSERT_SQL = f"INSERT INTO spans ({_COLS_SQL}) VALUES ({', '.join('?' * len(_COLUMNS))})"
_SELECT_SQL = f"SELECT {_COLS_SQL} FROM spans"
_SCHEMA_SQL = "CREATE TABLE spans (trace_id TEXT NOT NULL, span_id INTEGER NOT NULL CHECK (span_id > 0), parent_span_id INTEGER, session_id TEXT NOT NULL, run_id TEXT, operation_id TEXT NOT NULL, name TEXT NOT NULL CHECK (name IN ('agent_run','turn','model','tool','compaction','confirmation')), started_at INTEGER NOT NULL, finished_at INTEGER NOT NULL, duration_ms REAL NOT NULL CHECK (duration_ms >= 0), status TEXT NOT NULL CHECK (status IN ('completed','failed','cancelled')), error_code TEXT, attributes TEXT NOT NULL CHECK (json_valid(attributes)), PRIMARY KEY (trace_id, span_id), FOREIGN KEY (trace_id, parent_span_id) REFERENCES spans (trace_id, span_id) ON DELETE CASCADE) STRICT; CREATE UNIQUE INDEX spans_agent_root ON spans (run_id) WHERE name = 'agent_run'; CREATE UNIQUE INDEX spans_confirmation_root ON spans (operation_id) WHERE name = 'confirmation';"

class TraceStore:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection
    async def save(self, records: Sequence[SpanRecord], *, now_ms: int | None = None) -> None:
        await self._connection.execute("BEGIN")
        try:
            await self.purge_expired(now_ms=now_ms)
            await self._connection.executemany(_INSERT_SQL, [r.to_row() for r in records])
            await self._connection.execute("COMMIT")
        except BaseException:
            if self._connection.in_transaction:
                await self._connection.execute("ROLLBACK")
            raise
    async def purge_expired(self, *, now_ms: int | None = None) -> int:
        cutoff = (time_ns() // 1_000_000 if now_ms is None else now_ms) - _RETENTION_MS
        cur = await self._connection.execute("DELETE FROM spans WHERE parent_span_id IS NULL AND started_at < ?", (cutoff,))
        deleted = cur.rowcount
        await cur.close()
        return deleted
    async def read_trace(self, trace_id: str) -> list[SpanRecord]:
        cur = await self._connection.execute(f"{_SELECT_SQL} WHERE trace_id = ? ORDER BY span_id", (trace_id,))
        rows = await cur.fetchall()
        await cur.close()
        return [SpanRecord.model_validate({**dict(r), "attributes": json.loads(r["attributes"])}) for r in rows]
    async def trace_count(self) -> int:
        row = await _query_one(self._connection, "SELECT count(*) FROM spans")
        return int(row[0])
    async def close(self) -> None:
        await self._connection.close()

async def _query_one(conn: aiosqlite.Connection, sql: str):
    cur = await conn.execute(sql)
    row = await cur.fetchone()
    await cur.close()
    return row

async def _query_col(conn: aiosqlite.Connection, sql: str, col: int = 0) -> list[str]:
    cur = await conn.execute(sql)
    rows = await cur.fetchall()
    await cur.close()
    return [r[col] for r in rows]

async def _verify_schema(conn: aiosqlite.Connection) -> None:
    if (cols := await _query_col(conn, "PRAGMA table_info(spans)", 1)) != list(_COLUMNS):
        raise RuntimeError(f"观测库 spans 列不兼容：{cols}")
    if missing := sorted(_INDEXES - set(await _query_col(conn, "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"))):
        raise RuntimeError(f"观测库结构缺失：{missing}")

async def open_trace_store(path: Path | str | None = None) -> TraceStore:
    resolved = Path(path) if path is not None else trace_database_path()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(resolved, isolation_level=None)
    conn.row_factory = aiosqlite.Row
    try:
        await conn.execute("PRAGMA foreign_keys = ON")
        if (fk := await _query_one(conn, "PRAGMA foreign_keys")) is None or fk[0] != 1:
            raise RuntimeError("无法开启外键约束 PRAGMA foreign_keys = ON")
        ver_row = await _query_one(conn, "PRAGMA user_version")
        version = 0 if ver_row is None else int(ver_row[0])
        if version == 0:
            if existing := await _query_col(conn, "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"):
                raise RuntimeError(f"观测库 user_version 为 0 但已存在结构：{existing}")
            await conn.executescript(f"BEGIN;{_SCHEMA_SQL}PRAGMA user_version = {SCHEMA_VERSION};COMMIT;")
        elif version != SCHEMA_VERSION:
            raise RuntimeError(f"不支持的观测库 schema 版本：{version}")
        await _verify_schema(conn)
        store = TraceStore(conn)
        await store.purge_expired()
        return store
    except BaseException:
        await conn.close()
        raise

async def connect_trace_store(path: Path | str | None = None) -> TraceStore | None:
    with suppress(Exception):
        return await open_trace_store(path)
    return None
