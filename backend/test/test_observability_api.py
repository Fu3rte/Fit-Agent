import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import Depends, FastAPI
from pydantic import TypeAdapter

from app.agent import cache_observation
from app.agent.telemetry import SpanRecord, open_trace_store
from app.ai.messages import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    ThinkingContent,
    Tool,
    ToolCall,
    ToolResultMessage,
    Usage,
    UsageCost,
    UserMessage,
)
from app.application.session.service import SessionService
from app.domain.session.models import (
    BusinessContextSnapshot,
    CompactionEntry,
    RequestContext,
    Session,
    SessionMessageEntry,
    SessionRun,
    build_business_context_entry,
)
from app.infrastructure.persistence.sqlite.database import open_database
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository
from app.interfaces.http_api import errors
from app.interfaces.http_api.contracts import (
    CacheObservationListResponse,
    ContextStreamResponse,
    EntryDetailResponse,
    RunTraceResponse,
    SessionContextResponse,
    SpanDetailResponse,
)
from app.interfaces.http_api.routes import observability
from app.interfaces.http_api.security import check_boundary

_DETAIL_ADAPTER = TypeAdapter(EntryDetailResponse)
_SPAN_DETAIL_ADAPTER = TypeAdapter(SpanDetailResponse)


def _assert_no_key(obj: object, forbidden: set[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert k not in forbidden, f"forbidden key leaked: {k}"
            _assert_no_key(v, forbidden)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_key(item, forbidden)


def _make_test_app(db, service: SessionService, trace_store, secrets: tuple[str, ...]) -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(Exception, errors.internal_error)
    app.include_router(observability.router, dependencies=[Depends(check_boundary)])
    app.state.database = db
    app.state.session_service = service
    app.state.session_queries = service.queries
    app.state.session_entries = service.entries
    app.state.session_runs = service.runs
    app.state.trace_store = trace_store
    app.state.active_secrets = lambda _sid=None: secrets
    return app


def _seed_session_data():
    sid = str(uuid4())
    other_sid = str(uuid4())
    run_id = str(uuid4())
    other_run_id = str(uuid4())
    sys_id = str(uuid4())
    u1_id = str(uuid4())
    a1_id = str(uuid4())
    t1_id = str(uuid4())
    comp_id = str(uuid4())
    biz_id = str(uuid4())
    a2_id = str(uuid4())
    cost = UsageCost(input=0.1, output=0.2, cache_read=0.0, cache_write=0.0, total=0.3)
    tool_decl = Tool(
        name="secret_tool",
        description="Should not be exposed in detail or context",
        parameters={"type": "object", "properties": {}},
    )
    sys_msg = SystemMessage(
        role="system",
        content="BASE_PROMPT",
        sections={"skills": "SKILL_SECTION"},
        tools_added=[tool_decl],
        timestamp=100,
    )
    a1_msg = AssistantMessage(
        role="assistant",
        content=[
            ThinkingContent(type="thinking", thinking="plan", thinking_signature="sig-hidden"),
            ThinkingContent(type="thinking", thinking="SECRET_REDACTED_THINKING", redacted=True),
            TextContent(type="text", text="calling tool", text_signature="text-sig"),
            ToolCall(type="toolCall", id="call-1", name="read_file", arguments={"path": "a.txt"}, thought_signature="tsig", namespace="ns"),
        ],
        api="anthropic-messages",
        provider="anthropic",
        model="claude-test",
        response_model="claude-test-2026",
        response_id="resp-1",
        raw_stop_reason="tool_use",
        stop_reason="toolUse",
        usage=Usage(input=100, output=50, cache_read=20, cache_write=10, cache_write_1h=5, reasoning=12, total_tokens=180, cost=cost),
        timestamp=300,
    )
    t1_msg = ToolResultMessage(
        role="toolResult",
        tool_call_id="call-1",
        tool_name="read_file",
        content=[TextContent(type="text", text="file-content")],
        is_error=False,
        timestamp=350,
    )
    comp_entry = CompactionEntry(
        session_id=sid,
        id=comp_id,
        parent_id=t1_id,
        run_id=run_id,
        type="compaction",
        summary="summary-text",
        first_kept_entry_id=a1_id,
        tokens_before=500,
        usage=Usage(input=40, output=15, cache_read=0, cache_write=0, total_tokens=55, cost=cost),
        system_message=sys_msg,
        details=None,
        created_at=400,
    )
    biz_entry = build_business_context_entry(
        session_id=sid,
        id=biz_id,
        parent_id=comp_id,
        run_id=run_id,
        details=BusinessContextSnapshot(
            mode="snapshot",
            request=RequestContext(timezone="Asia/Shanghai", business_date="2026-12-22", request_entry_id=u1_id),
            message_nodes=[],
            pending_proposals=[],
        ),
        created_at=410,
    )
    a2_msg = AssistantMessage(
        role="assistant",
        content=[TextContent(type="text", text="done")],
        api="anthropic-messages",
        provider="anthropic",
        model="claude-test",
        stop_reason="stop",
        usage=Usage(input=60, output=20, cache_read=10, cache_write=0, total_tokens=90, cost=cost),
        timestamp=450,
    )
    return {
        "sid": sid, "other_sid": other_sid, "run_id": run_id, "other_run_id": other_run_id,
        "sys_id": sys_id, "u1_id": u1_id, "a1_id": a1_id, "t1_id": t1_id,
        "comp_id": comp_id, "biz_id": biz_id, "a2_id": a2_id,
        "sys_msg": sys_msg, "a1_msg": a1_msg, "t1_msg": t1_msg, "comp_entry": comp_entry,
        "biz_entry": biz_entry, "a2_msg": a2_msg,
    }


def test_observability_endpoints_and_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FIT_AGENT_COMPACTION_RESERVE_TOKENS", "12345")
    monkeypatch.setenv("FIT_AGENT_COMPACTION_KEEP_RECENT_TOKENS", "6789")
    obs_dir = tmp_path / "cache-observation"
    obs_dir.mkdir()
    monkeypatch.setattr(cache_observation, "observation_directory", lambda: obs_dir)

    data = _seed_session_data()
    sid, other_sid, run_id, other_run_id = data["sid"], data["other_sid"], data["run_id"], data["other_run_id"]
    secret_val = "SK-ULTRA-SECRET-999"

    async def run_all():
        db = await open_database(tmp_path / "fit-agent.db")
        trace_store = await open_trace_store(tmp_path / "trace.db")
        try:
            repo = SqliteSessionRepository(db)
            service = SessionService(repo)
            async with repo.transaction():
                await repo.defer_foreign_keys()
                await repo.insert_session(Session(id=sid, title="obs-session", active_leaf_id=None, created_at=100, updated_at=100))
                await repo.insert_session(Session(id=other_sid, title="other-session", active_leaf_id=None, created_at=100, updated_at=100))
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=data["sys_id"], parent_id=None, run_id=None, type="message", messages=[data["sys_msg"]], created_at=100))
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=data["u1_id"], parent_id=data["sys_id"], run_id=run_id, type="message", messages=[UserMessage(role="user", content="hello", timestamp=200)], created_at=200))
                await repo.insert_run(SessionRun(session_id=sid, id=run_id, request_entry_id=data["u1_id"], last_entry_id=None, status="running", started_at=200, finished_at=None, error_code=None, error_message=None, stop_reason=None))
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=data["a1_id"], parent_id=data["u1_id"], run_id=run_id, type="message", messages=[data["a1_msg"]], created_at=300))
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=data["t1_id"], parent_id=data["a1_id"], run_id=run_id, type="message", messages=[data["t1_msg"]], created_at=350))
                await repo.insert_entry(data["comp_entry"])
                await repo.insert_entry(data["biz_entry"])
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=data["a2_id"], parent_id=data["biz_id"], run_id=run_id, type="message", messages=[data["a2_msg"]], created_at=450))
                await repo.update_run(SessionRun(session_id=sid, id=run_id, request_entry_id=data["u1_id"], last_entry_id=data["a2_id"], status="completed", started_at=200, finished_at=500, error_code=None, error_message=None, stop_reason=None, stop_diagnostic="worker_stuck"))
                await repo.update_session(Session(id=sid, title="obs-session", active_leaf_id=data["a2_id"], created_at=100, updated_at=450))

                other_u = str(uuid4())
                await repo.insert_entry(SessionMessageEntry(session_id=other_sid, id=other_u, parent_id=None, run_id=other_run_id, type="message", messages=[UserMessage(role="user", content="x", timestamp=200)], created_at=200))
                await repo.insert_run(SessionRun(session_id=other_sid, id=other_run_id, request_entry_id=other_u, last_entry_id=None, status="completed", started_at=200, finished_at=210, error_code=None, error_message=None, stop_reason=None))

            trace_id = uuid4().hex
            op_id = str(uuid4())
            await trace_store.save([
                SpanRecord(trace_id=trace_id, span_id=1, parent_span_id=None, session_id=sid, run_id=run_id, operation_id=op_id, name="agent_run", started_at=200, finished_at=500, duration_ms=300.0, status="completed", error_code=None, attributes={"context_window": 128000, "turn_count": 1}),
                SpanRecord(trace_id=trace_id, span_id=2, parent_span_id=1, session_id=sid, run_id=run_id, operation_id=op_id, name="compaction", started_at=390, finished_at=400, duration_ms=10.0, status="completed", error_code=None, attributes={"compaction_id": data["comp_id"], "reason": "threshold", "tokens_before": 500, "tokens_after": 120, "summarized_entry_count": 1}),
                SpanRecord(trace_id=trace_id, span_id=3, parent_span_id=1, session_id=sid, run_id=run_id, operation_id=op_id, name="tool", started_at=310, finished_at=350, duration_ms=40.0, status="completed", error_code=None, attributes={"tool_call_id": "call-secret", "tool_name": f"leak-{secret_val}", "execution_mode": "sequential", "is_error": False}),
            ], now_ms=1000)

            obs_lines = [
                {
                    "observation_id": "obs-1", "recorded_at": 300, "api": "anthropic-messages",
                    "provider": "anthropic", "model": "claude-test",
                    "endpoint": "https://user:pass@api.example.com/custom-tenant/v1/messages?api_key=abc#frag",
                    "session_id": sid, "run_id": run_id, "message_id": data["a1_id"], "compaction_id": None,
                    "call_kind": "normal", "call_index": 1, "category": "first",
                    "system_hash": "sh", "tools_hash": "th", "message_fingerprints": ["fp1", "fp2"],
                    "first_difference_index": None, "known_events": [], "status": "stop",
                    "input_tokens": 100, "cache_read_tokens": 20, "cache_write_tokens": 10, "output_tokens": 50,
                    "failure": None, "attempt_index": 2, "backoff_delay_ms": 250.5,
                },
                {
                    "observation_id": "obs-secret", "recorded_at": 310, "api": "anthropic-messages",
                    "provider": "anthropic", "model": secret_val,
                    "endpoint": "https://api.example.com/v1/messages",
                    "session_id": sid, "run_id": run_id, "message_id": data["a1_id"], "compaction_id": None,
                    "call_kind": "normal", "call_index": 2, "category": "append",
                    "system_hash": "sh", "tools_hash": "th", "message_fingerprints": ["fp1"],
                    "first_difference_index": 0, "known_events": [], "status": "failed",
                },
            ]
            (obs_dir / f"{sid}.jsonl").write_text("\n".join(json.dumps(x) for x in obs_lines) + "\n", encoding="utf-8")

            app = _make_test_app(db, service, trace_store, (secret_val,))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000", timeout=10.0) as client:
                # 1. /context
                r_ctx = await client.get(f"/api/sessions/{sid}/context")
                assert r_ctx.status_code == 200 and r_ctx.headers["cache-control"] == "no-store"
                ctx_json = r_ctx.json()
                ctx = SessionContextResponse.model_validate(ctx_json)
                assert ctx.system_prompt is not None
                assert ctx.system_prompt.content == "BASE_PROMPT"
                assert ctx.system_prompt.sections == {"skills": "SKILL_SECTION"}
                assert ctx.breakdown.reserve_tokens == 12345
                assert ctx.breakdown.keep_recent_tokens == 6789
                assert ctx.breakdown.instructions_and_tools_tokens + ctx.breakdown.conversation_tokens == ctx.breakdown.used_tokens
                assert ctx.usage.total_tokens == 180 + 55 + 90
                assert ctx.usage.reasoning == 12
                assert ctx.usage.cache_write_1h == 5
                assert ctx.usage.compaction_call_count == 1
                assert ctx.latest_compaction is not None and ctx.latest_compaction.tokens_after == 120 and ctx.latest_compaction.reason == "threshold"
                _assert_no_key(ctx_json, {"cost", "tools_added", "details"})

                # 2. /cache-observations
                r_obs = await client.get(f"/api/sessions/{sid}/cache-observations")
                assert r_obs.status_code == 200 and r_obs.headers["cache-control"] == "no-store"
                obs_json = r_obs.json()
                obs_resp = CacheObservationListResponse.model_validate(obs_json)
                assert len(obs_resp.observations) == 1
                item = obs_resp.observations[0]
                assert item.endpoint == "https://api.example.com/[redacted]/v1/messages"
                assert item.message_count == 2
                assert item.attempt_index == 2
                assert item.backoff_delay_ms == 250.5
                _assert_no_key(obs_json, {"message_fingerprints", "cost"})
                assert (await client.get(f"/api/sessions/{sid}/cache-observations?run_id={other_run_id}")).status_code == 404

                # 3. /runs/{run_id}/trace (with trace_store)
                r_tr = await client.get(f"/api/sessions/{sid}/runs/{run_id}/trace")
                assert r_tr.status_code == 200 and r_tr.headers["cache-control"] == "no-store"
                tr_json = r_tr.json()
                tr_resp = RunTraceResponse.model_validate(tr_json)
                assert tr_resp.trace_available is True
                assert tr_resp.run.stop_diagnostic == "worker_stuck"
                assert [s.name for s in tr_resp.spans] == ["agent_run", "compaction"]
                assert tr_resp.usage.total_tokens == 180 + 55 + 90
                assert tr_resp.compactions[0].tokens_after == 120
                _assert_no_key(tr_json, {"cost", "client_attempt", "retrieval"})

                # /trace degrades cleanly without trace_store
                app.state.trace_store = None
                r_tr_empty = await client.get(f"/api/sessions/{sid}/runs/{run_id}/trace")
                assert r_tr_empty.status_code == 200
                tr_empty = RunTraceResponse.model_validate(r_tr_empty.json())
                assert tr_empty.trace_available is False and tr_empty.spans == []
                assert tr_empty.usage.total_tokens == 180 + 55 + 90
                assert tr_empty.compactions[0].tokens_after is None
                app.state.trace_store = trace_store

                # 4. /entries/{entry_id}/detail
                r_asst = await client.get(f"/api/sessions/{sid}/entries/{data['a1_id']}/detail")
                assert r_asst.status_code == 200
                asst_json = r_asst.json()
                asst = _DETAIL_ADAPTER.validate_python(asst_json)
                assert asst.detail_type == "assistant" and asst.response_id == "resp-1" and asst.raw_stop_reason == "tool_use"
                assert asst.usage is not None and asst.usage.reasoning == 12 and asst.usage.cache_write_1h == 5
                assert all(b.type != "thinking" or "SECRET_REDACTED" not in b.thinking for b in asst.content)
                _assert_no_key(asst_json, {"cost", "thinking_signature", "text_signature", "thought_signature", "namespace", "redacted"})

                r_tr_msg = await client.get(f"/api/sessions/{sid}/entries/{data['t1_id']}/detail")
                assert r_tr_msg.status_code == 200
                assert _DETAIL_ADAPTER.validate_python(r_tr_msg.json()).detail_type == "toolResult"

                r_sys = await client.get(f"/api/sessions/{sid}/entries/{data['sys_id']}/detail")
                assert r_sys.status_code == 200
                sys_json = r_sys.json()
                sys_d = _DETAIL_ADAPTER.validate_python(sys_json)
                assert sys_d.detail_type == "system" and sys_d.content == "BASE_PROMPT" and sys_d.sections == {"skills": "SKILL_SECTION"}
                _assert_no_key(sys_json, {"tools_added"})

                r_comp = await client.get(f"/api/sessions/{sid}/entries/{data['comp_id']}/detail")
                assert r_comp.status_code == 200
                comp_json = r_comp.json()
                comp_d = _DETAIL_ADAPTER.validate_python(comp_json)
                assert comp_d.detail_type == "compaction" and comp_d.tokens_after == 120 and comp_d.reason == "threshold"
                assert comp_d.summarized_entry_ids == [data["u1_id"]] and comp_d.summarized_entry_count == 1
                assert comp_d.system_prompt == "BASE_PROMPT"
                _assert_no_key(comp_json, {"cost", "tools_added", "details"})

                r_biz = await client.get(f"/api/sessions/{sid}/entries/{data['biz_id']}/detail")
                assert r_biz.status_code == 200
                biz_json = r_biz.json()
                biz_d = _DETAIL_ADAPTER.validate_python(biz_json)
                assert biz_d.detail_type == "custom_message" and biz_d.custom_type == "business_context" and biz_d.display is False
                _assert_no_key(biz_json, {"details", "content"})

                # 404 cases
                unknown = str(uuid4())
                assert (await client.get(f"/api/sessions/{unknown}/context")).status_code == 404
                assert (await client.get(f"/api/sessions/{unknown}/cache-observations")).status_code == 404
                assert (await client.get(f"/api/sessions/{sid}/runs/{other_run_id}/trace")).status_code == 404
                assert (await client.get(f"/api/sessions/{sid}/runs/{unknown}/trace")).status_code == 404
                assert (await client.get(f"/api/sessions/{other_sid}/entries/{data['a1_id']}/detail")).status_code == 404
                assert (await client.get(f"/api/sessions/{sid}/entries/{unknown}/detail")).status_code == 404

                # 422 credential_detected when entry itself leaks secret
                leak_id = str(uuid4())
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=leak_id, parent_id=data["a2_id"], run_id=run_id, type="message", messages=[ToolResultMessage(role="toolResult", tool_call_id="call-leak", tool_name="t", content=[TextContent(type="text", text=f"bad {secret_val}")], is_error=True, timestamp=460)], created_at=460))
                r_leak = await client.get(f"/api/sessions/{sid}/entries/{leak_id}/detail")
                assert r_leak.status_code == 422 and r_leak.json()["detail"]["code"] == "credential_detected"
        finally:
            await trace_store.close()
            await db.close()

    asyncio.run(run_all())


