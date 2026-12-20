import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app import health_config
from app.agent.skills import load_skills
from app.agent.tools.business import business_tool_declarations
from app.agent.tools.health import (
    HEALTH_TOOL_BUDGET,
    HealthMetricsArguments,
    HealthSyncStatusArguments,
    RecoveryContextArguments,
    TriggerHealthSyncArguments,
    bind_health_tools,
)
from app.application.health.models import (
    HealthConnectionTestResult,
    HealthDashboardResponse,
    HealthMeta,
    HealthPerfSnapshot,
)
from app.application.health.runtime import MiHealthRuntime
from app.application.health.service import HealthService
from app.domain.business.models import BusinessContext
from app.health_config import (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_CACHE_TTL_SECONDS,
    ENV_ENABLED,
    ENV_TIMEOUT_SECONDS,
    HealthConfig,
    HealthNotConfigured,
)
from app.interfaces.http_api import errors
from app.interfaces.http_api.routes import health as health_routes

_EXPECTED_PREEXISTING_TOOLS = {
    "get_profile",
    "prepare_profile_update",
    "get_profile_update_status",
    "search_exercises",
    "get_exercise_details",
    "calculate_date",
    "get_pending_proposal",
    "cancel_pending_proposal",
    "get_workout",
    "list_workouts",
    "prepare_workout",
    "get_workout_save_status",
    "get_current_plan",
    "get_plan",
    "list_plans",
    "prepare_plan",
    "get_plan_save_status",
    "prepare_plan_import",
    "prepare_plan_adjustment",
}

_HEALTH_TOOLS = {
    "get_health_recovery_context",
    "get_health_metrics",
    "get_health_sync_status",
    "trigger_health_sync",
}

_ENV_KEYS = (
    ENV_BASE_URL,
    ENV_API_KEY,
    ENV_TIMEOUT_SECONDS,
    ENV_CACHE_TTL_SECONDS,
    ENV_ENABLED,
)


def _business_context() -> BusinessContext:
    return BusinessContext(
        timezone="Asia/Shanghai",
        business_date="2026-12-19",
        session_id="11111111-1111-4111-8111-111111111111",
        run_id="22222222-2222-4222-8222-222222222222",
        request_entry_id="33333333-3333-4333-8333-333333333333",
        source_entry_id="44444444-4444-4444-8444-444444444444",
    )


def _perf_snapshot() -> HealthPerfSnapshot:
    return HealthPerfSnapshot(
        cache_entries=2,
        hits=5,
        misses=2,
        stale_hits=1,
        coalesced=3,
        fallbacks=0,
        errors=0,
        evictions=0,
        hit_rate=0.75,
        upstream_calls=2,
        p50_ms=12.0,
        p95_ms=25.0,
        avg_ms=15.0,
        generation=1,
    )


def _build_test_app(
    *,
    health_service: Any,
    mi_health: Any,
    active_secrets: tuple[str, ...] = (),
) -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(HTTPException, errors.http_error)
    app.state.health = health_service
    app.state.mi_health = mi_health
    app.state.active_secrets = lambda: active_secrets
    app.include_router(health_routes.router)
    return app


def _clear_health_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health_config, "DATA_ROOT", tmp_path)
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_load_skills_discovers_mi_health_recovery() -> None:
    skills = load_skills()
    by_name = {skill.name: skill for skill in skills}
    assert "mi-health-recovery" in by_name
    skill = by_name["mi-health-recovery"]
    assert skill.path == "skills/mi-health-recovery/SKILL.md"
    assert skill.description.strip() != ""


def test_business_tool_declarations_include_health_and_preserve_existing() -> None:
    declarations = business_tool_declarations()
    names = [decl.name for decl in declarations]
    assert len(names) == len(set(names))
    name_set = set(names)
    assert _EXPECTED_PREEXISTING_TOOLS.issubset(name_set)
    assert _HEALTH_TOOLS.issubset(name_set)


