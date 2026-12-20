import argparse
import asyncio
import base64
import hashlib
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Literal, Self
from uuid import UUID, uuid4, uuid5

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agent.prompts import build_system_prompt
from app.agent.tools.business import business_tool_declarations
from app.agent.tools.files import create_file_tools
from app.ai.messages import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    Usage,
    UserMessage,
)
from app.application.business.catalog import Catalog
from app.application.business.confirmation import ConfirmationService
from app.application.business.coordination import ReplacementCoordinator
from app.application.business.retrieval_frozen import THRESHOLD, frozen_values
from app.application.business.retrieval_response import SearchObservation
from app.application.business.retrieval_runtime import ActionRetrievalRuntime
from app.application.business.service import BusinessService
from app.application.session.admission import admit_run
from app.application.session.credentials import CredentialFilter
from app.application.session.execution import execute  # noqa: F401
from app.application.session.positions import set_leaf
from app.application.session.runtime import (
    RunState,
    accepting_runs,
    reset_fault_closure,
    reset_run_scope,
    set_run_scope,
)
from app.application.session.service import SessionService
from app.application.session.steering import SteeringCoordinator
from app.domain.business.models import (
    PlanContent,
    PlanRecord,
    ProfileContent,
    SaveConfirmationRequest,
    WorkoutContent,
    WorkoutRecord,
)
from app.domain.session.models import SendCommand, SendRequest, SessionMessageEntry
from app.infrastructure.persistence.sqlite.business_repository import (
    SqliteBusinessRepository,
)
from app.infrastructure.persistence.sqlite.database import open_database
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository
from app.model_config import ModelConfig, ModelNotConfigured, load_model_config
from evaluation.contracts import (
    GENERATION_METRICS,
    AnswerEvidence,
    AssertionOutcome,
    BusinessProjection,
    CheckpointResult,
    ContextItem,
    DatasetIdentity,
    EvidenceLink,
    GenerationCheckpoint,
    GenerationReference,
    MetricApplicability,
    MetricOutcome,
    ModelInputContext,
    ProposalBinding,
    ReferenceFact,
    RequestBoundaryEvidence,
    RerankEvidence,
    Sha256,
    UserInputEvidence,
)
from evaluation.dataset import (
    BACKEND,
    DatasetError,
    EvaluationDataset,
    load_for_evaluation,
    scenario_digest,
)
from evaluation.deterministic_assertions import (
    AssertionEvidence,
    AssertionInputError,
    BusinessContentEvidence,
    CancellationEvidence,
    ContextEvidence,
    DisplayContentEvidence,
    EventIdentity,
    EventTarget,
    PlanSnapshotEvidence,
    ProfileSnapshotEvidence,
    RankingEvidence,
    ToolResultEvidence,
    WorkoutSnapshotEvidence,
    evaluate_checkpoint,
    parse_assertion,
)
from evaluation.generation_scoring import (
    GenerationMetricEvidence,
    GenerationScoringSession,
    JudgeConfig,
    ScoringAttemptSnapshot,
    failed_outcome,
    run_judge_identity,
    validate_timeout,
)
from evaluation.scenario_evidence import (
    CancelEvidence,
    ContextAmbiguousError,
    ContextGap,
    ContextMappingError,
    EvaluationCallRecorder,
    EvaluationObserver,
    RequestNodes,
    build_proposal_bindings,
    canonical_json,
    context_items_from_request,
    current_input_entry_ids,
    display_content_for,
    event_target_for,
    message_visible_text,
    model_identity_summary,
    parse_timestamp,
    proposal_payload,
    read_business_projection_with_cancellations,
    read_cancel_evidence,
    read_request_nodes,
    sanitize_endpoint,
    sanitize_error_text,
    search_evidence_from_tool,
    sha256_text,
    structured_answer,
    tool_nodes_by_visible,
)

SCENARIO_ROOT = BACKEND / "temp" / "evaluation-scenarios"
DEFAULT_VERSION_DIR = BACKEND / "dataset" / "evaluation" / "rebuild-v6"
DEFAULT_JUDGE_TIMEOUT = 300.0
EVENT_TYPES = {"message", "confirm", "cancel", "session_switch", "restart"}
RAGAS_PROTOCOL_VERSION = "fit-agent-scenario-ragas-protocol-1"
EXTERNAL_PROTOCOL_VERSION = "fit-agent-external-scenario-protocol-1"
SCORING_PROTOCOLS: dict[str, str] = {"ragas": RAGAS_PROTOCOL_VERSION, "external": EXTERNAL_PROTOCOL_VERSION}
ScoringMode = Literal["ragas", "external"]
EXTERNAL_SCORING_SCHEMA = "fit-agent-external-scenario-scoring-1"
EXTERNAL_SCORING_FILENAME = "external-scoring.json"
EXECUTION_SCHEMA = "fit-agent-scenario-execution-1"
EXECUTION_FILENAME = "execution.json"

def _chk(cond: bool, msg: str, exc: type[Exception] = ValueError) -> None:
    if not cond:
        raise exc(msg)

class ScenarioError(Exception):
    pass

class ScenarioBlocked(ScenarioError):
    def __init__(self, scenario_id: str, event_id: str | None, reason: str, details: dict | None = None) -> None:
        self.scenario_id, self.event_id, self.reason, self.details = scenario_id, event_id, reason, details
        self.observed_events = self.observed_checkpoints = 0
        self.context_gaps: list[str] = []
        self.artifact: ScenarioArtifact | None = None
        self.execution: ScenarioExecution | None = None
        super().__init__(f"{scenario_id}/{event_id or '-'}: {reason}")

class ScenarioModelUnavailable(ScenarioBlocked):
    pass

class ExecutionIdentityError(RuntimeError):
    pass

class ScoringResultExists(RuntimeError):
    pass

class ArtifactModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_nan=False)

class ScenarioPlan(ArtifactModel):
    scenario_id: str
    event_ids: list[str]
    checkpoint_ids: list[str]
    generation_checkpoint_ids: list[str]
    generation_metrics: dict[str, list[str]]
    event_types: dict[str, str]
    tags: list[str]

class ExecutionPlan(ArtifactModel):
    run_id: str
    purpose: str
    dataset_version: str
    dataset_manifest_sha256: str
    dataset_content_sha256: str
    scenarios: list[ScenarioPlan]
    expected_scenarios: int
    expected_events: int
    expected_checkpoints: int
    expected_metrics: int
    scoring_mode: ScoringMode = "ragas"
    protocol_version: str = RAGAS_PROTOCOL_VERSION

    @model_validator(mode="after")
    def validate_protocol(self) -> Self:
        if self.protocol_version != SCORING_PROTOCOLS[self.scoring_mode]:
            raise ValueError("执行计划的评分协议与模式不一致")
        return self

class ToolCallCapture(ArtifactModel):
    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any]
    content: str | None = None
    is_error: bool | None = None
    entry_id: str | None = None
    parent_entry_id: str | None = None
    duration_ms: float | None = None

class ModelCallCapture(ArtifactModel):
    sequence: int
    call_kind: str
    message_id: str | None
    compaction_id: str | None
    api: str
    provider: str
    model: str
    request_sha256: str
    request_path: str
    status: str | None
    input_tokens: int | None
    output_tokens: int | None

class EventCapture(ArtifactModel):
    run_id: str
    scenario_id: str
    event_id: str
    event_type: str
    source_event_id: str | None
    session_id: str
    operation_id: str | None
    request_entry_id: str | None
    terminal_status: str
    terminal_event: str | None
    answer_text: str | None = None
    answer_message_id: str | None = None
    answer_structured: dict[str, Any] | None = None
    before: BusinessProjection
    after: BusinessProjection
    tool_calls: list[ToolCallCapture] = Field(default_factory=list)
    model_calls: list[ModelCallCapture] = Field(default_factory=list)
    tool_identity_map: dict[str, str] = Field(default_factory=dict)
    context_gaps: list[ContextGap] = Field(default_factory=list)
    cancel_evidence: CancelEvidence | None = None
    driving_event_id: str | None = None
    operation_id_reused: bool = False
    error: str | None = None

class AssertionCheckpointArtifact(ArtifactModel):
    checkpoint_id: str
    event_id: str
    outcomes: list[AssertionOutcome] = Field(default_factory=list)
    binding_error: str | None = None
    runner_error: str | None = None

class GenerationCheckpointArtifact(ArtifactModel):
    checkpoint_id: str
    event_id: str
    checkpoint: GenerationCheckpoint | None = None
    result: CheckpointResult | None = None
    evidence: list[GenerationMetricEvidence] = Field(default_factory=list)
    attempts: list[ScoringAttemptSnapshot] = Field(default_factory=list)
    request_boundary: RequestBoundaryEvidence | None = None
    runner_error: str | None = None
    incomplete_metrics: list[str] = Field(default_factory=list)

class SearchStageRecord(ArtifactModel):
    sequence: int = Field(ge=0)
    run_id: str
    scenario_id: str
    event_id: str
    tool_call_id: str
    index_collection: str
    index_manifest_sha256: str
    index_manifest_json: str
    arguments: dict[str, Any]
    candidate_pool: list[str]
    final_model_input: list[str]
    response_json: dict[str, Any]
    scores: list[float]
    threshold: float | None
    experiment: Literal["rrf_baseline", "rerank"] = "rrf_baseline"
    rerank: RerankEvidence | None = None

    @model_validator(mode="after")
    def validate_experiment(self) -> Self:
        if self.experiment == "rerank":
            if self.rerank is None or self.rerank.mode != "rerank":
                raise ValueError("重排实验记录必须携带重排证据")
        elif self.rerank is not None:
            raise ValueError("RRF baseline 记录不得携带重排证据")
        return self

class ScenarioArtifact(ArtifactModel):
    run_id: str
    scenario_id: str
    purpose: str = "validation"
    session_ids: list[str]
    events: list[EventCapture]
    assertions: list[AssertionCheckpointArtifact]
    generation: list[GenerationCheckpointArtifact]
    retrieval: list[SearchStageRecord] = Field(default_factory=list)
    proposal_bindings: dict[str, ProposalBinding]
    generation_metrics: dict[str, list[str]] = Field(default_factory=dict)
    cancel_evidence: list[CancelEvidence] = Field(default_factory=list)
    context_gaps: list[ContextGap] = Field(default_factory=list)
    runner_error: str | None = None
    blocked: str | None = None

def _require_execution_link(link: EvidenceLink, *, run_id: str, scenario_id: str, event_id: str, checkpoint_id: str) -> None:
    if (link.run_id, link.scenario_id, link.event_id, link.checkpoint_id) != (run_id, scenario_id, event_id, checkpoint_id):
        raise ValueError("证据身份与执行结果不一致")

def _require_assertion_links(evidence: AssertionEvidence, **expected: str) -> None:
    groups = (
        evidence.profile_snapshots, evidence.plan_snapshots, evidence.workout_snapshots,
        evidence.display_contents, evidence.business_contents, evidence.context_evidence,
        evidence.tool_results, evidence.rankings, evidence.cancel_evidence,
    )
    for group in groups:
        for item in group:
            _require_execution_link(item.checkpoint, **expected)
    if evidence.parameter_target is not None:
        _require_execution_link(evidence.parameter_target.checkpoint, **expected)

class AssertionCheckpointEvidence(ArtifactModel):
    checkpoint_id: str
    event_id: str
    assertions: list[dict[str, Any]]
    evidence: AssertionEvidence | None = None
    binding_error: str | None = None
    runner_error: str | None = None

    @model_validator(mode="after")
    def validate_entry(self) -> Self:
        _chk(bool(self.assertions), "断言检查点必须保留断言定义")
        for definition in self.assertions:
            p = parse_assertion(definition)
            _chk(p.checkpoint_id == self.checkpoint_id and p.event_id == self.event_id, "断言定义与执行证据检查点不一致")
        _chk(not (self.binding_error is not None and self.runner_error is not None), "断言检查点不能同时携带绑定错误与运行错误")
        _chk(not (self.evidence is None and self.binding_error is None and self.runner_error is None), "断言检查点缺少证据或错误依据")
        return self

class GenerationCheckpointEvidence(ArtifactModel):
    checkpoint_id: str
    event_id: str
    applicability: list[MetricApplicability]
    checkpoint: GenerationCheckpoint | None = None
    request_boundary: RequestBoundaryEvidence | None = None
    runner_error: str | None = None

    @model_validator(mode="after")
    def validate_entry(self) -> Self:
        _chk(sorted(r.metric for r in self.applicability) == sorted(GENERATION_METRICS), "生成检查点必须逐项声明 Faithfulness 与 FactualCorrectness")
        if self.checkpoint is None:
            _chk(self.request_boundary is None, "缺失生成检查点时不得携带请求边界")
            _chk(self.runner_error is not None or not any(r.applicable for r in self.applicability), "缺失生成检查点时适用指标必须提供错误依据")
            return self
        _chk(self.runner_error is None, "已构造生成检查点时不得携带执行错误")
        _chk(self.request_boundary is not None, "生成检查点必须携带请求边界")
        _chk(self.checkpoint.checkpoint.checkpoint_id == self.checkpoint_id and self.checkpoint.checkpoint.event_id == self.event_id, "生成检查点身份与执行证据不一致")
        _chk({(r.metric, r.applicable, r.reason) for r in self.applicability} == {(r.metric, r.applicable, r.reason) for r in self.checkpoint.applicability}, "生成检查点适用性与冻结证据不一致")
        return self

class ScenarioExecution(ArtifactModel):
    schema_version: str = EXECUTION_SCHEMA
    run_id: str
    scenario_id: str
    dataset: DatasetIdentity
    scenario_sha256: Sha256
    execution_sha256: Sha256
    status: str
    error: str | None = None
    session_ids: list[str]
    initial_state_sha256: Sha256
    initial_projection: BusinessProjection | None = None
    expected_event_ids: list[str]
    expected_checkpoint_ids: list[str]
    events: list[EventCapture]
    assertion_checkpoints: list[AssertionCheckpointEvidence] = Field(default_factory=list)
    generation_checkpoints: list[GenerationCheckpointEvidence] = Field(default_factory=list)
    retrieval: list[SearchStageRecord] = Field(default_factory=list)
    proposal_bindings: dict[str, ProposalBinding]
    generation_metrics: dict[str, list[str]] = Field(default_factory=dict)
    cancel_evidence: list[CancelEvidence] = Field(default_factory=list)
    context_gaps: list[ContextGap] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_execution(self) -> Self:
        _chk(self.schema_version == EXECUTION_SCHEMA, "执行结果版本不受支持")
        _chk(self.status in {"completed", "blocked", "failed"}, "执行状态必须为 completed、blocked 或 failed")
        if self.status == "completed":
            _chk(self.error is None, "完成执行不得携带错误依据")
            _chk(bool(self.session_ids), "完成执行必须保留会话标识")
            _chk(self.initial_projection is not None, "完成执行必须保留初始状态")
        else:
            _chk(self.error is not None, "失败或阻断执行必须保留错误依据")
        obs = [e.event_id for e in self.events]
        _chk(obs == self.expected_event_ids[: len(obs)], "执行事件顺序与冻结计划不一致")
        _chk(self.status != "completed" or obs == self.expected_event_ids, "完成执行的事件覆盖不完整")
        events = {e.event_id: e for e in self.events}
        _chk(len(events) == len(self.events), "执行结果事件 ID 不能重复")
        _chk(not any(e.scenario_id != self.scenario_id for e in self.events), "事件 scenario_id 与执行结果不一致")
        assertion_keys: set[tuple[str, str]] = set()
        for entry in self.assertion_checkpoints:
            key = (entry.event_id, entry.checkpoint_id)
            _chk(key not in assertion_keys, "断言检查点身份不能重复")
            assertion_keys.add(key)
            _chk(entry.event_id in events, "断言检查点事件不在执行结果中")
            if entry.evidence is not None:
                ids = dict(run_id=self.run_id, scenario_id=self.scenario_id, event_id=entry.event_id, checkpoint_id=entry.checkpoint_id)
                _require_execution_link(entry.evidence.checkpoint, **ids)
                _require_assertion_links(entry.evidence, **ids)
        gen_ids: set[str] = set()
        for entry in self.generation_checkpoints:
            _chk(entry.checkpoint_id not in gen_ids, "生成检查点身份不能重复")
            gen_ids.add(entry.checkpoint_id)
            event = events.get(entry.event_id)
            _chk(event is not None, "生成检查点事件不在执行结果中")
            if entry.checkpoint is not None:
                _require_execution_link(entry.checkpoint.checkpoint, run_id=self.run_id, scenario_id=self.scenario_id, event_id=entry.event_id, checkpoint_id=entry.checkpoint_id)
                b = entry.request_boundary
                _chk(b is not None and (b.session_id, b.run_id, b.request_entry_id) == (event.session_id, event.run_id, event.request_entry_id), "请求边界与执行事件不一致")
        _chk(gen_ids <= set(self.generation_metrics), "生成检查点不在冻结指标覆盖中")
        _chk(self.status != "completed" or set(self.generation_metrics) == gen_ids, "完成执行的生成指标覆盖不完整")
        for entry in self.generation_checkpoints:
            _chk(sorted(self.generation_metrics[entry.checkpoint_id]) == sorted(r.metric for r in entry.applicability), "生成指标与检查点适用性不一致")
        covered = {cid for _, cid in assertion_keys | {(e.event_id, e.checkpoint_id) for e in self.generation_checkpoints}}
        _chk(covered <= set(self.expected_checkpoint_ids), "执行检查点不在冻结计划中")
        _chk(self.status != "completed" or covered == set(self.expected_checkpoint_ids), "完成执行的检查点覆盖不完整")
        _chk(not any(r.run_id != self.run_id or r.scenario_id != self.scenario_id for r in self.retrieval), "检索记录身份与执行结果不一致")
        return self

