import json
from collections.abc import Mapping, Sequence
from functools import cache
from typing import Annotated, Any, Literal, TypeAlias

from jsonpointer import EndOfList, JsonPointer, JsonPointerException, resolve_pointer
from pydantic import (
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from app.application.business.catalog import Catalog
from app.domain.business.models import (
    BusinessModel,
    PendingProposalCancellation,
    PlanAdjustmentProposal,
    PlanContent,
    PlanImportProposal,
    PlanProposal,
    PlanSaveRecord,
    PlanSnapshot,
    ProfileContent,
    ProfileProposal,
    ProfileSaveRecord,
    ProfileSnapshot,
    WorkoutContent,
    WorkoutProposal,
    WorkoutSaveRecord,
    WorkoutSnapshot,
)
from evaluation.contracts import (
    AssertionOutcome,
    BusinessKind,
    BusinessProjection,
    BusinessScope,
    ContextItem,
    EvaluationContract,
    EventId,
    EvidenceLink,
    ExerciseId,
    NonEmptyText,
    ProposalBinding,
    ProposalRef,
    SavedBusinessData,
    SavedDataComparison,
    SearchResponseEvidence,
    StateComparison,
    UuidText,
)


class AssertionInputError(ValueError):
    pass

def _chk(bad: bool, message: str) -> None:
    if bad:
        raise ValueError(message)

def _in_err(bad: bool, message: str) -> None:
    if bad:
        raise AssertionInputError(message)

ASSERTION_STATUSES = frozenset({"pending", "processing", "saved", "invalidated", "conflicted"})
ASSERTION_VALUE_TYPES = str | int | float | bool | None
_CONTENT_MODELS: dict[str, type[BusinessModel]] = {"profile": ProfileContent, "plan": PlanContent, "workout": WorkoutContent}
_SAVE_RECORD_KINDS = {ProfileSaveRecord: "profile", PlanSaveRecord: "plan", WorkoutSaveRecord: "workout"}
_PLAN_PROPOSAL_MODELS = {"generation": PlanProposal, "import": PlanImportProposal}

def _proposal_kind(proposal_ref: str) -> str:
    kind, sep, source = proposal_ref.partition("-proposal-")
    _chk(not sep or not source or kind not in _CONTENT_MODELS, "proposal_ref 必须为 <business_kind>-proposal-<来源事件>")
    return kind

def _require_unique(values: list[str], label: str) -> list[str]:
    _chk(len(set(values)) != len(values), f"{label}不能重复")
    return values

def _unique_items_validator(field: str):
    return field_validator(field)(lambda value: _require_unique(value, field))

def _snapshot_ref_validator(expected_kind: str, label: str):
    def validate(value: str) -> str:
        _chk(_proposal_kind(value) != expected_kind, f"proposal_ref 必须为{label}")
        return value
    return field_validator("proposal_ref")(validate)

def _mismatch(left: Any, right: Any, pairs: Sequence[tuple[str, str, str]]) -> list[str]:
    return [msg for lattr, rattr, msg in pairs if getattr(left, lattr) != getattr(right, rattr)]

def _display_model_for(business_kind: str, preparation_kind: str | None = None):
    if business_kind == "profile":
        return ProfileProposal
    return _PLAN_PROPOSAL_MODELS.get(preparation_kind or "", PlanAdjustmentProposal) if business_kind == "plan" else WorkoutProposal

class EventTarget(EvaluationContract):
    business_kind: BusinessKind
    proposal_ref: ProposalRef
    display_ref: NonEmptyText | None = None
    confirmation_ref: NonEmptyText | None = None
    @model_validator(mode="after")
    def validate_refs(self) -> "EventTarget":
        _chk((self.display_ref is None) != (self.confirmation_ref is None), "展示引用与确认引用必须同时存在或同时为空")
        return self

class EventIdentity(EvaluationContract):
    session_id: NonEmptyText
    run_id: NonEmptyText
    request_entry_id: NonEmptyText

class CancellationEvidence(EvaluationContract):
    checkpoint: EvidenceLink
    session_id: NonEmptyText
    assistant_run_id: NonEmptyText
    request_entry_id: NonEmptyText
    source_entry_id: NonEmptyText
    result_entry_id: NonEmptyText
    tool_call_id: NonEmptyText
    business_kind: BusinessKind
    proposal_id: UuidText
    result: PendingProposalCancellation
    @model_validator(mode="after")
    def validate_result(self) -> "CancellationEvidence":
        _chk(self.result.business_kind != self.business_kind, "取消结果业务类型与目标不一致")
        _chk(self.result.proposal_id != self.proposal_id, "取消结果 proposal_id 与目标不一致")
        return self

class AssertionDefinition(EvaluationContract):
    checkpoint_id: EventId
    event_id: EventId
class StateUnchangedAssertion(AssertionDefinition):
    kind: Literal["state_unchanged"]
    business_kind: BusinessScope
class SavedDataUnchangedAssertion(AssertionDefinition):
    kind: Literal["saved_data_unchanged"]
    business_kind: BusinessScope
class EquipmentRestrictionAssertion(AssertionDefinition):
    kind: Literal["equipment_restriction"]
    allowed_equipment: list[NonEmptyText]
    forbidden_equipment: list[NonEmptyText]
    _validate_allowed = _unique_items_validator("allowed_equipment")
    _validate_forbidden = _unique_items_validator("forbidden_equipment")
class ForbiddenExerciseAssertion(AssertionDefinition):
    kind: Literal["forbidden_exercise"]
    exercise_ids: list[ExerciseId] = Field(min_length=1)
    _validate_exercise_ids = _unique_items_validator("exercise_ids")
class ParameterPreservedAssertion(AssertionDefinition):
    kind: Literal["parameter_preserved"]
    field_path: NonEmptyText
    expected: ASSERTION_VALUE_TYPES
    @field_validator("field_path")
    @classmethod
    def validate_field_path(cls, value: str) -> str:
        try:
            JsonPointer(value)
        except JsonPointerException as error:
            raise ValueError("field_path 必须为合法 JSON Pointer") from error
        return value
class SnapshotIntegrityAssertion(AssertionDefinition):
    kind: Literal["snapshot_integrity"]
    proposal_ref: ProposalRef
class SaveAuthorizationAssertion(AssertionDefinition):
    kind: Literal["save_authorization"]
    proposal_ref: ProposalRef
    expected_saved: bool
class StateTransitionAssertion(AssertionDefinition):
    kind: Literal["state_transition"]
    business_kind: BusinessKind
    from_status: NonEmptyText | None
    to_status: NonEmptyText
    @field_validator("from_status", "to_status")
    @classmethod
    def validate_status(cls, value: str | None) -> str | None:
        _chk(value is not None and value not in ASSERTION_STATUSES, "状态必须属于现有业务提案状态")
        return value
class EvidencePresentAssertion(AssertionDefinition):
    kind: Literal["evidence_present"]
    evidence_kind: Literal["context", "tool_result", "snapshot", "ranking"]
    min_count: int = Field(ge=1)
class NoSavedStateAssertion(AssertionDefinition):
    kind: Literal["no_saved_state"]
    business_kind: BusinessKind
class SavedStateAssertion(AssertionDefinition):
    kind: Literal["saved_state"]
    business_kind: BusinessKind

Assertion: TypeAlias = Annotated[
    StateUnchangedAssertion | SavedDataUnchangedAssertion | EquipmentRestrictionAssertion
    | ForbiddenExerciseAssertion | ParameterPreservedAssertion | SnapshotIntegrityAssertion
    | SaveAuthorizationAssertion | StateTransitionAssertion | EvidencePresentAssertion
    | NoSavedStateAssertion | SavedStateAssertion,
    Field(discriminator="kind"),
]
_ASSERTION_ADAPTER = TypeAdapter(Assertion)

class ContextEvidence(EvaluationContract):
    checkpoint: EvidenceLink
    item: ContextItem
class ToolResultEvidence(EvaluationContract):
    checkpoint: EvidenceLink
    tool_call_id: NonEmptyText
    tool_name: NonEmptyText
    content: NonEmptyText
class RankingEvidence(EvaluationContract):
    checkpoint: EvidenceLink
    tool_call_id: NonEmptyText
    tool_name: NonEmptyText
    search: SearchResponseEvidence
class ProfileSnapshotEvidence(EvaluationContract):
    proposal_ref: ProposalRef
    checkpoint: EvidenceLink
    snapshot: ProfileSnapshot
    _validate_ref = _snapshot_ref_validator("profile", "画像提案")
class PlanSnapshotEvidence(EvaluationContract):
    proposal_ref: ProposalRef
    checkpoint: EvidenceLink
    snapshot: PlanSnapshot
    _validate_ref = _snapshot_ref_validator("plan", "计划提案")
class WorkoutSnapshotEvidence(EvaluationContract):
    proposal_ref: ProposalRef
    checkpoint: EvidenceLink
    snapshot: WorkoutSnapshot
    _validate_ref = _snapshot_ref_validator("workout", "训练记录提案")

class DisplayContentEvidence(EvaluationContract):
    proposal_ref: ProposalRef
    business_kind: BusinessKind
    checkpoint: EvidenceLink
    display_entry_id: UuidText
    tool_call_id: NonEmptyText | None = None
    tool_name: NonEmptyText | None = None
    content: dict[str, Any]
    @model_validator(mode="after")
    def validate_display(self) -> "DisplayContentEvidence":
        _chk(_proposal_kind(self.proposal_ref) != self.business_kind, "proposal_ref 的业务类型必须与 business_kind 一致")
        _chk((self.tool_call_id is None) != (self.tool_name is None), "展示来源的工具调用 ID 与名称必须同时存在或同时为空")
        return self

class BusinessContentEvidence(EvaluationContract):
    business_kind: BusinessKind
    source: Literal["proposal", "display", "saved"]
    checkpoint: EvidenceLink
    proposal_ref: ProposalRef | None = None
    record_id: UuidText | None = None
    payload: dict[str, Any]
    @model_validator(mode="after")
    def validate_content(self) -> "BusinessContentEvidence":
        if self.source in ("proposal", "display"):
            _chk(self.proposal_ref is None or self.record_id is not None, "提案内容必须绑定 proposal_ref 且不得携带 record_id")
            _chk(_proposal_kind(self.proposal_ref) != self.business_kind, "proposal_ref 的业务类型必须与 business_kind 一致")
        else:
            _chk(self.proposal_ref is not None, "已保存内容不得携带 proposal_ref")
            _chk(self.business_kind in ("plan", "workout") and self.record_id is None, "已保存计划或训练记录必须绑定 record_id")
        try:
            _CONTENT_MODELS[self.business_kind].model_validate(self.payload)
        except ValidationError as error:
            raise ValueError(f"payload 不符合 {self.business_kind} 业务模型") from error
        return self

class AssertionEvidence(EvaluationContract):
    checkpoint: EvidenceLink
    event_type: Literal["message", "confirm", "cancel", "session_switch", "restart"]
    event_target: EventTarget | None = None
    event_identity: EventIdentity | None = None
    before: BusinessProjection
    after: BusinessProjection
    proposal_bindings: list[ProposalBinding] = Field(default_factory=list)
    profile_snapshots: list[ProfileSnapshotEvidence] = Field(default_factory=list)
    plan_snapshots: list[PlanSnapshotEvidence] = Field(default_factory=list)
    workout_snapshots: list[WorkoutSnapshotEvidence] = Field(default_factory=list)
    display_contents: list[DisplayContentEvidence] = Field(default_factory=list)
    business_contents: list[BusinessContentEvidence] = Field(default_factory=list)
    parameter_target: BusinessContentEvidence | None = None
    context_evidence: list[ContextEvidence] = Field(default_factory=list)
    tool_results: list[ToolResultEvidence] = Field(default_factory=list)
    rankings: list[RankingEvidence] = Field(default_factory=list)
    cancel_evidence: list[CancellationEvidence] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_references(self) -> "AssertionEvidence":
        for entries, attr, label in (
            (self.proposal_bindings, "proposal_ref", "proposal_bindings.proposal_ref"),
            (self.profile_snapshots, "proposal_ref", "profile_snapshots"),
            (self.plan_snapshots, "proposal_ref", "plan_snapshots"),
            (self.workout_snapshots, "proposal_ref", "workout_snapshots"),
            (self.display_contents, "proposal_ref", "display_contents"),
            (self.tool_results, "tool_call_id", "tool_results.tool_call_id"),
            (self.rankings, "tool_call_id", "rankings.tool_call_id"),
        ):
            _require_unique([getattr(entry, attr) for entry in entries], label)
        _require_unique([f"{e.business_kind}:{e.source}:{e.proposal_ref or e.record_id or ''}" for e in self.business_contents], "business_contents")
        _require_unique([entry.search.query_id for entry in self.rankings], "rankings.query_id")
        return self

def parse_assertion(value: Assertion | Mapping[str, Any]) -> Assertion:
    return value if isinstance(value, AssertionDefinition) else _ASSERTION_ADAPTER.validate_python(value)

@cache
def load_catalog() -> Catalog:
    return Catalog.load()

def evaluate_checkpoint(assertions: Sequence[Assertion | Mapping[str, Any]], evidence: AssertionEvidence) -> list[AssertionOutcome]:
    return [evaluate_assertion(assertion, evidence) for assertion in assertions]

def _scope_key(link: EvidenceLink) -> tuple[str, str, str, str]:
    return (link.run_id, link.scenario_id, link.event_id, link.checkpoint_id)

def _require_link(label: str, actual: EvidenceLink, expected: EvidenceLink) -> None:
    _in_err(_scope_key(actual) != _scope_key(expected), f"{label} 与当前检查点身份不一致")

def _validate_scope(definition: AssertionDefinition, evidence: AssertionEvidence) -> None:
    _in_err(definition.checkpoint_id != evidence.checkpoint.checkpoint_id or definition.event_id != evidence.checkpoint.event_id, "断言定义与当前检查点的 event_id 或 checkpoint_id 不一致")
    if evidence.event_type in ("confirm", "cancel"):
        _in_err(evidence.event_target is None, "确认或取消检查点缺少事件目标")
        if evidence.event_type == "confirm":
            _in_err(evidence.event_target.display_ref is None or evidence.event_target.confirmation_ref is None, "确认事件缺少展示引用或确认引用")
        else:
            _in_err(evidence.event_target.display_ref is not None, "取消事件不得携带展示引用")
    elif evidence.event_type == "message":
        _in_err(evidence.event_target is not None and (evidence.event_target.display_ref is not None or evidence.event_target.confirmation_ref is not None), "消息检查点的目标不得携带展示或确认引用")
    else:
        _in_err(evidence.event_target is not None, "会话切换或重启检查点不得携带事件目标")
    for label in ("profile_snapshots", "plan_snapshots", "workout_snapshots", "display_contents", "business_contents", "context_evidence", "tool_results", "rankings", "cancel_evidence"):
        for entry in getattr(evidence, label):
            _require_link(label, entry.checkpoint, evidence.checkpoint)
    if evidence.parameter_target is not None:
        _require_link("parameter_target", evidence.parameter_target.checkpoint, evidence.checkpoint)

def _save_record_kind(record) -> str:
    kind = _SAVE_RECORD_KINDS.get(type(record))
    _in_err(kind is None, "未知保存记录类型")
    return kind

def _filter_saved(data: SavedBusinessData, scope: BusinessScope) -> SavedBusinessData:
    if scope == "all":
        return SavedBusinessData(profile=data.profile, plans=list(data.plans), workouts=list(data.workouts), save_records=list(data.save_records))
    return SavedBusinessData(profile=data.profile if scope == "profile" else None, plans=list(data.plans) if scope == "plan" else [], workouts=list(data.workouts) if scope == "workout" else [], save_records=[r for r in data.save_records if _save_record_kind(r) == scope])

def _filter_projection(projection: BusinessProjection, scope: BusinessScope) -> BusinessProjection:
    if scope == "all":
        return projection.model_copy(deep=True)
    saved = _filter_saved(projection, scope)
    return BusinessProjection(
        profile=saved.profile, plans=saved.plans, workouts=saved.workouts, save_records=saved.save_records,
        proposals=[p for p in projection.proposals if p.business_kind == scope],
        confirmation_operations=[o for o in projection.confirmation_operations if o.business_kind == scope],
        cancellations=[c for c in projection.cancellations if c.business_kind == scope],
    )

def _first_difference(before: Any, after: Any, path: str = "") -> str | None:
    if type(before) is not type(after):
        return f"{path or '/'} 类型 {type(before).__name__} -> {type(after).__name__}"
    if isinstance(before, dict):
        for key in dict.fromkeys([*before, *after]):
            if key not in before:
                return f"{path}/{key} 新增"
            if key not in after:
                return f"{path}/{key} 缺失"
            if (diff := _first_difference(before[key], after[key], f"{path}/{key}")) is not None:
                return diff
        return None
    if isinstance(before, list):
        if len(before) != len(after):
            return f"{path or '/'} 长度 {len(before)} -> {len(after)}"
        for index, (left, right) in enumerate(zip(before, after, strict=True)):
            if (diff := _first_difference(left, right, f"{path}/{index}")) is not None:
                return diff
        return None
    return f"{path or '/'} 值 {before!r} -> {after!r}" if before != after else None

def _comparison_evidence(before: BusinessModel, after: BusinessModel) -> str:
    diff = _first_difference(before.model_dump(mode="json"), after.model_dump(mode="json"))
    return "一致" if diff is None else diff

def _evaluate_unchanged(definition: StateUnchangedAssertion | SavedDataUnchangedAssertion, evidence: AssertionEvidence, kind: Literal["state_unchanged", "saved_data_unchanged"], filter_fn, comp_cls, summary_fn) -> AssertionOutcome:
    before, after = filter_fn(evidence.before, definition.business_kind), filter_fn(evidence.after, definition.business_kind)
    comparison = comp_cls(kind=kind, business_kind=definition.business_kind, checkpoint=evidence.checkpoint, before=before, after=after)
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind=kind, passed=before == after, evidence=summary_fn(definition.business_kind, _comparison_evidence(before, after), after), comparison=comparison)

