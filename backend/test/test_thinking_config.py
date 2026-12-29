import asyncio
import json
from concurrent.futures import CancelledError as FutureCancelledError

import httpx
import pytest
from pydantic import ValidationError

from app import model_config
from app.agent import agent_loop, compaction, diagnostic
from app.agent.budget import RequestBudget
from app.agent.config import AgentLoopConfig
from app.agent.telemetry import TraceSpan
from app.ai import messages as M
from app.ai.api.anthropic_messages import to_anthropic_request
from app.ai.api.openai_completions import to_openai_request
from app.ai.model_capabilities import (
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_MAX_TOKENS,
    resolve_model_spec,
)
from app.ai.stream import AssistantResponse
from app.ai.types import (
    CONTEXT_WINDOW_PRESETS,
    DREAMER_REASONING_EFFORT,
    MAX_TOKENS_PRESETS,
    ModelSpec,
)
from app.application.memory import dreamer
from app.application.session.service import SessionService
from app.infrastructure.persistence.sqlite.database import open_database
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository
from app.interfaces.http import app
from app.interfaces.http_api.contracts import ProviderWriteBody
from app.interfaces.http_api.routes import observability as observability_route


def _messages() -> list[M.Message]:
    return [M.UserMessage(role="user", content="hello", timestamp=0)]


def _done_response(api: str, model: ModelSpec, content: list | None = None, stop_reason: str = "stop", *, emit_toolcall: bool = False) -> AssistantResponse:
    usage = M.Usage(input=1, output=1, cache_read=0, cache_write=0, total_tokens=2)
    final_content = content if content is not None else [M.TextContent(type="text", text="ok")]
    msg = M.AssistantMessage(
        role="assistant",
        content=final_content,
        api=api, provider=model.provider, model=model.id, usage=usage, stop_reason=stop_reason, timestamp=0,
    )
    partial = msg.model_copy(update={"content": [], "stop_reason": "pending", "usage": None})
    async def gen():
        yield {"type": "start", "partial": partial}
        if emit_toolcall:
            tc = final_content[0]
            yield {"type": "toolcall_start", "content_index": 0, "partial": partial}
            yield {"type": "toolcall_end", "content_index": 0, "tool_call": tc, "partial": partial}
        yield {"type": "done", "reason": stop_reason, "message": msg}
    return AssistantResponse(gen())


@pytest.mark.parametrize("level", ["low", "medium", "high"])
def test_resolve_model_spec_and_openai_request_forward_thinking(level):
    cfg = model_config.ModelConfig(
        api="openai-completions", base_url="https://example.invalid/v1",
        model="unknown-model-for-default-cap", provider="example", api_key="k", thinking=level,
    )
    spec = resolve_model_spec(cfg)
    assert spec.thinking == level
    assert spec.max_tokens == DEFAULT_MAX_TOKENS == 65536
    req = to_openai_request(_messages(), spec, {"api_key": "k", "reasoning_effort": spec.thinking})
    assert req["reasoning_effort"] == level


def test_openai_request_omits_reasoning_effort_when_none():
    spec = ModelSpec(api="openai-completions", provider="p", id="m", base_url="https://example.invalid/v1", context_window=128000, max_tokens=65536)
    req = to_openai_request(_messages(), spec, {"api_key": "k", "reasoning_effort": None})
    assert "reasoning_effort" not in req


@pytest.mark.parametrize("level,expected_budget", [("low", 2048), ("medium", 8192), ("high", 16384)])
def test_anthropic_request_thinking_budgets_and_temperature(level, expected_budget):
    spec = ModelSpec(api="anthropic-messages", provider="anthropic", id="claude", base_url="https://api.anthropic.com", context_window=200000, max_tokens=65536, thinking=level)
    req = to_anthropic_request(_messages(), spec, {"api_key": "k", "max_tokens": 32768, "temperature": 0.3, "reasoning_effort": level})
    assert req["thinking"] == {"type": "enabled", "budget_tokens": expected_budget}
    assert "temperature" not in req


