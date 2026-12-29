import json
import random
import sqlite3
import time
from pathlib import Path

import aiosqlite
import pytest

from app.ai.messages import AssistantMessage, TextContent, Usage, UsageCost, UserMessage
from app.application.memory.store import MemoryStore
from app.application.session.service import SessionService
from app.domain.memory.models import (
    INDEX_MAX_BYTES,
    CitationInput,
    MemoryLinkInput,
)
from app.domain.session.models import Session, SessionMessageEntry
from app.infrastructure.persistence.sqlite.database import (
    _MIGRATIONS,
    SCHEMA_VERSION,
    _verify_schema,
    apply_schema,
    open_database,
)
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository

_EXPECTED_MEMORY_STRICT_TABLES = {
    "dream_runs",
    "memory_wiki",
    "memory_citations",
    "memory_links",
    "memory_notes",
    "dream_operations",
    "memory_watermarks",
    "memory_index",
    "sessions_fts_map",
    "wiki_fts_map",
}

_EXPECTED_FTS5_TABLES = {
    "sessions_fts_tok",
    "sessions_fts_tri",
    "wiki_fts_tok",
    "wiki_fts_tri",
}


async def _make_store(tmp_path: Path) -> tuple[MemoryStore, SessionService, object]:
    db = await open_database(tmp_path / "fit-agent.db")
    store = MemoryStore(db)
    svc = SessionService(SqliteSessionRepository(db), memory=store)
    return store, svc, db


async def _seed_session_with_entries(
    db,
    store: MemoryStore,
    session_id: str,
    title: str,
    messages: list[tuple[str, str, str, str | None, int]],
    active_leaf_id: str | None,
    *,
    sync_fts: bool = True,
) -> None:
    """messages: list of (entry_id, role, text, parent_id, created_at)."""
    created_at = messages[0][4] if messages else 1000
    updated_at = messages[-1][4] if messages else 1000
    async with db.transaction_scope():
        conn = db.connection
        await conn.execute(
            "INSERT INTO sessions (id, title, active_leaf_id, created_at, updated_at) VALUES (?, ?, NULL, ?, ?)",
            (session_id, title, created_at, updated_at),
        )
        for entry_id, role, text, parent_id, ts in messages:
            payload = json.dumps([{"role": role, "content": text, "timestamp": ts}], ensure_ascii=False)
            await conn.execute(
                """
                INSERT INTO session_entries (session_id, id, parent_id, run_id, type, messages, created_at, model_omitted)
                VALUES (?, ?, ?, NULL, 'message', ?, ?, 0)
                """,
                (session_id, entry_id, parent_id, payload, ts),
            )
        if active_leaf_id is not None:
            await conn.execute(
                "UPDATE sessions SET active_leaf_id = ? WHERE id = ?",
                (active_leaf_id, session_id),
            )
    if sync_fts:
        await store.sync_session_entries(session_id)


def _cit(session_id: str, entry_id: str, quote: str, role: str = "user", ts: int = 1000) -> CitationInput:
    return CitationInput(
        session_id=session_id,
        entry_id=entry_id,
        quote=quote,
        role=role,
        entry_created_at=ts,
    )