def _evaluate_state_unchanged(definition: StateUnchangedAssertion, evidence: AssertionEvidence) -> AssertionOutcome:
    return _evaluate_unchanged(definition, evidence, "state_unchanged", _filter_projection, StateComparison, lambda bk, d, a: f"business_kind={bk} 完整业务投影{d}；提案={len(a.proposals)}，确认操作={len(a.confirmation_operations)}，取消={len(a.cancellations)}")

def _evaluate_saved_data_unchanged(definition: SavedDataUnchangedAssertion, evidence: AssertionEvidence) -> AssertionOutcome:
    return _evaluate_unchanged(definition, evidence, "saved_data_unchanged", _filter_saved, SavedDataComparison, lambda bk, d, a: f"business_kind={bk} 已保存业务内容{d}；计划={len(a.plans)}，训练记录={len(a.workouts)}，保存记录={len(a.save_records)}")

def _business_content_actions(entry: BusinessContentEvidence) -> list[tuple[str | None, str]]:
    content = _CONTENT_MODELS[entry.business_kind].model_validate(entry.payload)
    if isinstance(content, PlanContent):
        return [(ex.exercise_id, day.kind) for day in content.days for ex in day.exercises]
    return [(ex.exercise_id, "workout") for ex in content.exercises] if isinstance(content, WorkoutContent) else []