class CoverageArtifact(ArtifactModel):
    expected_scenarios: int
    observed_scenarios: int
    expected_events: int
    observed_events: int
    expected_checkpoints: int
    observed_checkpoints: int
    expected_metrics: int
    observed_metrics: int
    succeeded_metrics: int = 0
    failed_metrics: int = 0
    not_applicable_metrics: int = 0
    unexecuted_metrics: int = 0
    context_gaps: int = 0
    missing: list[str] = Field(default_factory=list)
    missing_metrics: list[str] = Field(default_factory=list)

class RunSummary(ArtifactModel):
    run_id: str
    purpose: str
    dataset: dict[str, Any]
    identity: dict[str, Any]
    coverage: CoverageArtifact
    scenarios: list[str]
    blocked: list[str] = Field(default_factory=list)
    failed: list[str] = Field(default_factory=list)
    incomplete: list[str] = Field(default_factory=list)
    context_gaps: list[str] = Field(default_factory=list)
    started_at: str | None = None
    finished_at: str | None = None
    scoring_mode: ScoringMode = "ragas"
    protocol_version: str = RAGAS_PROTOCOL_VERSION

class ExternalScoringReadiness(ArtifactModel):
    checkpoint_id: str
    event_id: str | None = None
    status: Literal["ready", "no_generation_evidence", "missing"]
    error: str | None = None
    missing: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_entry(self) -> Self:
        if self.status == "missing":
            if not self.missing:
                raise ValueError("缺失的外部评分证据必须列出缺失项")
            return self
        if self.error is not None or self.missing:
            raise ValueError("未缺失的外部评分证据不得携带错误或缺失项")
        if self.event_id is None:
            raise ValueError("已观察的生成检查点必须保留事件身份")
        return self

class ExternalScenarioScoring(ArtifactModel):
    schema_version: str = EXTERNAL_SCORING_SCHEMA
    scoring_mode: Literal["external"] = "external"
    protocol_version: str = EXTERNAL_PROTOCOL_VERSION
    run_id: str
    scenario_id: str
    execution_sha256: Sha256
    execution_status: Literal["completed", "blocked", "failed"]
    blocked: str | None = None
    runner_error: str | None = None
    assertion_status: Literal["passed", "failed", "binding_error", "runner_error", "incomplete"]
    generation_scoring_status: Literal["pending_external", "incomplete"]
    applicability_status: Literal["awaiting_external_applicability"] = "awaiting_external_applicability"
    expected_event_ids: list[str]
    observed_event_ids: list[str]
    expected_checkpoint_ids: list[str]
    missing_assertion_checkpoint_ids: list[str] = Field(default_factory=list)
    assertions: list[AssertionCheckpointArtifact] = Field(default_factory=list)
    generation: list[ExternalScoringReadiness] = Field(default_factory=list)
    incomplete: list[str] = Field(default_factory=list)
    context_gaps: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_scoring(self) -> Self:
        _chk(self.schema_version == EXTERNAL_SCORING_SCHEMA, "外部评分结果版本不受支持")
        _chk(self.protocol_version == EXTERNAL_PROTOCOL_VERSION, "外部评分协议版本不受支持")
        _chk(self.execution_status != "completed" or (self.blocked is None and self.runner_error is None), "完成执行不得携带阻断或失败依据")
        _chk(self.execution_status != "blocked" or (self.blocked is not None and self.runner_error is None), "阻断执行必须仅保留阻断依据")
        _chk(self.execution_status != "failed" or (self.blocked is None and self.runner_error is not None), "失败执行必须仅保留失败依据")
        _chk(len({i.checkpoint_id for i in self.assertions}) == len(self.assertions), "断言检查点身份不能重复")
        _chk(len({i.checkpoint_id for i in self.generation}) == len(self.generation), "外部评分就绪检查点身份不能重复")
        expected_status = "incomplete" if self.has_missing_generation_evidence() else "pending_external"
        _chk(self.generation_scoring_status == expected_status, "存在缺失证据时生成评分状态必须为 incomplete" if expected_status == "incomplete" else "证据齐备时生成评分状态必须为待外部评分")
        return self

    def has_missing_generation_evidence(self) -> bool:
        return any(item.status == "missing" for item in self.generation)

class ExternalCoverageArtifact(ArtifactModel):
    expected_scenarios: int
    observed_scenarios: int
    expected_events: int
    observed_events: int
    expected_checkpoints: int
    observed_checkpoints: int
    assertions_passed: int
    assertions_failed: int
    assertions_binding_errors: int
    assertions_runner_errors: int
    generation_ready: int
    generation_missing: int
    context_gaps: int
    missing: list[str] = Field(default_factory=list)
    missing_assertion_checkpoints: list[str] = Field(default_factory=list)

class ExternalRunSummary(ArtifactModel):
    run_id: str
    purpose: str
    scoring_mode: Literal["external"] = "external"
    protocol_version: str = EXTERNAL_PROTOCOL_VERSION
    dataset: dict[str, Any]
    identity: dict[str, Any]
    coverage: ExternalCoverageArtifact
    scenarios: list[str]
    blocked: list[str] = Field(default_factory=list)
    failed: list[str] = Field(default_factory=list)
    incomplete: list[str] = Field(default_factory=list)
    context_gaps: list[str] = Field(default_factory=list)
    status: Literal["awaiting_external_scoring", "incomplete"]
    started_at: str | None = None
    finished_at: str | None = None

@dataclass
class ExternalScenarioOutcome:
    record: ExternalScenarioScoring
    execution: ScenarioExecution

class EvaluationRunOutput:
    def __init__(self, run_id: UUID, control) -> None:
        self.run_id, self.control = run_id, control
        self._lock = Lock()
        self.events: list[tuple[str, dict]] = []
        self.terminal: tuple[str, dict] | None = None
        self.closed = False

    def publish(self, name: str, data: dict) -> bool:
        with self._lock:
            self.events.append((name, data))
        return True

    def publish_terminal(self, name: str, data: dict) -> None:
        with self._lock:
            self.events.append((name, data))
            self.terminal = (name, data)

    def close_normal(self) -> None:
        self.closed = True

class EvaluationRunState(RunState):
    def __init__(self, session_id, *, run_id=None, budget_seconds=None) -> None:
        super().__init__(session_id, create_output=EvaluationRunOutput, budget_seconds=budget_seconds, run_id=run_id)

@dataclass
class RuntimeHandle:
    root: Path
    evaluation_run_id: str = ""
    scenario_id: str = ""
    database: Any = None
    session_repository: Any = None
    service: SessionService | None = None
    business_repository: Any = None
    business: BusinessService | None = None
    confirmations: ConfirmationService | None = None
    retrieval: ActionRetrievalRuntime | None = None
    executor: ThreadPoolExecutor | None = None
    steering: SteeringCoordinator | None = None
    call_recorder: EvaluationCallRecorder | None = None
    scope_token: Any = None
    event_id: str | None = None
    search_records: list[SearchStageRecord] = field(default_factory=list)
    search_lock: Lock = field(default_factory=Lock)

    @property
    def db_path(self) -> Path:
        return self.root / "fit-agent.db"

    async def open(self) -> None:
        self.scope_token = set_run_scope(f"evaluation:{self.evaluation_run_id}:{self.scenario_id}")
        reset_fault_closure()
        self.database = await open_database(self.db_path)
        self.session_repository = SqliteSessionRepository(self.database)
        self.service = SessionService(self.session_repository, project_root=self.root)
        await self.service.runs.recover_interrupted()
        self.business_repository = SqliteBusinessRepository(self.database)
        catalog = Catalog.load()
        self.retrieval = ActionRetrievalRuntime()
        self.business = BusinessService(
            self.business_repository, catalog, self.service.queries,
            ReplacementCoordinator(), self.retrieval, search_observer=self._observe_search,
        )
        self.service.attach_snapshots(self.business.proposals)
        self.confirmations = ConfirmationService(
            self.business_repository, self.service.queries,
            self.service.operations, self.service.entries, self.business,
        )
        await self.business_repository.recover_interrupted_saves()
        await self.business_repository.recover_interrupted_workout_saves()
        await self.business_repository.recover_interrupted_plan_saves()
        await self.confirmations.recover_interrupted()
        async with self.business_repository.transaction():
            await self.business_repository.replace_exercises(catalog.all())
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.steering = SteeringCoordinator(self.service, self.service.operations, self.service.runs)
        self.call_recorder = EvaluationCallRecorder(self.root / "model-calls")
        accepting_runs.set()

    async def close(self) -> None:
        if self.retrieval is not None:
            await self.retrieval.close()
        if self.executor is not None:
            self.executor.shutdown(wait=True)
        if self.database is not None:
            await self.database.close()
        for attr in ("database", "session_repository", "service", "business_repository", "business", "confirmations", "retrieval", "executor", "steering", "call_recorder"):
            setattr(self, attr, None)
        if self.scope_token is not None:
            reset_fault_closure()
            reset_run_scope(self.scope_token)
            self.scope_token = None

    async def projection(self, session_ids: Sequence[str]) -> BusinessProjection:
        return await read_business_projection_with_cancellations(self.business_repository, self.service.queries, session_ids)

    def _observe_search(self, observation: SearchObservation) -> None:
        if self.event_id is None or observation.tool_call_id is None:
            raise RuntimeError(f"检索观测缺少事件或工具调用身份: event={self.event_id} tool_call_id={observation.tool_call_id}")
        result, identity = observation.stage.rerank, observation.stage.rerank_identity
        if result is None:
            experiment, rerank_evidence = "rrf_baseline", None
        else:
            if identity is None:
                raise RuntimeError(f"检索观测缺少重排身份: {observation.tool_call_id}")
            experiment = "rerank"
            rerank_evidence = RerankEvidence(
                mode="rerank",
                identity={"model": identity.model, "endpoint": identity.endpoint, "text_version": identity.text_version},
                scored=[{"id": r.id, "rerank_score": r.rerank_score, "rrf_rank": r.rrf_rank} for r in result.scored],
                usage={"requests": result.usage.requests, "prompt_tokens": result.usage.prompt_tokens, "total_tokens": result.usage.total_tokens},
                request_id=result.request_id,
            )
        record = SearchStageRecord(
            sequence=len(self.search_records), run_id=self.evaluation_run_id, scenario_id=self.scenario_id,
            event_id=self.event_id, tool_call_id=observation.tool_call_id, index_collection=observation.collection,
            index_manifest_sha256=sha256_text(observation.manifest_json), index_manifest_json=observation.manifest_json,
            arguments=observation.arguments.model_dump(mode="json"),
            candidate_pool=[item.id for item in observation.stage.candidate_pool],
            final_model_input=[item.id for item in observation.stage.final_input],
            response_json=observation.stage.response.model_dump(mode="json"),
            scores=[float(item.score) for item in observation.stage.candidate_pool],
            threshold=None if THRESHOLD is None else float(THRESHOLD), experiment=experiment, rerank=rerank_evidence,
        )
        with self.search_lock:
            self.search_records.append(record)

def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)

def _write_json(path: Path, payload: Any) -> None:
    _write_text_atomic(path, json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2))

