import asyncio
import time
from concurrent.futures import CancelledError as FuturesCancelled
from pathlib import Path
from threading import Event

import httpx
import pytest

from app import health_config
from app.application.health import service as service_module
from app.application.health.cache import AsyncSWRSingleflightCache
from app.application.health.client import MiHealthClient
from app.application.health.models import HealthUpstreamError
from app.application.health.runtime import MiHealthRuntime
from app.application.health.service import HealthService
from app.health_config import HealthConfig, save_health_config


async def test_cache_hit_miss_and_ttl_disabled() -> None:
    cache = AsyncSWRSingleflightCache(max_entries=16)
    calls = 0

    async def loader() -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {"call": calls}

    val1, status1 = await cache.get_or_load("k1", loader, ttl_seconds=30.0)
    val2, status2 = await cache.get_or_load("k1", loader, ttl_seconds=30.0)
    assert (val1, status1) == ({"call": 1}, "miss")
    assert (val2, status2) == ({"call": 1}, "hit")
    assert calls == 1

    # ttl_seconds <= 0 bypasses cache entirely
    val3, status3 = await cache.get_or_load("k1", loader, ttl_seconds=0)
    val4, status4 = await cache.get_or_load("k1", loader, ttl_seconds=0)
    assert (val3, status3) == ({"call": 2}, "miss")
    assert (val4, status4) == ({"call": 3}, "miss")

    snap = cache.snapshot()
    assert snap.hits == 1
    assert snap.misses == 1
    assert snap.upstream_calls == 3
    await cache.aclose()


async def test_cache_soft_stale_background_refresh() -> None:
    cache = AsyncSWRSingleflightCache(max_entries=16)
    refresh_started = asyncio.Event()
    refresh_release = asyncio.Event()
    calls = 0

    async def initial_loader() -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {"v": "v1"}

    async def refresh_loader() -> dict[str, str]:
        nonlocal calls
        calls += 1
        refresh_started.set()
        await refresh_release.wait()
        return {"v": "v2"}

    val1, status1 = await cache.get_or_load("k", initial_loader, ttl_seconds=0.05)
    assert (val1, status1) == ({"v": "v1"}, "miss")

    await asyncio.sleep(0.08)

    # Returns stale value immediately while refreshing in the background
    val2, status2 = await cache.get_or_load("k", refresh_loader, ttl_seconds=30.0)
    assert (val2, status2) == ({"v": "v1"}, "stale_hit")
    assert not refresh_release.is_set()

    await asyncio.wait_for(refresh_started.wait(), timeout=1.0)
    refresh_release.set()
    # Allow background refresh task to finish storing v2
    await asyncio.sleep(0.05)
    await cache.aclose()

    val3, status3 = await cache.get_or_load("k", initial_loader, ttl_seconds=30.0)
    assert (val3, status3) == ({"v": "v2"}, "hit")
    assert calls == 2
    assert cache.snapshot().stale_hits == 1


async def test_cache_hard_grace_fallback_without_masking_cancel() -> None:
    cache = AsyncSWRSingleflightCache(max_entries=16)

    async def initial_loader() -> dict[str, str]:
        return {"v": "cached"}

    async def failing_loader() -> dict[str, str]:
        raise RuntimeError("upstream down")

    async def cancelling_loader() -> dict[str, str]:
        raise asyncio.CancelledError()

    assert await cache.get_or_load("k", initial_loader, ttl_seconds=0.05) == (
        {"v": "cached"},
        "miss",
    )
    await asyncio.sleep(0.08)

    # swr=False forces upstream call; on error, hard-grace returns stale entry as fallback
    val, status = await cache.get_or_load(
        "k", failing_loader, ttl_seconds=30.0, swr=False
    )
    assert (val, status) == ({"v": "cached"}, "fallback")
    snap = cache.snapshot()
    assert snap.fallbacks == 1
    assert snap.errors == 1

    # asyncio.CancelledError must NOT be masked by grace fallback
    with pytest.raises(asyncio.CancelledError):
        await cache.get_or_load("k", cancelling_loader, ttl_seconds=30.0, swr=False)
    assert cache.snapshot().fallbacks == 1
    await cache.aclose()


