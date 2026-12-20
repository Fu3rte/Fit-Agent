import argparse
import json
import math
import os
import time
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from dotenv import load_dotenv
from langfuse import Langfuse
from pydantic import Field, TypeAdapter, ValidationError, model_validator

from evaluation.contracts import (
    EXTERNAL_JUDGE_FEEDBACK_LANGFUSE_SCHEMA_VERSION,
    EXTERNAL_JUDGE_FEEDBACK_SCHEMA_VERSION,
    EXTERNAL_JUDGE_METRICS,
    DatasetIdentity,
    EvaluationContract,
    EvidenceLink,
    ExternalJudgeCloudScoreIdentity,
    ExternalJudgeDefinitionIdentity,
    ExternalJudgeExperimentIdentity,
    ExternalJudgeFeedback,
    ExternalJudgeFeedbackSet,
    ExternalJudgeLangfuseScoringAttempt,
    ExternalJudgeLangfuseSource,
    ExternalJudgeMetric,
    ExternalJudgeModelIdentity,
    ExternalJudgeOutboundProjection,
    ExternalJudgeScoreSource,
    NonEmptyText,
    ProbabilityScore,
    Sha256,
    UnreportedModelVersion,
)
from evaluation.dataset import load_for_evaluation
from evaluation.generation_upload import (
    BACKEND,
    EXPECTED_VARIABLE_MAPPING,
    EXTERNAL_DATASET_RECEIPT_NAME,
    EXTERNAL_DATASET_RECEIPT_SCHEMA,
    EXTERNAL_EXPERIMENT_PENDING_NAME,
    EXTERNAL_EXPERIMENT_RECEIPT_NAME,
    EXTERNAL_EXPERIMENT_RECEIPT_SCHEMA,
    EXTERNAL_OBSERVATION_SCOPE,
    EXTERNAL_PAYLOAD_NAME,
    EXTERNAL_PAYLOAD_SCHEMA,
    EXTERNAL_RULE_SAMPLING,
    FORBIDDEN_KEYS,
    ExternalApplicabilityEntry,
    ExternalRunEvidence,
    UploadBlocked,
    _collect_external_runs,
    _coverage_ledger,
    _experiment_metadata,
    _external_applicability_sha256,
    _external_receipt_identity,
    _local_path_residue,
    _paginate,
    _read_json,
    _require,
    _root_runs,
    _sanitize_outbound,
    _verify_experiment_project,
    _verify_remote_dataset,
    _walk_keys,
    _walk_strings,
    _web_judge_configuration,
    _write_json,
    build_external_payload,
    external_dir,
    external_rule_filters,
    load_external_applicability,
    load_external_run,
    payload_digest,
)
from evaluation.scenario_evidence import canonical_json, sha256_text
from evaluation.scenarios import DEFAULT_VERSION_DIR