def test_context_stream_and_span_detail(tmp_path: Path):
    data = _seed_session_data()
    sid, other_sid, run_id, other_run_id = data["sid"], data["other_sid"], data["run_id"], data["other_run_id"]
    secret_val = "SK-STREAM-SECRET-777"

    async def run_all():
        db = await open_database(tmp_path / "fit-agent.db")
        trace_store = await open_trace_store(tmp_path / "trace.db")
        try:
            repo = SqliteSessionRepository(db)
            service = SessionService(repo)
            async with repo.transaction():
                await repo.defer_foreign_keys()
                await repo.insert_session(Session(id=sid, title="stream-session", active_leaf_id=None, created_at=100, updated_at=100))
                await repo.insert_session(Session(id=other_sid, title="other-session", active_leaf_id=None, created_at=100, updated_at=100))
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=data["sys_id"], parent_id=None, run_id=None, type="message", messages=[data["sys_msg"]], created_at=100))
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=data["u1_id"], parent_id=data["sys_id"], run_id=run_id, type="message", messages=[UserMessage(role="user", content="hello", timestamp=200)], created_at=200))
                await repo.insert_run(SessionRun(session_id=sid, id=run_id, request_entry_id=data["u1_id"], last_entry_id=None, status="running", started_at=200, finished_at=None, error_code=None, error_message=None, stop_reason=None))
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=data["a1_id"], parent_id=data["u1_id"], run_id=run_id, type="message", messages=[data["a1_msg"]], created_at=300))
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=data["t1_id"], parent_id=data["a1_id"], run_id=run_id, type="message", messages=[data["t1_msg"]], created_at=350))
                await repo.update_session(Session(id=sid, title="stream-session", active_leaf_id=data["t1_id"], created_at=100, updated_at=350))

                other_u = str(uuid4())
                await repo.insert_entry(SessionMessageEntry(session_id=other_sid, id=other_u, parent_id=None, run_id=other_run_id, type="message", messages=[UserMessage(role="user", content="x", timestamp=200)], created_at=200))
                await repo.insert_run(SessionRun(session_id=other_sid, id=other_run_id, request_entry_id=other_u, last_entry_id=None, status="completed", started_at=200, finished_at=210, error_code=None, error_message=None, stop_reason=None))

            app = _make_test_app(db, service, trace_store, (secret_val,))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000", timeout=10.0) as client:
                # 1. /context-stream before compaction
                r_pre = await client.get(f"/api/sessions/{sid}/context-stream")
                assert r_pre.status_code == 200 and r_pre.headers["cache-control"] == "no-store"
                pre_json = r_pre.json()
                pre = ContextStreamResponse.model_validate(pre_json)
                assert [i.index for i in pre.items] == [1, 2, 3, 4, 5]
                assert [i.kind for i in pre.items] == ["system", "tools", "user", "assistant", "toolResult"]
                assert pre.items[0].role == "system" and pre.items[0].title == "system_prompt"
                assert pre.items[0].content == "BASE_PROMPT\n\nSKILL_SECTION"
                assert pre.items[0].entry_id == data["sys_id"] and pre.items[0].created_at == 100
                assert pre.items[1].role == "system" and pre.items[1].title == "tools" and pre.items[1].entry_id is None
                assert pre.items[1].tools is not None and pre.items[1].tools[0].name == "secret_tool"
                assert pre.items[2].content == "hello"
                assert pre.items[3].blocks is not None and [b.type for b in pre.items[3].blocks] == ["text", "tool_call"]
                assert pre.items[4].tool_call_id == "call-1" and pre.items[4].content == "file-content"
                _assert_no_key(pre_json, {"cost", "thinking_signature", "redacted", "text_signature", "thought_signature", "namespace"})
                assert "SECRET_REDACTED_THINKING" not in r_pre.text

                # Add compaction, business context, and final assistant message
                async with repo.transaction():
                    await repo.insert_entry(data["comp_entry"])
                    await repo.insert_entry(data["biz_entry"])
                    await repo.insert_entry(SessionMessageEntry(session_id=sid, id=data["a2_id"], parent_id=data["biz_id"], run_id=run_id, type="message", messages=[data["a2_msg"]], created_at=450))
                    await repo.update_run(SessionRun(session_id=sid, id=run_id, request_entry_id=data["u1_id"], last_entry_id=data["a2_id"], status="completed", started_at=200, finished_at=500, error_code=None, error_message=None, stop_reason=None))
                    await repo.update_session(Session(id=sid, title="stream-session", active_leaf_id=data["a2_id"], created_at=100, updated_at=450))

                # 2. /context-stream after compaction
                r_post = await client.get(f"/api/sessions/{sid}/context-stream")
                assert r_post.status_code == 200 and r_post.headers["cache-control"] == "no-store"
                post_json = r_post.json()
                post = ContextStreamResponse.model_validate(post_json)
                assert [i.index for i in post.items] == [1, 2, 3, 4, 5, 6, 7]
                assert [i.kind for i in post.items] == ["system", "tools", "compaction", "assistant", "toolResult", "custom_message", "assistant"]
                assert post.items[2].tokens_before == 500 and post.items[2].first_kept_entry_id == data["a1_id"]
                assert "summary-text" in post.items[2].content
                assert post.items[5].custom_type == "business_context" and "business_context" in post.items[5].content
                assert post.items[6].content == "done"
                _assert_no_key(post_json, {"cost", "thinking_signature", "redacted", "text_signature", "thought_signature", "namespace"})
                assert "SECRET_REDACTED_THINKING" not in r_post.text

                # Seed spans for span detail tests
                trace_id = uuid4().hex
                op_id = str(uuid4())
                await trace_store.save([
                    SpanRecord(trace_id=trace_id, span_id=1, parent_span_id=None, session_id=sid, run_id=run_id, operation_id=op_id, name="agent_run", started_at=200, finished_at=500, duration_ms=300.0, status="completed", error_code=None, attributes={"context_window": 128000, "turn_count": 2}),
                    SpanRecord(trace_id=trace_id, span_id=2, parent_span_id=1, session_id=sid, run_id=run_id, operation_id=op_id, name="model", started_at=210, finished_at=300, duration_ms=90.0, status="completed", error_code=None, attributes={"provider": "anthropic", "model": "claude-test", "call_kind": "normal", "stop_reason": "toolUse", "input_tokens": 100, "output_tokens": 50, "total_tokens": 180}),
                    SpanRecord(trace_id=trace_id, span_id=3, parent_span_id=1, session_id=sid, run_id=run_id, operation_id=op_id, name="tool", started_at=310, finished_at=350, duration_ms=40.0, status="completed", error_code=None, attributes={"tool_call_id": "call-1", "tool_name": "read_file", "execution_ms": 12.5, "postprocess_ms": 1.5, "is_error": False}),
                    SpanRecord(trace_id=trace_id, span_id=4, parent_span_id=1, session_id=sid, run_id=run_id, operation_id=op_id, name="compaction", started_at=390, finished_at=400, duration_ms=10.0, status="completed", error_code=None, attributes={"compaction_id": data["comp_id"], "reason": "threshold", "tokens_before": 500, "tokens_after": 120, "summarized_entry_count": 1}),
                    SpanRecord(trace_id=trace_id, span_id=5, parent_span_id=1, session_id=sid, run_id=run_id, operation_id=op_id, name="model", started_at=415, finished_at=450, duration_ms=35.0, status="completed", error_code=None, attributes={"provider": "anthropic", "model": "claude-test", "response_model": "claude-test-2026", "call_kind": "normal", "message_id": data["a2_id"], "stop_reason": "stop", "raw_stop_reason": "end_turn", "first_text_ms": 8.5, "input_tokens": 60, "output_tokens": 20, "total_tokens": 90}),
                ], now_ms=1000)

                # 3a. model span matched by run_order (excludes thinking in output!)
                r_m1 = await client.get(f"/api/sessions/{sid}/runs/{run_id}/spans/2/detail")
                assert r_m1.status_code == 200 and r_m1.headers["cache-control"] == "no-store"
                m1_json = r_m1.json()
                m1 = _SPAN_DETAIL_ADAPTER.validate_python(m1_json)
                assert m1.span_name == "model" and m1.matched_by == "run_order" and m1.entry_id == data["a1_id"]
                assert [i.kind for i in m1.input_messages] == ["system", "tools", "user"]
                assert m1.output_message is not None and m1.output_message.text == "calling tool"
                assert [b.type for b in m1.output_message.content] == ["text", "tool_call"]
                assert "SECRET_REDACTED_THINKING" not in r_m1.text
                assert "plan" not in json.dumps(m1.output_message.model_dump())
                _assert_no_key(m1_json, {"cost", "thinking_signature", "redacted"})

                # 3b. model span matched by entry_id (input_messages also excludes thinking!)
                r_m2 = await client.get(f"/api/sessions/{sid}/runs/{run_id}/spans/5/detail")
                assert r_m2.status_code == 200
                m2_json = r_m2.json()
                m2 = _SPAN_DETAIL_ADAPTER.validate_python(m2_json)
                assert m2.span_name == "model" and m2.matched_by == "entry_id"
                assert m2.model == "claude-test" and m2.response_model == "claude-test-2026"
                assert m2.stop_reason == "stop" and m2.raw_stop_reason == "end_turn"
                assert m2.first_text_ms == 8.5 and m2.input_tokens == 60 and m2.output_tokens == 20 and m2.total_tokens == 90
                assert [i.kind for i in m2.input_messages] == ["system", "tools", "compaction", "assistant", "toolResult", "custom_message"]
                assert m2.output_message is not None and m2.output_message.text == "done"
                assert "SECRET_REDACTED_THINKING" not in r_m2.text
                _assert_no_key(m2_json, {"cost", "thinking_signature", "redacted"})

                # 3c. tool span detail
                r_tool = await client.get(f"/api/sessions/{sid}/runs/{run_id}/spans/3/detail")
                assert r_tool.status_code == 200
                t_json = r_tool.json()
                td = _SPAN_DETAIL_ADAPTER.validate_python(t_json)
                assert td.span_name == "tool" and td.tool_name == "read_file" and td.tool_call_id == "call-1"
                assert td.execution_ms == 12.5 and td.postprocess_ms == 1.5 and td.is_error is False and td.error_code is None
                assert td.arguments == {"path": "a.txt"} and td.output == "file-content"
                _assert_no_key(t_json, {"cost", "thinking_signature", "redacted"})

                # 3d. compaction span detail
                r_comp = await client.get(f"/api/sessions/{sid}/runs/{run_id}/spans/4/detail")
                assert r_comp.status_code == 200
                c_json = r_comp.json()
                cd = _SPAN_DETAIL_ADAPTER.validate_python(c_json)
                assert cd.span_name == "compaction" and cd.reason == "threshold"
                assert cd.tokens_before == 500 and cd.tokens_after == 120 and cd.summarized_entry_count == 1
                assert cd.first_kept_entry_id == data["a1_id"] and cd.summary == "summary-text"

                # Unsupported span name (agent_run) -> 409
                assert (await client.get(f"/api/sessions/{sid}/runs/{run_id}/spans/1/detail")).status_code == 409

                # 404 isolation
                unknown = str(uuid4())
                assert (await client.get(f"/api/sessions/{unknown}/context-stream")).status_code == 404
                assert (await client.get(f"/api/sessions/{sid}/runs/{other_run_id}/spans/2/detail")).status_code == 404
                assert (await client.get(f"/api/sessions/{other_sid}/runs/{run_id}/spans/2/detail")).status_code == 404
                assert (await client.get(f"/api/sessions/{sid}/runs/{run_id}/spans/999/detail")).status_code == 404

                # Missing trace_store -> 404
                app.state.trace_store = None
                assert (await client.get(f"/api/sessions/{sid}/runs/{run_id}/spans/2/detail")).status_code == 404
                app.state.trace_store = trace_store

                # 422 credential_detected on context-stream
                leak_id = str(uuid4())
                await repo.insert_entry(SessionMessageEntry(session_id=sid, id=leak_id, parent_id=data["a2_id"], run_id=run_id, type="message", messages=[UserMessage(role="user", content=f"oops {secret_val}", timestamp=460)], created_at=460))
                await repo.update_session(Session(id=sid, title="stream-session", active_leaf_id=leak_id, created_at=100, updated_at=460))
                r_leak = await client.get(f"/api/sessions/{sid}/context-stream")
                assert r_leak.status_code == 422 and r_leak.json()["detail"]["code"] == "credential_detected"
        finally:
            await trace_store.close()
            await db.close()

    asyncio.run(run_all())
