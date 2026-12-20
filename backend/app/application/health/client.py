from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import date
from threading import Event
from typing import Any
from urllib.parse import quote

import httpx

from app.ai.types import check_cancelled
from app.application.health.models import HealthUpstreamError

CANCEL_POLL_SECONDS, MAX_SAMPLE_WINDOW_DAYS = 0.05, 6  # 含首尾最多 7 个自然日
MIN_SAMPLE_LIMIT, MAX_SAMPLE_LIMIT, DEFAULT_SAMPLE_LIMIT = 1, 2000, 500
_STATUS_ERRORS: dict[int, tuple[str, str, int]] = {
    401: ("health_auth_failed", "Mi Health Pro 鉴权失败，请检查 API Key。", 401),
    403: ("health_auth_failed", "Mi Health Pro 鉴权失败，请检查 API Key。", 401),
    404: ("health_not_found", "请求的 Mi Health Pro 资源不存在。", 404),
    409: ("health_conflict", "Mi Health Pro 状态冲突（可能尚未登录小米账号）。", 409),
    422: ("health_invalid_request", "Mi Health Pro 请求参数无效。", 422),
}

def _invalid(msg: str) -> HealthUpstreamError: return HealthUpstreamError("health_invalid_request", msg, 422)
def _require_str(val: str, msg: str) -> str:
    cleaned = val.strip() if isinstance(val, str) else ""
    if not cleaned:
        raise _invalid(msg)
    return cleaned
def _parse_iso_date(val: str, label: str) -> date:
    if not isinstance(val, str):
        raise _invalid(f"{label} 日期格式无效，应为 YYYY-MM-DD。")
    try:
        return date.fromisoformat(val.strip())
    except ValueError as exc:
        raise _invalid(f"{label} 日期格式无效，应为 YYYY-MM-DD。") from exc
def _validate_range(start: str, end: str, *, max_days: int | None = None) -> tuple[str, str]:
    s, e = _parse_iso_date(start, "开始日期"), _parse_iso_date(end, "结束日期")
    if e < s:
        raise _invalid("结束日期不能早于开始日期。")
    if max_days is not None and (e - s).days > max_days:
        raise HealthUpstreamError("health_window_too_large", "原始采样查询时间窗口最多支持 7 天（含首尾）。", 422)
    return s.isoformat(), e.isoformat()
def _map_http_status_error(status: int) -> HealthUpstreamError:
    mapped = _STATUS_ERRORS.get(status)
    return HealthUpstreamError(*mapped) if mapped else HealthUpstreamError("health_upstream_error", f"Mi Health Pro {'服务异常' if status >= 500 else '请求失败'}（HTTP {status}）。", 502)
async def _cancel_task(task: asyncio.Task[Any]) -> None:
    task.cancel()
    with suppress(BaseException):
        await task

