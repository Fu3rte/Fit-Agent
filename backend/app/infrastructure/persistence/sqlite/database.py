import asyncio
import os
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TypeVar

import aiosqlite

from app.domain.business.errors import CommitVetoed

T = TypeVar("T")
CommitVeto = Callable[[], bool]
SCHEMA_VERSION = 18
_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATIONS: dict[int, Path] = {int(p.name.split("_", 1)[0]): p for p in sorted(_MIGRATIONS_DIR.glob("*.sql"))}
_FOREIGN_KEY_REBUILDS = frozenset({10, 11, 14, 18})
_FTS5_SHADOW_SUFFIXES = ("_data", "_idx", "_content", "_docsize", "_config")

def _is_fts5_virtual_sql(sql: str | None) -> bool:
    if not sql:
        return False
    normalized = " ".join(sql.casefold().split()).replace(" (", "(")
    return normalized.startswith("create virtual table ") and " using fts5(" in normalized

def _extract_foreign_keys(rows: list[tuple]) -> set[tuple[str, frozenset[tuple[str, str]]]]:
    grouped: dict[tuple[str, int], set[tuple[str, str]]] = {}
    for row in rows:
        grouped.setdefault((row[2], row[0]), set()).add((row[3], row[4]))
    return {(target, frozenset(pairs)) for (target, _id), pairs in grouped.items()}

def _build_reference_schema():
    ref = sqlite3.connect(":memory:", isolation_level=None)
    try:
        ref.execute("PRAGMA foreign_keys = ON")
        for version in range(1, SCHEMA_VERSION + 1):
            rebuild = version in _FOREIGN_KEY_REBUILDS
            if rebuild:
                ref.execute("PRAGMA foreign_keys = OFF")
                ref.execute("PRAGMA legacy_alter_table = ON")
            try:
                ref.executescript(f"BEGIN;\n{_MIGRATIONS[version].read_text(encoding='utf-8')}\nPRAGMA user_version = {version};\nCOMMIT;")
            finally:
                if rebuild:
                    ref.execute("PRAGMA legacy_alter_table = OFF")
                    ref.execute("PRAGMA foreign_keys = ON")
        table_rows = ref.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        tables = [r[0] for r in table_rows]
        fts5_tables = frozenset(name for name, sql in table_rows if _is_fts5_virtual_sql(sql))
        fts5_shadows = frozenset(
            f"{name}{suffix}"
            for name in fts5_tables
            for suffix in _FTS5_SHADOW_SUFFIXES
        ) & frozenset(tables)
        table_cols, nullable, fks = {}, set(), {}
        for t in tables:
            info = ref.execute(f"PRAGMA table_info({t})").fetchall()
            table_cols[t] = frozenset(r[1] for r in info)
            nullable.update((t, r[1]) for r in info if not r[3])
            fks[t] = _extract_foreign_keys(ref.execute(f"PRAGMA foreign_key_list({t})").fetchall())
        indexes = frozenset(r[0] for r in ref.execute("SELECT name FROM sqlite_master WHERE type='index'"))
        triggers = frozenset(r[0] for r in ref.execute("SELECT name FROM sqlite_master WHERE type='trigger'"))
        return table_cols, frozenset(nullable), fks, indexes, triggers, fts5_tables, fts5_shadows
    finally:
        ref.close()

_TABLE_COLUMNS, _NULLABLE_COLUMNS, _FOREIGN_KEYS, _INDEXES, _TRIGGERS, _FTS5_VIRTUAL_TABLES, _FTS5_SHADOW_TABLES = _build_reference_schema()

def default_database_path() -> Path:
    return Path(__file__).resolve().parents[4] / "data" / "fit-agent.db"

