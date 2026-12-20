import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from typing import Any, Literal, Self, Sequence

from pydantic import Field, ValidationError, model_validator

from evaluation._reporting import (
    DATASET_KEYS,
    MODEL_KEYS,
    add_issue,
    append_release_sections,
    assertion_totals,
    check_equal,
    checkpoint_events_map,
    collect_records,
    declared_model,
    display_path,
    format_float,
    md_table,
    valid_model_identity,
)
from evaluation.contracts import (
    EXTERNAL_JUDGE_METRICS,
    DatasetIdentity,
    EvaluationContract,
    EvidenceLink,
    ExternalJudgeApplicability,
    ExternalJudgeFeedbackSet,
    ExternalJudgeLangfuseScoringAttempt,
    ExternalJudgeMetric,
    ExternalJudgeScoringAttempt,
    NonEmptyText,
    Sha256,
)
from evaluation.dataset import EvaluationDataset
from evaluation.decision_feedback import (
    BLOCKING_CODES,
    FEEDBACK_BATCH_DIR,
    FEEDBACK_INDEX_SCHEMA,
    SOURCE_ASSURANCE,
    CheckpointFeedbackRecord,
    FeedbackCollectionBatch,
    FeedbackContext,
    FeedbackCoverage,
    FeedbackExperimentSummary,
    LoadedCollection,
    UploadBlocked,
    _batch_content_sha256,
    _batch_id,
    feedback_dir,
    feedback_index_path,
    load_verified_collection,
    question_digest,
    rubric_digest,
)
from evaluation.generation_upload import (
    ExternalRunEvidence,
    ExternalScenarioEvidence,
    _coverage_ledger,
    external_dir,
    load_external_applicability,
    load_external_run,
)
from evaluation.langfuse_scenarios import (
    EXTERNAL_FEEDBACK_VERSION,
    EXTERNAL_PROTOCOL_VERSION,
    MAX_CONCURRENCY,
    NUM_REPETITIONS,
    SCORING_PROTOCOLS,
    ScenarioSDKError,
    assertion_statistics,
    feedback_version,
    run_scoring_mode,
)
from evaluation.langfuse_scenarios import SCHEMA as LANGFUSE_SCENARIO_SCHEMA
from evaluation.langsmith_scenarios import SCHEMA as LANGSMITH_SCENARIO_SCHEMA
from evaluation.scenario_evidence import canonical_json, sha256_text
from evaluation.scenarios import (
    EXTERNAL_PROTOCOL_VERSION as LEGACY_EXTERNAL_PROTOCOL_VERSION,
)
from evaluation.scenarios import SCORING_PROTOCOLS as LEGACY_SCORING_PROTOCOLS
from evaluation.scenarios import code_identity as scenario_code_identity
from evaluation.scenarios import scenario_plan
from evaluation.summary import (
    _answer_model_call,
    _read_request_file,
    _validate_context_projection,
)

EXTERNAL_SUMMARY_SCHEMA = "fit-agent-external-judge-summary-langfuse-1"
HEX64_LENGTH = 64
LANGFUSE_PLATFORM = "langfuse"
LANGSMITH_PLATFORM = "langsmith"
PLATFORM_LABELS = {LANGFUSE_PLATFORM: "Langfuse", LANGSMITH_PLATFORM: "LangSmith"}
SCENARIO_PLATFORMS = {LANGFUSE_SCENARIO_SCHEMA: LANGFUSE_PLATFORM, LANGSMITH_SCENARIO_SCHEMA: LANGSMITH_PLATFORM}
EXTERNAL_PROTOCOLS = {LANGFUSE_PLATFORM: EXTERNAL_PROTOCOL_VERSION, LANGSMITH_PLATFORM: LEGACY_EXTERNAL_PROTOCOL_VERSION}
HISTORICAL_COLLECTION_SCHEMA = "fit-agent-external-judge-feedback-collection-1"
HISTORICAL_INDEX_SCHEMA = "fit-agent-external-judge-feedback-index-1"
HISTORICAL_BINDING_SCHEMA = "fit-agent-external-judge-feedback-binding-1"
HISTORICAL_EXCLUSION_REASONS = Literal["unmapped_key", "source_not_decision_model", "source_gap", "invalid_score", "not_applicable_metric", "malformed_cloud_feedback"]
HISTORICAL_DIAGNOSTIC_CODES = Literal["awaiting_feedback", "feedback_without_terminal_score", "cloud_failure", "checkpoint_missing_upload", "invalid_score", "source_gap", "feedback_conflict", "feedback_content_drift", "feedback_history_conflict", "malformed_cloud_feedback", "unexpected_not_applicable_feedback", "missing_cloud_run", "experiment_absent"]
METRIC_DEFINITIONS = {
    "evidence_supported_v1": {"description": "回答事实是否得到本次请求实际证据上下文的支持。", "scale": "0..1 Noul 概率，不代表正确声明条目的比例。"},
    "reference_requirements_met_v1": {"description": "回答是否满足参考答案中的必须内容与禁止声明要求。", "scale": "0..1 Noul 概率，不代表正确声明条目的比例。"},
}
SOURCE_ASSURANCE_LIMITS = ("来源保证固定为 declared_binding：校验显式绑定、feedback key 映射、来源类型与 feedback_source.metadata.typesafe 对象。", "不要求 SDK Evaluator 注册表唯一匹配，不宣称服务端已唯一证明 Evaluator 身份。", "服务未返回具体版本时只记录 unreported，不推断可复现的模型版本。", "Noul 分数是 0..1 概率；局部或定向均值仅用于诊断，不构成正式发布成绩。")
AGGREGATION_RULES = {"within_scenario": "场景内为适用检查点成功分数的算术平均。", "across_scenarios": "场景间为有数值场景的等权宏平均。", "mean_including_partial": "分母为至少一项指标成功的场景。", "mean_complete_only": "分母为该指标全部适用检查点成功且至少有一项成功数值的场景。", "not_applicable": "不适用项保留原因，不进入数值分母。", "failed_missing_pending_blocked": "失败、缺失、待回收与校验阻断项不填 0，不进入数值分母。", "zero": "真实 0 分属于成功分数，进入均值。"}
CHECKPOINT_DIMENSION = "检查点维度来自任务 3 覆盖账本：预期、可上传、缺失、不适用、待审阅。"
METRIC_DIMENSION = "指标维度来自任务 4 回收批次：每项指标按已批准适用性构造 (scenario_id, event_id, checkpoint_id, metric) 键。"
DIMENSION_IDENTITY = {"checkpoint_classification": CHECKPOINT_DIMENSION, "metric_status": METRIC_DIMENSION, "metric_total": "指标 expected = applicable + not_applicable。", "applicable_total": "指标 applicable = succeeded + failed + pending + missing + blocked + unapproved。", "note": "检查点分类与指标状态是不同维度；blocked 诊断独立记录，不与 metric.status 互斥相加，也不为缺失项重复计数。"}
HISTORICAL_BLOCKING_CODES = BLOCKING_CODES | {"missing_cloud_run"}
_METRIC_COUNT_KEYS = ("expected", "applicable", "not_applicable", "succeeded", "failed", "pending", "missing", "blocked", "unapproved")
_RECORD_SAMPLE_KEYS = ("status", "execution_status", "execution_sha256", "scoring_relative", "scoring_sha256", "feedback_version", "scoring_mode", "incomplete", "sdk_run_id", "run_error")
_add = add_issue
_display_path = display_path
_format = format_float
_table = md_table
_declared_generation_model = declared_model

class ExternalSummaryError(RuntimeError):
    pass

@dataclass
class MetricView:
    metric: str
    applicable: bool | None
    approved: bool
    status: str
    score: float | None = None
    detail: str | None = None
    feedback_status: str | None = None
    attempt_ids: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    cloud_feedback_ids: list[str] = field(default_factory=list)
    diagnostic_codes: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)

@dataclass
class CheckpointView:
    scenario_id: str
    event_id: str
    checkpoint_id: str
    execution_sha256: str | None
    classification: str
    evidence_missing: list[str] = field(default_factory=list)
    readiness: dict[str, Any] | None = None
    record_status: str | None = None
    entries: dict[str, MetricView] = field(default_factory=dict)
    blocked: list[str] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.scenario_id, self.event_id, self.checkpoint_id)

@dataclass
class ScenarioView:
    scenario_id: str
    state: str
    execution: dict[str, Any]
    assertions: dict[str, Any]
    checkpoints: dict[tuple[str, str, str], CheckpointView] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)
    blocking: list[str] = field(default_factory=list)