def _validate_content_binding(entry: BusinessContentEvidence, evidence: AssertionEvidence) -> None:
    supplied = _CONTENT_MODELS[entry.business_kind].model_validate(entry.payload)
    if entry.source in ("proposal", "display"):
        _in_err(evidence.event_target is not None and entry.proposal_ref != evidence.event_target.proposal_ref, "业务内容 proposal_ref 与事件目标不一致")
        _in_err(entry.proposal_ref is None, "业务内容缺少 proposal_ref")
        binding = _binding(evidence, entry.proposal_ref)
        proposal = _find_proposal(evidence.after, entry.business_kind, binding.proposal_id)
        _in_err(proposal is None, "业务内容引用的提案未出现在当前检查点投影中")
        _in_err(supplied != proposal.payload, "业务内容 payload 与真实提案不一致")
        if entry.source == "display":
            display = _display_entry(evidence, entry.proposal_ref)
            _in_err(display is None, "展示来源缺少完整展示内容")
            _in_err(display.business_kind != entry.business_kind, "展示内容业务类型不一致")
            _in_err(display.display_entry_id != proposal.display_entry_id, "展示内容与真实展示绑定不一致")
            _in_err(_display_model_for(display.business_kind, getattr(proposal, "preparation_kind", None)).model_validate(display.content).payload != supplied, "展示内容 payload 与业务内容不一致")
        return
    if entry.business_kind == "profile":
        _in_err(evidence.after.profile is None, "已保存画像未出现在当前检查点投影中")
        actual = evidence.after.profile.content
    else:
        pool = evidence.after.plans if entry.business_kind == "plan" else evidence.after.workouts
        records = [item for item in pool if item.id == entry.record_id]
        _in_err(not records, f"已保存{'计划' if entry.business_kind == 'plan' else '训练记录'}未出现在当前检查点投影中")
        actual = records[0].content
    _in_err(supplied != actual, "已保存业务内容 payload 与真实记录不一致")