def _append_jsonl(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n")

def _write_json_rows(path: Path, rows: Sequence[Any]) -> None:
    _write_text_atomic(path, "".join(json.dumps(row if isinstance(row, dict) else row.model_dump(mode="json"), ensure_ascii=False, allow_nan=False) + "\n" for row in rows))

def _context_rows(captures: Sequence[EventCapture]) -> list[dict[str, Any]]:
    return [{"event_id": c.event_id, "tool_identity_map": c.tool_identity_map, "context_gaps": [g.model_dump(mode="json") for g in c.context_gaps]} for c in captures]

def _write_event_evidence(scenario_root: Path, captures: Sequence[EventCapture]) -> None:
    if captures:
        _write_json_rows(scenario_root / "events.jsonl", [c.model_dump(mode="json") for c in captures])
        _write_json_rows(scenario_root / "context.jsonl", _context_rows(captures))

def _frozen_scenario_payload(scenario: dict) -> dict:
    return {k: v for k, v in scenario.items() if not k.startswith("_")}

def frozen_scenario_sha256(scenario: dict) -> str:
    return sha256_text(canonical_json(_frozen_scenario_payload(scenario)))

def _dataset_identity(dataset: EvaluationDataset) -> DatasetIdentity:
    return DatasetIdentity(version=dataset.version, manifest_sha256=dataset.manifest_sha256, content_sha256=dataset.content_sha256, corpus_sha256=dataset.corpus_sha256)

def _execution_digest(execution: ScenarioExecution) -> str:
    payload = execution.model_dump(mode="json")
    payload.pop("execution_sha256", None)
    return sha256_text(canonical_json(payload))

def _seal_execution(execution: ScenarioExecution) -> ScenarioExecution:
    return execution.model_copy(update={"execution_sha256": _execution_digest(execution)})

def verify_execution_identity(
    execution: ScenarioExecution,
    *,
    expected_run_id: str | None = None,
    expected_scenario_id: str | None = None,
    expected_dataset: DatasetIdentity | None = None,
    expected_scenario_sha256: str | None = None,
) -> ScenarioExecution:
    checks = (
        (_execution_digest(execution) != execution.execution_sha256, "执行结果摘要不一致"),
        (expected_run_id is not None and execution.run_id != expected_run_id, "执行结果 run_id 不一致"),
        (expected_scenario_id is not None and execution.scenario_id != expected_scenario_id, "执行结果 scenario_id 不一致"),
        (expected_dataset is not None and execution.dataset != expected_dataset, "执行结果数据身份不一致"),
        (expected_scenario_sha256 is not None and execution.scenario_sha256 != expected_scenario_sha256, "执行结果场景身份不一致"),
    )
    for bad, msg in checks:
        if bad:
            raise ExecutionIdentityError(msg)
    return execution

def load_execution(path: Path, **expected: Any) -> ScenarioExecution:
    path = Path(path)
    if path.is_dir():
        path = path / EXECUTION_FILENAME
    try:
        execution = ScenarioExecution.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception as error:
        raise ExecutionIdentityError(f"执行结果无法解析: {type(error).__name__}: {error}") from error
    return verify_execution_identity(execution, **expected)

def write_scoring_result(execution: ScenarioExecution, artifact: ScenarioArtifact, *, path: Path) -> None:
    verify_execution_identity(execution)
    if (
        artifact.run_id != execution.run_id
        or artifact.scenario_id != execution.scenario_id
        or artifact.session_ids != execution.session_ids
        or [e.event_id for e in artifact.events] != [e.event_id for e in execution.events]
    ):
        raise ExecutionIdentityError("评分结果身份与执行结果不一致")
    path = Path(path)
    if path.exists():
        raise ScoringResultExists(f"评分产物已存在，拒绝覆盖: {path}")
    _write_json(path, artifact.model_dump(mode="json"))

def _failure_artifact(execution: ScenarioExecution, error_text: str) -> ScenarioArtifact:
    return ScenarioArtifact(
        run_id=execution.run_id, scenario_id=execution.scenario_id,
        session_ids=list(execution.session_ids), events=list(execution.events),
        assertions=[], generation=[], retrieval=list(execution.retrieval),
        proposal_bindings=dict(execution.proposal_bindings),
        generation_metrics=dict(execution.generation_metrics),
        cancel_evidence=list(execution.cancel_evidence),
        context_gaps=list(execution.context_gaps),
        runner_error=sanitize_error_text(error_text),
    )

def _blocked_artifact(execution: ScenarioExecution, error_text: str) -> ScenarioArtifact:
    return _failure_artifact(execution, error_text).model_copy(
        update={"blocked": sanitize_error_text(error_text), "runner_error": None}
    )

def select_scenarios(dataset: EvaluationDataset, scenario_ids: Sequence[str] | None) -> list[dict]:
    if scenario_ids is None:
        return list(dataset.scenarios)
    known = {s["scenario_id"]: s for s in dataset.scenarios}
    missing = sorted(sid for sid in scenario_ids if sid not in known)
    if missing:
        raise ScenarioError(f"未知 scenario_id: {missing}")
    if len(set(scenario_ids)) != len(scenario_ids):
        raise ScenarioError("scenario_id 不得重复")
    return [known[sid] for sid in scenario_ids]

def scenario_plan(scenario: dict) -> ScenarioPlan:
    checkpoints = {
        (row["checkpoint_id"], row["event_id"])
        for key in ("reference", "rubric", "assertions", "metric_applicability")
        for row in scenario[key]
    }
    generation_metrics: dict[str, list[str]] = {}
    for row in scenario["metric_applicability"]:
        if row["metric"] in {"faithfulness", "factual_correctness"}:
            generation_metrics.setdefault(row["checkpoint_id"], []).append(row["metric"])
    return ScenarioPlan(
        scenario_id=scenario["scenario_id"],
        event_ids=[e["event_id"] for e in scenario["events"]],
        checkpoint_ids=sorted({cid for cid, _ in checkpoints}),
        generation_checkpoint_ids=sorted(row["checkpoint_id"] for row in scenario["reference"]),
        generation_metrics={cid: sorted(set(ms)) for cid, ms in sorted(generation_metrics.items())},
        event_types={e["event_id"]: e["type"] for e in scenario["events"]},
        tags=list(scenario["tags"]),
    )

def build_execution_plan(dataset: EvaluationDataset, scenarios: Sequence[dict], run_id: str, scoring_mode: ScoringMode = "ragas") -> ExecutionPlan:
    plans = [scenario_plan(s) for s in scenarios]
    return ExecutionPlan(
        run_id=run_id, purpose="validation", dataset_version=dataset.version,
        dataset_manifest_sha256=dataset.manifest_sha256, dataset_content_sha256=dataset.content_sha256,
        scenarios=plans, expected_scenarios=len(plans),
        expected_events=sum(len(p.event_ids) for p in plans),
        expected_checkpoints=sum(len(p.checkpoint_ids) for p in plans),
        expected_metrics=sum(len(ms) for p in plans for ms in p.generation_metrics.values()),
        scoring_mode=scoring_mode, protocol_version=scoring_protocol(scoring_mode),
    )

def _git_output(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        check=True, capture_output=True, text=True, encoding="utf-8", timeout=30,
    ).stdout.strip()

def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def _source_digest() -> str:
    paths = [
        p for root in (BACKEND / "app", BACKEND / "evaluation", BACKEND / "skills")
        for p in root.rglob("*")
        if p.is_file() and p.suffix in {".py", ".md"} and "__pycache__" not in p.parts
    ] + [BACKEND / "pyproject.toml", BACKEND / "uv.lock"]
    return sha256_text("\n".join(f"{p.relative_to(BACKEND).as_posix()}:{_file_sha256(p)}" for p in sorted(paths)))

def code_identity() -> dict:
    commit = _git_output(BACKEND.parent, "rev-parse", "HEAD")
    status = _git_output(BACKEND.parent, "status", "--porcelain")
    lock = BACKEND / "uv.lock"
    if not lock.is_file():
        raise ScenarioError("缺少 backend/uv.lock，无法生成代码身份")
    return {
        "commit": commit, "dirty": bool(status),
        "lock_sha256": sha256_text(lock.read_text(encoding="utf-8")),
        "source_sha256": _source_digest(), "status_porcelain": status,
    }

def generation_identity(model) -> dict:
    return {"model": canonical_json(model_identity_summary(model)), "prompt_version": sha256_text(build_system_prompt())}

def retrieval_identity() -> dict:
    from app.application.business.retrieval_config import load_embedding_config
    from app.application.business.retrieval_index import RetrievalCorpus
    from app.application.business.retrieval_text import ENCODING_RULE_VERSION
    from evaluation.retrieval_support import query_vector_identity

    identity: dict[str, Any] = {"strategy": canonical_json(frozen_values()), "encoding_rule_version": ENCODING_RULE_VERSION}
    missing = []
    try:
        config = load_embedding_config()
        identity["model"] = canonical_json({"model": config.model, "dimensions": config.dimensions, "base_url": sanitize_endpoint(config.base_url)})
        identity["query_vector_identity"] = canonical_json(query_vector_identity(config, RetrievalCorpus.load()))
    except Exception as error:
        missing.append(f"retrieval:{type(error).__name__}")
    identity["missing"] = missing
    return identity

def executed_index_identity(records: Sequence[SearchStageRecord], retrieval: dict) -> None:
    distinct = {}
    for record in records:
        distinct.setdefault((record.index_collection, record.index_manifest_sha256), record)
    if not distinct:
        retrieval["missing"] = sorted(set(retrieval["missing"]) | {"retrieval_index_identity:未执行真实检索"})
        return
    if len(distinct) > 1:
        retrieval["index_conflict"] = canonical_json([{"collection": c, "manifest_sha256": m} for c, m in sorted(distinct)])
        retrieval["missing"] = sorted(set(retrieval["missing"]) | {"retrieval_index_identity:单次运行存在多个物理索引身份"})
        return
    record = next(iter(distinct.values()))
    manifest = json.loads(record.index_manifest_json)
    index_identity = {
        "collection": record.index_collection, "manifest_sha256": record.index_manifest_sha256,
        "build_id": str(manifest.get("build_id") or manifest.get("build") or record.index_collection),
        "compatibility": manifest.get("compatibility"),
    }
    retrieval["index"] = canonical_json(index_identity)
    if "query_vector_identity" in retrieval:
        retrieval["cache_identity"] = sha256_text(canonical_json({
            "query": json.loads(retrieval["query_vector_identity"]),
            "index_manifest_sha256": index_identity["manifest_sha256"],
        }))
    rerank_records = [item for item in records if item.rerank is not None]
    experiments = {item.experiment for item in records}
    if rerank_records:
        identities = {
            (i.rerank.identity.model, i.rerank.identity.endpoint, i.rerank.identity.text_version)
            for i in rerank_records if i.rerank is not None and i.rerank.identity is not None
        }
        if len(identities) > 1:
            retrieval["rerank_conflict"] = canonical_json([{"model": m, "endpoint": e, "text_version": v} for m, e, v in sorted(identities)])
            retrieval["missing"] = sorted(set(retrieval["missing"]) | {"retrieval_rerank_identity:单次运行存在多个重排身份"})
        elif identities:
            m, e, v = next(iter(identities))
            retrieval["rerank"] = canonical_json({"model": m, "endpoint": sha256_text(e), "text_version": v})
        if experiments != {"rerank"}:
            retrieval["missing"] = sorted(set(retrieval["missing"]) | {"retrieval_rerank_identity:重排与基线记录混合"})
    retrieval["experiment"] = "rerank" if experiments == {"rerank"} else "rrf_baseline"

def _retrieval_secret() -> str | None:
    value = os.environ.get("DASHSCOPE_API_KEY")
    return value if value and value.strip() else None

def _active_secrets(model) -> tuple[str, ...]:
    return tuple(s for s in (model.api_key, _retrieval_secret()) if s)

def _system_message(model, tools, now: int, content: str | None = None) -> SystemMessage:
    return SystemMessage(
        role="system", content=build_system_prompt() if content is None else content,
        tools_added=[tool.definition() for tool in tools.values()] + business_tool_declarations(), timestamp=now,
    )

async def _seed_initial_state(runtime: RuntimeHandle, state: dict, now: int) -> None:
    repository = runtime.business_repository
    if state["profile"] is not None:
        async with repository.transaction():
            await repository.save_profile(ProfileContent.model_validate(state["profile"]), 1, now)
    for plan in state["plans"]:
        await repository.insert_plan(PlanRecord.model_validate(plan))
    for workout in state["workouts"]:
        record = WorkoutRecord.model_validate(workout)
        if record.created_at != record.updated_at:
            raise ScenarioBlocked("", None, "冻结训练记录的创建与更新时间不一致，无法按生产首次写入语义装载")
        await repository.insert_workout(record.model_copy(update={"version": 1, "updated_at": record.created_at}))
        for version in range(2, record.version + 1):
            if not await repository.update_workout(record.id, version - 1, record.content, record.created_at):
                raise ScenarioBlocked("", None, f"训练记录版本装载失败: {record.id}->{version}")

def _verify_initial_projection(projection: BusinessProjection, state: dict) -> dict:
    if state["profile"] is None:
        if projection.profile is not None:
            raise ScenarioBlocked("", None, "冻结画像为空但隔离库存在画像记录")
    else:
        if projection.profile is None:
            raise ScenarioBlocked("", None, "冻结画像存在但隔离库缺少画像记录")
        if projection.profile.content != ProfileContent.model_validate(state["profile"]):
            raise ScenarioBlocked("", None, "初始画像内容与冻结状态不一致")
    def _verify_entry_list(items, frozen, check_fn, kind_label):
        by_id = {x.id: x for x in items}
        if set(by_id) != {x["id"] for x in frozen}:
            raise ScenarioBlocked("", None, f"初始{kind_label}集合与冻结状态不一致")
        for item in frozen:
            if not check_fn(by_id[item["id"]], item):
                raise ScenarioBlocked("", None, f"初始{kind_label}与冻结状态不一致: {item['id']}")

    _verify_entry_list(projection.plans, state["plans"], lambda r, i: r.is_current == i["is_current"] and r.created_at == i["created_at"] and r.content == PlanContent.model_validate(i["content"]), "计划")
    _verify_entry_list(projection.workouts, state["workouts"], lambda r, i: r.performed_on == i["performed_on"] and r.version == i["version"] and r.created_at == i["created_at"] and r.updated_at == i["updated_at"] and r.content == WorkoutContent.model_validate(i["content"]), "训练记录")
    return {
        "profile_version": None if projection.profile is None else projection.profile.version,
        "profile_present": projection.profile is not None,
        "plan_ids": [p.id for p in projection.plans],
        "workout_ids": [w.id for w in projection.workouts],
        "current_plan_id": next((p.id for p in projection.plans if p.is_current), None),
    }

async def _seed_prior_messages(runtime: RuntimeHandle, session_id: str, prior_messages: Sequence[dict], model, tools, now: int) -> None:
    if not prior_messages:
        return
    repo, queries = runtime.session_repository, runtime.service.queries
    async with repo.transaction():
        session = await queries.require_session(session_id)
        sys_entry = SessionMessageEntry(session_id=session_id, id=str(uuid4()), parent_id=None, run_id=None, type="message", messages=[_system_message(model, tools, now)], created_at=now)
        await repo.insert_entry(sys_entry)
        parent_id = sys_entry.id
        for item in prior_messages:
            role, content = item["role"], item["content"]
            if role == "user":
                msg = UserMessage(role="user", content=content, timestamp=now)
            elif role == "assistant":
                if model is None:
                    raise ScenarioBlocked("", None, "冻结历史包含助手消息但缺少真实模型配置")
                msg = AssistantMessage(
                    role="assistant", content=[TextContent(type="text", text=content)],
                    api=model.api, provider=model.provider, model=model.model,
                    usage=Usage(input=0, output=0, cache_read=0, cache_write=0, total_tokens=0),
                    stop_reason="stop", timestamp=now,
                )
            else:
                raise ScenarioBlocked("", None, f"未知历史角色: {role}")
            entry = SessionMessageEntry(session_id=session_id, id=str(uuid4()), parent_id=parent_id, run_id=None, type="message", messages=[msg], created_at=now)
            await repo.insert_entry(entry)
            parent_id = entry.id
        await set_leaf(repo, session, parent_id, now)

def _attachments_for_event(dataset: EvaluationDataset, asset_ids: Sequence[str], event_index: int) -> list[dict]:
    attachments = []
    for asset_id in asset_ids:
        path = dataset.assets[asset_id]
        expected = next(r["sha256"] for r in dataset.manifest["assets"] if r["asset_id"] == asset_id)
        if _file_sha256(path) != expected:
            raise ScenarioBlocked("", None, f"附件哈希不符: {asset_id}")
        attachment_id = str(uuid5(uuid.NAMESPACE_URL, f"fit-agent:evaluation:attachment:{dataset.version}:{asset_id}:{event_index}"))
        attachments.append({"kind": "upload", "attachment_id": attachment_id, "file_name": path.name, "data_base64": base64.b64encode(path.read_bytes()).decode("ascii")})
    return attachments

def _event_attachments(dataset: EvaluationDataset, scenario: dict, event: dict, index: int) -> list[dict]:
    asset_ids = list(event["attachments"])
    if index == 0 and not asset_ids:
        asset_ids = list(scenario["input"]["attachments"])
    return _attachments_for_event(dataset, asset_ids, index)

async def _run_message_event(
    runtime: RuntimeHandle, dataset: EvaluationDataset, scenario: dict, event: dict,
    event_index: int, session_id: str, session_ids: Sequence[str], now: int,
    *, model=None, file_tools=None, system_prompt: str | None = None, budget_seconds: float | None = None,
) -> EventCapture:
    before = await runtime.projection(session_ids)
    try:
        model = load_model_config() if model is None else model
    except ModelNotConfigured as error:
        raise ScenarioModelUnavailable(scenario["scenario_id"], event["event_id"], str(error)) from error
    secrets = _active_secrets(model)
    tools = create_file_tools(session_id, tmp_root=runtime.root / "tmp") if file_tools is None else file_tools
    operation_id = str(uuid4())
    request = SendRequest(text=event["content"] or "", attachments=_event_attachments(dataset, scenario, event, event_index))
    captured: dict[str, Any] = {}

    async def prepare():
        captured["secrets"] = secrets
        return model, tools, secrets, False

    async def accept(svc, accepted_tools, accepted_secrets):
        return await svc.accept_send(
            SendCommand(operation_id=operation_id, session_id=session_id, request=request),
            system_message=_system_message(model, accepted_tools, now, system_prompt),
            credentials=accepted_secrets, now=now,
        )

    sequence_start = len(runtime.call_recorder.records)

    def create_state(session_uuid, *, run_id=None, budget_seconds=budget_seconds):
        state = EvaluationRunState(session_uuid, run_id=run_id, budget_seconds=budget_seconds)
        state.observation_factory = lambda: EvaluationObserver(
            session_id=session_id, run_id=str(state.run_id),
            directory=runtime.root / "cache-observation",
            contains=CredentialFilter(captured["secrets"]).contains,
            recorder=runtime.call_recorder,
        )
        return state

    result = await admit_run(
        service=runtime.service, queries=runtime.service.queries, entries=runtime.service.entries,
        operations=runtime.service.operations, run_lifecycle=runtime.service.runs,
        session_id=session_id, operation_id=operation_id, origin="send", operation_request=request,
        credentials=lambda _session: secrets, prepare=prepare, accept=accept,
        coordinator=runtime.steering, business=runtime.business, executor=runtime.executor,
        trace_store=None, cloud_trace=None, create_state=create_state, create_events=_evaluation_events,
    )
    if result.state is None:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], "运行未创建")
    state = result.state
    await state.task
    after = await runtime.projection(session_ids)
    run = await runtime.service.queries.get_run(session_id, result.outcome.run.id)
    events = list(state.output.events)
    terminal_event, terminal_status = (None, "unknown")
    if state.output.terminal is not None:
        terminal_event, terminal_data = state.output.terminal
        terminal_status = str(terminal_data.get("status", terminal_event))
    message_end = _last_answer_message(events)
    answer_text = answer_message_id = answer_structured = None
    if message_end is not None:
        answer_message_id = message_end["entry_id"]
        entry = await runtime.service.queries.require_entry(session_id, answer_message_id)
        if not isinstance(entry, SessionMessageEntry):
            raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], "回答节点不是消息节点")
        message = entry.messages[0]
        if not isinstance(message, AssistantMessage):
            raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], "回答节点不是助手消息")
        answer_text, answer_structured = message_visible_text(message), structured_answer(message)
    return EventCapture(
        run_id=str(run.id), scenario_id=scenario["scenario_id"], event_id=event["event_id"],
        event_type="message", source_event_id=None, session_id=session_id,
        operation_id=operation_id, request_entry_id=run.request_entry_id,
        terminal_status=terminal_status, terminal_event=terminal_event,
        answer_text=answer_text, answer_message_id=answer_message_id, answer_structured=answer_structured,
        before=before, after=after, tool_calls=_tool_calls(events),
        model_calls=[_model_call(r) for r in runtime.call_recorder.records[sequence_start:]],
        error=None if run.status == "completed" else sanitize_error_text(f"{run.status}:{run.error_code or ''}:{run.error_message or ''}"),
    )

