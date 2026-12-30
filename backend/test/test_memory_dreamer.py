import json
import time
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI

from app.agent.tools.memory import bind_memory_tools, memory_tool_declarations
from app.ai.messages import AssistantMessage, TextContent, Usage
from app.ai.types import (
    DEEP_DREAMER_REASONING_EFFORT,
    DREAMER_REASONING_EFFORT,
    LIGHT_DREAMER_REASONING_EFFORT,
    ModelSpec,
)
from app.application.memory import dreamer as dreamer_mod
from app.application.memory.dreamer import (
    DEEP_INTERVAL_MS,
    DEEP_LIGHT_RUN_THRESHOLD,
    DEEP_MUTATION_THRESHOLD,
    DREAMER_SYSTEM_PROMPT,
    LIGHT_IDLE_MS,
    LIGHT_TURN_THRESHOLD,
    DreamContext,
    DreamRunnerResult,
    DreamService,
    DreamTool,
    _build_initial_prompt,
)
from app.application.memory.scheduler import DreamScheduler
from app.application.memory.store import MemoryStore
from app.application.session.runtime import session_gate
from app.application.session.service import SessionService
from app.domain.business.models import BusinessContext
from app.domain.memory.models import INDEX_MAX_BYTES, CitationInput
from app.infrastructure.persistence.sqlite.database import open_database
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository
from app.interfaces.http_api import errors
from app.interfaces.http_api.routes import memory as memory_routes
from app.interfaces.http_api.security import check_boundary
from app.model_config import ModelConfig


async def _setup(tmp_path: Path):
    db = await open_database(tmp_path / "dream.db")
    store = MemoryStore(db)
    svc = SessionService(SqliteSessionRepository(db), memory=store)
    return db, store, svc


async def _seed_session(
    db,
    store: MemoryStore,
    session_id: str,
    title: str,
    entries: list[tuple[str, str, str, str | None, int]],
    active_leaf_id: str | None,
) -> None:
    created_at = entries[0][4] if entries else 1000
    updated_at = entries[-1][4] if entries else 1000
    async with db.transaction_scope():
        await db.connection.execute(
            "INSERT INTO sessions (id, title, active_leaf_id, created_at, updated_at) VALUES (?, ?, NULL, ?, ?)",
            (session_id, title, created_at, updated_at),
        )
        for entry_id, role, text, parent_id, ts in entries:
            payload = json.dumps([{"role": role, "content": text, "timestamp": ts}], ensure_ascii=False)
            await db.connection.execute(
                """
                INSERT INTO session_entries (session_id, id, parent_id, run_id, type, messages, created_at, model_omitted)
                VALUES (?, ?, ?, NULL, 'message', ?, ?, 0)
                """,
                (session_id, entry_id, parent_id, payload, ts),
            )
        if active_leaf_id is not None:
            await db.connection.execute(
                "UPDATE sessions SET active_leaf_id = ? WHERE id = ?",
                (active_leaf_id, session_id),
            )
    await store.sync_session_entries(session_id)


async def _call_tool(tool: DreamTool, payload: dict) -> dict:
    parsed = tool.schema.model_validate(payload)
    return await tool.execute(parsed)


def _cit_dict(session_id: str, entry_id: str, quote: str, ts: int = 1000) -> dict:
    return {
        "session_id": session_id,
        "entry_id": entry_id,
        "quote": quote,
        "role": "user",
        "entry_created_at": ts,
        "support_kind": "supports",
    }


