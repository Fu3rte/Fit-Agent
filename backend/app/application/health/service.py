from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import CancelledError
from datetime import date, datetime, timedelta, timezone, tzinfo
from threading import Event
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.ai.types import check_cancelled
from app.application.health.client import DEFAULT_SAMPLE_LIMIT, MiHealthClient
from app.application.health.models import (
    HealthConnectionTestResult,
    HealthDashboardResponse,
    HealthMeta,
    HealthPerfSnapshot,
    HealthRecoveryContext,
    HealthUpstreamError,
    ttl_for_endpoint,
)
from app.application.health.runtime import MiHealthRuntime
from app.health_config import HealthNotConfigured


def _load_business_timezone() -> tzinfo:
    try:
        return ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=8), name="Asia/Shanghai")

BUSINESS_TIMEZONE = _load_business_timezone()
_CANCEL = (CancelledError, asyncio.CancelledError)
_RAW_SAMPLE_METRICS = frozenset({"heart_rate", "spo2", "stress"})
_VERBOSE_SAMPLE_KEYS = frozenset({"samples", "items", "series", "hourly", "buckets", "points", "raw"})
_VERBOSE_STAGE_KEYS = frozenset({"stages", "segments", "timeline", "samples", "raw", "hypnogram"})
_VERBOSE_WORKOUT_KEYS = frozenset({"details", "samples", "track", "points", "laps", "raw", "heart_rate_series", "gps"})
_SYNC_KEYS = ("ok", "account_connected", "connected", "logged_in", "sync_status", "syncing", "last_synced_at", "data_as_of", "stale", "last_error", "queue", "sync")
_MetricArgs = tuple[str, str, int, str, str]
_MetricSpec = tuple[int, Callable[[_MetricArgs], str], Callable[[MiHealthClient, _MetricArgs, Event | None], Awaitable[dict[str, Any]]]]
_METRIC_SPECS: dict[str, _MetricSpec] = {
    "overview": (1, lambda a: f"overview:{a[1]}", lambda c, a, s: c.overview(a[1], signal=s)),
    "daily": (7, lambda a: f"daily:{a[0]}:{a[1]}", lambda c, a, s: c.daily(a[0], a[1], signal=s)),
    "sleep": (7, lambda a: f"sleep:{a[0]}:{a[1]}:1", lambda c, a, s: c.sleep(a[0], a[1], include_naps=True, signal=s)),
    "workouts": (7, lambda a: f"workouts:{a[0]}:{a[1]}", lambda c, a, s: c.workouts(a[0], a[1], signal=s)),
    "body": (90, lambda a: f"body:{a[0]}:{a[1]}", lambda c, a, s: c.body(a[0], a[1], signal=s)),
    "heart_rate": (1, lambda a: f"heart_rate:{a[0]}:{a[1]}:{a[2]}", lambda c, a, s: c.heart_rate(a[0], a[1], limit=a[2], signal=s)),
    "spo2": (1, lambda a: f"spo2:{a[0]}:{a[1]}:{a[2]}", lambda c, a, s: c.spo2(a[0], a[1], limit=a[2], signal=s)),
    "stress": (1, lambda a: f"stress:{a[0]}:{a[1]}:{a[2]}", lambda c, a, s: c.stress(a[0], a[1], limit=a[2], signal=s)),
    "trends": (7, lambda a: f"trends:{a[3]}:{a[0]}:{a[1]}:{a[4]}", lambda c, a, s: c.trends(a[3], a[0], a[1], granularity=a[4], signal=s)),
}
_BatchSpec = tuple[str, str, str, Callable[[], Awaitable[dict[str, Any]]]]

def default_business_today() -> str: return datetime.now(BUSINESS_TIMEZONE).date().isoformat()
def _clamp_days(days: int, *, minimum: int = 1, maximum: int = 90) -> int: return max(minimum, min(maximum, int(days)))
def _strip_keys(obj: dict[str, Any], excluded: frozenset[str]) -> dict[str, Any]: return {k: v for k, v in obj.items() if k not in excluded}
def _sort_key_fn(fields: tuple[str, ...]) -> Callable[[dict[str, Any]], str]:
    return lambda item: str(next((item[f] for f in fields if item.get(f)), ""))
