from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from app.application.health.models import HealthUpstreamError
from app.application.session.credentials import (
    CREDENTIAL_SAFE_MESSAGE,
    CredentialFilter,
)
from app.health_config import (
    HealthConfigError,
    HealthNotConfigured,
    clear_health_config,
    load_health_config_status,
    save_health_config,
    saved_health_api_key,
)
from app.interfaces.http_api.errors import NO_STORE, check_workout_query, reject

router = APIRouter()
class _HealthBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
class HealthConfigWriteBody(_HealthBody):
    base_url: str
    enabled: bool = True
    timeout_seconds: float = 8.0
    cache_ttl_seconds: int = 60
    api_key: str | None = None
    keep_existing_api_key: bool = False
class HealthConfigTestBody(_HealthBody):
    base_url: str
    api_key: str | None = None
    timeout_seconds: float = 8.0
    use_saved_api_key: bool = False
class HealthSyncRequestBody(_HealthBody):
    data_types: list[str] | None = None
    mode: Literal["incremental", "backfill", "full"] = "incremental"
    start_date: str | None = None
    end_date: str | None = None
def _json(payload: Any, request: Request, status_code: int = 200) -> JSONResponse:
    if CredentialFilter(request.app.state.active_secrets()).contains(payload):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    return JSONResponse(payload, status_code=status_code, headers=NO_STORE)
def _error_response(exc: Exception, request: Request) -> JSONResponse:
    if isinstance(exc, HealthNotConfigured):
        return JSONResponse({"detail": {"code": "health_not_configured", "message": "尚未配置或启用 Mi Health Pro。"}}, status_code=409, headers=NO_STORE)
    if isinstance(exc, HealthConfigError):
        return _json({"detail": {"code": "health_config_error", "message": str(exc)}}, request, status_code=422)
    if isinstance(exc, HealthUpstreamError):
        return _json({"detail": exc.detail()}, request, status_code=exc.http_status)
    raise exc
async def _call(request: Request, coro):
    try:
        res = await coro
    except (HealthNotConfigured, HealthConfigError, HealthUpstreamError) as exc:
        return _error_response(exc, request)
    return _json(res.model_dump() if hasattr(res, "model_dump") else res, request)
@router.get("/api/health-sync/config")
async def get_health_config(request: Request):
    check_workout_query(request, set())
    try:
        return _json(load_health_config_status().model_dump(), request)
    except HealthConfigError as exc:
        return _error_response(exc, request)
@router.put("/api/health-sync/config")
async def put_health_config(payload: HealthConfigWriteBody, request: Request):
    try:
        status = save_health_config(**payload.model_dump())
    except (ValidationError, ValueError):
        return JSONResponse({"detail": {"code": "health_invalid_request", "message": "配置参数不合法，请检查服务地址、超时时间、缓存时长和 API Key。"}}, status_code=422, headers=NO_STORE)
    except HealthConfigError as exc:
        return _error_response(exc, request)
    await request.app.state.mi_health.reconfigure()
    return _json(status.model_dump(), request)
@router.delete("/api/health-sync/config")
async def delete_health_config(request: Request):
    try:
        status = clear_health_config()
    except HealthConfigError as exc:
        return _error_response(exc, request)
    await request.app.state.mi_health.reconfigure()
    return _json(status.model_dump(), request)
@router.post("/api/health-sync/config/test")
async def test_health_config(payload: HealthConfigTestBody, request: Request):
    try:
        api_key = saved_health_api_key() if payload.use_saved_api_key and payload.api_key is None else payload.api_key
    except HealthConfigError as exc:
        return _error_response(exc, request)
    return _json((await request.app.state.health.test_connection(base_url=payload.base_url, api_key=api_key, timeout_seconds=payload.timeout_seconds)).model_dump(), request)
@router.get("/api/health-sync/dashboard")
async def get_health_dashboard(request: Request, date: str | None = None, days: int = Query(default=7, ge=1, le=90), trend_metric: str = "steps"):
    check_workout_query(request, {"date", "days", "trend_metric"})
    return await _call(request, request.app.state.health.get_dashboard(target_date=date, days=days, trend_metric=trend_metric))
@router.get("/api/health-sync/trends")
async def get_health_trends(request: Request, metric: str = "steps", start: str | None = None, end: str | None = None, granularity: Literal["day", "week", "month"] = "day"):
    check_workout_query(request, {"metric", "start", "end", "granularity"})
    return await _call(request, request.app.state.health.get_trends(metric, start=start, end=end, granularity=granularity))
@router.get("/api/health-sync/workouts")
async def get_health_workouts(request: Request, start: str | None = None, end: str | None = None):
    check_workout_query(request, {"start", "end"})
    return await _call(request, request.app.state.health.get_workouts(start=start, end=end))
@router.get("/api/health-sync/status")
async def get_health_status(request: Request):
    check_workout_query(request, set())
    return await _call(request, request.app.state.health.get_status())
@router.post("/api/health-sync/sync")
async def post_health_sync(payload: HealthSyncRequestBody, request: Request):
    return await _call(request, request.app.state.health.trigger_sync(**payload.model_dump()))
@router.get("/api/health-sync/perf")
async def get_health_perf(request: Request):
    check_workout_query(request, set())
    return _json(request.app.state.health.get_perf_snapshot().model_dump(), request)
