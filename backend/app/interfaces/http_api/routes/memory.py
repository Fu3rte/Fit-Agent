from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app.domain.memory.models import (
    DreamRun,
    DreamTier,
    MemoryWikiDetail,
    MemoryWikiEntry,
)
from app.interfaces.http_api.errors import NO_STORE, reject

router = APIRouter()


class MemoryPreviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[MemoryWikiEntry]
    total_active: int
    last_dream_at: int | None = None


class MemoryDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    deleted: bool


class DreamTriggerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tier: Literal["light", "deep"]
    session_id: str | None = None


class DreamTriggerResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run: DreamRun | None = None


class DreamRunListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    runs: list[DreamRun]


@router.get("/api/memory/preview", response_model=MemoryPreviewResponse)
async def get_memory_preview(request: Request, limit: int = Query(default=8, ge=1, le=50)):
    memory = request.app.state.memory
    items = await memory.get_preview_memories(limit=limit)
    total_active = await memory.count_active_memories()
    last_dream_at = await memory.last_completed_dream_at()
    payload = MemoryPreviewResponse(items=items, total_active=total_active, last_dream_at=last_dream_at)
    return JSONResponse(payload.model_dump(), headers=NO_STORE)


@router.get("/api/memory/dreams", response_model=DreamRunListResponse)
async def list_dreams(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    tier: DreamTier | None = Query(default=None),
):
    runs = await request.app.state.memory.list_dream_runs(limit=limit, tier=tier)
    return JSONResponse(DreamRunListResponse(runs=runs).model_dump(), headers=NO_STORE)


@router.post("/api/memory/dream", response_model=DreamTriggerResponse)
async def trigger_dream(payload: DreamTriggerRequest, request: Request):
    run = await request.app.state.dream_scheduler.trigger_manual(payload.tier, session_id=payload.session_id)
    return JSONResponse(DreamTriggerResponse(run=run).model_dump(), headers=NO_STORE)


@router.get("/api/memory/{wiki_id}", response_model=MemoryWikiDetail)
async def get_memory_detail(wiki_id: str, request: Request, include_history: bool = Query(default=False)):
    detail = await request.app.state.memory.read_memory(wiki_id, include_history=include_history)
    if detail is None:
        reject(404, "memory_not_found", "记忆条目不存在。")
    return JSONResponse(detail.model_dump(), headers=NO_STORE)


@router.delete("/api/memory/{wiki_id}", response_model=MemoryDeleteResponse)
async def delete_memory(wiki_id: str, request: Request):
    deleted = await request.app.state.memory.delete_memory(wiki_id, reason="user_delete")
    if not deleted:
        reject(404, "memory_not_found", "记忆条目不存在。")
    return JSONResponse(MemoryDeleteResponse(id=wiki_id, deleted=True).model_dump(), headers=NO_STORE)
