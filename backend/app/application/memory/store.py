from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any, Literal

import aiosqlite

from app.application.memory.tokenizer import (
    build_query_plan,
    normalize_text,
    pretokenize_for_index,
)
from app.domain.memory.models import (
    INDEX_MAX_BYTES,
    CitationInput,
    DreamOperation,
    DreamOpType,
    DreamRun,
    DreamRunStatus,
    DreamTier,
    IndexedRole,
    MemoryCitation,
    MemoryKind,
    MemoryLink,
    MemoryLinkInput,
    MemoryNote,
    MemorySearchHit,
    MemoryStatus,
    MemoryWikiDetail,
    MemoryWikiEntry,
    NotePriority,
    SessionEntryView,
    SessionSearchHit,
)
from app.infrastructure.persistence.sqlite.database import Database

_WIKI_COLS = (
    "id, topic_key, kind, title, summary, body, status, confidence, "
    "supersedes_id, merged_into_id, is_pinned, valid_from, valid_until, "
    "last_confirmed_at, created_by_run_id, created_at, updated_at"
)
_CITATION_COLS = "id, wiki_id, session_id, entry_id, quote, role, entry_created_at, support_kind, created_at"
_NOTE_COLS = "id, session_id, entry_id, hint, priority, processed_by_run_id, created_at"
_RUN_COLS = (
    "id, tier, trigger_reason, status, input_watermark, output_watermark, "
    "started_at, finished_at, error_summary, token_usage"
)
_OP_COLS = "id, run_id, op_type, target_wiki_id, reason, before_snapshot, after_snapshot, created_at"
_ACTIVE_ANCESTOR_SQL = """
WITH RECURSIVE ancestor(id, parent_id) AS (
    SELECT e.id, e.parent_id
    FROM sessions s
    JOIN session_entries e ON e.session_id = s.id AND e.id = s.active_leaf_id
    WHERE s.id = ?
    UNION ALL
    SELECT p.id, p.parent_id
    FROM session_entries p
    JOIN ancestor a ON p.id = a.parent_id
    WHERE p.session_id = ?
)
SELECT id FROM ancestor
"""


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _new_id() -> str:
    return str(uuid.uuid4())


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _row_to_wiki(row: sqlite3.Row) -> MemoryWikiEntry:
    d = dict(row)
    d.pop("bm25_score", None)
    d["is_pinned"] = bool(d["is_pinned"])
    d["confidence"] = float(d["confidence"])
    return MemoryWikiEntry.model_validate(d, strict=True)


def _row_to_citation(row: sqlite3.Row) -> MemoryCitation:
    return MemoryCitation.model_validate(dict(row), strict=True)


def _row_to_link(row: sqlite3.Row) -> MemoryLink:
    return MemoryLink.model_validate(dict(row), strict=True)


def _row_to_note(row: sqlite3.Row) -> MemoryNote:
    return MemoryNote.model_validate(dict(row), strict=True)


def _row_to_run(row: sqlite3.Row) -> DreamRun:
    d = dict(row)
    if d["token_usage"] is not None:
        d["token_usage"] = json.loads(d["token_usage"])
    return DreamRun.model_validate(d, strict=True)


def _row_to_op(row: sqlite3.Row) -> DreamOperation:
    d = dict(row)
    if d["before_snapshot"] is not None:
        d["before_snapshot"] = json.loads(d["before_snapshot"])
    if d["after_snapshot"] is not None:
        d["after_snapshot"] = json.loads(d["after_snapshot"])
    return DreamOperation.model_validate(d, strict=True)