async def test_cache_lru_eviction_at_max_entries() -> None:
    cache = AsyncSWRSingleflightCache(max_entries=2)

    async def make_value(name: str) -> str:
        return name

    await cache.get_or_load("a", lambda: make_value("va"), ttl_seconds=60.0)
    await cache.get_or_load("b", lambda: make_value("vb"), ttl_seconds=60.0)
    # Touch "a" so "b" becomes least recently used
    assert await cache.get_or_load("a", lambda: make_value("va2"), ttl_seconds=60.0) == (
        "va",
        "hit",
    )
    await cache.get_or_load("c", lambda: make_value("vc"), ttl_seconds=60.0)

    snap = cache.snapshot()
    assert snap.cache_entries == 2
    assert snap.evictions == 1

    # "a" remains cached, "b" was evicted
    assert await cache.get_or_load("a", lambda: make_value("va3"), ttl_seconds=60.0) == (
        "va",
        "hit",
    )
    assert await cache.get_or_load("b", lambda: make_value("vb2"), ttl_seconds=60.0) == (
        "vb2",
        "miss",
    )
    await cache.aclose()


async def test_cache_invalidate_all_isolates_generation() -> None:
    cache = AsyncSWRSingleflightCache(max_entries=16)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def old_loader() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "old-value"

    async def new_loader() -> str:
        nonlocal calls
        calls += 1
        return "new-value"

    inflight = asyncio.create_task(
        cache.get_or_load("k", old_loader, ttl_seconds=60.0)
    )
    await asyncio.wait_for(started.wait(), timeout=1.0)

    new_gen = cache.invalidate_all()
    assert new_gen == 1

    release.set()
    assert await inflight == ("old-value", "miss")

    # Old generation task must NOT have repopulated generation 1
    assert await cache.get_or_load("k", new_loader, ttl_seconds=60.0) == (
        "new-value",
        "miss",
    )
    assert calls == 2
    assert cache.snapshot().generation == 1
    await cache.aclose()


async def test_cache_singleflight_coalescing_20_concurrent() -> None:
    cache = AsyncSWRSingleflightCache(max_entries=16)
    calls = 0

    async def slow_loader() -> dict[str, int]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return {"value": 42}

    results = await asyncio.gather(
        *(
            cache.get_or_load("shared", slow_loader, ttl_seconds=60.0)
            for _ in range(20)
        )
    )
    assert calls == 1
    assert all(item == ({"value": 42}, "miss") for item in results)

    snap = cache.snapshot()
    assert snap.misses == 1
    assert snap.coalesced == 19
    assert snap.upstream_calls == 1
    await cache.aclose()


async def test_client_cooperative_cancellation_aborts_fast() -> None:
    started = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(5.0)
        return httpx.Response(200, json={"ok": True})

    signal = Event()
    async with MiHealthClient(
        "http://health.local",
        transport=httpx.MockTransport(slow_handler),
    ) as client:
        task = asyncio.create_task(client.overview(signal=signal))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        t0 = time.monotonic()
        signal.set()
        with pytest.raises(FuturesCancelled):
            await task
        elapsed = time.monotonic() - t0
    assert elapsed < 0.25


async def test_client_sends_x_api_key_only_when_configured() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    async with MiHealthClient(
        "http://health.local", api_key="my-secret-key", transport=transport
    ) as client_with_key:
        await client_with_key.health_check()

    async with MiHealthClient(
        "http://health.local", api_key=None, transport=transport
    ) as client_without_key:
        await client_without_key.health_check()

    async with MiHealthClient(
        "http://health.local", api_key="   ", transport=transport
    ) as client_blank_key:
        await client_blank_key.health_check()

    assert seen_headers[0]["x-api-key"] == "my-secret-key"
    assert "x-api-key" not in seen_headers[1]
    assert "x-api-key" not in seen_headers[2]