async def test_schema_v17_fresh_and_v16_migration(tmp_path: Path):
    fresh_path = tmp_path / "fresh.db"
    fresh_db = await open_database(fresh_path)
    try:
        conn = fresh_db.connection
        cur = await conn.execute("PRAGMA user_version")
        assert (await cur.fetchone())[0] == SCHEMA_VERSION == 17
        await cur.close()

        cur = await conn.execute("SELECT name, type, strict FROM pragma_table_list")
        meta = {r[0]: (r[1], r[2]) for r in await cur.fetchall()}
        await cur.close()
        for t in _EXPECTED_MEMORY_STRICT_TABLES:
            assert meta[t] == ("table", 1), f"{t} should be STRICT"
        for t in _EXPECTED_FTS5_TABLES:
            assert meta[t][0] == "virtual", f"{t} should be virtual FTS5"
            for suffix in ("_data", "_idx", "_content", "_docsize", "_config"):
                assert meta[f"{t}{suffix}"][0] == "shadow"
        await _verify_schema(conn)
    finally:
        await fresh_db.close()

    # Incremental migration from v16 -> v17
    v16_path = tmp_path / "v16.db"
    raw = await aiosqlite.connect(v16_path, isolation_level=None)
    try:
        await raw.execute("PRAGMA foreign_keys = ON")
        for version in range(1, 17):
            rebuild = version in {10, 11, 14}
            if rebuild:
                await raw.execute("PRAGMA foreign_keys = OFF")
                await raw.execute("PRAGMA legacy_alter_table = ON")
            try:
                await apply_schema(raw, _MIGRATIONS[version].read_text(encoding="utf-8"), version)
            finally:
                if rebuild:
                    await raw.execute("PRAGMA legacy_alter_table = OFF")
                    await raw.execute("PRAGMA foreign_keys = ON")
        cur = await raw.execute("PRAGMA user_version")
        assert (await cur.fetchone())[0] == 16
        await cur.close()
    finally:
        await raw.close()

    migrated = await open_database(v16_path)
    try:
        cur = await migrated.connection.execute("PRAGMA user_version")
        assert (await cur.fetchone())[0] == 17
        await cur.close()
        await _verify_schema(migrated.connection)
    finally:
        await migrated.close()


async def test_verify_schema_rejects_non_strict_normal_table(tmp_path: Path):
    db_path = tmp_path / "bad.db"
    db = await open_database(db_path)
    try:
        await db.connection.execute("DROP TABLE memory_watermarks")
        await db.connection.execute(
            "CREATE TABLE memory_watermarks (scope_key TEXT NOT NULL PRIMARY KEY, cursor_value TEXT NOT NULL, updated_at INTEGER NOT NULL)"
        )
        with pytest.raises(RuntimeError, match="STRICT"):
            await _verify_schema(db.connection)
    finally:
        await db.close()


async def test_triggers_enforce_terminal_status_and_content_immutability(tmp_path: Path):
    store, _svc, db = await _make_store(tmp_path)
    try:
        entry_a = await store.create_memory(
            topic_key="training_time",
            kind="preference",
            title="晨练偏好",
            summary="偏好早上7点训练",
            body="用户习惯在早上空腹前完成力量训练。",
            valid_from=1000,
        )
        # Transition active -> stale -> archived
        stale = await store.update_status(entry_a.id, "stale")
        assert stale.status == "stale"

        # Reactivation blocked at SQLite trigger level
        with pytest.raises(sqlite3.IntegrityError, match="cannot reactivate"):
            await db.connection.execute(
                "UPDATE memory_wiki SET status = 'active' WHERE id = ?",
                (entry_a.id,),
            )

        archived = await store.update_status(entry_a.id, "archived")
        assert archived.status == "archived"

        # Terminal status archived cannot transition to stale or superseded or active
        for target in ("active", "stale", "superseded"):
            with pytest.raises(sqlite3.IntegrityError, match="terminal memory_wiki status cannot transition"):
                await db.connection.execute(
                    "UPDATE memory_wiki SET status = ? WHERE id = ?",
                    (target, entry_a.id),
                )

        # Service layer rejects superseding terminal entry
        with pytest.raises(ValueError, match="cannot supersede"):
            await store.supersede_memory(
                entry_a.id,
                title="新",
                summary="新",
                body="新",
            )

        # Create active entry and test raw SQL immutability on content/lineage columns
        entry_b = await store.create_memory(
            topic_key="protein_goal",
            kind="goal",
            title="蛋白质目标",
            summary="每日140g蛋白质",
            body="体重70kg，目标每公斤2g蛋白质。",
            valid_from=2000,
        )
        for col, val in [
            ("topic_key", "other_topic"),
            ("kind", "habit"),
            ("title", "修改标题"),
            ("summary", "修改摘要"),
            ("body", "修改正文"),
            ("supersedes_id", entry_a.id),
            ("valid_from", 9999),
            ("created_at", 9999),
        ]:
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                await db.connection.execute(
                    f"UPDATE memory_wiki SET {col} = ? WHERE id = ?",
                    (val, entry_b.id),
                )

        # Also verify terminal status 'superseded' cannot transition
        entry_c = await store.supersede_memory(
            entry_b.id,
            title="蛋白质目标更新",
            summary="每日150g蛋白质",
            body="增肌期提高至150g。",
            valid_from=3000,
        )
        assert entry_c.supersedes_id == entry_b.id
        for target in ("active", "stale", "archived"):
            with pytest.raises(sqlite3.IntegrityError, match="terminal memory_wiki status cannot transition"):
                await db.connection.execute(
                    "UPDATE memory_wiki SET status = ? WHERE id = ?",
                    (target, entry_b.id),
                )
    finally:
        await db.close()


