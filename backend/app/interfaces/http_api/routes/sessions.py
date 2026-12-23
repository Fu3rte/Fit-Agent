import asyncio
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.application.session.credentials import (
    CREDENTIAL_SAFE_MESSAGE,
    CredentialFilter,
)
from app.application.session.runtime import runs, runs_lock, session_gate, track
from app.domain.session.errors import SessionConflict, SessionError
from app.interfaces.http_api.contracts import (
    AttachmentContentResponse,
    CreateSessionRequest,
    OperationQueryResponse,
    PathUUID,
    RunSteeringListResponse,
    SessionDeleteResponse,
    SessionHistoryResponse,
    SessionListResponse,
    SessionResponse,
    SessionRunListResponse,
    SessionRunResponse,
)
from app.interfaces.http_api.errors import (
    NO_STORE,
    check_workout_query,
    reject,
    reject_session_error,
)
from app.interfaces.http_api.projections import (
    attachment_object,
    confirmation_operation_object,
    history_entry,
    history_steering,
    pending_reference,
    run_object,
    session_object,
    steering_object,
)

router = APIRouter()
def _checked_json(payload, secrets, status_code: int = 200) -> JSONResponse:
    if CredentialFilter(secrets).contains(payload):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    return JSONResponse(payload, status_code=status_code, headers=NO_STORE)
@router.post(
    "/api/sessions",
    response_model=SessionResponse,
    responses={201: {"model": SessionResponse}},
)
async def create_session(payload: CreateSessionRequest, request: Request):
    try:
        created, session = await request.app.state.session_service.create_session_result(str(payload.session_id), payload.title, credentials=request.app.state.active_secrets())
    except SessionConflict:
        reject(409, "session_conflict", "会话标题冲突。")
    except SessionError as exc:
        reject_session_error(exc)
    return JSONResponse(session_object(session), status_code=201 if created else 200)
@router.get("/api/sessions", response_model=SessionListResponse)
async def list_sessions(request: Request):
    ordered = sorted(await request.app.state.session_queries.list_sessions(), key=lambda s: (s.updated_at, s.id), reverse=True)
    return _checked_json({"sessions": [session_object(s) for s in ordered]}, request.app.state.active_secrets())
async def drain_session_runs(session_id: str) -> None:
    with runs_lock:
        states = [s for s in runs.values() if s.session_id == UUID(session_id)]
    for s in states:
        s.disconnect()
    await asyncio.gather(*(s.task for s in states))
@router.delete("/api/sessions/{session_id}", response_model=SessionDeleteResponse)
async def delete_session(session_id: PathUUID, request: Request):
    st = request.app.state
    if CredentialFilter(st.active_secrets(session_id)).contains(session_id):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    async def remove() -> None:
        async with session_gate(session_id), st.replacements.register(session_id):
            await drain_session_runs(session_id)
            await st.session_service.delete_session(session_id)
    task = asyncio.get_running_loop().create_task(remove())
    track(task)
    await asyncio.shield(task)
    return JSONResponse({"session_id": session_id, "deleted": True}, headers=NO_STORE)
@router.get("/api/sessions/{session_id}/attachments/{attachment_id}", response_model=AttachmentContentResponse)
async def get_attachment(session_id: PathUUID, attachment_id: PathUUID, request: Request):
    check_workout_query(request, set())
    creds = request.app.state.active_secrets(session_id)
    if CredentialFilter(creds).contains({"session_id": session_id, "attachment_id": attachment_id}):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    try:
        meta, text = await request.app.state.session_attachments.get_attachment_content(session_id, attachment_id, credentials=creds)
    except SessionError as exc:
        reject_session_error(exc)
    return _checked_json({**attachment_object(meta), "text": text}, creds)
@router.get("/api/sessions/{session_id}/history", response_model=SessionHistoryResponse)
async def get_history(session_id: PathUUID, request: Request):
    check_workout_query(request, set())
    st, creds = request.app.state, request.app.state.active_secrets(session_id)
    try:
        async with st.database.transaction_scope():
            history = await st.session_queries.get_session_history(str(session_id))
            ext = await st.confirmations.history(str(session_id))
    except SessionError as exc:
        reject_session_error(exc)
    if CredentialFilter(creds).contains({"session": history.session.model_dump(), "entries": [e.model_dump() for e in history.entries], "runs": [r.model_dump() for r in history.runs], "steering": [i.model_dump() for i in history.steering], "confirmations": [i.model_dump() for i in ext.confirmations], "pending_proposals": [pending_reference(i) for i in ext.pending_proposals]}):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    return _checked_json({"session": session_object(history.session), "entries": [history_entry(e) for e in history.entries], "runs": [run_object(r) for r in history.runs], "steering": [history_steering(i) for i in history.steering], "confirmations": [confirmation_operation_object(i) for i in ext.confirmations], "pending_proposals": [pending_reference(i) for i in ext.pending_proposals]}, creds)
@router.get("/api/sessions/{session_id}/operations/{operation_id}", response_model=OperationQueryResponse)
async def get_operation(session_id: PathUUID, operation_id: PathUUID, request: Request):
    check_workout_query(request, set())
    st, creds = request.app.state, request.app.state.active_secrets(session_id)
    try:
        out = await st.session_operations.get_operation_outcome(session_id, operation_id)
    except SessionError as exc:
        reject_session_error(exc)
    if CredentialFilter(creds).contains({"session_id": session_id, "operation_id": operation_id, "outcome": out.model_dump() if out is not None else None}):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    return _checked_json({"operation_id": operation_id, "session_id": session_id, "accepted": out is not None, "kind": out.operation.kind if out is not None else None, "run": run_object(out.run) if out is not None else None, "steering": steering_object(out.steering) if out is not None and out.steering is not None else None}, creds)
@router.get("/api/sessions/{session_id}/runs/{run_id}", response_model=SessionRunResponse)
async def get_run(session_id: PathUUID, run_id: PathUUID, request: Request):
    check_workout_query(request, set())
    st = request.app.state
    try:
        await st.session_queries.get_session(str(session_id))
        run = await st.session_queries.get_run(str(session_id), str(run_id))
    except SessionError as exc:
        reject_session_error(exc)
    return _checked_json(run_object(run), st.active_secrets(session_id))
@router.get("/api/sessions/{session_id}/runs", response_model=SessionRunListResponse)
async def list_session_runs(session_id: PathUUID, request: Request):
    check_workout_query(request, set())
    st = request.app.state
    try:
        stored = await st.session_queries.list_runs(session_id)
    except SessionError as exc:
        reject_session_error(exc)
    return _checked_json({"session_id": session_id, "runs": [run_object(r) for r in stored]}, st.active_secrets(session_id))
@router.get("/api/sessions/{session_id}/runs/{run_id}/steering", response_model=RunSteeringListResponse)
async def list_run_steering(session_id: PathUUID, run_id: PathUUID, request: Request):
    check_workout_query(request, set())
    st, creds = request.app.state, request.app.state.active_secrets(session_id)
    try:
        stored = await st.session_queries.list_steering(session_id, run_id)
    except SessionError as exc:
        reject_session_error(exc)
    if CredentialFilter(creds).contains([i.model_dump() for i in stored]):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    return _checked_json({"session_id": session_id, "run_id": run_id, "steering": [history_steering(i) for i in stored]}, creds)