def _resolve_date_range(target_date: str | None, days: int) -> tuple[str, str]:
    end_str = target_date.strip() if isinstance(target_date, str) and target_date.strip() else default_business_today()
    try:
        end_dt = date.fromisoformat(end_str)
    except ValueError as exc:
        raise HealthUpstreamError("health_invalid_request", "日期格式无效，应为 YYYY-MM-DD。", 422) from exc
    return (end_dt - timedelta(days=max(0, days - 1))).isoformat(), end_dt.isoformat()
def _resolve_bounds(start: str | None, end: str | None, default_days: int) -> tuple[str, str]:
    end_str = end.strip() if isinstance(end, str) and end.strip() else default_business_today()
    return (start.strip(), end_str) if start and start.strip() else ((end_str, end_str) if default_days <= 1 else _resolve_date_range(end_str, default_days))
def _unwrap_payload(payload: dict[str, Any] | None) -> tuple[Any, dict[str, Any]]:
    if not isinstance(payload, dict):
        return payload, {}
    meta, data = payload["meta"] if isinstance(payload.get("meta"), dict) else {}, payload.get("data")
    return (data, meta) if isinstance(data, (dict, list)) else (payload, meta)
def _unwrap_list(data: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    src = data if isinstance(data, list) else (next((data[k] for k in keys if isinstance(data.get(k), list)), []) if isinstance(data, dict) else [])
    return [item for item in src if isinstance(item, dict)]
def _latest_by(data: Any, list_keys: tuple[str, ...], date_fields: tuple[str, ...], strip: frozenset[str]) -> dict[str, Any] | None:
    if isinstance(data, dict) and isinstance(data.get("latest"), dict):
        return _strip_keys(data["latest"], strip)
    items = _unwrap_list(data, list_keys)
    return _strip_keys(max(items, key=_sort_key_fn(date_fields)), strip) if items else None
def _pick_latest_str(cur: str | None, cand: Any) -> str | None:
    cleaned = cand.strip() if isinstance(cand, str) else ""
    return cleaned if cleaned and (cur is None or cleaned > cur) else cur
def _extract_meta(envelopes: list[dict[str, Any]], cache_statuses: list[str]) -> HealthMeta:
    source, tz_name, data_as_of, last_synced_at, any_stale = "mi_fitness_cloud", "Asia/Shanghai", None, None, False
    for env in (e for e in envelopes if isinstance(e, dict)):
        nested = env["meta"] if isinstance(env.get("meta"), dict) else {}
        for src in (nested, env):
            source = src["source"].strip() if isinstance(src.get("source"), str) and src["source"].strip() else source
            tz_name = src["timezone"].strip() if isinstance(src.get("timezone"), str) and src["timezone"].strip() else tz_name
            data_as_of = _pick_latest_str(data_as_of, src.get("data_as_of"))
            last_synced_at = _pick_latest_str(last_synced_at, src.get("last_synced_at"))
            any_stale = any_stale or src.get("stale") is True
        for sk in ("sync", "sync_state"):
            if isinstance(env.get(sk), dict):
                last_synced_at = _pick_latest_str(last_synced_at, env[sk].get("last_synced_at"))
                data_as_of = _pick_latest_str(data_as_of, env[sk].get("data_as_of"))
    fb = any(s == "fallback" for s in cache_statuses)
    return HealthMeta(
        source=source, timezone=tz_name, data_as_of=data_as_of, last_synced_at=last_synced_at, stale=any_stale or fb,
        cache_hit=bool(cache_statuses) and all(s in {"hit", "stale_hit"} for s in cache_statuses),
        cache_fallback=fb, cache_stale_served=any(s == "stale_hit" for s in cache_statuses),
        fetched_at=datetime.now(BUSINESS_TIMEZONE).isoformat(timespec="seconds"),
    )
def _extract_overview_sections(env: dict[str, Any] | None) -> tuple[dict[str, Any] | None, ...]:
    data, _ = _unwrap_payload(env)
    if not isinstance(data, dict):
        return None, None, None, None
    def pick(*keys: str) -> dict[str, Any] | None:
        return next((_strip_keys(data[k], _VERBOSE_SAMPLE_KEYS) for k in keys if isinstance(data.get(k), dict)), None)
    return pick("activity_today", "activity"), pick("heart_today", "heart_rate", "heart"), pick("spo2_today", "spo2"), pick("stress_today", "stress")
def _extract_sleep_compact(env: dict[str, Any] | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    data, _ = _unwrap_payload(env)
    if not isinstance(data, dict):
        return None, None
    return (
        data["summary"] if isinstance(data.get("summary"), dict) else None,
        _latest_by(data, ("nights", "records", "items", "sessions"), ("date", "sleep_date", "wake_time", "end_time"), _VERBOSE_STAGE_KEYS),
    )
def _extract_workouts_compact(env: dict[str, Any] | None, *, limit: int = 8) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    data, _ = _unwrap_payload(env)
    if not isinstance(data, (list, dict)):
        return [], None
    items = _unwrap_list(data, ("workouts", "items", "records", "sessions"))
    items.sort(key=_sort_key_fn(("start_time", "started_at", "date")), reverse=True)
    return [_strip_keys(i, _VERBOSE_WORKOUT_KEYS) for i in items[:limit]], (data["summary"] if isinstance(data, dict) and isinstance(data.get("summary"), dict) else None)
def _extract_sync_summary(env: dict[str, Any] | None) -> dict[str, Any] | None:
    data, meta = _unwrap_payload(env)
    if not isinstance(data, dict):
        return None
    summary = {k: data[k] for k in _SYNC_KEYS if k in data}
    for k in ("last_synced_at", "data_as_of", "stale"):
        if k not in summary and meta.get(k) is not None:
            summary[k] = meta[k]
    return summary or None
def _compact_samples_payload(payload: dict[str, Any], *, max_samples: int = 20) -> dict[str, Any]:
    data, _ = _unwrap_payload(payload)
    if isinstance(data, list):
        return {"samples": data[-max_samples:], "total_samples": len(data), "samples_truncated": len(data) > max_samples}
    if not isinstance(data, dict):
        return payload
    out = dict(data)
    for key in ("samples", "items", "records"):
        val = out.get(key)
        if isinstance(val, list) and len(val) > max_samples:
            out["total_samples"], out["samples_truncated"], out[key] = len(val), True, val[-max_samples:]
    return out
def _format_warning(label: str, exc: BaseException) -> str:
    return f"{label}数据暂时不可用：{exc.message}" if isinstance(exc, HealthUpstreamError) else f"{label}数据暂时不可用。"

class HealthService:
    def __init__(self, runtime: MiHealthRuntime | None = None) -> None: self._runtime = runtime or MiHealthRuntime()
    @property
    def runtime(self) -> MiHealthRuntime: return self._runtime
    async def _fetch_cached(
        self, kind: str, cache_key: str, loader: Callable[[], Awaitable[dict[str, Any]]],
        *, base_ttl: int, signal: Event | None = None,
    ) -> tuple[dict[str, Any], str]:
        return await self._runtime.cache.get_or_load(cache_key, loader, ttl_seconds=float(ttl_for_endpoint(kind, base_ttl)), signal=signal)
    async def _fetch_single(
        self, out_key: str, kind: str, cache_key: str,
        loader: Callable[[MiHealthClient], Awaitable[dict[str, Any]]], signal: Event | None,
    ) -> dict[str, Any]:
        check_cancelled(signal)
        client, cfg = await self._runtime.ensure_client(signal=signal)
        payload, status = await self._fetch_cached(kind, cache_key, lambda: loader(client), base_ttl=cfg.cache_ttl_seconds, signal=signal)
        return {"meta": _extract_meta([payload], [status]).model_dump(), out_key: payload}
    async def _fetch_batch(self, base_ttl: int, specs: list[_BatchSpec], signal: Event | None) -> tuple[dict[str, dict[str, Any]], HealthMeta, list[str]]:
        raw = await asyncio.gather(*(self._fetch_cached(k, key, ld, base_ttl=base_ttl, signal=signal) for k, _, key, ld in specs), return_exceptions=True)
        self._raise_if_cancelled_or_all_failed(raw)
        sections, envelopes, statuses, warnings = {}, [], [], []
        for (name, label, _, _), res in zip(specs, raw, strict=True):
            if isinstance(res, BaseException):
                warnings.append(_format_warning(label, res))
            else:
                sections[name] = res[0]
                envelopes.append(res[0])
                statuses.append(res[1])
        return sections, _extract_meta(envelopes, statuses), warnings
    @staticmethod
    def _core_specs(client: MiHealthClient, start: str, end: str, body_start: str, signal: Event | None) -> list[_BatchSpec]:
        return [
            ("overview", "今日概览", f"overview:{end}", lambda: client.overview(end, signal=signal)),
            ("sleep", "睡眠", f"sleep:{start}:{end}:1", lambda: client.sleep(start, end, include_naps=True, signal=signal)),
            ("daily", "每日汇总", f"daily:{start}:{end}", lambda: client.daily(start, end, signal=signal)),
            ("workouts", "运动记录", f"workouts:{start}:{end}", lambda: client.workouts(start, end, signal=signal)),
            ("body", "身体成分", f"body:{body_start}:{end}", lambda: client.body(body_start, end, signal=signal)),
            ("status", "同步状态", "status", lambda: client.status(signal=signal)),
        ]
    async def get_recovery_context(self, target_date: str | None = None, days: int = 7, *, signal: Event | None = None) -> HealthRecoveryContext:
        check_cancelled(signal)
        resolved_days = _clamp_days(days, minimum=1, maximum=30)
        start, end = _resolve_date_range(target_date, resolved_days)
        body_start, _ = _resolve_date_range(end, 90)
        client, cfg = await self._runtime.ensure_client(signal=signal)
        sections, meta, warnings = await self._fetch_batch(cfg.cache_ttl_seconds, self._core_specs(client, start, end, body_start, signal), signal)
        act, hr, spo2, stress = _extract_overview_sections(sections.get("overview"))
        sleep_summary, sleep_latest = _extract_sleep_compact(sections.get("sleep"))
        recent_workouts, workouts_summary = _extract_workouts_compact(sections.get("workouts"), limit=8)
        body_latest = _latest_by(_unwrap_payload(sections.get("body"))[0], ("records", "items", "measurements", "entries"), ("measured_at", "timestamp", "date"), frozenset({"raw"}))
        return HealthRecoveryContext(
            date=end, days=resolved_days, meta=meta, activity_today=act, heart_today=hr,
            sleep_summary=sleep_summary, sleep_latest=sleep_latest, spo2_today=spo2, stress_today=stress,
            body_latest=body_latest, recent_workouts=recent_workouts, workouts_summary=workouts_summary,
            sync_summary=_extract_sync_summary(sections.get("status")), warnings=warnings,
        )
    async def get_dashboard(self, target_date: str | None = None, days: int = 7, trend_metric: str = "steps", *, signal: Event | None = None) -> HealthDashboardResponse:
        check_cancelled(signal)
        resolved_days = _clamp_days(days, minimum=1, maximum=90)
        start, end = _resolve_date_range(target_date, resolved_days)
        body_start, _ = _resolve_date_range(end, max(90, resolved_days))
        metric = (trend_metric.strip() if isinstance(trend_metric, str) else "") or "steps"
        client, cfg = await self._runtime.ensure_client(signal=signal)
        specs = self._core_specs(client, start, end, body_start, signal) + [
            ("trends", "趋势", f"trends:{metric}:{start}:{end}:day", lambda: client.trends(metric, start, end, granularity="day", signal=signal)),
        ]
        sections, meta, warnings = await self._fetch_batch(cfg.cache_ttl_seconds, specs, signal)
        return HealthDashboardResponse(
            date=end, days=resolved_days, trend_metric=metric, meta=meta,
            overview=sections.get("overview"), daily=sections.get("daily"), sleep=sections.get("sleep"),
            workouts=sections.get("workouts"), body=sections.get("body"), trends=sections.get("trends"),
            status=sections.get("status"), perf=self.get_perf_snapshot(), warnings=warnings,
        )
    async def get_metric(
        self, metric: str, *, start_date: str | None = None, end_date: str | None = None,
        trend_metric: str | None = None, granularity: str = "day", limit: int | None = None, signal: Event | None = None,
    ) -> dict[str, Any]:
        check_cancelled(signal)
        norm = metric.strip().lower().replace("-", "_") if isinstance(metric, str) else ""
        spec = _METRIC_SPECS.get(norm)
        if spec is None:
            raise HealthUpstreamError("health_invalid_request", f"不支持的健康指标类型：{metric}", 422)
        default_days, key_fn, client_fn = spec
        client, cfg = await self._runtime.ensure_client(signal=signal)
        start, end = _resolve_bounds(start_date, end_date, default_days)
        t_metric = (trend_metric.strip() if isinstance(trend_metric, str) else "") or "steps"
        args: _MetricArgs = (start, end, limit if limit is not None else DEFAULT_SAMPLE_LIMIT, t_metric, granularity)
        payload, status = await self._fetch_cached(norm, key_fn(args), lambda: client_fn(client, args, signal), base_ttl=cfg.cache_ttl_seconds, signal=signal)
        data_out = _compact_samples_payload(payload, max_samples=20) if norm in _RAW_SAMPLE_METRICS else _unwrap_payload(payload)[0]
        return {"metric": norm, "start_date": start, "end_date": end, "meta": _extract_meta([payload], [status]).model_dump(), "data": data_out}
    async def get_status(self, *, signal: Event | None = None) -> dict[str, Any]:
        return await self._fetch_single("status", "status", "status", lambda c: c.status(signal=signal), signal)
    async def get_workouts(self, start: str | None = None, end: str | None = None, *, signal: Event | None = None) -> dict[str, Any]:
        s, e = _resolve_bounds(start, end, 7)
        return await self._fetch_single("workouts", "workouts", f"workouts:{s}:{e}", lambda c: c.workouts(s, e, signal=signal), signal)
    async def get_trends(self, metric: str, start: str | None = None, end: str | None = None, granularity: str = "day", *, signal: Event | None = None) -> dict[str, Any]:
        s, e = _resolve_bounds(start, end, 30)
        return await self._fetch_single("trends", "trends", f"trends:{metric}:{s}:{e}:{granularity}", lambda c: c.trends(metric, s, e, granularity=granularity, signal=signal), signal)
    async def trigger_sync(
        self, *, data_types: list[str] | None = None, mode: str = "incremental",
        start_date: str | None = None, end_date: str | None = None, signal: Event | None = None,
    ) -> dict[str, Any]:
        check_cancelled(signal)
        client, _ = await self._runtime.ensure_client(signal=signal)
        res = await client.trigger_sync(data_types=data_types, mode=mode, start_date=start_date, end_date=end_date, signal=signal)
        self._runtime.cache.invalidate_all()
        return res
    async def test_connection(
        self, *, base_url: str, api_key: str | None = None, timeout_seconds: float = 8.0, signal: Event | None = None
    ) -> HealthConnectionTestResult:
        check_cancelled(signal)
        started = time.monotonic()
        def elapsed() -> int: return int((time.monotonic() - started) * 1000)
        try:
            async with MiHealthClient(base_url, api_key=api_key, timeout_seconds=timeout_seconds) as client:
                await client.health_check(signal=signal)
                latency_ms, connected, last_synced, cov, msg = elapsed(), None, None, [], "连接成功。"
                try:
                    sync = _extract_sync_summary(await client.status(signal=signal)) or {}
                except _CANCEL:
                    raise
                except HealthUpstreamError as exc:
                    if exc.code == "health_auth_failed":
                        return HealthConnectionTestResult(ok=False, message=exc.message, latency_ms=latency_ms)
                    msg = f"服务可达，但状态接口暂不可用：{exc.message}"
                else:
                    connected = next((sync[k] for k in ("account_connected", "connected", "logged_in") if isinstance(sync.get(k), bool)), None)
                    last_synced = _pick_latest_str(None, sync.get("last_synced_at"))
                try:
                    cov = _unwrap_list(_unwrap_payload(await client.coverage(signal=signal))[0], ("types", "coverage", "items", "data_types"))
                except _CANCEL:
                    raise
                except HealthUpstreamError:
                    cov = []
                if connected is not None:
                    msg = "连接成功，小米账号已连接。" if connected else "服务可达，但尚未登录小米账号。"
                return HealthConnectionTestResult(ok=True, message=msg, latency_ms=latency_ms, account_connected=connected, coverage_types=cov, last_synced_at=last_synced)
        except _CANCEL:
            raise
        except HealthUpstreamError as exc:
            return HealthConnectionTestResult(ok=False, message=exc.message, latency_ms=elapsed())
        except Exception:
            return HealthConnectionTestResult(ok=False, message="连接测试失败，请检查服务地址和网络。", latency_ms=elapsed())
    def get_perf_snapshot(self) -> HealthPerfSnapshot: return self._runtime.cache.snapshot()
    @staticmethod
    def _raise_if_cancelled_or_all_failed(results: list[Any]) -> None:
        for item in results:
            if isinstance(item, _CANCEL):
                raise item
        if all(isinstance(item, BaseException) for item in results):
            if all(isinstance(item, HealthNotConfigured) for item in results):
                raise results[0]
            raise next((item for item in results if isinstance(item, HealthUpstreamError)), results[0])