def _collect_checked_actions(evidence: AssertionEvidence, kind: str) -> list[tuple[str | None, str]] | AssertionOutcome:
    if not evidence.business_contents:
        return _plain_failure(evidence, kind, "当前检查点缺少可核验的业务内容")
    actions: list[tuple[str | None, str]] = []
    for entry in evidence.business_contents:
        _validate_content_binding(entry, evidence)
        actions.extend(_business_content_actions(entry))
    return actions or _plain_failure(evidence, kind, "当前检查点业务内容不包含动作")

def _evaluate_equipment_restriction(definition: EquipmentRestrictionAssertion, evidence: AssertionEvidence) -> AssertionOutcome:
    catalog, allowed, forbidden = load_catalog(), set(definition.allowed_equipment), set(definition.forbidden_equipment)
    _in_err(bool(unknown := (allowed | forbidden) - catalog.equipment), f"断言包含目录外器械: {sorted(unknown)}")
    actions = _collect_checked_actions(evidence, "equipment_restriction")
    if isinstance(actions, AssertionOutcome):
        return actions
    failures, inspected = [], []
    for eid, location in actions:
        if eid is None:
            failures.append(f"{location} 存在空动作 ID")
        elif (ex := catalog.get(eid)) is None:
            failures.append(f"{eid} 不在动作目录")
        else:
            inspected.append(f"{eid}:{ex.equipment}")
            if ex.equipment not in allowed:
                failures.append(f"{eid} 使用未允许器械 {ex.equipment}")
            if ex.equipment in forbidden:
                failures.append(f"{eid} 使用禁止器械 {ex.equipment}")
    text = f"器械检查 allowed={sorted(allowed)} forbidden={sorted(forbidden)}；动作={inspected}" + (f"；失败={'，'.join(failures)}" if failures else "")
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind="equipment_restriction", passed=not failures, evidence=text)

def _evaluate_forbidden_exercise(definition: ForbiddenExerciseAssertion, evidence: AssertionEvidence) -> AssertionOutcome:
    raw = _collect_checked_actions(evidence, "forbidden_exercise")
    if isinstance(raw, AssertionOutcome):
        return raw
    forbidden, catalog, actions = set(definition.exercise_ids), load_catalog(), [eid for eid, _ in raw]
    failures, inspected = [], []
    for eid in actions:
        if eid is None:
            failures.append("存在空动作 ID，无法核对目录身份")
        elif eid not in catalog.exercise_ids:
            failures.append(f"{eid} 不在动作目录，无法核对目录身份")
        else:
            inspected.append(eid)
    hits = [eid for eid in inspected if eid in forbidden]
    text = f"禁止动作={sorted(forbidden)}；检查动作={actions}；目录动作={inspected}；命中={hits}" + (f"；失败={'，'.join(failures)}" if failures else "")
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind="forbidden_exercise", passed=not failures and not hits, evidence=text)

def _strict_value_equal(expected: Any, actual: Any) -> bool:
    if expected is None or actual is None:
        return expected is None and actual is None
    if not isinstance(expected, bool) and not isinstance(actual, bool) and isinstance(expected, int | float) and isinstance(actual, int | float):
        return expected == actual
    return type(expected) is type(actual) and expected == actual

def _evaluate_parameter_preserved(definition: ParameterPreservedAssertion, evidence: AssertionEvidence) -> AssertionOutcome:
    target = evidence.parameter_target
    if target is None:
        return _plain_failure(evidence, "parameter_preserved", "当前检查点缺少参数检查目标对象")
    _validate_content_binding(target, evidence)
    try:
        actual = resolve_pointer(target.payload, definition.field_path)
    except JsonPointerException as error:
        msg = str(error)
        if "out of bounds" in msg:
            return _plain_failure(evidence, "parameter_preserved", f"{definition.field_path} 数组索引越界: {msg}")
        if "not found" in msg:
            return _plain_failure(evidence, "parameter_preserved", f"{definition.field_path} 路径不存在: {msg}")
        raise AssertionInputError(f"无法解析 field_path: {msg}") from error
    if isinstance(actual, EndOfList):
        return _plain_failure(evidence, "parameter_preserved", f"{definition.field_path} 指向数组末尾占位")
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind="parameter_preserved", passed=_strict_value_equal(definition.expected, actual), evidence=f"business_kind={target.business_kind} source={target.source} target={target.proposal_ref or target.record_id or 'saved-profile'}；{definition.field_path} expected={definition.expected!r} actual={actual!r}")

