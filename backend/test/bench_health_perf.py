from __future__ import annotations

import asyncio
import json
import math
import time
from collections import Counter
from concurrent.futures import CancelledError
from contextlib import suppress
from datetime import date, timedelta
from threading import Event
from typing import Any

import httpx

from app.application.health.cache import AsyncSWRSingleflightCache
from app.application.health.runtime import MiHealthRuntime
from app.application.health.service import HealthService
from app.health_config import HealthConfig

ENDPOINT_LATENCY_SECONDS = 0.03
SLOW_ENDPOINT_SECONDS = 5.0
CANCEL_TRIGGER_DELAY_SECONDS = 0.04
COLD_ROUNDS = 3
WARM_ITERATIONS = 200
SINGLEFLIGHT_CONCURRENCY = 50
RECOVERY_TYPICAL_MAX_CHARS = 4_500
RECOVERY_HARD_MAX_CHARS = 12_000
SPEEDUP_MIN_RATIO = 3.5
WARM_P95_MAX_MS = 2.0
SWR_STALE_MAX_MS = 2.0
CANCEL_ABORT_MAX_MS = 150.0

TARGET_DATE = "2026-12-19"
_TARGET_DT = date.fromisoformat(TARGET_DATE)
START_DATE = (_TARGET_DT - timedelta(days=6)).isoformat()
BODY_START_DATE = (_TARGET_DT - timedelta(days=89)).isoformat()


def _bench_config(cache_ttl_seconds: int = 60) -> HealthConfig:
    return HealthConfig(
        base_url="http://mi-health.bench",
        enabled=True,
        timeout_seconds=10.0,
        cache_ttl_seconds=cache_ttl_seconds,
        api_key="bench-api-key",
    )


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    pos = (len(ordered) - 1) * pct
    lower = math.floor(pos)
    upper = math.ceil(pos)
    if lower == upper:
        return round(ordered[lower], 3)
    weight = pos - lower
    return round(ordered[lower] * (1.0 - weight) + ordered[upper] * weight, 3)


def _median(values: list[float]) -> float:
    return _percentile(values, 0.50)