async def test_a_b_a_prime_lineage_and_citations_preserved(tmp_path: Path):
    store, _svc, db = await _make_store(tmp_path)
    try:
        await _seed_session_with_entries(
            db,
            store,
            "s1",
            "训练习惯",
            [
                ("e1", "user", "我喜欢早上7点去健身房", None, 1000),
                ("e2", "user", "最近加班，改到晚上8点训练了", "e1", 2000),
                ("e3", "user", "项目结束了，又恢复早上7点晨练", "e2", 3000),
            ],
            "e3",
        )
        a = await store.create_memory(
            topic_key="training_time_pref",
            kind="habit",
            title="晨练习惯",
            summary="早上7点训练",
            body="用户习惯晨练。",
            valid_from=1000,
            citations=[_cit("s1", "e1", "我喜欢早上7点去健身房", ts=1000)],
        )
        await store.set_index([a.id])

        b = await store.supersede_memory(
            a.id,
            title="晚间训练习惯",
            summary="晚上8点训练",
            body="因加班改为晚练。",
            valid_from=2000,
            citations=[_cit("s1", "e2", "最近加班，改到晚上8点训练了", ts=2000)],
        )
        a_prime = await store.supersede_memory(
            b.id,
            title="恢复晨练习惯",
            summary="恢复早上7点训练",
            body="项目结束后恢复晨练。",
            valid_from=3000,
            citations=[_cit("s1", "e3", "项目结束了，又恢复早上7点晨练", ts=3000)],
        )

        # Brand new ID, never reactivates A
        assert len({a.id, b.id, a_prime.id}) == 3
        assert a_prime.supersedes_id == b.id
        assert b.supersedes_id == a.id
        assert a.supersedes_id is None

        # Index automatically tracks head A'
        index_text = await store.get_index_prompt_text()
        assert "恢复晨练习惯" in index_text
        assert "晚间训练习惯" not in index_text

        # Full history preserves all 3 time spans and citations
        detail_ap = await store.read_memory(a_prime.id, include_history=True)
        detail_b = await store.read_memory(b.id)
        detail_a = await store.read_memory(a.id)
        assert detail_ap is not None and detail_b is not None and detail_a is not None

        assert detail_ap.entry.status == "active"
        assert detail_ap.entry.valid_from == 3000 and detail_ap.entry.valid_until is None
        assert detail_b.entry.status == "superseded"
        assert detail_b.entry.valid_from == 2000 and detail_b.entry.valid_until == 3000
        assert detail_a.entry.status == "superseded"
        assert detail_a.entry.valid_from == 1000 and detail_a.entry.valid_until == 2000

        assert [h.id for h in detail_ap.history] == [a_prime.id, b.id, a.id]
        assert detail_a.citations[0].quote == "我喜欢早上7点去健身房"
        assert detail_b.citations[0].quote == "最近加班，改到晚上8点训练了"
        assert detail_ap.citations[0].quote == "项目结束了，又恢复早上7点晨练"

        # Acyclic lineage check
        visited = set()
        cursor = a_prime.id
        while cursor is not None:
            assert cursor not in visited
            visited.add(cursor)
            d = await store.read_memory(cursor)
            assert d is not None
            cursor = d.entry.supersedes_id
        assert visited == {a.id, b.id, a_prime.id}
    finally:
        await db.close()