class MiHealthClient:
    def __init__(
        self, base_url: str, *, api_key: str | None = None,
        timeout_seconds: float = 8.0, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = _require_str(base_url, "Mi Health Pro 服务地址不能为空。").rstrip("/")
        if not self._base_url:
            raise _invalid("Mi Health Pro 服务地址不能为空。")
        key = api_key.strip() if isinstance(api_key, str) else ""
        self._has_api_key, self._timeout_seconds, self._closed = bool(key), float(timeout_seconds), False
        self._client = httpx.AsyncClient(
            base_url=self._base_url, follow_redirects=False, transport=transport,
            headers={"Accept": "application/json", **({"X-API-Key": key} if key else {})},
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=60.0),
            timeout=httpx.Timeout(connect=3.0, read=self._timeout_seconds, write=5.0, pool=3.0),
        )
    async def __aenter__(self) -> MiHealthClient: return self
    async def __aexit__(self, exc_type, exc, exc_tb) -> None: await self.aclose()
    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            await self._client.aclose()
    async def _request(
        self, method: str, path: str, *, params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None, signal: Event | None = None,
    ) -> dict[str, Any]:
        check_cancelled(signal)
        clean_params = {k: v for k, v in params.items() if v is not None} if params is not None else None
        async def send() -> dict[str, Any]:
            try:
                resp = await self._client.request(method, path, params=clean_params, json=json_body)
            except httpx.TimeoutException as exc:
                raise HealthUpstreamError("health_timeout", "连接 Mi Health Pro 超时。", 504) from exc
            except (httpx.ConnectError, httpx.RequestError) as exc:
                raise HealthUpstreamError("health_unreachable", "无法连接到 Mi Health Pro 服务，请确认其已启动。", 503) from exc
            if resp.status_code >= 400:
                raise _map_http_status_error(resp.status_code)
            try:
                payload = resp.json()
            except ValueError as exc:
                raise HealthUpstreamError("health_invalid_response", "Mi Health Pro 返回了无效数据。", 502) from exc
            if not isinstance(payload, dict):
                raise HealthUpstreamError("health_invalid_response", "Mi Health Pro 返回了无效数据。", 502)
            return payload
        if signal is None:
            return await send()
        task = asyncio.ensure_future(send())
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=CANCEL_POLL_SECONDS)
                if task in done:
                    res = task.result()
                    check_cancelled(signal)
                    return res
                if signal.is_set():
                    await _cancel_task(task)
                    check_cancelled(signal)
        except asyncio.CancelledError:
            await _cancel_task(task)
            raise
    async def _range_get(self, path: str, start: str, end: str, *, signal: Event | None = None, **extra: Any) -> dict[str, Any]:
        s, e = _validate_range(start, end)
        return await self._request("GET", path, params={"start": s, "end": e, **extra}, signal=signal)
    async def _sample_get(self, path: str, start: str, end: str, limit: int, *, signal: Event | None = None, **extra: Any) -> dict[str, Any]:
        s, e = _validate_range(start, end, max_days=MAX_SAMPLE_WINDOW_DAYS)
        return await self._request("GET", path, params={"start": s, "end": e, "limit": max(MIN_SAMPLE_LIMIT, min(MAX_SAMPLE_LIMIT, int(limit))), **extra}, signal=signal)
    async def health_check(self, *, signal: Event | None = None) -> dict[str, Any]: return await self._request("GET", "/api/health", signal=signal)
    async def status(self, *, signal: Event | None = None) -> dict[str, Any]: return await self._request("GET", "/api/status", signal=signal)
    async def coverage(self, *, signal: Event | None = None) -> dict[str, Any]: return await self._request("GET", "/api/coverage", signal=signal)
    async def overview(self, date: str | None = None, *, signal: Event | None = None) -> dict[str, Any]:
        return await self._request("GET", "/api/overview", params={"date": _parse_iso_date(date, "日期").isoformat()} if date is not None else None, signal=signal)
    async def daily(self, start: str, end: str, *, signal: Event | None = None) -> dict[str, Any]: return await self._range_get("/api/daily", start, end, signal=signal)
    async def heart_rate(self, start: str, end: str, *, sample_type: str | None = None, limit: int = DEFAULT_SAMPLE_LIMIT, signal: Event | None = None) -> dict[str, Any]:
        return await self._sample_get("/api/heart-rate", start, end, limit, signal=signal, sample_type=sample_type)
    async def sleep(self, start: str, end: str, *, include_naps: bool = True, signal: Event | None = None) -> dict[str, Any]:
        return await self._range_get("/api/sleep", start, end, signal=signal, include_naps=str(bool(include_naps)).lower())
    async def spo2(self, start: str, end: str, *, limit: int = DEFAULT_SAMPLE_LIMIT, signal: Event | None = None) -> dict[str, Any]:
        return await self._sample_get("/api/spo2", start, end, limit, signal=signal)
    async def stress(self, start: str, end: str, *, limit: int = DEFAULT_SAMPLE_LIMIT, signal: Event | None = None) -> dict[str, Any]:
        return await self._sample_get("/api/stress", start, end, limit, signal=signal)
    async def workouts(self, start: str, end: str, *, signal: Event | None = None) -> dict[str, Any]: return await self._range_get("/api/workouts", start, end, signal=signal)
    async def workout_detail(self, workout_id: str, *, signal: Event | None = None) -> dict[str, Any]:
        return await self._request("GET", f"/api/workouts/{quote(_require_str(workout_id, '运动记录 ID 不能为空。'), safe='')}", signal=signal)
    async def body(self, start: str, end: str, *, signal: Event | None = None) -> dict[str, Any]: return await self._range_get("/api/body", start, end, signal=signal)
    async def trends(self, metric: str, start: str, end: str, *, granularity: str = "day", signal: Event | None = None) -> dict[str, Any]:
        return await self._range_get("/api/trends", start, end, signal=signal, metric=_require_str(metric, "趋势指标名称不能为空。"), granularity=granularity)
    async def trigger_sync(
        self, *, data_types: list[str] | None = None, mode: str = "incremental",
        start_date: str | None = None, end_date: str | None = None, signal: Event | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"mode": mode}
        if data_types is not None:
            body["data_types"] = list(data_types)
        if start_date is not None:
            body["start_date"] = _parse_iso_date(start_date, "开始日期").isoformat()
        if end_date is not None:
            body["end_date"] = _parse_iso_date(end_date, "结束日期").isoformat()
        return await self._request("POST", "/api/sync", json_body=body, signal=signal)