def test_anthropic_request_skips_thinking_when_max_tokens_at_or_below_1024():
    spec = ModelSpec(api="anthropic-messages", provider="anthropic", id="claude", base_url="https://api.anthropic.com", context_window=200000, max_tokens=65536, thinking="high")
    req = to_anthropic_request(_messages(), spec, {"api_key": "k", "max_tokens": 1024, "temperature": 0.5, "reasoning_effort": "high"})
    assert "thinking" not in req
    assert req["temperature"] == 0.5


def test_storage_legacy_compat_roundtrip_and_invalid_thinking(tmp_path, monkeypatch):
    monkeypatch.setattr(model_config, "DATA_ROOT", tmp_path)
    legacy = {"api": "openai-completions", "base_url": "https://example.invalid/v1", "model": "legacy-m", "provider": "legacy-p"}
    (tmp_path / "models.json").write_text(json.dumps(legacy), encoding="utf-8")
    (tmp_path / "auth.json").write_text(json.dumps({"api_key": "secret"}), encoding="utf-8")
    assert model_config.load_provider_status().thinking == "high"
    loaded = model_config.load_model_config()
    assert loaded.thinking == "high"

    saved = model_config.save_provider(
        api="openai-completions", base_url="https://example.invalid/v1",
        model="m", provider="p", api_key="secret", thinking="low",
    )
    assert saved.thinking == "low"
    reloaded = model_config.load_model_config()
    assert reloaded.thinking == "low"
    assert model_config.save_provider(**reloaded.model_dump()).thinking == "low"

    for bad in ("max", None, 1):
        (tmp_path / "models.json").write_text(json.dumps({**legacy, "thinking": bad}), encoding="utf-8")
        with pytest.raises(model_config.ModelConfigError):
            model_config.load_provider_status()
        with pytest.raises(model_config.ModelConfigError):
            model_config.load_model_config()


@pytest.mark.parametrize("spec_max_tokens,expected_max", [(32000, 32000), (65536, 65536), (131072, 131072)])
def test_agent_loop_forwards_thinking_and_max_tokens(spec_max_tokens, expected_max):
    seen: list[dict] = []
    cfg = model_config.ModelConfig(
        api="openai-completions", base_url="https://example.invalid/v1",
        model="m", provider="p", api_key="k", thinking="medium",
    )
    spec = ModelSpec(api=cfg.api, provider=cfg.provider, id=cfg.model, base_url=cfg.base_url, context_window=200000, max_tokens=spec_max_tokens, thinking="medium")
    def fake_stream(model, context, options):
        seen.append(dict(options))
        return _done_response(model.api, model)
    async def noop_emit(event):
        pass
    loop_cfg = AgentLoopConfig(model=cfg, max_turns=2, model_spec=spec, request_budget=RequestBudget())
    asyncio.run(agent_loop.stream_assistant_response({"messages": _messages(), "tools": {}}, loop_cfg, None, "node-1", noop_emit, fake_stream, TraceSpan()))
    assert len(seen) == 1
    assert seen[0]["reasoning_effort"] == "medium"
    assert seen[0]["max_tokens"] == expected_max


def test_compaction_forwards_model_thinking(monkeypatch):
    seen: list[dict] = []
    spec = ModelSpec(api="openai-completions", provider="p", id="m", base_url="https://example.invalid/v1", context_window=200000, max_tokens=65536, thinking="low")
    async def fake_complete(model, context, options):
        seen.append(dict(options))
        usage = M.Usage(input=1, output=1, cache_read=0, cache_write=0, total_tokens=2)
        return M.AssistantMessage(role="assistant", content=[M.TextContent(type="text", text="summary")], api=model.api, provider=model.provider, model=model.id, usage=usage, stop_reason="stop", timestamp=0)
    monkeypatch.setattr(compaction, "complete", fake_complete)
    prep = compaction.CompactionPreparation(
        first_kept_entry_id="e-1", messages_to_summarize=_messages(), turn_prefix_messages=[],
        is_split_turn=False, tokens_before=100, previous_summary=None, attachments=[],
    )
    asyncio.run(compaction.generate_compaction_summary(prep, spec, api_key="k", budget=RequestBudget()))
    assert len(seen) == 1
    assert seen[0]["reasoning_effort"] == "low"