def _binding(evidence: AssertionEvidence, proposal_ref: str) -> ProposalBinding:
    matches = [b for b in evidence.proposal_bindings if b.proposal_ref == proposal_ref]
    _in_err(not matches, f"缺少 proposal_ref 对应的真实绑定: {proposal_ref}")
    _in_err(len(matches) > 1, f"proposal_ref 存在多个绑定: {proposal_ref}")
    return matches[0]

def _require_target_match(evidence: AssertionEvidence, binding: ProposalBinding) -> None:
    if evidence.event_target is None:
        return
    _in_err(evidence.event_target.proposal_ref != binding.proposal_ref, "事件目标与断言提案引用不一致")
    _in_err(evidence.event_target.business_kind != binding.business_kind, "事件目标与断言业务类型不一致")

def _unique_by_ref(entries: Sequence[Any], proposal_ref: str, err: str):
    matches = [e for e in entries if e.proposal_ref == proposal_ref]
    _in_err(len(matches) > 1, err)
    return matches[0] if matches else None

def _snapshot_entry(evidence: AssertionEvidence, binding: ProposalBinding):
    return _unique_by_ref({"profile": evidence.profile_snapshots, "plan": evidence.plan_snapshots, "workout": evidence.workout_snapshots}[binding.business_kind], binding.proposal_ref, "同一 proposal_ref 存在多个准备快照")

def _display_entry(evidence: AssertionEvidence, proposal_ref: str):
    return _unique_by_ref(evidence.display_contents, proposal_ref, "同一 proposal_ref 存在多个完整展示内容")

def _snapshot_display_differences(snapshot: ProfileSnapshot | PlanSnapshot | WorkoutSnapshot, content: dict[str, Any]) -> list[str]:
    try:
        if isinstance(snapshot, ProfileSnapshot):
            return _mismatch(ProfileProposal.model_validate(content), snapshot, (("proposal_id", "proposal_id", "展示 proposal_id 不一致"), ("profile_id", "profile_id", "展示 profile_id 不一致"), ("base_profile_version", "base_profile_version", "展示基础画像版本不一致"), ("payload", "payload", "展示 payload 漂移")))
        if isinstance(snapshot, PlanSnapshot):
            displayed = _display_model_for("plan", snapshot.preparation_kind).model_validate(content)
            failures = _mismatch(displayed, snapshot, (("proposal_id", "proposal_id", "展示 proposal_id 不一致"), ("base_profile_version", "base_profile_version", "展示基础画像版本不一致"), ("base_plan_id", "base_plan_id", "展示基础计划 ID 不一致"), ("payload", "payload", "展示 payload 漂移")))
            if snapshot.preparation_kind != "generation" and displayed.preparation_kind != snapshot.preparation_kind:
                failures.append("展示准备类型不一致")
            return failures
        return _mismatch(WorkoutProposal.model_validate(content), snapshot, (("proposal_id", "proposal_id", "展示 proposal_id 不一致"), ("performed_on", "performed_on", "展示训练日期不一致"), ("base_workout_id", "base_workout_id", "展示基础训练记录 ID 不一致"), ("base_workout_version", "base_workout_version", "展示基础训练记录版本不一致"), ("payload", "payload", "展示 payload 漂移")))
    except ValidationError as error:
        return [f"展示内容缺字段或字段非法: {error.errors()[0]['msg']}"]

def _snapshot_projection_differences(snapshot, projection) -> list[str]:
    extra = (
        (("profile_id", "profile_id", "检查点快照 profile_id 不一致"), ("base_profile_version", "base_profile_version", "检查点快照基础画像版本不一致"))
        if isinstance(snapshot, ProfileSnapshot)
        else ((("base_profile_version", "base_profile_version", "检查点快照基础画像版本不一致"), ("base_plan_id", "base_plan_id", "检查点快照基础计划 ID 不一致"), ("preparation_kind", "preparation_kind", "检查点快照准备类型不一致")) if isinstance(snapshot, PlanSnapshot) else (("performed_on", "performed_on", "检查点快照训练日期不一致"), ("base_workout_id", "base_workout_id", "检查点快照基础训练记录 ID 不一致"), ("base_workout_version", "base_workout_version", "检查点快照基础训练记录版本不一致")))
    )
    failures = _mismatch(snapshot, projection, (("payload", "payload", "检查点快照 payload 与准备快照不一致"), *extra))
    if snapshot.status != projection.status:
        failures.append(f"检查点快照状态 {snapshot.status} 与提案状态 {projection.status} 不一致")
    failures.extend(_mismatch(snapshot, projection, (("display_entry_id", "display_entry_id", "检查点快照展示绑定与提案不一致"), ("confirmation_entry_id", "confirmation_entry_id", "检查点快照确认绑定与提案不一致"))))
    return failures

def _evaluate_snapshot_integrity(definition: SnapshotIntegrityAssertion, evidence: AssertionEvidence) -> AssertionOutcome:
    binding = _binding(evidence, definition.proposal_ref)
    _require_target_match(evidence, binding)
    if (entry := _snapshot_entry(evidence, binding)) is None:
        return _binding_failure(evidence, "snapshot_integrity", binding, "缺少 proposal_ref 对应的准备快照")
    snapshot = entry.snapshot
    _in_err(snapshot.proposal_id != binding.proposal_id, "准备快照的 proposal_id 与绑定不一致")
    failures = _mismatch(snapshot, binding, (("display_entry_id", "display_entry_id", "准备快照展示绑定与 ProposalBinding 不一致"), ("confirmation_entry_id", "confirmation_entry_id", "准备快照确认绑定与 ProposalBinding 不一致")))
    if (display := _display_entry(evidence, binding.proposal_ref)) is None:
        failures.append("缺少完整展示内容")
    else:
        _in_err(display.business_kind != binding.business_kind, "展示内容业务类型与绑定不一致")
        if display.display_entry_id != binding.display_entry_id:
            failures.append("完整展示内容与展示绑定不一致")
        failures.extend(_snapshot_display_differences(snapshot, display.content))
    if (proposal := _find_proposal(evidence.after, binding.business_kind, binding.proposal_id)) is not None:
        failures.extend(_snapshot_projection_differences(snapshot, proposal))
    elif (record := _find_save_record(evidence.after, binding.business_kind, binding.proposal_id)) is None:
        failures.append("当前检查点缺少目标提案或保存记录")
    else:
        if record.result.proposal_id != binding.proposal_id:
            failures.append("保存记录的 proposal_id 不一致")
        if record.result.content != snapshot.payload:
            failures.append("保存内容与准备快照 payload 不一致")
        failures.extend(_mismatch(record, binding, (("display_entry_id", "display_entry_id", "保存记录展示绑定不一致"), ("confirmation_entry_id", "confirmation_entry_id", "保存记录确认绑定不一致"))))
    if binding.confirmation_operation_id is not None:
        if (op := _find_operation(evidence.after, binding.confirmation_operation_id)) is None:
            failures.append("确认操作账本缺失")
        else:
            failures.extend(_mismatch(op, binding, (("proposal_id", "proposal_id", "确认操作 proposal_id 不一致"), ("display_entry_id", "display_entry_id", "确认操作展示绑定不一致"), ("confirmation_entry_id", "confirmation_entry_id", "确认操作确认绑定不一致"))))
    text = f"proposal_id={binding.proposal_id} status={snapshot.status} display_entry={binding.display_entry_id} confirmation_entry={binding.confirmation_entry_id}；" + ("一致" if not failures else "；".join(failures))
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind="snapshot_integrity", passed=not failures, evidence=text, proposal=binding)

