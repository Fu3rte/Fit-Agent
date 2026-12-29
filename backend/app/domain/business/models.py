from datetime import date
from typing import Annotated, Any, Literal, Self, TypeAlias

from jsonpointer import JsonPointer, JsonPointerException
from jsonschema import FormatChecker
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

PROFILE_TEXT_FIELDS = ("goal", "experience")
PROFILE_FIELDS = PROFILE_TEXT_FIELDS + ("height_cm", "body_weight_kg", "body_weight_measured_on", "gender")
LEGACY_PROFILE_KEYS = frozenset({
    "environment",
    "availability",
    "health_notes",
    "movement_restrictions",
    "unavailable_equipment",
    "forbidden_exercise_ids",
})
STANDARD_UUID = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
LoadConvention: TypeAlias = Literal["per_implement", "barbell_total", "machine_display", "plates_total", "per_side", "added_weight", "assistance_weight"]
Gender: TypeAlias = Literal["male", "female"]
ProfileTargetId: TypeAlias = Annotated[int, Field(ge=1, le=1)]
ProposalStatus: TypeAlias = Literal["pending", "processing", "saved", "invalidated", "conflicted"]
ProfileProposalStatus: TypeAlias = ProposalStatus
WorkoutProposalStatus: TypeAlias = ProposalStatus
PlanProposalStatus: TypeAlias = ProposalStatus
PlanPreparationKind: TypeAlias = Literal["generation", "import", "adjustment"]
SaveConfirmationKind: TypeAlias = Literal["profile", "plan", "workout"]
SaveConfirmationStatus: TypeAlias = Literal["processing", "saved", "failed"]
SearchPurpose: TypeAlias = Literal["lookup", "generation", "replacement"]
_Uuid: TypeAlias = Annotated[str, Field(pattern=STANDARD_UUID)]
_OptUuid: TypeAlias = Annotated[str | None, Field(pattern=STANDARD_UUID)]
_OptDate: TypeAlias = Annotated[str | None, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
_PosInt: TypeAlias = Annotated[int, Field(gt=0)]
_OptPosInt: TypeAlias = Annotated[int | None, Field(gt=0)]
_NonNegFloat: TypeAlias = Annotated[float | None, Field(ge=0)]
_PosFloat: TypeAlias = Annotated[float | None, Field(gt=0)]
_JSON_POINTER_FORMAT = FormatChecker()
_JSON_POINTER_FORMAT.checks("json-pointer", raises=JsonPointerException)(JsonPointer)

def _check_date(value: str | None) -> str | None:
    if value is not None:
        date.fromisoformat(value)
    return value
def _nonblank_text(value: str | None) -> str | None:
    if value is not None and not value.strip():
        raise ValueError("必须包含非空白内容")
    return value
def _unique_nonblank(value: list[str] | None) -> list[str] | None:
    if value is not None:
        if any(not item.strip() for item in value):
            raise ValueError("元素必须为非空白字符串")
        if len(set(value)) != len(value):
            raise ValueError("不能包含重复项")
    return value
def _validate_json_pointer(value: str) -> str:
    if not _JSON_POINTER_FORMAT.conforms(value, "json-pointer"):
        raise ValueError("必须为合法的 JSON Pointer 字段路径。")
    return value

PlanFieldPath: TypeAlias = Annotated[str, AfterValidator(_validate_json_pointer)]

class BusinessModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
class _SaveArgsBase(BusinessModel):
    proposal_id: _Uuid
    display_entry_id: _Uuid
    confirmation_entry_id: _Uuid
class _StatusArgsBase(BusinessModel):
    proposal_id: _Uuid
class _StatusResultBase(BusinessModel):
    proposal_id: _Uuid
    status: ProposalStatus
    @model_validator(mode="after")
    def validate_result_pair(self) -> Self:
        result = getattr(self, "result")
        if (self.status == "saved") != (result is not None):
            raise ValueError("仅 saved 状态携带完整保存结果。")
        if result is not None and result.proposal_id != self.proposal_id:
            raise ValueError("保存结果的快照标识不一致。")
        return self
class _SaveRecordBase(BusinessModel):
    proposal_id: _Uuid
    session_id: _Uuid
    display_entry_id: _Uuid
    confirmation_entry_id: _Uuid
    saved_at: _PosInt
class _SnapshotMeta(BusinessModel):
    session_id: _Uuid
    request_entry_id: _Uuid
    source_entry_id: _Uuid
    display_entry_id: str | None = Field(default=None, pattern=STANDARD_UUID)
    confirmation_entry_id: str | None = Field(default=None, pattern=STANDARD_UUID)
    status: ProposalStatus
    created_at: _PosInt
class _PendingBase(BusinessModel):
    proposal_id: _Uuid
    status: ProposalStatus
    request_entry_id: _Uuid
    source_entry_id: _Uuid
    display_entry_id: _Uuid
    confirmation_entry_id: str | None = Field(default=None, pattern=STANDARD_UUID)
class _WorkoutBasePairMixin(BusinessModel):
    @model_validator(mode="after")
    def validate_base_pair(self) -> Self:
        if (self.base_workout_id is None) != (self.base_workout_version is None):
            raise ValueError("基础记录 ID 与版本必须同时为空或同时有值。")
        return self
class _StrictSaveRecord(_SaveRecordBase):
    @model_validator(mode="after")
    def validate_result_identity(self) -> Self:
        if self.proposal_id != self.result.proposal_id or self.saved_at != self.result.saved_at:
            raise ValueError("固定结果的快照标识与保存时间必须一致。")
        return self

def _strip_legacy_profile_dict(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    return {k: v for k, v in value.items() if k not in LEGACY_PROFILE_KEYS}

class ProfileContent(BusinessModel):
    goal: str | None
    experience: str | None
    height_cm: float = Field(gt=0)
    body_weight_kg: float = Field(gt=0)
    body_weight_measured_on: _OptDate
    gender: Gender | None = None
    _validate_date = field_validator("body_weight_measured_on")(_check_date)
    _validate_text = field_validator(*PROFILE_TEXT_FIELDS)(_nonblank_text)
    def is_empty(self) -> bool:
        return all(getattr(self, name) is None for name in PROFILE_FIELDS)
class ProfileRecord(BusinessModel):
    version: int
    content: ProfileContent
    updated_at: int
    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_fields(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("content"), dict):
            return {**data, "content": _strip_legacy_profile_dict(data["content"])}
        return data
class ProfileResponse(BusinessModel):
    version: int | None
    content: ProfileContent | None
class ProfileProposalArguments(BusinessModel):
    profile_id: ProfileTargetId
    base_profile_version: _OptPosInt
    payload: ProfileContent
class ProfileProposal(ProfileProposalArguments):
    proposal_id: _Uuid
class ProfileSaveArguments(_SaveArgsBase):
    pass
class ProfileStatusArguments(_StatusArgsBase):
    pass
class ProfileSaveResult(BusinessModel):
    proposal_id: _Uuid
    profile_id: ProfileTargetId
    version: _PosInt
    content: ProfileContent
    saved_at: _PosInt
class ProfileStatusResult(_StatusResultBase):
    result: ProfileSaveResult | None
class ProfileSnapshot(_SnapshotMeta):
    proposal_id: _Uuid
    profile_id: ProfileTargetId
    base_profile_version: _OptPosInt
    payload: ProfileContent
    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_fields(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("payload"), dict):
            return {**data, "payload": _strip_legacy_profile_dict(data["payload"])}
        return data
class ProfileSaveRecord(_SaveRecordBase):
    profile_id: ProfileTargetId
    result: ProfileSaveResult
    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_fields(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("result"), dict) and isinstance(data["result"].get("content"), dict):
            return {**data, "result": {**data["result"], "content": _strip_legacy_profile_dict(data["result"]["content"])}}
        return data

class WorkoutSet(BusinessModel):
    reps: _OptPosInt
    weight_kg: _NonNegFloat
    duration_seconds: _PosFloat
class WorkoutExercise(BusinessModel):
    exercise_id: str | None
    name: str
    load_convention: LoadConvention | None
    sets: list[WorkoutSet]
    _validate_text = field_validator("exercise_id", "name")(_nonblank_text)
    @model_validator(mode="after")
    def validate_load_convention(self) -> Self:
        if self.load_convention is None and any(i.weight_kg is not None for i in self.sets):
            raise ValueError("重量有值时必须明确重量口径。")
        return self
class WorkoutContent(BusinessModel):
    exercises: list[WorkoutExercise] = Field(min_length=1)
    notes: str | None = Field(description="仅记录用户明确表达的训练感受或不适；新增记录未提供时必须为 JSON null。更新同日记录时保留本次未涉及的已有真实反馈。日期换算、目录匹配、字段缺失及处理过程等说明放在普通对话回复中，禁止写入 notes。")
class WorkoutDateModel(BusinessModel):
    performed_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    _validate_date = field_validator("performed_on")(_check_date)
class WorkoutRecord(WorkoutDateModel):
    id: _Uuid
    version: _PosInt
    content: WorkoutContent
    created_at: _PosInt
    updated_at: _PosInt
class WorkoutGetArguments(BusinessModel):
    workout_id: _Uuid
class WorkoutListArguments(BusinessModel):
    date_from: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    date_to: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    page: int = Field(default=1, gt=0)
    page_size: int = Field(default=10, ge=1, le=100)
    _validate_dates = field_validator("date_from", "date_to")(_check_date)
    @model_validator(mode="after")
    def validate_range(self) -> Self:
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError("起始日期不能晚于结束日期。")
        return self
class WorkoutListResult(BusinessModel):
    items: list[WorkoutRecord]
    page: _PosInt
    page_size: int = Field(ge=1, le=100)
    total: int = Field(ge=0)
class WorkoutProposalArguments(WorkoutDateModel, _WorkoutBasePairMixin):
    base_workout_id: _OptUuid
    base_workout_version: _OptPosInt
    payload: WorkoutContent
class WorkoutProposal(WorkoutProposalArguments):
    proposal_id: _Uuid
class WorkoutSaveArguments(_SaveArgsBase):
    pass
class WorkoutStatusArguments(_StatusArgsBase):
    pass
class WorkoutSaveResult(WorkoutRecord):
    proposal_id: _Uuid
    saved_at: _PosInt
    @model_validator(mode="after")
    def validate_saved_time(self) -> Self:
        if self.saved_at != self.updated_at:
            raise ValueError("保存时间必须与记录更新时间一致。")
        return self
class WorkoutStatusResult(_StatusResultBase):
    result: WorkoutSaveResult | None
class WorkoutSnapshot(WorkoutProposal, _SnapshotMeta):
    pass
class WorkoutSaveRecord(_StrictSaveRecord):
    result: WorkoutSaveResult

class PlanExercise(BusinessModel):
    exercise_id: str | None
    name: str
    sets: _OptPosInt
    reps: _OptPosInt
    duration_seconds: _PosFloat
    weight_kg: _NonNegFloat
    load_convention: LoadConvention | None
    rest_seconds: _NonNegFloat
    _validate_text = field_validator("exercise_id", "name")(_nonblank_text)
    @model_validator(mode="after")
    def validate_load_convention(self) -> Self:
        if self.weight_kg is not None and self.load_convention is None:
            raise ValueError("重量有值时必须明确重量口径。")
        return self
class PlanDay(BusinessModel):
    kind: Literal["training", "rest"]
    focus: str | None
    exercises: list[PlanExercise]
    notes: str | None
    @model_validator(mode="after")
    def validate_rest(self) -> Self:
        if self.kind == "rest" and self.exercises:
            raise ValueError("休息日动作列表必须为空。")
        return self
class PlanContent(BusinessModel):
    repeat: bool | None
    days: list[PlanDay] = Field(min_length=1)
    notes: str | None
    suggested_fields: list[PlanFieldPath]
class CurrentPlan(BusinessModel):
    id: _OptUuid
    content: PlanContent | None
    @model_validator(mode="after")
    def validate_content_pair(self) -> Self:
        if (self.id is None) != (self.content is None):
            raise ValueError("当前计划 ID 与内容必须同时为空或同时有值。")
        return self
class PlanRecord(BusinessModel):
    id: _Uuid
    is_current: bool
    created_at: _PosInt
    content: PlanContent
class PlanGetArguments(BusinessModel):
    plan_id: _Uuid
class PlanProposalArguments(BusinessModel):
    base_profile_version: _PosInt
    base_plan_id: _OptUuid
    payload: PlanContent
class PlanProposal(PlanProposalArguments):
    proposal_id: _Uuid
class PlanImportArguments(BusinessModel):
    base_profile_version: _OptPosInt
    base_plan_id: _OptUuid
    payload: PlanContent
class PlanAdjustmentArguments(PlanImportArguments):
    base_profile_version: _PosInt
class PlanImportProposal(PlanImportArguments):
    proposal_id: _Uuid
    preparation_kind: Literal["import"]
class PlanAdjustmentProposal(PlanAdjustmentArguments):
    proposal_id: _Uuid
    preparation_kind: Literal["adjustment"]
class PlanSaveArguments(_SaveArgsBase):
    pass
class PlanStatusArguments(_StatusArgsBase):
    pass
class PlanSaveResult(BusinessModel):
    proposal_id: _Uuid
    id: _Uuid
    content: PlanContent
    created_at: _PosInt
    saved_at: _PosInt
    @model_validator(mode="after")
    def validate_saved_time(self) -> Self:
        if self.created_at != self.saved_at:
            raise ValueError("创建与保存时间必须一致。")
        return self
class PlanStatusResult(_StatusResultBase):
    result: PlanSaveResult | None
class PlanSnapshot(PlanImportArguments, _SnapshotMeta):
    proposal_id: _Uuid
    preparation_kind: PlanPreparationKind
    @model_validator(mode="after")
    def validate_profile_basis(self) -> Self:
        if self.preparation_kind in {"generation", "adjustment"} and self.base_profile_version is None:
            raise ValueError("生成和调整快照必须有已保存画像版本。")
        return self
class PlanSaveRecord(_StrictSaveRecord):
    result: PlanSaveResult

class BusinessFieldError(BusinessModel):
    path: str
    message: str
class BusinessContext(BusinessModel):
    timezone: str
    business_date: str
    session_id: str
    run_id: str
    request_entry_id: str
    source_entry_id: str
class CatalogSteps(BusinessModel):
    zh: list[str] = Field(min_length=1)
    en: list[str] = Field(min_length=1)
    @model_validator(mode="after")
    def validate_steps(self) -> Self:
        for name in ("zh", "en"):
            if any(not s.strip() for s in getattr(self, name)):
                raise ValueError(f"steps.{name} 的元素必须为非空白字符串")
        return self
class CatalogExercise(BusinessModel):
    id: str
    name: str
    body_part: str
    equipment: str
    target: str
    muscle_group: str
    secondary_muscles: list[str]
    load_convention: LoadConvention | None
    steps: CatalogSteps
class PendingProposalArguments(BusinessModel):
    business_kind: SaveConfirmationKind
    proposal_id: _Uuid
class PendingProposalCancellation(PendingProposalArguments):
    status: Literal["invalidated"] = "invalidated"
class ProfilePendingProposal(_PendingBase):
    business_kind: Literal["profile"]
    payload: ProfileContent
    profile_id: ProfileTargetId
    base_profile_version: _OptPosInt
class PlanPendingProposal(_PendingBase):
    business_kind: Literal["plan"]
    payload: PlanContent
    preparation_kind: PlanPreparationKind
    base_profile_version: _OptPosInt
    base_plan_id: _OptUuid
class WorkoutPendingProposal(WorkoutDateModel, _PendingBase, _WorkoutBasePairMixin):
    business_kind: Literal["workout"]
    payload: WorkoutContent
    base_workout_id: str | None = Field(default=None, pattern=STANDARD_UUID)
    base_workout_version: int | None = Field(default=None, gt=0)
class SaveConfirmationRequest(BusinessModel):
    operation_id: _Uuid
    business_kind: SaveConfirmationKind
    proposal_id: _Uuid
    display_entry_id: _Uuid
class ConfirmationError(BusinessModel):
    code: str
    message: str
    errors: list[BusinessFieldError] | None = None
SaveConfirmationResult: TypeAlias = ProfileSaveResult | PlanSaveResult | WorkoutSaveResult
_SAVE_RESULT_MODELS: dict[str, type[BusinessModel]] = {"profile": ProfileSaveResult, "plan": PlanSaveResult, "workout": WorkoutSaveResult}
class SaveConfirmationOperation(BusinessModel):
    session_id: _Uuid
    operation_id: _Uuid
    business_kind: SaveConfirmationKind
    proposal_id: _Uuid
    display_entry_id: _Uuid
    confirmation_entry_id: _Uuid
    status: SaveConfirmationStatus
    result: SaveConfirmationResult | None
    error: ConfirmationError | None
    created_at: _PosInt
    updated_at: _PosInt
    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        has_r, has_e = self.result is not None, self.error is not None
        if self.status == "processing" and (has_r or has_e):
            raise ValueError("processing 状态不得携带 result 或 error。")
        if self.status == "saved" and (not has_r or has_e):
            raise ValueError("saved 状态必须携带 result 且不得携带 error。")
        if self.status == "failed" and (has_r or not has_e):
            raise ValueError("failed 状态必须携带 error 且不得携带 result。")
        if has_r and not isinstance(self.result, _SAVE_RESULT_MODELS[self.business_kind]):
            raise ValueError("保存结果类型与业务类型不一致。")
        return self
class CatalogSearchArguments(BusinessModel):
    purpose: SearchPurpose
    name: str
    equipment: str | None = None
    body_part: str | None = None
    target: str | None = None
    muscle_group: str | None = None
    task_environment: str | None = None
    available_equipment: list[str] | None = None
    unavailable_equipment: list[str] | None = None
    excluded_equipment: list[str] | None = None
    excluded_ids: list[str] | None = None
    _validate_text = field_validator("name", "equipment", "body_part", "target", "muscle_group", "task_environment")(_nonblank_text)
    _validate_lists = field_validator("available_equipment", "unavailable_equipment", "excluded_equipment", "excluded_ids")(_unique_nonblank)
class ExerciseDetailsArguments(BusinessModel):
    ids: list[str] = Field(min_length=1, max_length=5)
    _validate_ids = field_validator("ids")(_unique_nonblank)
class ExerciseMatch(BusinessModel):
    id: str
    name: str
    equipment: str
    target: str
    matches: list[str]
class ExerciseSearchResult(BusinessModel):
    items: list[ExerciseMatch]
    has_more: bool
class ExerciseDetailResult(BusinessModel):
    items: list[CatalogExercise]
    has_more: bool
    remaining_ids: list[str]