def _extract_message_text(messages_json: str) -> tuple[IndexedRole, str] | None:
    try:
        items = json.loads(messages_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return None
    msg = items[0]
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return None
    content = msg.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = [
            block["text"]
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        text = "".join(parts)
    else:
        return None
    text = text.strip()
    if not text:
        return None
    return role, text


def _make_snippet(text: str, query_norm: str, segments: tuple[str, ...] = (), max_len: int = 240) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_len:
        return compact
    lower = compact.casefold()
    pos = lower.find(query_norm) if query_norm else -1
    if pos < 0:
        for seg in segments:
            pos = lower.find(seg)
            if pos >= 0:
                break
    if pos < 0:
        return compact[:max_len] + "…"
    half = max_len // 2
    start = max(0, pos - half)
    end = min(len(compact), start + max_len)
    start = max(0, end - max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(compact) else ""
    return f"{prefix}{compact[start:end]}{suffix}"


def _format_index_text(entries: list[MemoryWikiEntry]) -> str:
    if not entries:
        return ""
    lines = []
    for e in entries:
        pin = "[pinned] " if e.is_pinned else ""
        lines.append(f"- {pin}[{e.kind}] {e.topic_key}: {e.title} — {e.summary}")
    return "\n".join(lines)


class MemoryStore:
    """Async SQLite + FTS5 storage for session search, Memory Wiki, notes, and Dreaming."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def _all(self, conn: aiosqlite.Connection, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        cur = await conn.execute(sql, params)
        try:
            return await cur.fetchall()
        finally:
            await cur.close()

    async def _one(self, conn: aiosqlite.Connection, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        cur = await conn.execute(sql, params)
        try:
            return await cur.fetchone()
        finally:
            await cur.close()

    async def _active_branch_set(self, conn: aiosqlite.Connection, session_id: str) -> set[str]:
        rows = await self._all(conn, _ACTIVE_ANCESTOR_SQL, (session_id, session_id))
        return {r[0] for r in rows}

    async def _write_session_fts(
        self,
        conn: aiosqlite.Connection,
        rowid: int,
        content: str,
    ) -> None:
        await conn.execute("DELETE FROM sessions_fts_tok WHERE rowid = ?", (rowid,))
        await conn.execute("DELETE FROM sessions_fts_tri WHERE rowid = ?", (rowid,))
        await conn.execute(
            "INSERT INTO sessions_fts_tok (rowid, content) VALUES (?, ?)",
            (rowid, pretokenize_for_index(content, keep_long_chunks=False)),
        )
        await conn.execute(
            "INSERT INTO sessions_fts_tri (rowid, content) VALUES (?, ?)",
            (rowid, normalize_text(content)),
        )

    async def _write_wiki_fts(
        self,
        conn: aiosqlite.Connection,
        wiki_id: str,
        title: str,
        summary: str,
        body: str,
    ) -> None:
        row = await self._one(conn, "SELECT fts_rowid FROM wiki_fts_map WHERE wiki_id = ?", (wiki_id,))
        if row is None:
            cur = await conn.execute("INSERT INTO wiki_fts_map (wiki_id) VALUES (?)", (wiki_id,))
            rowid = cur.lastrowid
            await cur.close()
        else:
            rowid = int(row[0])
        await conn.execute("DELETE FROM wiki_fts_tok WHERE rowid = ?", (rowid,))
        await conn.execute("DELETE FROM wiki_fts_tri WHERE rowid = ?", (rowid,))
        await conn.execute(
            "INSERT INTO wiki_fts_tok (rowid, title, summary, body) VALUES (?, ?, ?, ?)",
            (
                rowid,
                pretokenize_for_index(title),
                pretokenize_for_index(summary),
                pretokenize_for_index(body, keep_long_chunks=False),
            ),
        )
        await conn.execute(
            "INSERT INTO wiki_fts_tri (rowid, title, summary, body) VALUES (?, ?, ?, ?)",
            (rowid, normalize_text(title), normalize_text(summary), normalize_text(body)),
        )

    async def _insert_citations(
        self,
        conn: aiosqlite.Connection,
        wiki_id: str,
        citations: list[CitationInput],
        now: int,
    ) -> int:
        inserted = 0
        for c in citations:
            cur = await conn.execute(
                f"INSERT OR IGNORE INTO memory_citations ({_CITATION_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_new_id(), wiki_id, c.session_id, c.entry_id, c.quote, c.role, c.entry_created_at, c.support_kind, now),
            )
            inserted += cur.rowcount or 0
            await cur.close()
        return inserted

    async def _insert_links(
        self,
        conn: aiosqlite.Connection,
        source_id: str,
        links: list[MemoryLinkInput],
    ) -> int:
        inserted = 0
        for link in links:
            cur = await conn.execute(
                "INSERT OR IGNORE INTO memory_links (source_id, target_id, relation) VALUES (?, ?, ?)",
                (source_id, link.target_id, link.relation),
            )
            inserted += cur.rowcount or 0
            await cur.close()
        return inserted

    async def _get_wiki_row(self, conn: aiosqlite.Connection, wiki_id: str) -> sqlite3.Row | None:
        return await self._one(conn, f"SELECT {_WIKI_COLS} FROM memory_wiki WHERE id = ?", (wiki_id,))

    # ── Session FTS Sync ──────────────────────────────────────────────

    async def index_session_entry(
        self,
        session_id: str,
        entry_id: str,
        role: str,
        content: str,
        entry_created_at: int,
        *,
        is_active_branch: bool = True,
    ) -> bool:
        if role not in ("user", "assistant"):
            return False
        cleaned = content.strip()
        if not cleaned:
            return False
        active_flag = int(is_active_branch)
        async with self._database.transaction_scope():
            conn = self._database.connection
            existing = await self._one(
                conn,
                "SELECT fts_rowid, content_raw, is_active_branch, role FROM sessions_fts_map WHERE session_id = ? AND entry_id = ?",
                (session_id, entry_id),
            )
            if existing is None:
                cur = await conn.execute(
                    """
                    INSERT INTO sessions_fts_map (
                        session_id, entry_id, role, is_active_branch, entry_created_at, content_raw
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (session_id, entry_id, role, active_flag, entry_created_at, cleaned),
                )
                rowid = int(cur.lastrowid)
                await cur.close()
                await self._write_session_fts(conn, rowid, cleaned)
            else:
                rowid = int(existing[0])
                await conn.execute(
                    """
                    UPDATE sessions_fts_map
                    SET role = ?, is_active_branch = ?, entry_created_at = ?, content_raw = ?
                    WHERE fts_rowid = ?
                    """,
                    (role, active_flag, entry_created_at, cleaned, rowid),
                )
                if existing[1] != cleaned:
                    await self._write_session_fts(conn, rowid, cleaned)
        return True

    async def sync_session_entries(self, session_id: str) -> int:
        async with self._database.transaction_scope():
            conn = self._database.connection
            active_ids = await self._active_branch_set(conn, session_id)
            entry_rows = await self._all(
                conn,
                """
                SELECT id, messages, created_at
                FROM session_entries
                WHERE session_id = ? AND type = 'message' AND model_omitted = 0
                ORDER BY created_at, id
                """,
                (session_id,),
            )
            desired: dict[str, tuple[IndexedRole, str, int, int]] = {}
            for r in entry_rows:
                extracted = _extract_message_text(r["messages"])
                if extracted is None:
                    continue
                role, text = extracted
                desired[r["id"]] = (role, text, int(r["created_at"]), int(r["id"] in active_ids))

            existing_rows = await self._all(
                conn,
                "SELECT fts_rowid, entry_id, is_active_branch, content_raw FROM sessions_fts_map WHERE session_id = ?",
                (session_id,),
            )
            existing = {r["entry_id"]: r for r in existing_rows}

            for entry_id, ex in existing.items():
                if entry_id not in desired:
                    rowid = int(ex["fts_rowid"])
                    await conn.execute("DELETE FROM sessions_fts_tok WHERE rowid = ?", (rowid,))
                    await conn.execute("DELETE FROM sessions_fts_tri WHERE rowid = ?", (rowid,))
                    await conn.execute("DELETE FROM sessions_fts_map WHERE fts_rowid = ?", (rowid,))

            for entry_id, (role, text, created_at, active_flag) in desired.items():
                ex = existing.get(entry_id)
                if ex is None:
                    cur = await conn.execute(
                        """
                        INSERT INTO sessions_fts_map (
                            session_id, entry_id, role, is_active_branch, entry_created_at, content_raw
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (session_id, entry_id, role, active_flag, created_at, text),
                    )
                    rowid = int(cur.lastrowid)
                    await cur.close()
                    await self._write_session_fts(conn, rowid, text)
                else:
                    rowid = int(ex["fts_rowid"])
                    if int(ex["is_active_branch"]) != active_flag or ex["content_raw"] != text:
                        await conn.execute(
                            "UPDATE sessions_fts_map SET is_active_branch = ?, content_raw = ?, role = ?, entry_created_at = ? WHERE fts_rowid = ?",
                            (active_flag, text, role, created_at, rowid),
                        )
                    if ex["content_raw"] != text:
                        await self._write_session_fts(conn, rowid, text)
            return len(desired)

    async def recompute_active_branch(self, session_id: str) -> int:
        async with self._database.transaction_scope():
            conn = self._database.connection
            active_ids = await self._active_branch_set(conn, session_id)
            rows = await self._all(
                conn,
                "SELECT fts_rowid, entry_id, is_active_branch FROM sessions_fts_map WHERE session_id = ?",
                (session_id,),
            )
            updated = 0
            for r in rows:
                target = int(r["entry_id"] in active_ids)
                if int(r["is_active_branch"]) != target:
                    await conn.execute(
                        "UPDATE sessions_fts_map SET is_active_branch = ? WHERE fts_rowid = ?",
                        (target, int(r["fts_rowid"])),
                    )
                    updated += 1
            return updated

    async def cleanup_session_fts(self, session_id: str) -> int:
        async with self._database.transaction_scope():
            conn = self._database.connection
            rows = await self._all(
                conn,
                "SELECT fts_rowid FROM sessions_fts_map WHERE session_id = ?",
                (session_id,),
            )
            if not rows:
                return 0
            rowids = [int(r[0]) for r in rows]
            marks = _marks(len(rowids))
            await conn.execute(f"DELETE FROM sessions_fts_tok WHERE rowid IN ({marks})", tuple(rowids))
            await conn.execute(f"DELETE FROM sessions_fts_tri WHERE rowid IN ({marks})", tuple(rowids))
            await conn.execute("DELETE FROM sessions_fts_map WHERE session_id = ?", (session_id,))
            return len(rowids)

    # ── Session Search & Read ─────────────────────────────────────────

    async def search_sessions(
        self,
        query: str,
        *,
        from_ts: int | None = None,
        to_ts: int | None = None,
        role: IndexedRole | None = None,
        session_id: str | None = None,
        include_inactive: bool = False,
        limit: int = 10,
    ) -> list[SessionSearchHit]:
        if limit <= 0:
            return []
        plan = build_query_plan(query)
        if not plan.segments:
            return []

        filters: list[str] = []
        filter_params: list[Any] = []
        if not include_inactive:
            filters.append("m.is_active_branch = 1")
        if from_ts is not None:
            filters.append("m.entry_created_at >= ?")
            filter_params.append(from_ts)
        if to_ts is not None:
            filters.append("m.entry_created_at <= ?")
            filter_params.append(to_ts)
        if role is not None:
            filters.append("m.role = ?")
            filter_params.append(role)
        if session_id is not None:
            filters.append("m.session_id = ?")
            filter_params.append(session_id)
        where_extra = (" AND " + " AND ".join(filters)) if filters else ""
        fetch_limit = max(limit * 3, 30)

        async def run(conn: aiosqlite.Connection) -> list[SessionSearchHit]:
            merged: dict[int, tuple[sqlite3.Row, float]] = {}

            def upsert(row: sqlite3.Row, score: float) -> None:
                rid = int(row["fts_rowid"])
                prev = merged.get(rid)
                if prev is None or score > prev[1]:
                    merged[rid] = (row, score)

            select_cols = (
                "m.fts_rowid, m.session_id, s.title AS session_title, m.entry_id, "
                "m.role, m.is_active_branch, m.entry_created_at, m.content_raw"
            )
            if plan.strict_tok_expr:
                sql = f"""
                    SELECT {select_cols}, bm25(sessions_fts_tok) AS bm25_score
                    FROM sessions_fts_tok
                    JOIN sessions_fts_map m ON m.fts_rowid = sessions_fts_tok.rowid
                    JOIN sessions s ON s.id = m.session_id
                    WHERE sessions_fts_tok MATCH ?{where_extra}
                    ORDER BY bm25_score ASC
                    LIMIT ?
                """
                for r in await self._all(conn, sql, (plan.strict_tok_expr, *filter_params, fetch_limit)):
                    upsert(r, 200.0 - float(r["bm25_score"]))

            if len(merged) < limit and plan.relaxed_tok_expr:
                sql = f"""
                    SELECT {select_cols}, bm25(sessions_fts_tok) AS bm25_score
                    FROM sessions_fts_tok
                    JOIN sessions_fts_map m ON m.fts_rowid = sessions_fts_tok.rowid
                    JOIN sessions s ON s.id = m.session_id
                    WHERE sessions_fts_tok MATCH ?{where_extra}
                    ORDER BY bm25_score ASC
                    LIMIT ?
                """
                for r in await self._all(conn, sql, (plan.relaxed_tok_expr, *filter_params, fetch_limit)):
                    upsert(r, 50.0 - float(r["bm25_score"]))

            if len(merged) < limit and plan.trigram_expr:
                sql = f"""
                    SELECT {select_cols}, bm25(sessions_fts_tri) AS bm25_score
                    FROM sessions_fts_tri
                    JOIN sessions_fts_map m ON m.fts_rowid = sessions_fts_tri.rowid
                    JOIN sessions s ON s.id = m.session_id
                    WHERE sessions_fts_tri MATCH ?{where_extra}
                    ORDER BY bm25_score ASC
                    LIMIT ?
                """
                for r in await self._all(conn, sql, (plan.trigram_expr, *filter_params, fetch_limit)):
                    upsert(r, 20.0 - float(r["bm25_score"]))

            if len(merged) < limit or len(plan.normalized) <= 2:
                like_pat = f"%{_escape_like(plan.normalized)}%"
                sql = f"""
                    SELECT {select_cols}
                    FROM sessions_fts_map m
                    JOIN sessions s ON s.id = m.session_id
                    WHERE LOWER(m.content_raw) LIKE ? ESCAPE '\\'{where_extra}
                    ORDER BY m.entry_created_at DESC
                    LIMIT ?
                """
                for r in await self._all(conn, sql, (like_pat, *filter_params, fetch_limit)):
                    upsert(r, 10.0)

            if not merged and plan.unigram_tok_expr:
                sql = f"""
                    SELECT {select_cols}, bm25(sessions_fts_tok) AS bm25_score
                    FROM sessions_fts_tok
                    JOIN sessions_fts_map m ON m.fts_rowid = sessions_fts_tok.rowid
                    JOIN sessions s ON s.id = m.session_id
                    WHERE sessions_fts_tok MATCH ?{where_extra}
                    ORDER BY bm25_score ASC
                    LIMIT ?
                """
                for r in await self._all(conn, sql, (plan.unigram_tok_expr, *filter_params, fetch_limit)):
                    upsert(r, max(0.01, -float(r["bm25_score"]) * 0.1))

            ranked = sorted(
                merged.values(),
                key=lambda item: (-item[1], -int(item[0]["entry_created_at"])),
            )[:limit]
            return [
                SessionSearchHit(
                    session_id=row["session_id"],
                    session_title=row["session_title"],
                    entry_id=row["entry_id"],
                    role=row["role"],
                    is_active_branch=bool(row["is_active_branch"]),
                    entry_created_at=int(row["entry_created_at"]),
                    score=round(score, 4),
                    snippet=_make_snippet(row["content_raw"], plan.normalized, plan.segments),
                )
                for row, score in ranked
            ]

        return await self._database.read(run)

    async def read_session_entries(
        self,
        session_id: str,
        *,
        entry_ids: list[str] | None = None,
        around_entry_id: str | None = None,
        window: int = 6,
        max_chars: int = 16000,
    ) -> list[SessionEntryView]:
        async def run(conn: aiosqlite.Connection) -> list[SessionEntryView]:
            active_ids = await self._active_branch_set(conn, session_id)
            rows = await self._all(
                conn,
                """
                SELECT id, parent_id, messages, created_at
                FROM session_entries
                WHERE session_id = ? AND type = 'message' AND model_omitted = 0
                ORDER BY created_at, id
                """,
                (session_id,),
            )
            views: list[SessionEntryView] = []
            by_id: dict[str, SessionEntryView] = {}
            for r in rows:
                extracted = _extract_message_text(r["messages"])
                if extracted is None:
                    continue
                role, text = extracted
                view = SessionEntryView(
                    session_id=session_id,
                    entry_id=r["id"],
                    parent_id=r["parent_id"],
                    role=role,
                    content=text,
                    created_at=int(r["created_at"]),
                    is_active_branch=r["id"] in active_ids,
                )
                views.append(view)
                by_id[view.entry_id] = view

            if entry_ids is not None:
                wanted = set(entry_ids)
                selected = [v for v in views if v.entry_id in wanted]
            elif around_entry_id is not None:
                pool = [v for v in views if v.is_active_branch] if around_entry_id in active_ids else views
                idx = next((i for i, v in enumerate(pool) if v.entry_id == around_entry_id), None)
                if idx is None:
                    selected = []
                else:
                    span = max(0, window)
                    selected = pool[max(0, idx - span) : idx + span + 1]
            else:
                selected = [v for v in views if v.is_active_branch]

            if max_chars <= 0:
                return []
            result: list[SessionEntryView] = []
            used = 0
            for v in selected:
                remaining = max_chars - used
                if remaining <= 0:
                    break
                if len(v.content) > remaining:
                    result.append(v.model_copy(update={"content": v.content[:remaining] + "…"}))
                    break
                result.append(v)
                used += len(v.content)
            return result

        return await self._database.read(run)

    async def get_active_branch_entries(
        self,
        session_id: str,
        *,
        after_entry_id: str | None = None,
    ) -> list[SessionEntryView]:
        async def run(conn: aiosqlite.Connection) -> list[SessionEntryView]:
            session_row = await self._one(conn, "SELECT active_leaf_id FROM sessions WHERE id = ?", (session_id,))
            if session_row is None or session_row[0] is None:
                return []
            rows = await self._all(
                conn,
                "SELECT id, parent_id, type, messages, created_at, model_omitted FROM session_entries WHERE session_id = ?",
                (session_id,),
            )
            by_id = {r["id"]: r for r in rows}
            chain: list[sqlite3.Row] = []
            cursor: str | None = session_row[0]
            while cursor is not None and cursor in by_id:
                row = by_id[cursor]
                chain.append(row)
                cursor = row["parent_id"]
            chain.reverse()

            start_idx = 0
            if after_entry_id is not None:
                for i, r in enumerate(chain):
                    if r["id"] == after_entry_id:
                        start_idx = i + 1
                        break

            result: list[SessionEntryView] = []
            for r in chain[start_idx:]:
                if r["type"] != "message" or r["model_omitted"]:
                    continue
                extracted = _extract_message_text(r["messages"])
                if extracted is None:
                    continue
                role, text = extracted
                result.append(
                    SessionEntryView(
                        session_id=session_id,
                        entry_id=r["id"],
                        parent_id=r["parent_id"],
                        role=role,
                        content=text,
                        created_at=int(r["created_at"]),
                        is_active_branch=True,
                    )
                )
            return result

        return await self._database.read(run)

    # ── Memory Wiki Operations ────────────────────────────────────────

    async def create_memory(
        self,
        *,
        topic_key: str,
        kind: MemoryKind,
        title: str,
        summary: str,
        body: str,
        confidence: float = 0.8,
        is_pinned: bool = False,
        valid_from: int | None = None,
        created_by_run_id: str | None = None,
        citations: list[CitationInput] | None = None,
        links: list[MemoryLinkInput] | None = None,
        memory_id: str | None = None,
    ) -> MemoryWikiEntry:
        now = _now_ms()
        wid = memory_id or _new_id()
        vf = now if valid_from is None else valid_from
        async with self._database.transaction_scope():
            conn = self._database.connection
            await conn.execute(
                f"INSERT INTO memory_wiki ({_WIKI_COLS}) VALUES ({_marks(17)})",
                (
                    wid,
                    topic_key.strip(),
                    kind,
                    title.strip(),
                    summary.strip(),
                    body,
                    "active",
                    confidence,
                    None,
                    None,
                    int(is_pinned),
                    vf,
                    None,
                    now,
                    created_by_run_id,
                    now,
                    now,
                ),
            )
            await self._write_wiki_fts(conn, wid, title.strip(), summary.strip(), body)
            if citations:
                await self._insert_citations(conn, wid, citations, now)
            if links:
                await self._insert_links(conn, wid, links)
            row = await self._get_wiki_row(conn, wid)
            assert row is not None
            return _row_to_wiki(row)

    async def supersede_memory(
        self,
        old_id: str,
        *,
        title: str,
        summary: str,
        body: str,
        kind: MemoryKind | None = None,
        confidence: float = 0.8,
        is_pinned: bool | None = None,
        valid_from: int | None = None,
        created_by_run_id: str | None = None,
        citations: list[CitationInput] | None = None,
        links: list[MemoryLinkInput] | None = None,
        new_id: str | None = None,
    ) -> MemoryWikiEntry:
        now = _now_ms()
        nid = new_id or _new_id()
        if nid == old_id:
            raise ValueError("supersede must create a new memory id")
        vf = now if valid_from is None else valid_from
        async with self._database.transaction_scope():
            conn = self._database.connection
            old_row = await self._get_wiki_row(conn, old_id)
            if old_row is None:
                raise ValueError(f"memory_wiki not found: {old_id}")
            old = _row_to_wiki(old_row)
            if old.status not in ("active", "stale"):
                raise ValueError(f"cannot supersede memory in status '{old.status}': {old_id}")

            valid_until = max(old.valid_from, vf)
            await conn.execute(
                "UPDATE memory_wiki SET status = 'superseded', valid_until = ?, updated_at = ? WHERE id = ?",
                (valid_until, now, old_id),
            )
            target_kind = old.kind if kind is None else kind
            target_pinned = old.is_pinned if is_pinned is None else is_pinned
            await conn.execute(
                f"INSERT INTO memory_wiki ({_WIKI_COLS}) VALUES ({_marks(17)})",
                (
                    nid,
                    old.topic_key,
                    target_kind,
                    title.strip(),
                    summary.strip(),
                    body,
                    "active",
                    confidence,
                    old_id,
                    None,
                    int(target_pinned),
                    vf,
                    None,
                    now,
                    created_by_run_id,
                    now,
                    now,
                ),
            )
            await self._write_wiki_fts(conn, nid, title.strip(), summary.strip(), body)
            if citations:
                await self._insert_citations(conn, nid, citations, now)
            if links:
                await self._insert_links(conn, nid, links)
            await conn.execute("UPDATE memory_index SET wiki_id = ? WHERE wiki_id = ?", (nid, old_id))
            row = await self._get_wiki_row(conn, nid)
            assert row is not None
            return _row_to_wiki(row)

    async def update_status(
        self,
        wiki_id: str,
        new_status: Literal["stale", "archived"],
        *,
        merged_into_id: str | None = None,
        valid_until: int | None = None,
    ) -> MemoryWikiEntry:
        now = _now_ms()
        async with self._database.transaction_scope():
            conn = self._database.connection
            existing = await self._get_wiki_row(conn, wiki_id)
            if existing is None:
                raise ValueError(f"memory_wiki not found: {wiki_id}")
            current_valid_from = int(existing["valid_from"])
            final_valid_until = existing["valid_until"]
            if valid_until is not None:
                final_valid_until = max(current_valid_from, valid_until)
            elif new_status == "archived" and final_valid_until is None:
                final_valid_until = max(current_valid_from, now)
            await conn.execute(
                "UPDATE memory_wiki SET status = ?, merged_into_id = COALESCE(?, merged_into_id), valid_until = ?, updated_at = ? WHERE id = ?",
                (new_status, merged_into_id, final_valid_until, now, wiki_id),
            )
            if new_status == "archived":
                await conn.execute("DELETE FROM memory_index WHERE wiki_id = ?", (wiki_id,))
            row = await self._get_wiki_row(conn, wiki_id)
            assert row is not None
            return _row_to_wiki(row)

    async def delete_memory(
        self,
        wiki_id: str,
        *,
        run_id: str | None = None,
        reason: str = "deleted",
    ) -> bool:
        now = _now_ms()
        async with self._database.transaction_scope():
            conn = self._database.connection
            row = await self._get_wiki_row(conn, wiki_id)
            if row is None:
                return False
            snapshot = _row_to_wiki(row).model_dump()
            fts_row = await self._one(conn, "SELECT fts_rowid FROM wiki_fts_map WHERE wiki_id = ?", (wiki_id,))
            if fts_row is not None:
                rid = int(fts_row[0])
                await conn.execute("DELETE FROM wiki_fts_tok WHERE rowid = ?", (rid,))
                await conn.execute("DELETE FROM wiki_fts_tri WHERE rowid = ?", (rid,))
            await conn.execute("DELETE FROM memory_wiki WHERE id = ?", (wiki_id,))
            if run_id is not None:
                await conn.execute(
                    f"INSERT INTO dream_operations ({_OP_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (_new_id(), run_id, "delete", wiki_id, reason, _dump(snapshot), None, now),
                )
            return True

    async def confirm_memory(
        self,
        wiki_id: str,
        *,
        confirmed_at: int | None = None,
        confidence: float | None = None,
    ) -> MemoryWikiEntry:
        now = _now_ms()
        ts = now if confirmed_at is None else confirmed_at
        async with self._database.transaction_scope():
            conn = self._database.connection
            if await self._get_wiki_row(conn, wiki_id) is None:
                raise ValueError(f"memory_wiki not found: {wiki_id}")
            if confidence is None:
                await conn.execute(
                    "UPDATE memory_wiki SET last_confirmed_at = ?, updated_at = ? WHERE id = ?",
                    (ts, now, wiki_id),
                )
            else:
                await conn.execute(
                    "UPDATE memory_wiki SET last_confirmed_at = ?, confidence = ?, updated_at = ? WHERE id = ?",
                    (ts, confidence, now, wiki_id),
                )
            row = await self._get_wiki_row(conn, wiki_id)
            assert row is not None
            return _row_to_wiki(row)

    async def set_pinned(self, wiki_id: str, is_pinned: bool) -> MemoryWikiEntry:
        now = _now_ms()
        async with self._database.transaction_scope():
            conn = self._database.connection
            if await self._get_wiki_row(conn, wiki_id) is None:
                raise ValueError(f"memory_wiki not found: {wiki_id}")
            await conn.execute(
                "UPDATE memory_wiki SET is_pinned = ?, updated_at = ? WHERE id = ?",
                (int(is_pinned), now, wiki_id),
            )
            row = await self._get_wiki_row(conn, wiki_id)
            assert row is not None
            return _row_to_wiki(row)

    async def add_citations(self, wiki_id: str, citations: list[CitationInput]) -> int:
        if not citations:
            return 0
        now = _now_ms()
        async with self._database.transaction_scope():
            return await self._insert_citations(self._database.connection, wiki_id, citations, now)

    async def add_links(self, wiki_id: str, links: list[MemoryLinkInput]) -> int:
        if not links:
            return 0
        async with self._database.transaction_scope():
            return await self._insert_links(self._database.connection, wiki_id, links)

    async def search_memory(
        self,
        query: str,
        *,
        kinds: list[MemoryKind] | None = None,
        statuses: list[MemoryStatus] | None = None,
        include_history: bool = False,
        limit: int = 10,
    ) -> list[MemorySearchHit]:
        if limit <= 0:
            return []
        plan = build_query_plan(query)
        if not plan.segments:
            return []

        filters: list[str] = []
        params: list[Any] = []
        if statuses is not None:
            if not statuses:
                return []
            filters.append(f"w.status IN ({_marks(len(statuses))})")
            params.extend(statuses)
        elif not include_history:
            filters.append("w.status IN ('active', 'stale')")
        if kinds is not None:
            if not kinds:
                return []
            filters.append(f"w.kind IN ({_marks(len(kinds))})")
            params.extend(kinds)
        where_extra = (" AND " + " AND ".join(filters)) if filters else ""
        fetch_limit = max(limit * 3, 30)
        wiki_select = ", ".join(f"w.{c.strip()}" for c in _WIKI_COLS.split(","))

        async def run(conn: aiosqlite.Connection) -> list[MemorySearchHit]:
            merged: dict[str, tuple[sqlite3.Row, float]] = {}

            def upsert(row: sqlite3.Row, score: float) -> None:
                wid = row["id"]
                prev = merged.get(wid)
                if prev is None or score > prev[1]:
                    merged[wid] = (row, score)

            if plan.strict_tok_expr:
                sql = f"""
                    SELECT {wiki_select}, bm25(wiki_fts_tok, 5.0, 3.0, 1.0) AS bm25_score
                    FROM wiki_fts_tok
                    JOIN wiki_fts_map m ON m.fts_rowid = wiki_fts_tok.rowid
                    JOIN memory_wiki w ON w.id = m.wiki_id
                    WHERE wiki_fts_tok MATCH ?{where_extra}
                    ORDER BY bm25_score ASC
                    LIMIT ?
                """
                for r in await self._all(conn, sql, (plan.strict_tok_expr, *params, fetch_limit)):
                    upsert(r, 200.0 - float(r["bm25_score"]))

            if len(merged) < limit and plan.relaxed_tok_expr:
                sql = f"""
                    SELECT {wiki_select}, bm25(wiki_fts_tok, 5.0, 3.0, 1.0) AS bm25_score
                    FROM wiki_fts_tok
                    JOIN wiki_fts_map m ON m.fts_rowid = wiki_fts_tok.rowid
                    JOIN memory_wiki w ON w.id = m.wiki_id
                    WHERE wiki_fts_tok MATCH ?{where_extra}
                    ORDER BY bm25_score ASC
                    LIMIT ?
                """
                for r in await self._all(conn, sql, (plan.relaxed_tok_expr, *params, fetch_limit)):
                    upsert(r, 50.0 - float(r["bm25_score"]))

            if len(merged) < limit and plan.trigram_expr:
                sql = f"""
                    SELECT {wiki_select}, bm25(wiki_fts_tri, 5.0, 3.0, 1.0) AS bm25_score
                    FROM wiki_fts_tri
                    JOIN wiki_fts_map m ON m.fts_rowid = wiki_fts_tri.rowid
                    JOIN memory_wiki w ON w.id = m.wiki_id
                    WHERE wiki_fts_tri MATCH ?{where_extra}
                    ORDER BY bm25_score ASC
                    LIMIT ?
                """
                for r in await self._all(conn, sql, (plan.trigram_expr, *params, fetch_limit)):
                    upsert(r, 20.0 - float(r["bm25_score"]))

            if len(merged) < limit or len(plan.normalized) <= 2:
                like_pat = f"%{_escape_like(plan.normalized)}%"
                sql = f"""
                    SELECT {wiki_select}
                    FROM memory_wiki w
                    WHERE (LOWER(w.title) LIKE ? ESCAPE '\\'
                           OR LOWER(w.summary) LIKE ? ESCAPE '\\'
                           OR LOWER(w.body) LIKE ? ESCAPE '\\'
                           OR LOWER(w.topic_key) LIKE ? ESCAPE '\\'){where_extra}
                    ORDER BY w.is_pinned DESC, w.updated_at DESC
                    LIMIT ?
                """
                for r in await self._all(conn, sql, (like_pat, like_pat, like_pat, like_pat, *params, fetch_limit)):
                    upsert(r, 10.0)

            if not merged and plan.unigram_tok_expr:
                sql = f"""
                    SELECT {wiki_select}, bm25(wiki_fts_tok, 5.0, 3.0, 1.0) AS bm25_score
                    FROM wiki_fts_tok
                    JOIN wiki_fts_map m ON m.fts_rowid = wiki_fts_tok.rowid
                    JOIN memory_wiki w ON w.id = m.wiki_id
                    WHERE wiki_fts_tok MATCH ?{where_extra}
                    ORDER BY bm25_score ASC
                    LIMIT ?
                """
                for r in await self._all(conn, sql, (plan.unigram_tok_expr, *params, fetch_limit)):
                    upsert(r, max(0.01, -float(r["bm25_score"]) * 0.1))

            scored: list[tuple[MemoryWikiEntry, float]] = []
            for row, base_score in merged.values():
                entry = _row_to_wiki(row)
                boost = 0.0
                if entry.is_pinned:
                    boost += 2.0
                if plan.normalized == normalize_text(entry.topic_key) or plan.normalized == normalize_text(entry.title):
                    boost += 50.0
                if entry.status == "active":
                    boost += 1.0
                scored.append((entry, round(base_score + boost, 4)))

            scored.sort(key=lambda item: (-item[1], -item[0].updated_at))
            return [
                MemorySearchHit(
                    entry=entry,
                    score=score,
                    snippet=_make_snippet(f"{entry.summary}\n{entry.body}", plan.normalized, plan.segments),
                )
                for entry, score in scored[:limit]
            ]

        return await self._database.read(run)

    async def read_memory(
        self,
        wiki_id: str | None = None,
        *,
        topic_key: str | None = None,
        include_history: bool = False,
    ) -> MemoryWikiDetail | None:
        if wiki_id is None and topic_key is None:
            raise ValueError("either wiki_id or topic_key is required")

        async def run(conn: aiosqlite.Connection) -> MemoryWikiDetail | None:
            if wiki_id is not None:
                row = await self._get_wiki_row(conn, wiki_id)
            else:
                row = await self._one(
                    conn,
                    f"""
                    SELECT {_WIKI_COLS} FROM memory_wiki
                    WHERE topic_key = ?
                    ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'stale' THEN 1 ELSE 2 END,
                             created_at DESC
                    LIMIT 1
                    """,
                    (topic_key,),
                )
            if row is None:
                return None
            entry = _row_to_wiki(row)
            c_rows = await self._all(
                conn,
                f"SELECT {_CITATION_COLS} FROM memory_citations WHERE wiki_id = ? ORDER BY entry_created_at, id",
                (entry.id,),
            )
            l_rows = await self._all(
                conn,
                "SELECT source_id, target_id, relation FROM memory_links WHERE source_id = ? OR target_id = ?",
                (entry.id, entry.id),
            )
            history: list[MemoryWikiEntry] = []
            if include_history:
                h_rows = await self._all(
                    conn,
                    f"SELECT {_WIKI_COLS} FROM memory_wiki WHERE topic_key = ? ORDER BY created_at DESC, rowid DESC",
                    (entry.topic_key,),
                )
                history = [_row_to_wiki(r) for r in h_rows]
            return MemoryWikiDetail(
                entry=entry,
                citations=[_row_to_citation(r) for r in c_rows],
                links=[_row_to_link(r) for r in l_rows],
                history=history,
            )

        return await self._database.read(run)

    async def list_topics(
        self,
        *,
        status: MemoryStatus | None = None,
        kind: MemoryKind | None = None,
        limit: int = 200,
    ) -> list[MemoryWikiEntry]:
        filters: list[str] = []
        params: list[Any] = []
        if status is not None:
            filters.append("status = ?")
            params.append(status)
        if kind is not None:
            filters.append("kind = ?")
            params.append(kind)
        where_sql = (" WHERE " + " AND ".join(filters)) if filters else ""

        async def run(conn: aiosqlite.Connection) -> list[MemoryWikiEntry]:
            rows = await self._all(
                conn,
                f"SELECT {_WIKI_COLS} FROM memory_wiki{where_sql} ORDER BY is_pinned DESC, updated_at DESC LIMIT ?",
                (*params, limit),
            )
            return [_row_to_wiki(r) for r in rows]

        return await self._database.read(run)

    async def get_preview_memories(self, limit: int = 8) -> list[MemoryWikiEntry]:
        if limit <= 0:
            return []

        async def run(conn: aiosqlite.Connection) -> list[MemoryWikiEntry]:
            rows = await self._all(
                conn,
                f"""
                SELECT {_WIKI_COLS} FROM memory_wiki
                WHERE status = 'active'
                ORDER BY is_pinned DESC, updated_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [_row_to_wiki(r) for r in rows]

        return await self._database.read(run)

    async def set_index(self, wiki_ids: list[str]) -> list[MemoryWikiEntry]:
        deduped = list(dict.fromkeys(wiki_ids))
        async with self._database.transaction_scope():
            conn = self._database.connection
            entries: list[MemoryWikiEntry] = []
            if deduped:
                rows = await self._all(
                    conn,
                    f"SELECT {_WIKI_COLS} FROM memory_wiki WHERE id IN ({_marks(len(deduped))})",
                    tuple(deduped),
                )
                by_id = {r["id"]: _row_to_wiki(r) for r in rows}
                for wid in deduped:
                    entry = by_id.get(wid)
                    if entry is None:
                        raise ValueError(f"memory_wiki not found for index: {wid}")
                    if entry.status != "active":
                        raise ValueError(f"only active memories can be indexed: {wid} ({entry.status})")
                    entries.append(entry)
                rendered = _format_index_text(entries)
                if len(rendered.encode("utf-8")) > INDEX_MAX_BYTES:
                    raise ValueError(f"memory_index exceeds {INDEX_MAX_BYTES} UTF-8 bytes")
            await conn.execute("DELETE FROM memory_index")
            for pos, entry in enumerate(entries):
                await conn.execute(
                    "INSERT INTO memory_index (position, wiki_id) VALUES (?, ?)",
                    (pos, entry.id),
                )
            return entries

    async def get_index_prompt_text(self) -> str:
        async def run(conn: aiosqlite.Connection) -> str:
            wiki_select = ", ".join(f"w.{c.strip()}" for c in _WIKI_COLS.split(","))
            rows = await self._all(
                conn,
                f"""
                SELECT {wiki_select}
                FROM memory_index idx
                JOIN memory_wiki w ON w.id = idx.wiki_id
                WHERE w.status = 'active'
                ORDER BY idx.position ASC
                """,
            )
            entries = [_row_to_wiki(r) for r in rows]
            text = _format_index_text(entries)
            if len(text.encode("utf-8")) <= INDEX_MAX_BYTES:
                return text
            return text.encode("utf-8")[:INDEX_MAX_BYTES].decode("utf-8", errors="ignore")

        return await self._database.read(run)

    # ── Notes & Dreaming State ────────────────────────────────────────

    async def create_note(
        self,
        session_id: str,
        entry_id: str,
        hint: str,
        *,
        priority: NotePriority = "normal",
    ) -> MemoryNote:
        now = _now_ms()
        nid = _new_id()
        cleaned = hint.strip()
        async with self._database.transaction_scope():
            conn = self._database.connection
            await conn.execute(
                f"INSERT INTO memory_notes ({_NOTE_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (nid, session_id, entry_id, cleaned, priority, None, now),
            )
            row = await self._one(conn, f"SELECT {_NOTE_COLS} FROM memory_notes WHERE id = ?", (nid,))
            assert row is not None
            return _row_to_note(row)

    async def list_notes(self, *, unprocessed_only: bool = True, limit: int = 100) -> list[MemoryNote]:
        where_sql = " WHERE processed_by_run_id IS NULL" if unprocessed_only else ""

        async def run(conn: aiosqlite.Connection) -> list[MemoryNote]:
            rows = await self._all(
                conn,
                f"""
                SELECT {_NOTE_COLS} FROM memory_notes{where_sql}
                ORDER BY CASE priority WHEN 'high' THEN 0 ELSE 1 END, created_at ASC
                LIMIT ?
                """,
                (limit,),
            )
            return [_row_to_note(r) for r in rows]

        return await self._database.read(run)

    async def mark_notes_processed(self, note_ids: list[str], run_id: str) -> int:
        if not note_ids:
            return 0
        async with self._database.transaction_scope():
            conn = self._database.connection
            cur = await conn.execute(
                f"UPDATE memory_notes SET processed_by_run_id = ? WHERE id IN ({_marks(len(note_ids))})",
                (run_id, *note_ids),
            )
            count = cur.rowcount or 0
            await cur.close()
            return count

    async def start_dream_run(
        self,
        tier: DreamTier,
        trigger_reason: str,
        *,
        input_watermark: str | None = None,
        status: DreamRunStatus = "running",
    ) -> DreamRun:
        now = _now_ms()
        rid = _new_id()
        async with self._database.transaction_scope():
            conn = self._database.connection
            await conn.execute(
                f"INSERT INTO dream_runs ({_RUN_COLS}) VALUES ({_marks(10)})",
                (rid, tier, trigger_reason, status, input_watermark, None, now, None, None, None),
            )
            row = await self._one(conn, f"SELECT {_RUN_COLS} FROM dream_runs WHERE id = ?", (rid,))
            assert row is not None
            return _row_to_run(row)

    async def finish_dream_run(
        self,
        run_id: str,
        status: Literal["completed", "failed", "cancelled"],
        *,
        output_watermark: str | None = None,
        error_summary: str | None = None,
        token_usage: dict[str, Any] | None = None,
    ) -> DreamRun:
        now = _now_ms()
        async with self._database.transaction_scope():
            conn = self._database.connection
            await conn.execute(
                """
                UPDATE dream_runs
                SET status = ?, output_watermark = ?, finished_at = ?, error_summary = ?, token_usage = ?
                WHERE id = ?
                """,
                (
                    status,
                    output_watermark,
                    now,
                    error_summary,
                    None if token_usage is None else _dump(token_usage),
                    run_id,
                ),
            )
            row = await self._one(conn, f"SELECT {_RUN_COLS} FROM dream_runs WHERE id = ?", (run_id,))
            if row is None:
                raise ValueError(f"dream_run not found: {run_id}")
            return _row_to_run(row)

    async def log_dream_operation(
        self,
        run_id: str,
        op_type: DreamOpType,
        reason: str,
        *,
        target_wiki_id: str | None = None,
        before_snapshot: dict[str, Any] | None = None,
        after_snapshot: dict[str, Any] | None = None,
    ) -> DreamOperation:
        now = _now_ms()
        oid = _new_id()
        async with self._database.transaction_scope():
            conn = self._database.connection
            await conn.execute(
                f"INSERT INTO dream_operations ({_OP_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    oid,
                    run_id,
                    op_type,
                    target_wiki_id,
                    reason,
                    None if before_snapshot is None else _dump(before_snapshot),
                    None if after_snapshot is None else _dump(after_snapshot),
                    now,
                ),
            )
            row = await self._one(conn, f"SELECT {_OP_COLS} FROM dream_operations WHERE id = ?", (oid,))
            assert row is not None
            return _row_to_op(row)

    async def list_dream_runs(self, *, limit: int = 20, tier: DreamTier | None = None) -> list[DreamRun]:
        where_sql = " WHERE tier = ?" if tier is not None else ""
        params: tuple = (tier, limit) if tier is not None else (limit,)

        async def run(conn: aiosqlite.Connection) -> list[DreamRun]:
            rows = await self._all(
                conn,
                f"SELECT {_RUN_COLS} FROM dream_runs{where_sql} ORDER BY started_at DESC LIMIT ?",
                params,
            )
            return [_row_to_run(r) for r in rows]

        return await self._database.read(run)

    async def list_dream_operations(self, run_id: str) -> list[DreamOperation]:
        async def run(conn: aiosqlite.Connection) -> list[DreamOperation]:
            rows = await self._all(
                conn,
                f"SELECT {_OP_COLS} FROM dream_operations WHERE run_id = ? ORDER BY created_at ASC, id ASC",
                (run_id,),
            )
            return [_row_to_op(r) for r in rows]

        return await self._database.read(run)

    async def get_watermark(self, scope_key: str) -> str | None:
        async def run(conn: aiosqlite.Connection) -> str | None:
            row = await self._one(
                conn,
                "SELECT cursor_value FROM memory_watermarks WHERE scope_key = ?",
                (scope_key,),
            )
            return None if row is None else str(row[0])

        return await self._database.read(run)

    async def set_watermark(self, scope_key: str, cursor_value: str) -> None:
        now = _now_ms()
        async with self._database.transaction_scope():
            await self._database.connection.execute(
                """
                INSERT INTO memory_watermarks (scope_key, cursor_value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT (scope_key) DO UPDATE
                SET cursor_value = excluded.cursor_value, updated_at = excluded.updated_at
                """,
                (scope_key, cursor_value, now),
            )

    async def recover_interrupted_dreams(self) -> int:
        now = _now_ms()
        async with self._database.transaction_scope():
            cur = await self._database.connection.execute(
                """
                UPDATE dream_runs
                SET status = 'failed', finished_at = ?, error_summary = ?
                WHERE status IN ('pending', 'running')
                """,
                (now, "interrupted on restart"),
            )
            count = cur.rowcount or 0
            await cur.close()
            return count

    async def count_active_memories(self) -> int:
        async def run(conn: aiosqlite.Connection) -> int:
            row = await self._one(conn, "SELECT COUNT(*) FROM memory_wiki WHERE status = 'active'")
            return int(row[0]) if row is not None else 0

        return await self._database.read(run)

    async def last_completed_dream_at(self, *, tier: DreamTier | None = None) -> int | None:
        where = "WHERE status = 'completed'" + (" AND tier = ?" if tier is not None else "")
        params: tuple = (tier,) if tier is not None else ()

        async def run(conn: aiosqlite.Connection) -> int | None:
            row = await self._one(conn, f"SELECT MAX(finished_at) FROM dream_runs {where}", params)
            return None if row is None or row[0] is None else int(row[0])

        return await self._database.read(run)

    async def count_light_dreams_since(self, since_ms: int) -> int:
        async def run(conn: aiosqlite.Connection) -> int:
            row = await self._one(
                conn,
                "SELECT COUNT(*) FROM dream_runs WHERE tier = 'light' AND status = 'completed' AND finished_at > ?",
                (since_ms,),
            )
            return int(row[0]) if row is not None else 0

        return await self._database.read(run)

    async def count_mutations_since(self, since_ms: int) -> int:
        async def run(conn: aiosqlite.Connection) -> int:
            row = await self._one(
                conn,
                """
                SELECT COUNT(*) FROM dream_operations
                WHERE op_type IN ('create', 'supersede', 'mark_stale', 'archive', 'delete', 'merge')
                  AND created_at > ?
                """,
                (since_ms,),
            )
            return int(row[0]) if row is not None else 0

        return await self._database.read(run)

    async def list_session_ids_with_pending_notes(self, *, high_priority_only: bool = False) -> list[str]:
        extra = " AND priority = 'high'" if high_priority_only else ""

        async def run(conn: aiosqlite.Connection) -> list[str]:
            rows = await self._all(
                conn,
                f"SELECT DISTINCT session_id FROM memory_notes WHERE processed_by_run_id IS NULL{extra}",
            )
            return [str(r[0]) for r in rows]

        return await self._database.read(run)
