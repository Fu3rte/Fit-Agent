from collections.abc import Sequence

from app.domain.business.models import BusinessFieldError


class BusinessError(Exception):
    code, http_status, message = "invalid_business_payload", 422, "业务内容校验失败。"
    def __init__(self, message: str | None = None, *, errors: Sequence[BusinessFieldError] = ()) -> None:
        self.errors = list(errors)
        super().__init__(message or self.message)
    def detail(self) -> dict:
        payload: dict = {"code": self.code, "message": str(self)}
        if self.code == "invalid_business_payload":
            payload["errors"] = [e.model_dump() for e in self.errors]
        return payload
class CommitVetoed(Exception):
    pass
class InvalidBusinessPayload(BusinessError):
    def __init__(self, errors: Sequence[BusinessFieldError]) -> None:
        super().__init__(errors=errors)
class ConfirmationOperationConflict(BusinessError):
    code, http_status, message = "operation_conflict", 409, "操作请求冲突。"
    def __init__(self, message: str | None = None, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
    def detail(self) -> dict:
        payload = super().detail()
        if self.reason is not None:
            payload["reason"] = self.reason
        return payload

_ERROR_SPECS = (
    ("ProposalAlreadySaved", "proposal_already_saved", 409, "该提案已保存，无法作为待确认内容读取。请查询原保存操作状态。"),
    ("ProposalCancellationInvalid", "proposal_cancellation_invalid", 409, "取消请求的用户节点、工具调用或展示时序不合法。"),
    ("ProfileProposalNotFound", "profile_proposal_not_found", 404, "画像快照不存在。"),
    ("ProfileProposalInvalidated", "profile_proposal_invalidated", 409, "该画像快照已失效。"),
    ("ProfileUpdateProcessing", "profile_update_processing", 409, "该画像快照正在保存，请查询原操作状态。"),
    ("ProfileVersionConflict", "profile_version_conflict", 409, "画像版本已变化，需要重新整理并展示完整画像。"),
    ("ProfileConfirmationInvalid", "profile_confirmation_invalid", 409, "展示与确认消息的关联、角色、时序或有效路径不满足要求。"),
    ("ProfileAccessDenied", "profile_access_denied", 403, "画像快照归属校验失败。"),
    ("WorkoutNotFound", "workout_not_found", 404, "训练记录不存在。"),
    ("WorkoutProposalNotFound", "workout_proposal_not_found", 404, "训练记录快照不存在。"),
    ("WorkoutProposalInvalidated", "workout_proposal_invalidated", 409, "该训练记录快照已失效。"),
    ("WorkoutSaveProcessing", "workout_save_processing", 409, "该训练记录快照正在保存，请查询原操作状态。"),
    ("WorkoutVersionConflict", "workout_version_conflict", 409, "训练记录版本已变化，需要重新整理并展示完整记录。"),
    ("WorkoutConfirmationInvalid", "workout_confirmation_invalid", 409, "展示与确认消息的关联、角色、时序或有效路径不满足要求。"),
    ("WorkoutAccessDenied", "workout_access_denied", 403, "训练记录快照归属校验失败。"),
    ("PlanNotFound", "plan_not_found", 404, "计划不存在。"),
    ("PlanProposalNotFound", "plan_proposal_not_found", 404, "计划快照不存在。"),
    ("PlanProposalInvalidated", "plan_proposal_invalidated", 409, "该计划快照已失效。"),
    ("PlanSaveProcessing", "plan_save_processing", 409, "该计划快照正在保存，请查询原操作状态。"),
    ("PlanVersionConflict", "plan_version_conflict", 409, "当前计划已变化，需要重新准备并展示完整计划。"),
    ("ProfileRequired", "profile_required", 409, "生成和调整计划需要已确认保存且包含身高体重的画像。"),
    ("PlanConfirmationInvalid", "plan_confirmation_invalid", 409, "展示与确认消息的关联、角色、时序或有效路径不满足要求。"),
    ("PlanAccessDenied", "plan_access_denied", 403, "计划快照归属校验失败。"),
    ("ProfileSessionNotFound", "session_not_found", 404, "当前会话不存在。"),
    ("ConfirmationNotFound", "confirmation_not_found", 404, "确认操作不存在。"),
    ("ConfirmationBusy", "run_busy", 409, "已有任务正在执行。"),
    ("ConfirmationInterrupted", "confirmation_interrupted", 409, "确认操作已中断。"),
    ("ConfirmationSessionNotFound", "session_not_found", 404, "当前会话不存在。"),
    ("InvalidSearchCondition", "invalid_search_condition", 422, "检索条件无法映射到动作目录。"),
    ("EquipmentRestrictionConflict", "equipment_restriction_conflict", 409, "本次可用器械声明与已保存或临时不可用限制冲突，需要澄清并确认画像更新。"),
    ("ExerciseNotFound", "exercise_not_found", 404, "动作 ID 不存在于动作目录。"),
    ("ExerciseDetailsTooLarge", "exercise_details_too_large", 422, "单条完整动作详情超出响应预算。"),
)
_STATUS_BY_CODE: dict[str, int] = {BusinessError.code: BusinessError.http_status, ConfirmationOperationConflict.code: ConfirmationOperationConflict.http_status}
for _name, _code, _status, _msg in _ERROR_SPECS:
    globals()[_name] = type(_name, (BusinessError,), {"code": _code, "http_status": _status, "message": _msg})
    _STATUS_BY_CODE.setdefault(_code, _status)
def business_http_status(code: str) -> int:
    return _STATUS_BY_CODE[code]