def _build_realistic_payloads() -> dict[str, dict[str, Any]]:
    meta = {
        "source": "mi_fitness_cloud",
        "timezone": "Asia/Shanghai",
        "data_as_of": f"{TARGET_DATE}T08:45:00+08:00",
        "last_synced_at": f"{TARGET_DATE}T08:50:12+08:00",
        "stale": False,
    }

    dates = [(_TARGET_DT - timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]

    daily_records = [
        {
            "date": day_str,
            "steps": 7800 + idx * 540,
            "distance_m": 5600 + idx * 380,
            "active_calories_kcal": 380 + idx * 28,
            "total_calories_kcal": 2050 + idx * 35,
            "active_minutes": 42 + idx * 5,
            "standing_hours": 11 + (idx % 3),
        }
        for idx, day_str in enumerate(dates)
    ]

    sleep_nights: list[dict[str, Any]] = []
    for idx, day_str in enumerate(dates):
        stages = [
            {
                "stage": ("light", "deep", "rem", "awake")[(seg + idx) % 4],
                "start": f"{day_str}T{23 - (seg // 8) % 2:02d}:{(seg * 7) % 60:02d}:00+08:00",
                "duration_min": 8 + (seg % 12),
                "hr_avg": 52 + (seg % 9),
                "spo2_avg": 96 + (seg % 3),
            }
            for seg in range(48)
        ]
        sleep_nights.append(
            {
                "date": day_str,
                "bedtime": f"{day_str}T23:12:00+08:00",
                "wake_time": f"{day_str}T06:58:00+08:00",
                "duration_min": 442 + idx * 4,
                "deep_min": 96 + (idx % 4) * 5,
                "light_min": 232 + (idx % 3) * 6,
                "rem_min": 98 + (idx % 5) * 3,
                "awake_min": 16 + (idx % 3) * 2,
                "efficiency": 0.93,
                "score": 82 + (idx % 6),
                "stages": stages,
                "timeline": [{"t": seg * 5, "s": seg % 4} for seg in range(48)],
            }
        )

    workout_types = (
        "outdoor_running",
        "strength_training",
        "cycling",
        "walking",
        "hiit",
    )
    workouts: list[dict[str, Any]] = []
    for idx in range(10):
        w_date = (_TARGET_DT - timedelta(days=idx % 7)).isoformat()
        w_type = workout_types[idx % len(workout_types)]
        workouts.append(
            {
                "id": f"wk-{idx + 1:03d}",
                "type": w_type,
                "title": f"{w_type.replace('_', ' ').title()} #{idx + 1}",
                "start_time": f"{w_date}T{18 - (idx % 3):02d}:15:00+08:00",
                "duration_min": 32 + idx * 4,
                "distance_km": round(4.2 + idx * 0.65, 2) if w_type != "strength_training" else 0.0,
                "calories_kcal": 260 + idx * 35,
                "avg_hr": 134 + idx * 2,
                "max_hr": 164 + idx,
                "training_load": 48 + idx * 6,
                "details": {
                    "notes": f"Simulated workout detail blob for workout {idx + 1}",
                    "zones": [{"zone": z, "minutes": 5 + z} for z in range(1, 6)],
                    "laps": [
                        {"lap": lap, "pace_sec": 310 + lap * 4, "avg_hr": 140 + lap}
                        for lap in range(1, 11)
                    ],
                    "summary_text": "Detailed telemetry " * 35,
                },
                "heart_rate_series": [
                    {"t": sec, "bpm": 120 + (sec % 48)} for sec in range(0, 1200, 20)
                ],
                "track": [
                    {"lat": 31.2304 + pt * 0.0002, "lon": 121.4737 + pt * 0.0003}
                    for pt in range(60)
                ],
            }
        )

    hr_samples = [
        {"ts": f"{TARGET_DATE}T{h:02d}:{m:02d}:00+08:00", "bpm": 56 + ((h * 3 + m) % 34)}
        for h in range(24)
        for m in (0, 30)
    ]
    spo2_samples = [
        {"ts": f"{TARGET_DATE}T{h:02d}:00:00+08:00", "value": 96 + (h % 3)}
        for h in range(24)
    ]
    stress_samples = [
        {"ts": f"{TARGET_DATE}T{h:02d}:00:00+08:00", "value": 24 + ((h * 7) % 42)}
        for h in range(24)
    ]

    return {
        "/api/status": {
            "meta": meta,
            "data": {
                "ok": True,
                "account_connected": True,
                "sync_status": "idle",
                "syncing": False,
                "last_synced_at": meta["last_synced_at"],
                "data_as_of": meta["data_as_of"],
                "stale": False,
                "queue": {"pending": 0},
            },
        },
        "/api/overview": {
            "meta": meta,
            "data": {
                "date": TARGET_DATE,
                "activity_today": {
                    "steps": 9840,
                    "goal_steps": 10000,
                    "distance_m": 7120,
                    "active_calories_kcal": 495,
                    "active_minutes": 62,
                    "hourly": [{"h": h, "steps": 350 + (h % 5) * 90} for h in range(24)],
                },
                "heart_today": {
                    "resting_hr": 54,
                    "avg_hr": 71,
                    "min_hr": 49,
                    "max_hr": 158,
                    "samples": hr_samples,
                },
                "spo2_today": {
                    "avg": 97.4,
                    "min": 94,
                    "max": 99,
                    "samples": spo2_samples,
                },
                "stress_today": {
                    "avg": 38,
                    "min": 19,
                    "max": 68,
                    "level": "normal",
                    "samples": stress_samples,
                },
            },
        },
        "/api/daily": {
            "meta": meta,
            "data": {
                "days": daily_records,
                "summary": {
                    "avg_steps": 9420,
                    "total_steps": 65940,
                    "avg_active_calories_kcal": 464,
                },
            },
        },
        "/api/sleep": {
            "meta": meta,
            "data": {
                "summary": {
                    "nights": 7,
                    "avg_duration_min": 454,
                    "avg_deep_min": 102,
                    "avg_rem_min": 103,
                    "avg_score": 85,
                },
                "nights": sleep_nights,
            },
        },
        "/api/workouts": {
            "meta": meta,
            "data": {
                "summary": {
                    "count": len(workouts),
                    "total_duration_min": sum(item["duration_min"] for item in workouts),
                    "total_calories_kcal": sum(item["calories_kcal"] for item in workouts),
                },
                "workouts": workouts,
            },
        },
        "/api/body": {
            "meta": meta,
            "data": {
                "latest": {
                    "date": TARGET_DATE,
                    "weight_kg": 72.4,
                    "body_fat_pct": 16.8,
                    "muscle_mass_kg": 57.1,
                    "bmi": 22.9,
                    "bmr_kcal": 1710,
                },
                "records": [
                    {"date": d, "weight_kg": round(72.8 - i * 0.06, 2), "body_fat_pct": round(17.1 - i * 0.05, 2)}
                    for i, d in enumerate(dates)
                ],
            },
        },
        "/api/trends": {
            "meta": meta,
            "data": {
                "metric": "steps",
                "granularity": "day",
                "points": [
                    {"date": item["date"], "value": item["steps"]}
                    for item in daily_records
                ],
            },
        },
        "/api/heart-rate": {
            "meta": meta,
            "data": {"summary": {"resting_hr": 54, "avg_hr": 71}, "samples": hr_samples},
        },
        "/api/spo2": {
            "meta": meta,
            "data": {"summary": {"avg": 97.4, "min": 94}, "samples": spo2_samples},
        },
        "/api/stress": {
            "meta": meta,
            "data": {"summary": {"avg": 38, "max": 68}, "samples": stress_samples},
        },
    }


def _make_mock_transport(
    payloads: dict[str, dict[str, Any]],
    *,
    latency_seconds: float,
    counts: Counter[str] | None = None,
) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if counts is not None:
            counts[path] += 1
        if latency_seconds > 0:
            await asyncio.sleep(latency_seconds)
        payload = payloads.get(path)
        if payload is None:
            return httpx.Response(404, json={"detail": f"Unknown path: {path}"})
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


async def _measure_sequential_dashboard(client: Any) -> float:
    samples: list[float] = []
    for _ in range(COLD_ROUNDS):
        t0 = time.perf_counter()
        await client.status()
        await client.overview(TARGET_DATE)
        await client.sleep(START_DATE, TARGET_DATE, include_naps=True)
        await client.daily(START_DATE, TARGET_DATE)
        await client.workouts(START_DATE, TARGET_DATE)
        await client.body(BODY_START_DATE, TARGET_DATE)
        await client.trends("steps", START_DATE, TARGET_DATE, granularity="day")
        samples.append((time.perf_counter() - t0) * 1000.0)
    return _median(samples)


async def _measure_parallel_dashboard(service: HealthService) -> float:
    samples: list[float] = []
    for _ in range(COLD_ROUNDS):
        service.runtime.cache.invalidate_all()
        t0 = time.perf_counter()
        await service.get_dashboard(target_date=TARGET_DATE, days=7, trend_metric="steps")
        samples.append((time.perf_counter() - t0) * 1000.0)
    return _median(samples)


async def _measure_sequential_recovery(client: Any) -> float:
    samples: list[float] = []
    for _ in range(COLD_ROUNDS):
        t0 = time.perf_counter()
        await client.overview(TARGET_DATE)
        await client.sleep(START_DATE, TARGET_DATE, include_naps=True)
        await client.daily(START_DATE, TARGET_DATE)
        await client.workouts(START_DATE, TARGET_DATE)
        await client.body(BODY_START_DATE, TARGET_DATE)
        await client.status()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return _median(samples)


async def _measure_parallel_recovery(service: HealthService) -> tuple[float, Any]:
    samples: list[float] = []
    last_context = None
    for _ in range(COLD_ROUNDS):
        service.runtime.cache.invalidate_all()
        t0 = time.perf_counter()
        last_context = await service.get_recovery_context(target_date=TARGET_DATE, days=7)
        samples.append((time.perf_counter() - t0) * 1000.0)
    return _median(samples), last_context


async def _measure_warm_dashboard(service: HealthService) -> tuple[float, float, float]:
    await service.get_dashboard(target_date=TARGET_DATE, days=7, trend_metric="steps")
    timings: list[float] = []
    for _ in range(WARM_ITERATIONS):
        t0 = time.perf_counter()
        await service.get_dashboard(target_date=TARGET_DATE, days=7, trend_metric="steps")
        timings.append((time.perf_counter() - t0) * 1000.0)
    return (
        _percentile(timings, 0.50),
        _percentile(timings, 0.95),
        _percentile(timings, 0.99),
    )


async def _measure_singleflight(
    payloads: dict[str, dict[str, Any]],
) -> tuple[int, int, float]:
    counts: Counter[str] = Counter()
    runtime = MiHealthRuntime(
        config_loader=_bench_config,
        transport_factory=lambda: _make_mock_transport(
            payloads,
            latency_seconds=ENDPOINT_LATENCY_SECONDS,
            counts=counts,
        ),
    )
    service = HealthService(runtime)
    try:
        await runtime.ensure_client()
        t0 = time.perf_counter()
        results = await asyncio.gather(
            *(
                service.get_metric("daily", start_date=START_DATE, end_date=TARGET_DATE)
                for _ in range(SINGLEFLIGHT_CONCURRENCY)
            )
        )
        wall_ms = (time.perf_counter() - t0) * 1000.0
        if len(results) != SINGLEFLIGHT_CONCURRENCY:
            raise RuntimeError("Unexpected singleflight result count")
        snap = service.get_perf_snapshot()
        upstream_calls = counts["/api/daily"]
        if upstream_calls != snap.upstream_calls:
            raise RuntimeError(
                f"Transport upstream count ({upstream_calls}) != snapshot ({snap.upstream_calls})"
            )
        return upstream_calls, snap.coalesced, round(wall_ms, 2)
    finally:
        await runtime.close()


async def _measure_swr() -> tuple[float, str, int]:
    cache = AsyncSWRSingleflightCache(max_entries=16)
    refresh_done = asyncio.Event()
    try:
        async def load_v1() -> dict[str, Any]:
            return {"version": 1}

        async def load_v2() -> dict[str, Any]:
            await asyncio.sleep(0.08)
            refresh_done.set()
            return {"version": 2}

        async def load_should_not_run() -> dict[str, Any]:
            raise AssertionError("Fresh refreshed entry should be served from cache")

        initial_val, initial_status = await cache.get_or_load(
            "swr:bench", load_v1, ttl_seconds=0.05
        )
        if initial_status != "miss" or initial_val["version"] != 1:
            raise RuntimeError(f"Unexpected initial SWR state: {initial_val}, {initial_status}")

        await asyncio.sleep(0.08)

        t0 = time.perf_counter()
        stale_val, stale_status = await cache.get_or_load(
            "swr:bench", load_v2, ttl_seconds=0.05
        )
        stale_hit_ms = (time.perf_counter() - t0) * 1000.0
        if stale_val["version"] != 1:
            raise RuntimeError(f"Expected stale version 1, got {stale_val}")

        await asyncio.wait_for(refresh_done.wait(), timeout=1.0)
        await asyncio.sleep(0.01)

        fresh_val, fresh_status = await cache.get_or_load(
            "swr:bench", load_should_not_run, ttl_seconds=0.05
        )
        if fresh_status != "hit":
            raise RuntimeError(f"Expected hit after SWR refresh, got {fresh_status}")
        return round(stale_hit_ms, 3), stale_status, int(fresh_val["version"])
    finally:
        await cache.aclose()


async def _measure_cancel_abort(payloads: dict[str, dict[str, Any]]) -> tuple[float, bool]:
    upstream_cancelled = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        try:
            await asyncio.sleep(SLOW_ENDPOINT_SECONDS)
        except asyncio.CancelledError:
            upstream_cancelled.set()
            raise
        return httpx.Response(200, json=payloads["/api/overview"])

    runtime = MiHealthRuntime(
        config_loader=_bench_config,
        transport_factory=lambda: httpx.MockTransport(slow_handler),
    )
    service = HealthService(runtime)
    try:
        await runtime.ensure_client()
        signal = Event()
        task = asyncio.create_task(
            service.get_metric("overview", end_date=TARGET_DATE, signal=signal)
        )
        await asyncio.sleep(CANCEL_TRIGGER_DELAY_SECONDS)
        t_cancel = time.perf_counter()
        signal.set()

        raised_cancelled = False
        try:
            await task
        except (CancelledError, asyncio.CancelledError):
            raised_cancelled = True
        abort_ms = (time.perf_counter() - t_cancel) * 1000.0

        with suppress(TimeoutError):
            await asyncio.wait_for(upstream_cancelled.wait(), timeout=0.5)
        return round(abort_ms, 2), raised_cancelled
    finally:
        await runtime.close()


async def _run_benchmark() -> tuple[dict[str, Any], bool]:
    payloads = _build_realistic_payloads()
    raw_recovery_chars = len(
        json.dumps(
            {
                key: payloads[key]
                for key in (
                    "/api/overview",
                    "/api/sleep",
                    "/api/daily",
                    "/api/workouts",
                    "/api/body",
                    "/api/status",
                )
            },
            ensure_ascii=False,
        )
    )

    runtime = MiHealthRuntime(
        config_loader=_bench_config,
        transport_factory=lambda: _make_mock_transport(
            payloads,
            latency_seconds=ENDPOINT_LATENCY_SECONDS,
        ),
    )
    service = HealthService(runtime)
    try:
        client, _ = await runtime.ensure_client()

        seq_dash_ms = await _measure_sequential_dashboard(client)
        par_dash_ms = await _measure_parallel_dashboard(service)
        dash_speedup = seq_dash_ms / par_dash_ms if par_dash_ms > 0 else 0.0

        seq_rec_ms = await _measure_sequential_recovery(client)
        par_rec_ms, recovery_ctx = await _measure_parallel_recovery(service)
        rec_speedup = seq_rec_ms / par_rec_ms if par_rec_ms > 0 else 0.0

        warm_p50_ms, warm_p95_ms, warm_p99_ms = await _measure_warm_dashboard(service)

        recovery_chars = len(
            json.dumps(recovery_ctx.model_dump(), ensure_ascii=False)
        )
        perf_snapshot = service.get_perf_snapshot().model_dump()
    finally:
        await runtime.close()

    sf_upstream, sf_coalesced, sf_wall_ms = await _measure_singleflight(payloads)
    swr_stale_hit_ms, swr_status, swr_updated_version = await _measure_swr()
    cancel_abort_ms, cancel_raised = await _measure_cancel_abort(payloads)

    checks = {
        "dashboard_speedup": dash_speedup >= SPEEDUP_MIN_RATIO,
        "recovery_speedup": rec_speedup >= SPEEDUP_MIN_RATIO,
        "warm_cache_p95": warm_p95_ms < WARM_P95_MAX_MS,
        "singleflight_upstream_calls": sf_upstream == 1,
        "swr_stale_hit_latency": swr_stale_hit_ms < SWR_STALE_MAX_MS and swr_status == "stale_hit",
        "swr_background_refresh": swr_updated_version == 2,
        "cancel_abort": cancel_raised and cancel_abort_ms < CANCEL_ABORT_MAX_MS,
        "recovery_context_typical": recovery_chars < RECOVERY_TYPICAL_MAX_CHARS,
        "recovery_context_hard_cap": recovery_chars < RECOVERY_HARD_MAX_CHARS,
    }
    all_passed = all(checks.values())

    result: dict[str, Any] = {
        "sequential_dashboard_ms": round(seq_dash_ms, 2),
        "parallel_dashboard_ms": round(par_dash_ms, 2),
        "dashboard_speedup": round(dash_speedup, 2),
        "sequential_recovery_ms": round(seq_rec_ms, 2),
        "parallel_recovery_ms": round(par_rec_ms, 2),
        "recovery_speedup": round(rec_speedup, 2),
        "warm_cache_p50_ms": warm_p50_ms,
        "warm_cache_p95_ms": warm_p95_ms,
        "warm_cache_p99_ms": warm_p99_ms,
        "singleflight_50_upstream_calls": sf_upstream,
        "singleflight_50_coalesced": sf_coalesced,
        "singleflight_50_wall_ms": sf_wall_ms,
        "swr_stale_hit_ms": swr_stale_hit_ms,
        "swr_status": swr_status,
        "swr_updated_version": swr_updated_version,
        "cancel_abort_ms": cancel_abort_ms,
        "cancel_raised": cancel_raised,
        "recovery_context_json_chars": recovery_chars,
        "raw_recovery_json_chars": raw_recovery_chars,
        "perf_snapshot": perf_snapshot,
        "checks": checks,
        "all_passed": all_passed,
    }
    return result, all_passed


def _print_table(result: dict[str, Any]) -> None:
    checks = result["checks"]
    rows = [
        (
            "Dashboard (seq -> par)",
            f"{result['sequential_dashboard_ms']:.2f} ms -> {result['parallel_dashboard_ms']:.2f} ms ({result['dashboard_speedup']:.2f}x)",
            f">= {SPEEDUP_MIN_RATIO:.1f}x",
            checks["dashboard_speedup"],
        ),
        (
            "Recovery (seq -> par)",
            f"{result['sequential_recovery_ms']:.2f} ms -> {result['parallel_recovery_ms']:.2f} ms ({result['recovery_speedup']:.2f}x)",
            f">= {SPEEDUP_MIN_RATIO:.1f}x",
            checks["recovery_speedup"],
        ),
        (
            "Warm cache (200x dash)",
            f"p50={result['warm_cache_p50_ms']:.3f} ms, p95={result['warm_cache_p95_ms']:.3f} ms, p99={result['warm_cache_p99_ms']:.3f} ms",
            f"p95 < {WARM_P95_MAX_MS:.1f} ms",
            checks["warm_cache_p95"],
        ),
        (
            "Singleflight (50x cold)",
            f"upstream={result['singleflight_50_upstream_calls']}, coalesced={result['singleflight_50_coalesced']}, wall={result['singleflight_50_wall_ms']:.2f} ms",
            "upstream == 1",
            checks["singleflight_upstream_calls"],
        ),
        (
            "SWR stale hit",
            f"{result['swr_stale_hit_ms']:.3f} ms (status={result['swr_status']}, refreshed_v={result['swr_updated_version']})",
            f"< {SWR_STALE_MAX_MS:.1f} ms & v=2",
            checks["swr_stale_hit_latency"] and checks["swr_background_refresh"],
        ),
        (
            "Cancel abort (5s slow)",
            f"{result['cancel_abort_ms']:.2f} ms (cancelled={result['cancel_raised']})",
            f"< {CANCEL_ABORT_MAX_MS:.0f} ms",
            checks["cancel_abort"],
        ),
        (
            "Recovery context size",
            f"{result['recovery_context_json_chars']} chars (raw={result['raw_recovery_json_chars']})",
            f"< {RECOVERY_TYPICAL_MAX_CHARS} / < {RECOVERY_HARD_MAX_CHARS}",
            checks["recovery_context_typical"] and checks["recovery_context_hard_cap"],
        ),
    ]

    metric_w = max(len(r[0]) for r in rows)
    val_w = max(len(r[1]) for r in rows)
    target_w = max(len(r[2]) for r in rows)
    header = f"{'Metric':<{metric_w}} | {'Result':<{val_w}} | {'Target':<{target_w}} | Status"
    sep = "-" * len(header)
    print(header)
    print(sep)
    for name, value, target, ok in rows:
        status = "PASS" if ok else "FAIL"
        print(f"{name:<{metric_w}} | {value:<{val_w}} | {target:<{target_w}} | {status}")
    print(sep)


def main() -> int:
    result, all_passed = asyncio.run(_run_benchmark())
    _print_table(result)
    print(f"BENCH_RESULT_JSON={json.dumps(result, ensure_ascii=False)}")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