def _evaluation_events(publish, guard, parents, record_first_text):
    return _CollectingEvents(publish, guard, parents, record_first_text)

class _CollectingEvents:
    def __init__(self, publish, guard, parents, record_first_text) -> None:
        self._publish, self._guard, self._parents, self._record_first_text = publish, guard, parents, record_first_text

    def custom_message(self, entry) -> None:
        self._publish("custom_message", {"entry_id": entry.id, "parent_id": entry.parent_id, "run_id": entry.run_id, "created_at": entry.created_at})

    async def emit(self, event) -> None:
        kind = event["type"]
        if kind in {"message_start", "message_update", "message_end"}:
            message = event["message"]
            if any(isinstance(b, TextContent) and b.text.strip() for b in message.content):
                self._record_first_text()
            if kind == "message_end":
                mid = event["message_id"]
                self._publish(kind, {
                    "message_id": mid, "entry_id": mid, "parent_id": self._parents.get(mid),
                    "stop_reason": message.stop_reason, "content": message.model_dump(mode="json")["content"],
                })
        elif kind == "tool_start":
            self._publish(kind, {k: event[k] for k in ("tool_call_id", "name", "arguments")})
        elif kind == "tool_result":
            self._publish(kind, {"tool_call_id": event["tool_call_id"], "content": event["content"], "is_error": event["is_error"], "entry_id": event["message_id"], "parent_id": self._parents.get(event["message_id"])})
        elif kind == "tool_execution_end":
            self._publish(kind, {k: event[k] for k in ("tool_call_id", "name", "content", "is_error", "duration_ms")})
        elif kind in {"compaction_start", "compaction_end", "custom_message"}:
            self._publish(kind, dict(event))

    def tool_update(self, tool_call_id: str, tool_name: str, result) -> None:
        pass

def _last_answer_message(events: Sequence[tuple[str, dict]]) -> dict | None:
    return next((data for name, data in reversed(events) if name == "message_end" and data.get("stop_reason") == "stop"), None)

def _tool_calls(events: Sequence[tuple[str, dict]]) -> list[ToolCallCapture]:
    buckets: dict[str, dict[str, dict]] = {"tool_start": {}, "tool_execution_end": {}, "tool_result": {}}
    for name, data in events:
        if name in buckets and data.get("tool_call_id") is not None:
            buckets[name][data["tool_call_id"]] = data
    return [
        ToolCallCapture(
            tool_call_id=cid, tool_name=start["name"], arguments=start.get("arguments") or {},
            content=buckets["tool_execution_end"].get(cid, {}).get("content"),
            is_error=buckets["tool_execution_end"].get(cid, {}).get("is_error"),
            entry_id=buckets["tool_result"].get(cid, {}).get("entry_id"),
            parent_entry_id=buckets["tool_result"].get(cid, {}).get("parent_id"),
            duration_ms=buckets["tool_execution_end"].get(cid, {}).get("duration_ms"),
        )
        for cid, start in buckets["tool_start"].items()
    ]

def _model_call(r) -> ModelCallCapture:
    return ModelCallCapture(**{k: getattr(r, k) for k in ("sequence", "call_kind", "message_id", "compaction_id", "api", "provider", "model", "request_sha256", "request_path", "status", "input_tokens", "output_tokens")})

def _answer_call(runtime: RuntimeHandle, capture: EventCapture):
    if capture.answer_message_id is None:
        raise ScenarioBlocked(capture.scenario_id, capture.event_id, "缺少回答生成调用")
    matching = [r for r in runtime.call_recorder.records if r.message_id == capture.answer_message_id]
    successful = [r for r in matching if r.status == "stop"]
    chosen = successful[-1] if successful else (matching[-1] if matching else None)
    if chosen is None:
        raise ScenarioBlocked(capture.scenario_id, capture.event_id, "回答未关联真实模型请求")
    return chosen

def _answer_request(runtime: RuntimeHandle, capture: EventCapture) -> dict:
    return runtime.call_recorder.requests[_answer_call(runtime, capture).sequence]

async def _answer_nodes(runtime: RuntimeHandle, capture: EventCapture) -> RequestNodes:
    entry = await runtime.service.queries.require_entry(capture.session_id, capture.answer_message_id)
    if entry.parent_id is None:
        raise ContextMappingError("回答节点缺少父节点，无法定位请求投影边界")
    return await read_request_nodes(runtime.service.queries, capture.session_id, entry.parent_id)

def _entry_to_event(captures: Sequence[EventCapture]) -> dict[str, str]:
    return {c.request_entry_id: c.event_id for c in captures if c.request_entry_id is not None}

def _bindings_for_projection(runtime: RuntimeHandle, projection: BusinessProjection, entry_to_event: dict[str, str], operation_by_ref: dict[str, str]) -> dict[str, ProposalBinding]:
    return build_proposal_bindings(projection, entry_to_event, operation_by_ref)

def _binding_for(bindings: dict[str, ProposalBinding], reference: str) -> ProposalBinding:
    binding = bindings.get(reference)
    if binding is None:
        raise AssertionInputError(f"proposal_ref 缺少唯一真实绑定: {reference}")
    return binding

def _message_state_target(scenario: dict, event: dict, assertions: Sequence[dict]) -> EventTarget | None:
    transitions = [a for a in assertions if a["kind"] == "state_transition" and a["to_status"] == "invalidated" and a["event_id"] == event["event_id"]]
    if not transitions:
        return None
    kinds = {a["business_kind"] for a in transitions}
    if len(kinds) != 1:
        raise AssertionInputError("消息检查点的失效状态迁移目标不唯一")
    business_kind = next(iter(kinds))
    order = {row["event_id"]: i for i, row in enumerate(scenario["events"])}
    current = order[event["event_id"]]
    candidates = []
    for row in scenario["events"]:
        if row["type"] != "cancel" or row["target"] is None or order[row["event_id"]] <= current:
            continue
        source = row["source_event_id"]
        if source not in order or order[source] >= current:
            continue
        target = event_target_for(row)
        if target is None or target.business_kind != business_kind:
            continue
        if target.proposal_ref != f"{business_kind}-proposal-{source}":
            raise AssertionInputError("取消事件目标与触发提案不一致")
        candidates.append(target)
    if len(candidates) != 1:
        raise AssertionInputError("消息检查点的失效状态迁移缺少唯一后续取消事件目标")
    return candidates[0]

def _checkpoint_cancel_evidence(item: CancelEvidence, link: EvidenceLink) -> CancellationEvidence:
    return CancellationEvidence(
        checkpoint=link, session_id=item.session_id, assistant_run_id=item.run_id,
        request_entry_id=item.request_entry_id, source_entry_id=item.source_entry_id,
        result_entry_id=item.result_entry_id, tool_call_id=item.tool_call_id,
        business_kind=item.business_kind, proposal_id=item.proposal_id, result=item.result,
    )

def _event_identity(capture: EventCapture) -> EventIdentity | None:
    if capture.request_entry_id is None:
        return None
    return EventIdentity(session_id=capture.session_id, run_id=capture.run_id, request_entry_id=capture.request_entry_id)

async def _assertion_evidence(
    runtime: RuntimeHandle, scenario: dict, event: dict, capture: EventCapture,
    checkpoint_id: str, assertions: Sequence[dict], bindings: dict[str, ProposalBinding],
) -> AssertionEvidence:
    link = EvidenceLink(run_id=scenario["_evaluation_run_id"], scenario_id=scenario["scenario_id"], event_id=event["event_id"], checkpoint_id=checkpoint_id)
    references = {a["proposal_ref"] for a in assertions if "proposal_ref" in a}
    target = event_target_for(event)
    if target is None and event["type"] == "message":
        target = _message_state_target(scenario, event, assertions)
    if target is not None:
        references.add(target.proposal_ref)
    proposal_bindings = [_binding_for(bindings, ref) for ref in sorted(references)]
    if not proposal_bindings and capture.request_entry_id is not None and any(a["kind"] in ("equipment_restriction", "forbidden_exercise", "parameter_preserved") for a in assertions):
        proposal_bindings = [
            b for b in bindings.values()
            if any(p.business_kind == b.business_kind and p.proposal_id == b.proposal_id and p.request_entry_id == capture.request_entry_id for p in capture.after.proposals)
        ]
    profile_snapshots, plan_snapshots, workout_snapshots = [], [], []
    display_contents, business_contents = [], []
    snapshot_specs = {
        "profile": ("get_snapshot", ProfileSnapshotEvidence, profile_snapshots),
        "plan": ("get_plan_snapshot", PlanSnapshotEvidence, plan_snapshots),
        "workout": ("get_workout_snapshot", WorkoutSnapshotEvidence, workout_snapshots),
    }
    for binding in proposal_bindings:
        getter, cls, dest = snapshot_specs[binding.business_kind]
        snapshot = await getattr(runtime.business_repository, getter)(binding.proposal_id)
        if snapshot is not None:
            dest.append(cls(proposal_ref=binding.proposal_ref, checkpoint=link, snapshot=snapshot))
        if binding.display_entry_id is not None:
            entry = await runtime.service.queries.require_entry(capture.session_id, binding.display_entry_id)
            content, tool_call_id, tool_name = display_content_for(entry, binding.business_kind)
            display_contents.append(DisplayContentEvidence(
                proposal_ref=binding.proposal_ref, business_kind=binding.business_kind, checkpoint=link,
                display_entry_id=binding.display_entry_id, tool_call_id=tool_call_id, tool_name=tool_name, content=content,
            ))
    displayed_refs = {item.proposal_ref for item in display_contents}
    for binding, proposal in _relevant_contents(capture.after, capture, target, proposal_bindings):
        business_contents.append(BusinessContentEvidence(
            business_kind=binding.business_kind, source="display" if binding.proposal_ref in displayed_refs else "proposal",
            checkpoint=link, proposal_ref=binding.proposal_ref,
            payload=proposal_payload(proposal, binding.business_kind).model_dump(mode="json"),
        ))
    parameter_target = None
    parameter_refs = {a["proposal_ref"] for a in assertions if a["kind"] == "parameter_preserved" and "proposal_ref" in a}
    if parameter_refs:
        if len(parameter_refs) != 1:
            raise AssertionInputError("参数断言的 proposal_ref 不唯一")
        ref = next(iter(parameter_refs))
        parameter_target = next((i for i in business_contents if i.proposal_ref == ref), None)
    elif any(a["kind"] == "parameter_preserved" for a in assertions):
        if len(business_contents) != 1:
            raise AssertionInputError("参数断言缺少唯一目标业务内容")
        parameter_target = business_contents[0]
    context_evidence, tool_results, rankings = [], [], []
    if capture.answer_message_id is not None:
        call = _answer_call(runtime, capture)
        request = runtime.call_recorder.requests[call.sequence]
        request_nodes = await _answer_nodes(runtime, capture)
        current_entries = current_input_entry_ids(request_nodes.nodes, capture.run_id, capture.request_entry_id)
        mapping = context_items_from_request(request, api=call.api, session_id=capture.session_id, current_entry_ids=current_entries, nodes=request_nodes.nodes, tool_nodes=request_nodes.tool_nodes)
        capture.tool_identity_map = dict(mapping.tool_identity_map)
        capture.context_gaps = list(mapping.gaps)
        if mapping.ambiguous:
            raise ContextAmbiguousError("模型上下文存在无法按真实节点身份绑定的正文: " + "; ".join(g.reason for g in mapping.gaps if g.ambiguous))
        context_evidence = [ContextEvidence(checkpoint=link, item=item) for item in mapping.items]
        full_by_visible = tool_nodes_by_visible(request_nodes.tool_nodes, call.api)
        for item in mapping.items:
            if item.source != "tool_result":
                continue
            node = full_by_visible.get(item.tool_call_id)
            if node is None:
                raise ContextMappingError(f"工具结果缺少完整持久化正文: {item.tool_call_id}")
            tool_results.append(ToolResultEvidence(checkpoint=link, tool_call_id=item.tool_call_id, tool_name=item.tool_name, content=node.content))
            if item.tool_name == "search_exercises" and not item.truncated and not node.is_error:
                try:
                    search = search_evidence_from_tool(node.content, item.tool_call_id)
                except (ValueError, KeyError) as error:
                    raise ContextMappingError(f"检索证据无法构造: {item.tool_call_id}: {error}") from error
                rankings.append(RankingEvidence(checkpoint=link, tool_call_id=item.tool_call_id, tool_name=item.tool_name, search=search))
    cancel_evidence = []
    if capture.cancel_evidence is not None:
        cancel_evidence.append(_checkpoint_cancel_evidence(capture.cancel_evidence, link))
    elif event["type"] == "message" and capture.request_entry_id is not None:
        for item in await read_cancel_evidence(runtime.service.queries, [capture.session_id]):
            if (item.session_id, item.run_id, item.request_entry_id) == (capture.session_id, capture.run_id, capture.request_entry_id):
                cancel_evidence.append(_checkpoint_cancel_evidence(item, link))
    return AssertionEvidence(
        checkpoint=link, event_type=event["type"], event_target=target, event_identity=_event_identity(capture),
        before=capture.before, after=capture.after, proposal_bindings=proposal_bindings,
        profile_snapshots=profile_snapshots, plan_snapshots=plan_snapshots, workout_snapshots=workout_snapshots,
        display_contents=display_contents, business_contents=business_contents, parameter_target=parameter_target,
        context_evidence=context_evidence, tool_results=tool_results, rankings=rankings, cancel_evidence=cancel_evidence,
    )