async def test_randomized_state_machine_invariants_250_ops(tmp_path: Path):
    """Seeded property-based test over 250 operations verifying all wiki invariants."""
    store, _svc, db = await _make_store(tmp_path)
    try:
        rng = random.Random(20261229)
        topics = [f"topic_{i}" for i in range(6)]
        kinds = ["preference", "fact", "constraint", "injury", "goal", "habit"]
        expected_status: dict[str, str] = {}
        expected_lineage: dict[str, str | None] = {}
        expected_topic: dict[str, str] = {}
        expected_kind: dict[str, str] = {}
        live_ids: list[str] = []
        op_counts: dict[str, int] = {}

        async def check_invariants() -> None:
            # 1. Never >1 active non-summary entry per topic_key
            cur = await db.connection.execute(
                """
                SELECT topic_key, COUNT(*) FROM memory_wiki
                WHERE status = 'active' AND kind <> 'summary'
                GROUP BY topic_key
                HAVING COUNT(*) > 1
                """
            )
            dups = await cur.fetchall()
            await cur.close()
            assert not dups, f"duplicate active topic_keys: {dups}"

            # 2. All rows match model & lineage is acyclic
            cur = await db.connection.execute(
                "SELECT id, topic_key, kind, status, supersedes_id, valid_from, valid_until FROM memory_wiki"
            )
            rows = await cur.fetchall()
            await cur.close()
            parent_map = {r[0]: r[4] for r in rows}
            for row in rows:
                wid, tkey, kind, status, sup_id, vf, vu = row
                assert status == expected_status[wid]
                assert tkey == expected_topic[wid]
                assert vu is None or vu >= vf
                # Acyclicity
                seen = {wid}
                p = sup_id
                while p is not None:
                    assert p not in seen, f"cycle detected involving {wid} -> {p}"
                    seen.add(p)
                    p = parent_map.get(p)

            # 3. memory_index never references terminal/missing entries; prompt text only renders active entries
            cur = await db.connection.execute(
                """
                SELECT idx.wiki_id, w.status, w.title FROM memory_index idx
                LEFT JOIN memory_wiki w ON w.id = idx.wiki_id
                """
            )
            idx_rows = await cur.fetchall()
            await cur.close()
            rendered_index = await store.get_index_prompt_text()
            for wid, st, title in idx_rows:
                assert st in ("active", "stale"), f"index references terminal/missing {wid}: {st}"
                if st == "stale":
                    assert title not in rendered_index, f"stale entry leaked into prompt index: {wid}"
            assert len(rendered_index.encode("utf-8")) <= INDEX_MAX_BYTES

        run = await store.start_dream_run("light", "property_test")
        ts_counter = 10_000
        for step in range(260):
            ts_counter += 10
            op = rng.choices(
                ["create", "supersede", "mark_stale", "archive", "delete", "confirm", "set_index"],
                weights=[24, 24, 14, 10, 8, 12, 8],
                k=1,
            )[0]
            op_counts[op] = op_counts.get(op, 0) + 1

            if op == "create":
                is_summary = rng.random() < 0.15
                topic = rng.choice(topics)
                kind = "summary" if is_summary else rng.choice(kinds)
                active_same = [
                    wid
                    for wid in live_ids
                    if expected_topic[wid] == topic
                    and expected_status[wid] == "active"
                    and expected_kind[wid] != "summary"
                ]
                if not is_summary and active_same:
                    with pytest.raises(sqlite3.IntegrityError):
                        await store.create_memory(
                            topic_key=topic,
                            kind=kind,
                            title=f"dup-{step}",
                            summary="dup",
                            body="dup",
                            valid_from=ts_counter,
                        )
                else:
                    entry = await store.create_memory(
                        topic_key=topic,
                        kind=kind,
                        title=f"title-{step}",
                        summary=f"sum-{step}",
                        body=f"body-{step}",
                        valid_from=ts_counter,
                        created_by_run_id=run.id,
                    )
                    live_ids.append(entry.id)
                    expected_status[entry.id] = "active"
                    expected_lineage[entry.id] = None
                    expected_topic[entry.id] = topic
                    expected_kind[entry.id] = kind

            elif op == "supersede" and live_ids:
                target = rng.choice(live_ids)
                if expected_status[target] in ("superseded", "archived"):
                    with pytest.raises(ValueError, match="cannot supersede"):
                        await store.supersede_memory(target, title="x", summary="x", body="x", valid_from=ts_counter)
                else:
                    # Guard against duplicate active non-summary if another active already exists for same topic
                    topic = expected_topic[target]
                    other_active = [
                        wid
                        for wid in live_ids
                        if wid != target
                        and expected_topic[wid] == topic
                        and expected_status[wid] == "active"
                        and expected_kind[wid] != "summary"
                    ]
                    if expected_kind[target] != "summary" and other_active:
                        with pytest.raises(sqlite3.IntegrityError):
                            await store.supersede_memory(target, title="x", summary="x", body="x", valid_from=ts_counter)
                    else:
                        new_entry = await store.supersede_memory(
                            target,
                            title=f"sup-{step}",
                            summary=f"sup-sum-{step}",
                            body=f"sup-body-{step}",
                            valid_from=ts_counter,
                            created_by_run_id=run.id,
                        )
                        assert new_entry.id != target
                        assert new_entry.supersedes_id == target
                        expected_status[target] = "superseded"
                        expected_status[new_entry.id] = "active"
                        expected_lineage[new_entry.id] = target
                        expected_topic[new_entry.id] = topic
                        expected_kind[new_entry.id] = new_entry.kind
                        live_ids.append(new_entry.id)

            elif op == "mark_stale" and live_ids:
                target = rng.choice(live_ids)
                if expected_status[target] in ("superseded", "archived"):
                    with pytest.raises(sqlite3.IntegrityError, match="terminal"):
                        await store.update_status(target, "stale")
                else:
                    updated = await store.update_status(target, "stale")
                    assert updated.status == "stale"
                    expected_status[target] = "stale"

            elif op == "archive" and live_ids:
                target = rng.choice(live_ids)
                if expected_status[target] == "superseded":
                    with pytest.raises(sqlite3.IntegrityError, match="terminal"):
                        await store.update_status(target, "archived")
                elif expected_status[target] == "archived":
                    # Same-status UPDATE is a no-op (trigger guards NEW.status <> OLD.status)
                    unchanged = await store.update_status(target, "archived")
                    assert unchanged.status == "archived"
                else:
                    updated = await store.update_status(target, "archived")
                    assert updated.status == "archived"
                    expected_status[target] = "archived"

            elif op == "delete" and live_ids:
                target = rng.choice(live_ids)
                deleted = await store.delete_memory(target, run_id=run.id, reason=f"rand-del-{step}")
                assert deleted is True
                live_ids.remove(target)
                expected_status.pop(target, None)
                expected_topic.pop(target, None)
                expected_kind.pop(target, None)
                expected_lineage.pop(target, None)
                for wid, sup in list(expected_lineage.items()):
                    if sup == target:
                        expected_lineage[wid] = None

            elif op == "confirm" and live_ids:
                target = rng.choice(live_ids)
                conf = round(rng.random(), 2)
                updated = await store.confirm_memory(target, confirmed_at=ts_counter, confidence=conf)
                assert updated.last_confirmed_at == ts_counter
                assert updated.confidence == conf

            elif op == "set_index":
                actives = [wid for wid in live_ids if expected_status[wid] == "active"]
                sample = rng.sample(actives, k=min(len(actives), rng.randint(0, 5)))
                entries = await store.set_index(sample)
                assert [e.id for e in entries] == sample

            if step % 25 == 0 or step == 259:
                await check_invariants()

        # Verify every operation type was exercised
        for op in ("create", "supersede", "mark_stale", "archive", "delete", "confirm", "set_index"):
            assert op_counts.get(op, 0) > 0, f"{op} never executed"
        await store.finish_dream_run(run.id, "completed")
    finally:
        await db.close()