@pytest.mark.parametrize("spec_max_tokens,expected_max", [(4096, 4096), (8192, 8192), (65536, 17408), (131072, 17408)])
def test_diagnostic_forwards_thinking_and_bounds_max_tokens(monkeypatch, spec_max_tokens, expected_max):
    seen: list[dict] = []
    seen_cfgs: list[model_config.ModelConfig] = []
    def fake_resolve(cfg):
        seen_cfgs.append(cfg)
        return ModelSpec(api=cfg.api, provider=cfg.provider, id=cfg.model, base_url=cfg.base_url, context_window=cfg.context_window or 200000, max_tokens=spec_max_tokens, thinking=cfg.thinking)
    monkeypatch.setattr(diagnostic, "resolve_model_spec", fake_resolve)
    def fake_stream(model, context, options):
        seen.append({"model_thinking": model.thinking, "options": dict(options)})
        return _done_response(model.api, model, content=[M.ToolCall(type="toolCall", id="c1", name=diagnostic.DIAGNOSTIC_TOOL_NAME, arguments={"token": diagnostic.DIAGNOSTIC_TOKEN})], stop_reason="toolUse", emit_toolcall=True)
    monkeypatch.setattr(diagnostic, "stream", fake_stream)
    res = asyncio.run(diagnostic.run_diagnostic(api="openai-completions", base_url="https://example.invalid/v1", model="m", provider="p", api_key="k", thinking="medium", max_tokens=32768, context_window=262144))
    assert res["ok"] is True
    assert seen_cfgs[0].max_tokens == 32768
    assert seen_cfgs[0].context_window == 262144
    assert seen[0]["model_thinking"] == "medium"
    assert seen[0]["options"]["reasoning_effort"] == "medium"
    assert seen[0]["options"]["max_tokens"] == expected_max


def test_dreamer_forwards_spec_max_tokens_and_falls_back_high_low_none_across_turns(monkeypatch):
    monkeypatch.setattr(dreamer, "load_model_config", lambda: model_config.ModelConfig(api="openai-completions", base_url="https://example.invalid/v1", model="m", provider="p", api_key="k", thinking="low"))
    monkeypatch.setattr(dreamer, "resolve_model_spec", lambda cfg: ModelSpec(api=cfg.api, provider=cfg.provider, id=cfg.model, base_url=cfg.base_url, context_window=200000, max_tokens=131072, thinking=cfg.thinking))
    calls: list[dict] = []
    async def fake_complete(model, context, options):
        calls.append(dict(options))
        if len(calls) <= 2:
            raise RuntimeError(f"unsupported-{len(calls)}")
        usage = M.Usage(input=1, output=1, cache_read=0, cache_write=0, total_tokens=2)
        if len(calls) == 3:
            return M.AssistantMessage(role="assistant", content=[M.ToolCall(type="toolCall", id="t1", name="unknown_tool", arguments={})], api=model.api, provider=model.provider, model=model.id, usage=usage, stop_reason="toolUse", timestamp=0)
        return M.AssistantMessage(role="assistant", content=[M.TextContent(type="text", text="done")], api=model.api, provider=model.provider, model=model.id, usage=usage, stop_reason="stop", timestamp=0)
    monkeypatch.setattr(dreamer, "complete", fake_complete)
    ctx = dreamer.DreamContext(run_id="r1", tier="light", trigger_reason="test", session_id="s1")
    asyncio.run(dreamer.run_dream_llm(ctx, {}))
    assert [c.get("reasoning_effort", "<OMITTED>") for c in calls] == [DREAMER_REASONING_EFFORT, "low", "<OMITTED>", "<OMITTED>"]
    assert all(c["max_tokens"] == 131072 for c in calls)