class Database:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection
        self._lock = asyncio.Lock()
        self._veto: CommitVeto | None = None
        self._owner: ContextVar[asyncio.Task | None] = ContextVar(f"session_database_transaction_{id(self)}", default=None)

    @property
    def connection(self) -> aiosqlite.Connection:
        return self._connection

    def _owns_transaction(self) -> bool:
        current = asyncio.current_task()
        return current is not None and self._owner.get() is current

    async def read(self, operation: Callable[[aiosqlite.Connection], Awaitable[T]]) -> T:
        if self._owns_transaction():
            return await operation(self._connection)
        async with self._lock:
            return await operation(self._connection)

    @asynccontextmanager
    async def transaction_scope(self, veto: CommitVeto | None = None) -> AsyncIterator[None]:
        if self._owns_transaction():
            yield
            return
        async with self._lock:
            token = self._owner.set(asyncio.current_task())
            try:
                await self._statement("BEGIN")
                yield
                await self._commit(veto)
            except BaseException:
                await self._rollback()
                raise
            finally:
                self._owner.reset(token)

    def _checking(self) -> int:
        # Runs on sqlite thread; inspect pure Python state only.
        veto = self._veto
        return 1 if veto is not None and veto() else 0

    async def _commit(self, veto: CommitVeto | None) -> None:
        if veto is None:
            await self._statement("COMMIT")
            return
        self._veto = veto
        try:
            await self._connection.set_progress_handler(self._checking, 1)
            try:
                await self._statement("COMMIT")
            except sqlite3.OperationalError as error:
                if self._connection.in_transaction:
                    raise CommitVetoed() from error
                raise
        finally:
            await self._connection.set_progress_handler(None, 0)
            self._veto = None

    async def _statement(self, sql: str) -> None:
        pending = asyncio.ensure_future(self._connection.execute(sql))
        cancelled = False
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                cancelled = True
                if (task := asyncio.current_task()) is not None:
                    task.uncancel()
            except BaseException:
                break
        failure = pending.exception() if pending.done() and not pending.cancelled() else None
        if cancelled:
            raise asyncio.CancelledError()
        if failure is not None:
            raise failure

    async def _rollback(self) -> None:
        if self._connection.in_transaction:
            await self._statement("ROLLBACK")

    async def close(self) -> None:
        await self._connection.close()

def sqlite_connect_timeout() -> float:
    raw = os.environ.get("FIT_AGENT_SQLITE_TIMEOUT_SECONDS")
    if raw is None:
        return 5.0
    value = float(raw)
    if value <= 0:
        raise ValueError("FIT_AGENT_SQLITE_TIMEOUT_SECONDS 必须为正数")
    return value

async def open_database(path: Path | None = None) -> Database:
    resolved = Path(path) if path is not None else default_database_path()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    connection = await aiosqlite.connect(resolved, isolation_level=None, timeout=sqlite_connect_timeout())
    connection.row_factory = sqlite3.Row
    try:
        await _enable_foreign_keys(connection)
        version = await _read_user_version(connection)
        if version == 0:
            if existing := await _application_tables(connection):
                raise RuntimeError(f"数据库 user_version 为 0 但已存在应用表：{existing}")
            await _migrate(connection, 1, SCHEMA_VERSION)
        elif 0 < version < SCHEMA_VERSION:
            await _migrate(connection, version + 1, SCHEMA_VERSION)
        elif version != SCHEMA_VERSION:
            raise RuntimeError(f"不支持的数据库 schema 版本：{version}")
        await _verify_schema(connection)
    except BaseException:
        await connection.close()
        raise
    return Database(connection)

async def _migrate(connection: aiosqlite.Connection, from_version: int, to_version: int) -> None:
    for target in range(from_version, to_version + 1):
        rebuild = target in _FOREIGN_KEY_REBUILDS
        if rebuild:
            await connection.execute("PRAGMA foreign_keys = OFF")
            await connection.execute("PRAGMA legacy_alter_table = ON")
        try:
            await apply_schema(connection, _MIGRATIONS[target].read_text(encoding="utf-8"), target)
        finally:
            if rebuild:
                await connection.execute("PRAGMA legacy_alter_table = OFF")
                await _enable_foreign_keys(connection)
        if rebuild and (violations := await _fetch(connection, "PRAGMA foreign_key_check")):
            raise RuntimeError(f"迁移后外键校验失败：{violations}")

async def apply_schema(connection: aiosqlite.Connection, script: str, version: int) -> None:
    try:
        await connection.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
    except BaseException:
        if connection.in_transaction:
            await connection.execute("ROLLBACK")
        raise