def test_bound_health_tools_unconfigured_return_graceful_error() -> None:
    def raise_not_configured() -> HealthConfig:
        raise HealthNotConfigured("未配置")

    loop = asyncio.new_event_loop()
    service = HealthService(MiHealthRuntime(config_loader=raise_not_configured))
    tools = bind_health_tools(service, _business_context(), loop.run_until_complete)
    try:
        cases = [
            ("get_health_recovery_context", RecoveryContextArguments()),
            ("get_health_metrics", HealthMetricsArguments(metric="sleep")),
            ("get_health_sync_status", HealthSyncStatusArguments()),
            ("trigger_health_sync", TriggerHealthSyncArguments()),
        ]
        for tool_name, params in cases:
            result = tools[tool_name].execute("tc-unconf", params, None, None)
            assert result.is_error is True
            payload = json.loads(result.content[0].text)
            assert payload["code"] == "health_not_configured"
    finally:
        loop.run_until_complete(service.runtime.close())
        loop.close()


def test_bound_health_tools_configured_return_compacted_valid_json() -> None:
    config = HealthConfig(
        base_url="http://health.local",
        enabled=True,
        timeout_seconds=5.0,
        cache_ttl_seconds=60,
        api_key="tool-test-key",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/overview":
            return httpx.Response(
                200,
                json={"data": {"activity_today": {"steps": 10000, "samples": [1] * 500}}},
            )
        if path == "/api/sleep":
            return httpx.Response(
                200,
                json={"data": {"latest": {"date": "2026-12-19", "stages": [2] * 500}}},
            )
        if path == "/api/daily":
            return httpx.Response(200, json={"data": {"days": []}})
        if path == "/api/workouts":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "workouts": [
                            {
                                "id": f"w{i}",
                                "date": f"2026-12-{10 + (i % 9):02d}",
                                "gps": [i] * 200,
                            }
                            for i in range(20)
                        ]
                    }
                },
            )
        if path == "/api/body":
            return httpx.Response(200, json={"data": {"latest": {"weight_kg": 72.5}}})
        if path == "/api/status":
            return httpx.Response(200, json={"data": {"account_connected": True}})
        if path == "/api/heart-rate":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "samples": [
                            {"ts": f"2026-12-19T{i // 60:02d}:{i % 60:02d}:00", "bpm": 60 + (i % 40)}
                            for i in range(300)
                        ]
                    }
                },
            )
        return httpx.Response(404, json={})

    loop = asyncio.new_event_loop()
    transport = httpx.MockTransport(handler)
    service = HealthService(
        MiHealthRuntime(
            config_loader=lambda: config,
            transport_factory=lambda: transport,
        )
    )
    tools = bind_health_tools(service, _business_context(), loop.run_until_complete)
    try:
        rec_result = tools["get_health_recovery_context"].execute(
            "tc-rec", RecoveryContextArguments(days=7), None, None
        )
        assert rec_result.is_error is False
        rec_text = rec_result.content[0].text
        assert len(rec_text) <= HEALTH_TOOL_BUDGET
        rec_payload = json.loads(rec_text)
        assert rec_payload["activity_today"] == {"steps": 10000}
        assert "stages" not in rec_payload["sleep_latest"]
        assert len(rec_payload["recent_workouts"]) == 8
        assert "gps" not in rec_payload["recent_workouts"][0]

        hr_result = tools["get_health_metrics"].execute(
            "tc-hr", HealthMetricsArguments(metric="heart_rate", limit=300), None, None
        )
        assert hr_result.is_error is False
        hr_text = hr_result.content[0].text
        assert len(hr_text) <= HEALTH_TOOL_BUDGET
        hr_payload = json.loads(hr_text)
        assert hr_payload["data"]["samples_truncated"] is True
        assert len(hr_payload["data"]["samples"]) == 20
    finally:
        loop.run_until_complete(service.runtime.close())
        loop.close()