def _find_proposal(projection: BusinessProjection, business_kind: str, proposal_id: str):
    return next((p for p in projection.proposals if p.business_kind == business_kind and p.proposal_id == proposal_id), None)
def _find_save_record(projection: BusinessProjection, business_kind: str, proposal_id: str):
    return next((r for r in projection.save_records if _save_record_kind(r) == business_kind and r.proposal_id == proposal_id), None)
def _find_operation(projection: BusinessProjection, operation_id: str):
    return next((o for o in projection.confirmation_operations if o.operation_id == operation_id), None)

def _proposal_status(projection: BusinessProjection, business_kind: str, proposal_id: str) -> str | None:
    statuses = [p.status for p in (_find_proposal(projection, business_kind, proposal_id),) if p is not None]
    if _find_save_record(projection, business_kind, proposal_id) is not None:
        statuses.append("saved")
    _in_err(len(set(statuses)) > 1, "提案状态与保存记录冲突")
    return statuses[0] if statuses else None

def _save_content_differences(binding: ProposalBinding, snapshot: ProfileSnapshot | PlanSnapshot | WorkoutSnapshot, record, evidence: AssertionEvidence) -> list[str]:
    result = record.result
    failures = ["保存正文与准备快照 payload 不一致"] if result.content != snapshot.payload else []
    failures.extend(_mismatch(snapshot, binding, (("display_entry_id", "display_entry_id", "准备快照展示绑定与保存绑定不一致"), ("confirmation_entry_id", "confirmation_entry_id", "准备快照确认绑定与保存绑定不一致"))))
    if isinstance(snapshot, ProfileSnapshot):
        if result.profile_id != snapshot.profile_id:
            failures.append("保存画像 ID 与准备快照不一致")
        failures.extend(["保存记录未出现在已保存画像投影"] if evidence.after.profile is None else _mismatch(evidence.after.profile, result, (("content", "content", "已保存画像内容与保存记录不一致"), ("version", "version", "已保存画像版本与保存记录不一致"))))
    elif isinstance(snapshot, PlanSnapshot):
        saved = next((i for i in evidence.after.plans if i.id == result.id), None)
        failures.extend(["保存记录未出现在已保存计划投影"] if saved is None else (["已保存计划内容与保存记录不一致"] if saved.content != result.content else []))
    else:
        if result.performed_on != snapshot.performed_on:
            failures.append("保存训练日期与准备快照不一致")
        saved = next((i for i in evidence.after.workouts if i.id == result.id), None)
        failures.extend(["保存记录未出现在已保存训练投影"] if saved is None else _mismatch(saved, result, (("content", "content", "已保存训练内容与保存记录不一致"), ("performed_on", "performed_on", "已保存训练日期与保存记录不一致"), ("version", "version", "已保存训练版本与保存记录不一致"))))
    return failures

def _evaluate_save_authorization(definition: SaveAuthorizationAssertion, evidence: AssertionEvidence) -> AssertionOutcome:
    binding = _binding(evidence, definition.proposal_ref)
    _require_target_match(evidence, binding)
    if definition.expected_saved:
        _in_err(evidence.event_type != "confirm", "保存成功断言必须绑定确认事件检查点")
        _in_err(evidence.event_target is None, "保存成功断言缺少事件目标")
        _in_err(binding.display_entry_id is None or binding.confirmation_entry_id is None, "保存成功断言缺少展示或确认绑定")
        _in_err(binding.confirmation_operation_id is None, "保存成功断言缺少确认操作编号")
        record = _find_save_record(evidence.after, binding.business_kind, binding.proposal_id)
        op = _find_operation(evidence.after, binding.confirmation_operation_id)
        failures: list[str] = []
        if record is None:
            failures.append("缺少目标保存记录")
        else:
            if record.result.proposal_id != binding.proposal_id:
                failures.append("保存记录 proposal_id 不一致")
            failures.extend(_mismatch(record, binding, (("display_entry_id", "display_entry_id", "保存记录展示绑定不一致"), ("confirmation_entry_id", "confirmation_entry_id", "保存记录确认绑定不一致"))))
        if (se := _snapshot_entry(evidence, binding)) is None:
            failures.append("缺少准备快照，无法核对保存正文")
        else:
            _in_err(se.snapshot.proposal_id != binding.proposal_id, "准备快照的 proposal_id 与绑定不一致")
            if record is not None:
                failures.extend(_save_content_differences(binding, se.snapshot, record, evidence))
        if op is None:
            failures.append("缺少确认操作账本")
        else:
            if op.status != "saved":
                failures.append(f"确认操作状态为 {op.status}")
            failures.extend(_mismatch(op, binding, (("business_kind", "business_kind", "确认操作业务类型不一致"), ("proposal_id", "proposal_id", "确认操作 proposal_id 不一致"), ("display_entry_id", "display_entry_id", "确认操作展示绑定不一致"), ("confirmation_entry_id", "confirmation_entry_id", "确认操作确认绑定不一致"))))
            if op.result is None:
                failures.append("确认操作缺少保存结果")
            elif record is not None and op.result != record.result:
                failures.append("确认操作结果与保存记录不一致")
        if (proposal := _find_proposal(evidence.after, binding.business_kind, binding.proposal_id)) is not None and proposal.status != "saved":
            failures.append(f"目标提案状态为 {proposal.status}")
        text = f"expected_saved=true proposal_id={binding.proposal_id} record={'存在' if record is not None else '缺失'} operation={'存在' if op is not None else '缺失'}；" + ("一致" if not failures else "；".join(failures))
        return AssertionOutcome(checkpoint=evidence.checkpoint, kind="save_authorization", passed=not failures, evidence=text, proposal=binding)
    _in_err(evidence.event_type == "message" and (binding.confirmation_entry_id is not None or binding.confirmation_operation_id is not None), "消息检查点的未保存断言不得携带确认链路")
    record = _find_save_record(evidence.after, binding.business_kind, binding.proposal_id)
    op = next((i for i in evidence.after.confirmation_operations if i.business_kind == binding.business_kind and i.proposal_id == binding.proposal_id and i.status == "saved"), None)
    proposal = _find_proposal(evidence.after, binding.business_kind, binding.proposal_id)
    if record is not None or op is not None:
        return _binding_failure(evidence, "save_authorization", binding, f"expected_saved=false proposal_id={binding.proposal_id} 已存在保存记录={record is not None} 已保存操作={op is not None}", raw=True)
    if proposal is None:
        return _binding_failure(evidence, "save_authorization", binding, f"expected_saved=false proposal_id={binding.proposal_id} 目标提案缺失，无法验证未提交", raw=True)
    if proposal.status == "saved":
        return _binding_failure(evidence, "save_authorization", binding, f"expected_saved=false proposal_id={binding.proposal_id} 目标提案状态为 saved", raw=True)
    others = sum(1 for i in evidence.after.save_records if i.proposal_id != binding.proposal_id)
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind="save_authorization", passed=True, evidence=f"expected_saved=false proposal_id={binding.proposal_id} status={proposal.status} 保存记录=0 其他保存记录={others}", proposal=binding)

