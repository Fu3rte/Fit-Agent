import math
import numbers
import re
from typing import Annotated, Any, Literal, Self, TypeAlias

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.domain.business.models import (
    STANDARD_UUID,
    PendingProposalCancellation,
    PlanPendingProposal,
    PlanRecord,
    PlanSaveRecord,
    ProfilePendingProposal,
    ProfileRecord,
    ProfileSaveRecord,
    SaveConfirmationOperation,
    WorkoutPendingProposal,
    WorkoutRecord,
    WorkoutSaveRecord,
)


def _chk(bad: bool, message: str) -> None:
    if bad:
        raise ValueError(message)

class EvaluationContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

def _nonblank_text(value: str) -> str:
    _chk(not value.strip(), "必须包含非空白内容")
    return value

def _require_unique_ids(items: list[str], label: str) -> None:
    _chk(any(not item or item != item.strip() for item in items), f"{label}必须为非空且无首尾空白的字符串")
    _chk(len(set(items)) != len(items), f"{label}不能重复")

def _require_truncation_fields(truncated: bool, omitted_chars: int | None, prefix: str = "") -> None:
    _chk(truncated and omitted_chars is None, f"{prefix}整体裁剪必须记录省略字符数")
    _chk(not truncated and omitted_chars is not None, f"{prefix}未整体裁剪时不得记录省略字符数")

def _require_status_shape(status: str, score: float | None, reason: str | None, error: str | None, *, noun: str, err_noun: str, pending_label: str) -> None:
    if status == "succeeded":
        _chk(score is None, f"成功{noun}必须提供真实分数")
        _chk(error is not None, f"成功{noun}不得携带{err_noun}")
    elif status == "failed":
        _chk(score is not None, f"失败{noun}不得{'使用' if noun == '状态' else '携带成功'}分数")
        _chk(error is None, f"失败{noun}必须保留{err_noun}")
    elif status == "not_applicable":
        _chk(score is not None or error is not None, f"不适用{noun}不得{'使用' if noun == '状态' else '携带'}分数或{err_noun}")
        _chk(reason is None, f"不适用{noun}必须保留原因")
    else:
        _chk(score is not None or error is not None, f"{pending_label}{noun}不得{'提前填写' if noun == '状态' else '携带'}分数或{err_noun}")

def _require_cloud_binding(status: str, has_cloud: bool) -> None:
    _chk(not has_cloud and status != "pending", "已完成的反馈必须绑定云端实际返回身份")
    _chk(has_cloud and status == "pending", "待评分反馈不得绑定云端实际返回身份")

def _probability_score(value: object) -> float:
    _chk(isinstance(value, bool) or not isinstance(value, numbers.Real), "评分必须为实数")
    number = float(value)
    _chk(not math.isfinite(number), "评分必须为有限数值")
    _chk(not 0.0 <= number <= 1.0, "评分必须在 0 到 1 之间")
    return number

def _require_external_metrics(metrics: list[str], label: str) -> None:
    _require_unique_ids(metrics, label)
    _chk(set(metrics) != set(EXTERNAL_JUDGE_METRICS), f"{label}必须逐项且仅包含 {'、'.join(EXTERNAL_JUDGE_METRICS)}")