def test_bound_health_tool_trims_oversized_payload_gracefully() -> None:
    class OversizedStubService:
        async def get_metric(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "metric": "workouts",
                "start_date": "2026-12-01",
                "end_date": "2026-12-19",
                "meta": {"source": "mi_fitness_cloud"},
                "data": {
                    "samples": [{"note": "x" * 200, "idx": i} for i in range(200)]
                },
            }

    tools = bind_health_tools(
        OversizedStubService(),  # type: ignore[arg-type]
        _business_context(),
        asyncio.run,
    )
    result = tools["get_health_metrics"].execute(
        "tc-big", HealthMetricsArguments(metric="workouts"), None, None
    )
    assert result.is_error is False
    text = result.content[0].text
    assert len(text) <= HEALTH_TOOL_BUDGET
    payload = json.loads(text)
    assert payload["truncated"] is True
    assert payload["metric"] == "workouts"


async def test_config_routes_crud_and_connection_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_health_env(tmp_path, monkeypatch)
    reconfigured = 0
    seen_test_calls: list[dict[str, Any]] = []

    class FakeRuntime:
        async def reconfigure(self) -> None:
            nonlocal reconfigured
            reconfigured += 1

    class FakeHealthService:
        async def test_connection(
            self, *, base_url: str, api_key: str | None = None, timeout_seconds: float = 8.0
        ) -> HealthConnectionTestResult:
            seen_test_calls.append(
                {
                    "base_url": base_url,
                    "api_key": api_key,
                    "timeout_seconds": timeout_seconds,
                }
            )
            return HealthConnectionTestResult(
                ok=True,
                message="连接成功。",
                latency_ms=12,
                account_connected=True,
            )

    app = _build_test_app(
        health_service=FakeHealthService(),
        mi_health=FakeRuntime(),
    )
    raw_key = "route-secret-api-key-12345"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        timeout=10.0,
    ) as client:
        get_empty = await client.get("/api/health-sync/config")
        assert get_empty.status_code == 200
        assert get_empty.headers["cache-control"] == "no-store"
        assert get_empty.json()["configured"] is False

        put_resp = await client.put(
            "/api/health-sync/config",
            json={
                "base_url": "http://127.0.0.1:8787/",
                "enabled": True,
                "timeout_seconds": 10.0,
                "cache_ttl_seconds": 60,
                "api_key": raw_key,
            },
        )
        assert put_resp.status_code == 200
        assert put_resp.headers["cache-control"] == "no-store"
        assert put_resp.json()["has_api_key"] is True
        assert raw_key not in put_resp.text
        assert reconfigured == 1

        test_resp = await client.post(
            "/api/health-sync/config/test",
            json={
                "base_url": "http://127.0.0.1:8787",
                "use_saved_api_key": True,
                "timeout_seconds": 5.0,
            },
        )
        assert test_resp.status_code == 200
        assert test_resp.headers["cache-control"] == "no-store"
        assert test_resp.json()["ok"] is True
        assert seen_test_calls == [
            {
                "base_url": "http://127.0.0.1:8787",
                "api_key": raw_key,
                "timeout_seconds": 5.0,
            }
        ]

        bad_put = await client.put(
            "/api/health-sync/config",
            json={"base_url": "ftp://invalid.local"},
        )
        assert bad_put.status_code == 422
        assert bad_put.headers["cache-control"] == "no-store"
        assert bad_put.json()["detail"]["code"] == "health_invalid_request"

        del_resp = await client.delete("/api/health-sync/config")
        assert del_resp.status_code == 200
        assert del_resp.headers["cache-control"] == "no-store"
        assert del_resp.json()["configured"] is False
        assert reconfigured == 2


