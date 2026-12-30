from traceback import walk_tb

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.application.session.attachment_files import AttachmentFiles
from app.application.session.credentials import (
    CREDENTIAL_SAFE_MESSAGE,
    CredentialFilter,
)
from app.application.session.operations import SessionOperations
from app.application.session.queries import SessionQueries
from app.domain.business.errors import BusinessError
from app.domain.session.attachments import AttachmentError
from app.domain.session.errors import (
    CredentialDetected,
    EntryNotFound,
    IncompleteToolChain,
    InvalidTargetEntry,
    OperationConflict,
    OperationExpired,
    RunBusy,
    RunClosed,
    RunNotFound,
    SessionMismatch,
    SessionNotFound,
    SteeringConsumptionConflict,
)
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository
from app.model_config import ModelNotConfigured

NO_STORE = {"Cache-Control": "no-store"}
_ATTACHMENT_STATUS = {"invalid_request": 422, "attachment_format_invalid": 422, "attachment_size_exceeded": 413, "attachment_not_found": 404, "attachment_access_denied": 403, "attachment_conflict": 409, "internal_error": 500}
_SESSION_ERROR_MAP = (
    (CredentialDetected, 422, "credential_detected", CREDENTIAL_SAFE_MESSAGE, None),
    (OperationExpired, 409, "operation_conflict", "该操作已失效。", "operation_expired"),
    (OperationConflict, 409, "operation_conflict", "操作请求冲突。", None),
    (SessionMismatch, 409, "session_mismatch", "运行与会话不匹配。", None),
    (EntryNotFound, 404, "entry_not_found", "目标节点不存在。", None),
    (RunNotFound, 404, "run_not_found", "运行不存在。", None),
    (SessionNotFound, 404, "session_not_found", "会话不存在。", None),
    (RunBusy, 409, "run_busy", "已有任务正在执行。", None),
    (RunClosed, 409, "run_closed", "目标运行未在接受输入。", None),
    (InvalidTargetEntry, 409, "invalid_target_entry", "目标节点不支持该操作。", None),
    (IncompleteToolChain, 409, "incomplete_tool_chain", "工具调用链不完整。", None),
    (SteeringConsumptionConflict, 409, "steering_consumption_conflict", "目标输入正在被消费。", None),
)
def _json(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": {"code": code, "message": message}}, headers=NO_STORE)
async def invalid_request(request: Request, error: RequestValidationError):
    errs = error.errors()
    if any(i["type"] == "attachment_size_exceeded" for i in errs):
        return _json(413, "attachment_size_exceeded", "附件操作失败。")
    bad = any(i["type"] == "attachment_format_invalid" or (i["type"] == "value_error" and "attachments" in i["loc"] and i["loc"][-1] == "data_base64") for i in errs)
    return _json(422, "attachment_format_invalid" if bad else "invalid_request", "请求字段不合法。")
async def http_error(request: Request, error: HTTPException):
    return JSONResponse({"detail": error.detail}, error.status_code, headers={**NO_STORE, **(error.headers or {})})
async def business_error(request: Request, error: BusinessError):
    detail = error.detail()
    return _json(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE) if CredentialFilter(request.app.state.active_secrets()).contains(detail) else JSONResponse({"detail": detail}, error.http_status, headers=NO_STORE)
def stored_attachment_read_error(error: BaseException) -> bool:
    codes = {SqliteSessionRepository.get_attachments.__code__, SqliteSessionRepository.list_entry_attachments.__code__, SqliteSessionRepository.list_steering_attachments.__code__}
    return any(f.f_code in codes for f, _ in walk_tb(error.__traceback__))
async def attachment_metadata_error(request: Request, error: ValueError):
    if not stored_attachment_read_error(error):
        raise error
    return _json(500, "internal_error", "服务内部错误。")
async def attachment_error(request: Request, error: AttachmentError):
    code = "internal_error" if error.code == "attachment_format_invalid" and (stored_attachment_read_error(error) or any(f.f_code is AttachmentFiles.read.__code__ for f, _ in walk_tb(error.__traceback__))) else error.code
    return _json(_ATTACHMENT_STATUS[code], code, "附件操作失败。")
async def attachment_native_error(request: Request, error: OSError | UnicodeDecodeError):
    frames = {f.f_code for f, _ in walk_tb(error.__traceback__)}
    if not (AttachmentFiles.read.__code__ in frames or (isinstance(error, OSError) and bool(frames & {AttachmentFiles.write.__code__, AttachmentFiles.prepare.__code__, AttachmentFiles.remove_created.__code__}))):
        raise error
    return _json(500, "internal_error", "服务内部错误。")
async def internal_error(request: Request, error: Exception):
    return _json(500, "internal_error", "服务内部错误。")
async def model_not_configured(request: Request, error: ModelNotConfigured):
    return _json(409, "model_not_configured", "尚未配置可用的模型，无法发起新的运行。")
def reject(status: int, code: str, message: str, *, reason: str | None = None, headers: dict[str, str] | None = None) -> None:
    raise HTTPException(status, {"code": code, "message": message, **({"reason": reason} if reason is not None else {})}, headers=headers)
def reject_session_error(error: Exception) -> None:
    for exc_cls, status, code, msg, reason in _SESSION_ERROR_MAP:
        if isinstance(error, exc_cls):
            reject(status, code, msg, reason=reason)
    raise error
def reject_operation_expired() -> None:
    reject(409, "operation_conflict", "该操作已失效。", reason="operation_expired")
async def reject_if_expired(operations: SessionOperations, operation_id: str, session_id: str) -> None:
    if await operations.get_operation_invalidation(operation_id) == session_id:
        reject_operation_expired()
async def require_run(queries: SessionQueries, run_id: str, session_id: str) -> None:
    if (run := await queries.find_run_any(str(run_id))) is None:
        reject(404, "run_not_found", "运行不存在。")
    if run.session_id != str(session_id):
        reject(409, "session_mismatch", "运行与会话不匹配。")
def check_workout_query(request: Request, allowed: set[str]) -> None:
    if any(k not in allowed or len(request.query_params.getlist(k)) != 1 for k in request.query_params.keys()):
        reject(422, "invalid_request", "请求字段不合法。")