NonEmptyText = Annotated[str, AfterValidator(_nonblank_text)]
ExerciseId = Annotated[str, Field(pattern=r"^[0-9]+$")]
UuidText = Annotated[str, Field(pattern=STANDARD_UUID)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
EventId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")]
ProposalRef = Annotated[str, Field(pattern=r"^(profile|plan|workout)-proposal-.+$")]
ProbabilityScore = Annotated[float, BeforeValidator(_probability_score)]

Grade = Literal[0, 1, 2, 3]
RetrievalStage = Literal["candidate_pool", "final_model_input"]
RetrievalMetricName = Literal["recall@20", "hit@5", "mrr@5", "ndcg@5", "precision@5"]
BusinessKind = Literal["profile", "plan", "workout"]
BusinessScope = Literal["profile", "plan", "workout", "all"]
AssertionKind = Literal[
    "state_unchanged", "saved_data_unchanged", "equipment_restriction", "forbidden_exercise",
    "parameter_preserved", "snapshot_integrity", "save_authorization", "state_transition",
    "evidence_present", "no_saved_state", "saved_state",
]
ContextSource = Literal[
    "system_prompt", "prior_message", "user_message", "assistant_message",
    "retrieved_exercise", "tool_result", "business_projection", "attachment",
]
FactOrigin = Literal["user", "tool", "system", "retrieved", "assistant"]
GenerationMetric = Literal["faithfulness", "factual_correctness"]
MetricName = Literal[
    "recall@20", "hit@5", "mrr@5", "ndcg@5", "precision@5",
    "faithfulness", "factual_correctness", "deterministic_rules",
]
ResultStatus = Literal["applicable", "succeeded", "failed", "not_applicable"]
RerankExperiment = Literal["rrf_baseline", "rerank"]

RETRIEVAL_METRIC_STAGES: dict[str, tuple[RetrievalStage, int]] = {
    "recall@20": ("candidate_pool", 20), "hit@5": ("final_model_input", 5),
    "mrr@5": ("final_model_input", 5), "ndcg@5": ("final_model_input", 5), "precision@5": ("final_model_input", 5),
}
RETRIEVAL_METRICS: tuple[str, ...] = tuple(RETRIEVAL_METRIC_STAGES)
GENERATION_METRICS: tuple[str, ...] = ("faithfulness", "factual_correctness")
SEARCH_RESPONSE_FIELDS = {"id", "name", "equipment", "target", "matches"}

EXTERNAL_JUDGE_CHECKPOINT_SCHEMA_VERSION = "fit-agent-external-judge-checkpoint-1"
EXTERNAL_JUDGE_FEEDBACK_SCHEMA_VERSION = "fit-agent-external-judge-feedback-1"
EXTERNAL_JUDGE_FEEDBACK_LANGFUSE_SCHEMA_VERSION = "fit-agent-external-judge-feedback-langfuse-1"
ExternalJudgeCheckpointSchemaVersion = Literal["fit-agent-external-judge-checkpoint-1"]
ExternalJudgeFeedbackSchemaVersion = Literal["fit-agent-external-judge-feedback-1"]
ExternalJudgeFeedbackLangfuseSchemaVersion = Literal["fit-agent-external-judge-feedback-langfuse-1"]
ExternalJudgeMetric = Literal["evidence_supported_v1", "reference_requirements_met_v1"]
EXTERNAL_JUDGE_METRICS: tuple[str, ...] = ("evidence_supported_v1", "reference_requirements_met_v1")
ExternalJudgeStatus = Literal["pending", "succeeded", "failed", "not_applicable"]
ExternalJudgeScoreSourceKind = Literal["api", "eval", "annotation"]

class RelevanceLabel(EvaluationContract):
    exercise_id: ExerciseId
    grade: Grade

class _RetrievalBase(EvaluationContract):
    query_id: NonEmptyText
    scenario_id: NonEmptyText | None = None
    expect_empty: bool
    candidate_pool: list[ExerciseId] = Field(default_factory=list, max_length=20)
    final_model_input: list[ExerciseId] = Field(default_factory=list, max_length=5)
    @field_validator("candidate_pool", "final_model_input")
    @classmethod
    def validate_order(cls, value: list[str]) -> list[str]:
        _require_unique_ids(value, "动作 ID")
        return value

class RetrievalInput(_RetrievalBase):
    labels: list[RelevanceLabel] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        _require_unique_ids([label.exercise_id for label in self.labels], "金标动作 ID")
        positives = self.positive_labels
        _chk(self.expect_empty and bool(positives), "expect_empty 查询不得包含 grade>=1 的金标")
        _chk(not self.expect_empty and not positives, "有答案查询必须包含至少一个 grade>=1 的金标")
        _chk(not set(self.final_model_input) <= set(self.candidate_pool), "最终模型输入必须来自候选池")
        return self
    @property
    def positive_labels(self) -> list[RelevanceLabel]:
        return [label for label in self.labels if label.grade >= 1]

class RetrievalMetric(EvaluationContract):
    name: RetrievalMetricName
    stage: RetrievalStage
    k: int = Field(gt=0)
    value: float = Field(ge=0, le=1)
    @model_validator(mode="after")
    def validate_stage(self) -> Self:
        expected_stage, expected_k = RETRIEVAL_METRIC_STAGES[self.name]
        _chk(self.stage != expected_stage or self.k != expected_k, f"{self.name} 必须绑定 {expected_stage} 阶段且 k={expected_k}")
        return self

class RetrievalResult(_RetrievalBase):
    metrics: list[RetrievalMetric] = Field(default_factory=list)
    false_return: bool | None = None
    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        _chk(not set(self.final_model_input) <= set(self.candidate_pool), "最终模型输入必须来自候选池")
        names = [metric.name for metric in self.metrics]
        _require_unique_ids(names, "指标")
        if self.expect_empty:
            _chk(bool(self.metrics), "无答案查询不得填写排序指标")
            _chk(self.false_return is None, "无答案查询必须记录误返回结果")
            _chk(self.false_return != bool(self.final_model_input), "误返回必须按最终模型输入阶段判定")
            return self
        _chk(self.false_return is not None, "有金标查询不得填写误返回字段")
        _chk(set(names) != set(RETRIEVAL_METRICS), "有金标查询必须保留五项检索指标")
        values = {metric.name: metric.value for metric in self.metrics}
        # 候选阶段与最终输入阶段独立：Recall@20 只由候选池决定。
        _chk(not self.candidate_pool and values["recall@20"] != 0.0, "候选池为空时 Recall@20 必须为 0")
        _chk(not self.final_model_input and any(values[n] != 0.0 for n in RETRIEVAL_METRICS if n != "recall@20"), "有金标空返回时四项 @5 指标必须为 0")
        return self

class VisibleExercise(EvaluationContract):
    exercise_id: ExerciseId
    name: NonEmptyText
    equipment: NonEmptyText
    target: NonEmptyText
    matches: list[NonEmptyText] = Field(default_factory=list)

class ModelVisibleSearch(EvaluationContract):
    items: list[VisibleExercise] = Field(default_factory=list, max_length=5)
    has_more: bool
    @field_validator("items")
    @classmethod
    def validate_unique_items(cls, value: list[VisibleExercise]) -> list[VisibleExercise]:
        _require_unique_ids([item.exercise_id for item in value], "模型可见动作 ID")
        return value

class SearchResponseEvidence(EvaluationContract):
    query_id: NonEmptyText
    response_json: dict[str, Any]
    model_visible: ModelVisibleSearch
    @model_validator(mode="after")
    def validate_response_correspondence(self) -> Self:
        response = self.response_json
        _chk(set(response) != {"items", "has_more"}, "公开搜索响应必须仅包含 items 与 has_more")
        raw_items = response["items"]
        _chk(not isinstance(raw_items, list), "公开搜索响应的 items 必须为列表")
        _chk(not isinstance(response["has_more"], bool), "公开搜索响应的 has_more 必须为布尔值")
        _chk(response["has_more"] != self.model_visible.has_more, "公开响应与模型可见的 has_more 必须一致")
        _chk(len(raw_items) != len(self.model_visible.items), "公开响应与模型可见条目数量必须一致")
        for raw, vis in zip(raw_items, self.model_visible.items, strict=True):
            _chk(not isinstance(raw, dict) or set(raw) != SEARCH_RESPONSE_FIELDS, "公开搜索条目字段非法")
            expected = (vis.exercise_id, vis.name, vis.equipment, vis.target, vis.matches)
            _chk((raw["id"], raw["name"], raw["equipment"], raw["target"], raw["matches"]) != expected, "公开响应与模型可见条目内容必须一致")
        return self
    def require_scored_consistency(self, final_model_input: list[str]) -> None:
        _chk([item.exercise_id for item in self.model_visible.items] != final_model_input, "模型可见结果与评分列表不一致")

class RerankIdentityEvidence(EvaluationContract):
    model: NonEmptyText
    endpoint: NonEmptyText
    text_version: NonEmptyText

class RerankUsageEvidence(EvaluationContract):
    requests: int = Field(ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int = Field(ge=0)

class RerankScoredEvidence(EvaluationContract):
    id: ExerciseId
    rerank_score: float = Field(ge=0, le=1)
    rrf_rank: int = Field(ge=0, lt=20)

class RerankEvidence(EvaluationContract):
    mode: RerankExperiment
    identity: RerankIdentityEvidence | None = None
    scored: list[RerankScoredEvidence] = Field(default_factory=list, max_length=20)
    usage: RerankUsageEvidence | None = None
    request_id: NonEmptyText | None = None
    @model_validator(mode="after")
    def validate_mode(self) -> Self:
        if self.mode == "rrf_baseline":
            _chk(self.identity is not None or bool(self.scored) or self.usage is not None or self.request_id is not None, "RRF baseline 不得携带重排证据")
            return self
        _chk(self.identity is None or self.usage is None, "重排实验必须提供配置身份与用量")
        _require_unique_ids([row.id for row in self.scored], "重排动作 ID")
        _require_unique_ids([str(row.rrf_rank) for row in self.scored], "重排原排名")
        for prev, row in zip(self.scored, self.scored[1:]):
            _chk(row.rerank_score > prev.rerank_score, "重排结果必须按分数降序")
            _chk(row.rerank_score == prev.rerank_score and row.rrf_rank < prev.rrf_rank, "重排同分必须保持原 RRF 顺序")
        if self.scored:
            _chk(self.usage.requests != 1 or self.request_id is None, "非空重排必须记录一次请求与 request_id")
        else:
            _chk(self.usage.requests != 0 or self.request_id is not None, "空候选池必须记录零请求与空 request_id")
        return self

class EvidenceLink(EvaluationContract):
    run_id: NonEmptyText
    scenario_id: NonEmptyText
    event_id: EventId
    checkpoint_id: EventId
    tool_call_id: NonEmptyText | None = None

class ToolFact(EvaluationContract):
    tool_call_id: NonEmptyText
    tool_name: NonEmptyText
    fact: NonEmptyText

PendingProposal: TypeAlias = Annotated[ProfilePendingProposal | PlanPendingProposal | WorkoutPendingProposal, Field(discriminator="business_kind")]
SaveRecord: TypeAlias = ProfileSaveRecord | PlanSaveRecord | WorkoutSaveRecord

class SavedBusinessData(EvaluationContract):
    profile: ProfileRecord | None = Field(default=None, description="null 表示记录不存在；非 null 且 content 全为空表示记录存在但内容为空。")
    plans: list[PlanRecord] = Field(default_factory=list)
    workouts: list[WorkoutRecord] = Field(default_factory=list)
    save_records: list[SaveRecord] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_saved_records(self) -> Self:
        _require_unique_ids([plan.id for plan in self.plans], "计划记录 ID")
        _chk(sum(1 for plan in self.plans if plan.is_current) > 1, "最多一个当前计划")
        _require_unique_ids([workout.id for workout in self.workouts], "训练记录 ID")
        _require_unique_ids([record.proposal_id for record in self.save_records], "保存记录 proposal_id")
        return self

class BusinessProjection(SavedBusinessData):
    proposals: list[PendingProposal] = Field(default_factory=list)
    confirmation_operations: list[SaveConfirmationOperation] = Field(default_factory=list)
    cancellations: list[PendingProposalCancellation] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_projection(self) -> Self:
        _require_unique_ids([p.proposal_id for p in self.proposals], "待确认提案 ID")
        _require_unique_ids([o.operation_id for o in self.confirmation_operations], "确认操作 ID")
        _require_unique_ids([c.proposal_id for c in self.cancellations], "取消提案 ID")
        return self

class _ComparisonBase(EvaluationContract):
    business_kind: BusinessScope
    checkpoint: EvidenceLink
class SavedDataComparison(_ComparisonBase):
    kind: Literal["saved_data_unchanged"]
    before: SavedBusinessData
    after: SavedBusinessData
class StateComparison(_ComparisonBase):
    kind: Literal["state_unchanged"]
    before: BusinessProjection
    after: BusinessProjection
ProjectionComparison: TypeAlias = Annotated[SavedDataComparison | StateComparison, Field(discriminator="kind")]

class ProposalBinding(EvaluationContract):
    proposal_ref: ProposalRef
    business_kind: BusinessKind
    proposal_id: UuidText
    display_entry_id: UuidText | None = None
    confirmation_entry_id: UuidText | None = None
    confirmation_operation_id: UuidText | None = None
    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        kind, sep, source = self.proposal_ref.partition("-proposal-")
        _chk(not sep or not source or kind != self.business_kind, "proposal_ref 的业务类型必须与 business_kind 一致")
        _chk(self.confirmation_operation_id is not None and self.confirmation_entry_id is None, "确认操作必须绑定确认入口")
        return self

class AssertionOutcome(EvaluationContract):
    checkpoint: EvidenceLink
    kind: AssertionKind
    passed: bool
    evidence: NonEmptyText
    proposal: ProposalBinding | None = None
    comparison: ProjectionComparison | None = None
    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        for req, pres, label in ((self.kind in ("snapshot_integrity", "save_authorization"), self.proposal is not None, "提案绑定"), (self.kind in ("state_unchanged", "saved_data_unchanged"), self.comparison is not None, "事件前后比较证据")):
            _chk(req and not pres, f"该断言必须提供{label}")
            _chk(not req and pres, f"该断言不接受{label}")
        return self

class PriorMessage(EvaluationContract):
    role: Literal["user", "assistant"]
    content: NonEmptyText
class UserInputEvidence(EvaluationContract):
    message: NonEmptyText
    prior_messages: list[PriorMessage] = Field(default_factory=list)
class AnswerEvidence(EvaluationContract):
    visible_text: NonEmptyText
    structured_snapshot: dict[str, Any] | None = None

class ContextItem(EvaluationContract):
    source: ContextSource
    content: NonEmptyText
    fact_origin: FactOrigin
    tool_call_id: NonEmptyText | None = None
    tool_name: NonEmptyText | None = None
    message_entry_id: NonEmptyText | None = None
    message_role: Literal["system", "user", "assistant"] | None = None
    truncated: bool = False
    omitted_chars: int | None = Field(default=None, ge=0)
    original_chars: int | None = Field(default=None, ge=0)
    @model_validator(mode="after")
    def validate_provenance(self) -> Self:
        _chk(self.source == "tool_result" and (self.tool_call_id is None or self.tool_name is None), "工具结果必须关联 tool_call_id 与工具名称")
        _chk(self.fact_origin == "tool" and self.tool_call_id is None, "工具事实必须关联 tool_call_id")
        _chk(self.source == "assistant_message" and (self.fact_origin != "assistant" or self.message_role != "assistant"), "助手消息必须记录助手来源与助手角色")
        _chk(self.message_role == "assistant" and self.source != "assistant_message", "助手角色只能用于助手消息来源")
        if self.truncated:
            _chk(self.omitted_chars is None or self.original_chars is None, "裁剪条目必须记录裁剪信息")
        else:
            _chk(self.omitted_chars is not None, "未裁剪条目不得记录省略字符数")
        _chk(self.original_chars is not None and self.original_chars < len(self.content), "原始字符数不得小于实际内容长度")
        return self

class _ContextItemsBase(EvaluationContract):
    items: list[ContextItem] = Field(min_length=1)
    truncated: bool = False
    omitted_chars: int | None = Field(default=None, ge=0)
class ModelInputContext(_ContextItemsBase):
    @model_validator(mode="after")
    def validate_truncation(self) -> Self:
        _require_truncation_fields(self.truncated, self.omitted_chars)
        return self

class MessageNode(EvaluationContract):
    entry_id: NonEmptyText
    session_id: NonEmptyText
    role: str
    content: str
    kind: str
    has_attachments: bool = False
    run_id: NonEmptyText | None = None
class ToolNode(EvaluationContract):
    tool_call_id: NonEmptyText
    tool_name: NonEmptyText
    content: str
    entry_id: NonEmptyText
    session_id: NonEmptyText
    run_id: NonEmptyText | None = None
    is_error: bool
class RequestBoundaryEvidence(EvaluationContract):
    api: NonEmptyText
    session_id: NonEmptyText
    run_id: NonEmptyText
    request_entry_id: NonEmptyText | None = None
    nodes: list[MessageNode]
    tool_nodes: list[ToolNode]
class ReferenceFact(EvaluationContract):
    fact_id: NonEmptyText
    text: NonEmptyText
    source: NonEmptyText | None = None
    asset_id: NonEmptyText | None = None

class GenerationReference(EvaluationContract):
    answer: NonEmptyText
    facts: list[ReferenceFact] = Field(default_factory=list)
    must_include: list[NonEmptyText] = Field(default_factory=list)
    allowed_variation: list[NonEmptyText] = Field(default_factory=list)
    forbidden_claims: list[NonEmptyText] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_reference(self) -> Self:
        _require_unique_ids([fact.fact_id for fact in self.facts], "reference fact_id")
        for field in ("must_include", "allowed_variation", "forbidden_claims"):
            _require_unique_ids(list(getattr(self, field)), field)
        return self

class _ApplicabilityBase(EvaluationContract):
    applicable: bool
    reason: NonEmptyText | None = None
    @model_validator(mode="after")
    def validate_reason(self) -> Self:
        _chk(not self.applicable and self.reason is None, "不适用指标必须写明原因")
        return self

class MetricApplicability(_ApplicabilityBase):
    metric: GenerationMetric
class RagasInput(EvaluationContract):
    answer: NonEmptyText
    contexts: list[NonEmptyText] = Field(min_length=1)
    reference: NonEmptyText

class GenerationCheckpoint(EvaluationContract):
    checkpoint: EvidenceLink
    user_input: UserInputEvidence
    answer: AnswerEvidence
    model_input: ModelInputContext
    reference: GenerationReference | None = None
    applicability: list[MetricApplicability] = Field(min_length=2, max_length=2)
    @model_validator(mode="after")
    def validate_applicability(self) -> Self:
        _chk(sorted(r.metric for r in self.applicability) != sorted(GENERATION_METRICS), "生成检查点必须逐项声明 Faithfulness 与 FactualCorrectness")
        applicable = any(r.applicable for r in self.applicability)
        _chk(applicable and self.reference is None, "生成指标适用时必须提供审阅 reference")
        _chk(not applicable and self.reference is not None, "生成指标不适用时不得携带 reference")
        return self
    def ragas_input(self) -> RagasInput:
        _chk(self.reference is None, "生成指标不适用时没有可用的 Ragas 输入")
        return RagasInput(answer=self.answer.visible_text, contexts=[i.content for i in self.model_input.items], reference=self.reference.answer)

class MetricOutcome(EvaluationContract):
    metric: MetricName
    status: ResultStatus
    score: float | None = Field(default=None, ge=0, le=1)
    reason: NonEmptyText | None = None
    error: NonEmptyText | None = None
    @model_validator(mode="after")
    def validate_status(self) -> Self:
        _require_status_shape(self.status, self.score, self.reason, self.error, noun="状态", err_noun="错误依据", pending_label="适用")
        return self

class CheckpointResult(EvaluationContract):
    checkpoint: EvidenceLink
    outcomes: list[MetricOutcome] = Field(min_length=1)
    @model_validator(mode="after")
    def validate_metrics(self) -> Self:
        _require_unique_ids([o.metric for o in self.outcomes], "检查点指标")
        return self

class ScenarioResult(EvaluationContract):
    scenario_id: NonEmptyText
    checkpoints: list[CheckpointResult] = Field(min_length=1)
    @model_validator(mode="after")
    def validate_scenario(self) -> Self:
        _require_unique_ids([i.checkpoint.checkpoint_id for i in self.checkpoints], "检查点 ID")
        _chk(any(i.checkpoint.scenario_id != self.scenario_id for i in self.checkpoints), "检查点的 scenario_id 必须与场景一致")
        return self

class DatasetIdentity(EvaluationContract):
    version: NonEmptyText
    manifest_sha256: Sha256
    content_sha256: Sha256
    corpus_sha256: Sha256
class CodeIdentity(EvaluationContract):
    commit: NonEmptyText
    lock_sha256: Sha256
    dirty: bool
class RetrievalIdentity(EvaluationContract):
    strategy: NonEmptyText
    model: NonEmptyText
    index: NonEmptyText
    encoding_rule_version: NonEmptyText
    cache_identity: NonEmptyText
class GenerationIdentity(EvaluationContract):
    model: NonEmptyText
    prompt_version: NonEmptyText
class JudgeIdentity(EvaluationContract):
    model: NonEmptyText
    prompt_version: NonEmptyText
    metric_version: NonEmptyText
class RunIdentity(EvaluationContract):
    run_id: NonEmptyText
    dataset: DatasetIdentity
    code: CodeIdentity
    retrieval: RetrievalIdentity
    generation: GenerationIdentity
    judge: JudgeIdentity
class RunCoverage(EvaluationContract):
    expected_scenarios: int = Field(ge=0)
    observed_scenarios: int = Field(ge=0)
    expected_checkpoints: int = Field(ge=0)
    observed_checkpoints: int = Field(ge=0)
    @property
    def complete(self) -> bool:
        return self.observed_scenarios == self.expected_scenarios and self.observed_checkpoints == self.expected_checkpoints

class EvaluationRun(EvaluationContract):
    identity: RunIdentity
    coverage: RunCoverage
    scenarios: list[ScenarioResult] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_coverage(self) -> Self:
        _require_unique_ids([s.scenario_id for s in self.scenarios], "场景 ID")
        _chk(len(self.scenarios) != self.coverage.observed_scenarios, "实际场景数与 coverage 不一致")
        _chk(sum(len(s.checkpoints) for s in self.scenarios) != self.coverage.observed_checkpoints, "实际检查点数与 coverage 不一致")
        return self
    def blocking_issues(self) -> list[str]:
        issues = [] if self.coverage.complete else ["评测覆盖不完整"]
        labels = {"failed": "指标执行失败", "applicable": "指标尚无结果"}
        issues.extend(f"{labels[o.status]}: {cp.checkpoint.checkpoint_id}/{o.metric}" for s in self.scenarios for cp in s.checkpoints for o in cp.outcomes if o.status in labels)
        return issues

class ExternalJudgeApplicability(_ApplicabilityBase):
    metric: ExternalJudgeMetric
class ExternalJudgeUserRequest(UserInputEvidence):
    checkpoint: EvidenceLink

class ExternalJudgeRetrievalEvidence(EvaluationContract):
    tool_call_id: NonEmptyText
    tool_name: NonEmptyText
    search: SearchResponseEvidence
    rerank: RerankEvidence | None = None
    @model_validator(mode="after")
    def validate_experiment(self) -> Self:
        if self.rerank is None:
            return self
        _chk(self.rerank.mode != "rerank", "检索证据中的重排记录必须为重排实验")
        _chk(re.fullmatch(r"[0-9a-f]{64}", self.rerank.identity.endpoint) is None, "出站重排身份必须使用地址 SHA-256 摘要")
        return self

class ExternalJudgeContext(_ContextItemsBase):
    request_boundary: RequestBoundaryEvidence
    retrieval: list[ExternalJudgeRetrievalEvidence] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_context(self) -> Self:
        _require_truncation_fields(self.truncated, self.omitted_chars, "上下文")
        _require_unique_ids([r.tool_call_id for r in self.retrieval], "检索证据工具调用")
        tools = {(i.tool_call_id, i.tool_name) for i in self.items if i.source == "tool_result"}
        _chk(any((r.tool_call_id, r.tool_name) not in tools for r in self.retrieval), "检索证据必须绑定实际上下文中的工具结果")
        return self

class ExternalJudgeCheckpointInputs(EvaluationContract):
    user_request: ExternalJudgeUserRequest
class ExternalJudgeCheckpointOutputs(EvaluationContract):
    answer: AnswerEvidence
    context: ExternalJudgeContext
class ExternalJudgeReferenceOutputs(EvaluationContract):
    reference: GenerationReference
    applicability: list[ExternalJudgeApplicability] = Field(min_length=2, max_length=2)
    @model_validator(mode="after")
    def validate_applicability(self) -> Self:
        _require_external_metrics([r.metric for r in self.applicability], "外部裁判适用性")
        return self
class ExternalJudgeMetadata(EvaluationContract):
    dataset: DatasetIdentity
    checkpoint: EvidenceLink
    execution_sha256: Sha256
class ExternalJudgeCheckpointUpload(EvaluationContract):
    schema_version: ExternalJudgeCheckpointSchemaVersion
    metadata: ExternalJudgeMetadata
    inputs: ExternalJudgeCheckpointInputs
    outputs: ExternalJudgeCheckpointOutputs
    reference_outputs: ExternalJudgeReferenceOutputs
    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        _chk(self.inputs.user_request.checkpoint != self.metadata.checkpoint, "用户请求身份必须与元数据检查点一致")
        return self

class ExternalJudgeFeedback(EvaluationContract):
    metric: ExternalJudgeMetric
    status: ExternalJudgeStatus
    score: ProbabilityScore | None = None
    applicability_reason: NonEmptyText | None = None
    failure_evidence: NonEmptyText | None = None
    @model_validator(mode="after")
    def validate_status(self) -> Self:
        _require_status_shape(self.status, self.score, self.applicability_reason, self.failure_evidence, noun="反馈", err_noun="失败依据", pending_label="待评分")
        return self

class ExternalJudgeFeedbackSet(EvaluationContract):
    schema_version: ExternalJudgeFeedbackSchemaVersion
    checkpoint: EvidenceLink
    execution_sha256: Sha256
    feedback: list[ExternalJudgeFeedback] = Field(min_length=2, max_length=2)
    @model_validator(mode="after")
    def validate_feedback(self) -> Self:
        _require_external_metrics([r.metric for r in self.feedback], "外部裁判反馈")
        return self

class ReportedModelVersion(EvaluationContract):
    kind: Literal["reported"]
    version: NonEmptyText
class UnreportedModelVersion(EvaluationContract):
    kind: Literal["unreported"]
ExternalJudgeModelVersion: TypeAlias = Annotated[ReportedModelVersion | UnreportedModelVersion, Field(discriminator="kind")]

class ExternalJudgeModelIdentity(EvaluationContract):
    provider: NonEmptyText
    evaluator: NonEmptyText
    model_alias: NonEmptyText
    model_version: ExternalJudgeModelVersion
    config_sha256: Sha256
class ExternalJudgeDefinitionIdentity(EvaluationContract):
    question_id: NonEmptyText
    question_sha256: Sha256
    rubric_id: NonEmptyText | None = None
    rubric_sha256: Sha256
class ExternalJudgeExperimentIdentity(EvaluationContract):
    experiment_id: NonEmptyText
    experiment_name: NonEmptyText | None = None
class ExternalJudgeFeedbackSource(EvaluationContract):
    kind: Literal["api", "model", "evaluator", "annotation"]
    identity: NonEmptyText | None = None
class ExternalJudgeSource(EvaluationContract):
    experiment: ExternalJudgeExperimentIdentity
    run_id: NonEmptyText
    example_id: NonEmptyText
    feedback_source: ExternalJudgeFeedbackSource
class ExternalJudgeOutboundProjection(EvaluationContract):
    row_id: NonEmptyText
    projection_sha256: Sha256
class ExternalJudgeCloudFeedbackIdentity(EvaluationContract):
    experiment_id: NonEmptyText
    run_id: NonEmptyText
    feedback_id: NonEmptyText

class _ExternalJudgeAttemptBase(EvaluationContract):
    attempt_id: NonEmptyText
    checkpoint: EvidenceLink
    execution_sha256: Sha256
    model: ExternalJudgeModelIdentity
    definition: ExternalJudgeDefinitionIdentity
    outbound: ExternalJudgeOutboundProjection
    feedback: ExternalJudgeFeedback

class ExternalJudgeScoringAttempt(_ExternalJudgeAttemptBase):
    schema_version: ExternalJudgeFeedbackSchemaVersion
    source: ExternalJudgeSource
    cloud_feedback: ExternalJudgeCloudFeedbackIdentity | None = None
    @model_validator(mode="after")
    def validate_attempt(self) -> Self:
        cloud = self.cloud_feedback
        _require_cloud_binding(self.feedback.status, cloud is not None)
        _chk(cloud is not None and (cloud.experiment_id != self.source.experiment.experiment_id or cloud.run_id != self.source.run_id), "云端反馈身份必须与评分来源一致")
        return self

class ExternalJudgeScoreSource(EvaluationContract):
    kind: ExternalJudgeScoreSourceKind
    author_user_id: NonEmptyText | None = None
class ExternalJudgeCloudScoreIdentity(EvaluationContract):
    score_id: NonEmptyText
    trace_id: NonEmptyText
    name: NonEmptyText
    timestamp: NonEmptyText
    source: ExternalJudgeScoreSourceKind
    config_id: NonEmptyText | None = None
class ExternalJudgeLangfuseSource(EvaluationContract):
    experiment: ExternalJudgeExperimentIdentity
    trace_id: NonEmptyText
    example_id: NonEmptyText
    feedback_source: ExternalJudgeScoreSource

class ExternalJudgeLangfuseScoringAttempt(_ExternalJudgeAttemptBase):
    schema_version: ExternalJudgeFeedbackLangfuseSchemaVersion
    source: ExternalJudgeLangfuseSource
    cloud_score: ExternalJudgeCloudScoreIdentity | None = None
    @model_validator(mode="after")
    def validate_attempt(self) -> Self:
        cloud = self.cloud_score
        _require_cloud_binding(self.feedback.status, cloud is not None)
        _chk(cloud is not None and cloud.trace_id != self.source.trace_id, "云端 Score 身份必须与评分来源一致")
        return self