@dataclass
class ExternalScenarioSource:
    path: Path | None = None
    root: Path | None = None
    dataset: EvaluationDataset | None = None
    document: dict[str, Any] = field(default_factory=dict)
    platform: str = LANGFUSE_PLATFORM
    run_id: str | None = None
    purpose: str | None = None
    scoring_mode: str | None = None
    protocol_version: str | None = None
    feedback_version: int | None = None
    recorded_status: str | None = None
    evidence: ExternalRunEvidence | None = None
    applicability: dict[tuple[str, str, str], Any] | None = None
    ledger: dict[str, Any] | None = None
    context: FeedbackContext | None = None
    collection: LoadedCollection | None = None
    latest: FeedbackCollectionBatch | None = None
    history: "HistoricalCollection | None" = None
    batch_id: str | None = None
    source_assurance: str = SOURCE_ASSURANCE
    expected_scenario_ids: list[str] = field(default_factory=list)
    scenarios: dict[str, ScenarioView] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)
    blocking: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return bool(self.document)

    @property
    def expected_checkpoints(self) -> set[tuple[str, str, str]]:
        return {cp.key for sc in self.scenarios.values() for cp in sc.checkpoints.values()}

def _read_document(source: Path) -> tuple[Path, dict[str, Any]]:
    root = Path(source)
    if not root.is_dir():
        raise ExternalSummaryError("外部裁判汇总仅支持 SDK 目录布局 (<run_id>/sdk-run.json)，不推断旧本地运行路径")
    path = root / "sdk-run.json"
    if not path.is_file():
        raise ExternalSummaryError(f"外部运行目录缺少 sdk-run.json: {_display_path(root)}")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except Exception as error:
        raise ExternalSummaryError(f"sdk-run.json 无法解析: {type(error).__name__}: {error}") from error
    if not isinstance(document, dict):
        raise ExternalSummaryError("sdk-run.json 必须为 JSON 对象")
    return root, document

def source_platform(document: dict[str, Any]) -> str:
    platform = SCENARIO_PLATFORMS.get(document.get("schema"))
    if platform is None:
        raise ExternalSummaryError(f"场景运行 Schema 不受支持: {document.get('schema')!r}")
    return platform

def _platform_protocols(platform: str) -> dict[str, str]:
    return SCORING_PROTOCOLS if platform == LANGFUSE_PLATFORM else LEGACY_SCORING_PROTOCOLS

def protocol(document: dict[str, Any]) -> tuple[int, str]:
    try:
        version, mode = feedback_version(document), run_scoring_mode(document)
    except ScenarioSDKError as error:
        raise ExternalSummaryError(str(error)) from error
    recorded = document.get("protocol_version")
    if recorded is not None and recorded != _platform_protocols(source_platform(document))[mode]:
        raise ExternalSummaryError(f"评分模式与协议版本不一致: {mode!r}/{recorded!r}")
    return version, mode

def _require_external(document: dict[str, Any]) -> str:
    platform = source_platform(document)
    version, mode = protocol(document)
    if mode != "external" or version != EXTERNAL_FEEDBACK_VERSION:
        raise ExternalSummaryError("外部汇总拒绝非 external 评分模式或非外部反馈版本")
    expected_protocol = EXTERNAL_PROTOCOLS[platform]
    if document.get("protocol_version") != expected_protocol:
        raise ExternalSummaryError(f"外部运行必须显式声明协议版本 {expected_protocol}")
    return platform

def _scope_ids(document: dict[str, Any]) -> list[str] | None:
    scope = document.get("sample_scope")
    ids = scope.get("scenario_ids") if isinstance(scope, dict) else None
    return None if (not isinstance(ids, list) or not ids or any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids)) else list(ids)

def _planned_checkpoint_events(scenario: dict[str, Any]) -> dict[str, str]:
    return checkpoint_events_map(scenario, error_cls=ExternalSummaryError)

def _approved_by_metric(approved: ExternalJudgeApplicability | None) -> dict[str, ExternalJudgeApplicability]:
    return {} if approved is None else {item.metric: item for item in approved.applicability}

def _record_blocking_codes(record: Any) -> set[str]:
    return set(BLOCKING_CODES) if isinstance(record, CheckpointFeedbackRecord) else set(HISTORICAL_BLOCKING_CODES)

def _attempt_cloud_identity(attempt: Any) -> str | None:
    if isinstance(attempt, ExternalJudgeLangfuseScoringAttempt):
        return None if attempt.cloud_score is None else attempt.cloud_score.score_id
    if isinstance(attempt, ExternalJudgeScoringAttempt):
        return None if attempt.cloud_feedback is None else attempt.cloud_feedback.feedback_id
    raise ExternalSummaryError(f"未知评分尝试契约: {type(attempt).__name__}")

def _evidence_key(item: Any) -> str | None:
    key = getattr(item, "score_name", None)
    return getattr(item, "key", None) if key is None else key

def _record_diagnostics(record: Any, metric: str) -> list[Any]:
    codes = _record_blocking_codes(record)
    return [d for d in record.diagnostics if d.code in codes and d.metric in (None, metric)]

def _metric_view(
    *, metric: str, checkpoint: CheckpointView, approved: ExternalJudgeApplicability | None,
    record: Any, collection_present: bool, feedback_keys: dict[str, str],
) -> MetricView:
    approval = _approved_by_metric(approved).get(metric)
    if approval is None:
        return MetricView(metric, None, False, "unapproved", detail="缺少已批准的适用性条目")
    if not approval.applicable:
        return MetricView(metric, False, True, "not_applicable", detail=approval.reason)
    if checkpoint.execution_sha256 is None:
        return MetricView(metric, True, True, "blocked", detail="检查点缺少可核验的执行证据")
    if record is None:
        if collection_present:
            return MetricView(metric, True, True, "blocked", detail="回收批次缺少该检查点记录")
        if checkpoint.classification == "missing":
            return MetricView(metric, True, True, "missing", detail="检查点未进入上传投影: " + (", ".join(checkpoint.evidence_missing) or "证据缺失"))
        if checkpoint.classification == "pending_review":
            return MetricView(metric, True, True, "unapproved", detail="检查点尚未完成适用性批准")
        return MetricView(metric, True, True, "pending", detail="尚未回收云端反馈")
    feedback = next(i for i in record.feedback_set.feedback if i.metric == metric)
    attempts = [a for a in record.attempts if a.feedback.metric == metric]
    wanted_key = feedback_keys.get(metric)
    evidence_ids = [i.evidence_id for i in record.evidence if wanted_key is not None and _evidence_key(i) == wanted_key]
    evidence_ids.extend(i.evidence_id for i in record.exclusions if i.metric == metric)
    diagnostics = _record_diagnostics(record, metric)
    blocking = [d.detail for d in diagnostics]
    status, detail = feedback.status, None
    if status == "failed":
        detail = feedback.failure_evidence
    elif status == "not_applicable":
        detail = feedback.applicability_reason
    elif status == "pending":
        if any(d.code == "checkpoint_missing_upload" for d in record.diagnostics):
            status = "missing"
        detail = next((d.detail for d in record.diagnostics if d.metric in (None, metric)), "等待云端反馈")
    if blocking:
        status, detail = "blocked", "; ".join(blocking)
    return MetricView(metric=metric, applicable=True, approved=True, status=status, score=feedback.score if status == "succeeded" and feedback.score is not None else None, detail=detail, feedback_status=feedback.status, attempt_ids=[a.attempt_id for a in attempts], evidence_ids=sorted(set(evidence_ids)), cloud_feedback_ids=sorted({cid for a in attempts if (cid := _attempt_cloud_identity(a)) is not None}), diagnostic_codes=sorted({d.code for d in diagnostics}), blocked=sorted(set(blocking)))

def _scenario_assertions(scenario: dict[str, Any], record: ExternalScenarioEvidence | None) -> dict[str, Any]:
    expected = len(scenario["assertions"])
    if record is None:
        return {"expected": expected, "observed": 0, "passed": 0, "failed": 0, "binding_errors": 0, "runner_errors": 0, "missing_checkpoints": sorted({f"{r['event_id']}/{r['checkpoint_id']}" for r in scenario["assertions"]}), "status": "missing", "complete": False}
    stats = assertion_statistics(record.record)
    observed, missing = stats["passed"] + stats["failed"], sorted(set(record.record.missing_assertion_checkpoint_ids))
    return {"expected": expected, "observed": observed, **stats, "missing_checkpoints": missing, "status": record.record.assertion_status, "complete": observed == expected and not stats["binding_errors"] and not stats["runner_errors"] and not missing}

def _scenario_execution(scenario: dict[str, Any], record: ExternalScenarioEvidence | None) -> dict[str, Any]:
    plan = scenario_plan(scenario)
    if record is None:
        return {"status": "missing", "error": None, "expected_events": list(plan.event_ids), "observed_events": [], "expected_checkpoints": list(plan.checkpoint_ids), "observed_checkpoints": [], "generation_scoring_status": None, "incomplete": [], "context_gaps": [], "sample_status": None, "run_error": None}
    ex = record.execution
    deduped = {canonical_json(g): g for g in [g.model_dump(mode="json") for g in ex.context_gaps] + [g.model_dump(mode="json") for ev in ex.events for g in ev.context_gaps]}
    return {"status": ex.status, "error": ex.error, "expected_events": list(ex.expected_event_ids), "observed_events": [ev.event_id for ev in ex.events], "expected_checkpoints": list(ex.expected_checkpoint_ids), "observed_checkpoints": sorted({e.checkpoint_id for e in ex.generation_checkpoints} | {e.checkpoint_id for e in ex.assertion_checkpoints}), "generation_scoring_status": record.record.generation_scoring_status, "incomplete": list(record.record.incomplete), "context_gaps": list(deduped.values()), "sample_status": record.sample.get("status"), "run_error": record.sample.get("run_error")}