def _relevant_contents(projection: BusinessProjection, capture: EventCapture, target, bindings: Sequence[ProposalBinding]) -> list[tuple[ProposalBinding, Any]]:
    def find(b: ProposalBinding):
        return next(p for p in projection.proposals if p.business_kind == b.business_kind and p.proposal_id == b.proposal_id)

    if target is not None:
        return [(b, find(b)) for b in bindings if b.proposal_ref == target.proposal_ref]
    if capture.event_type == "message" and capture.request_entry_id is not None:
        return [(b, find(b)) for b in bindings if find(b).request_entry_id == capture.request_entry_id]
    return []

def _assertion_error_artifact(checkpoint_id: str, event_id: str, error: AssertionInputError) -> AssertionCheckpointArtifact:
    msg = str(error)
    is_binding = "proposal_ref" in msg or "绑定" in msg
    return AssertionCheckpointArtifact(checkpoint_id=checkpoint_id, event_id=event_id, binding_error=msg if is_binding else None, runner_error=None if is_binding else msg)

async def _assertion_checkpoint_evidence(
    runtime: RuntimeHandle, dataset: EvaluationDataset, scenario: dict, event: dict,
    capture: EventCapture, bindings: dict[str, ProposalBinding],
) -> list[AssertionCheckpointEvidence]:
    grouped: dict[str, list[dict]] = {}
    for a in scenario["assertions"]:
        if a["event_id"] == event["event_id"]:
            grouped.setdefault(a["checkpoint_id"], []).append(a)
    entries = []
    for cid, assertions in grouped.items():
        defs = [dict(a) for a in assertions]
        try:
            evidence = await _assertion_evidence(runtime, scenario, event, capture, cid, assertions, bindings)
        except AssertionInputError as error:
            msg = str(error)
            is_binding = "proposal_ref" in msg or "绑定" in msg
            entries.append(AssertionCheckpointEvidence(checkpoint_id=cid, event_id=event["event_id"], assertions=defs, binding_error=msg if is_binding else None, runner_error=None if is_binding else msg))
        except ContextMappingError as error:
            entries.append(AssertionCheckpointEvidence(checkpoint_id=cid, event_id=event["event_id"], assertions=defs, runner_error=str(error)))
        else:
            entries.append(AssertionCheckpointEvidence(checkpoint_id=cid, event_id=event["event_id"], assertions=defs, evidence=evidence))
    return entries

def _evaluate_assertion_entry(entry: AssertionCheckpointEvidence) -> AssertionCheckpointArtifact:
    if entry.binding_error is not None:
        return AssertionCheckpointArtifact(checkpoint_id=entry.checkpoint_id, event_id=entry.event_id, binding_error=entry.binding_error)
    if entry.runner_error is not None:
        return AssertionCheckpointArtifact(checkpoint_id=entry.checkpoint_id, event_id=entry.event_id, runner_error=entry.runner_error)
    if entry.evidence is None:
        raise ExecutionIdentityError("断言检查点缺少可评分证据")
    try:
        outcomes = evaluate_checkpoint(entry.assertions, entry.evidence)
    except AssertionInputError as error:
        return _assertion_error_artifact(entry.checkpoint_id, entry.event_id, error)
    return AssertionCheckpointArtifact(checkpoint_id=entry.checkpoint_id, event_id=entry.event_id, outcomes=outcomes)

async def _evaluate_assertions(runtime: RuntimeHandle, dataset: EvaluationDataset, scenario: dict, event: dict, capture: EventCapture, bindings: dict[str, ProposalBinding]) -> list[AssertionCheckpointArtifact]:
    return [_evaluate_assertion_entry(e) for e in await _assertion_checkpoint_evidence(runtime, dataset, scenario, event, capture, bindings)]

def generation_reference(scenario: dict, checkpoint_id: str) -> GenerationReference:
    ref = next(i for i in scenario["reference"] if i["checkpoint_id"] == checkpoint_id)
    rubric = next(i for i in scenario["rubric"] if i["checkpoint_id"] == checkpoint_id)
    return GenerationReference(
        answer=ref["answer"],
        facts=[ReferenceFact(**{k: f[k] for k in ("fact_id", "text", "source", "asset_id")}) for f in ref["facts"]],
        must_include=list(rubric["must_include"]), allowed_variation=list(rubric["allowed_variation"]), forbidden_claims=list(rubric["forbidden_claims"]),
    )

def _current_input_text(items: Sequence[ContextItem], current_entry_ids: set[str]) -> str:
    return "\n\n".join(i.content for i in items if i.source in {"user_message", "attachment"} and i.message_entry_id in current_entry_ids)

def _frozen_generation_applicability(scenario: dict, checkpoint_id: str) -> list[MetricApplicability]:
    return [
        MetricApplicability(metric=r["metric"], applicable=r["applicable"], reason=r["reason"])
        for r in scenario["metric_applicability"]
        if r["checkpoint_id"] == checkpoint_id and r["metric"] in GENERATION_METRICS
    ]

async def _generation_checkpoint(runtime: RuntimeHandle, scenario: dict, event: dict, capture: EventCapture, checkpoint_id: str) -> tuple[GenerationCheckpoint, RequestBoundaryEvidence]:
    if capture.answer_text is None:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], "回答文本缺失，禁止填占位答案")
    call = _answer_call(runtime, capture)
    request = runtime.call_recorder.requests[call.sequence]
    try:
        request_nodes = await _answer_nodes(runtime, capture)
        current_ids = current_input_entry_ids(request_nodes.nodes, capture.run_id, capture.request_entry_id)
        mapping = context_items_from_request(request, api=call.api, session_id=capture.session_id, current_entry_ids=current_ids, nodes=request_nodes.nodes, tool_nodes=request_nodes.tool_nodes)
    except ContextMappingError as error:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], str(error)) from error
    capture.tool_identity_map = dict(mapping.tool_identity_map)
    seen = {(g.reason, g.message_entry_id, g.tool_call_id) for g in capture.context_gaps}
    for gap in mapping.gaps:
        key = (gap.reason, gap.message_entry_id, gap.tool_call_id)
        if key not in seen:
            capture.context_gaps.append(gap)
            seen.add(key)
    if mapping.ambiguous:
        raise ContextAmbiguousError("模型上下文存在无法按真实节点身份绑定的正文: " + "; ".join(g.reason for g in mapping.gaps if g.ambiguous))
    current_text = _current_input_text(mapping.items, current_ids)
    frozen_text = (event["content"] or "").strip()
    if frozen_text and frozen_text not in current_text:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], "真实请求的当前用户正文与冻结事件输入不一致", details={"event_content_sha256": sha256_text(frozen_text), "current_input_sha256": sha256_text(current_text)})
    if not current_text:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], "真实请求未包含当前输入的用户正文，禁止填占位答案")
    applicability = _frozen_generation_applicability(scenario, checkpoint_id)
    reference = generation_reference(scenario, checkpoint_id) if any(r.applicable for r in applicability) else None
    link = EvidenceLink(run_id=scenario["_evaluation_run_id"], scenario_id=scenario["scenario_id"], event_id=event["event_id"], checkpoint_id=checkpoint_id)
    boundary = RequestBoundaryEvidence(api=call.api, session_id=capture.session_id, run_id=capture.run_id, request_entry_id=capture.request_entry_id, nodes=request_nodes.nodes, tool_nodes=request_nodes.tool_nodes)
    return GenerationCheckpoint(
        checkpoint=link,
        user_input=UserInputEvidence(message=current_text, prior_messages=[{"role": r["role"], "content": r["content"]} for r in scenario["input"]["prior_messages"]]),
        answer=AnswerEvidence(visible_text=capture.answer_text, structured_snapshot=capture.answer_structured),
        model_input=ModelInputContext(items=mapping.items), reference=reference, applicability=applicability,
    ), boundary

async def _generation_checkpoint_evidence(runtime: RuntimeHandle, scenario: dict, event: dict, capture: EventCapture) -> list[GenerationCheckpointEvidence]:
    entries: list[GenerationCheckpointEvidence] = []
    covered: set[str] = set()
    for reference in scenario["reference"]:
        if reference["event_id"] != event["event_id"]:
            continue
        cid = reference["checkpoint_id"]
        applicability = _frozen_generation_applicability(scenario, cid)
        try:
            checkpoint, boundary = await _generation_checkpoint(runtime, scenario, event, capture, cid)
        except ContextAmbiguousError as error:
            entries.append(GenerationCheckpointEvidence(checkpoint_id=cid, event_id=event["event_id"], applicability=applicability, runner_error=sanitize_error_text(str(error))))
        else:
            entries.append(GenerationCheckpointEvidence(checkpoint_id=cid, event_id=event["event_id"], applicability=applicability, checkpoint=checkpoint, request_boundary=boundary))
        covered.add(cid)
    for row in scenario["metric_applicability"]:
        cid = row["checkpoint_id"]
        if row["event_id"] != event["event_id"] or row["metric"] not in GENERATION_METRICS or cid in covered:
            continue
        applicability = _frozen_generation_applicability(scenario, cid)
        if len(applicability) != len(GENERATION_METRICS):
            raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], f"检查点缺少生成指标适用性记录: {cid}")
        if any(i.applicable for i in applicability):
            raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], f"检查点声明生成指标适用但缺少 reference: {cid}")
        entries.append(GenerationCheckpointEvidence(checkpoint_id=cid, event_id=event["event_id"], applicability=applicability))
        covered.add(cid)
    return entries

def _not_applicable_generation(scenario: dict, event: dict, checkpoint_id: str) -> GenerationCheckpointArtifact:
    rows = [r for r in scenario["metric_applicability"] if r["checkpoint_id"] == checkpoint_id and r["metric"] in GENERATION_METRICS]
    if not rows:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], f"检查点缺少生成指标适用性记录: {checkpoint_id}")
    if any(r["applicable"] for r in rows):
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], f"检查点声明生成指标适用但缺少 reference: {checkpoint_id}")
    for row in rows:
        if not row["reason"]:
            raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], f"不适用指标缺少冻结原因: {checkpoint_id}/{row['metric']}")
    link = EvidenceLink(run_id=scenario["_evaluation_run_id"], scenario_id=scenario["scenario_id"], event_id=event["event_id"], checkpoint_id=checkpoint_id)
    return GenerationCheckpointArtifact(
        checkpoint_id=checkpoint_id, event_id=event["event_id"], checkpoint=None,
        result=CheckpointResult(checkpoint=link, outcomes=[MetricOutcome(metric=r["metric"], status="not_applicable", reason=r["reason"]) for r in rows]),
    )

def _score_assertion_entries(execution: ScenarioExecution) -> list[AssertionCheckpointArtifact]:
    return [_evaluate_assertion_entry(e) for e in execution.assertion_checkpoints]

def _not_applicable_generation_artifact(execution: ScenarioExecution, entry: GenerationCheckpointEvidence) -> GenerationCheckpointArtifact:
    link = EvidenceLink(run_id=execution.run_id, scenario_id=execution.scenario_id, event_id=entry.event_id, checkpoint_id=entry.checkpoint_id)
    return GenerationCheckpointArtifact(
        checkpoint_id=entry.checkpoint_id, event_id=entry.event_id, checkpoint=None,
        result=CheckpointResult(checkpoint=link, outcomes=[MetricOutcome(metric=r.metric, status="not_applicable", reason=r.reason) for r in entry.applicability]),
    )

async def _score_generation_entries(execution: ScenarioExecution, entries: Sequence[GenerationCheckpointEvidence], judge: JudgeConfig | None, timeout: float | None) -> list[GenerationCheckpointArtifact]:
    if not entries:
        return []
    applicable_entry = next((e for e in entries if e.checkpoint is not None and e.runner_error is None and any(r.applicable for r in e.applicability)), None)
    if applicable_entry is not None and judge is None:
        raise ScenarioModelUnavailable(execution.scenario_id, applicable_entry.event_id, "生成指标适用但缺少裁判配置")
    groups: dict[str, list[GenerationCheckpointEvidence]] = {}
    for entry in entries:
        groups.setdefault(entry.event_id, []).append(entry)
    artifacts = []
    for group in groups.values():
        artifacts.extend(await _score_generation_group(execution, group, judge, timeout))
    return artifacts

async def _score_generation_group(execution: ScenarioExecution, entries: Sequence[GenerationCheckpointEvidence], judge: JudgeConfig | None, timeout: float | None) -> list[GenerationCheckpointArtifact]:
    artifacts = []
    async with GenerationScoringSession(judge, timeout=timeout) as session:
        for entry in entries:
            if entry.runner_error is not None:
                artifacts.append(GenerationCheckpointArtifact(checkpoint_id=entry.checkpoint_id, event_id=entry.event_id, runner_error=entry.runner_error))
                continue
            if entry.checkpoint is None:
                artifacts.append(_not_applicable_generation_artifact(execution, entry))
                continue
            checkpoint = entry.checkpoint
            outcome_start, evidence_start = len(session.outcomes), len(session.evidence)
            try:
                result = await session.score(checkpoint)
                artifacts.append(GenerationCheckpointArtifact(
                    checkpoint_id=entry.checkpoint_id, event_id=entry.event_id, checkpoint=checkpoint, result=result,
                    evidence=list(session.evidence[evidence_start:]), attempts=_attempt_snapshots(session, checkpoint), request_boundary=entry.request_boundary,
                ))
            except Exception as error:
                by_metric = {r.metric: r for r in session.outcomes[outcome_start:]}
                attempt = session.current_attempt
                failed_metric = None if attempt is None or attempt.checkpoint.checkpoint != checkpoint.checkpoint else attempt.plan.metric
                if failed_metric is None:
                    failed_metric = next((r.metric for r in entry.applicability if r.applicable and r.metric not in by_metric), None)
                if failed_metric is not None:
                    by_metric[failed_metric] = failed_outcome(failed_metric, error)
                incomplete = []
                for row in entry.applicability:
                    if row.metric in by_metric:
                        continue
                    if row.applicable:
                        incomplete.append(row.metric)
                        by_metric[row.metric] = MetricOutcome(metric=row.metric, status="applicable")
                    else:
                        by_metric[row.metric] = MetricOutcome(metric=row.metric, status="not_applicable", reason=row.reason)
                produced = sorted(by_metric.values(), key=lambda r: ("faithfulness", "factual_correctness").index(r.metric))
                artifacts.append(GenerationCheckpointArtifact(
                    checkpoint_id=entry.checkpoint_id, event_id=entry.event_id, checkpoint=checkpoint,
                    result=CheckpointResult(checkpoint=checkpoint.checkpoint, outcomes=produced),
                    evidence=list(session.evidence[evidence_start:]), attempts=_attempt_snapshots(session, checkpoint),
                    request_boundary=entry.request_boundary, runner_error=f"{type(error).__name__}: {error}", incomplete_metrics=incomplete,
                ))
    return artifacts

async def score_execution(execution: ScenarioExecution, *, judge: JudgeConfig | None = None, judge_timeout: float | None = DEFAULT_JUDGE_TIMEOUT) -> ScenarioArtifact:
    verify_execution_identity(execution)
    return ScenarioArtifact(
        run_id=execution.run_id, scenario_id=execution.scenario_id,
        session_ids=list(execution.session_ids), events=list(execution.events),
        assertions=_score_assertion_entries(execution),
        generation=await _score_generation_entries(execution, execution.generation_checkpoints, judge, judge_timeout),
        retrieval=list(execution.retrieval), proposal_bindings=dict(execution.proposal_bindings),
        generation_metrics=dict(execution.generation_metrics), cancel_evidence=list(execution.cancel_evidence),
        context_gaps=list(execution.context_gaps),
        blocked=execution.error if execution.status == "blocked" else None,
        runner_error=execution.error if execution.status == "failed" else None,
    )