@pytest.mark.parametrize(
    ("status_code", "expected_code", "expected_http_status"),
    [
        (401, "health_auth_failed", 401),
        (403, "health_auth_failed", 401),
        (404, "health_not_found", 404),
        (409, "health_conflict", 409),
        (422, "health_invalid_request", 422),
        (500, "health_upstream_error", 502),
    ],
)
async def test_client_maps_http_errors_without_leaking_key(
    status_code: int,
    expected_code: str,
    expected_http_status: int,
) -> None:
    secret = "super-secret-mi-api-key-9999"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": f"bad key {secret}"})

    async with MiHealthClient(
        "http://health.local",
        api_key=secret,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(HealthUpstreamError) as exc_info:
            await client.status()

    assert exc_info.value.code == expected_code
    assert exc_info.value.http_status == expected_http_status
    assert secret not in exc_info.value.message
    assert secret not in str(exc_info.value)


async def test_client_maps_network_errors_without_leaking_key() -> None:
    secret = "super-secret-network-key-8888"

    def connect_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with {secret}", request=request)

    def timeout_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout with {secret}", request=request)

    async with MiHealthClient(
        "http://health.local",
        api_key=secret,
        transport=httpx.MockTransport(connect_fail),
    ) as client:
        with pytest.raises(HealthUpstreamError) as connect_exc:
            await client.status()
    assert connect_exc.value.code == "health_unreachable"
    assert connect_exc.value.http_status == 503
    assert secret not in connect_exc.value.message

    async with MiHealthClient(
        "http://health.local",
        api_key=secret,
        transport=httpx.MockTransport(timeout_fail),
    ) as client:
        with pytest.raises(HealthUpstreamError) as timeout_exc:
            await client.status()
    assert timeout_exc.value.code == "health_timeout"
    assert timeout_exc.value.http_status == 504
    assert secret not in timeout_exc.value.message


@pytest.mark.parametrize("method_name", ["heart_rate", "spo2", "stress"])
async def test_client_raw_sample_window_validation_and_limit_clamping(
    method_name: str,
) -> None:
    seen_limits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_limits.append(request.url.params["limit"])
        return httpx.Response(200, json={"samples": []})

    async with MiHealthClient(
        "http://health.local",
        transport=httpx.MockTransport(handler),
    ) as client:
        method = getattr(client, method_name)

        # 8 calendar days inclusive (> 7 day window) rejected before network call
        with pytest.raises(HealthUpstreamError) as exc_info:
            await method("2026-12-01", "2026-12-08", limit=10)
        assert exc_info.value.code == "health_window_too_large"
        assert exc_info.value.http_status == 422

        # Exactly 7 calendar days inclusive is allowed and clamps limit bounds
        await method("2026-12-01", "2026-12-07", limit=0)
        await method("2026-12-01", "2026-12-07", limit=9999)
        await method("2026-12-01", "2026-12-07", limit=123)

    assert seen_limits == ["1", "2000", "123"]


def _make_runtime(transport: httpx.AsyncBaseTransport) -> MiHealthRuntime:
    config = HealthConfig(
        base_url="http://health.local",
        enabled=True,
        timeout_seconds=5.0,
        cache_ttl_seconds=60,
        api_key="unit-test-key-0001",
    )
    return MiHealthRuntime(
        config_loader=lambda: config,
        transport_factory=lambda: transport,
    )


async def test_service_get_recovery_context_partial_failure_degrades_gracefully() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in ("/api/sleep", "/api/body"):
            return httpx.Response(500, json={"detail": "boom"})
        if path == "/api/overview":
            return httpx.Response(
                200,
                json={
                    "meta": {"data_as_of": "2026-12-19"},
                    "data": {
                        "activity_today": {"steps": 8500, "samples": [1, 2, 3]},
                        "heart_today": {"resting_hr": 58},
                    },
                },
            )
        if path == "/api/daily":
            return httpx.Response(200, json={"data": {"days": []}})
        if path == "/api/workouts":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "workouts": [
                            {"id": "w1", "date": "2026-12-18", "type": "run", "gps": [1]}
                        ]
                    }
                },
            )
        if path == "/api/status":
            return httpx.Response(
                200,
                json={"data": {"account_connected": True, "last_synced_at": "2026-12-19T08:00:00+08:00"}},
            )
        return httpx.Response(404, json={})

    runtime = _make_runtime(httpx.MockTransport(handler))
    service = HealthService(runtime)
    try:
        ctx = await service.get_recovery_context(target_date="2026-12-19", days=7)
        assert ctx.activity_today == {"steps": 8500}
        assert ctx.heart_today == {"resting_hr": 58}
        assert ctx.sleep_summary is None
        assert ctx.sleep_latest is None
        assert ctx.body_latest is None
        assert len(ctx.recent_workouts) == 1
        assert "gps" not in ctx.recent_workouts[0]
        assert ctx.sync_summary is not None
        assert ctx.sync_summary["account_connected"] is True
        assert len(ctx.warnings) == 2
    finally:
        await runtime.close()


