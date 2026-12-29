from collections.abc import Awaitable, Callable
from time import time_ns

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.agent.prompts import build_system_prompt_sections
from app.agent.tools.business import business_tool_declarations
from app.agent.tools.files import create_file_tools
from app.ai.messages import SystemMessage
from app.application.session.admission import AdmissionUnavailable, admit_run
from app.application.session.credentials import (
    CREDENTIAL_SAFE_MESSAGE,
    CredentialFilter,
)
from app.application.session.operations import SessionOperations
from app.application.session.service import SessionService
from app.domain.session.errors import SessionError
from app.domain.session.models import (
    EditCommand,
    EditRequest,
    OperationOutcome,
    RegenerateCommand,
    RegenerateRequest,
    SendCommand,
    SendRequest,
    SteeringCommand,
)
from app.domain.session.models import SteeringRequest as SteeringParams
from app.interfaces.http_api.contracts import (
    EditPayload,
    PathUUID,
    RegeneratePayload,
    RunRequest,
    SendResultResponse,
    SteeringReceiveResponse,
    SteeringRequest,
    SteeringWithdrawResponse,
    WithdrawRequest,
)
from app.interfaces.http_api.errors import (
    check_workout_query,
    reject,
    reject_session_error,
    require_run,
)
from app.interfaces.http_api.events import HttpRunEvents
from app.interfaces.http_api.projections import send_result
from app.interfaces.http_api.stream import RunState, RunStream, stream
from app.model_config import load_model_config

router = APIRouter()
async def resolve_existing(operations: SessionOperations, operation_id: str, session_id: str, kind: str, operation_request: object, credentials: Callable) -> OperationOutcome | None:
    try:
        outcome = await operations.resolve_operation(operation_id, session_id, kind, operation_request, credentials=credentials(session_id))
        if outcome is not None and CredentialFilter(credentials(session_id)).contains(outcome.model_dump()):
            reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
        return outcome
    except SessionError as exc:
        reject_session_error(exc)
async def launch_run(request: Request, *, session_id: str, operation_id: str, origin: str, accept: Callable[..., Awaitable[OperationOutcome]], operation_request: object):
    async def prepare():
        model = load_model_config()
        hs = getattr(request.app.state, "health_secrets", None)
        extra = hs() if callable(hs) else ()
        secrets = tuple(s for s in (model.api_key, request.app.state.retrieval_secret(), *extra) if s)
        return model, create_file_tools(session_id), secrets, await request.is_disconnected()
    st = request.app.state
    try:
        res = await admit_run(
            service=st.session_service, queries=st.session_queries, entries=st.session_entries,
            operations=st.session_operations, run_lifecycle=st.session_runs, session_id=session_id,
            operation_id=operation_id, origin=origin, operation_request=operation_request,
            credentials=st.active_secrets, prepare=prepare, accept=accept, coordinator=st.steering,
            business=st.business, executor=st.executor, trace_store=st.trace_store, cloud_trace=st.cloud_trace,
            create_state=RunState, create_events=HttpRunEvents,
            memory=getattr(st, "memory", None),
            dream_scheduler=getattr(st, "dream_scheduler", None),
        )
        return JSONResponse(send_result(operation_id, res.outcome.run)) if res.state is None else RunStream(res.state, stream(request, res.state))
    except AdmissionUnavailable as exc:
        if exc.reason == "service_unavailable":
            reject(503, "service_unavailable", "服务正在恢复，暂不接受新运行。")
        if exc.reason == "closing":
            reject(409, "run_busy", "服务正在关闭，暂不接受新运行。")
        if exc.reason == "rate_limited":
            reject(429, "rate_limited", "请求过于频繁，请稍后重试。", headers={"Retry-After": str(exc.retry_after)})
        reject(503, "capacity_exceeded", "当前已有任务执行中，请稍后重试。")
    except SessionError as exc:
        reject_session_error(exc)
_AGENT_STREAM_RESPONSES: dict[int | str, dict[str, object]] = {
    200: {
        "content": {
            "text/event-stream": {"schema": {"type": "string"}},
        },
    },
}