def scoring_protocol(scoring_mode: ScoringMode) -> str:
    try:
        return SCORING_PROTOCOLS[scoring_mode]
    except KeyError as error:
        raise ScenarioError(f"未知 scoring_mode: {scoring_mode!r}") from error

def _external_readiness(execution: ScenarioExecution) -> list[ExternalScoringReadiness]:
    entries = {e.checkpoint_id: e for e in execution.generation_checkpoints}
    readiness = []
    for cid in sorted(set(execution.generation_metrics) | set(entries)):
        entry = entries.get(cid)
        if entry is None:
            readiness.append(ExternalScoringReadiness(checkpoint_id=cid, status="missing", missing=["generation_checkpoint"]))
        elif entry.runner_error is not None:
            readiness.append(ExternalScoringReadiness(checkpoint_id=cid, event_id=entry.event_id, status="missing", error=entry.runner_error, missing=["generation_runner_error"]))
        elif entry.checkpoint is None:
            readiness.append(ExternalScoringReadiness(checkpoint_id=cid, event_id=entry.event_id, status="no_generation_evidence"))
        else:
            missing = (["request_boundary"] if entry.request_boundary is None else []) + ([] if entry.checkpoint.answer.visible_text.strip() else ["answer"])
            readiness.append(ExternalScoringReadiness(checkpoint_id=cid, event_id=entry.event_id, status="missing" if missing else "ready", missing=missing))
    return readiness

def assertion_statistics(assertions: Sequence[AssertionCheckpointArtifact]) -> dict[str, int]:
    outcomes = [o for c in assertions for o in c.outcomes]
    return {
        "passed": sum(1 for o in outcomes if o.passed),
        "failed": sum(1 for o in outcomes if not o.passed),
        "binding_errors": sum(1 for c in assertions if c.binding_error is not None),
        "runner_errors": sum(1 for c in assertions if c.runner_error is not None),
    }

def _external_assertion_status(assertions: Sequence[AssertionCheckpointArtifact], missing_checkpoint_ids: Sequence[str]) -> str:
    counts = assertion_statistics(assertions)
    for key, status in (("runner_errors", "runner_error"), ("binding_errors", "binding_error"), ("failed", "failed")):
        if counts[key]:
            return status
    return "incomplete" if missing_checkpoint_ids else "passed"

def _external_incomplete_items(assertions: Sequence[AssertionCheckpointArtifact], readiness: Sequence[ExternalScoringReadiness], assertion_gaps: Sequence[tuple[str, str, str]]) -> list[str]:
    items = []
    for c in assertions:
        if c.binding_error is not None:
            items.append(f"{c.event_id}/{c.checkpoint_id}:binding_error")
        if c.runner_error is not None:
            items.append(f"{c.event_id}/{c.checkpoint_id}:runner_error")
        items.extend(f"{c.event_id}/{c.checkpoint_id}:assertion_failed:{o.kind}:{i}" for i, o in enumerate(c.outcomes) if not o.passed)
    items.extend(f"{eid}/{cid}:{reason}" for eid, cid, reason in assertion_gaps)
    for e in readiness:
        if e.status == "missing":
            suffix = f":{','.join(e.missing)}" if e.missing else ""
            items.append(f"{e.checkpoint_id}:generation_evidence_missing{suffix}")
    return items

def expected_assertion_definitions(assertions: Sequence[dict[str, Any]]) -> dict[tuple[str, str], tuple[str, ...]]:
    grouped: dict[tuple[str, str], list[str]] = {}
    for row in assertions:
        p = parse_assertion(row)
        grouped.setdefault((p.event_id, p.checkpoint_id), []).append(p.kind)
    return {k: tuple(sorted(v)) for k, v in grouped.items()}

def score_execution_external(execution: ScenarioExecution, assertions: Sequence[dict[str, Any]]) -> ExternalScenarioScoring:
    verify_execution_identity(execution)
    expected = expected_assertion_definitions(assertions)
    unknown = {cid for _, cid in expected if cid not in set(execution.expected_checkpoint_ids)}
    if unknown:
        raise ExecutionIdentityError(f"冻结断言不在执行检查点计划中: {sorted(unknown)}")
    observed = {(e.event_id, e.checkpoint_id): tuple(sorted(parse_assertion(r).kind for r in e.assertions)) for e in execution.assertion_checkpoints}
    gaps = sorted(
        (eid, cid, "assertion_missing" if (eid, cid) not in observed else "assertion_definition_mismatch")
        for (eid, cid), kinds in expected.items() if observed.get((eid, cid)) != kinds
    )
    missing_ids = sorted({cid for _, cid, _ in gaps})
    artifacts = _score_assertion_entries(execution)
    readiness = _external_readiness(execution)
    return ExternalScenarioScoring(
        run_id=execution.run_id, scenario_id=execution.scenario_id, execution_sha256=execution.execution_sha256,
        execution_status=execution.status,
        blocked=execution.error if execution.status == "blocked" else None,
        runner_error=execution.error if execution.status == "failed" else None,
        assertion_status=_external_assertion_status(artifacts, missing_ids),
        generation_scoring_status="incomplete" if any(i.status == "missing" for i in readiness) else "pending_external",
        expected_event_ids=list(execution.expected_event_ids), observed_event_ids=[e.event_id for e in execution.events],
        expected_checkpoint_ids=list(execution.expected_checkpoint_ids), missing_assertion_checkpoint_ids=missing_ids,
        assertions=artifacts, generation=readiness, incomplete=_external_incomplete_items(artifacts, readiness, gaps),
        context_gaps=[g.reason for g in execution.context_gaps],
    )

def write_external_scoring_result(execution: ScenarioExecution, record: ExternalScenarioScoring, *, path: Path) -> None:
    verify_execution_identity(execution)
    if (record.run_id, record.scenario_id, record.execution_sha256) != (execution.run_id, execution.scenario_id, execution.execution_sha256):
        raise ExecutionIdentityError("外部评分结果身份与执行结果不一致")
    path = Path(path)
    if path.exists():
        raise ScoringResultExists(f"外部评分产物已存在，拒绝覆盖: {path}")
    _write_json(path, record.model_dump(mode="json"))

def load_external_scoring(path: Path, *, expected_execution_sha256: str | None = None) -> ExternalScenarioScoring:
    path = Path(path)
    if path.is_dir():
        path = path / EXTERNAL_SCORING_FILENAME
    record = ExternalScenarioScoring.model_validate_json(path.read_text(encoding="utf-8"))
    if expected_execution_sha256 is not None and record.execution_sha256 != expected_execution_sha256:
        raise ExecutionIdentityError("外部评分结果与执行摘要不一致")
    return record

def _attempt_snapshots(session, checkpoint) -> list[ScoringAttemptSnapshot]:
    snapshots = []
    for attempt in session.attempts:
        if attempt.checkpoint.checkpoint == checkpoint.checkpoint:
            try:
                snapshots.append(attempt.snapshot())
            except Exception:
                continue
    return snapshots

def _judge_config() -> tuple[JudgeConfig, float]:
    return JudgeConfig.from_model_config(load_model_config()), DEFAULT_JUDGE_TIMEOUT

async def _run_confirm_event(
    runtime: RuntimeHandle, scenario: dict, event: dict, session_id: str, session_ids: Sequence[str],
    bindings: dict[str, ProposalBinding], operation_by_ref: dict[str, str], repeated: set[str], now: int,
    model: ModelConfig | None = None,
) -> EventCapture:
    before = await runtime.projection(session_ids)
    ref = event["target"]["proposal_ref"]
    try:
        binding = _binding_for(bindings, ref)
    except AssertionInputError as error:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], str(error)) from error
    if binding.display_entry_id is None:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], f"确认目标缺少展示绑定: {ref}")
    op_id = str(uuid5(uuid.NAMESPACE_URL, f"fit-agent:evaluation:{scenario['_evaluation_run_id']}:{scenario['scenario_id']}:confirm:{ref}"))
    reused = ref in repeated
    repeated.add(ref)
    req = SaveConfirmationRequest(operation_id=op_id, business_kind=binding.business_kind, proposal_id=binding.proposal_id, display_entry_id=binding.display_entry_id)
    try:
        secrets = _active_secrets(model if model is not None else load_model_config())
    except Exception:
        secrets = ()
    op = await runtime.confirmations.confirm(session_id, req, trace_store=None, contains=CredentialFilter(secrets).contains, now=now)
    operation_by_ref[ref] = op.operation_id
    return EventCapture(
        run_id=op.confirmation_entry_id, scenario_id=scenario["scenario_id"], event_id=event["event_id"],
        event_type="confirm", source_event_id=event["source_event_id"], session_id=session_id,
        operation_id=op_id, request_entry_id=op.confirmation_entry_id, terminal_status=op.status, terminal_event=None,
        before=before, after=await runtime.projection(session_ids), operation_id_reused=reused,
        error=None if op.status != "failed" or op.error is None else op.error.model_dump_json(),
    )

def _proposal_status(projection: BusinessProjection, business_kind: str, proposal_id: str) -> str | None:
    return next((p.status for p in projection.proposals if p.business_kind == business_kind and p.proposal_id == proposal_id), None)

def _cancel_driving_capture(captures: Sequence[EventCapture], evidence: CancelEvidence) -> EventCapture | None:
    same = [c for c in captures if c.session_id == evidence.session_id and c.run_id == evidence.run_id]
    return (
        next((c for c in same if any(call.tool_call_id == evidence.tool_call_id for call in c.tool_calls)), None)
        or next((c for c in same if c.request_entry_id == evidence.request_entry_id), None)
    )

async def _run_cancel_event(
    runtime: RuntimeHandle, scenario: dict, event: dict, session_id: str, session_ids: Sequence[str],
    bindings: dict[str, ProposalBinding], captures: Sequence[EventCapture],
) -> EventCapture:
    before = await runtime.projection(session_ids)
    try:
        binding = _binding_for(bindings, event["target"]["proposal_ref"])
    except AssertionInputError as error:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], str(error)) from error
    matches = [i for i in await read_cancel_evidence(runtime.service.queries, session_ids) if (i.business_kind, i.proposal_id) == (binding.business_kind, binding.proposal_id)]
    if not matches:
        raise ScenarioBlocked(
            scenario["scenario_id"], event["event_id"],
            "冻结 cancel 事件缺少成功的 cancel_pending_proposal 工具结果；单独 invalidated 状态只作为状态事实，不作为取消成功证据。",
            details={"before_status": _proposal_status(before, binding.business_kind, binding.proposal_id)},
        )
    if len(matches) > 1:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], "同一提案存在多个成功取消工具结果，无法唯一绑定取消证据。", details={"tool_call_ids": [i.tool_call_id for i in matches]})
    evidence = matches[0]
    driving = _cancel_driving_capture(captures, evidence)
    if driving is None:
        raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], "取消证据无法关联到真实消息事件。", details=evidence.model_dump(mode="json"))
    return EventCapture(
        run_id=evidence.run_id, scenario_id=scenario["scenario_id"], event_id=event["event_id"],
        event_type="cancel", source_event_id=event["source_event_id"], session_id=evidence.session_id,
        operation_id=None, request_entry_id=evidence.request_entry_id, terminal_status="completed", terminal_event=None,
        before=before, after=await runtime.projection(session_ids), cancel_evidence=evidence, driving_event_id=driving.event_id,
    )

async def _run_session_switch(runtime: RuntimeHandle, scenario: dict, event: dict, session_ids: list[str]) -> tuple[EventCapture, str]:
    before = await runtime.projection(session_ids)
    new_session_id = str(uuid4())
    await runtime.service.create_session_result(new_session_id, f"{scenario['scenario_id']}-{event['event_id']}", credentials=())
    session_ids.append(new_session_id)
    return EventCapture(
        run_id=new_session_id, scenario_id=scenario["scenario_id"], event_id=event["event_id"],
        event_type="session_switch", source_event_id=None, session_id=new_session_id,
        operation_id=None, request_entry_id=None, terminal_status="completed", terminal_event=None,
        before=before, after=await runtime.projection(session_ids),
    ), new_session_id

async def _run_restart_event(runtime: RuntimeHandle, scenario: dict, event: dict, session_id: str, session_ids: Sequence[str]) -> EventCapture:
    before = await runtime.projection(session_ids)
    await runtime.close()
    await runtime.open()
    return EventCapture(
        run_id=str(uuid4()), scenario_id=scenario["scenario_id"], event_id=event["event_id"],
        event_type="restart", source_event_id=None, session_id=session_id,
        operation_id=None, request_entry_id=None, terminal_status="completed", terminal_event=None,
        before=before, after=await runtime.projection(session_ids),
    )

def _observed_checkpoints(assertions: Sequence[AssertionCheckpointArtifact], generation: Sequence[GenerationCheckpointArtifact]) -> int:
    return len({(i.event_id, i.checkpoint_id) for i in assertions if i.outcomes} | {(i.event_id, i.checkpoint_id) for i in generation if i.result is not None})

def _execution_checkpoint_count(assertions: Sequence[AssertionCheckpointEvidence], generation: Sequence[GenerationCheckpointEvidence]) -> int:
    return len({(e.event_id, e.checkpoint_id) for e in assertions if e.evidence is not None} | {(e.event_id, e.checkpoint_id) for e in generation if e.checkpoint is not None})

def _external_observed_checkpoints(execution: ScenarioExecution) -> int:
    return len({(e.event_id, e.checkpoint_id) for e in execution.assertion_checkpoints} | {(e.event_id, e.checkpoint_id) for e in execution.generation_checkpoints})

async def _partial_artifact(
    runtime: RuntimeHandle, scenario: dict, *, run_id: str, captures: Sequence[EventCapture],
    assertions: Sequence[AssertionCheckpointArtifact], generation: Sequence[GenerationCheckpointArtifact],
    bindings: dict[str, ProposalBinding], retrieval: Sequence[SearchStageRecord], error: Exception,
) -> ScenarioArtifact:
    blocked = isinstance(error, ScenarioBlocked)
    cancel_evidence = await read_cancel_evidence(runtime.service.queries, scenario["_session_ids"]) if runtime.service is not None else []
    return ScenarioArtifact(
        run_id=run_id, scenario_id=scenario["scenario_id"], purpose="validation", session_ids=list(scenario["_session_ids"]),
        events=list(captures), assertions=list(assertions), generation=list(generation), retrieval=list(retrieval),
        proposal_bindings=dict(bindings), generation_metrics=scenario_plan(scenario).generation_metrics,
        cancel_evidence=cancel_evidence, context_gaps=[g for c in captures for g in c.context_gaps],
        blocked=sanitize_error_text(str(error)) if blocked else None,
        runner_error=None if blocked else sanitize_error_text(f"{type(error).__name__}: {error}"),
    )

def _require_execution_config(
    scenario: dict, *, enable_model: bool, judge: JudgeConfig | None, judge_timeout: float | None,
    scoring_mode: ScoringMode = "ragas", model: ModelConfig | None = None,
) -> None:
    if not enable_model:
        raise ScenarioModelUnavailable(scenario["scenario_id"], None, "未显式启用真实模型调用")
    needs_model = any(e["type"] == "message" for e in scenario["events"]) or any(r["role"] == "assistant" for r in scenario["input"]["prior_messages"])
    model_available = True
    if needs_model and model is None:
        try:
            load_model_config()
        except ModelNotConfigured:
            model_available = False
    if scoring_mode == "external":
        return
    applicable = any(r["applicable"] for r in scenario["metric_applicability"] if r["metric"] in GENERATION_METRICS)
    if applicable and model_available:
        if judge is None:
            raise ScenarioModelUnavailable(scenario["scenario_id"], None, "生成指标适用但缺少裁判配置")
        validate_timeout(judge_timeout)

