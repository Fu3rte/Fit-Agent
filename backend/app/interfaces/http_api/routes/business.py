import asyncio
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from app.application.session.credentials import (
    CREDENTIAL_SAFE_MESSAGE,
    CredentialFilter,
)
from app.application.session.runtime import (
    accepting_runs,
    active,
    operation_lock,
    session_gate,
    track,
)
from app.domain.business.errors import ConfirmationNotFound, business_http_status
from app.domain.business.models import (
    CurrentPlan,
    PlanRecord,
    ProfileResponse,
    SaveConfirmationOperation,
    SaveConfirmationRequest,
    WorkoutListArguments,
    WorkoutListResult,
    WorkoutRecord,
)
from app.interfaces.http_api.contracts import (
    ConfirmationOperationResponse,
    PathUUID,
    SaveConfirmationWire,
    WorkoutQuery,
)
from app.interfaces.http_api.errors import NO_STORE, check_workout_query, reject
from app.interfaces.http_api.projections import confirmation_operation_object

router = APIRouter()
def _checked_json(payload, request: Request, *, session_id: str | None = None, status_code: int = 200) -> JSONResponse:
    if CredentialFilter(request.app.state.active_secrets() if session_id is None else request.app.state.active_secrets(session_id)).contains(payload):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    return JSONResponse(payload, status_code=status_code, headers=NO_STORE)
def workout_response(response, request: Request) -> JSONResponse:
    return _checked_json(response.model_dump(), request)
@router.get("/api/profile", response_model=ProfileResponse)
async def get_profile(request: Request):
    return workout_response(await request.app.state.business.profile.get_profile(), request)
@router.get("/api/exercises/equipment", response_model=dict[str, str])
async def get_exercise_equipment(request: Request):
    check_workout_query(request, set())
    return _checked_json(request.app.state.business.exercise_equipment(), request)
@router.get("/api/plans/current", response_model=CurrentPlan)
async def get_current_plan(request: Request):
    check_workout_query(request, set())
    return workout_response(await request.app.state.business.plans.get_current_plan(), request)
@router.get("/api/plans", response_model=list[PlanRecord])
async def list_plans(request: Request):
    check_workout_query(request, set())
    return _checked_json([r.model_dump() for r in await request.app.state.business.plans.list_plans()], request)
@router.get("/api/plans/{plan_id}", response_model=PlanRecord)
async def get_plan(plan_id: PathUUID, request: Request):
    check_workout_query(request, set())
    return workout_response(await request.app.state.business.plans.get_plan(plan_id), request)
@router.get("/api/workouts", response_model=WorkoutListResult)
async def list_workouts(request: Request, query: Annotated[WorkoutQuery, Query()]):
    check_workout_query(request, {"date_from", "date_to", "page", "page_size"})
    return workout_response(await request.app.state.business.workouts.list_workouts(WorkoutListArguments.model_validate(query.model_dump())), request)
@router.get("/api/workouts/{workout_id}", response_model=WorkoutRecord)
async def get_workout(workout_id: PathUUID, request: Request):
    check_workout_query(request, set())
    return workout_response(await request.app.state.business.workouts.get_workout(workout_id), request)
def _confirmation_object(op: SaveConfirmationOperation, status_code: int, request: Request) -> JSONResponse:
    return _checked_json(confirmation_operation_object(op), request, session_id=op.session_id, status_code=status_code)
def _confirmation_post_response(op: SaveConfirmationOperation, request: Request) -> JSONResponse:
    if op.status != "failed":
        return _confirmation_object(op, 200 if op.status == "saved" else 202, request)
    err = op.error
    detail: dict = {"code": err.code, "message": err.message}
    if err.code == "invalid_business_payload":
        detail["errors"] = [i.model_dump() for i in (err.errors or [])]
    if CredentialFilter(request.app.state.active_secrets(op.session_id)).contains(detail):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    return JSONResponse({"detail": detail}, status_code=business_http_status(err.code), headers=NO_STORE)
@router.post(
    "/api/sessions/{session_id}/confirmations",
    response_model=ConfirmationOperationResponse,
    responses={202: {"model": ConfirmationOperationResponse}},
)
async def create_confirmation(session_id: PathUUID, payload: SaveConfirmationWire, request: Request):
    check_workout_query(request, set())
    st, session, oid = request.app.state, str(session_id), str(payload.operation_id)
    req = SaveConfirmationRequest(operation_id=oid, business_kind=payload.business_kind, proposal_id=str(payload.proposal_id), display_entry_id=str(payload.display_entry_id))
    contains = CredentialFilter(st.active_secrets(session)).contains
    async def execute_new():
        try:
            return await st.confirmations.confirm(session, req, trace_store=st.trace_store, sink=st.cloud_trace, contains=contains)
        finally:
            active.release()
    async with operation_lock(oid), session_gate(session):
        try:
            registered = await st.confirmations.get(session, oid)
        except ConfirmationNotFound:
            registered = None
        if registered is not None:
            return _confirmation_post_response(await st.confirmations.confirm(session, req, trace_store=st.trace_store, sink=st.cloud_trace, contains=contains), request)
        if not accepting_runs.is_set():
            reject(409, "run_busy", "服务正在关闭，暂不接受新确认。")
        if not active.acquire(blocking=False):
            reject(409, "run_busy", "已有任务正在执行。")
        task = asyncio.get_running_loop().create_task(execute_new())
        track(task)
        return _confirmation_post_response(await asyncio.shield(task), request)
@router.get("/api/sessions/{session_id}/confirmations/{operation_id}", response_model=ConfirmationOperationResponse)
async def get_confirmation(session_id: PathUUID, operation_id: PathUUID, request: Request):
    check_workout_query(request, set())
    return _confirmation_object(await request.app.state.confirmations.get(str(session_id), str(operation_id)), 200, request)