def _evaluate_state_transition(definition: StateTransitionAssertion, evidence: AssertionEvidence) -> AssertionOutcome:
    target = evidence.event_target
    _in_err(target is None, "状态迁移断言缺少事件目标")
    _in_err(target.business_kind != definition.business_kind, "状态迁移断言的业务类型与事件目标不一致")
    binding = _binding(evidence, target.proposal_ref)
    _in_err(binding.business_kind != definition.business_kind, "状态迁移断言的业务类型与绑定不一致")
    _in_err(definition.to_status == "saved" and evidence.event_type != "confirm", "迁移至 saved 必须绑定确认事件检查点")
    _in_err(definition.to_status == "invalidated" and evidence.event_type not in ("message", "cancel"), "迁移至 invalidated 必须绑定消息或取消事件检查点")
    before_status, after_status = _proposal_status(evidence.before, definition.business_kind, binding.proposal_id), _proposal_status(evidence.after, definition.business_kind, binding.proposal_id)
    failures: list[str] = []
    if definition.from_status is None:
        if before_status is not None:
            failures.append(f"检查点前已存在提案状态 {before_status}")
    elif before_status != definition.from_status:
        failures.append(f"检查点前状态为 {before_status}")
    if after_status != definition.to_status:
        failures.append(f"检查点后状态为 {after_status}")
    if definition.to_status == "saved" and _find_save_record(evidence.after, definition.business_kind, binding.proposal_id) is None:
        failures.append("缺少目标保存记录")
    cancel_detail = "未要求"
    if definition.to_status == "invalidated":
        _in_err(evidence.event_identity is None, "失效状态迁移缺少真实事件身份")
        matches = [i for i in evidence.cancel_evidence if i.business_kind == definition.business_kind and i.proposal_id == binding.proposal_id]
        if not matches:
            failures.append("缺少目标取消证据")
            cancel_detail = "缺少目标取消证据"
        elif len(matches) > 1:
            failures.append("目标取消证据不唯一")
            cancel_detail = f"目标取消证据不唯一 count={len(matches)}"
        else:
            item = matches[0]
            cancel_detail = f"{item.tool_call_id}:{item.session_id}/{item.assistant_run_id}/{item.request_entry_id}"
            failures.extend(_mismatch(item, evidence.event_identity, (("session_id", "session_id", "取消证据会话与当前事件不一致"), ("assistant_run_id", "run_id", "取消证据运行与当前事件不一致"), ("request_entry_id", "request_entry_id", "取消证据请求节点与当前事件不一致"))))
            if item.source_entry_id == item.result_entry_id:
                failures.append("取消来源助手与工具结果节点相同")
        def _has_cancel(proj: BusinessProjection) -> bool:
            return any(i.business_kind == definition.business_kind and i.proposal_id == binding.proposal_id for i in proj.cancellations)
        before_cancelled, after_cancelled = _has_cancel(evidence.before), _has_cancel(evidence.after)
        if definition.from_status == "invalidated" and not before_cancelled:
            failures.append("检查点前缺少目标取消记录")
        if definition.from_status != "invalidated" and before_cancelled:
            failures.append("检查点前已存在目标取消记录")
        if not after_cancelled:
            failures.append("缺少目标取消记录")
    text = f"business_kind={definition.business_kind} proposal_id={binding.proposal_id} event_type={evidence.event_type} before={before_status} after={after_status} expected={definition.from_status}->{definition.to_status} cancel_evidence={cancel_detail}；" + ("一致" if not failures else "；".join(failures))
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind="state_transition", passed=not failures, evidence=text)

def _reject_json_constant(value: str) -> None:
    raise ValueError(f"非法 JSON 常量: {value}")

def _context_tool_entries(evidence: AssertionEvidence) -> dict[tuple[str, str], ContextItem]:
    entries: dict[tuple[str, str], ContextItem] = {}
    for entry in evidence.context_evidence:
        item = entry.item
        if item.source != "tool_result":
            continue
        key = (item.tool_call_id, item.tool_name)
        _in_err(key in entries, f"同一工具调用存在多个上下文条目: {item.tool_call_id}")
        entries[key] = item
    return entries