def require_current_scenario_dataset(dataset: EvaluationDataset) -> None:
    if dataset.version != "rebuild-v6":
        raise DatasetError("当前业务场景执行要求 rebuild-v6")

def require_frozen_scenario(dataset: EvaluationDataset, scenario: dict) -> None:
    require_current_scenario_dataset(dataset)
    registered = next((i for i in dataset.scenarios if i["scenario_id"] == scenario["scenario_id"]), None)
    if registered is None or frozen_scenario_sha256(scenario) != frozen_scenario_sha256(registered):
        raise DatasetError("场景身份或内容与批准数据不一致")
    if scenario_digest(scenario, dataset.attachment_hashes(scenario)) != registered["review"]["content_sha256"]:
        raise DatasetError("场景或附件摘要与批准数据不一致")

async def execute_scenario(dataset: EvaluationDataset, scenario: dict, *, run_id: str, root: Path, enable_model: bool, model: ModelConfig | None = None) -> ScenarioExecution:
    require_frozen_scenario(dataset, scenario)
    return await _execute_scenario(dataset, scenario, run_id=run_id, root=root, enable_model=enable_model, model=model)

async def _execute_scenario(dataset: EvaluationDataset, scenario: dict, *, run_id: str, root: Path, enable_model: bool, model: ModelConfig | None = None) -> ScenarioExecution:
    if not enable_model:
        raise ScenarioModelUnavailable(scenario["scenario_id"], None, "未显式启用真实模型调用")
    scenario_sha256 = frozen_scenario_sha256(scenario)
    scenario = dict(scenario, _evaluation_run_id=run_id, _session_ids=[], _captures=[])
    plan = scenario_plan(scenario)
    scenario_root = root / scenario["scenario_id"]
    scenario_root.mkdir(parents=True, exist_ok=False)
    runtime = RuntimeHandle(root=scenario_root, evaluation_run_id=run_id, scenario_id=scenario["scenario_id"])
    initial_now = parse_timestamp(scenario["initial_state"]["now"])
    captures: list[EventCapture] = []
    assertion_entries: list[AssertionCheckpointEvidence] = []
    generation_entries: list[GenerationCheckpointEvidence] = []
    retrieval_records: list[SearchStageRecord] = []
    bindings: dict[str, ProposalBinding] = {}
    initial_projection: BusinessProjection | None = None
    flushed_searches = 0

    def collect_search_records() -> None:
        nonlocal flushed_searches
        for record in runtime.search_records[flushed_searches:]:
            _append_jsonl(scenario_root / "retrieval.jsonl", record.model_dump(mode="json"))
            retrieval_records.append(record)
        flushed_searches = len(runtime.search_records)

    async def finish(status: str, error: str | None) -> ScenarioExecution:
        cancel_evidence = await read_cancel_evidence(runtime.service.queries, scenario["_session_ids"]) if runtime.service is not None else []
        execution = _seal_execution(ScenarioExecution(
            run_id=run_id, scenario_id=scenario["scenario_id"], dataset=_dataset_identity(dataset),
            scenario_sha256=scenario_sha256, execution_sha256="0" * 64, status=status, error=error,
            session_ids=list(scenario["_session_ids"]), initial_state_sha256=sha256_text(canonical_json(scenario["initial_state"])),
            initial_projection=initial_projection, expected_event_ids=list(plan.event_ids), expected_checkpoint_ids=list(plan.checkpoint_ids),
            events=list(captures), assertion_checkpoints=list(assertion_entries), generation_checkpoints=list(generation_entries),
            retrieval=list(retrieval_records), proposal_bindings=dict(bindings), generation_metrics=dict(plan.generation_metrics),
            cancel_evidence=cancel_evidence, context_gaps=[g for c in captures for g in c.context_gaps],
        ))
        _write_event_evidence(scenario_root, captures)
        _write_json(scenario_root / EXECUTION_FILENAME, execution.model_dump(mode="json"))
        return execution

    try:
        await runtime.open()
        session_id = str(uuid4())
        await runtime.service.create_session_result(session_id, scenario["scenario_id"], credentials=())
        scenario["_session_ids"].append(session_id)
        await _seed_initial_state(runtime, scenario["initial_state"], initial_now)
        initial_projection = await runtime.projection(scenario["_session_ids"])
        verified = _verify_initial_projection(initial_projection, scenario["initial_state"])
        _write_json(scenario_root / "initial-state.json", {"scenario_id": scenario["scenario_id"], "initial_state": scenario["initial_state"], "projection": initial_projection.model_dump(mode="json"), "verified": verified})
        prior_messages = scenario["input"]["prior_messages"]
        needs_model = any(e["type"] == "message" for e in scenario["events"]) or any(r["role"] == "assistant" for r in prior_messages)
        if needs_model and model is None:
            try:
                model = load_model_config()
            except ModelNotConfigured as error:
                raise ScenarioModelUnavailable(scenario["scenario_id"], None, str(error)) from error
        await _seed_prior_messages(runtime, session_id, prior_messages, model, create_file_tools(session_id, tmp_root=scenario_root / "tmp"), initial_now)
        operation_by_ref: dict[str, str] = {}
        repeated_confirms: set[str] = set()
        entry_to_event = _entry_to_event(captures)
        bindings = _bindings_for_projection(runtime, await runtime.projection(scenario["_session_ids"]), entry_to_event, operation_by_ref)
        for index, event in enumerate(scenario["events"]):
            event_type = event["type"]
            if event_type not in EVENT_TYPES:
                raise ScenarioBlocked(scenario["scenario_id"], event["event_id"], "未知事件类型")
            runtime.event_id = event["event_id"]
            if event_type == "message":
                capture = await _run_message_event(runtime, dataset, scenario, event, index, session_id, scenario["_session_ids"], initial_now + index, model=model)
                entry_to_event[capture.request_entry_id] = event["event_id"]
            elif event_type == "confirm":
                bindings = _bindings_for_projection(runtime, await runtime.projection(scenario["_session_ids"]), entry_to_event, operation_by_ref)
                capture = await _run_confirm_event(runtime, scenario, event, session_id, scenario["_session_ids"], bindings, operation_by_ref, repeated_confirms, initial_now + index, model=model)
            elif event_type == "cancel":
                bindings = _bindings_for_projection(runtime, await runtime.projection(scenario["_session_ids"]), entry_to_event, operation_by_ref)
                capture = await _run_cancel_event(runtime, scenario, event, session_id, scenario["_session_ids"], bindings, captures)
            elif event_type == "session_switch":
                capture, session_id = await _run_session_switch(runtime, scenario, event, scenario["_session_ids"])
            else:
                capture = await _run_restart_event(runtime, scenario, event, session_id, scenario["_session_ids"])
            captures.append(capture)
            scenario["_captures"] = captures
            _append_jsonl(scenario_root / "events.jsonl", capture.model_dump(mode="json"))
            _append_jsonl(scenario_root / "context.jsonl", _context_rows([capture])[0])
            collect_search_records()
            runtime.event_id = None
            bindings = _bindings_for_projection(runtime, await runtime.projection(scenario["_session_ids"]), entry_to_event, operation_by_ref)
            for entry in await _assertion_checkpoint_evidence(runtime, dataset, scenario, event, capture, bindings):
                assertion_entries.append(entry)
                _append_jsonl(scenario_root / "assertion-evidence.jsonl", entry.model_dump(mode="json"))
            for entry in await _generation_checkpoint_evidence(runtime, scenario, event, capture):
                generation_entries.append(entry)
                _append_jsonl(scenario_root / "generation-input.jsonl", entry.model_dump(mode="json"))
            _write_event_evidence(scenario_root, captures)
        return await finish("completed", None)
    except ScenarioError as error:
        error.execution = await finish("blocked", sanitize_error_text(str(error)))
        error.observed_events = len(captures)
        error.observed_checkpoints = _execution_checkpoint_count(assertion_entries, generation_entries)
        error.context_gaps = [f"{scenario['scenario_id']}:{g.reason}" for c in captures for g in c.context_gaps]
        raise
    except Exception as error:
        error.execution = await finish("failed", sanitize_error_text(f"{type(error).__name__}: {error}"))
        raise
    finally:
        await runtime.close()

def _write_jsonl(path: Path, rows: Sequence[ArtifactModel]) -> None:
    _write_json_rows(path, rows)

def _write_scoring_jsonl(scenario_root: Path, artifact: ScenarioArtifact) -> None:
    if artifact.assertions:
        _write_jsonl(scenario_root / "assertions.jsonl", artifact.assertions)
    if artifact.generation:
        _write_jsonl(scenario_root / "generation.jsonl", artifact.generation)

def _write_external_evidence(scenario_root: Path, record: ExternalScenarioScoring) -> None:
    _write_json(scenario_root / EXTERNAL_SCORING_FILENAME, record.model_dump(mode="json"))
    if record.assertions:
        _write_jsonl(scenario_root / "assertions.jsonl", record.assertions)

def _external_error_document(error: Exception, outcome: ExternalScenarioOutcome) -> dict[str, Any]:
    ex = outcome.execution
    return {
        "scenario_id": ex.scenario_id, "error_type": type(error).__name__, "reason": sanitize_error_text(str(error)),
        "details": getattr(error, "details", None), "scoring_mode": "external", "protocol_version": EXTERNAL_PROTOCOL_VERSION,
        "execution_status": outcome.record.execution_status, "assertion_status": outcome.record.assertion_status,
        "generation_scoring_status": outcome.record.generation_scoring_status,
        "observed_events": len(ex.events), "observed_checkpoints": _external_observed_checkpoints(ex),
        "incomplete": outcome.record.incomplete,
    }

async def run_external_scenario(dataset: EvaluationDataset, scenario: dict, *, run_id: str, root: Path, enable_model: bool, model: ModelConfig | None = None) -> ExternalScenarioOutcome:
    require_frozen_scenario(dataset, scenario)
    return await _run_external_scenario(dataset, scenario, run_id=run_id, root=root, enable_model=enable_model, model=model)

async def _run_external_scenario(dataset: EvaluationDataset, scenario: dict, *, run_id: str, root: Path, enable_model: bool, model: ModelConfig | None = None) -> ExternalScenarioOutcome:
    scenario_root = root / scenario["scenario_id"]
    try:
        execution = await _execute_scenario(dataset, scenario, run_id=run_id, root=root, enable_model=enable_model, model=model)
    except Exception as error:
        execution = getattr(error, "execution", None)
        if execution is None:
            raise
        outcome = ExternalScenarioOutcome(record=score_execution_external(execution, scenario["assertions"]), execution=execution)
        error.external_outcome = outcome
        if isinstance(error, ScenarioError):
            error.observed_events = len(execution.events)
            error.observed_checkpoints = _execution_checkpoint_count(execution.assertion_checkpoints, execution.generation_checkpoints)
            error.context_gaps = [f"{execution.scenario_id}:{g.reason}" for g in execution.context_gaps]
        _write_external_evidence(scenario_root, outcome.record)
        _write_json(scenario_root / ("blocked.json" if isinstance(error, ScenarioError) else "failure.json"), _external_error_document(error, outcome))
        raise
    outcome = ExternalScenarioOutcome(record=score_execution_external(execution, scenario["assertions"]), execution=execution)
    _write_external_evidence(scenario_root, outcome.record)
    return outcome

def _write_error_bundle(scenario_root: Path, execution: ScenarioExecution, error: Exception, partial: ScenarioArtifact, *, blocked: bool, observed_checkpoints: int) -> None:
    doc = {"scenario_id": execution.scenario_id, "error_type": type(error).__name__, "reason": sanitize_error_text(str(error)), "observed_events": len(partial.events), "observed_checkpoints": observed_checkpoints}
    if blocked:
        doc["details"] = getattr(error, "details", None)
    _write_json(scenario_root / ("blocked.json" if blocked else "failure.json"), doc)
    _write_json(scenario_root / "partial.json", partial.model_dump(mode="json"))
    _write_scoring_jsonl(scenario_root, partial)

async def run_scenario(
    dataset: EvaluationDataset, scenario: dict, *, run_id: str, root: Path, enable_model: bool,
    judge: JudgeConfig | None, judge_timeout: float | None, scoring_mode: ScoringMode = "ragas", model: ModelConfig | None = None,
) -> ScenarioArtifact | ExternalScenarioScoring:
    require_frozen_scenario(dataset, scenario)
    return await _run_scenario(dataset, scenario, run_id=run_id, root=root, enable_model=enable_model, judge=judge, judge_timeout=judge_timeout, scoring_mode=scoring_mode, model=model)

async def _run_scenario(
    dataset: EvaluationDataset, scenario: dict, *, run_id: str, root: Path, enable_model: bool,
    judge: JudgeConfig | None, judge_timeout: float | None, scoring_mode: ScoringMode = "ragas", model: ModelConfig | None = None,
) -> ScenarioArtifact | ExternalScenarioScoring:
    scoring_protocol(scoring_mode)
    if enable_model and scoring_mode == "ragas" and judge is not None:
        model = load_model_config() if model is None else model
        if judge != JudgeConfig.from_model_config(model):
            raise ValueError("裁判配置与生成模型快照不一致")
    _require_execution_config(scenario, enable_model=enable_model, judge=judge, judge_timeout=judge_timeout, scoring_mode=scoring_mode, model=model)
    if scoring_mode == "external":
        return (await _run_external_scenario(dataset, scenario, run_id=run_id, root=root, enable_model=enable_model, model=model)).record
    scenario_root = root / scenario["scenario_id"]
    try:
        execution = await _execute_scenario(dataset, scenario, run_id=run_id, root=root, enable_model=enable_model, model=model)
    except Exception as error:
        execution = getattr(error, "execution", None)
        if execution is None:
            raise
        blocked = isinstance(error, ScenarioError)
        try:
            partial = await score_execution(execution, judge=judge, judge_timeout=judge_timeout)
        except Exception as scoring_error:
            msg = f"{type(scoring_error).__name__}: {scoring_error}"
            partial = _blocked_artifact(execution, msg) if blocked else _failure_artifact(execution, msg)
        obs_cp = _observed_checkpoints(partial.assertions, partial.generation)
        if isinstance(error, ScenarioBlocked):
            error.observed_events, error.observed_checkpoints, error.artifact = len(partial.events), obs_cp, partial
            error.context_gaps = [f"{execution.scenario_id}:{g.reason}" for g in partial.context_gaps]
        _write_error_bundle(scenario_root, execution, error, partial, blocked=blocked, observed_checkpoints=obs_cp)
        raise
    try:
        artifact = await score_execution(execution, judge=judge, judge_timeout=judge_timeout)
    except Exception as error:
        blocked = isinstance(error, ScenarioBlocked)
        partial = _blocked_artifact(execution, str(error)) if blocked else _failure_artifact(execution, f"{type(error).__name__}: {error}")
        obs_cp = _execution_checkpoint_count(execution.assertion_checkpoints, execution.generation_checkpoints)
        if blocked:
            error.artifact, error.observed_events, error.observed_checkpoints = partial, len(partial.events), obs_cp
            error.context_gaps = [f"{execution.scenario_id}:{g.reason}" for g in partial.context_gaps]
        _write_error_bundle(scenario_root, execution, error, partial, blocked=blocked, observed_checkpoints=obs_cp)
        raise
    _write_json(scenario_root / "scenario.json", artifact.model_dump(mode="json"))
    _write_scoring_jsonl(scenario_root, artifact)
    return artifact

def _incomplete_items(artifact: ScenarioArtifact) -> list[str]:
    items = []
    for c in artifact.assertions:
        if c.binding_error is not None:
            items.append(f"{artifact.scenario_id}/{c.checkpoint_id}:binding_error")
        if c.runner_error is not None:
            items.append(f"{artifact.scenario_id}/{c.checkpoint_id}:runner_error")
    for c in artifact.generation:
        if c.runner_error is not None:
            items.append(f"{artifact.scenario_id}/{c.checkpoint_id}:scoring_error")
        if c.result is not None:
            items.extend(f"{artifact.scenario_id}/{c.checkpoint_id}/{o.metric}:{o.status}" for o in c.result.outcomes if o.status in {"failed", "applicable"})
    actual = {(c.checkpoint_id, o.metric) for c in artifact.generation if c.result is not None for o in c.result.outcomes}
    for cid, metrics in artifact.generation_metrics.items():
        items.extend(f"{artifact.scenario_id}/{cid}/{m}:missing" for m in metrics if (cid, m) not in actual)
    return items

