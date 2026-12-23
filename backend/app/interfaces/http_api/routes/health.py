from typing import Never

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app.application.health.models import (
    QrPollResponse,
    QrStartResponse,
    SleepSummaryResponse,
    WearableStatusResponse,
)
from app.application.health.service import HealthServiceError, SleepSyncService
from app.health_config import HealthConfigError

router = APIRouter(prefix="/api/health-sync", tags=["health-sync"])
NO_STORE = {"Cache-Control": "no-store"}


class WearableConfigWriteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    region: str | None = None


def _svc(request: Request) -> SleepSyncService:
    svc = getattr(request.app.state, "health", None)
    if svc is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "wearable_unavailable", "message": "手环同步服务未初始化。"},
            headers=NO_STORE,
        )
    return svc


def _json(data: BaseModel) -> JSONResponse:
    return JSONResponse(content=data.model_dump(mode="json"), headers=NO_STORE)


def _handle(exc: Exception) -> Never:
    if isinstance(exc, HealthServiceError):
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
            headers=NO_STORE,
        ) from exc
    if isinstance(exc, HealthConfigError):
        raise HTTPException(
            status_code=500,
            detail={"code": "wearable_config_error", "message": str(exc)},
            headers=NO_STORE,
        ) from exc
    raise exc


@router.get("/status", response_model=WearableStatusResponse)
async def get_status(request: Request) -> JSONResponse:
    try:
        return _json(_svc(request).get_status())
    except (HealthServiceError, HealthConfigError) as exc:
        _handle(exc)


@router.put("/config", response_model=WearableStatusResponse)
async def put_config(body: WearableConfigWriteBody, request: Request) -> JSONResponse:
    try:
        return _json(await _svc(request).set_enabled(body.enabled, body.region))
    except (HealthServiceError, HealthConfigError) as exc:
        _handle(exc)


@router.post("/qr/start", response_model=QrStartResponse)
async def start_qr(request: Request) -> JSONResponse:
    try:
        return _json(await _svc(request).start_qr())
    except (HealthServiceError, HealthConfigError) as exc:
        _handle(exc)


@router.get("/qr/poll", response_model=QrPollResponse)
async def poll_qr(
    request: Request,
    token: str = Query(min_length=1, max_length=256),
) -> JSONResponse:
    try:
        return _json(await _svc(request).poll_qr(token))
    except (HealthServiceError, HealthConfigError) as exc:
        _handle(exc)


@router.post("/disconnect", response_model=WearableStatusResponse)
async def disconnect(request: Request) -> JSONResponse:
    try:
        return _json(await _svc(request).disconnect())
    except (HealthServiceError, HealthConfigError) as exc:
        _handle(exc)


@router.get("/sleep", response_model=SleepSummaryResponse)
async def get_sleep(
    request: Request,
    days: int = Query(default=14, ge=1, le=30),
    refresh: bool = Query(default=False),
) -> JSONResponse:
    try:
        return _json(await _svc(request).get_sleep_summary(days=days, force_refresh=refresh))
    except (HealthServiceError, HealthConfigError) as exc:
        _handle(exc)


@router.post("/sync", response_model=SleepSummaryResponse)
async def sync_sleep(
    request: Request,
    days: int = Query(default=14, ge=1, le=30),
) -> JSONResponse:
    try:
        return _json(await _svc(request).sync_sleep(days=days))
    except (HealthServiceError, HealthConfigError) as exc:
        _handle(exc)