def _build_scenario_view(
    *, scenario: dict[str, Any], record: ExternalScenarioEvidence | None,
    evidence_keys: Sequence[tuple[str, str, str]], evidence_execution: dict[tuple[str, str, str], str],
    approved: dict[tuple[str, str, str], ExternalJudgeApplicability] | None,
    ledger_entries: dict[tuple[str, str, str], dict[str, Any]],
    records: dict[tuple[str, str, str], Any], collection_present: bool,
    feedback_keys: dict[str, str], source_issues: list[str],
) -> ScenarioView:
    sid = scenario["scenario_id"]
    execution, assertions = _scenario_execution(scenario, record), _scenario_assertions(scenario, record)
    view = ScenarioView(sid, execution["status"], execution, assertions)
    if record is None:
        _add(view.blocking, f"{sid}: 缺少场景执行证据")
    else:
        ambiguous = [g for g in execution["context_gaps"] if g.get("ambiguous")]
        for cond, msg in (
            (execution["status"] != "completed", f"{sid}: 执行状态为 {execution['status']}: {execution['error'] or '无错误依据'}"),
            (assertions["status"] != "passed", f"{sid}: 确定性断言状态为 {assertions['status']}"),
            (bool(assertions["missing_checkpoints"]), f"{sid}: 确定性断言缺失 " + ", ".join(assertions["missing_checkpoints"])),
            (bool(execution["run_error"]), f"{sid}: 运行错误 {execution['run_error']}"),
            (execution["sample_status"] != "complete", f"{sid}: 样本状态为 {execution['sample_status']}"),
            (execution["generation_scoring_status"] == "incomplete", f"{sid}: 生成证据不完整"),
            (bool(ambiguous), f"{sid}: 存在 {len(ambiguous)} 项无法绑定的上下文"),
        ):
            if cond:
                _add(view.blocking, msg)
        for item in execution["incomplete"]:
            _add(view.blocking, f"{sid}: {item}")
    event_by_cp = _planned_checkpoint_events(scenario)
    keys = {(sid, event_by_cp.get(cid, ""), cid) for cid in scenario_plan(scenario).generation_metrics} | set(evidence_keys)
    if approved is not None:
        keys |= {k for k in approved if k[0] == sid}
    for key in sorted(keys):
        _, eid, cid = key
        cp_rec, app_entry, ledger_entry = records.get(key), (None if approved is None else approved.get(key)), ledger_entries.get(key)
        cp_view = CheckpointView(
            sid, eid, cid, cp_rec.execution_sha256 if cp_rec is not None else evidence_execution.get(key),
            "unknown" if ledger_entry is None else ledger_entry["classification"],
            [] if ledger_entry is None else ledger_entry["evidence_missing"],
            None if ledger_entry is None else ledger_entry["readiness"],
            None if cp_rec is None else cp_rec.status,
        )
        for metric in EXTERNAL_JUDGE_METRICS:
            cp_view.entries[metric] = _metric_view(
                metric=metric, checkpoint=cp_view, approved=app_entry, record=cp_rec,
                collection_present=collection_present, feedback_keys=feedback_keys,
            )
        for entry in cp_view.entries.values():
            cp_view.blocked.extend(entry.blocked)
        if cp_rec is not None and cp_rec.status == "blocked" and not cp_view.blocked:
            codes = _record_blocking_codes(cp_rec)
            cp_view.blocked.extend(d.detail for d in cp_rec.diagnostics if d.code in codes)
        view.checkpoints[key] = cp_view
    for cp in view.checkpoints.values():
        if cp.blocked and not any(e.status == "blocked" for e in cp.entries.values()):
            _add(view.blocking, f"{sid}/{cp.checkpoint_id}: " + "; ".join(cp.blocked))
        for e in cp.entries.values():
            if e.status == "blocked":
                _add(view.blocking, f"{sid}/{cp.checkpoint_id}/{e.metric}: {e.detail or '校验阻断'}")
            elif e.status == "unapproved":
                _add(view.blocking, f"{sid}/{cp.checkpoint_id}/{e.metric}: {e.detail}")
    for issue in source_issues:
        _add(view.issues, issue)
    return view