def test_dreamer_reraises_when_none_fallback_also_fails(monkeypatch):
    monkeypatch.setattr(dreamer, "load_model_config", lambda: model_config.ModelConfig(api="openai-completions", base_url="https://example.invalid/v1", model="m", provider="p", api_key="k"))
    monkeypatch.setattr(dreamer, "resolve_model_spec", lambda cfg: ModelSpec(api=cfg.api, provider=cfg.provider, id=cfg.model, base_url=cfg.base_url, context_window=200000, max_tokens=8192))
    calls: list[dict] = []
    async def fail_all(model, context, options):
        calls.append(dict(options))
        raise RuntimeError("boom")
    monkeypatch.setattr(dreamer, "complete", fail_all)
    ctx = dreamer.DreamContext(run_id="r2", tier="light", trigger_reason="test", session_id="s1")
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(dreamer.run_dream_llm(ctx, {}))
    assert [c.get("reasoning_effort", "<OMITTED>") for c in calls] == ["high", "low", "<OMITTED>"]
    assert all(c["max_tokens"] == 8192 for c in calls)


@pytest.mark.parametrize("exc_cls", [asyncio.CancelledError, FutureCancelledError])
def test_dreamer_does_not_swallow_cancellation(monkeypatch, exc_cls):
    monkeypatch.setattr(dreamer, "load_model_config", lambda: model_config.ModelConfig(api="openai-completions", base_url="https://example.invalid/v1", model="m", provider="p", api_key="k"))
    monkeypatch.setattr(dreamer, "resolve_model_spec", lambda cfg: ModelSpec(api=cfg.api, provider=cfg.provider, id=cfg.model, base_url=cfg.base_url, context_window=200000, max_tokens=65536))
    calls = 0
    async def cancel(model, context, options):
        nonlocal calls
        calls += 1
        raise exc_cls()
    monkeypatch.setattr(dreamer, "complete", cancel)
    ctx = dreamer.DreamContext(run_id="r3", tier="light", trigger_reason="test", session_id="s1")
    with pytest.raises(exc_cls):
        asyncio.run(dreamer.run_dream_llm(ctx, {}))
    assert calls == 1


def test_http_provider_routes_persist_default_and_forward_thinking(tmp_path, monkeypatch):
    from app.interfaces.http_api.routes import provider as provider_route

    monkeypatch.setattr(model_config, "DATA_ROOT", tmp_path)
    captured: list[dict] = []
    async def fake_diagnostic(**kwargs):
        captured.append(kwargs)
        return {"ok": True, "latency_ms": 1, "message": "ok"}
    monkeypatch.setattr(provider_route, "run_diagnostic", fake_diagnostic)
    base_body = {"api": "openai-completions", "base_url": "https://example.invalid/v1", "model": "m", "api_key": "k"}

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000", timeout=10.0) as client:
            r1 = await client.put("/api/provider", json={**base_body, "thinking": "medium"})
            assert r1.status_code == 200 and r1.json()["thinking"] == "medium"
            assert (await client.get("/api/provider")).json()["thinking"] == "medium"

            r2 = await client.put("/api/provider", json=base_body)
            assert r2.status_code == 200 and r2.json()["thinking"] == "high"
            assert (await client.get("/api/provider")).json()["thinking"] == "high"

            r3 = await client.post("/api/provider/test", json={**base_body, "thinking": "low"})
            assert r3.status_code == 200 and captured[-1]["thinking"] == "low"

            r4 = await client.put("/api/provider", json={**base_body, "max_tokens": 32768, "context_window": 262144})
            assert r4.status_code == 200
            assert r4.json()["max_tokens"] == 32768 and r4.json()["context_window"] == 262144
            got4 = (await client.get("/api/provider")).json()
            assert got4["max_tokens"] == 32768 and got4["context_window"] == 262144

            r5 = await client.put("/api/provider", json={**base_body, "max_tokens": None, "context_window": None})
            assert r5.status_code == 200
            assert r5.json()["max_tokens"] is None and r5.json()["context_window"] is None
            got5 = (await client.get("/api/provider")).json()
            assert got5["max_tokens"] is None and got5["context_window"] is None

            r6 = await client.put("/api/provider", json=base_body)
            assert r6.status_code == 200
            assert r6.json()["max_tokens"] is None and r6.json()["context_window"] is None
            got6 = (await client.get("/api/provider")).json()
            assert got6["max_tokens"] is None and got6["context_window"] is None

            r7 = await client.put("/api/provider", json={**base_body, "max_tokens": 131072, "context_window": 128000})
            assert r7.status_code == 422

            r8 = await client.post("/api/provider/test", json={**base_body, "max_tokens": 131072, "context_window": 1000000})
            assert r8.status_code == 200
            assert captured[-1]["max_tokens"] == 131072 and captured[-1]["context_window"] == 1000000

    asyncio.run(exercise())