async def test_delete_memory_physical_cleanup_and_audit_preserved(tmp_path: Path):
    store, _svc, db = await _make_store(tmp_path)
    try:
        await _seed_session_with_entries(
            db,
            store,
            "s1",
            "伤病会话",
            [("e1", "user", "右膝前侧疼痛", None, 1000)],
            "e1",
        )
        run = await store.start_dream_run("light", "test_delete")
        target = await store.create_memory(
            topic_key="knee_issue",
            kind="injury",
            title="右膝刺痛",
            summary="深蹲时右膝前侧刺痛",
            body="暂停大重量深蹲两周。",
            citations=[_cit("s1", "e1", "右膝前侧疼痛")],
            created_by_run_id=run.id,
        )
        other = await store.create_memory(
            topic_key="leg_plan",
            kind="constraint",
            title="腿部训练限制",
            summary="避免高冲击动作",
            body="配合膝盖恢复。",
            links=[MemoryLinkInput(target_id=target.id, relation="causes")],
            created_by_run_id=run.id,
        )
        await store.add_links(target.id, [MemoryLinkInput(target_id=other.id, relation="constrains")])
        await store.set_index([target.id, other.id])

        # Child supersedes target so we test ON DELETE SET NULL on supersedes_id
        child = await store.supersede_memory(
            target.id,
            title="右膝恢复",
            summary="已无痛自重深蹲",
            body="可逐步恢复。",
            created_by_run_id=run.id,
        )
        assert child.supersedes_id == target.id

        # Put target's fts_rowid before deletion
        cur = await db.connection.execute("SELECT fts_rowid FROM wiki_fts_map WHERE wiki_id = ?", (target.id,))
        target_rowid = (await cur.fetchone())[0]
        await cur.close()

        deleted = await store.delete_memory(target.id, run_id=run.id, reason="user_requested_erase")
        assert deleted is True

        # Physically removed from all dependent tables
        for sql, params in [
            ("SELECT COUNT(*) FROM memory_wiki WHERE id = ?", (target.id,)),
            ("SELECT COUNT(*) FROM wiki_fts_map WHERE wiki_id = ?", (target.id,)),
            ("SELECT COUNT(*) FROM wiki_fts_tok WHERE rowid = ?", (target_rowid,)),
            ("SELECT COUNT(*) FROM wiki_fts_tri WHERE rowid = ?", (target_rowid,)),
            ("SELECT COUNT(*) FROM memory_citations WHERE wiki_id = ?", (target.id,)),
            ("SELECT COUNT(*) FROM memory_links WHERE source_id = ? OR target_id = ?", (target.id, target.id)),
            ("SELECT COUNT(*) FROM memory_index WHERE wiki_id = ?", (target.id,)),
        ]:
            cur = await db.connection.execute(sql, params)
            assert (await cur.fetchone())[0] == 0, f"leftover row for {sql}"
            await cur.close()

        # Child survives with supersedes_id SET NULL
        child_detail = await store.read_memory(child.id)
        assert child_detail is not None
        assert child_detail.entry.supersedes_id is None

        # dream_operations audit row survives
        ops = await store.list_dream_operations(run.id)
        del_ops = [o for o in ops if o.op_type == "delete" and o.target_wiki_id == target.id]
        assert len(del_ops) == 1
        assert del_ops[0].reason == "user_requested_erase"
        assert del_ops[0].before_snapshot is not None
        assert del_ops[0].before_snapshot["id"] == target.id
    finally:
        await db.close()