@dataclass
class RunAggregate:
    events: int = 0
    checkpoints: int = 0
    metric_keys: set[tuple[str, str, str]] = field(default_factory=set)
    statuses: set[tuple[str, str, str, str]] = field(default_factory=set)
    search_records: list[SearchStageRecord] = field(default_factory=list)
    judge_evidence: list[GenerationMetricEvidence] = field(default_factory=list)
    judge_attempt_models: set[str] = field(default_factory=set)
    incomplete: list[str] = field(default_factory=list)
    context_gaps: list[str] = field(default_factory=list)

def accumulate_artifact(aggregate: RunAggregate, artifact: ScenarioArtifact) -> None:
    aggregate.incomplete.extend(_incomplete_items(artifact))
    aggregate.judge_evidence.extend(i for c in artifact.generation for i in c.evidence)
    aggregate.judge_attempt_models.update(a.judge_model for c in artifact.generation for a in c.attempts)
    aggregate.events += len(artifact.events)
    aggregate.checkpoints += _observed_checkpoints(artifact.assertions, artifact.generation)
    for c in artifact.generation:
        if c.result is not None:
            for o in c.result.outcomes:
                aggregate.metric_keys.add((artifact.scenario_id, c.checkpoint_id, o.metric))
                aggregate.statuses.add((artifact.scenario_id, c.checkpoint_id, o.metric, o.status))
    aggregate.search_records.extend(artifact.retrieval)
    aggregate.context_gaps.extend(f"{artifact.scenario_id}:{g.reason}" for g in artifact.context_gaps)

def accumulate_partial(scenario_root: Path, aggregate: RunAggregate) -> None:
    path = scenario_root / "partial.json"
    if path.exists():
        accumulate_artifact(aggregate, ScenarioArtifact.model_validate_json(path.read_text(encoding="utf-8")))

def build_coverage(plan: ExecutionPlan, aggregate: RunAggregate, completed: Sequence[str]) -> CoverageArtifact:
    expected_keys = {(i.scenario_id, cid, m) for i in plan.scenarios for cid, ms in i.generation_metrics.items() for m in ms}
    status_by_key = {(s, c, m): st for s, c, m, st in aggregate.statuses if (s, c, m) in expected_keys}
    observed = expected_keys & aggregate.metric_keys
    return CoverageArtifact(
        expected_scenarios=plan.expected_scenarios, observed_scenarios=len(completed),
        expected_events=plan.expected_events, observed_events=aggregate.events,
        expected_checkpoints=plan.expected_checkpoints, observed_checkpoints=aggregate.checkpoints,
        expected_metrics=plan.expected_metrics, observed_metrics=len(observed),
        succeeded_metrics=sum(1 for st in status_by_key.values() if st == "succeeded"),
        failed_metrics=sum(1 for st in status_by_key.values() if st == "failed"),
        not_applicable_metrics=sum(1 for st in status_by_key.values() if st == "not_applicable"),
        unexecuted_metrics=len(expected_keys - aggregate.metric_keys), context_gaps=len(aggregate.context_gaps),
        missing=[i.scenario_id for i in plan.scenarios if i.scenario_id not in completed],
        missing_metrics=sorted(f"{s}/{c}/{m}" for s, c, m in expected_keys - observed),
    )

def judge_attempt_identity(attempt_models: Iterable[str], generation_model: str | None, judge_model: str | None) -> tuple[dict[str, Any], list[str]]:
    models = sorted(attempt_models)
    fields: dict[str, Any] = {}
    missing: list[str] = []
    if len(models) == 1:
        fields["judge_attempt_model"] = models[0]
    elif len(models) > 1:
        fields["judge_attempt_model_conflict"] = models
        missing.append("judge_model_conflict")
    effective = judge_model if judge_model is not None else (models[0] if len(models) == 1 else None)
    fields["judge_same_as_generation"] = None if (len(models) > 1 or effective is None or generation_model is None) else (generation_model == effective)
    return fields, missing

def _build_run_identity(
    dataset: EvaluationDataset, run_id: str, *, enable_model: bool, model: ModelConfig | None,
    search_records: Sequence[SearchStageRecord], scoring_mode: ScoringMode,
    judge_evidence: Sequence[GenerationMetricEvidence] = (), judge_attempt_models: Iterable[str] = (),
    incomplete: list[str],
) -> dict[str, Any]:
    identity: dict[str, Any] = {
        "run_id": run_id, "purpose": "validation",
        "dataset": {k: getattr(dataset, k) for k in ("version", "manifest_sha256", "content_sha256", "corpus_sha256")},
        "code": code_identity(),
    }
    if scoring_mode == "external":
        identity.update(scoring_mode="external", protocol_version=EXTERNAL_PROTOCOL_VERSION, judge={"ownership": "langfuse", "configuration": "external"})
    missing: list[str] = []
    if enable_model:
        try:
            identity["generation"] = generation_identity(model)
        except Exception as error:
            identity["generation_error"] = sanitize_error_text(f"{type(error).__name__}: {error}")
            missing.append("generation")
        retrieval = retrieval_identity()
        executed_index_identity(search_records, retrieval)
        identity["retrieval"] = retrieval
        missing.extend(retrieval.get("missing", []))
    else:
        missing.extend(["generation", "retrieval"])
    if scoring_mode == "ragas":
        if judge_evidence:
            try:
                identity["judge"] = run_judge_identity(judge_evidence).model_dump(mode="json")
            except Exception as error:
                identity["judge_error"] = sanitize_error_text(f"{type(error).__name__}: {error}")
                missing.append("judge")
        else:
            missing.append("judge")
        gen_model = json.loads(identity["generation"]["model"]).get("model") if "generation" in identity else None
        attempt_fields, attempt_missing = judge_attempt_identity(judge_attempt_models, gen_model, identity.get("judge", {}).get("model"))
        identity.update(attempt_fields)
        missing.extend(attempt_missing)
    identity["missing"] = sorted(set(missing))
    incomplete.extend(f"identity:{name}" for name in identity["missing"])
    identity["incomplete"] = sorted(set(incomplete))
    identity["status"] = "complete" if not incomplete else "incomplete"
    return identity

async def _run_external_selected(
    dataset: EvaluationDataset, scenarios: Sequence[dict], *, run_id: str, run_root: Path,
    enable_model: bool, plan: ExecutionPlan, started_at: str, model: ModelConfig | None,
) -> ExternalRunSummary:
    blocked: list[str] = []
    failed: list[str] = []
    completed: list[str] = []
    incomplete: list[str] = []
    context_gaps: list[str] = []
    search_records: list[SearchStageRecord] = []
    missing_assertions: list[str] = []
    counts = dict.fromkeys(("passed", "failed", "binding_errors", "runner_errors", "generation_ready", "generation_missing"), 0)
    events = checkpoints = 0

    def accumulate(outcome: ExternalScenarioOutcome) -> None:
        nonlocal events, checkpoints
        rec, ex = outcome.record, outcome.execution
        events += len(ex.events)
        checkpoints += _external_observed_checkpoints(ex)
        for key, value in assertion_statistics(rec.assertions).items():
            counts[key] += value
        counts["generation_ready"] += sum(1 for i in rec.generation if i.status == "ready")
        counts["generation_missing"] += sum(1 for i in rec.generation if i.status == "missing")
        incomplete.extend(f"{ex.scenario_id}:{i}" for i in rec.incomplete)
        context_gaps.extend(f"{ex.scenario_id}:{g}" for g in rec.context_gaps)
        missing_assertions.extend(f"{ex.scenario_id}/{cid}" for cid in rec.missing_assertion_checkpoint_ids)
        search_records.extend(ex.retrieval)

    for scenario in scenarios:
        try:
            outcome = await run_external_scenario(dataset, scenario, run_id=run_id, root=run_root, enable_model=enable_model, model=model)
            completed.append(scenario["scenario_id"])
            accumulate(outcome)
        except Exception as error:
            (blocked if isinstance(error, ScenarioBlocked) else failed).append(
                sanitize_error_text(str(error) if isinstance(error, ScenarioBlocked) else f"{scenario['scenario_id']}: {type(error).__name__}: {error}")
            )
            if (outcome := getattr(error, "external_outcome", None)) is not None:
                accumulate(outcome)
    coverage = ExternalCoverageArtifact(
        expected_scenarios=plan.expected_scenarios, observed_scenarios=len(completed),
        expected_events=plan.expected_events, observed_events=events,
        expected_checkpoints=plan.expected_checkpoints, observed_checkpoints=checkpoints,
        assertions_passed=counts["passed"], assertions_failed=counts["failed"],
        assertions_binding_errors=counts["binding_errors"], assertions_runner_errors=counts["runner_errors"],
        generation_ready=counts["generation_ready"], generation_missing=counts["generation_missing"],
        context_gaps=len(context_gaps), missing=[i.scenario_id for i in plan.scenarios if i.scenario_id not in completed],
        missing_assertion_checkpoints=sorted(missing_assertions),
    )
    identity = _build_run_identity(dataset, run_id, enable_model=enable_model, model=model, search_records=search_records, scoring_mode="external", incomplete=incomplete)
    complete = (
        not blocked and not failed and not incomplete
        and (coverage.observed_scenarios, coverage.observed_events, coverage.observed_checkpoints)
        == (coverage.expected_scenarios, coverage.expected_events, coverage.expected_checkpoints)
    )
    summary = ExternalRunSummary(
        run_id=run_id, purpose="validation", dataset=dataset.identity(), identity=identity, coverage=coverage,
        scenarios=completed, blocked=blocked, failed=failed, incomplete=sorted(set(incomplete)),
        context_gaps=sorted(set(context_gaps)), status="awaiting_external_scoring" if complete else "incomplete",
        started_at=started_at, finished_at=datetime.now(timezone.utc).isoformat(),
    )
    _write_json(run_root / "run.json", summary.model_dump(mode="json"))
    return summary

async def run_selected(
    dataset: EvaluationDataset, scenarios: Sequence[dict], *, run_id: str, root: Path, enable_model: bool,
    judge: JudgeConfig | None, judge_timeout: float | None, scoring_mode: ScoringMode = "ragas", model: ModelConfig | None = None,
) -> RunSummary | ExternalRunSummary:
    require_current_scenario_dataset(dataset)
    for scenario in scenarios:
        require_frozen_scenario(dataset, scenario)
    scoring_protocol(scoring_mode)
    if enable_model and model is None:
        model = load_model_config()
    if enable_model and scoring_mode == "ragas" and judge is not None and judge != JudgeConfig.from_model_config(model):
        raise ValueError("裁判配置与生成模型快照不一致")
    run_root = root / run_id
    run_root.mkdir(parents=True, exist_ok=False)
    started_at = datetime.now(timezone.utc).isoformat()
    plan = build_execution_plan(dataset, scenarios, run_id, scoring_mode)
    _write_json(run_root / "plan.json", plan.model_dump(mode="json"))
    if scoring_mode == "external":
        return await _run_external_selected(dataset, scenarios, run_id=run_id, run_root=run_root, enable_model=enable_model, plan=plan, started_at=started_at, model=model)
    blocked: list[str] = []
    failed: list[str] = []
    completed: list[str] = []
    aggregate = RunAggregate()
    for scenario in scenarios:
        try:
            artifact = await run_scenario(dataset, scenario, run_id=run_id, root=run_root, enable_model=enable_model, judge=judge, judge_timeout=judge_timeout, model=model)
            completed.append(scenario["scenario_id"])
            accumulate_artifact(aggregate, artifact)
        except ScenarioBlocked as error:
            blocked.append(sanitize_error_text(str(error)))
            if error.artifact is not None:
                accumulate_artifact(aggregate, error.artifact)
        except Exception as error:
            failed.append(sanitize_error_text(f"{scenario['scenario_id']}: {type(error).__name__}: {error}"))
            accumulate_partial(run_root / scenario["scenario_id"], aggregate)
    coverage = build_coverage(plan, aggregate, completed)
    identity = _build_run_identity(
        dataset, run_id, enable_model=enable_model, model=model, search_records=aggregate.search_records,
        scoring_mode="ragas", judge_evidence=aggregate.judge_evidence, judge_attempt_models=aggregate.judge_attempt_models,
        incomplete=aggregate.incomplete,
    )
    summary = RunSummary(
        run_id=run_id, purpose="validation", dataset=dataset.identity(), identity=identity, coverage=coverage,
        scenarios=completed, blocked=blocked, failed=failed, incomplete=sorted(set(aggregate.incomplete)),
        context_gaps=sorted(set(aggregate.context_gaps)), started_at=started_at,
        finished_at=datetime.now(timezone.utc).isoformat(), scoring_mode="ragas", protocol_version=RAGAS_PROTOCOL_VERSION,
    )
    _write_json(run_root / "run.json", summary.model_dump(mode="json"))
    return summary

def _dataset(version_dir: Path) -> EvaluationDataset:
    dataset = load_for_evaluation(version_dir)
    require_current_scenario_dataset(dataset)
    return dataset

def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="冻结评测场景运行器：默认只校验并展示执行计划，不读取密钥、不外呼模型。")
    parser.add_argument("--version-dir", type=Path, default=DEFAULT_VERSION_DIR)
    parser.add_argument("--root", type=Path, default=SCENARIO_ROOT)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--scenario-id", action="append", default=None)
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--enable-model", action="store_true")
    parser.add_argument("--judge-timeout", type=float, default=DEFAULT_JUDGE_TIMEOUT)
    parser.add_argument("--scoring-mode", choices=("ragas", "external"), default="ragas", help="ragas 为本地 Ragas 评分；external 只执行确定性断言并等待外部评分")
    parser.add_argument("--list", action="store_true")
    return parser.parse_args(argv)

def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv(BACKEND / ".env", override=False)
    args = _parse_args(argv)
    dataset = _dataset(args.version_dir)
    if args.list:
        for scenario in dataset.scenarios:
            print(canonical_json(scenario_plan(scenario).model_dump(mode="json")))
        return 0
    if args.scenario_id and args.all:
        raise SystemExit("--scenario-id 与 --all 不能同时使用")
    scenarios = select_scenarios(dataset, None if args.all or not args.scenario_id else args.scenario_id)
    run_id = args.run_id or f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid4().hex[:8]}"
    print(canonical_json(build_execution_plan(dataset, scenarios, run_id, args.scoring_mode).model_dump(mode="json")))
    if not args.enable_model:
        print("未启用真实模型：仅加载、校验并展示执行计划。", file=sys.stderr)
        return 0
    model = load_model_config()
    if args.scoring_mode == "external":
        summary = asyncio.run(run_selected(dataset, scenarios, run_id=run_id, root=args.root, enable_model=True, judge=None, judge_timeout=None, scoring_mode="external", model=model))
        print(canonical_json(summary.model_dump(mode="json")))
        return 0 if summary.status == "awaiting_external_scoring" else 1
    timeout = validate_timeout(args.judge_timeout)
    summary = asyncio.run(run_selected(dataset, scenarios, run_id=run_id, root=args.root, enable_model=True, judge=JudgeConfig.from_model_config(model), judge_timeout=timeout, scoring_mode="ragas", model=model))
    print(canonical_json(summary.model_dump(mode="json")))
    return 1 if (summary.blocked or summary.failed or summary.incomplete or summary.coverage.observed_scenarios != summary.coverage.expected_scenarios) else 0

if __name__ == "__main__":
    raise SystemExit(main())