def test_resolve_model_spec_token_preset_override_and_fallback():
    unknown_cfg = model_config.ModelConfig(
        api="openai-completions", base_url="https://example.invalid/v1",
        model="unknown-model-for-default-cap", provider="example", api_key="k",
    )
    unknown_spec = resolve_model_spec(unknown_cfg)
    assert unknown_spec.max_tokens == DEFAULT_MAX_TOKENS == 65536
    assert unknown_spec.context_window == DEFAULT_CONTEXT_WINDOW == 128000

    catalog_cfg = model_config.ModelConfig(
        api="anthropic-messages", base_url="https://api.anthropic.com",
        model="claude-haiku-4-5", provider="anthropic", api_key="k",
    )
    catalog_spec = resolve_model_spec(catalog_cfg)
    assert catalog_spec.context_window == 200000
    assert catalog_spec.max_tokens == 64000

    both_override = resolve_model_spec(catalog_cfg.model_copy(update={"max_tokens": 131072, "context_window": 1000000}))
    assert both_override.max_tokens == 131072
    assert both_override.context_window == 1000000

    max_only = resolve_model_spec(catalog_cfg.model_copy(update={"max_tokens": 131072, "context_window": None}))
    assert max_only.max_tokens == 131072
    assert max_only.context_window == 200000

    ctx_only = resolve_model_spec(catalog_cfg.model_copy(update={"max_tokens": None, "context_window": 65536}))
    assert ctx_only.max_tokens == 64000
    assert ctx_only.context_window == 65536


@pytest.mark.parametrize("model_cls", [model_config.StoredModelSettings, model_config.ModelConfig, ProviderWriteBody])
@pytest.mark.parametrize("value", MAX_TOKENS_PRESETS)
def test_token_models_accept_all_max_tokens_presets(model_cls, value):
    base = _model_payload(model_cls)
    assert model_cls(**{**base, "max_tokens": value}).max_tokens == value


@pytest.mark.parametrize("model_cls", [model_config.StoredModelSettings, model_config.ModelConfig, ProviderWriteBody])
@pytest.mark.parametrize("value", CONTEXT_WINDOW_PRESETS)
def test_token_models_accept_all_context_window_presets(model_cls, value):
    base = _model_payload(model_cls)
    assert model_cls(**{**base, "context_window": value}).context_window == value


def _model_payload(model_cls) -> dict:
    base = {"api": "openai-completions", "base_url": "https://example.invalid/v1", "model": "m", "provider": "p"}
    if model_cls is not model_config.StoredModelSettings:
        base["api_key"] = "k"
    return base


@pytest.mark.parametrize("model_cls", [model_config.StoredModelSettings, model_config.ModelConfig, ProviderWriteBody])
@pytest.mark.parametrize("field,bad_value", [
    ("max_tokens", 1000),
    ("max_tokens", "65536"),
    ("max_tokens", True),
    ("max_tokens", 1000000),
    ("context_window", 1000),
    ("context_window", 32768),
    ("context_window", "65536"),
    ("context_window", True),
])
def test_token_models_reject_invalid_presets(model_cls, field, bad_value):
    with pytest.raises(ValidationError):
        model_cls(**{**_model_payload(model_cls), field: bad_value})


@pytest.mark.parametrize("model_cls", [model_config.StoredModelSettings, model_config.ModelConfig, ProviderWriteBody])
@pytest.mark.parametrize("max_tokens,context_window", [(65536, 65536), (131072, 65536), (131072, 128000)])
def test_token_models_reject_max_tokens_ge_context_window(model_cls, max_tokens, context_window):
    with pytest.raises(ValidationError, match="max_tokens 必须小于 context_window"):
        model_cls(**{**_model_payload(model_cls), "max_tokens": max_tokens, "context_window": context_window})