async def test_delete_session_physically_removes_fts_citations_and_notes(tmp_path: Path):
    store, svc, db = await _make_store(tmp_path)
    try:
        session = Session(id="s_del", title="待删除会话", active_leaf_id=None, created_at=1000, updated_at=1000)
        await svc._repository.insert_session(session)
        e1 = SessionMessageEntry(
            session_id="s_del",
            id="e_del_1",
            parent_id=None,
            run_id=None,
            type="message",
            messages=[UserMessage(role="user", content="私密健康数据：昨天心悸胸闷", timestamp=1000)],
            created_at=1000,
        )
        e2 = SessionMessageEntry(
            session_id="s_del",
            id="e_del_2",
            parent_id="e_del_1",
            run_id=None,
            type="message",
            messages=[
                AssistantMessage(
                    role="assistant",
                    content=[TextContent(type="text", text="建议尽快就医排查。")],
                    api="openai-completions",
                    provider="openai",
                    model="test-model",
                    usage=Usage(
                        input=10,
                        output=10,
                        cache_read=0,
                        cache_write=0,
                        total_tokens=20,
                        cost=UsageCost(input=0, output=0, cache_read=0, cache_write=0, total=0),
                    ),
                    stop_reason="stop",
                    timestamp=1100,
                )
            ],
            created_at=1100,
        )
        await svc._repository.insert_entry(e1)
        await svc._repository.insert_entry(e2)
        async with db.transaction_scope():
            await db.connection.execute(
                "UPDATE sessions SET active_leaf_id = 'e_del_2', updated_at = 1100 WHERE id = 's_del'"
            )
        await store.sync_session_entries("s_del")

        wiki = await store.create_memory(
            topic_key="heart_symptom",
            kind="constraint",
            title="心脏不适提示",
            summary="曾出现心悸",
            body="需关注心率。",
            citations=[_cit("s_del", "e_del_1", "私密健康数据：昨天心悸胸闷", ts=1000)],
        )
        await store.create_note("s_del", "e_del_1", "心悸线索", priority="high")

        # Keep another session untouched to verify targeted cleanup
        await _seed_session_with_entries(
            db,
            store,
            "s_keep",
            "保留会话",
            [("e_keep_1", "user", "今天深蹲状态很好", None, 2000)],
            "e_keep_1",
        )
        await store.add_citations(wiki.id, [_cit("s_keep", "e_keep_1", "今天深蹲状态很好", ts=2000)])

        cur = await db.connection.execute("SELECT fts_rowid FROM sessions_fts_map WHERE session_id = 's_del'")
        old_rowids = [r[0] for r in await cur.fetchall()]
        await cur.close()
        assert len(old_rowids) == 2

        await svc.delete_session("s_del")

        # Zero retained rows in FTS, citations, quotes, or notes for s_del
        for sql in (
            "SELECT COUNT(*) FROM sessions WHERE id = 's_del'",
            "SELECT COUNT(*) FROM sessions_fts_map WHERE session_id = 's_del'",
            "SELECT COUNT(*) FROM memory_citations WHERE session_id = 's_del'",
            "SELECT COUNT(*) FROM memory_citations WHERE quote LIKE '%心悸胸闷%'",
            "SELECT COUNT(*) FROM memory_notes WHERE session_id = 's_del'",
        ):
            cur = await db.connection.execute(sql)
            assert (await cur.fetchone())[0] == 0, f"failed cleanup for {sql}"
            await cur.close()
        for rid in old_rowids:
            for tbl in ("sessions_fts_tok", "sessions_fts_tri"):
                cur = await db.connection.execute(f"SELECT COUNT(*) FROM {tbl} WHERE rowid = ?", (rid,))
                assert (await cur.fetchone())[0] == 0
                await cur.close()

        # s_del text no longer searchable; s_keep remains intact
        assert await store.search_sessions("心悸胸闷", include_inactive=True) == []
        assert len(await store.search_sessions("深蹲状态")) == 1
        detail = await store.read_memory(wiki.id)
        assert detail is not None
        assert [c.session_id for c in detail.citations] == ["s_keep"]
    finally:
        await db.close()