async def test_service_test_connection_measures_latency_without_mutating_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(health_config, "DATA_ROOT", tmp_path)
    save_health_config(
        base_url="http://saved.local:8787",
        timeout_seconds=8.0,
        cache_ttl_seconds=60,
        api_key="saved-key-123456",
    )
    settings_before = health_config.mi_health_path().read_bytes()
    auth_before = health_config.mi_health_auth_path().read_bytes()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/health":
            await asyncio.sleep(0.015)
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/api/status":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "account_connected": True,
                        "last_synced_at": "2026-12-19T10:00:00+08:00",
                    }
                },
            )
        if request.url.path == "/api/coverage":
            return httpx.Response(200, json={"data": {"types": [{"name": "sleep"}]}})
        return httpx.Response(404, json={})

    transport = httpx.MockTransport(handler)

    def fake_client(
        base_url: str, *, api_key: str | None = None, timeout_seconds: float = 8.0
    ) -> MiHealthClient:
        return MiHealthClient(
            base_url,
            api_key=api_key,
            timeout_seconds=timeout_seconds,
            transport=transport,
        )

    monkeypatch.setattr(service_module, "MiHealthClient", fake_client)
    runtime = _make_runtime(transport)
    service = HealthService(runtime)
    try:
        result = await service.test_connection(
            base_url="http://probe.local:9999",
            api_key="probe-key-987654",
            timeout_seconds=4.0,
        )
        assert result.ok is True
        assert result.latency_ms >= 1
        assert result.account_connected is True
        assert result.last_synced_at == "2026-12-19T10:00:00+08:00"
        assert result.coverage_types == [{"name": "sleep"}]
        assert health_config.mi_health_path().read_bytes() == settings_before
        assert health_config.mi_health_auth_path().read_bytes() == auth_before
    finally:
        await runtime.close()


async def test_service_trigger_sync_invalidates_cache() -> None:
    status_calls = 0
    sync_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal status_calls, sync_calls
        if request.url.path == "/api/status":
            status_calls += 1
            return httpx.Response(200, json={"data": {"seq": status_calls}})
        if request.url.path == "/api/sync" and request.method == "POST":
            sync_calls += 1
            return httpx.Response(200, json={"queued": True})
        return httpx.Response(404, json={})

    runtime = _make_runtime(httpx.MockTransport(handler))
    service = HealthService(runtime)
    try:
        first = await service.get_status()
        second = await service.get_status()
        assert first["status"] == {"data": {"seq": 1}}
        assert second["status"] == {"data": {"seq": 1}}
        assert status_calls == 1
        assert service.get_perf_snapshot().generation == 0

        result = await service.trigger_sync(mode="incremental", data_types=["sleep"])
        assert result == {"queued": True}
        assert sync_calls == 1
        assert service.get_perf_snapshot().generation == 1

        third = await service.get_status()
        assert third["status"] == {"data": {"seq": 2}}
        assert status_calls == 2
    finally:
        await runtime.close()