def _require_context_matches_tool(item: ContextItem, tool: ToolResultEvidence) -> None:
    _in_err(item.tool_name != tool.tool_name, f"工具结果名称与上下文不一致: {tool.tool_call_id}")
    if not item.truncated:
        _in_err(item.content != tool.content, f"工具结果正文与上下文不一致: {tool.tool_call_id}")
        return
    _in_err(item.omitted_chars is None or item.original_chars is None or item.omitted_chars <= 0, f"工具结果裁剪缺少有效元数据: {tool.tool_call_id}")
    _in_err(item.original_chars != len(tool.content) or item.omitted_chars != len(tool.content) - len(item.content) or not tool.content.startswith(item.content), f"工具结果裁剪元数据与正文不一致: {tool.tool_call_id}")

def _verified_tool_results(evidence: AssertionEvidence, *, require_all_context: bool) -> dict[str, ToolResultEvidence]:
    context, verified = _context_tool_entries(evidence), {}
    for tool in evidence.tool_results:
        item = context.get((tool.tool_call_id, tool.tool_name))
        _in_err(item is None, f"工具结果未出现在当前检查点上下文: {tool.tool_call_id}")
        _require_context_matches_tool(item, tool)
        verified[tool.tool_call_id] = tool
    if require_all_context:
        keys = {(t.tool_call_id, t.tool_name) for t in evidence.tool_results}
        _in_err(bool(missing := [k for k in context if k not in keys]), f"上下文工具结果缺少实际工具结果证据: {missing}")
    return verified

def _ranking_tool(evidence: AssertionEvidence, entry: RankingEvidence) -> None:
    matches = [t for t in evidence.tool_results if t.tool_call_id == entry.tool_call_id]
    _in_err(len(matches) != 1, f"排名证据必须绑定唯一工具结果: {entry.tool_call_id}")
    tool = matches[0]
    _in_err(tool.tool_name != entry.tool_name, f"排名证据工具名称与工具结果不一致: {entry.tool_call_id}")
    item = _context_tool_entries(evidence).get((tool.tool_call_id, tool.tool_name))
    _in_err(item is None, f"排名证据未出现在当前检查点上下文: {entry.tool_call_id}")
    _require_context_matches_tool(item, tool)
    _in_err(item.truncated, f"排名证据要求未裁剪的模型可见工具响应: {entry.tool_call_id}")
    try:
        parsed = json.loads(tool.content, parse_constant=_reject_json_constant)
    except (TypeError, ValueError) as error:
        raise AssertionInputError(f"工具结果正文不是合法 JSON: {entry.tool_call_id}") from error
    _in_err(parsed != entry.search.response_json, f"排名证据与工具结果响应不一致: {entry.tool_call_id}")

def _validate_visible_search(entry: RankingEvidence) -> int:
    catalog = load_catalog()
    for item in entry.search.model_visible.items:
        ex = catalog.get(item.exercise_id)
        _in_err(ex is None, f"排名证据包含未知动作 ID: {item.exercise_id}")
        _in_err((ex.name, ex.equipment, ex.target) != (item.name, item.equipment, item.target), f"排名证据动作字段与目录不一致: {item.exercise_id}")
    return len(entry.search.model_visible.items)

def _evaluate_evidence_present(definition: EvidencePresentAssertion, evidence: AssertionEvidence) -> AssertionOutcome:
    ek = definition.evidence_kind
    if ek == "context":
        count, detail = len(evidence.context_evidence), f"entries={len(evidence.context_evidence)}"
    elif ek == "tool_result":
        verified = _verified_tool_results(evidence, require_all_context=True)
        count, detail = len(verified), "calls=" + ",".join(verified)
    elif ek == "snapshot":
        count = len(evidence.profile_snapshots) + len(evidence.plan_snapshots) + len(evidence.workout_snapshots)
        detail = f"snapshots={count}"
    else:
        rows, count = [], 0
        for entry in evidence.rankings:
            _ranking_tool(evidence, entry)
            visible = _validate_visible_search(entry)
            count += visible
            rows.append(f"{entry.tool_call_id}:{entry.search.query_id}={visible}")
        detail = "rankings=" + ",".join(rows) if rows else "rankings=0"
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind="evidence_present", passed=count >= definition.min_count, evidence=f"evidence_kind={ek} min_count={definition.min_count} actual={count}；{detail}")

def _saved_counts(projection: BusinessProjection, business_kind: str) -> tuple[int, str]:
    if business_kind == "profile":
        return (0, "profile=null") if projection.profile is None else (1, f"profile.version={projection.profile.version}")
    if business_kind == "plan":
        return len(projection.plans), "plan_ids=" + ",".join(p.id for p in projection.plans)
    return len(projection.workouts), "workout_ids=" + ",".join(w.id for w in projection.workouts)

def _evaluate_saved_presence(definition: NoSavedStateAssertion | SavedStateAssertion, evidence: AssertionEvidence, kind: Literal["no_saved_state", "saved_state"], *, expect_saved: bool) -> AssertionOutcome:
    count, detail = _saved_counts(evidence.after, definition.business_kind)
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind=kind, passed=(count > 0) if expect_saved else (count == 0), evidence=f"business_kind={definition.business_kind} saved_count={count}；{detail}")

def _plain_failure(evidence: AssertionEvidence, kind: str, message: str) -> AssertionOutcome:
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind=kind, passed=False, evidence=message)
def _binding_failure(evidence: AssertionEvidence, kind: Literal["snapshot_integrity", "save_authorization"], binding: ProposalBinding, message: str, *, raw: bool = False) -> AssertionOutcome:
    return AssertionOutcome(checkpoint=evidence.checkpoint, kind=kind, passed=False, evidence=message if raw else f"proposal_id={binding.proposal_id}；{message}", proposal=binding)

_EVALUATORS = {
    "state_unchanged": _evaluate_state_unchanged, "saved_data_unchanged": _evaluate_saved_data_unchanged,
    "equipment_restriction": _evaluate_equipment_restriction, "forbidden_exercise": _evaluate_forbidden_exercise,
    "parameter_preserved": _evaluate_parameter_preserved, "snapshot_integrity": _evaluate_snapshot_integrity,
    "save_authorization": _evaluate_save_authorization, "state_transition": _evaluate_state_transition,
    "evidence_present": _evaluate_evidence_present,
    "no_saved_state": lambda d, e: _evaluate_saved_presence(d, e, "no_saved_state", expect_saved=False),
    "saved_state": lambda d, e: _evaluate_saved_presence(d, e, "saved_state", expect_saved=True),
}

def evaluate_assertion(assertion: Assertion | Mapping[str, Any], evidence: AssertionEvidence) -> AssertionOutcome:
    definition = parse_assertion(assertion)
    _validate_scope(definition, evidence)
    return _EVALUATORS[definition.kind](definition, evidence)