async def test_cjk_fts5_search_special_chars_and_branch_filtering(tmp_path: Path):
    store, _svc, db = await _make_store(tmp_path)
    try:
        # Branch tree: e1 -> e2 (active) and e1 -> e_abandoned (inactive)
        await _seed_session_with_entries(
            db,
            store,
            "s_cjk",
            "分支测试",
            [
                ("e1", "user", "我想安排下周的推拉腿分化训练计划", None, 1000),
                ("e2", "user", "我右边肩膀做过肩袖修复手术，卧推需要控制角度", "e1", 2000),
                ("e_ab", "assistant", "已放弃分支提到的假伤病：左脚踝骨折", "e1", 1500),
                ("e3", "user", "50%强度测试 RDL_v2 动作 \"引号\" (括号)*", "e2", 3000),
            ],
            "e2",
        )
        # Re-point leaf to e3 so e3 is active too
        async with db.transaction_scope():
            await db.connection.execute("UPDATE sessions SET active_leaf_id = 'e3' WHERE id = 's_cjk'")
        changed = await store.recompute_active_branch("s_cjk")
        assert changed == 1

        # 1. CJK bigram / phrase match
        hits = await store.search_sessions("肩袖修复")
        assert len(hits) == 1 and hits[0].entry_id == "e2"

        # 2. Trigram substring match inside longer CJK chunk
        hits = await store.search_sessions("推拉腿")
        assert any(h.entry_id == "e1" for h in hits)

        # 3. Short-query (1-2 chars) LIKE fallback
        hits = await store.search_sessions("肩袖")
        assert any(h.entry_id == "e2" for h in hits)
        hits_single = await store.search_sessions("腿")
        assert any(h.entry_id == "e1" for h in hits_single)

        # 4. Special FTS5 & LIKE characters never crash
        for q in [
            '"未闭合引号',
            "卧推*",
            "(括号) NEAR/2 AND OR NOT",
            "50%",
            "RDL_v2",
            "a:b^c\\d",
            "*** () \"\"",
        ]:
            res = await store.search_sessions(q)
            assert isinstance(res, list)
        assert any(h.entry_id == "e3" for h in await store.search_sessions("50%"))
        assert any(h.entry_id == "e3" for h in await store.search_sessions("RDL_v2"))

        # 5. Abandoned branch excluded by default, visible with include_inactive=True
        assert await store.search_sessions("左脚踝骨折") == []
        inactive_hits = await store.search_sessions("左脚踝骨折", include_inactive=True)
        assert len(inactive_hits) == 1
        assert inactive_hits[0].entry_id == "e_ab"
        assert inactive_hits[0].is_active_branch is False

        # 6. Wiki search + index byte budget enforcement
        big_entries = []
        for i in range(40):
            big_entries.append(
                await store.create_memory(
                    topic_key=f"big_{i}",
                    kind="fact",
                    title=f"长记忆条目标题编号{i}",
                    summary="这是一段较长的中文摘要用来测试四千零九十六字节索引预算上限控制" * 2,
                    body="正文内容",
                )
            )
        with pytest.raises(ValueError, match=str(INDEX_MAX_BYTES)):
            await store.set_index([e.id for e in big_entries])

        await store.set_index([big_entries[0].id])
        assert len((await store.get_index_prompt_text()).encode("utf-8")) <= INDEX_MAX_BYTES
        wiki_hits = await store.search_memory("四千零九十六")
        assert len(wiki_hits) > 0

        # Non-active cannot be indexed
        await store.update_status(big_entries[1].id, "archived")
        with pytest.raises(ValueError, match="only active"):
            await store.set_index([big_entries[1].id])

        # Default search excludes archived
        archived_default = await store.search_memory("长记忆条目标题编号1")
        assert all(h.entry.id != big_entries[1].id for h in archived_default)
        archived_inc = await store.search_memory("长记忆条目标题编号1", include_history=True)
        assert any(h.entry.id == big_entries[1].id for h in archived_inc)
    finally:
        await db.close()