@router.post("/api/agent/run", response_model=SendResultResponse, responses=_AGENT_STREAM_RESPONSES)
async def run(payload: RunRequest, request: Request):
    check_workout_query(request, set())
    sid, oid, req = str(payload.session_id), str(payload.operation_id), SendRequest(text=payload.request, attachments=payload.attachments)
    async def accept(svc: SessionService, tools: dict, secrets: tuple[str, ...]):
        # Build lazily so continuing sessions skip skill filesystem scans.
        def build_system_message() -> SystemMessage:
            return SystemMessage(role="system", content="", sections=build_system_prompt_sections(), tools_added=[t.definition() for t in tools.values()] + business_tool_declarations(), timestamp=time_ns() // 1_000_000)
        return await svc.accept_send(SendCommand(operation_id=oid, session_id=sid, request=req), system_message=build_system_message, credentials=secrets)
    return await launch_run(request, session_id=sid, operation_id=oid, origin="send", accept=accept, operation_request=req)
@router.post("/api/agent/edit", response_model=SendResultResponse, responses=_AGENT_STREAM_RESPONSES)
async def edit(payload: EditPayload, request: Request):
    check_workout_query(request, set())
    sid, oid = str(payload.session_id), str(payload.operation_id)
    req = EditRequest(target_entry_id=str(payload.target_entry_id), text=payload.request, **({"attachments": payload.attachments} if "attachments" in payload.model_fields_set else {}))
    async def accept(svc: SessionService, tools: dict, secrets: tuple[str, ...]):
        async with request.app.state.replacements.register(sid):
            return await svc.accept_edit(EditCommand(operation_id=oid, session_id=sid, request=req), credentials=secrets)
    return await launch_run(request, session_id=sid, operation_id=oid, origin="edit", accept=accept, operation_request=req)
@router.post("/api/agent/regenerate", response_model=SendResultResponse, responses=_AGENT_STREAM_RESPONSES)
async def regenerate(payload: RegeneratePayload, request: Request):
    check_workout_query(request, set())
    sid, oid, req = str(payload.session_id), str(payload.operation_id), RegenerateRequest(target_entry_id=str(payload.target_entry_id))
    async def accept(svc: SessionService, tools: dict, secrets: tuple[str, ...]):
        async with request.app.state.replacements.register(sid):
            return await svc.accept_regenerate(RegenerateCommand(operation_id=oid, session_id=sid, request=req), credentials=secrets)
    return await launch_run(request, session_id=sid, operation_id=oid, origin="regenerate", accept=accept, operation_request=req)
@router.post("/api/agent/runs/{run_id}/steering", response_model=SteeringReceiveResponse)
async def steering(run_id: PathUUID, payload: SteeringRequest, request: Request):
    check_workout_query(request, set())
    st, req = request.app.state, SteeringParams(target_run_id=run_id, text=payload.message, attachments=payload.attachments)
    if await resolve_existing(st.session_operations, payload.operation_id, payload.session_id, "steering", req, st.active_secrets) is None:
        await require_run(st.session_queries, run_id, payload.session_id)
    creds = st.active_secrets(str(payload.session_id))
    try:
        created, item = await st.steering.accept(str(run_id), SteeringCommand(operation_id=str(payload.operation_id), session_id=str(payload.session_id), request=req), credentials=creds)
    except SessionError as exc:
        reject_session_error(exc)
    if CredentialFilter(creds).contains(item.model_dump()):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    return {"operation_id": str(payload.operation_id), "session_id": str(payload.session_id), "run_id": str(run_id), "steering_id": item.id, "created": created, "status": "accepted" if created else item.status, "entry_id": item.entry_id, "reason": item.reason}
@router.post("/api/agent/runs/{run_id}/steering/{steering_id}/withdraw", response_model=SteeringWithdrawResponse)
async def withdraw(run_id: PathUUID, steering_id: PathUUID, payload: WithdrawRequest, request: Request):
    check_workout_query(request, set())
    st = request.app.state
    await require_run(st.session_queries, run_id, payload.session_id)
    try:
        item = (await st.steering.withdraw(str(run_id), str(payload.session_id), str(steering_id))).steering
    except SessionError as exc:
        reject_session_error(exc)
    if CredentialFilter(st.active_secrets(str(payload.session_id))).contains(item.model_dump()):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    return {"session_id": str(payload.session_id), "run_id": str(run_id), "steering_id": item.id, "status": item.status, "entry_id": item.entry_id, "reason": item.reason}