async def test_data_and_sync_routes_return_200_with_no_store() -> None:
    class FakeHealthService:
        async def get_dashboard(self, **kwargs: Any) -> HealthDashboardResponse:
            return HealthDashboardResponse(
                date="2026-12-19",
                days=7,
                trend_metric="steps",
                meta=HealthMeta(data_as_of="2026-12-19"),
                perf=_perf_snapshot(),
            )

        async def get_trends(self, metric: str, **kwargs: Any) -> dict[str, Any]:
            return {"meta": HealthMeta().model_dump(), "trends": {"metric": metric}}

        async def get_workouts(self, **kwargs: Any) -> dict[str, Any]:
            return {"meta": HealthMeta().model_dump(), "workouts": {"items": []}}

        async def get_status(self) -> dict[str, Any]:
            return {"meta": HealthMeta().model_dump(), "status": {"ok": True}}

        async def trigger_sync(self, **kwargs: Any) -> dict[str, Any]:
            return {"queued": True, "mode": kwargs["mode"]}

        def get_perf_snapshot(self) -> HealthPerfSnapshot:
            return _perf_snapshot()

    app = _build_test_app(
        health_service=FakeHealthService(),
        mi_health=SimpleNamespace(reconfigure=lambda: None),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        timeout=10.0,
    ) as client:
        responses = [
            await client.get(
                "/api/health-sync/dashboard?date=2026-12-19&days=7&trend_metric=steps"
            ),
            await client.get(
                "/api/health-sync/trends?metric=resting_hr&start=2026-12-12&end=2026-12-19&granularity=day"
            ),
            await client.get(
                "/api/health-sync/workouts?start=2026-12-12&end=2026-12-19"
            ),
            await client.get("/api/health-sync/status"),
            await client.get("/api/health-sync/perf"),
            await client.post(
                "/api/health-sync/sync",
                json={"mode": "incremental", "data_types": ["sleep"]},
            ),
        ]
        for resp in responses:
            assert resp.status_code == 200
            assert resp.headers["cache-control"] == "no-store"

        assert responses[0].json()["trend_metric"] == "steps"
        assert responses[1].json()["trends"]["metric"] == "resting_hr"
        assert responses[4].json()["hit_rate"] == 0.75
        assert responses[5].json() == {"queued": True, "mode": "incremental"}

        bad_query = await client.get("/api/health-sync/status?unexpected=1")
        assert bad_query.status_code == 422
        assert bad_query.headers["cache-control"] == "no-store"
        assert bad_query.json()["detail"]["code"] == "invalid_request"


@pytest.mark.parametrize(
    ("method", "path", "json_body"),
    [
        ("GET", "/api/health-sync/dashboard", None),
        ("GET", "/api/health-sync/trends", None),
        ("GET", "/api/health-sync/workouts", None),
        ("GET", "/api/health-sync/status", None),
        ("POST", "/api/health-sync/sync", {"mode": "incremental"}),
    ],
)
async def test_unconfigured_data_routes_return_409_health_not_configured(
    method: str,
    path: str,
    json_body: dict[str, Any] | None,
) -> None:
    def raise_not_configured() -> HealthConfig:
        raise HealthNotConfigured("未配置")

    runtime = MiHealthRuntime(config_loader=raise_not_configured)
    app = _build_test_app(
        health_service=HealthService(runtime),
        mi_health=runtime,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        timeout=10.0,
    ) as client:
        resp = await client.request(method, path, json=json_body)

    assert resp.status_code == 409
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json()["detail"]["code"] == "health_not_configured"


async def test_credential_filter_blocks_raw_api_key_leak() -> None:
    secret = "sk-mi-health-ultra-secret-999999"

    class LeakyHealthService:
        async def get_status(self) -> dict[str, Any]:
            return {
                "meta": HealthMeta().model_dump(),
                "status": {"debug": f"leaked token {secret}"},
            }

    app = _build_test_app(
        health_service=LeakyHealthService(),
        mi_health=SimpleNamespace(reconfigure=lambda: None),
        active_secrets=(secret,),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        timeout=10.0,
    ) as client:
        resp = await client.get("/api/health-sync/status")

    assert resp.status_code == 422
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json()["detail"]["code"] == "credential_detected"
    assert secret not in resp.text