async def test_scenario_1_habit_shift_a_b_a_prime(tmp_path: Path):
    """Scenario 1: morning -> evening -> morning creates A' -> B -> A without reactivating A."""
    db, store, svc = await _setup(tmp_path)
    try:
        # Phase A
        await _seed_session(
            db,
            store,
            "s_habit",
            "训练时段变化",
            [("e1", "user", "我习惯每天早上7点晨练", None, 1000)],
            "e1",
        )

        async def runner_a(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            res = await _call_tool(
                tools["dream_create_memory"],
                {
                    "topic_key": "training_time_pref",
                    "kind": "habit",
                    "title": "晨练习惯",
                    "summary": "偏好早上7点训练",
                    "body": "用户稳定在早上7点训练。",
                    "citations": [_cit_dict("s_habit", "e1", "我习惯每天早上7点晨练", 1000)],
                    "reason": "initial habit",
                },
            )
            await _call_tool(
                tools["dream_set_index"],
                {"wiki_ids": [res["entry"]["id"]], "reason": "index habit"},
            )
            return DreamRunnerResult(token_usage={"total_tokens": 120})

        dream_a = DreamService(store, svc.queries, runner=runner_a)
        run1 = await dream_a.run_light("s_habit", trigger_reason="turn_threshold")
        assert run1 is not None and run1.status == "completed"
        id_a = (await store.read_memory(topic_key="training_time_pref")).entry.id

        # Phase B
        async with db.transaction_scope():
            payload = json.dumps([{"role": "user", "content": "最近晚上8点练", "timestamp": 2000}], ensure_ascii=False)
            await db.connection.execute(
                "INSERT INTO session_entries (session_id, id, parent_id, run_id, type, messages, created_at, model_omitted) VALUES ('s_habit', 'e2', 'e1', NULL, 'message', ?, 2000, 0)",
                (payload,),
            )
            await db.connection.execute("UPDATE sessions SET active_leaf_id = 'e2', updated_at = 2000 WHERE id = 's_habit'")
        await store.sync_session_entries("s_habit")

        async def runner_b(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            assert [e.entry_id for e in ctx.delta_entries] == ["e2"]
            await _call_tool(
                tools["dream_supersede_memory"],
                {
                    "old_id": id_a,
                    "title": "晚练习惯",
                    "summary": "改为晚上8点训练",
                    "body": "近期因作息调整改为晚练。",
                    "citations": [_cit_dict("s_habit", "e2", "最近晚上8点练", 2000)],
                    "reason": "shifted to evening",
                },
            )
            return DreamRunnerResult(token_usage={"total_tokens": 140})

        await DreamService(store, svc.queries, runner=runner_b).run_light("s_habit")
        id_b = (await store.read_memory(topic_key="training_time_pref")).entry.id
        assert id_b != id_a

        # Phase A'
        async with db.transaction_scope():
            payload = json.dumps([{"role": "user", "content": "恢复早上7点晨练了", "timestamp": 3000}], ensure_ascii=False)
            await db.connection.execute(
                "INSERT INTO session_entries (session_id, id, parent_id, run_id, type, messages, created_at, model_omitted) VALUES ('s_habit', 'e3', 'e2', NULL, 'message', ?, 3000, 0)",
                (payload,),
            )
            await db.connection.execute("UPDATE sessions SET active_leaf_id = 'e3', updated_at = 3000 WHERE id = 's_habit'")
        await store.sync_session_entries("s_habit")

        async def runner_ap(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            assert [e.entry_id for e in ctx.delta_entries] == ["e3"]
            await _call_tool(
                tools["dream_supersede_memory"],
                {
                    "old_id": id_b,
                    "title": "恢复晨练习惯",
                    "summary": "恢复早上7点训练",
                    "body": "再次恢复早上7点晨练。",
                    "citations": [_cit_dict("s_habit", "e3", "恢复早上7点晨练了", 3000)],
                    "reason": "returned to morning",
                },
            )
            return DreamRunnerResult(token_usage={"total_tokens": 135})

        await DreamService(store, svc.queries, runner=runner_ap).run_light("s_habit")
        detail = await store.read_memory(topic_key="training_time_pref", include_history=True)
        assert detail is not None
        assert len(detail.history) == 3
        id_ap = detail.entry.id
        assert len({id_a, id_b, id_ap}) == 3
        assert detail.entry.supersedes_id == id_b
        assert (await store.read_memory(id_b)).entry.supersedes_id == id_a
        assert (await store.read_memory(id_a)).entry.status == "superseded"
        assert "恢复晨练习惯" in await store.get_index_prompt_text()
    finally:
        await db.close()


async def test_scenario_2_injury_evolution_pinned_then_recovered(tmp_path: Path):
    """Scenario 2: acute knee injury pinned in index -> recovered while preserving injury history."""
    db, store, svc = await _setup(tmp_path)
    try:
        await _seed_session(
            db,
            store,
            "s_knee",
            "膝盖伤病",
            [("e1", "user", "右膝前侧蹲下去刺痛，医生说暂停深蹲两周", None, 1000)],
            "e1",
        )
        note = await store.create_note("s_knee", "e1", "急性右膝刺痛需置顶", priority="high")

        async def runner_injury(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            assert any(n.id == note.id for n in ctx.notes)
            res = await _call_tool(
                tools["dream_create_memory"],
                {
                    "topic_key": "right_knee_status",
                    "kind": "injury",
                    "title": "右膝前侧刺痛",
                    "summary": "暂停深蹲两周",
                    "body": "医生建议暂停深蹲动作两周。",
                    "is_pinned": True,
                    "citations": [_cit_dict("s_knee", "e1", "右膝前侧蹲下去刺痛，医生说暂停深蹲两周", 1000)],
                    "reason": "high priority acute injury",
                },
            )
            await _call_tool(
                tools["dream_set_index"],
                {"wiki_ids": [res["entry"]["id"]], "reason": "pin acute injury"},
            )
            return DreamRunnerResult()

        await DreamService(store, svc.queries, runner=runner_injury).run_light("s_knee", trigger_reason="high_priority_note")
        idx_text = await store.get_index_prompt_text()
        assert "[pinned]" in idx_text and "右膝前侧刺痛" in idx_text
        knee_v1 = (await store.read_memory(topic_key="right_knee_status")).entry
        assert knee_v1.is_pinned is True
        # Note marked processed
        assert await store.list_notes(unprocessed_only=True) == []

        # Day 21 recovery
        async with db.transaction_scope():
            payload = json.dumps([{"role": "user", "content": "膝盖已经不疼了，能无痛自重深蹲", "timestamp": 21_000}], ensure_ascii=False)
            await db.connection.execute(
                "INSERT INTO session_entries (session_id, id, parent_id, run_id, type, messages, created_at, model_omitted) VALUES ('s_knee', 'e2', 'e1', NULL, 'message', ?, 21000, 0)",
                (payload,),
            )
            await db.connection.execute("UPDATE sessions SET active_leaf_id = 'e2', updated_at = 21000 WHERE id = 's_knee'")
        await store.sync_session_entries("s_knee")

        async def runner_recover(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            await _call_tool(
                tools["dream_supersede_memory"],
                {
                    "old_id": knee_v1.id,
                    "title": "右膝已恢复",
                    "summary": "可逐步回归深蹲，曾有刺痛史",
                    "body": "可无痛完成自重深蹲，但负荷递增需循序渐进。",
                    "is_pinned": False,
                    "citations": [_cit_dict("s_knee", "e2", "膝盖已经不疼了，能无痛自重深蹲", 21000)],
                    "reason": "injury recovered",
                },
            )
            return DreamRunnerResult()

        await DreamService(store, svc.queries, runner=runner_recover).run_light("s_knee")
        detail = await store.read_memory(topic_key="right_knee_status", include_history=True)
        assert detail is not None
        assert detail.entry.title == "右膝已恢复"
        assert detail.entry.is_pinned is False
        assert len(detail.history) == 2
        assert detail.history[1].id == knee_v1.id
        assert detail.history[1].status == "superseded"
        assert "右膝已恢复" in await store.get_index_prompt_text()
    finally:
        await db.close()


async def test_scenario_3_travel_noise_skip_and_stale_cleanup(tmp_path: Path):
    """Scenario 3: one-off travel remark logged as skip_noise; weak transient entry archived/deleted."""
    db, store, svc = await _setup(tmp_path)
    try:
        await _seed_session(
            db,
            store,
            "s_noise",
            "出差临时训练",
            [("e_trip", "user", "今天出差住酒店没哑铃，凑合做个俯卧撑", None, 1000)],
            "e_trip",
        )
        transient = await store.create_memory(
            topic_key="mild_sore_throat",
            kind="fact",
            title="本周喉咙痒",
            summary="轻微不适",
            body="低置信度短期状态。",
            confidence=0.3,
        )
        garbage = await store.create_memory(
            topic_key="bad_extract",
            kind="fact",
            title="错误提取",
            summary="应物理删除",
            body="误判内容。",
            confidence=0.1,
        )

        async def runner_noise(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            await store.log_dream_operation(ctx.run_id, "skip_noise", "one-off travel context")
            await _call_tool(
                tools["dream_update_status"],
                {"wiki_id": transient.id, "status": "stale", "reason": "no recurrence"},
            )
            await _call_tool(
                tools["dream_update_status"],
                {"wiki_id": transient.id, "status": "archived", "reason": "expired transient state"},
            )
            await _call_tool(
                tools["dream_delete_memory"],
                {"wiki_id": garbage.id, "reason": "false positive garbage"},
            )
            return DreamRunnerResult()

        run = await DreamService(store, svc.queries, runner=runner_noise).run_light("s_noise")
        assert run is not None
        # Still searchable in sessions_fts, but no wiki created for travel
        assert len(await store.search_sessions("出差住酒店")) == 1
        assert await store.search_memory("出差") == []
        assert (await store.read_memory(transient.id)).entry.status == "archived"
        assert await store.read_memory(garbage.id) is None
        ops = await store.list_dream_operations(run.id)
        op_types = [o.op_type for o in ops]
        assert "skip_noise" in op_types
        assert "mark_stale" in op_types
        assert "archive" in op_types
        assert "delete" in op_types
    finally:
        await db.close()


async def test_scenario_4_weekly_deep_dreaming_consolidates_6_into_1_summary(tmp_path: Path):
    """Scenario 4: Deep Dreaming merges 6 fragmented entries into 1 summary and updates compact index."""
    db, store, svc = await _setup(tmp_path)
    try:
        fragments = []
        for idx, (key, title, summary) in enumerate(
            [
                ("sleep_duration", "睡眠时长", "平均每晚7小时"),
                ("sleep_quality", "睡眠质量", "偶尔入睡偏慢"),
                ("protein_intake", "蛋白摄入", "每日140g左右"),
                ("meal_timing", "进食时间", "练后1小时补充蛋白"),
                ("cardio_habit", "有氧习惯", "每周两次慢跑"),
                ("recovery_stretch", "拉伸恢复", "练后10分钟泡沫轴"),
            ]
        ):
            fragments.append(
                await store.create_memory(
                    topic_key=key,
                    kind="habit",
                    title=title,
                    summary=summary,
                    body=f"细节记录 {idx}: {summary}",
                )
            )
        await store.set_index([f.id for f in fragments])

        async def runner_deep(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            assert ctx.tier == "deep"
            assert len(ctx.topics) == 6
            created = await _call_tool(
                tools["dream_create_memory"],
                {
                    "topic_key": "recovery_lifestyle_summary",
                    "kind": "summary",
                    "title": "恢复与生活方式摘要",
                    "summary": "睡眠7h，蛋白140g/日，练后拉伸，每周2次有氧",
                    "body": "整合6条零散恢复与作息记录。",
                    "reason": "weekly consolidation",
                },
            )
            sum_id = created["entry"]["id"]
            for frag in fragments:
                await _call_tool(
                    tools["dream_update_status"],
                    {
                        "wiki_id": frag.id,
                        "status": "archived",
                        "merged_into_id": sum_id,
                        "reason": "merged into weekly summary",
                    },
                )
            await _call_tool(
                tools["dream_set_index"],
                {"wiki_ids": [sum_id], "reason": "compact weekly index"},
            )
            return DreamRunnerResult(token_usage={"total_tokens": 500})

        run = await DreamService(store, svc.queries, runner=runner_deep).run_deep(trigger_reason="interval_elapsed")
        assert run.status == "completed"
        assert await store.count_active_memories() == 1
        sum_detail = await store.read_memory(topic_key="recovery_lifestyle_summary")
        assert sum_detail is not None and sum_detail.entry.kind == "summary"
        for frag in fragments:
            fd = await store.read_memory(frag.id)
            assert fd is not None
            assert fd.entry.status == "archived"
            assert fd.entry.merged_into_id == sum_detail.entry.id
        idx_text = await store.get_index_prompt_text()
        assert len(idx_text.encode("utf-8")) <= INDEX_MAX_BYTES
        assert "恢复与生活方式摘要" in idx_text
        assert "泡沫轴" not in idx_text
    finally:
        await db.close()


async def test_scenario_5_branch_switch_excludes_abandoned_branch(tmp_path: Path):
    """Scenario 5: abandoned branch e_old is excluded from Light Dreamer delta & default search."""
    db, store, svc = await _setup(tmp_path)
    try:
        await _seed_session(
            db,
            store,
            "s_branch",
            "腿部计划分支",
            [
                ("e_root", "user", "帮我排腿部计划", None, 1000),
                ("e_old", "assistant", "因为你有严重腰椎间盘突出所以不排深蹲", "e_root", 1500),
                ("e_new", "assistant", "安排常规腿部训练：深蹲+硬拉+腿举", "e_root", 2000),
            ],
            "e_new",
        )
        seen_ids: list[str] = []

        async def runner_branch(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            seen_ids.extend(e.entry_id for e in ctx.delta_entries)
            return DreamRunnerResult()

        await DreamService(store, svc.queries, runner=runner_branch).run_light("s_branch")
        assert "e_root" in seen_ids
        assert "e_new" in seen_ids
        assert "e_old" not in seen_ids

        # Default search excludes abandoned branch; include_inactive finds it
        assert await store.search_sessions("腰椎间盘突出") == []
        assert len(await store.search_sessions("腰椎间盘突出", include_inactive=True)) == 1
    finally:
        await db.close()


async def test_scheduler_triggers_busy_skip_crash_recovery_and_nonblocking(tmp_path: Path):
    db, store, svc = await _setup(tmp_path)
    try:
        now = time.time_ns() // 1_000_000
        calls: list[tuple[str, str]] = []

        async def fake_runner(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            calls.append((ctx.tier, ctx.trigger_reason))
            if ctx.tier == "light" and ctx.session_id == "s_turns" and not await store.list_topics():
                await _call_tool(
                    tools["dream_create_memory"],
                    {
                        "topic_key": "seed_topic",
                        "kind": "fact",
                        "title": "种子",
                        "summary": "用于触发deep",
                        "body": "内容",
                        "reason": "seed",
                    },
                )
            return DreamRunnerResult()

        dream_svc = DreamService(store, svc.queries, runner=fake_runner)
        scheduler = DreamScheduler(store, dream_svc, svc.queries, poll_interval_seconds=3600.0)

        # 1. Light trigger: 6 user turns
        entries = []
        parent = None
        for i in range(LIGHT_TURN_THRESHOLD):
            eid = f"et_{i}"
            entries.append((eid, "user", f"第{i}轮训练反馈", parent, now - 1000 + i))
            parent = eid
        await _seed_session(db, store, "s_turns", "六轮会话", entries, parent)

        # Busy session_gate must skip light dreaming
        gate = session_gate("s_turns")
        await gate.acquire()
        try:
            runs = await scheduler.check_once()
            assert runs == []
        finally:
            gate.release()

        runs = await scheduler.check_once()
        assert any(r.tier == "light" and r.trigger_reason == "turn_threshold" for r in runs)

        # 2. Light trigger: 15 min idle
        await _seed_session(
            db,
            store,
            "s_idle",
            "闲置会话",
            [("ei_1", "user", "我喜欢骑行", None, now - LIGHT_IDLE_MS - 5000)],
            "ei_1",
        )
        runs = await scheduler.check_once()
        assert any(r.tier == "light" and r.trigger_reason == "idle_timeout" for r in runs)

        # 3. Light trigger: high-priority note
        await _seed_session(
            db,
            store,
            "s_hi",
            "高优笔记会话",
            [("eh_1", "user", "左肩脱臼过", None, now)],
            "eh_1",
        )
        await store.create_note("s_hi", "eh_1", "重要伤病", priority="high")
        runs = await scheduler.check_once()
        assert any(r.tier == "light" and r.trigger_reason == "high_priority_note" for r in runs)

        # 4. Non-blocking notify_run_finished
        t0 = time.perf_counter()
        scheduler.notify_run_finished("s_hi")
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 5.0

        # 5. Deep trigger: >= 10 light dreams since last deep
        for _ in range(DEEP_LIGHT_RUN_THRESHOLD):
            r = await store.start_dream_run("light", "filler")
            await store.finish_dream_run(r.id, "completed")
        runs = await scheduler.check_once()
        assert any(r.tier == "deep" and r.trigger_reason == "light_run_threshold" for r in runs)

        # 6. Deep trigger: >= 25 wiki mutations since last deep
        r_mut = await store.start_dream_run("light", "mut_filler")
        for _ in range(DEEP_MUTATION_THRESHOLD):
            await store.log_dream_operation(r_mut.id, "create", "bulk mutation")
        await store.finish_dream_run(r_mut.id, "completed")
        runs = await scheduler.check_once()
        assert any(r.tier == "deep" and r.trigger_reason == "mutation_threshold" for r in runs)

        # 7. Deep trigger: 7d interval elapsed
        old_ts = now - DEEP_INTERVAL_MS - 10_000
        async with db.transaction_scope():
            await db.connection.execute(
                "UPDATE dream_runs SET finished_at = ? WHERE tier = 'deep'",
                (old_ts,),
            )
            await db.connection.execute(
                "UPDATE dream_runs SET finished_at = ? WHERE tier = 'light'",
                (old_ts,),
            )
            await db.connection.execute("UPDATE dream_operations SET created_at = ?", (old_ts,))
        runs = await scheduler.check_once()
        assert any(r.tier == "deep" and r.trigger_reason == "interval_elapsed" for r in runs)

        # 8. Manual trigger
        manual = await scheduler.trigger_manual("deep")
        assert manual is not None and manual.trigger_reason == "manual" and manual.tier == "deep"

        # 9. Crash recovery
        stuck = await store.start_dream_run("light", "crash_sim", status="running")
        pending = await store.start_dream_run("deep", "crash_sim", status="pending")
        recovered = await store.recover_interrupted_dreams()
        assert recovered == 2
        all_runs = {r.id: r for r in await store.list_dream_runs(limit=100)}
        assert all_runs[stuck.id].status == "failed"
        assert all_runs[stuck.id].error_summary == "interrupted on restart"
        assert all_runs[pending.id].status == "failed"
    finally:
        await db.close()


async def test_dream_service_runner_failure_marks_failed_and_keeps_watermark(tmp_path: Path):
    db, store, svc = await _setup(tmp_path)
    try:
        await _seed_session(db, store, "s_err", "失败测试", [("e1", "user", "测试内容", None, 1000)], "e1")

        async def boom(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            raise RuntimeError("simulated llm outage")

        run = await DreamService(store, svc.queries, runner=boom).run_light("s_err")
        assert run is not None
        assert run.status == "failed"
        assert "simulated llm outage" in (run.error_summary or "")
        assert await store.get_watermark("session:s_err") is None
    finally:
        await db.close()


async def test_acting_agent_memory_tools_read_only_and_flag_note(tmp_path: Path):
    db, store, _svc = await _setup(tmp_path)
    try:
        await _seed_session(
            db,
            store,
            "s_act",
            "主Agent工具测试",
            [("ea_1", "user", "最近卧推肩膀有点紧", None, 1000)],
            "ea_1",
        )
        wiki = await store.create_memory(
            topic_key="bench_note",
            kind="constraint",
            title="卧推肩部紧张",
            summary="建议热身肩袖",
            body="大重量卧推前增加弹力带外旋。",
            citations=[
                CitationInput(
                    session_id="s_act",
                    entry_id="ea_1",
                    quote="最近卧推肩膀有点紧",
                    role="user",
                    entry_created_at=1000,
                )
            ],
        )

        # Acting agent only exposes 5 tools (no direct wiki write/delete tools)
        decl_names = {d.name for d in memory_tool_declarations()}
        assert decl_names == {
            "search_sessions",
            "read_session_entries",
            "search_memory",
            "read_memory",
            "flag_memory_note",
        }

        import asyncio

        loop = asyncio.get_running_loop()

        def main_call(coro):
            # Bindings in production are called from a worker thread; use a helper task via simple synchronous stub check
            raise AssertionError("not used directly")

        # Verify sync bridge from worker thread using asyncio.run_coroutine_threadsafe
        def thread_call(coro):
            return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=5)

        ctx = BusinessContext(
            timezone="Asia/Shanghai",
            business_date="2026-12-29",
            session_id="s_act",
            run_id="r_act",
            request_entry_id="ea_1",
            source_entry_id="ea_1",
        )
        tools = bind_memory_tools(store, ctx, thread_call)

        def invoke(name: str, cid: str, raw_args: dict):
            tool = tools[name]
            parsed = tool.arguments.model_validate(raw_args)
            return tool.execute(cid, parsed, None, None)

        def run_tools_in_thread():
            r_sess = invoke("search_sessions", "c1", {"query": "卧推肩膀"})
            r_entries = invoke("read_session_entries", "c2", {"session_id": "s_act", "entry_ids": ["ea_1"]})
            r_mem = invoke("search_memory", "c3", {"query": "肩袖"})
            r_detail = invoke("read_memory", "c4", {"wiki_id": wiki.id, "include_history": True})
            r_bad = invoke("read_memory", "c5", {})
            r_note = invoke("flag_memory_note", "c6", {"hint": "肩部紧张线索", "priority": "high"})
            return r_sess, r_entries, r_mem, r_detail, r_bad, r_note

        r_sess, r_entries, r_mem, r_detail, r_bad, r_note = await asyncio.to_thread(run_tools_in_thread)

        assert json.loads(r_sess.content[0].text)["hits"][0]["entry_id"] == "ea_1"
        assert json.loads(r_entries.content[0].text)["entries"][0]["content"] == "最近卧推肩膀有点紧"
        assert json.loads(r_mem.content[0].text)["hits"][0]["entry"]["id"] == wiki.id
        assert json.loads(r_detail.content[0].text)["memory"]["entry"]["id"] == wiki.id
        assert r_bad.is_error is True
        note_payload = json.loads(r_note.content[0].text)["note"]
        assert note_payload["session_id"] == "s_act"
        assert note_payload["entry_id"] == "ea_1"
        assert note_payload["priority"] == "high"
    finally:
        await db.close()


async def test_memory_http_routes_preview_detail_delete_and_dreams(tmp_path: Path):
    db, store, svc = await _setup(tmp_path)
    try:
        async def runner(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
            if ctx.tier == "deep":
                await _call_tool(
                    tools["dream_create_memory"],
                    {
                        "topic_key": "http_topic",
                        "kind": "preference",
                        "title": "喜欢自由重量",
                        "summary": "偏好杠铃哑铃",
                        "body": "优先安排自由重量动作。",
                        "reason": "http deep test",
                    },
                )
            return DreamRunnerResult(token_usage={"total_tokens": 50})

        dream_svc = DreamService(store, svc.queries, runner=runner)
        scheduler = DreamScheduler(store, dream_svc, svc.queries)

        app = FastAPI()
        app.add_exception_handler(Exception, errors.internal_error)
        app.include_router(memory_routes.router, dependencies=[Depends(check_boundary)])
        app.state.memory = store
        app.state.dream_scheduler = scheduler

        transport = httpx.ASGITransport(app=app)
        headers = {"host": "127.0.0.1:8000"}
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000", headers=headers, timeout=10.0) as client:
            # Trigger deep dream
            resp = await client.post("/api/memory/dream", json={"tier": "deep"})
            assert resp.status_code == 200
            run_data = resp.json()["run"]
            assert run_data["tier"] == "deep" and run_data["status"] == "completed"

            # List dreams
            dreams_resp = await client.get("/api/memory/dreams?limit=10&tier=deep")
            assert dreams_resp.status_code == 200
            assert len(dreams_resp.json()["runs"]) == 1

            # Preview
            prev_resp = await client.get("/api/memory/preview?limit=8")
            assert prev_resp.status_code == 200
            prev = prev_resp.json()
            assert prev["total_active"] == 1
            assert prev["last_dream_at"] is not None
            wid = prev["items"][0]["id"]

            # Detail
            det_resp = await client.get(f"/api/memory/{wid}?include_history=true")
            assert det_resp.status_code == 200
            assert det_resp.json()["entry"]["id"] == wid
            assert len(det_resp.json()["history"]) == 1

            # Supersede then check history
            v2 = await store.supersede_memory(wid, title="自由重量+器械", summary="混合训练", body="结合固定器械。")
            det_v2 = await client.get(f"/api/memory/{v2.id}?include_history=true")
            assert det_v2.status_code == 200
            assert len(det_v2.json()["history"]) == 2

            # Delete
            del_resp = await client.delete(f"/api/memory/{wid}")
            assert del_resp.status_code == 200
            assert del_resp.json() == {"id": wid, "deleted": True}

            # 404 on missing
            assert (await client.get(f"/api/memory/{wid}")).status_code == 404
            assert (await client.delete(f"/api/memory/{wid}")).status_code == 404
    finally:
        await db.close()


async def test_dreamer_reasoning_effort_by_tier_and_noise_prompt(monkeypatch):
    assert LIGHT_DREAMER_REASONING_EFFORT == "low"
    assert DEEP_DREAMER_REASONING_EFFORT == "high"
    assert DREAMER_REASONING_EFFORT == DEEP_DREAMER_REASONING_EFFORT

    # Prompt explicitly enforces skip_noise for one-off events and third-party mentions,
    # and deep cleanup of mistakenly captured noise.
    assert "skip_noise" in DREAMER_SYSTEM_PROMPT
    assert "出差" in DREAMER_SYSTEM_PROMPT and "放纵餐" in DREAMER_SYSTEM_PROMPT
    assert "第三方" in DREAMER_SYSTEM_PROMPT and "我朋友腰疼" in DREAMER_SYSTEM_PROMPT
    assert "dream_delete_memory" in DREAMER_SYSTEM_PROMPT

    deep_init = _build_initial_prompt(DreamContext(run_id="r_d", tier="deep", trigger_reason="manual", session_id=None))
    light_init = _build_initial_prompt(DreamContext(run_id="r_l", tier="light", trigger_reason="manual", session_id="s1"))
    assert "dream_delete_memory" in deep_init
    assert "dream_delete_memory" not in light_init

    monkeypatch.setattr(
        dreamer_mod,
        "load_model_config",
        lambda: ModelConfig(api="openai-completions", base_url="https://example.invalid/v1", model="m", provider="p", api_key="k"),
    )
    monkeypatch.setattr(
        dreamer_mod,
        "resolve_model_spec",
        lambda cfg: ModelSpec(api=cfg.api, provider=cfg.provider, id=cfg.model, base_url=cfg.base_url, context_window=200000, max_tokens=8192),
    )

    seen: list[tuple[str, str | None]] = []
    current_tier = ""

    async def fake_complete(model, context, options):
        seen.append((current_tier, options.get("reasoning_effort")))
        usage = Usage(input=1, output=1, cache_read=0, cache_write=0, total_tokens=2)
        return AssistantMessage(
            role="assistant",
            content=[TextContent(type="text", text="ok")],
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=usage,
            stop_reason="stop",
            timestamp=0,
        )

    monkeypatch.setattr(dreamer_mod, "complete", fake_complete)

    current_tier = "light"
    await dreamer_mod.run_dream_llm(DreamContext(run_id="r_light", tier="light", trigger_reason="test", session_id="s1"), {})
    current_tier = "deep"
    await dreamer_mod.run_dream_llm(DreamContext(run_id="r_deep", tier="deep", trigger_reason="test", session_id=None), {})

    assert seen == [("light", "low"), ("deep", "high")]