def _request_issues(evidence: ExternalRunEvidence, document: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    declared = _declared_generation_model(document)
    for sc in evidence.scenarios:
        sid = sc.scenario["scenario_id"]
        events = {ev.event_id: ev for ev in sc.execution.events}
        calls_root = sc.root / "model-calls"
        for entry in sc.execution.generation_checkpoints:
            if entry.checkpoint is None:
                continue
            cid, ev = entry.checkpoint_id, events.get(entry.event_id)
            if ev is None:
                _add(issues, f"{sid}:生成检查点缺少事件捕获 {cid}")
                continue
            if ev.answer_text is None or ev.answer_text != entry.checkpoint.answer.visible_text:
                _add(issues, f"{sid}:检查点回答与事件捕获不一致 {cid}")
            if ev.answer_structured != entry.checkpoint.answer.structured_snapshot:
                _add(issues, f"{sid}:检查点结构化回答与事件捕获不一致 {cid}")
            call = _answer_model_call(ev)
            if call is None:
                _add(issues, f"{sid}:检查点回答未关联真实模型调用 {cid}")
                continue
            request = _read_request_file(calls_root, call, issues, sid, cid)
            if request is None:
                continue
            if tuple(getattr(call, k) for k in MODEL_KEYS) != tuple(declared.get(k) for k in MODEL_KEYS):
                _add(issues, f"{sid}:检查点模型调用与生成身份不一致 {cid}")
            if entry.request_boundary is not None and entry.request_boundary.api != call.api:
                _add(issues, f"{sid}:请求节点身份与模型调用不一致 {cid}")
            _validate_context_projection(entry.checkpoint, entry.request_boundary, ev, request, issues, sid, cid)
    return issues

def _metadata_issues(document: dict[str, Any], dataset: EvaluationDataset, purpose: str, platform: str) -> list[str]:
    issues: list[str] = []
    recorded_ds = document.get("dataset")
    if not isinstance(recorded_ds, dict):
        _add(issues, "运行摘要缺少数据身份")
    else:
        check_equal(recorded_ds, dataset.identity(), DATASET_KEYS, lambda k: f"数据身份不一致: {k}", issues)
    code = document.get("code_identity")
    try:
        current = scenario_code_identity()
    except Exception as error:
        current = None
        _add(issues, f"当前场景代码身份无法生成: {type(error).__name__}: {error}")
    if not isinstance(code, dict):
        _add(issues, "运行摘要缺少场景代码身份")
    elif current is not None:
        check_equal(code, current, ("commit", "dirty", "lock_sha256", "source_sha256"),
                    lambda k: f"场景代码身份与当前工作区不一致: {k}", issues)
    gen, index, exp = document.get("generation"), document.get("index"), document.get("experiment")
    for cond, msg in (
        (not valid_model_identity(_declared_generation_model(document)), "生成模型身份缺失或非法"),
        (not isinstance(gen, dict) or not gen.get("prompt_version"), "生成提示身份缺失"),
        (not isinstance(index, dict) or not index.get("collection") or not isinstance(index.get("manifest_sha256"), str) or len(index.get("manifest_sha256", "")) != HEX64_LENGTH, "场景物理索引身份缺失或非法"),
        (not isinstance(exp, dict) or not exp.get("id"), f"场景来源缺少 {PLATFORM_LABELS[platform]} 实验 ID"),
        (document.get("max_concurrency") != MAX_CONCURRENCY, "场景并发配置与冻结上限不一致"),
        (document.get("num_repetitions") != NUM_REPETITIONS, "场景重复次数与冻结配置不一致"),
    ):
        if cond:
            _add(issues, msg)
    if purpose == "formal":
        conc = document.get("concurrency")
        if not isinstance(conc, dict):
            _add(issues, "场景并发证据缺失")
        else:
            if conc.get("max_in_flight") is None or conc["max_in_flight"] > MAX_CONCURRENCY:
                _add(issues, "场景并发证据非法")
            if not conc.get("overlap_pairs"):
                _add(issues, "场景未观察到并发重叠")
    return issues

def _scenario_record_issues(document: dict[str, Any], evidence: ExternalRunEvidence | None, expected_ids: Sequence[str]) -> list[str]:
    records = document.get("scenarios")
    if records is None:
        return []
    if not isinstance(records, list):
        return ["运行摘要 scenarios 记录非法"]
    issues: list[str] = []
    by_id = collect_records(records, "scenario_id", duplicate_msg=lambda sid: f"运行摘要场景记录重复: {sid}",
                            invalid_msg="运行摘要包含非法场景记录", issues=issues)
    if set(by_id) != set(expected_ids):
        _add(issues, "运行摘要场景记录集合与批准场景集不一致")
    samples = {s.get("scenario_id"): s for s in document.get("samples") or [] if isinstance(s, dict)}
    ev_by_sc = {} if evidence is None else {r.scenario["scenario_id"]: r for r in evidence.scenarios}
    for sid, rec in by_id.items():
        sample = samples.get(sid)
        if sample is None:
            _add(issues, f"场景记录缺少运行样本: {sid}")
            continue
        check_equal(rec, sample, _RECORD_SAMPLE_KEYS, lambda k, s=sid: f"场景记录与运行样本不一致: {s}/{k}", issues)
        row = ev_by_sc.get(sid)
        if row is not None:
            if rec.get("assertions") != assertion_statistics(row.record):
                _add(issues, f"场景记录断言统计与外部评分证据不一致: {sid}")
            if rec.get("scoring_mode") != "external":
                _add(issues, f"场景记录评分模式非法: {sid}")
    return issues

def _run_status(evidence: ExternalRunEvidence | None) -> str:
    if evidence is None or any(r.execution.status != "completed" or r.record.assertion_status != "passed" or r.record.incomplete for r in evidence.scenarios):
        return "incomplete"
    return "awaiting_external_scoring"

# ---- 历史 LangSmith 回收批次直读 ----
def _vchk(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)

class _HistoryStateMapping(EvaluationContract):
    user_request: Literal["inputs.user_request"]
    answer: Literal["outputs.answer"]
    context: Literal["outputs.context.items"]
    reference: Literal["reference_outputs.reference"]

class _HistoryEvaluatorBinding(EvaluationContract):
    provider: NonEmptyText
    evaluator: NonEmptyText
    evaluator_id: NonEmptyText
    model_alias: NonEmptyText
    config: dict[str, Any]
    config_sha256: Sha256

    @model_validator(mode="after")
    def validate_config(self) -> Self:
        expected = sha256_text(canonical_json(self.config))
        if self.config_sha256 != expected:
            raise ValueError(f"config_sha256 应为 {expected}")
        return self

class _HistoryMetricBinding(EvaluationContract):
    metric: ExternalJudgeMetric
    feedback_key: NonEmptyText
    question_id: NonEmptyText
    question: NonEmptyText
    question_sha256: Sha256
    rubric_id: NonEmptyText | None = None
    rubric: NonEmptyText
    rubric_sha256: Sha256

    @model_validator(mode="after")
    def validate_definition(self) -> Self:
        if self.question_sha256 != question_digest(self.question_id, self.question):
            raise ValueError("question_sha256 与问题内容不一致")
        if self.rubric_sha256 != rubric_digest(self.rubric_id, self.rubric):
            raise ValueError("rubric_sha256 与评分标准不一致")
        return self

class _HistoryExperimentTarget(EvaluationContract):
    experiment_id: NonEmptyText
    experiment_name: NonEmptyText
    dataset_id: NonEmptyText
    dataset_name: NonEmptyText
    payload_sha256: Sha256
    rows_sha256: Sha256
    projections_sha256: Sha256

class _HistoryBinding(EvaluationContract):
    schema_version: Literal["fit-agent-external-judge-feedback-binding-1"]
    run_id: NonEmptyText
    source_sha256: Sha256
    applicability_sha256: Sha256
    experiment: _HistoryExperimentTarget | None = None
    evaluator: _HistoryEvaluatorBinding
    state_mapping: _HistoryStateMapping
    metrics: list[_HistoryMetricBinding] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def validate_metrics(self) -> Self:
        if sorted(r.metric for r in self.metrics) != sorted(EXTERNAL_JUDGE_METRICS):
            raise ValueError("反馈绑定必须逐项且仅包含两个外部裁判指标")
        if len({r.feedback_key for r in self.metrics}) != len(self.metrics):
            raise ValueError("反馈绑定的 feedback key 不能重复")
        if self.state_mapping.context != "outputs.context.items":
            raise ValueError("context 必须映射 outputs.context.items")
        return self

class _HistoryRawEvidence(EvaluationContract):
    evidence_id: NonEmptyText
    feedback_id: NonEmptyText
    run_id: NonEmptyText
    key: NonEmptyText
    raw: dict[str, Any]
    raw_sha256: Sha256

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        if self.raw_sha256 != sha256_text(canonical_json(self.raw)):
            raise ValueError("原始证据摘要与内容不一致")
        if self.evidence_id != f"{self.feedback_id}@{self.raw_sha256[:12]}":
            raise ValueError("原始证据 ID 必须由 feedback ID 与摘要导出")
        return self

class _HistoryExclusion(EvaluationContract):
    evidence_id: NonEmptyText
    feedback_id: NonEmptyText
    metric: ExternalJudgeMetric | None = None
    reason: HISTORICAL_EXCLUSION_REASONS
    detail: NonEmptyText

class _HistoryDiagnostic(EvaluationContract):
    code: HISTORICAL_DIAGNOSTIC_CODES
    metric: ExternalJudgeMetric | None = None
    detail: NonEmptyText

class _HistoryRecord(EvaluationContract):
    checkpoint: EvidenceLink
    execution_sha256: Sha256
    row_id: NonEmptyText | None = None
    example_id: NonEmptyText | None = None
    cloud_run_id: NonEmptyText | None = None
    projection_sha256: Sha256 | None = None
    feedback_set: ExternalJudgeFeedbackSet
    attempts: list[ExternalJudgeScoringAttempt] = Field(default_factory=list)
    evidence: list[_HistoryRawEvidence] = Field(default_factory=list)
    exclusions: list[_HistoryExclusion] = Field(default_factory=list)
    diagnostics: list[_HistoryDiagnostic] = Field(default_factory=list)
    evidence_sha256: Sha256
    status: Literal["complete", "pending", "blocked", "not_applicable"]

    @model_validator(mode="after")
    def validate_record(self) -> Self:
        _vchk(self.feedback_set.checkpoint == self.checkpoint, "反馈集合的检查点身份不一致")
        _vchk(self.feedback_set.execution_sha256 == self.execution_sha256, "反馈集合的执行摘要不一致")
        _vchk(len({a.attempt_id for a in self.attempts}) == len(self.attempts), "评分尝试 ID 不能重复")
        _vchk(len({i.evidence_id for i in self.evidence}) == len(self.evidence), "原始证据 ID 不能重复")
        _vchk(len({(i.evidence_id, i.reason) for i in self.exclusions}) == len(self.exclusions), "排除记录不能重复")
        for a in self.attempts:
            _vchk(a.checkpoint == self.checkpoint and a.execution_sha256 == self.execution_sha256, "评分尝试身份与检查点不一致")
            if self.row_id is not None:
                _vchk(a.outbound.row_id == self.row_id and a.source.example_id == self.example_id, "评分尝试的出站投影身份不一致")
                _vchk(self.projection_sha256 is None or a.outbound.projection_sha256 == self.projection_sha256, "评分尝试的投影摘要不一致")
            _vchk(self.cloud_run_id is None or (a.source.run_id == self.cloud_run_id and a.cloud_feedback is not None and a.cloud_feedback.run_id == self.cloud_run_id), "评分尝试的云端运行身份不一致")
        for row in self.feedback_set.feedback:
            matching = [a for a in self.attempts if a.feedback.metric == row.metric]
            if row.status in ("succeeded", "failed"):
                _vchk(len(matching) == 1, "终态反馈必须绑定唯一评分尝试")
                af = matching[0].feedback
                _vchk((af.status, af.score, af.failure_evidence) == (row.status, row.score, row.failure_evidence), "终态反馈与评分尝试内容不一致")
            _vchk(not (row.status == "not_applicable" and matching), "不适用指标不得绑定评分尝试")
        blocking = [d for d in self.diagnostics if d.code in HISTORICAL_BLOCKING_CODES]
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
        expected = sha256_text(canonical_json({"evidence": [i.model_dump(mode="json") for i in sorted(self.evidence, key=lambda r: r.evidence_id)], "feedback_set": self.feedback_set.model_dump(mode="json"), "attempts": [i.model_dump(mode="json") for i in sorted(self.attempts, key=lambda r: r.attempt_id)]}))
        _vchk(self.evidence_sha256 == expected, "回收证据摘要与原始证据/归一化结果不一致")
        return self

class _HistorySourceSummary(EvaluationContract):
    run_id: NonEmptyText
    dataset: DatasetIdentity
    source_sha256: Sha256
    payload_sha256: Sha256 | None = None
    rows_sha256: Sha256 | None = None
    projections_sha256: Sha256 | None = None
    coverage: FeedbackCoverage
    row_count: int = Field(ge=0)
    example_count: int = Field(ge=0)

class _HistoryBatch(EvaluationContract):
    schema_version: Literal["fit-agent-external-judge-feedback-collection-1"]
    content_sha256: Sha256
    run_id: NonEmptyText
    read_at: NonEmptyText
    source_assurance: Literal["declared_binding"]
    source: _HistorySourceSummary
    binding_sha256: Sha256
    binding: _HistoryBinding
    experiment: FeedbackExperimentSummary | None = None
    checkpoints: list[_HistoryRecord] = Field(min_length=1)
    status: Literal["complete", "pending", "blocked"]
    blocking: list[NonEmptyText] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_batch(self) -> Self:
        _vchk(self.run_id == self.source.run_id and self.run_id == self.binding.run_id, "回收批次的运行身份不一致")
        _vchk(self.binding_sha256 == sha256_text(canonical_json(self.binding.model_dump(mode="json"))), "回收批次的绑定摘要不一致")
        keys = [(i.checkpoint.scenario_id, i.checkpoint.event_id, i.checkpoint.checkpoint_id) for i in self.checkpoints]
        _vchk(len(set(keys)) == len(keys), "回收批次的检查点身份不能重复")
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
            for i in self.checkpoints:
                for a in i.attempts:
                    _vchk(a.source.experiment.experiment_id == e.experiment_id and a.cloud_feedback is not None and a.cloud_feedback.experiment_id == e.experiment_id, "评分尝试的实验身份与批次不一致")
        blocked, pending = any(i.status == "blocked" for i in self.checkpoints), any(i.status == "pending" for i in self.checkpoints)
        _vchk(self.status != "blocked" or (blocked and bool(self.blocking)), "阻断批次必须包含阻断检查点与依据")
        _vchk(self.status != "pending" or (not blocked and pending and not self.blocking), "待回收批次不得包含阻断依据")
        _vchk(self.status != "complete" or (not blocked and not pending and not self.blocking), "完成批次不得包含阻断或待回收检查点")
        _vchk(self.content_sha256 == _batch_content_sha256(self.model_dump(mode="json")), "回收批次内容摘要与正文不一致")
        return self

class _HistoryBatchReference(EvaluationContract):
    batch_id: NonEmptyText
    content_sha256: Sha256
    path: NonEmptyText
    read_at: NonEmptyText
    status: Literal["complete", "pending", "blocked"]

class _HistoryIndex(EvaluationContract):
    schema_version: Literal["fit-agent-external-judge-feedback-index-1"]
    run_id: NonEmptyText
    source_sha256: Sha256
    payload_sha256: Sha256 | None = None
    applicability_sha256: Sha256
    binding_sha256: Sha256
    experiment_id: NonEmptyText | None = None
    latest: NonEmptyText
    batches: list[_HistoryBatchReference] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_index(self) -> Self:
        ids = [i.batch_id for i in self.batches]
        if len(set(ids)) != len(ids):
            raise ValueError("回收索引的批次 ID 不能重复")
        if len({i.path for i in self.batches}) != len(self.batches):
            raise ValueError("回收索引的批次路径不能重复")
        if self.latest not in ids:
            raise ValueError("回收索引的最新批次不在批次列表中")
        return self

@dataclass(frozen=True)
class HistoricalCollection:
    index: _HistoryIndex
    batch: _HistoryBatch

    @property
    def latest_batch_id(self) -> str:
        return self.index.latest

    @property
    def batch_count(self) -> int:
        return len(self.index.batches)

def _load_historical_collection(run_dir: Path, run_id: str) -> HistoricalCollection | None:
    index_path = feedback_index_path(run_dir)
    if not index_path.is_file():
        return None
    try:
        doc = json.loads(index_path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise UploadBlocked(f"回收索引无法解析: {error}") from error
    schema = doc.get("schema_version") if isinstance(doc, dict) else None
    if schema == FEEDBACK_INDEX_SCHEMA:
        return None
    if schema != HISTORICAL_INDEX_SCHEMA:
        raise UploadBlocked(f"回收索引版本不受支持: {schema!r}")
    try:
        index = _HistoryIndex.model_validate(doc)
    except ValidationError as error:
        raise UploadBlocked("历史回收索引损坏，拒绝继续") from error
    if index.run_id != run_id:
        raise UploadBlocked("历史回收索引 run_id 与源运行不一致")
    ref = next(i for i in index.batches if i.batch_id == index.latest)
    rel = Path(ref.path)
    if rel.parent != Path(FEEDBACK_BATCH_DIR) or rel.name != f"{ref.batch_id}.json":
        raise UploadBlocked("回收索引包含非法批次路径")
    batch_path = feedback_dir(run_dir) / rel
    if batch_path.resolve().parent != (feedback_dir(run_dir) / FEEDBACK_BATCH_DIR).resolve():
        raise UploadBlocked("回收批次路径越界")
    if not batch_path.is_file():
        raise UploadBlocked("回收索引指向的批次文件缺失")
    try:
        batch_doc = json.loads(batch_path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise UploadBlocked(f"回收批次无法解析: {error}") from error
    try:
        batch = _HistoryBatch.model_validate(batch_doc)
    except ValidationError as error:
        raise UploadBlocked("历史回收批次损坏，拒绝继续") from error
    if batch.content_sha256 != ref.content_sha256 or batch.status != ref.status or _batch_id(batch.content_sha256) != ref.batch_id:
        raise UploadBlocked("回收批次与索引记录不一致")
    if batch.run_id != run_id:
        raise UploadBlocked("历史回收批次 run_id 与源运行不一致")
    return HistoricalCollection(index=index, batch=batch)

def load_external_scenario_source(source: Path, dataset: EvaluationDataset) -> ExternalScenarioSource:
    root, doc = _read_document(source)
    platform = _require_external(doc)
    run_id, purpose = doc.get("run_id"), doc.get("purpose")
    if not isinstance(run_id, str) or not run_id:
        raise ExternalSummaryError("运行摘要缺少 run_id")
    if root.name != run_id:
        raise ExternalSummaryError("源运行目录名称与 run_id 不一致")
    if purpose not in {"formal", "validation"}:
        raise ExternalSummaryError("运行摘要 purpose 非法")
    if doc.get("status") == "running":
        raise ExternalSummaryError("源运行仍在进行，拒绝读取未终结证据")
    result = ExternalScenarioSource(
        path=root / "sdk-run.json", root=root, dataset=dataset, document=doc, platform=platform,
        run_id=run_id, purpose=purpose, scoring_mode=doc.get("scoring_mode"),
        protocol_version=doc.get("protocol_version"), feedback_version=doc.get("feedback_version"),
        recorded_status=doc.get("status"),
    )
    all_ids = [s["scenario_id"] for s in dataset.scenarios]
    scope_ids = _scope_ids(doc)
    if purpose == "formal":
        result.expected_scenario_ids = list(all_ids)
        if scope_ids is None:
            _add(result.blocking, "正式运行缺少场景范围")
        elif set(scope_ids) != set(all_ids):
            _add(result.blocking, "正式场景必须覆盖全部批准场景")
    else:
        if scope_ids is None:
            _add(result.blocking, "定向运行缺少显式场景范围")
            result.expected_scenario_ids = list(all_ids)
        else:
            result.expected_scenario_ids = list(scope_ids)
    if unknown := sorted(set(result.expected_scenario_ids) - set(all_ids)):
        _add(result.blocking, f"运行范围包含未知场景: {unknown[:3]}")
    for issue in _metadata_issues(doc, dataset, purpose, platform):
        _add(result.blocking, issue)
    evidence: ExternalRunEvidence | None = None
    try:
        evidence = load_external_run(root, dataset)
    except UploadBlocked as error:
        _add(result.blocking, f"源证据校验失败: {error}")
    result.evidence = evidence
    applicability = None
    if evidence is not None:
        for issue in _request_issues(evidence, doc):
            _add(result.blocking, issue)
        if {r.scenario["scenario_id"] for r in evidence.scenarios} != set(result.expected_scenario_ids):
            _add(result.blocking, "运行样本未覆盖声明场景或包含范围外场景")
        try:
            applicability = load_external_applicability(evidence)
        except UploadBlocked as error:
            _add(result.blocking, f"适用性批准校验失败: {error}")
    result.applicability = applicability
    result.ledger = None if evidence is None else _coverage_ledger(evidence, applicability)
    verified = None
    if evidence is not None and applicability is not None:
        try:
            verified = load_verified_collection(root, dataset_dir=dataset.version_dir)
        except UploadBlocked as error:
            _add(result.blocking, f"反馈回收证据校验失败: {error}")
    if verified is not None:
        result.context, result.collection, result.latest = verified.context, verified.collection, verified.latest
        if verified.collection is not None:
            result.batch_id = verified.collection.index.latest
    else:
        try:
            result.history = _load_historical_collection(root, run_id)
        except UploadBlocked as error:
            _add(result.blocking, f"反馈回收证据校验失败: {error}")
        if result.history is not None:
            result.batch_id = result.history.latest_batch_id
    recomputed = _run_status(evidence)
    if result.recorded_status not in ("awaiting_external_scoring", "incomplete"):
        _add(result.blocking, f"运行状态非法: {result.recorded_status!r}")
    elif result.recorded_status != recomputed:
        _add(result.blocking, "运行状态与执行/断言重算结果不一致")
    for issue in _scenario_record_issues(doc, evidence, result.expected_scenario_ids):
        _add(result.blocking, issue)
    result.issues = list(result.blocking)
    _build_views(result)
    return result

def _active_batch(source: ExternalScenarioSource):
    return source.latest if source.latest is not None else (source.history.batch if source.history is not None else None)

def _build_views(source: ExternalScenarioSource) -> None:
    sc_by_id = {s["scenario_id"]: s for s in source.dataset.scenarios}
    ev_by_sc = {} if source.evidence is None else {r.scenario["scenario_id"]: r for r in source.evidence.scenarios}
    batch = _active_batch(source)
    records = {} if batch is None else {(r.checkpoint.scenario_id, r.checkpoint.event_id, r.checkpoint.checkpoint_id): r for r in batch.checkpoints}
    batch_status = None if batch is None else batch.status
    batch_blocking = [] if batch is None else list(batch.blocking)
    ledger_entries = {} if source.ledger is None else {(e["checkpoint"]["scenario_id"], e["checkpoint"]["event_id"], e["checkpoint"]["checkpoint_id"]): e for e in source.ledger["entries"]}
    binding = source.context.binding if source.context is not None else (source.history.batch.binding if source.history is not None else None)
    feedback_keys = {} if binding is None else {i.metric: i.feedback_key for i in binding.metrics}
    ev_exec = {} if source.evidence is None else {cp.key: cp.execution_sha256 for cp in source.evidence.checkpoints}
    for sid in source.expected_scenario_ids:
        scenario = sc_by_id.get(sid)
        if scenario is None:
            source.scenarios[sid] = ScenarioView(sid, "missing", {}, {}, blocking=[f"{sid}: 场景不在批准数据集中"])
            continue
        view = _build_scenario_view(
            scenario=scenario, record=ev_by_sc.get(sid),
            evidence_keys=[] if source.evidence is None else [cp.key for cp in source.evidence.checkpoints if cp.link.scenario_id == sid],
            evidence_execution=ev_exec, approved=source.applicability, ledger_entries=ledger_entries,
            records=records, collection_present=batch is not None, feedback_keys=feedback_keys, source_issues=[],
        )
        source.scenarios[sid] = view
        for issue in view.blocking:
            _add(source.blocking, issue)
    if batch_status is None:
        if source.collection is None and source.history is None:
            _add(source.blocking, "外部反馈尚未回收: 缺少 external-judge/decision-feedback/index.json")
        elif source.collection is not None:
            _add(source.blocking, "外部反馈回收索引缺失最新批次")
    elif batch_status == "pending":
        _add(source.blocking, "外部反馈最新批次仍待回收")
    elif batch_status == "blocked":
        _add(source.blocking, "外部反馈最新批次校验阻断: " + "; ".join(batch_blocking))
    source.issues = sorted(set(source.blocking))

def _mean(values: Sequence[float]) -> float | None:
    return mean(values) if values else None

def _scenario_metric_summary(metric: str, scenario: ScenarioView) -> dict[str, Any]:
    entries = [cp.entries[metric] for cp in scenario.checkpoints.values()]
    applicable = [e for e in entries if e.applicable is not False]
    counts = Counter(e.status for e in applicable)
    values = [e.score for e in applicable if e.status == "succeeded" and e.score is not None]
    succeeded = counts.get("succeeded", 0)
    missing_keys = [
        f"{cp.event_id}/{cp.checkpoint_id}" for cp in scenario.checkpoints.values()
        if cp.entries[metric].applicable is not False and cp.entries[metric].status in {"failed", "pending", "missing", "blocked", "unapproved"}
    ]
    return {"expected": len(entries), "applicable": len(applicable), "not_applicable": len(entries) - len(applicable), **{k: counts.get(k, 0) for k in ("succeeded", "failed", "pending", "missing", "blocked", "unapproved")}, "value": _mean(values), "complete": bool(values) and succeeded == len(applicable) and len(values) == len(applicable), "all_not_applicable": bool(entries) and not applicable, "missing_keys": missing_keys, "blocking": sorted({d for e in applicable for d in e.blocked}), "entries": {cp.checkpoint_id: {"event_id": cp.event_id, **{k: getattr(cp.entries[metric], k) for k in ("status", "score", "applicable", "approved", "detail", "feedback_status", "attempt_ids", "evidence_ids", "cloud_feedback_ids", "diagnostic_codes", "blocked")}} for cp in scenario.checkpoints.values()}}

def _aggregate_metric(metric: str, expected_ids: Sequence[str], scenarios: dict[str, ScenarioView]) -> dict[str, Any]:
    totals: Counter[str] = Counter()
    scenario_values: dict[str, Any] = {}
    available, complete, all_na = [], [], []
    empty_row = {**{k: 0 for k in _METRIC_COUNT_KEYS}, "value": None, "complete": False, "all_not_applicable": False, "missing_keys": [], "blocking": [], "entries": {}}
    for sid in expected_ids:
        sc = scenarios.get(sid)
        row = empty_row if sc is None or not sc.checkpoints else _scenario_metric_summary(metric, sc)
        for k in _METRIC_COUNT_KEYS:
            totals[k] += row[k]
        if row["value"] is not None:
            available.append(row["value"])
            if row["complete"]:
                complete.append(row["value"])
        if row["all_not_applicable"]:
            all_na.append(sid)
        scenario_values[sid] = dict(row)
    return {"metric": metric, "definition": METRIC_DEFINITIONS[metric], **{f"{k}_checkpoints": totals[k] for k in _METRIC_COUNT_KEYS}, "expected_scenarios": len(expected_ids), "available_scenarios": len(available), "complete_scenarios": len(complete), "all_not_applicable_scenarios": sorted(all_na), "mean_including_partial": _mean(available), "mean_complete_only": _mean(complete), "scenario_values": scenario_values}

def _execution_summary(source: ExternalScenarioSource) -> dict[str, Any]:
    observed = completed = exp_events = obs_events = ambiguous = 0
    context_gaps: list[dict[str, Any]] = []
    for sc in source.scenarios.values():
        observed += sc.state != "missing"
        completed += sc.state == "completed"
        exp_events += len(sc.execution.get("expected_events", []))
        obs_events += len(sc.execution.get("observed_events", []))
        for gap in sc.execution.get("context_gaps", []):
            context_gaps.append({"scenario_id": sc.scenario_id, **gap})
            ambiguous += bool(gap.get("ambiguous"))
    n = len(source.expected_scenario_ids)
    return {
        "expected_scenarios": n, "observed_scenarios": observed, "completed_scenarios": completed,
        "expected_events": exp_events, "observed_events": obs_events,
        "complete": observed == n and completed == n, "context_gaps": context_gaps, "ambiguous_context_gaps": ambiguous,
    }

def _assertion_summary(source: ExternalScenarioSource) -> dict[str, Any]:
    return assertion_totals([(sc.scenario_id, sc.assertions) for sc in source.scenarios.values()])

def _coverage_summary(source: ExternalScenarioSource, metrics: dict[str, dict[str, Any]], execution: dict[str, Any]) -> dict[str, Any]:
    ev_keys = {r.key for r in (source.evidence.checkpoints if source.evidence else ())}
    observed = source.expected_checkpoints & ev_keys
    return {"expected_scenarios": len(source.expected_scenario_ids), "observed_scenarios": execution["observed_scenarios"], "completed_scenarios": execution["completed_scenarios"], "scenario_ids": list(source.expected_scenario_ids), "missing_scenarios": sorted(sid for sid in source.expected_scenario_ids if source.scenarios.get(sid) is None or source.scenarios[sid].state == "missing"), "expected_events": execution["expected_events"], "observed_events": execution["observed_events"], "expected_checkpoints": len(source.expected_checkpoints), "observed_checkpoints": len(observed), "missing_checkpoints": sorted("/".join(k) for k in source.expected_checkpoints - observed), "checkpoint_classification": {} if source.ledger is None else dict(source.ledger["counts"]), "metrics": {m: {k: r[f"{k}_checkpoints"] for k in _METRIC_COUNT_KEYS} for m, r in metrics.items()}, "dimension_identity": DIMENSION_IDENTITY}

def _iter_batch_records(source: ExternalScenarioSource) -> list[Any]:
    batch = _active_batch(source)
    return [] if batch is None else list(batch.checkpoints)

def _judge_summary(source: ExternalScenarioSource) -> dict[str, Any]:
    binding = source.context.binding if source.context is not None else (source.history.batch.binding if source.history is not None else None)
    if binding is None:
        return {"source_assurance": SOURCE_ASSURANCE, "limitations": list(SOURCE_ASSURANCE_LIMITS), "declared": None, "model_versions": {}, "batch_read_at": None}
    versions: dict[str, dict[str, Any]] = {}
    for metric in EXTERNAL_JUDGE_METRICS:
        reported: set[str] = set()
        unreported = attempts = 0
        for rec in _iter_batch_records(source):
            for a in rec.attempts:
                if a.feedback.metric != metric:
                    continue
                attempts += 1
                if a.model.model_version.kind == "reported":
                    reported.add(a.model.model_version.version)
                else:
                    unreported += 1
        versions[metric] = {"attempts": attempts, "reported": sorted(reported), "unreported": unreported}
    batch = _active_batch(source)
    ev = binding.evaluator
    return {"source_assurance": SOURCE_ASSURANCE, "limitations": list(SOURCE_ASSURANCE_LIMITS), "declared": {"provider": ev.provider, "evaluator": ev.evaluator, "evaluator_id": ev.evaluator_id, "model_alias": ev.model_alias, "config_sha256": ev.config_sha256, "state_mapping": binding.state_mapping.model_dump(mode="json"), "metrics": [{k: getattr(i, k) for k in ("metric", "feedback_key", "question_id", "question_sha256", "rubric_id", "rubric_sha256")} for i in binding.metrics]}, "model_versions": versions, "batch_read_at": None if batch is None else batch.read_at}

def _identity_summary(source: ExternalScenarioSource) -> dict[str, Any]:
    doc = source.document
    paths: dict[str, str | None] = {"source": _display_path(source.root), "sdk_run": _display_path(None if source.root is None else source.root / "sdk-run.json")}
    if source.root is not None:
        d = external_dir(source.root)
        paths.update({
            "applicability": _display_path(d / "applicability.json"), "payload": _display_path(d / "checkpoints-payload.json"),
            "coverage_ledger": _display_path(d / "coverage-ledger.json"), "dataset_receipt": _display_path(d / "checkpoint-dataset.json"),
            "experiment_receipt": _display_path(d / "checkpoint-experiment.json"), "feedback_index": _display_path(d / "decision-feedback" / "index.json"),
            "feedback_batch": _display_path(None if source.batch_id is None else d / "decision-feedback" / "batches" / f"{source.batch_id}.json"),
        })
    ctx = source.context if source.context is not None else (source.history.batch if source.history is not None else None)
    batch = _active_batch(source)
    batches_count = len(source.collection.batches) if source.collection is not None else (source.history.batch_count if source.history is not None else 0)
    return {"dataset": doc.get("dataset"), "code": doc.get("code_identity"), "generation": doc.get("generation"), "index": doc.get("index"), "source_sha256": None if source.evidence is None else source.evidence.source_sha256, "payload_sha256": None if ctx is None else ctx.source.payload_sha256, "rows_sha256": None if ctx is None else ctx.source.rows_sha256, "projections_sha256": None if ctx is None else ctx.source.projections_sha256, "applicability_sha256": None if ctx is None else ctx.binding.applicability_sha256, "binding_sha256": None if ctx is None else ctx.binding_sha256, "projections": {"rows": 0 if ctx is None else ctx.source.row_count, "examples": 0 if ctx is None else ctx.source.example_count}, "experiments": {"scenario": doc.get("experiment"), "checkpoint_judge": None if ctx is None or ctx.experiment is None else ctx.experiment.model_dump(mode="json")}, "collection": {"index_present": source.collection is not None or source.history is not None, "latest": None if source.collection is None else source.collection.index.latest, "batch_id": source.batch_id, "batch_status": None if batch is None else batch.status, "content_sha256": None if batch is None else batch.content_sha256, "read_at": None if batch is None else batch.read_at, "batches": batches_count}, "paths": paths}

def _release(
    *, source: ExternalScenarioSource, scope_name: str, formal: bool,
    execution: dict[str, Any], assertions: dict[str, Any],
    metrics: dict[str, dict[str, Any]], retrieval_blocking: Sequence[str],
) -> dict[str, Any]:
    all_entries = [v for r in metrics.values() for sc in r["scenario_values"].values() for v in sc["entries"].values()]
    applicable = [v for v in all_entries if v["applicable"] is not False]
    counts = Counter(v["status"] for v in applicable)
    succeeded, failed, pending, missing, blocked, unapproved = (counts[k] for k in ("succeeded", "failed", "pending", "missing", "blocked", "unapproved"))
    not_applicable = sum(1 for v in all_entries if v["status"] == "not_applicable")
    batch = _active_batch(source)
    latest_status = None if batch is None else batch.status
    no_gaps = not (blocked or pending or missing or unapproved)
    checks = {
        "scope_formal": formal, "execution_complete": execution["complete"],
        "assertions_complete": assertions["complete"], "assertions_passed": assertions["passed_all"],
        "feedback_evidence_complete": latest_status == "complete" and failed + succeeded == len(applicable) and no_gaps,
        "generation_scoring_succeeded": bool(applicable) and succeeded == len(applicable) and no_gaps,
        "generation_all_not_applicable": not applicable and not_applicable > 0 and latest_status == "complete",
        "retrieval_gates_passed": not retrieval_blocking,
    }
    blocking_issues = [*source.blocking, *retrieval_blocking]
    for cond, msg in (
        (not formal, "release:定向验证范围不能作为有效发布"),
        (latest_status is None, "外部生成评分尚未回收"),
        (latest_status == "pending", "外部生成评分最新批次仍待回收"),
        (latest_status == "blocked", "外部生成评分最新批次校验阻断"),
        (bool(failed), f"外部生成评分存在失败检查点: {failed}"),
        (bool(pending), f"外部生成评分待回收检查点: {pending}"),
        (bool(missing), f"外部生成评分缺失检查点: {missing}"),
        (bool(blocked), f"外部生成评分校验阻断检查点: {blocked}"),
        (bool(unapproved), f"外部适用性未批准检查点: {unapproved}"),
        (not execution["complete"], "执行未完整完成"),
        (not assertions["complete"], "确定性断言未完整执行"),
        (not assertions["passed_all"], "确定性断言未全部通过"),
    ):
        if cond:
            _add(blocking_issues, msg)
    return {
        "effective": formal and not blocking_issues, "scope": scope_name, "formal_scope": formal,
        "blocking_issues": sorted(set(blocking_issues)), "checks": checks, "quality_reviewed": False,
        "generation_counts": {"applicable": len(applicable), "succeeded": succeeded, "failed": failed,
                              "pending": pending, "missing": missing, "blocked": blocked,
                              "unapproved": unapproved, "not_applicable": not_applicable},
    }

def build_summary(
    source: ExternalScenarioSource, *, scope: str = "auto",
    retrieval: dict[str, Any] | None = None, retrieval_blocking: Sequence[str] = (),
) -> dict[str, Any]:
    if scope not in ("auto", "formal", "validation"):
        raise ExternalSummaryError(f"未知 scope: {scope!r}")
    assert source.dataset is not None
    full = source.purpose == "formal" and set(source.expected_scenario_ids) == {s["scenario_id"] for s in source.dataset.scenarios}
    if scope == "formal":
        scope_name, formal = "formal", full
        if not full:
            _add(source.blocking, "scope:定向验证范围不能作为正式发布")
    elif scope == "validation":
        scope_name, formal = "validation", False
        _add(source.warnings, "scope:定向验证范围仅用于诊断")
    else:
        scope_name, formal = ("formal" if full else "validation"), full
    metrics = {m: _aggregate_metric(m, source.expected_scenario_ids, source.scenarios) for m in EXTERNAL_JUDGE_METRICS}
    execution, assertions = _execution_summary(source), _assertion_summary(source)
    coverage = _coverage_summary(source, metrics, execution)
    release = _release(source=source, scope_name=scope_name, formal=formal, execution=execution,
                       assertions=assertions, metrics=metrics, retrieval_blocking=retrieval_blocking)
    scenario_rows = {}
    for sid in source.expected_scenario_ids:
        view = source.scenarios.get(sid)
        if view is None:
            scenario_rows[sid] = {"state": "missing", "execution": {}, "assertions": {}, "metrics": {}, "checkpoints": {},
                                  "issues": [f"{sid}: 场景不在批准数据集中"], "blocking": [f"{sid}: 场景不在批准数据集中"]}
            continue
        scenario_rows[sid] = {
            "state": view.state, "execution": view.execution, "assertions": view.assertions,
            "metrics": {m: _scenario_metric_summary(m, view) for m in EXTERNAL_JUDGE_METRICS},
            "checkpoints": {k[2]: {"event_id": k[1], "classification": cp.classification, "execution_sha256": cp.execution_sha256,
                                   "evidence_missing": cp.evidence_missing, "record_status": cp.record_status, "blocked": cp.blocked}
                            for k, cp in view.checkpoints.items()},
            "issues": list(view.issues), "blocking": list(view.blocking),
        }
    batch = _active_batch(source)
    return {"schema": EXTERNAL_SUMMARY_SCHEMA, "platform": source.platform, "scoring_mode": "external", "protocol_version": EXTERNAL_PROTOCOLS[source.platform], "feedback_version": EXTERNAL_FEEDBACK_VERSION, "run_id": source.run_id, "scope": scope_name, "formal_scope": formal, "generated_at": datetime.now(UTC).isoformat(), "definitions": {"metrics": METRIC_DEFINITIONS, "aggregation": AGGREGATION_RULES, "score_semantics": "两项分数均为 Noul 概率，不能解释为正确声明比例。", "source_assurance": {"kind": SOURCE_ASSURANCE, "limitations": list(SOURCE_ASSURANCE_LIMITS)}}, "sources": {"scenario": {"path": _display_path(source.path), "root": _display_path(source.root), "run_id": source.run_id, "platform": source.platform, "purpose": source.purpose, "scoring_mode": source.scoring_mode, "protocol_version": source.protocol_version, "feedback_version": source.feedback_version, "recorded_status": source.recorded_status, "dataset_identity": source.document.get("dataset"), "issues": list(source.issues)}, "retrieval": retrieval or {}}, "identity": _identity_summary(source), "judge": _judge_summary(source), "execution": execution, "assertions": assertions, "coverage": coverage, "generation": {"status": "all_not_applicable" if release["checks"]["generation_all_not_applicable"] else ("succeeded" if release["checks"]["generation_scoring_succeeded"] else "incomplete"), "metrics": metrics}, "retrieval": retrieval or {}, "scenarios": scenario_rows, "source_assurance": SOURCE_ASSURANCE, "warnings": sorted(set(source.warnings)), "release": release, "feedback_status": "absent" if batch is None else batch.status}

def report_lines(summary: dict[str, Any]) -> list[str]:
    rel, checks, ident, judge = summary["release"], summary["release"]["checks"], summary["identity"], summary["judge"]
    exec_s, asrt, cov = summary["execution"], summary["assertions"], summary["coverage"]
    yn = lambda v: "是" if v else "否"  # noqa: E731
    lines = [
        f"# 外部裁判汇总 `{summary['run_id']}`", "",
        f"- 协议：`{summary['scoring_mode']}` / `{summary['protocol_version']}` / feedback v{summary['feedback_version']}。",
        f"- 范围：{'正式全量' if summary['formal_scope'] else '定向验证（仅诊断）'}。",
        f"- 有效发布：{yn(rel['effective'])}。",
        f"- 执行完成：{yn(checks['execution_complete'])}；反馈证据齐备：{yn(checks['feedback_evidence_complete'])}；生成评分成功：{yn(checks['generation_scoring_succeeded'])}；全 N/A：{yn(checks['generation_all_not_applicable'])}。",
        f"- 反馈批次：`{ident['collection']['batch_id'] or '未回收'}`；状态 `{summary['feedback_status']}`；content `{ident['collection']['content_sha256'] or '未采集'}`。",
        f"- 来源保证：`{summary['source_assurance']}`。", "", "## 外部指标", "",
        *_table(
            ["指标", "预期", "适用", "N/A", "成功", "失败", "待回收", "缺失", "阻断", "未批准", "有值场景", "完整场景", "预期场景", "含部分成功均值", "仅完整成功均值"],
            [[m, *(r[f"{k}_checkpoints"] for k in _METRIC_COUNT_KEYS), r["available_scenarios"], r["complete_scenarios"], r["expected_scenarios"],
              _format(r["mean_including_partial"]), _format(r["mean_complete_only"])] for m, r in summary["generation"]["metrics"].items()],
        ), "",
        "- 场景内为该指标成功检查点均值；场景间为有值场景等权宏平均。",
        "- 分数为 Noul 概率；真实 0 分进入均值，失败、缺失、待回收、阻断与 N/A 不进入数值分母。", "",
        "## 覆盖", "",
        f"- 场景：预期 {cov['expected_scenarios']}；已观察 {exec_s['observed_scenarios']}；执行完成 {exec_s['completed_scenarios']}。",
        f"- 事件：预期 {exec_s['expected_events']}；已观察 {exec_s['observed_events']}。",
        f"- 检查点：预期 {cov['expected_checkpoints']}；已观察 {cov['observed_checkpoints']}；缺失 {len(cov['missing_checkpoints'])}。",
    ]
    if cls := cov["checkpoint_classification"]:
        lines.append("- 检查点分类：" + "；".join(f"{k} {v}" for k, v in sorted(cls.items())) + "。")
    lines.extend([
        "- 检查点分类与指标状态是不同维度；指标 expected = applicable + N/A，applicable = succeeded + failed + pending + missing + blocked + unapproved。", "",
        "## 确定性断言与执行", "",
        f"- 断言：预期 {asrt.get('expected', 0)}；已执行 {asrt.get('observed', 0)}；通过 {asrt.get('passed', 0)}；失败 {asrt.get('failed', 0)}；绑定错误 {asrt.get('binding_errors', 0)}；运行器错误 {asrt.get('runner_errors', 0)}；缺失检查点 {len(asrt.get('missing_checkpoints', []))}。",
        f"- 上下文缺口：{len(exec_s.get('context_gaps', []))}；无法绑定 {exec_s.get('ambiguous_context_gaps', 0)}。",
        f"- 生成证据状态：{summary['generation']['status']}。", "", "## 场景明细", "",
    ])
    for sid, row in summary["scenarios"].items():
        lines.extend([f"### `{sid}`", "", f"- 状态：{row['state']}；断言 {row['assertions'].get('status', 'missing')}。", ""])
        lines.extend(_table(
            ["指标", "场景分数", "适用", "成功", "失败", "待回收", "缺失", "阻断", "未批准", "完整", "缺失键"],
            [[m, _format(mr["value"]), *(mr[k] for k in ("applicable", "succeeded", "failed", "pending", "missing", "blocked", "unapproved")),
              yn(mr["complete"]), ", ".join(mr["missing_keys"]) or "无"] for m, mr in row["metrics"].items()],
        ))
        if row["blocking"]:
            lines.extend(["", *(f"- 阻断：{i}" for i in row["blocking"])])
        lines.append("")
    lines.extend(["## 检索证据", "", f"- 检索来源状态：`{summary['retrieval'].get('overall_status', '未采集')}`；三组完整：{yn(summary['retrieval'].get('all_groups_complete'))}。"])
    for group, res in (summary["retrieval"].get("groups") or {}).items():
        lines.append(f"- `{group}`：状态 `{res.get('status')}`；指标 {json.dumps(res.get('metrics'), ensure_ascii=False, sort_keys=True)}。")
    declared = judge.get("declared") or {}
    lines.extend([
        "", "## 身份与来源", "",
        f"- 源运行目录：`{ident['paths'].get('source')}`。",
        f"- 批准数据：version `{(ident.get('dataset') or {}).get('version', '未采集')}`；manifest `{(ident.get('dataset') or {}).get('manifest_sha256', '未采集')}`。",
        f"- 场景代码：`{(ident.get('code') or {}).get('commit', '未采集')}`；dirty `{(ident.get('code') or {}).get('dirty')}`。",
        f"- 物理索引：`{(ident.get('index') or {}).get('collection', '未采集')}`；清单 `{(ident.get('index') or {}).get('manifest_sha256', '未采集')}`。",
        f"- 源证据：source `{ident.get('source_sha256') or '未采集'}`；payload `{ident.get('payload_sha256') or '未采集'}`；applicability `{ident.get('applicability_sha256') or '未采集'}`；binding `{ident.get('binding_sha256') or '未采集'}`。",
        f"- 原始场景实验：`{(ident['experiments'].get('scenario') or {}).get('id', '未采集')}`。",
        f"- 检查点裁判实验：`{(ident['experiments'].get('checkpoint_judge') or {}).get('experiment_id', '未采集')}`。",
        f"- Evaluator 声明：provider `{declared.get('provider') or '未采集'}`；evaluator `{declared.get('evaluator') or '未采集'}`；别名 `{declared.get('model_alias') or '未采集'}`。",
    ])
    lines.extend(f"- `{m}` 模型版本：reported {v['reported'] or '无'}；unreported {v['unreported']}。" for m, v in judge.get("model_versions", {}).items())
    lines.extend(["", "## 来源限制", "", *(f"- {i}" for i in judge["limitations"])])
    return append_release_sections(lines, rel, summary["warnings"], note="- 发布有效仅表示证据与流程门禁满足；没有人工质量审阅时，裁判准确性未被验收。")