async def test_session_fts_index_write_and_timestamp_filters(tmp_path: Path):
    store, _svc, db = await _make_store(tmp_path)
    try:
        await _seed_session_with_entries(
            db,
            store,
            "s_ts",
            "时间过滤",
            [
                ("e1", "user", "第一次记录硬拉100公斤", None, 1000),
                ("e2", "assistant", "很好的进步，注意硬拉腰背挺直", "e1", 2000),
                ("e3", "user", "第二次记录硬拉110公斤", "e2", 5000),
            ],
            "e3",
        )
        # Filter by role and time range
        user_only = await store.search_sessions("硬拉", role="user", from_ts=3000)
        assert [h.entry_id for h in user_only] == ["e3"]
        assistant_only = await store.search_sessions("硬拉", role="assistant")
        assert [h.entry_id for h in assistant_only] == ["e2"]
        # Window read around entry
        win = await store.read_session_entries("s_ts", around_entry_id="e2", window=1)
        assert [e.entry_id for e in win] == ["e1", "e2", "e3"]
        # Empty/blank input returns False / empty list
        assert await store.index_session_entry("s_ts", "e_empty", "user", "   ", 6000) is False
        assert await store.index_session_entry("s_ts", "e_sys", "system", "ignore", 6000) is False
        assert await store.search_sessions("   ") == []
        # Deterministic wall-clock check: basic sanity
        assert time.time_ns() > 0
    finally:
        await db.close()