async def _fetch(connection: aiosqlite.Connection, sql: str, params: tuple = (), *, one: bool = False):
    cursor = await connection.execute(sql, params)
    try:
        return await (cursor.fetchone() if one else cursor.fetchall())
    finally:
        await cursor.close()

async def _enable_foreign_keys(connection: aiosqlite.Connection) -> None:
    await connection.execute("PRAGMA foreign_keys = ON")
    row = await _fetch(connection, "PRAGMA foreign_keys", one=True)
    if row is None or row[0] != 1:
        raise RuntimeError("无法开启外键约束 PRAGMA foreign_keys = ON")

async def _read_user_version(connection: aiosqlite.Connection) -> int:
    row = await _fetch(connection, "PRAGMA user_version", one=True)
    if row is None:
        raise RuntimeError("无法读取 PRAGMA user_version")
    return int(row[0])

async def _application_tables(connection: aiosqlite.Connection) -> list[str]:
    return [r[0] for r in await _fetch(connection, "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]

def _normalize_sql_rows(rows: list) -> list[tuple]:
    return [(r[0], r[1], r[2], None if r[3] is None else " ".join(r[3].split())) for r in rows]

async def _verify_schema(connection: aiosqlite.Connection) -> None:
    tables = await _application_tables(connection)
    if tables != sorted(_TABLE_COLUMNS):
        raise RuntimeError(f"版本 {SCHEMA_VERSION} 的表集合不兼容：{tables}")
    for table, columns in _TABLE_COLUMNS.items():
        table_meta = await _fetch(connection, "SELECT type, strict FROM pragma_table_list WHERE name = ?", (table,), one=True)
        if table in _FTS5_VIRTUAL_TABLES:
            sql_row = await _fetch(connection, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,), one=True)
            if table_meta is None or table_meta[0] != "virtual" or sql_row is None or not _is_fts5_virtual_sql(sql_row[0]):
                raise RuntimeError(f"表 {table} 不是预期的 FTS5 虚表")
        elif table in _FTS5_SHADOW_TABLES:
            if table_meta is None or table_meta[0] != "shadow":
                raise RuntimeError(f"表 {table} 不是预期的 FTS5 影子表")
        elif table_meta is None or table_meta[1] != 1:
            raise RuntimeError(f"表 {table} 不是 STRICT 表")
        info = await _fetch(connection, f"PRAGMA table_info({table})")
        if {r[1] for r in info} != columns:
            raise RuntimeError(f"表 {table} 的列不兼容")
        if {(table, r[1]) for r in info if not r[3]} != {c for c in _NULLABLE_COLUMNS if c[0] == table}:
            raise RuntimeError(f"表 {table} 的可空列不兼容")
        if _extract_foreign_keys(await _fetch(connection, f"PRAGMA foreign_key_list({table})")) != _FOREIGN_KEYS[table]:
            raise RuntimeError(f"表 {table} 的外键不兼容")
    for kind, expected, label in (("index", _INDEXES, "索引缺失"), ("trigger", _TRIGGERS, "触发器缺失")):
        actual = {r[0] for r in await _fetch(connection, "SELECT name FROM sqlite_master WHERE type = ? ORDER BY name", (kind,))}
        if not expected <= actual:
            raise RuntimeError(f"{label}：{sorted(expected - actual)}")
    ref = sqlite3.connect(":memory:", isolation_level=None)
    try:
        ref.execute("PRAGMA foreign_keys = OFF")
        ref.executescript(_MIGRATIONS[9].read_text(encoding="utf-8"))
        ref.execute("PRAGMA legacy_alter_table = ON")
        ref.executescript(_MIGRATIONS[18].read_text(encoding="utf-8"))
        ref.execute("PRAGMA legacy_alter_table = OFF")
        expected_att = ref.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    finally:
        ref.close()
    actual_att = await _fetch(
        connection,
        "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE tbl_name IN (?, ?, ?) ORDER BY type, name",
        ("session_attachments", "session_entry_attachments", "steering_input_attachments"),
    )
    if _normalize_sql_rows(actual_att) != _normalize_sql_rows(expected_att):
        raise RuntimeError("附件 schema 的完整约束不兼容")