FEEDBACK_BINDING_SCHEMA = "fit-agent-external-judge-feedback-binding-langfuse-2"
FEEDBACK_COLLECTION_SCHEMA = "fit-agent-external-judge-feedback-collection-langfuse-2"
FEEDBACK_INDEX_SCHEMA = "fit-agent-external-judge-feedback-index-langfuse-2"
FEEDBACK_DIR = "decision-feedback"
FEEDBACK_BINDING_NAME = "feedback-binding.json"
FEEDBACK_INDEX_NAME = "index.json"
FEEDBACK_BATCH_DIR = "batches"
FEEDBACK_BATCH_SIZE = 100
FEEDBACK_READ_TIMEOUT_SECONDS = 30.0
FEEDBACK_POLL_INTERVAL_SECONDS = 1.5
SOURCE_ASSURANCE = "declared_binding"
CONTEXT_STATE_PATH = "output.context.items"
WEB_JUDGE_ENVIRONMENT = "langfuse-llm-as-a-judge"
CREDENTIAL_MARKERS = ("Bearer ", "Authorization:", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
SECRET_KEYS = {"api_key", "apikey", "authorization", "cookies", "headers", "password", "secret", "token"}
BLOCKING_CODES = {
    "invalid_score", "source_gap", "feedback_conflict", "feedback_content_drift",
    "feedback_history_conflict", "malformed_cloud_feedback", "missing_cloud_trace", "experiment_absent",
}
_SEMANTIC_FIELDS = ("name", "dataType", "value", "comment", "source", "configId", "metadata", "authorUserId", "queueId", "environment", "subject")

def feedback_dir(run_dir: Path) -> Path:
    return external_dir(run_dir) / FEEDBACK_DIR

def feedback_binding_path(run_dir: Path) -> Path:
    return feedback_dir(run_dir) / FEEDBACK_BINDING_NAME

def feedback_index_path(run_dir: Path) -> Path:
    return feedback_dir(run_dir) / FEEDBACK_INDEX_NAME

def feedback_batch_path(run_dir: Path, batch_id: str) -> Path:
    return feedback_dir(run_dir) / FEEDBACK_BATCH_DIR / f"{batch_id}.json"

def question_digest(question_id: str, question: str) -> str:
    return sha256_text(canonical_json({"question_id": question_id, "question": question}))

def rubric_digest(rubric_id: str | None, rubric: str) -> str:
    return sha256_text(canonical_json({"rubric_id": rubric_id, "rubric": rubric}))

def _assert_no_secret(value: Any, label: str) -> None:
    secrets = [s for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY") if (s := os.environ.get(name))]
    for key in _walk_keys(value):
        _require(not (isinstance(key, str) and key.lower() in SECRET_KEYS), f"{label} 包含认证字段: {key}")
    for text in _walk_strings(value):
        _require((residue := _local_path_residue(text)) is None, f"{label} 包含本地路径: {residue}")
        for secret in secrets:
            _require(secret not in text, f"{label} 包含 Langfuse 凭据")
        for marker in CREDENTIAL_MARKERS:
            _require(marker not in text, f"{label} 包含凭据标记: {marker}")

def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return [_json_safe(v) for v in value] if isinstance(value, (list, tuple)) else (value.isoformat() if hasattr(value, "isoformat") else value)

def _raw_feedback(value: Any) -> dict[str, Any]:
    raw = value.model_dump(mode="json") if hasattr(value, "model_dump") else (deepcopy(value) if isinstance(value, dict) else None)
    _require(isinstance(raw, dict), "云端反馈必须为对象")
    sanitized = _sanitize_outbound(_json_safe(raw))
    _assert_no_secret(sanitized, "云端反馈证据")
    return sanitized

def _score_identity(raw: dict[str, Any]) -> tuple[str, str, str]:
    score_id, name, subject = raw.get("id"), raw.get("name"), raw.get("subject")
    _require(isinstance(score_id, str) and bool(score_id.strip()), "云端反馈缺少 score id")
    _require(isinstance(name, str) and bool(name.strip()), "云端反馈缺少 score name")
    _require(isinstance(subject, dict), "云端反馈缺少 subject")
    kind = subject.get("kind")
    _require(kind in ("trace", "observation"), f"云端反馈的 subject 不属于 trace/observation: {kind}")
    trace_id = subject.get("id" if kind == "trace" else "traceId")
    _require(isinstance(trace_id, str) and bool(trace_id.strip()), "云端反馈的 subject 缺少所属 trace")
    return score_id, trace_id, name

def _semantic_feedback(raw: dict[str, Any]) -> dict[str, Any]:
    return {f: raw.get(f) for f in _SEMANTIC_FIELDS}

def _semantic_sha256(raw: dict[str, Any]) -> str:
    return sha256_text(canonical_json(_semantic_feedback(raw)))

class FeedbackStatePath(EvaluationContract):
    source: Literal["input", "output", "expected_output"]
    path: NonEmptyText

class FeedbackStateMapping(EvaluationContract):
    user_request: FeedbackStatePath
    answer: FeedbackStatePath
    context: FeedbackStatePath
    reference: FeedbackStatePath

    @model_validator(mode="after")
    def validate_mapping(self) -> "FeedbackStateMapping":
        if self.model_dump(mode="json") != EXPECTED_VARIABLE_MAPPING:
            raise ValueError("四变量映射必须为 input.user_request、output.answer、output.context.items、expected_output.reference")
        return self

def _binding_evaluator_names(config: dict[str, Any]) -> dict[str, str]:
    return {entry["metric"]: entry["evaluator_name"] for entry in config["evaluators"]}

def _vchk(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)

class FeedbackEvaluatorBinding(EvaluationContract):
    provider: NonEmptyText
    evaluator: NonEmptyText
    evaluator_id: NonEmptyText
    model_alias: NonEmptyText
    config: dict[str, Any]
    config_sha256: Sha256

    @model_validator(mode="after")
    def validate_config(self) -> "FeedbackEvaluatorBinding":
        expected = sha256_text(canonical_json(self.config))
        _vchk(self.config_sha256 == expected, f"config_sha256 应为 {expected}")
        _vchk(not (forbidden := sorted(set(_walk_keys(self.config)) & FORBIDDEN_KEYS)), "Evaluator 配置快照包含禁止字段: " + ", ".join(forbidden))
        for text in _walk_strings(self.config):
            _vchk(_local_path_residue(text) is None, "Evaluator 配置快照包含本地路径")
            _vchk(not any(m in text for m in CREDENTIAL_MARKERS), "Evaluator 配置快照包含凭据标记")
        scope = self.config.get("scope")
        _vchk(isinstance(scope, dict), "Evaluator 配置缺少 rule 作用域")
        dataset_id, dataset_name = scope.get("dataset_id"), scope.get("dataset_name")
        _vchk(isinstance(dataset_id, str) and bool(dataset_id.strip()) and isinstance(dataset_name, str) and bool(dataset_name.strip()), "Evaluator 配置的 rule 作用域缺少数据集身份")
        _vchk(scope.get("observation_scope") == EXTERNAL_OBSERVATION_SCOPE, f"Evaluator 配置的 rule 必须限定 {EXTERNAL_OBSERVATION_SCOPE}")
        _vchk(scope.get("sampling") == EXTERNAL_RULE_SAMPLING, "Evaluator 配置的 rule 采样率必须为全量 1.0")
        _vchk(self.config.get("variable_mapping") == EXPECTED_VARIABLE_MAPPING, "Evaluator 配置的变量映射与冻结声明不一致")
        evaluators = self.config.get("evaluators")
        _vchk(isinstance(evaluators, list) and len(evaluators) == 2, "Evaluator 配置必须为两个指标各声明一个 evaluator")
        names, metrics = [], []
        for entry in evaluators:
            _vchk(isinstance(entry, dict), "Evaluator 配置的 evaluator 声明必须为对象")
            metric = entry.get("metric")
            _vchk(metric in EXTERNAL_JUDGE_METRICS, "Evaluator 配置包含未知外部裁判指标")
            metrics.append(metric)
            ev_name = entry.get("evaluator_name")
            _vchk(isinstance(ev_name, str) and bool(ev_name.strip()), "Evaluator 配置缺少 evaluator 名称")
            _vchk(entry.get("score_name") == metric, f"Evaluator 配置的 score 名称必须等于指标名: {metric}")
            _vchk(entry.get("score_type") == "NUMERIC", "Evaluator 配置的 score 类型必须为 NUMERIC")
            _vchk(entry.get("value_range") == [0.0, 1.0], "Evaluator 配置的 score 范围必须为 0..1")
            _vchk(entry.get("sampling") == EXTERNAL_RULE_SAMPLING, "Evaluator 配置的采样率必须为全量 1.0")
            for field in ("system_prompt", "user_prompt"):
                _vchk(isinstance(entry.get(field), str) and bool(entry[field].strip()), f"Evaluator 配置缺少 {field}")
            _vchk(entry.get("rule_filters") == external_rule_filters(metric, dataset_id), "Evaluator 配置的规则过滤必须限定检查点数据集、root observation 与字符串适用性标志")
            names.append(ev_name)
        _vchk(len(set(names)) == len(names), "Evaluator 配置的 evaluator 名称不能重复")
        _vchk(sorted(metrics) == sorted(EXTERNAL_JUDGE_METRICS), "Evaluator 配置必须逐项且仅包含两个指标")
        return self

class FeedbackMetricBinding(EvaluationContract):
    metric: ExternalJudgeMetric
    feedback_key: NonEmptyText
    question_id: NonEmptyText
    question: NonEmptyText
    question_sha256: Sha256
    rubric_id: NonEmptyText | None = None
    rubric: NonEmptyText
    rubric_sha256: Sha256

    @model_validator(mode="after")
    def validate_definition(self) -> "FeedbackMetricBinding":
        if self.question_sha256 != (eq := question_digest(self.question_id, self.question)):
            raise ValueError(f"question_sha256 应为 {eq}")
        if self.rubric_sha256 != (er := rubric_digest(self.rubric_id, self.rubric)):
            raise ValueError(f"rubric_sha256 应为 {er}")
        return self

class FeedbackExperimentTarget(EvaluationContract):
    experiment_id: NonEmptyText
    experiment_name: NonEmptyText
    dataset_id: NonEmptyText
    dataset_name: NonEmptyText
    payload_sha256: Sha256
    rows_sha256: Sha256
    projections_sha256: Sha256

class FeedbackBinding(EvaluationContract):
    schema_version: Literal["fit-agent-external-judge-feedback-binding-langfuse-2"]
    run_id: NonEmptyText
    source_sha256: Sha256
    applicability_sha256: Sha256
    experiment: FeedbackExperimentTarget | None = None
    evaluator: FeedbackEvaluatorBinding
    state_mapping: FeedbackStateMapping
    metrics: list[FeedbackMetricBinding] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def validate_metrics(self) -> "FeedbackBinding":
        if sorted(r.metric for r in self.metrics) != sorted(EXTERNAL_JUDGE_METRICS):
            raise ValueError("反馈绑定必须逐项且仅包含两个外部裁判指标")
        if len({r.feedback_key for r in self.metrics}) != len(self.metrics):
            raise ValueError("反馈绑定的 feedback key 不能重复")
        if self.state_mapping.context.source != "output" or self.state_mapping.context.path != "context.items":
            raise ValueError("context 必须映射 output.context.items")
        return self

class FeedbackRawEvidence(EvaluationContract):
    evidence_id: NonEmptyText
    score_id: NonEmptyText
    trace_id: NonEmptyText
    score_name: NonEmptyText
    raw: dict[str, Any]
    raw_sha256: Sha256

    @model_validator(mode="after")
    def validate_evidence(self) -> "FeedbackRawEvidence":
        if _score_identity(self.raw) != (self.score_id, self.trace_id, self.score_name):
            raise ValueError("原始证据身份与封装字段不一致")
        if self.raw_sha256 != sha256_text(canonical_json(self.raw)):
            raise ValueError("原始证据摘要与内容不一致")
        if self.evidence_id != f"{self.score_id}@{self.raw_sha256[:12]}":
            raise ValueError("原始证据 ID 必须由 score ID 与摘要导出")
        return self

class FeedbackExclusion(EvaluationContract):
    evidence_id: NonEmptyText
    score_id: NonEmptyText
    metric: ExternalJudgeMetric | None = None
    reason: Literal["unmapped_key", "source_not_decision_model", "invalid_score", "not_applicable_metric", "malformed_cloud_feedback"]
    detail: NonEmptyText

class FeedbackDiagnostic(EvaluationContract):
    code: Literal[
        "awaiting_feedback", "cloud_failure", "checkpoint_missing_upload", "invalid_score",
        "source_gap", "feedback_conflict", "feedback_content_drift", "feedback_history_conflict",
        "malformed_cloud_feedback", "unexpected_not_applicable_feedback", "missing_cloud_trace", "experiment_absent",
    ]
    metric: ExternalJudgeMetric | None = None
    detail: NonEmptyText

class FeedbackCoverage(EvaluationContract):
    expected: int = Field(ge=0)
    uploadable: int = Field(ge=0)
    missing: int = Field(ge=0)
    not_applicable: int = Field(ge=0)
    pending_review: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_total(self) -> "FeedbackCoverage":
        if self.uploadable + self.missing + self.not_applicable + self.pending_review != self.expected:
            raise ValueError("覆盖账本分类之和必须等于预期检查点数")
        return self

def _record_evidence_sha256(evidence: Sequence[FeedbackRawEvidence], feedback_set: ExternalJudgeFeedbackSet, attempts: Sequence[ExternalJudgeLangfuseScoringAttempt]) -> str:
    return sha256_text(canonical_json({
        "evidence": [i.model_dump(mode="json") for i in sorted(evidence, key=lambda r: r.evidence_id)],
        "feedback_set": feedback_set.model_dump(mode="json"),
        "attempts": [i.model_dump(mode="json") for i in sorted(attempts, key=lambda r: r.attempt_id)],
    }))

class CheckpointFeedbackRecord(EvaluationContract):
    checkpoint: EvidenceLink
    execution_sha256: Sha256
    row_id: NonEmptyText | None = None
    example_id: NonEmptyText | None = None
    cloud_trace_id: NonEmptyText | None = None
    projection_sha256: Sha256 | None = None
    feedback_set: ExternalJudgeFeedbackSet
    attempts: list[ExternalJudgeLangfuseScoringAttempt] = Field(default_factory=list)
    evidence: list[FeedbackRawEvidence] = Field(default_factory=list)
    exclusions: list[FeedbackExclusion] = Field(default_factory=list)
    diagnostics: list[FeedbackDiagnostic] = Field(default_factory=list)
    evidence_sha256: Sha256
    status: Literal["complete", "pending", "blocked", "not_applicable"]

    @model_validator(mode="after")
    def validate_record(self) -> "CheckpointFeedbackRecord":
        _vchk(self.feedback_set.checkpoint == self.checkpoint, "反馈集合的检查点身份不一致")
        _vchk(self.feedback_set.execution_sha256 == self.execution_sha256, "反馈集合的执行摘要不一致")
        _vchk(len({a.attempt_id for a in self.attempts}) == len(self.attempts), "评分尝试 ID 不能重复")
        _vchk(len({i.evidence_id for i in self.evidence}) == len(self.evidence), "原始证据 ID 不能重复")
        _vchk(len({(i.evidence_id, i.reason) for i in self.exclusions}) == len(self.exclusions), "排除记录不能重复")
        for attempt in self.attempts:
            _vchk(attempt.checkpoint == self.checkpoint and attempt.execution_sha256 == self.execution_sha256, "评分尝试身份与检查点不一致")
            if self.row_id is not None:
                _vchk(attempt.outbound.row_id == self.row_id and attempt.source.example_id == self.example_id, "评分尝试的出站投影身份不一致")
                _vchk(self.projection_sha256 is None or attempt.outbound.projection_sha256 == self.projection_sha256, "评分尝试的投影摘要不一致")
            _vchk(self.cloud_trace_id is None or (attempt.source.trace_id == self.cloud_trace_id and attempt.cloud_score is not None and attempt.cloud_score.trace_id == self.cloud_trace_id), "评分尝试的云端运行身份不一致")
        for row in self.feedback_set.feedback:
            matching = [a for a in self.attempts if a.feedback.metric == row.metric]
            if row.status == "succeeded":
                _vchk(len(matching) == 1, "终态反馈必须绑定唯一评分尝试")
                fb = matching[0].feedback
                _vchk((fb.status, fb.score, fb.failure_evidence) == (row.status, row.score, row.failure_evidence), "终态反馈与评分尝试内容不一致")
            elif row.status == "failed":
                _vchk(not matching, "失败反馈不得绑定评分尝试")
            elif row.status == "not_applicable":
                _vchk(not matching, "不适用指标不得绑定评分尝试")
        blocking = [d for d in self.diagnostics if d.code in BLOCKING_CODES]
        pending = [r for r in self.feedback_set.feedback if r.status == "pending"]
        if self.status == "not_applicable":
            _vchk(all(r.status == "not_applicable" for r in self.feedback_set.feedback), "不适用检查点必须两项指标均不适用")
            _vchk(not self.attempts, "不适用检查点不得携带评分尝试")
        elif self.status == "blocked":
            _vchk(bool(blocking), "阻断状态必须记录阻断诊断")
        elif self.status == "pending":
            _vchk(not blocking, "待回收状态不得携带阻断诊断")
            _vchk(bool(pending), "待回收状态必须存在待评分指标")
        else:
            _vchk(not blocking, "完成状态不得携带阻断诊断")
            _vchk(not pending, "完成状态不得存在待评分指标")
        _vchk(self.evidence_sha256 == _record_evidence_sha256(self.evidence, self.feedback_set, self.attempts), "回收证据摘要与原始证据/归一化结果不一致")
        return self

class FeedbackSourceSummary(EvaluationContract):
    run_id: NonEmptyText
    dataset: DatasetIdentity
    source_sha256: Sha256
    payload_sha256: Sha256 | None = None
    rows_sha256: Sha256 | None = None
    projections_sha256: Sha256 | None = None
    coverage: FeedbackCoverage
    row_count: int = Field(ge=0)
    example_count: int = Field(ge=0)

class FeedbackExperimentSummary(EvaluationContract):
    experiment_id: NonEmptyText
    experiment_name: NonEmptyText
    dataset_id: NonEmptyText
    dataset_name: NonEmptyText
    submitted_at: NonEmptyText | None = None

def _batch_content_sha256(document: dict[str, Any]) -> str:
    return sha256_text(canonical_json({k: v for k, v in document.items() if k not in ("content_sha256", "read_at")}))

class FeedbackCollectionBatch(EvaluationContract):
    schema_version: Literal["fit-agent-external-judge-feedback-collection-langfuse-2"]
    content_sha256: Sha256
    run_id: NonEmptyText
    read_at: NonEmptyText
    source_assurance: Literal["declared_binding"]
    source: FeedbackSourceSummary
    binding_sha256: Sha256
    binding: FeedbackBinding
    experiment: FeedbackExperimentSummary | None = None
    checkpoints: list[CheckpointFeedbackRecord] = Field(min_length=1)
    status: Literal["complete", "pending", "blocked"]
    blocking: list[NonEmptyText] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_batch(self) -> "FeedbackCollectionBatch":
        _vchk(self.run_id == self.source.run_id and self.run_id == self.binding.run_id, "回收批次的运行身份不一致")
        _vchk(self.binding_sha256 == sha256_text(canonical_json(self.binding.model_dump(mode="json"))), "回收批次的绑定摘要不一致")
        _vchk(len({_checkpoint_key(i.checkpoint) for i in self.checkpoints}) == len(self.checkpoints), "回收批次的检查点身份不能重复")
        _vchk(len(self.checkpoints) == self.source.coverage.expected, "回收批次的检查点数与覆盖账本不一致")
        _vchk(self.source.row_count == sum(1 for i in self.checkpoints if i.row_id is not None), "回收批次的上传行数与投影行数不一致")
        _vchk(self.source.example_count == self.source.row_count, "回收批次的 Example 数与上传行数不一致")
        if self.experiment is None:
            _vchk(not (self.source.payload_sha256 is not None and self.source.row_count), "无实验回执的批次不得包含上传行")
            _vchk(self.binding.experiment is None, "无实验回执的批次不得声明实验绑定")
            _vchk(not any(i.attempts for i in self.checkpoints), "无实验回执的批次不得携带评分尝试")
        else:
            _vchk(self.binding.experiment is not None, "存在实验回执的批次必须绑定实验身份")
            t, e = self.binding.experiment, self.experiment
            _vchk((t.experiment_id, t.experiment_name, t.dataset_id, t.dataset_name) == (e.experiment_id, e.experiment_name, e.dataset_id, e.dataset_name), "批次实验身份与绑定不一致")
            for f in ("payload_sha256", "rows_sha256", "projections_sha256"):
                _vchk(getattr(self.source, f) == getattr(t, f), f"批次源摘要与绑定不一致: {f}")
            _vchk(not any(a.source.experiment.experiment_id != e.experiment_id or a.cloud_score is None for i in self.checkpoints for a in i.attempts), "评分尝试的实验身份与批次不一致")
        blocked, pending = any(i.status == "blocked" for i in self.checkpoints), any(i.status == "pending" for i in self.checkpoints)
        _vchk(self.status != "blocked" or (blocked and bool(self.blocking)), "阻断批次必须包含阻断检查点与依据")
        _vchk(self.status != "pending" or (not blocked and pending and not self.blocking), "待回收批次不得包含阻断依据")
        _vchk(self.status != "complete" or (not blocked and not pending and not self.blocking), "完成批次不得包含阻断或待回收检查点")
        _vchk(self.content_sha256 == _batch_content_sha256(self.model_dump(mode="json")), "回收批次内容摘要与正文不一致")
        return self

class FeedbackBatchReference(EvaluationContract):
    batch_id: NonEmptyText
    content_sha256: Sha256
    path: NonEmptyText
    read_at: NonEmptyText
    status: Literal["complete", "pending", "blocked"]

class FeedbackCollectionIndex(EvaluationContract):
    schema_version: Literal["fit-agent-external-judge-feedback-index-langfuse-2"]
    run_id: NonEmptyText
    source_sha256: Sha256
    payload_sha256: Sha256 | None = None
    applicability_sha256: Sha256
    binding_sha256: Sha256
    experiment_id: NonEmptyText | None = None
    latest: NonEmptyText
    batches: list[FeedbackBatchReference] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_index(self) -> "FeedbackCollectionIndex":
        ids = [i.batch_id for i in self.batches]
        if len(set(ids)) != len(ids):
            raise ValueError("回收索引的批次 ID 不能重复")
        if len({i.path for i in self.batches}) != len(self.batches):
            raise ValueError("回收索引的批次路径不能重复")
        if self.latest not in ids:
            raise ValueError("回收索引的最新批次不在批次列表中")
        return self

@dataclass(frozen=True)
class FeedbackContext:
    evidence: ExternalRunEvidence
    applicability: dict[tuple[str, str, str], ExternalApplicabilityEntry]
    ledger: dict[str, Any]
    payload: dict[str, Any] | None
    dataset_receipt: dict[str, Any] | None
    experiment_receipt: dict[str, Any] | None
    binding: FeedbackBinding
    binding_sha256: str
    source: FeedbackSourceSummary
    experiment: FeedbackExperimentSummary | None
    rows: dict[str, dict[str, Any]]
    rows_by_key: dict[tuple[str, str, str], dict[str, Any]]

@dataclass(frozen=True)
class FeedbackHistoryEntry:
    semantic_sha256: str
    status: str
    score: float | None

@dataclass(frozen=True)
class FeedbackHistory:
    terminal: dict[tuple[tuple[str, str, str], str], dict[str, list[FeedbackHistoryEntry]]]

@dataclass(frozen=True)
class LoadedCollection:
    index: FeedbackCollectionIndex
    batches: dict[str, FeedbackCollectionBatch]

@dataclass(frozen=True)
class VerifiedCollection:
    context: FeedbackContext
    collection: LoadedCollection | None
    latest: FeedbackCollectionBatch | None

def _checkpoint_key(link: EvidenceLink) -> tuple[str, str, str]:
    return (link.scenario_id, link.event_id, link.checkpoint_id)

def _row_key(row: dict[str, Any]) -> tuple[str, str, str]:
    cp = row["upload"]["metadata"]["checkpoint"]
    return (cp["scenario_id"], cp["event_id"], cp["checkpoint_id"])

def _batch_id(content_sha256: str) -> str:
    return f"batch-{content_sha256[:16]}"

def _metric_binding(context: FeedbackContext) -> dict[str, FeedbackMetricBinding]:
    return {row.metric: row for row in context.binding.metrics}

def _evidence_row(raw: dict[str, Any]) -> FeedbackRawEvidence:
    score_id, trace_id, name = _score_identity(raw)
    raw_sha = sha256_text(canonical_json(raw))
    return FeedbackRawEvidence(evidence_id=f"{score_id}@{raw_sha[:12]}", score_id=score_id, trace_id=trace_id, score_name=name, raw=raw, raw_sha256=raw_sha)

def _author_identity(raw: dict[str, Any]) -> str | None:
    author = raw.get("authorUserId")
    return author if isinstance(author, str) and author.strip() else None

def _read_dataset_receipt(run_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    path = external_dir(run_dir) / EXTERNAL_DATASET_RECEIPT_NAME
    _require(path.is_file(), "缺少检查点数据集回执，禁止回收")
    receipt = _read_json(path)
    _external_receipt_identity(receipt, payload, schema=EXTERNAL_DATASET_RECEIPT_SCHEMA)
    for k, msg in (("projections_sha256", "数据集回执的投影摘要与 payload 不一致"), ("dataset", "数据集回执的数据身份与 payload 不一致")):
        _require(receipt.get(k) == payload[k], msg)
    _require(receipt.get("item_ids") == [r["row_id"] for r in payload["rows"]], "数据集回执的样例身份与 payload 不一致")
    _require(receipt.get("example_count") == len(payload["rows"]), "数据集回执的样例数与 payload 不一致")
    _require(isinstance(receipt.get("dataset_id"), str) and bool(receipt["dataset_id"]), "数据集回执缺少 dataset_id")
    _require(receipt.get("web_judge") == _web_judge_configuration(payload, receipt["dataset_id"]), "数据集回执的网页裁判配置与当前投影不一致")
    return receipt

def _verify_receipt_projections(payload: dict[str, Any], receipt: dict[str, Any]) -> None:
    projections = receipt.get("projections")
    expected = {r["row_id"]: {"checkpoint": r["upload"]["metadata"]["checkpoint"], "execution_sha256": r["upload"]["metadata"]["execution_sha256"], "projection_sha256": r["projection_sha256"]} for r in payload["rows"]}
    _require(isinstance(projections, dict) and set(projections) == set(expected), "实验回执的逐行投影身份与 payload 不一致")
    for rid, doc in expected.items():
        _require(projections[rid] == doc, f"实验回执的逐行投影内容不一致: {rid}")

def _read_experiment_receipt(run_dir: Path, payload: dict[str, Any], dataset_receipt: dict[str, Any]) -> dict[str, Any]:
    receipt_path = external_dir(run_dir) / EXTERNAL_EXPERIMENT_RECEIPT_NAME
    pending_path = external_dir(run_dir) / EXTERNAL_EXPERIMENT_PENDING_NAME
    if pending_path.is_file():
        _require(not receipt_path.is_file(), "实验回执与提交 pending 标记并存，拒绝回收")
        raise UploadBlocked("实验提交未完成（存在 pending 标记），禁止回收或补提交")
    _require(receipt_path.is_file(), "缺少已提交实验回执，禁止回收或补提交")
    receipt = _read_json(receipt_path)
    _external_receipt_identity(receipt, payload, schema=EXTERNAL_EXPERIMENT_RECEIPT_SCHEMA)
    for k, msg in (
        ("projections_sha256", "实验回执的投影摘要与 payload 不一致"), ("dataset", "实验回执的数据身份与 payload 不一致"),
        ("coverage", "实验回执的覆盖账本与 payload 不一致"), ("dataset_name", "实验回执的数据集名称与 payload 不一致"),
        ("experiment_name", "实验回执的实验名称与 payload 不一致"),
    ):
        _require(receipt.get(k) == payload[k], msg)
    row_ids = [r["row_id"] for r in payload["rows"]]
    _require(receipt.get("item_ids") == row_ids, "实验回执的样例身份与 payload 不一致")
    _require(receipt.get("dataset_id") == dataset_receipt["dataset_id"], "实验回执的数据集 ID 与数据集回执不一致")
    _require(receipt.get("web_judge") == _web_judge_configuration(payload, dataset_receipt["dataset_id"]), "实验回执的网页裁判配置与当前投影不一致")
    _require(receipt.get("external_scoring_status") == "pending_collection", "实验回执的回收状态已被改写，拒绝继续")
    _require(isinstance(receipt.get("experiment_id"), str) and bool(receipt["experiment_id"]), "实验回执缺少 experiment_id")
    _verify_receipt_projections(payload, receipt)
    runs = receipt.get("runs")
    _require(isinstance(runs, dict) and set(runs) == set(row_ids), "实验回执的运行映射与 payload 行不一致")
    for rid in row_ids:
        _require(isinstance(runs[rid], str) and bool(runs[rid]), f"实验回执缺少云端 trace: {rid}")
    return receipt

def _binding_identity(path: Path, evidence: ExternalRunEvidence, applicability_sha256: str, payload: dict[str, Any] | None, dataset_receipt: dict[str, Any] | None, experiment_receipt: dict[str, Any] | None) -> FeedbackBinding:
    _require(path.is_file(), f"缺少显式反馈绑定文件: {path}")
    try:
        binding = FeedbackBinding.model_validate(_read_json(path))
    except ValidationError as error:
        d = error.errors()[0]
        raise UploadBlocked(f"反馈绑定无法解析: {d['loc']}: {d['msg']}") from error
    _assert_no_secret(binding.model_dump(mode="json"), "反馈绑定")
    _require(binding.run_id == evidence.run_id, "反馈绑定 run_id 与源运行不一致")
    _require(binding.source_sha256 == evidence.source_sha256, "反馈绑定 source_sha256 与源证据不一致")
    _require(binding.applicability_sha256 == applicability_sha256, f"反馈绑定 applicability_sha256 与已批准适用性不一致，应为 {applicability_sha256}")
    if payload is None:
        _require(binding.experiment is None, "无上传行的反馈绑定不得声明实验身份")
        return binding
    _require(binding.experiment is not None, "有上传行的反馈绑定必须声明实验身份")
    _require(dataset_receipt is not None, "缺少数据集回执")
    _require(experiment_receipt is not None, "缺少实验回执")
    target = binding.experiment
    _require((target.experiment_id, target.experiment_name) == (experiment_receipt["experiment_id"], experiment_receipt["experiment_name"]), "反馈绑定的实验身份与实验回执不一致")
    _require((target.dataset_id, target.dataset_name) == (dataset_receipt["dataset_id"], payload["dataset_name"]), "反馈绑定的数据集身份与回执不一致")
    scope = binding.evaluator.config["scope"]
    _require(
        (scope.get("dataset_id"), scope.get("dataset_name"), scope.get("observation_scope"), scope.get("sampling"))
        == (dataset_receipt["dataset_id"], payload["dataset_name"], EXTERNAL_OBSERVATION_SCOPE, EXTERNAL_RULE_SAMPLING),
        "反馈绑定的 rule 作用域与检查点数据集回执不一致",
    )
    _require(
        (target.payload_sha256, target.rows_sha256, target.projections_sha256)
        == (payload_digest(payload), payload["rows_sha256"], payload["projections_sha256"]),
        "反馈绑定的投影摘要与 payload 不一致",
    )
    return binding

def load_feedback_context(source: Path, *, dataset_dir: Path = DEFAULT_VERSION_DIR) -> FeedbackContext:
    evidence = load_external_run(Path(source), load_for_evaluation(Path(dataset_dir)))
    applicability = load_external_applicability(evidence)
    ledger = _coverage_ledger(evidence, applicability)
    run_dir = evidence.run_dir
    payload = dataset_receipt = experiment_receipt = None
    ext_dir = external_dir(run_dir)
    if ledger["counts"]["uploadable"]:
        payload_path = ext_dir / EXTERNAL_PAYLOAD_NAME
        _require(payload_path.is_file(), "缺少检查点投影 payload，请先完成任务 3 投影")
        on_disk = _read_json(payload_path)
        _require(isinstance(on_disk, dict) and on_disk.get("schema") == EXTERNAL_PAYLOAD_SCHEMA, "检查点投影 payload 版本不受支持")
        rebuilt, _ = build_external_payload(evidence, applicability)
        _require(on_disk == rebuilt, "本地投影与当前源证据不一致，拒绝基于陈旧产物回收")
        _require(ledger["counts"] == rebuilt["coverage"], "覆盖账本与当前投影不一致")
        payload = rebuilt
        dataset_receipt = _read_dataset_receipt(run_dir, payload)
        experiment_receipt = _read_experiment_receipt(run_dir, payload, dataset_receipt)
    else:
        payload_path = ext_dir / EXTERNAL_PAYLOAD_NAME
        if payload_path.is_file():
            stale = _read_json(payload_path)
            _require(isinstance(stale, dict) and stale.get("schema") == EXTERNAL_PAYLOAD_SCHEMA and not stale.get("rows"), "无上传行的运行存在非空投影，拒绝回收")
        for name, msg in (
            (EXTERNAL_EXPERIMENT_RECEIPT_NAME, "无上传行的运行存在实验回执，拒绝回收"),
            (EXTERNAL_DATASET_RECEIPT_NAME, "无上传行的运行存在数据集回执，拒绝回收"),
            (EXTERNAL_EXPERIMENT_PENDING_NAME, "无上传行的运行存在提交 pending 标记，拒绝回收"),
        ):
            _require(not (ext_dir / name).is_file(), msg)
    app_sha = payload["applicability_sha256"] if payload is not None else _external_applicability_sha256(evidence, applicability)
    binding = _binding_identity(feedback_binding_path(run_dir), evidence, app_sha, payload, dataset_receipt, experiment_receipt)
    binding_sha256 = sha256_text(canonical_json(binding.model_dump(mode="json")))
    rows = {r["row_id"]: r for r in payload["rows"]} if payload is not None else {}
    rows_by_key = {_row_key(r): r for r in rows.values()}
    if payload is not None:
        _require(len(rows_by_key) == len(rows), "payload 中存在重复检查点投影")
        classes = {(e["checkpoint"]["scenario_id"], e["checkpoint"]["event_id"], e["checkpoint"]["checkpoint_id"]): e["classification"] for e in ledger["entries"]}
        for cp in evidence.checkpoints:
            if classes[cp.key] == "uploadable":
                _require(cp.key in rows_by_key, f"可上传检查点缺少投影: {cp.key}")
    source_summary = FeedbackSourceSummary(
        run_id=evidence.run_id, dataset=evidence.dataset_identity, source_sha256=evidence.source_sha256,
        payload_sha256=payload_digest(payload) if payload else None,
        rows_sha256=payload["rows_sha256"] if payload else None,
        projections_sha256=payload["projections_sha256"] if payload else None,
        coverage=FeedbackCoverage(**ledger["counts"]), row_count=len(rows), example_count=len(rows),
    )
    experiment = None if experiment_receipt is None else FeedbackExperimentSummary(
        **{k: experiment_receipt[k] for k in ("experiment_id", "experiment_name", "dataset_id", "dataset_name")},
        submitted_at=experiment_receipt.get("submitted_at"),
    )
    return FeedbackContext(evidence, applicability, ledger, payload, dataset_receipt, experiment_receipt, binding, binding_sha256, source_summary, experiment, rows, rows_by_key)

def _metric_binding(context: FeedbackContext) -> dict[str, FeedbackMetricBinding]:
    return {row.metric: row for row in context.binding.metrics}

def _probability(value: Any) -> float:
    try:
        return TypeAdapter(ProbabilityScore).validate_python(value)
    except ValidationError as error:
        raise ValueError(str(error.errors()[0]["msg"])) from error

def _evidence_row(raw: dict[str, Any]) -> FeedbackRawEvidence:
    score_id, trace_id, name = _score_identity(raw)
    raw_sha = sha256_text(canonical_json(raw))
    return FeedbackRawEvidence(evidence_id=f"{score_id}@{raw_sha[:12]}", score_id=score_id, trace_id=trace_id, score_name=name, raw=raw, raw_sha256=raw_sha)

def _author_identity(raw: dict[str, Any]) -> str | None:
    author = raw.get("authorUserId")
    return author if isinstance(author, str) and author.strip() else None

def _attempt(context: FeedbackContext, checkpoint, metric_binding: FeedbackMetricBinding, row: dict[str, Any], raw: dict[str, Any], feedback: ExternalJudgeFeedback) -> ExternalJudgeLangfuseScoringAttempt:
    score_id, trace_id, name = _score_identity(raw)
    cloud_trace_id = context.experiment_receipt["runs"][row["row_id"]]
    _require(trace_id == cloud_trace_id, f"云端反馈的运行身份与回执不一致: {score_id}")
    timestamp = raw.get("timestamp")
    _require(isinstance(timestamp, str) and bool(timestamp.strip()), f"云端反馈缺少 timestamp: {score_id}")
    _require(context.experiment is not None, "缺少实验身份，无法构造评分尝试")
    _require(raw.get("source") == "EVAL", f"反馈来源不是自动裁判: {score_id}")
    link = checkpoint.link
    attempt_id = str(uuid5(NAMESPACE_URL, f"fit-agent-external-judge-attempt-langfuse:{link.run_id}:{link.scenario_id}:{link.event_id}:{link.checkpoint_id}:{checkpoint.execution_sha256}:{metric_binding.metric}:{score_id}:{name}:{timestamp}:{trace_id}"))
    ev = context.binding.evaluator
    return ExternalJudgeLangfuseScoringAttempt(
        schema_version=EXTERNAL_JUDGE_FEEDBACK_LANGFUSE_SCHEMA_VERSION, attempt_id=attempt_id,
        checkpoint=link, execution_sha256=checkpoint.execution_sha256,
        source=ExternalJudgeLangfuseSource(
            experiment=ExternalJudgeExperimentIdentity(experiment_id=context.experiment.experiment_id, experiment_name=context.experiment.experiment_name),
            trace_id=cloud_trace_id, example_id=row["row_id"], feedback_source=ExternalJudgeScoreSource(kind="eval", author_user_id=_author_identity(raw)),
        ),
        model=ExternalJudgeModelIdentity(provider=ev.provider, evaluator=ev.evaluator, model_alias=ev.model_alias, model_version=UnreportedModelVersion(kind="unreported"), config_sha256=ev.config_sha256),
        definition=ExternalJudgeDefinitionIdentity(question_id=metric_binding.question_id, question_sha256=metric_binding.question_sha256, rubric_id=metric_binding.rubric_id, rubric_sha256=metric_binding.rubric_sha256),
        outbound=ExternalJudgeOutboundProjection(row_id=row["row_id"], projection_sha256=row["projection_sha256"]),
        feedback=feedback,
        cloud_score=ExternalJudgeCloudScoreIdentity(score_id=score_id, trace_id=trace_id, name=name, timestamp=timestamp, source="eval", config_id=raw.get("configId")),
    )

def _normalize_candidate(raw: dict[str, Any], metric_binding: FeedbackMetricBinding) -> tuple[ExternalJudgeFeedback | None, str | None, dict[str, Any] | None]:
    sid = raw.get("id")
    if raw.get("source") != "EVAL":
        return None, "source_not_decision_model", {"source": raw.get("source"), "score_id": sid}
    if raw.get("dataType") != "NUMERIC":
        return None, "invalid_score", {"dataType": raw.get("dataType"), "value": _json_safe(raw.get("value")), "score_id": sid}
    try:
        value = _probability(raw.get("value"))
    except ValueError as error:
        return None, "invalid_score", {"value": _json_safe(raw.get("value")), "score_id": sid, "error": str(error)}
    return ExternalJudgeFeedback(metric=metric_binding.metric, status="succeeded", score=value), None, None

def _judge_failure(observations: Sequence[dict[str, Any]], evaluator_name: str) -> dict[str, Any] | None:
    matches = sorted((o for o in observations if o.get("level") == "ERROR" and o.get("name") in (evaluator_name, f"Execute evaluator: {evaluator_name}")), key=lambda o: str(o.get("id") or ""))
    return matches[0] if matches else None

def _failure_evidence(observation: dict[str, Any]) -> str:
    return canonical_json({
        "environment": observation.get("environment"), "id": observation.get("id"), "level": observation.get("level"),
        "name": observation.get("name"), "start_time": observation.get("startTime"),
        "status_message": observation.get("statusMessage"), "trace_id": observation.get("traceId"),
    })

def _missing_upload_detail(checkpoint) -> str:
    entry = checkpoint.entry
    basis = ["generation_checkpoint"] if entry is None else (["generation_runner_error"] if entry.runner_error is not None else (list(checkpoint.readiness.missing) or ["upload_evidence"]))
    detail = f"检查点未进入上传投影: {checkpoint.link.checkpoint_id}; 缺失 {', '.join(basis)}"
    if checkpoint.record.execution_status != "completed":
        detail += f"; 执行状态 {checkpoint.record.execution_status}"
    if checkpoint.record.runner_error:
        detail += f"; 执行失败依据 {checkpoint.record.runner_error}"
    return detail

def _checkpoint_record(
    context: FeedbackContext, checkpoint, row: dict[str, Any] | None, cloud_trace_id: str | None,
    raw_items: Sequence[dict[str, Any]], judge_failures: Sequence[dict[str, Any]], history: FeedbackHistory | None,
) -> CheckpointFeedbackRecord:
    approved_by_metric = {i.metric: i for i in context.applicability[checkpoint.key].applicability}
    metric_bindings = _metric_binding(context)
    evaluator_names = _binding_evaluator_names(context.binding.evaluator.config)
    mapped_keys = {i.feedback_key: i.metric for i in context.binding.metrics}
    exclusions: list[FeedbackExclusion] = []
    diagnostics: list[FeedbackDiagnostic] = []
    attempts: list[ExternalJudgeLangfuseScoringAttempt] = []
    feedback_rows: list[ExternalJudgeFeedback] = []
    primary_evidence: dict[str, list[FeedbackRawEvidence]] = {}
    semantic_by_id: dict[str, set[str]] = {}
    for raw in raw_items:
        try:
            item = _evidence_row(raw)
        except UploadBlocked as error:
            diagnostics.append(FeedbackDiagnostic(code="malformed_cloud_feedback", detail=str(error)))
            continue
        primary_evidence.setdefault(item.score_id, []).append(item)
        semantic_by_id.setdefault(item.score_id, set()).add(_semantic_sha256(item.raw))
        if item.score_name not in mapped_keys:
            exclusions.append(FeedbackExclusion(evidence_id=item.evidence_id, score_id=item.score_id, reason="unmapped_key", detail=f"反馈 score name 未映射到外部裁判指标: {item.score_name}"))
    unique_evidence: list[FeedbackRawEvidence] = []
    for score_id, versions in sorted(primary_evidence.items()):
        seen_sem: set[str] = set()
        for item in sorted(versions, key=lambda r: r.raw_sha256):
            sem = _semantic_sha256(item.raw)
            if sem not in seen_sem:
                seen_sem.add(sem)
                unique_evidence.append(item)
        if len(semantic_by_id[score_id]) > 1:
            diagnostics.append(FeedbackDiagnostic(code="feedback_content_drift", detail=f"同一远端 score ID 在本次读取中出现不同内容: {score_id}"))
    for metric in EXTERNAL_JUDGE_METRICS:
        mb, approval = metric_bindings[metric], approved_by_metric[metric]
        candidates = [i for i in unique_evidence if i.score_name == mb.feedback_key]
        if not approval.applicable:
            feedback_rows.append(ExternalJudgeFeedback(metric=metric, status="not_applicable", applicability_reason=approval.reason))
            for item in candidates:
                exclusions.append(FeedbackExclusion(evidence_id=item.evidence_id, score_id=item.score_id, metric=metric, reason="not_applicable_metric", detail="指标已批准为不适用，云端分数仅作审计"))
            if candidates:
                diagnostics.append(FeedbackDiagnostic(code="unexpected_not_applicable_feedback", metric=metric, detail=f"不适用指标收到云端反馈，已排除出成功统计: {', '.join(i.score_id for i in candidates)}"))
            continue
        if row is None:
            feedback_rows.append(ExternalJudgeFeedback(metric=metric, status="pending"))
            if not any(d.code == "checkpoint_missing_upload" for d in diagnostics):
                diagnostics.append(FeedbackDiagnostic(code="checkpoint_missing_upload", metric=metric, detail=_missing_upload_detail(checkpoint)))
            continue
        if cloud_trace_id is None:
            feedback_rows.append(ExternalJudgeFeedback(metric=metric, status="pending"))
            diagnostics.append(FeedbackDiagnostic(code="missing_cloud_trace", metric=metric, detail=f"检查点缺少云端 trace: {row['row_id']}"))
            continue
        historical = {} if history is None else history.terminal.get((checkpoint.key, metric), {})
        current_ids = {i.score_id for i in candidates}
        for sid, entries in sorted(historical.items()):
            if sid not in current_ids:
                diagnostics.append(FeedbackDiagnostic(code="feedback_history_conflict", metric=metric, detail=f"历史评分反馈未出现在本次读取中: {sid}"))
            elif not (cur_sem := semantic_by_id.get(sid, set())) or any(e.semantic_sha256 not in cur_sem for e in entries):
                diagnostics.append(FeedbackDiagnostic(code="feedback_content_drift", metric=metric, detail=f"远端反馈内容相对历史回收证据发生变化: {sid}"))
        if not candidates:
            if (failure := _judge_failure(judge_failures, evaluator_names[metric])) is not None:
                feedback_rows.append(ExternalJudgeFeedback(metric=metric, status="failed", failure_evidence=_failure_evidence(failure)))
                diagnostics.append(FeedbackDiagnostic(code="cloud_failure", metric=metric, detail=f"网页裁判执行失败: {failure.get('id')}"))
            else:
                feedback_rows.append(ExternalJudgeFeedback(metric=metric, status="pending"))
                diagnostics.append(FeedbackDiagnostic(code="awaiting_feedback", metric=metric, detail=f"尚未读取到映射 score: {mb.feedback_key}; 网页裁判调试 observation（environment={WEB_JUDGE_ENVIRONMENT}）无可归属 Error 证据，不推断云端失败"))
            continue
        terminal: list[tuple[FeedbackRawEvidence, ExternalJudgeFeedback]] = []
        for item in candidates:
            if len(semantic_by_id[item.score_id]) > 1:
                continue
            feedback, reason, audit = _normalize_candidate(item.raw, mb)
            if reason == "source_not_decision_model":
                detail = "反馈来源不是 EVAL 网页裁判"
                exclusions.append(FeedbackExclusion(evidence_id=item.evidence_id, score_id=item.score_id, metric=metric, reason=reason, detail=detail))
                diagnostics.append(FeedbackDiagnostic(code="source_gap", metric=metric, detail=f"{detail}: {item.score_id}"))
            elif reason == "invalid_score":
                detail = canonical_json(audit)
                exclusions.append(FeedbackExclusion(evidence_id=item.evidence_id, score_id=item.score_id, metric=metric, reason="invalid_score", detail=detail))
                diagnostics.append(FeedbackDiagnostic(code="invalid_score", metric=metric, detail=f"反馈分数不是 NUMERIC 的有限 0..1 数值: {item.score_id}; {detail}"))
            elif feedback is not None:
                terminal.append((item, feedback))
        if len(terminal) > 1:
            diagnostics.append(FeedbackDiagnostic(code="feedback_conflict", metric=metric, detail=f"同一指标存在多个终态反馈，拒绝自动选择: {', '.join(i.score_id for i, _ in terminal)}"))
        feedback_rows.append(terminal[0][1] if len(terminal) == 1 else ExternalJudgeFeedback(metric=metric, status="pending"))
        attempts.extend(_attempt(context, checkpoint, mb, row, i.raw, fb) for i, fb in terminal)
    order = {m: idx for idx, m in enumerate(EXTERNAL_JUDGE_METRICS)}
    feedback_rows.sort(key=lambda r: order[r.metric])
    if len(feedback_rows) != 2:
        raise UploadBlocked(f"检查点反馈集合必须包含两项指标: {checkpoint.key}")
    feedback_set = ExternalJudgeFeedbackSet(schema_version=EXTERNAL_JUDGE_FEEDBACK_SCHEMA_VERSION, checkpoint=checkpoint.link, execution_sha256=checkpoint.execution_sha256, feedback=feedback_rows)
    if all(r.status == "not_applicable" for r in feedback_rows):
        status = "not_applicable"
    elif any(d.code in BLOCKING_CODES for d in diagnostics):
        status = "blocked"
    elif any(r.status == "pending" for r in feedback_rows):
        status = "pending"
    else:
        status = "complete"
    evidence_sorted = sorted(unique_evidence, key=lambda i: i.evidence_id)
    attempts_sorted = sorted(attempts, key=lambda i: i.attempt_id)
    return CheckpointFeedbackRecord(
        checkpoint=checkpoint.link, execution_sha256=checkpoint.execution_sha256,
        row_id=None if row is None else row["row_id"], example_id=None if row is None else row["row_id"],
        cloud_trace_id=cloud_trace_id, projection_sha256=None if row is None else row["projection_sha256"],
        feedback_set=feedback_set, attempts=attempts_sorted, evidence=evidence_sorted,
        exclusions=sorted(exclusions, key=lambda i: (i.evidence_id, i.reason)),
        diagnostics=sorted(diagnostics, key=lambda i: (i.code, i.metric or "", i.detail)),
        evidence_sha256=_record_evidence_sha256(evidence_sorted, feedback_set, attempts_sorted), status=status,
    )

def normalize_feedback(context: FeedbackContext, cloud_runs: dict[str, str], feedback_by_run: dict[str, Sequence[Any]], history: FeedbackHistory | None = None, *, judge_failures: dict[str, Sequence[dict[str, Any]]] | None = None) -> list[CheckpointFeedbackRecord]:
    failures_by_trace = judge_failures or {}
    records = []
    for cp in context.evidence.checkpoints:
        row = context.rows_by_key.get(cp.key)
        trace_id = None if row is None else cloud_runs.get(row["row_id"])
        raw_items = [_raw_feedback(v) for v in feedback_by_run.get(trace_id, ())] if trace_id is not None else []
        failures = list(failures_by_trace.get(trace_id) or ()) if trace_id is not None else []
        records.append(_checkpoint_record(context, cp, row, trace_id, raw_items, failures, history))
    return records

def build_feedback_batch(context: FeedbackContext, records: Sequence[CheckpointFeedbackRecord], *, read_at: str | None = None) -> FeedbackCollectionBatch:
    status = "blocked" if any(r.status == "blocked" for r in records) else ("pending" if any(r.status == "pending" for r in records) else "complete")
    blocking = sorted({d.detail for r in records for d in r.diagnostics if d.code in BLOCKING_CODES})
    document = _sanitize_outbound({
        "schema_version": FEEDBACK_COLLECTION_SCHEMA, "content_sha256": "0" * 64,
        "run_id": context.evidence.run_id, "read_at": read_at or datetime.now(UTC).isoformat(),
        "source_assurance": SOURCE_ASSURANCE, "source": context.source.model_dump(mode="json"),
        "binding_sha256": context.binding_sha256, "binding": context.binding.model_dump(mode="json"),
        "experiment": None if context.experiment is None else context.experiment.model_dump(mode="json"),
        "checkpoints": [r.model_dump(mode="json") for r in records], "status": status, "blocking": blocking,
    })
    _assert_no_secret(document, "回收批次")
    document["content_sha256"] = _batch_content_sha256(document)
    try:
        return FeedbackCollectionBatch.model_validate(document)
    except ValidationError as error:
        d = error.errors()[0]
        raise UploadBlocked(f"回收批次无法通过契约校验: {d['loc']}: {d['msg']}") from error

def _history_from_batches(context: FeedbackContext, batches: Sequence[FeedbackCollectionBatch]) -> FeedbackHistory:
    terminal: dict[tuple[tuple[str, str, str], str], dict[str, list[FeedbackHistoryEntry]]] = {}
    for batch in batches:
        for record in batch.checkpoints:
            evidence_by_id = {i.score_id: i for i in record.evidence}
            for attempt in record.attempts:
                if attempt.cloud_score is None:
                    continue
                item = evidence_by_id.get(attempt.cloud_score.score_id)
                _require(item is not None, "历史评分尝试缺少原始证据，拒绝读取")
                entry = FeedbackHistoryEntry(_semantic_sha256(item.raw), attempt.feedback.status, attempt.feedback.score)
                terminal.setdefault((_checkpoint_key(record.checkpoint), attempt.feedback.metric), {}).setdefault(attempt.cloud_score.score_id, []).append(entry)
    return FeedbackHistory(terminal=terminal)

def _load_collection(context: FeedbackContext) -> LoadedCollection | None:
    path = feedback_index_path(context.evidence.run_dir)
    if not path.is_file():
        return None
    try:
        index = FeedbackCollectionIndex.model_validate(_read_json(path))
    except (ValidationError, json.JSONDecodeError) as error:
        raise UploadBlocked("回收索引损坏，拒绝继续") from error
    exp_id = None if context.experiment is None else context.experiment.experiment_id
    _require(
        (index.run_id, index.source_sha256, index.payload_sha256, index.applicability_sha256, index.binding_sha256, index.experiment_id)
        == (context.evidence.run_id, context.evidence.source_sha256, context.source.payload_sha256, context.binding.applicability_sha256, context.binding_sha256, exp_id),
        "回收索引与当前源/绑定身份不一致，拒绝继续",
    )
    batches: dict[str, FeedbackCollectionBatch] = {}
    fb_dir = feedback_dir(context.evidence.run_dir)
    expected_dir = (fb_dir / FEEDBACK_BATCH_DIR).resolve()
    for ref in index.batches:
        rel = Path(ref.path)
        _require(rel.parent == Path(FEEDBACK_BATCH_DIR) and rel.name == f"{ref.batch_id}.json", "回收索引包含非法批次路径")
        batch_path = fb_dir / rel
        _require(batch_path.resolve().parent == expected_dir, "回收批次路径越界")
        _require(batch_path.is_file(), "回收索引指向的批次文件缺失")
        try:
            batch = FeedbackCollectionBatch.model_validate(_read_json(batch_path))
        except (ValidationError, json.JSONDecodeError) as error:
            raise UploadBlocked("回收批次损坏，拒绝继续") from error
        _require(batch.content_sha256 == ref.content_sha256 and batch.status == ref.status and _batch_id(batch.content_sha256) == ref.batch_id, "回收批次与索引记录不一致")
        _require(batch.source == context.source and batch.binding_sha256 == context.binding_sha256 and batch.binding == context.binding and batch.experiment == context.experiment, "回收批次与当前源/绑定身份不一致，拒绝继续")
        batches[ref.batch_id] = batch
    _require(index.latest in batches, "回收索引的最新批次缺失")
    return LoadedCollection(index=index, batches=batches)

def verify_batch(context: FeedbackContext, batch: FeedbackCollectionBatch) -> None:
    checkpoints = {i.key: i for i in context.evidence.checkpoints}
    _require({_checkpoint_key(r.checkpoint) for r in batch.checkpoints} == set(checkpoints), "回收批次的检查点集合与当前源证据不一致")
    runs = {} if context.experiment_receipt is None else (context.experiment_receipt.get("runs") or {})
    bindings, evaluator = _metric_binding(context), context.binding.evaluator
    for record in batch.checkpoints:
        key = _checkpoint_key(record.checkpoint)
        checkpoint = checkpoints[key]
        _require(record.execution_sha256 == checkpoint.execution_sha256, "回收批次的执行摘要与当前源证据不一致")
        row = context.rows_by_key.get(key)
        if row is None:
            _require(record.row_id is None and record.example_id is None and record.cloud_trace_id is None and record.projection_sha256 is None and not record.attempts, "未上传检查点不得携带上传、运行或评分尝试身份")
        else:
            _require(record.row_id == row["row_id"] == record.example_id, "回收批次的投影行身份与 payload 不一致")
            _require(record.projection_sha256 == row["projection_sha256"], "回收批次的投影摘要与 payload 不一致")
            _require(record.cloud_trace_id == runs.get(row["row_id"]), "回收批次的云端运行身份与实验回执不一致")
        approved_by_metric = {i.metric: i for i in context.applicability[key].applicability}
        feedback_by_metric = {i.metric: i for i in record.feedback_set.feedback}
        evidence_by_id: dict[str, list[FeedbackRawEvidence]] = {}
        semantic_by_id: dict[str, set[str]] = {}
        for item in record.evidence:
            evidence_by_id.setdefault(item.score_id, []).append(item)
            semantic_by_id.setdefault(item.score_id, set()).add(_semantic_sha256(item.raw))
        for metric in EXTERNAL_JUDGE_METRICS:
            approval, feedback, binding = approved_by_metric[metric], feedback_by_metric[metric], bindings[metric]
            if not approval.applicable:
                _require(feedback.status == "not_applicable" and feedback.applicability_reason == approval.reason, f"不适用指标的回收状态与批准适用性不一致: {key}/{metric}")
            else:
                _require(feedback.status != "not_applicable", f"适用指标不得归档为不适用: {key}/{metric}")
            attempt_rows = [a for a in record.attempts if a.feedback.metric == metric]
            expected_terminal: dict[str, ExternalJudgeFeedback] = {}
            if approval.applicable and row is not None and record.cloud_trace_id is not None:
                for item in record.evidence:
                    if item.score_name == binding.feedback_key and len(semantic_by_id[item.score_id]) == 1:
                        cand, reason, _ = _normalize_candidate(item.raw, binding)
                        if reason is None and cand is not None:
                            expected_terminal[item.score_id] = cand
            has_conflict = any(d.code == "feedback_conflict" and d.metric == metric for d in record.diagnostics)
            _require(has_conflict == (len(expected_terminal) > 1), f"反馈冲突诊断与原始终态候选集合不一致: {key}/{metric}")
            for attempt in attempt_rows:
                _require((attempt.model.provider, attempt.model.evaluator, attempt.model.model_alias, attempt.model.config_sha256) == (evaluator.provider, evaluator.evaluator, evaluator.model_alias, evaluator.config_sha256), f"评分尝试的模型身份与绑定不一致: {key}/{metric}")
                _require(attempt.model.model_version.kind == "unreported", f"评分尝试的模型版本必须为平台未返回口径: {key}/{metric}")
                _require(attempt.definition.model_dump(mode="json") == {"question_id": binding.question_id, "question_sha256": binding.question_sha256, "rubric_id": binding.rubric_id, "rubric_sha256": binding.rubric_sha256}, f"评分尝试的问题或评分标准与绑定不一致: {key}/{metric}")
                cloud = attempt.cloud_score
                _require(cloud is not None, f"评分尝试缺少云端反馈身份: {key}/{metric}")
                matches = evidence_by_id.get(cloud.score_id, [])
                _require(len(matches) == 1, f"评分尝试缺少唯一原始反馈证据: {cloud.score_id}")
                ev = matches[0]
                _require(ev.trace_id == cloud.trace_id == attempt.source.trace_id, f"评分尝试与原始反馈的运行身份不一致: {cloud.score_id}")
                _require(record.cloud_trace_id == attempt.source.trace_id, f"评分尝试的运行不属于回收检查点: {cloud.score_id}")
                _require(attempt.source.example_id == record.example_id, f"评分尝试的 Example 身份与回收检查点不一致: {cloud.score_id}")
                _require(ev.score_name == binding.feedback_key, f"评分尝试关联了错误 feedback key: {cloud.score_id}")
                _require(ev.raw.get("source") == "EVAL", f"评分尝试关联的反馈不是自动裁判来源: {cloud.score_id}")
                normalized, reason, _ = _normalize_candidate(ev.raw, binding)
                _require(reason is None and normalized is not None, f"原始反馈无法归一化为终态评分: {cloud.score_id}/{reason}")
                _require(normalized.model_dump(mode="json") == attempt.feedback.model_dump(mode="json"), f"评分尝试的归一化结果与原始反馈不一致: {cloud.score_id}")
                _require(row is not None, f"评分尝试缺少投影行身份: {cloud.score_id}")
                _require(_attempt(context, checkpoint, binding, row, ev.raw, normalized).model_dump(mode="json") == attempt.model_dump(mode="json"), f"评分尝试的来源或模型身份与原始反馈不一致: {cloud.score_id}")
            attempt_ids = {a.cloud_score.score_id for a in attempt_rows if a.cloud_score is not None}
            _require(len(attempt_rows) == len(expected_terminal) and attempt_ids == set(expected_terminal), f"评分尝试集合未完整对应原始终态候选: {key}/{metric}")
            if approval.applicable:
                if len(attempt_rows) == 1:
                    _require(feedback.model_dump(mode="json") == attempt_rows[0].feedback.model_dump(mode="json"), f"终态反馈与归一化评分尝试不一致: {key}/{metric}")
                elif len(attempt_rows) > 1:
                    _require(feedback.status == "pending", f"多终态反馈必须归档为待回收: {key}/{metric}")
                elif feedback.status == "failed":
                    _require(not any(i.score_name == binding.feedback_key for i in record.evidence), f"失败反馈存在同 key 原始 score 证据: {key}/{metric}")
                    _require(any(d.code == "cloud_failure" and d.metric == metric for d in record.diagnostics), f"失败反馈缺少网页裁判失败诊断: {key}/{metric}")
                else:
                    _require(feedback.status == "pending", f"适用指标缺少原始反馈却归档为非待回收状态: {key}/{metric}")
    _require((batch.experiment is None) == (context.experiment is None), "回收批次的实验身份与当前源证据不一致")

def load_verified_collection(source: Path, *, dataset_dir: Path = DEFAULT_VERSION_DIR) -> VerifiedCollection:
    context = load_feedback_context(source, dataset_dir=dataset_dir)
    loaded = _load_collection(context)
    if loaded is None:
        return VerifiedCollection(context, None, None)
    for batch in loaded.batches.values():
        verify_batch(context, batch)
    return VerifiedCollection(context, loaded, loaded.batches[loaded.index.latest])

def _persist_batch(context: FeedbackContext, batch: FeedbackCollectionBatch, loaded: LoadedCollection | None) -> tuple[Path, bool]:
    run_dir, batch_id = context.evidence.run_dir, _batch_id(batch.content_sha256)
    path = feedback_batch_path(run_dir, batch_id)
    references = [] if loaded is None else list(loaded.index.batches)
    existing_ref = next((i for i in references if i.batch_id == batch_id), None)
    if existing_ref is not None:
        _require(existing_ref.content_sha256 == batch.content_sha256, "回收索引已包含不同内容的同 ID 批次")
    if loaded is not None and loaded.index.latest == batch_id:
        return path, True
    if not path.is_file():
        _write_json(path, batch.model_dump(mode="json"))
    try:
        written = FeedbackCollectionBatch.model_validate(_read_json(path))
    except (ValidationError, json.JSONDecodeError) as error:
        raise UploadBlocked("已有批次文件损坏，拒绝覆盖") from error
    _require(written.content_sha256 == batch.content_sha256, "同 ID 批次文件内容不一致，拒绝覆盖")
    index_path = feedback_index_path(run_dir)
    if index_path.is_file():
        expected = None if loaded is None else loaded.index.model_dump(mode="json")
        _require(expected is not None and canonical_json(_read_json(index_path)) == canonical_json(expected), "回收索引在本次读取期间发生变化，拒绝覆盖")
    if existing_ref is None:
        references.append(FeedbackBatchReference(batch_id=batch_id, content_sha256=batch.content_sha256, path=f"{FEEDBACK_BATCH_DIR}/{batch_id}.json", read_at=batch.read_at, status=batch.status))
    index = FeedbackCollectionIndex(
        schema_version=FEEDBACK_INDEX_SCHEMA, run_id=context.evidence.run_id, source_sha256=context.evidence.source_sha256,
        payload_sha256=context.source.payload_sha256, applicability_sha256=context.binding.applicability_sha256,
        binding_sha256=context.binding_sha256, experiment_id=None if context.experiment is None else context.experiment.experiment_id,
        latest=batch_id, batches=references,
    )
    _write_json(index_path, index.model_dump(mode="json"))
    return path, existing_ref is not None

def verify_receipt_runs(context: FeedbackContext, runs: Sequence[Any]) -> dict[str, str]:
    assert context.payload is not None and context.experiment_receipt is not None
    experiment_id = context.experiment_receipt["experiment_id"]
    for run in runs:
        _require(str(run.experiment_id) == experiment_id, f"远端运行不属于回执实验: {run.id}")
    missing, mapping = _collect_external_runs(context.payload, runs)
    _require(not missing, f"远端根运行未齐备，拒绝回收: {missing[:3]}")
    _require(mapping == context.experiment_receipt["runs"], "远端运行身份与实验回执不一致，拒绝回收")
    return mapping

def group_score_feedback(run_ids: Sequence[str], items: Sequence[Any]) -> dict[str, list[Any]]:
    feedback: dict[str, list[Any]] = {rid: [] for rid in run_ids}
    allowed = set(run_ids)
    for item in items:
        score_id, trace_id, _ = _score_identity(_raw_feedback(item))
        _require(trace_id in allowed, f"返回了回执运行之外的反馈: {score_id}")
        feedback[trace_id].append(item)
    return feedback

def _run_start_time(context: FeedbackContext) -> datetime:
    return datetime.fromisoformat(context.evidence.document["started_at"])

def _experiment_scores(client: Any, experiment_id: str) -> list[Any]:
    return _paginate(lambda cursor: client.api.scores.get_many(experiment_id=experiment_id, fields="details,subject", limit=FEEDBACK_BATCH_SIZE, cursor=cursor))

def _judge_failures(client: Any, trace_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    failures: dict[str, list[dict[str, Any]]] = {}
    for trace_id in sorted(set(trace_ids)):
        observations = _paginate(lambda cursor, tid=trace_id: client.api.observations.get_many(environment=WEB_JUDGE_ENVIRONMENT, trace_id=tid, limit=FEEDBACK_BATCH_SIZE, cursor=cursor))
        sanitized = []
        for obs in observations:
            if obs.level == "ERROR":
                doc = _sanitize_outbound(_json_safe(obs.model_dump(mode="json")))
                _assert_no_secret(doc, "网页裁判调试证据")
                sanitized.append(doc)
        failures[trace_id] = sanitized
    return failures

def _feedback_client(timeout_ms: int) -> Langfuse:
    client = Langfuse(timeout=max(1, int(timeout_ms / 1000)))
    _require(client.auth_check(), "Langfuse 凭据校验失败")
    return client

def read_remote_feedback(context: FeedbackContext, *, timeout_ms: int) -> tuple[dict[str, str], dict[str, list[Any]], dict[str, list[dict[str, Any]]]]:
    assert context.payload is not None and context.experiment_receipt is not None
    client = _feedback_client(timeout_ms)
    receipt, started_at = context.experiment_receipt, _run_start_time(context)
    dataset_id, experiment_id = receipt["dataset_id"], receipt["experiment_id"]
    _verify_remote_dataset(client, context.payload, dataset_id)
    _verify_experiment_project(client, experiment_id, receipt["experiment_name"], dataset_id, _experiment_metadata(context.payload, dataset_id), from_start_time=started_at)
    mapping = verify_receipt_runs(context, _root_runs(client, experiment_id, from_start_time=started_at))
    trace_ids = list(mapping.values())
    return mapping, group_score_feedback(trace_ids, _experiment_scores(client, experiment_id)), _judge_failures(client, trace_ids)

def _awaitable(records: Sequence[CheckpointFeedbackRecord]) -> bool:
    return any(r.status == "pending" and any(d.code == "awaiting_feedback" for d in r.diagnostics) for r in records)

def _bounded_collect(
    context: FeedbackContext, wait_seconds: float, history: FeedbackHistory | None,
    *, reader: Callable[[FeedbackContext, int], tuple[dict[str, str], dict[str, list[Any]], dict[str, list[dict[str, Any]]]]] | None = None,
) -> tuple[FeedbackCollectionBatch, int]:
    read = read_remote_feedback if reader is None else reader
    deadline, reads, batch = time.monotonic() + wait_seconds, 0, None
    while True:
        if wait_seconds <= 0:
            timeout_ms = int(FEEDBACK_READ_TIMEOUT_SECONDS * 1000)
        else:
            if (remaining := deadline - time.monotonic()) <= 0:
                break
            timeout_ms = max(100, int(remaining * 1000))
        cloud_runs, feedback_by_run, judge_failures = read(context, timeout_ms)
        reads += 1
        records = normalize_feedback(context, cloud_runs, feedback_by_run, history, judge_failures=judge_failures)
        batch = build_feedback_batch(context, records)
        if batch.status != "pending" or not _awaitable(records) or wait_seconds <= 0:
            break
        if (remaining := deadline - time.monotonic()) <= 0:
            break
        time.sleep(min(FEEDBACK_POLL_INTERVAL_SECONDS, remaining))
    if batch is None:
        raise UploadBlocked("有界回收未执行任何读取")
    return batch, reads

def _counts(batch: FeedbackCollectionBatch) -> dict[str, Any]:
    cp_counts = {"expected": len(batch.checkpoints), "complete": 0, "pending": 0, "blocked": 0, "not_applicable": 0}
    m_counts = {"succeeded": 0, "failed": 0, "pending": 0, "not_applicable": 0}
    for r in batch.checkpoints:
        cp_counts[r.status] += 1
        for row in r.feedback_set.feedback:
            m_counts[row.status] += 1
    return {"checkpoints": cp_counts, "metrics": m_counts}

def _common_result(context: FeedbackContext, *, status: str, network: str) -> dict[str, Any]:
    return {
        "status": status, "network": network, "run_id": context.evidence.run_id,
        "experiment_id": None if context.experiment is None else context.experiment.experiment_id,
        "source_sha256": context.evidence.source_sha256, "payload_sha256": context.source.payload_sha256,
        "applicability_sha256": context.binding.applicability_sha256, "binding_sha256": context.binding_sha256,
        "source_assurance": SOURCE_ASSURANCE, "coverage": context.source.coverage.model_dump(mode="json"),
    }

def _result(context: FeedbackContext, batch: FeedbackCollectionBatch, path: Path, *, network: str, reads: int, reused: bool) -> dict[str, Any]:
    return {
        **_common_result(context, status=batch.status, network=network),
        **_counts(batch), "blocking": batch.blocking, "batch_id": _batch_id(batch.content_sha256),
        "batch_path": str(path), "index_path": str(feedback_index_path(context.evidence.run_dir)),
        "read_at": batch.read_at, "reads": reads, "reused": reused,
    }

def check_feedback(source: Path, *, dataset_dir: Path = DEFAULT_VERSION_DIR) -> dict[str, Any]:
    verified = load_verified_collection(source, dataset_dir=dataset_dir)
    ctx, loaded = verified.context, verified.collection
    if loaded is None:
        return {
            **_common_result(ctx, status="pending", network="not_called"), "reason": "collection_absent",
            "checkpoints": {"expected": len(ctx.evidence.checkpoints), "complete": 0, "pending": 0, "blocked": 0, "not_applicable": 0},
            "metrics": {"succeeded": 0, "failed": 0, "pending": 0, "not_applicable": 0},
        }
    return _result(ctx, verified.latest, feedback_batch_path(ctx.evidence.run_dir, loaded.index.latest), network="not_called", reads=0, reused=True)

def collect_feedback(source: Path, *, dataset_dir: Path = DEFAULT_VERSION_DIR, wait_seconds: float = 0.0) -> dict[str, Any]:
    _require(math.isfinite(wait_seconds) and wait_seconds >= 0, "等待时长必须为有限非负数")
    context = load_feedback_context(source, dataset_dir=dataset_dir)
    loaded = _load_collection(context)
    history = None if loaded is None else _history_from_batches(context, list(loaded.batches.values()))
    if context.experiment is None:
        batch = build_feedback_batch(context, normalize_feedback(context, {}, {}, history))
        path, reused = _persist_batch(context, batch, loaded)
        return _result(context, batch, path, network="not_called", reads=0, reused=reused)
    load_dotenv(BACKEND / ".env", override=False)
    _require(
        bool((os.environ.get("LANGFUSE_PUBLIC_KEY") or "").strip()) and bool((os.environ.get("LANGFUSE_SECRET_KEY") or "").strip()),
        "请在 backend/.env 配置 LANGFUSE_PUBLIC_KEY/LANGFUSE_SECRET_KEY 后再执行云端回收",
    )
    batch, reads = _bounded_collect(context, wait_seconds, history)
    path, reused = _persist_batch(context, batch, loaded)
    return _result(context, batch, path, network="called", reads=reads, reused=reused)

def _wait_seconds(value: str) -> float:
    try:
        number = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("等待时长必须为数字") from error
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("等待时长必须为有限非负数")
    return number

def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Langfuse 外部裁判反馈回收；check 不访问网络")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("check", "离线校验源绑定、绑定文件与已有回收产物"), ("collect", "读取指定实验的 Langfuse Score 并保存版本化证据")):
        cmd = commands.add_parser(name, help=help_text)
        cmd.add_argument("--source", type=Path, required=True)
        cmd.add_argument("--dataset", type=Path, default=DEFAULT_VERSION_DIR)
        if name == "collect":
            cmd.add_argument("--wait-seconds", type=_wait_seconds, default=0.0, help="有界等待秒数；默认单次读取")
    return parser.parse_args(argv)

def _exit_code(status: str) -> int:
    return {"complete": 0, "pending": 2, "blocked": 3}[status]

def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        result = check_feedback(args.source, dataset_dir=args.dataset) if args.command == "check" else collect_feedback(args.source, dataset_dir=args.dataset, wait_seconds=args.wait_seconds)
    except UploadBlocked as error:
        print(json.dumps({"status": "blocked", "error": str(error)}, ensure_ascii=False))
        return 3
    print(json.dumps(result, ensure_ascii=False))
    return _exit_code(result["status"])

if __name__ == "__main__":
    raise SystemExit(main())