@pytest.mark.parametrize("model_cls", [model_config.StoredModelSettings, model_config.ModelConfig, ProviderWriteBody])
@pytest.mark.parametrize("max_tokens,context_window", [(131072, None), (None, 65536)])
def test_token_models_accept_single_sided_preset(model_cls, max_tokens, context_window):
    parsed = model_cls(**{**_model_payload(model_cls), "max_tokens": max_tokens, "context_window": context_window})
    assert parsed.max_tokens == max_tokens
    assert parsed.context_window == context_window


def test_storage_token_presets_legacy_compat_roundtrip_and_invalid(tmp_path, monkeypatch):
    monkeypatch.setattr(model_config, "DATA_ROOT", tmp_path)
    legacy = {"api": "openai-completions", "base_url": "https://example.invalid/v1", "model": "legacy-m", "provider": "legacy-p"}
    (tmp_path / "models.json").write_text(json.dumps(legacy), encoding="utf-8")
    (tmp_path / "auth.json").write_text(json.dumps({"api_key": "secret"}), encoding="utf-8")
    status = model_config.load_provider_status()
    loaded = model_config.load_model_config()
    assert status.max_tokens is None and status.context_window is None
    assert loaded.max_tokens is None and loaded.context_window is None

    saved = model_config.save_provider(
        api="openai-completions", base_url="https://example.invalid/v1",
        model="m", provider="p", api_key="secret", max_tokens=131072, context_window=1000000,
    )
    assert saved.max_tokens == 131072 and saved.context_window == 1000000
    reloaded = model_config.load_model_config()
    assert reloaded.max_tokens == 131072 and reloaded.context_window == 1000000
    assert model_config.load_provider_status().max_tokens == 131072
    assert model_config.load_provider_status().context_window == 1000000

    for patch in (
        {"max_tokens": 1000},
        {"context_window": 32768},
        {"max_tokens": "65536"},
        {"max_tokens": True},
        {"max_tokens": 65536, "context_window": 65536},
        {"max_tokens": 131072, "context_window": 128000},
    ):
        (tmp_path / "models.json").write_text(json.dumps({**legacy, **patch}), encoding="utf-8")
        with pytest.raises(model_config.ModelConfigError):
            model_config.load_provider_status()
        with pytest.raises(model_config.ModelConfigError):
            model_config.load_model_config()


def test_observability_context_reflects_overridden_context_window(tmp_path, monkeypatch):
    from uuid import uuid4

    from fastapi import Depends, FastAPI

    from app.interfaces.http_api import errors as api_errors
    from app.interfaces.http_api.security import check_boundary

    monkeypatch.setattr(model_config, "DATA_ROOT", tmp_path / "cfg")
    assert observability_route._resolve_runtime_model() == (DEFAULT_CONTEXT_WINDOW, None)

    model_config.save_provider(
        api="openai-completions", base_url="https://example.invalid/v1",
        model="custom-m", provider="p", api_key="secret", max_tokens=65536, context_window=524288,
    )
    assert observability_route._resolve_runtime_model() == (524288, "custom-m")

    async def exercise():
        db = await open_database(tmp_path / "obs.sqlite3")
        try:
            service = SessionService(SqliteSessionRepository(db))
            sid = str(uuid4())
            await service.create_session_result(sid, "ctx-override")
            test_app = FastAPI()
            test_app.add_exception_handler(Exception, api_errors.internal_error)
            test_app.include_router(observability_route.router, dependencies=[Depends(check_boundary)])
            test_app.state.database = db
            test_app.state.session_service = service
            test_app.state.session_queries = service.queries
            test_app.state.session_entries = service.entries
            test_app.state.session_runs = service.runs
            test_app.state.trace_store = None
            test_app.state.active_secrets = lambda _sid=None: ()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://127.0.0.1:8000", timeout=10.0) as client:
                resp = await client.get(f"/api/sessions/{sid}/context")
                assert resp.status_code == 200
                assert resp.json()["breakdown"]["context_window"] == 524288
        finally:
            await db.close()

    asyncio.run(exercise())
