import argparse
import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from typing import Any, Sequence

from evaluation import external_summary as es
from evaluation import langfuse_retrieval as lfr
from evaluation import langfuse_scenarios as lfs
from evaluation import langsmith_retrieval as lsr
from evaluation import langsmith_scenarios as lss
from evaluation import summary as sm
from evaluation._reporting import (
    HEX64_RE,
    add_issue,
    append_release_sections,
    atomic_write,
    check_dict_mismatches,
    check_equal,
    check_key_mismatches,
    check_scope_ids,
    collect_records,
    combined_source_issues,
    coverage_complete,
    display_path,
    display_value,
    duration_seconds,
    is_hex64,
    md_table,
    parse_json_dict,
    parse_summary_args,
    read_json_checked,
    release_payload,
    resolve_source,
    safe_relative,
    valid_model_identity,
    write_summary_bundle,
)
from evaluation.contracts import RETRIEVAL_METRICS
from evaluation.dataset import (
    BACKEND,
    DatasetError,
    EvaluationDataset,
    load_for_evaluation,
)
from evaluation.generation_scoring import run_judge_identity
from evaluation.scenario_evidence import sha256_text
from evaluation.scenarios import (
    ScenarioArtifact,
    ScenarioExecution,
    build_execution_plan,
    frozen_scenario_sha256,
    load_execution,
    scenario_plan,
    select_scenarios,
)
from evaluation.scenarios import code_identity as scenario_code_identity

SUMMARY_SCHEMA = sm.SUMMARY_SCHEMA
RETRIEVAL_SCHEMA = lsr.SCHEMA
SCENARIO_SCHEMA = lss.SCHEMA
RETRIEVAL_PLATFORMS = {lfr.SCHEMA: es.LANGFUSE_PLATFORM, lsr.SCHEMA: es.LANGSMITH_PLATFORM}
SCENARIO_PLATFORMS = {lfs.SCHEMA: es.LANGFUSE_PLATFORM, lss.SCHEMA: es.LANGSMITH_PLATFORM}
PLATFORM_LABELS = es.PLATFORM_LABELS
START_MARKER = "<!-- sdk-summary:start -->"
END_MARKER = "<!-- sdk-summary:end -->"
HEX64 = HEX64_RE
GROUP_ORDER = tuple(lfr.GROUPS)
OPTIONAL_GROUPS = (lfr.RERANK_GROUP,)
_RECORD_SAMPLE_KEYS = (
    "status", "execution_status", "execution_sha256", "scoring_relative",
    "scoring_sha256", "feedback_version", "feedback", "incomplete", "sdk_run_id", "run_error",
)
_add = add_issue
_display_path = display_path
_resolve_source = resolve_source
_read_json = read_json_checked
_duration_seconds = duration_seconds
_value = display_value
_atomic_write = atomic_write

def _retrieval_sdk_module(document: dict):
    return lfr if document.get("schema") == lfr.SCHEMA else lsr

def _scenario_sdk_module(document: dict):
    return lfs if document.get("schema") == lfs.SCHEMA else lss

def _sdk_label(sdk) -> str:
    return PLATFORM_LABELS[es.LANGFUSE_PLATFORM] if sdk in (lfr, lfs) else PLATFORM_LABELS[es.LANGSMITH_PLATFORM]

class SDKSummaryError(RuntimeError):
    pass

@dataclass
class RetrievalGroupResult:
    group: str
    expected_ids: list[str] = field(default_factory=list)
    samples: dict[str, dict] = field(default_factory=dict)
    duplicate_ids: list[str] = field(default_factory=list)
    missing_ids: list[str] = field(default_factory=list)
    extra_ids: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    recorded_status: str | None = None
    recomputed_status: str = "incomplete"
    coverage: dict = field(default_factory=dict)
    metrics: dict | None = None
    engine: dict | None = None
    index: dict = field(default_factory=dict)
    vector_cache_identity_sha256: str | None = None
    vector_cache_required: bool | None = None
    experiment: dict = field(default_factory=dict)
    concurrency: dict = field(default_factory=dict)
    milvus_rpc: dict = field(default_factory=dict)
    latency: dict = field(default_factory=dict)
    remote_feedback: dict[str, dict] = field(default_factory=dict)
    local_scores: dict[str, dict] = field(default_factory=dict)
    unknown_candidates: dict[str, list[str]] = field(default_factory=dict)
    error: str | None = None

@dataclass
class _SourceBase:
    path: Path | None = None
    root: Path | None = None
    available: bool = False
    document: dict = field(default_factory=dict)
    platform: str | None = None
    issues: list[str] = field(default_factory=list)
    run_id: str | None = None
    purpose: str | None = None
    recorded_status: str | None = None
    recomputed_status: str = "missing"
    dataset_identity: dict = field(default_factory=dict)
    code_identity: dict = field(default_factory=dict)
    parameters: dict = field(default_factory=dict)
    expected_ids: list[str] = field(default_factory=list)
    started_at: str | None = None
    finished_at: str | None = None

@dataclass
class RetrievalSource(_SourceBase):
    groups: dict[str, RetrievalGroupResult] = field(default_factory=dict)

@dataclass
class ScenarioSample:
    scenario_id: str
    example_id: str
    recorded_status: str | None = None
    recomputed_state: str = "missing"
    execution: ScenarioExecution | None = None
    artifact: ScenarioArtifact | None = None
    feedback: dict[str, float] = field(default_factory=dict)
    expected_feedback: dict[str, float] = field(default_factory=dict)
    incomplete: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    run_start_time: str | None = None
    run_end_time: str | None = None
    scoring_relative: str | None = None
    scoring_sha256: str | None = None
    execution_sha256: str | None = None
    execution_status: str | None = None
    run_error: str | None = None
    sdk_run_id: str | None = None
    checkpoints: dict = field(default_factory=dict)
    assertions: dict = field(default_factory=dict)

@dataclass
class ScenarioSource(_SourceBase):
    generation: dict = field(default_factory=dict)
    judge: dict = field(default_factory=dict)
    index: dict = field(default_factory=dict)
    samples: dict[str, ScenarioSample] = field(default_factory=dict)
    aggregates: dict[str, sm.ScenarioAggregate] = field(default_factory=dict)
    evidence: list = field(default_factory=list)
    attempt_models: set[str] = field(default_factory=set)
    retrieval_records: list = field(default_factory=list)
    experiment: dict = field(default_factory=dict)
    concurrency: dict = field(default_factory=dict)
    coverage_recorded: dict = field(default_factory=dict)
    scenario_records: dict[str, dict] = field(default_factory=dict)
    feedback_version: int | None = None
    run_judge_identity: dict | None = None
    metric_identities: dict[str, list[dict]] = field(default_factory=dict)

def _safe_relative(value: Any, root: Path, label: str) -> Path:
    return safe_relative(value, root, label, SDKSummaryError)

def _identity_mismatches(recorded: Any, actual: dict, label: str) -> list[str]:
    return check_dict_mismatches(recorded, actual, label, missing_msg=f"{label} 缺少身份")

def _code_identity_mismatches(recorded: Any, current: dict, label: str, keys: Sequence[str]) -> list[str]:
    return check_key_mismatches(recorded, current, keys, label)

def _latency_report(samples: Sequence[dict]) -> dict:
    values = [v for s in samples if (v := _duration_seconds(s.get("run_start_time"), s.get("run_end_time"))) is not None]
    if not values:
        return {"count": 0, "min_seconds": None, "mean_seconds": None, "max_seconds": None}
    return {"count": len(values), "min_seconds": min(values), "mean_seconds": mean(values), "max_seconds": max(values)}

def _query_row(dataset: EvaluationDataset, query_id: str) -> dict:
    return next(i for i in dataset.queries if i["query_id"] == query_id)

def _expected_labels(dataset: EvaluationDataset, query_id: str) -> list[dict]:
    return sorted([{"exercise_id": i["corpus_id"], "grade": i["grade"]} for i in dataset.qrels if i["query_id"] == query_id],
                  key=lambda r: r["exercise_id"])

def _validate_retrieval_sample(
    *, rm, dataset: EvaluationDataset, group: str, query_id: str, sample: dict,
    group_data: dict, expected_example_id: str | None, reviewed: dict[str, set[str]],
) -> tuple[dict, list[str]]:
    if sample.get("status") != "complete":
        return {}, [f"样本状态为 {sample.get('status')}"]
    outputs, reference = sample.get("outputs"), sample.get("reference_outputs")
    if not isinstance(outputs, dict) or not isinstance(reference, dict):
        return {}, ["样本缺少 outputs 或 reference_outputs"]
    issues = [msg for cond, msg in (
        (outputs.get("query_id") != query_id, "outputs query_id 不一致"),
        (reference.get("query_id") != query_id, "reference_outputs query_id 不一致"),
        (sample.get("example_id") != expected_example_id, "样例 ID 与 SDK 数据集映射不一致"),
        (outputs.get("strategy") != group, "outputs 检索组不一致"),
    ) if cond]
    if group == rm.RERANK_GROUP:
        if outputs.get("experiment") != rm.support.EXPERIMENT_RERANK:
            issues.append("outputs 重排实验身份不一致")
        baseline = outputs.get("baseline")
        if not isinstance(baseline, dict):
            issues.append("outputs 缺少同池基线")
        elif baseline.get("candidate_pool") != outputs.get("candidate_pool"):
            issues.append("outputs 同池候选不一致")
        if not isinstance(outputs.get("rerank"), dict):
            issues.append("outputs 缺少重排证据")
    if outputs.get("dataset_content_sha256") != dataset.content_sha256:
        issues.append("outputs 数据摘要不一致")
    check_equal(outputs, group_data, ("parameters", "index_collection", "index_manifest_sha256", "vector_cache_identity_sha256"),
                lambda k: f"outputs { {'parameters': '检索参数', 'index_collection': '物理索引集合', 'index_manifest_sha256': '物理索引清单', 'vector_cache_identity_sha256': '查询向量缓存身份'}[k] }不一致", issues)
    query = _query_row(dataset, query_id)
    for cond, msg in (
        (reference.get("labels") != _expected_labels(dataset, query_id), "reference_outputs 金标与批准数据不一致"),
        (reference.get("expect_empty") is not query["expect_empty"], "reference_outputs 空答案标记与批准数据不一致"),
        (reference.get("scenario_id") != query["scenario_id"], "reference_outputs 场景 ID 与批准数据不一致"),
    ):
        if cond:
            issues.append(msg)
    try:
        binding = rm.dataset_binding(dataset)
        expected = rm.expected_feedback(group, {"query_id": query_id, "dataset": binding}, outputs, reference, binding, reviewed)
    except Exception as error:
        return {}, [f"评分重验失败: {type(error).__name__}: {error}"]
    recorded = sample.get("feedback")
    if not isinstance(recorded, dict):
        issues.append("样本缺少 feedback")
        recorded = {}
    if set(recorded) != set(expected):
        issues.append("feedback 指标集合与重验结果不一致")
    diffs = {k: abs(float(recorded[k]) - expected[k]) for k in set(expected) & set(recorded)}
    issues.extend(f"feedback 与重验结果不一致: {k}" for k, v in diffs.items() if v > rm.REMOTE_SCORE_TOLERANCE)
    return {"local": expected, "remote": {k: float(v) for k, v in recorded.items()},
            "max_feedback_difference": max(diffs.values(), default=0.0),
            "outputs": outputs, "reference": reference, "sample": sample}, issues

def _summarize_retrieval_rows(rows: Sequence[dict]) -> dict:
    positives = [r for r in rows if not r["expect_empty"]]
    empties = [r for r in rows if r["expect_empty"]]
    res = {"queries": len(rows), "with_labels": len(positives), "empty_expectation_queries": len(empties),
           "empty_returned": sum(1 for r in empties if r["scores"].get("false_return") == 1.0)}
    for m in RETRIEVAL_METRICS:
        res[m] = mean(r["scores"][m] for r in positives) if positives else None
    res["false_return_rate"] = mean(r["scores"]["false_return"] for r in empties) if empties else None
    return res

def _group_rows(rows: Sequence[dict], key: str) -> dict[str, dict]:
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        val = row.get(key)
        for item in (val if isinstance(val, list) else [val or "unknown"]):
            grouped.setdefault(str(item), []).append(row)
    return {name: _summarize_retrieval_rows(sel) for name, sel in sorted(grouped.items())}

def _retrieval_group(
    *, rm, group: str, data: Any, dataset: EvaluationDataset, expected_rows: list[dict],
    run_parameters: dict, run_purpose: str | None, example_ids: dict, source_issues: list[str],
) -> RetrievalGroupResult:
    result = RetrievalGroupResult(group=group, expected_ids=[r["query_id"] for r in expected_rows])
    result.recorded_status = data.get("status") if isinstance(data, dict) else None
    if not isinstance(data, dict):
        result.error = "检索组产物缺失"
        _add(result.issues, result.error)
        _add(source_issues, f"检索组 {group}: {result.error}")
        return result
    result.error = data.get("error")
    result.index = {"collection": data.get("index_collection"), "manifest_sha256": data.get("index_manifest_sha256"), "build_id": data.get("index_build_id")}
    result.vector_cache_identity_sha256 = data.get("vector_cache_identity_sha256")
    result.vector_cache_required = data.get("vector_cache_required")
    result.experiment = {k: data.get(k) for k in ("experiment_id", "experiment_name", "experiment_url")}
    result.concurrency, result.milvus_rpc = data.get("concurrency") or {}, data.get("milvus_rpc") or {}
    max_in_flight = result.concurrency.get("max_in_flight")
    raw_samples = data.get("samples")
    raw_count = len(raw_samples) if isinstance(raw_samples, list) else 0
    for cond, msg in (
        (data.get("group") != group, "group 字段不一致"),
        (data.get("purpose") != run_purpose, "purpose 与检索运行不一致"),
        (data.get("parameters") != run_parameters, "检索参数与运行记录不一致"),
        (not result.index["collection"], "缺少物理索引集合"),
        (not is_hex64(result.index["manifest_sha256"]), "物理索引清单摘要非法"),
        (bool(result.vector_cache_required and not is_hex64(result.vector_cache_identity_sha256)), "查询向量缓存身份缺失或非法"),
        (not result.experiment["experiment_id"], f"缺少 {_sdk_label(rm)} 实验 ID"),
        (not isinstance(max_in_flight, int) or max_in_flight > rm.MAX_CONCURRENCY, "并发在途数超过冻结上限"),
        (raw_count > 1 and max_in_flight is not None and max_in_flight <= 1, "未观察到查询重叠执行"),
        (result.concurrency.get("overlap_pairs") is not None and result.concurrency["overlap_pairs"] <= 0, "并发重叠对为 0"),
    ):
        if cond:
            _add(result.issues, msg)
    if not isinstance(raw_samples, list):
        result.error = "检索组缺少样本"
        _add(result.issues, result.error)
        _add(source_issues, f"检索组 {group}: {result.error}")
        result.recomputed_status = "incomplete"
        return result
    by_query: dict[str, dict] = {}
    duplicates: set[str] = set()
    for sample in raw_samples:
        qid = sample.get("query_id") if isinstance(sample, dict) else None
        if not isinstance(qid, str) or not qid:
            _add(result.issues, "样本缺少 query_id")
        elif qid in by_query:
            duplicates.add(qid)
        else:
            by_query[qid] = sample
    result.samples, result.duplicate_ids = by_query, sorted(duplicates)
    reviewed = dataset.reviewed_corpus_ids()
    result.unknown_candidates = dataset.unreviewed_candidates({
        qid: s["outputs"]["candidate_pool"] for qid, s in by_query.items()
        if isinstance(s.get("outputs"), dict) and isinstance(s["outputs"].get("candidate_pool"), list)
    })
    exp_set = set(result.expected_ids)
    result.missing_ids, result.extra_ids = sorted(exp_set - set(by_query)), sorted(set(by_query) - exp_set)
    for cond, msg in (
        (bool(result.duplicate_ids), f"样本 query_id 重复: {result.duplicate_ids[:3]}"),
        (bool(result.missing_ids), f"样本缺失: {result.missing_ids[:3]}"),
        (bool(result.extra_ids), f"样本包含未知 query_id: {result.extra_ids[:3]}"),
        (len(by_query) != len(result.expected_ids), "样本数量与批准查询集不一致"),
    ):
        if cond:
            _add(result.issues, msg)
    complete_samples, per_query = [], {}
    for qid in result.expected_ids:
        sample = by_query.get(qid)
        if sample is None or qid in result.unknown_candidates:
            continue
        checked, s_issues = _validate_retrieval_sample(
            rm=rm, dataset=dataset, group=group, query_id=qid, sample=sample,
            group_data=data, expected_example_id=example_ids.get(qid), reviewed=reviewed,
        )
        for issue in s_issues:
            _add(result.issues, f"{qid}: {issue}")
        if checked:
            complete_samples.append(sample)
            per_query[qid] = checked
            result.local_scores[qid], result.remote_feedback[qid] = checked["local"], checked["remote"]
            q = _query_row(dataset, qid)
            checked["row"] = {"query_id": qid, "purpose": q["purpose"], "tags": list(q["tags"]), "family": q["family"],
                              "expect_empty": q["expect_empty"], "scores": checked["local"], "feedback": checked["remote"],
                              "max_feedback_difference": checked["max_feedback_difference"]}
    for qid, ids in result.unknown_candidates.items():
        _add(result.issues, f"{qid}: 存在未审阅候选: {', '.join(ids)}")
    cov_ok = len(complete_samples) == len(result.expected_ids) and not (result.missing_ids or result.extra_ids or result.duplicate_ids or result.issues)
    result.coverage = {"expected": len(result.expected_ids), "observed": len(complete_samples), "missing": result.missing_ids,
                       "extra": result.extra_ids, "duplicates": result.duplicate_ids, "status": "complete" if cov_ok else "incomplete"}
    rows = [i["row"] for i in per_query.values()]
    metrics = None
    if result.coverage["status"] == "complete":
        try:
            parity = rm.parity_report(dataset, expected_rows, complete_samples, rm.RetrievalCorpus.load(), group, run_parameters)
            metrics = parity["metrics"]
            result.engine = metrics.get("engine")
            metrics["overall"]["empty_returned"] = _summarize_retrieval_rows(rows)["empty_returned"]
            rows = [{**r, "scores": metrics["per_query"][r["query_id"]]["scores"]} for r in rows]
            for k, v in _summarize_retrieval_rows(rows).items():
                if k not in metrics["overall"]:
                    continue
                rv = metrics["overall"].get(k)
                mismatch = not math.isclose(v, rv, rel_tol=0.0, abs_tol=1e-12) if isinstance(v, float) and isinstance(rv, float) else v != rv
                if mismatch:
                    _add(result.issues, f"聚合指标与重算结果不一致: {k}")
        except Exception as error:
            _add(result.issues, f"语义投影校验失败: {type(error).__name__}: {error}")
    if metrics is None and not result.unknown_candidates:
        metrics = {
            "engine": {"name": "mteb", "identity": "not_revalidated"}, "overall": _summarize_retrieval_rows(rows),
            "by_purpose": _group_rows(rows, "purpose"), "by_tag": _group_rows(rows, "tags"), "by_family": _group_rows(rows, "family"),
            "per_query": {r["query_id"]: {**r, "id": r["query_id"], "expect_empty": r["expect_empty"], "expected_ids": {}} for r in rows},
        }
    elif metrics is not None:
        metrics["by_purpose"], metrics["by_family"] = _group_rows(rows, "purpose"), _group_rows(rows, "family")
        metrics["per_query"] = {r["query_id"]: {**metrics["per_query"][r["query_id"]], "feedback": r["feedback"], "max_feedback_difference": r["max_feedback_difference"]} for r in rows}
    result.metrics = metrics
    result.latency = _latency_report([s for s in complete_samples if isinstance(s, dict)])
    result.recomputed_status = "blocked_unreviewed_candidates" if result.unknown_candidates else ("complete" if result.coverage["status"] == "complete" and not result.issues else "incomplete")
    rec_cov = data.get("coverage")
    if isinstance(rec_cov, dict) and rec_cov.get("status") != result.coverage["status"]:
        _add(result.issues, "来源覆盖状态与重算结果不一致")
    if result.recorded_status != result.recomputed_status:
        _add(result.issues, "来源组状态与重算结果不一致")
    for issue in result.issues:
        _add(source_issues, f"检索组 {group}: {issue}")
    return result

def load_retrieval_source(path: Path, dataset: EvaluationDataset) -> RetrievalSource:
    source = RetrievalSource(path=Path(path))
    source.root, file, error = _resolve_source(path, "run.json")
    if error:
        _add(source.issues, error)
        return source
    doc, error = _read_json(file)
    if error:
        _add(source.issues, error)
        return source
    if not isinstance(doc, dict):
        _add(source.issues, "检索来源必须为 JSON 对象")
        return source
    source.document, source.available = doc, True
    source.run_id, source.purpose, source.recorded_status = doc.get("run_id"), doc.get("purpose"), doc.get("status")
    source.started_at, source.finished_at = doc.get("started_at"), doc.get("finished_at")
    platform = RETRIEVAL_PLATFORMS.get(doc.get("schema"))
    if platform is None:
        _add(source.issues, "检索来源 Schema 不符")
        source.available = False
        return source
    rm = lfr if platform == es.LANGFUSE_PLATFORM else lsr
    source.platform = platform
    if not isinstance(source.run_id, str) or not source.run_id:
        _add(source.issues, "检索来源缺少 run_id")
    if source.purpose not in {"validation", "formal"}:
        _add(source.issues, "检索来源 purpose 非法")
    source.dataset_identity = doc.get("dataset") if isinstance(doc.get("dataset"), dict) else {}
    for msg in _identity_mismatches(source.dataset_identity, dataset.identity(), "检索数据身份"):
        _add(source.issues, msg)
    source.parameters = doc.get("parameters") if isinstance(doc.get("parameters"), dict) else {}
    try:
        expected_params = rm.validated_parameters()
    except Exception as error:
        expected_params = None
        _add(source.issues, f"冻结检索参数无法核验: {type(error).__name__}: {error}")
    if expected_params is not None and source.parameters != expected_params:
        _add(source.issues, "检索参数与冻结基线不一致")
    source.code_identity = doc.get("code_identity") if isinstance(doc.get("code_identity"), dict) else {}
    try:
        current_code = rm.sdk_code_identity()
    except Exception as error:
        current_code = None
        _add(source.issues, f"当前检索代码身份无法生成: {type(error).__name__}: {error}")
    if current_code is not None:
        for msg in _code_identity_mismatches(source.code_identity, current_code, "检索代码身份", ("head", "files", "versions")):
            _add(source.issues, msg)
    for cond, msg in (
        (doc.get("dataset_name") != rm.dataset_name(dataset), "检索数据集名称与批准数据不一致"),
        (not doc.get("dataset_id"), "检索来源缺少 dataset_id"),
        (doc.get("max_concurrency") != rm.MAX_CONCURRENCY, "检索并发配置与冻结上限不一致"),
        (doc.get("num_repetitions") != rm.NUM_REPETITIONS, "检索重复次数与冻结配置不一致"),
    ):
        if cond:
            _add(source.issues, msg)
    example_ids = doc.get("example_ids")
    if not isinstance(example_ids, dict):
        example_ids = {}
        _add(source.issues, "检索来源缺少 example_ids")
    elif example_ids != {q["query_id"]: rm.stable_example_id(rm.dataset_name(dataset), q["query_id"]) for q in dataset.queries}:
        _add(source.issues, "SDK 样例 ID 映射与批准数据不一致")
    try:
        expected_rows = rm.select_validation_queries(dataset) if source.purpose == "validation" else rm.select_formal_queries(dataset)
    except Exception as error:
        _add(source.issues, f"检索样本范围无法生成: {type(error).__name__}: {error}")
        expected_rows = list(dataset.queries)
    source.expected_ids = [r["query_id"] for r in expected_rows]
    check_scope_ids(doc.get("sample_scope"), "query_ids", source.expected_ids, "检索来源", source.issues)
    groups = doc.get("groups")
    if not isinstance(groups, dict):
        _add(source.issues, "检索来源缺少 groups")
        groups = {}
    if unknown := sorted(set(groups) - set(GROUP_ORDER) - set(OPTIONAL_GROUPS)):
        _add(source.issues, f"检索来源包含未知组: {unknown}")
    for group in (*GROUP_ORDER, *OPTIONAL_GROUPS):
        if group in groups:
            source.groups[group] = _retrieval_group(
                rm=rm, group=group, data=groups[group], dataset=dataset, expected_rows=expected_rows,
                run_parameters=source.parameters, run_purpose=source.purpose, example_ids=example_ids, source_issues=source.issues,
            )
    if missing := set(GROUP_ORDER) - set(source.groups):
        _add(source.issues, f"检索来源未覆盖全部批准组: {sorted(missing)}")
    present = [i.recomputed_status for i in source.groups.values()]
    source.recomputed_status = "complete" if source.available and present and all(v == "complete" for v in present) else "incomplete"
    if source.recorded_status != source.recomputed_status:
        _add(source.issues, "检索来源状态与重算结果不一致")
    return source

def _scenario_expected_ids(sdk, dataset: EvaluationDataset, purpose: str | None, issues: list[str]) -> list[str]:
    try:
        scenarios = sdk.select_validation_scenarios(dataset)[0] if purpose == "validation" else sdk.select_formal_scenarios(dataset)
    except Exception as error:
        _add(issues, f"场景样本范围无法生成: {type(error).__name__}: {error}")
        scenarios = list(dataset.scenarios)
    return [s["scenario_id"] for s in scenarios]

def _empty_aggregate(scenario: dict, state: str, issue: str) -> sm.ScenarioAggregate:
    plan = scenario_plan(scenario)
    agg = sm.ScenarioAggregate(
        scenario_id=scenario["scenario_id"], state=state, expected_events=list(plan.event_ids),
        expected_checkpoints=list(plan.checkpoint_ids),
        expected_metrics={cid: list(ms) for cid, ms in plan.generation_metrics.items()},
    )
    _add(agg.issues, issue)
    agg.assertions_missing = [f"{r['checkpoint_id']}/{r['event_id']}/{r['kind']}" for r in scenario["assertions"]]
    return agg

def _load_scenario_sample(
    *, sdk, dataset: EvaluationDataset, source: ScenarioSource,
    sample: dict, scenario: dict, record: dict | None,
) -> tuple[ScenarioSample, sm.ScenarioAggregate]:
    sid, plan = scenario["scenario_id"], scenario_plan(scenario)
    example_id = sample.get("example_id") if isinstance(sample.get("example_id"), str) and sample.get("example_id") else ""
    checked = ScenarioSample(
        scenario_id=sid, example_id=example_id, recorded_status=sample.get("status"),
        run_start_time=sample.get("run_start_time"), run_end_time=sample.get("run_end_time"),
        scoring_relative=sample.get("scoring_relative"), scoring_sha256=sample.get("scoring_sha256"),
        execution_sha256=sample.get("execution_sha256"), execution_status=sample.get("execution_status"),
        run_error=sample.get("run_error"), sdk_run_id=sample.get("sdk_run_id"),
    )
    issues: list[str] = []
    prefix = f"scenario:{sid}"
    if example_id != source.document.get("example_ids", {}).get(sid):
        _add(issues, f"{prefix}: 样例 ID 与 SDK 数据集映射不一致")
    exp_exec = sdk.expected_execution_path(example_id, sid)
    exp_scoring = exp_exec.parent / sdk.SCORING_NAME
    if sample.get("scoring_relative") != str(exp_scoring):
        _add(issues, f"{prefix}: scoring_relative 与批准目录不一致")
    try:
        scoring_path = _safe_relative(sample.get("scoring_relative"), source.root, "scoring_relative")
    except SDKSummaryError as error:
        _add(issues, f"{prefix}: {error}")
        scoring_path = None
    if scoring_path is not None and not scoring_path.is_file():
        _add(issues, f"{prefix}: 评分产物缺失")
        scoring_path = None
    try:
        exec_path = _safe_relative(str(exp_exec), source.root, "execution")
    except SDKSummaryError as error:
        _add(issues, f"{prefix}: {error}")
        exec_path = None
    execution = None
    if exec_path is not None and exec_path.is_file():
        try:
            execution = load_execution(exec_path, expected_run_id=source.run_id, expected_scenario_id=sid,
                                       expected_dataset=sdk.dataset_identity(dataset), expected_scenario_sha256=frozen_scenario_sha256(scenario))
        except Exception as error:
            _add(issues, f"{prefix}: 执行结果身份校验失败: {type(error).__name__}: {error}")
    else:
        _add(issues, f"{prefix}: 执行结果缺失")
    checked.execution = execution
    if execution is not None:
        checked.execution_sha256, checked.execution_status = execution.execution_sha256, execution.status
        if sample.get("execution_sha256") != execution.execution_sha256:
            _add(issues, f"{prefix}: execution_sha256 与执行结果不一致")
        if sample.get("execution_status") != execution.status:
            _add(issues, f"{prefix}: 执行状态与执行结果不一致")
    evaluation = None
    try:
        res_eval = _safe_relative(str(exp_exec.parent / sdk.EVALUATION_NAME), source.root, "evaluation")
    except SDKSummaryError as error:
        _add(issues, f"{prefix}: {error}")
        res_eval = None
    if res_eval is not None and res_eval.is_file():
        evaluation, err = _read_json(res_eval)
        if err:
            _add(issues, f"{prefix}: {err}")
            evaluation = None
    else:
        _add(issues, f"{prefix}: 缺少 evaluation.json")
    artifact = scoring_sha = None
    if scoring_path is not None:
        scoring_text = scoring_path.read_text(encoding="utf-8")
        scoring_sha = sha256_text(scoring_text)
        if sample.get("scoring_sha256") != scoring_sha:
            _add(issues, f"{prefix}: scoring_sha256 与评分产物不一致")
        if isinstance(evaluation, dict) and evaluation.get("scoring_sha256") != scoring_sha:
            _add(issues, f"{prefix}: evaluation.scoring_sha256 与评分产物不一致")
        try:
            artifact = ScenarioArtifact.model_validate_json(scoring_text)
        except Exception as error:
            _add(issues, f"{prefix}: 评分产物不符合当前契约: {type(error).__name__}: {str(error)[:300]}")
    checked.artifact = artifact
    if artifact is not None and execution is not None:
        for cond, msg in (
            (artifact.run_id != execution.run_id, f"{prefix}: 评分 run_id 与执行结果不一致"),
            (artifact.scenario_id != execution.scenario_id, f"{prefix}: 评分 scenario_id 与执行结果不一致"),
            (artifact.session_ids != execution.session_ids, f"{prefix}: 评分会话与执行结果不一致"),
            ([e.event_id for e in artifact.events] != [e.event_id for e in execution.events], f"{prefix}: 评分事件与执行结果不一致"),
            (artifact.generation_metrics != plan.generation_metrics, f"{prefix}: 评分生成指标与冻结计划不一致"),
        ):
            if cond:
                _add(issues, msg)
    state = "missing"
    if execution is not None:
        state = "blocked" if execution.status == "blocked" else ("failed" if execution.status == "failed" else "complete")
    if artifact is not None:
        if artifact.blocked is not None:
            state = "blocked"
        elif artifact.runner_error is not None or sample.get("status") != "complete":
            state = "failed"
    else:
        state = "failed"
    agg = sm.ScenarioAggregate(
        scenario_id=sid, state=state, expected_events=list(plan.event_ids), expected_checkpoints=list(plan.checkpoint_ids),
        expected_metrics={cid: list(ms) for cid, ms in plan.generation_metrics.items()}, artifact=artifact,
    )
    for issue in issues:
        _add(checked.issues, issue)
        _add(agg.issues, issue)
    if artifact is None or execution is None:
        agg.assertions_missing = [f"{r['checkpoint_id']}/{r['event_id']}/{r['kind']}" for r in scenario["assertions"]]
        checked.incomplete, checked.recomputed_state = list(sample.get("incomplete") or []), agg.state
        return checked, agg
    sm._event_prefix(plan, artifact, state, agg.issues, prefix)
    agg.assertions_expected, agg.assertions_observed, agg.assertions_failed, agg.assertions_missing = sm._validate_assertions(
        scenario, plan, artifact, state, execution.run_id, agg.issues, prefix
    )
    sm._validate_generation(scenario, plan, artifact, state, execution.run_id, agg.issues, prefix, source.evidence, source.attempt_models)
    sm._validate_retrieval(plan, artifact, execution.run_id, agg.issues, prefix, source.retrieval_records)
    version = None
    try:
        version = sdk.feedback_version(sample)
        if source.feedback_version is not None and version != source.feedback_version:
            msg = f"{prefix}: sample feedback 协议版本与运行不一致"
            _add(agg.issues, msg)
            _add(checked.issues, msg)
        if isinstance(evaluation, dict):
            ev_ver = sdk.feedback_version(evaluation)
            for cond, msg in (
                (ev_ver != version, f"{prefix}: feedback 协议版本与 evaluation 不一致"),
                (source.feedback_version is not None and ev_ver != source.feedback_version, f"{prefix}: evaluation feedback 协议版本与运行不一致"),
            ):
                if cond:
                    _add(agg.issues, msg)
                    _add(checked.issues, msg)
    except sdk.ScenarioSDKError as error:
        _add(agg.issues, f"{prefix}: {error}")
        _add(checked.issues, f"{prefix}: {error}")
    checked.incomplete = sdk.incomplete_items(artifact)
    rec_incomplete = sample.get("incomplete")
    rec_fb = sample.get("feedback")
    if not isinstance(rec_fb, dict):
        _add(agg.issues, f"{prefix}: 样本缺少 feedback")
        rec_fb = {}
    if version is not None:
        checked.feedback = sdk.scenario_feedback(execution, artifact, version=version)
        rec_incomplete = sdk.incomplete_items(artifact, version=version)
        if set(rec_fb) != set(checked.feedback):
            _add(agg.issues, f"{prefix}: feedback 指标集合与重算结果不一致")
        for key in set(rec_fb) & set(checked.feedback):
            if key == "scenario_status":
                if rec_fb[key] != checked.feedback[key]:
                    _add(agg.issues, f"{prefix}: scenario_status 与重算结果不一致")
            elif not math.isclose(float(rec_fb[key]), checked.feedback[key], rel_tol=0.0, abs_tol=sdk.REMOTE_SCORE_TOLERANCE):
                _add(agg.issues, f"{prefix}: feedback 与重算结果不一致: {key}")
    if checked.incomplete:
        _add(agg.issues, f"{prefix}: 评分不完整 {checked.incomplete[:3]}")
    if rec_incomplete != sample.get("incomplete"):
        _add(agg.issues, f"{prefix}: 来源 incomplete 与评分产物不一致")
    if version is not None and checked.feedback.get("scenario_status") == 1.0 and checked.incomplete:
        _add(agg.issues, f"{prefix}: scenario_status 成功但评分不完整")
    if (sample.get("status") != "complete" or state != "complete" or checked.incomplete) and state == "complete":
        agg.state = "failed"
    if record is not None:
        try:
            rec_ver = sdk.feedback_version(record)
        except sdk.ScenarioSDKError as error:
            _add(agg.issues, f"{prefix}: {error}")
            _add(checked.issues, f"{prefix}: {error}")
        else:
            if source.feedback_version is not None and rec_ver != source.feedback_version:
                msg = f"{prefix}: 场景记录反馈协议版本与运行不一致"
                _add(agg.issues, msg)
                _add(checked.issues, msg)
        check_equal(record, sample, _RECORD_SAMPLE_KEYS, lambda k: f"{prefix}: SDK 场景记录不一致: {k}", agg.issues)
        if record.get("checkpoints") != sdk.checkpoint_records(artifact):
            _add(agg.issues, f"{prefix}: SDK 检查点记录与评分产物不一致")
        if record.get("assertions") != sdk.assertion_statistics(artifact):
            _add(agg.issues, f"{prefix}: SDK 断言统计与评分产物不一致")
    if isinstance(evaluation, dict):
        expected_eval = {
            "run_id": source.run_id, "scenario_id": sid, "execution_sha256": execution.execution_sha256,
            "scoring_relative": str(exp_scoring), "scoring_sha256": scoring_sha,
            "execution_status": execution.status, "feedback": checked.feedback, "incomplete": rec_incomplete,
        }
        check_equal(evaluation, expected_eval, tuple(expected_eval), lambda k: f"{prefix}: evaluation 记录不一致: {k}", agg.issues)
        if evaluation.get("checkpoints") != sdk.checkpoint_records(artifact):
            _add(agg.issues, f"{prefix}: evaluation 检查点记录与评分产物不一致")
        if version == sdk.FEEDBACK_VERSION and evaluation.get("feedback_version") != version:
            _add(agg.issues, f"{prefix}: evaluation 缺少反馈协议版本")
    else:
        _add(agg.issues, f"{prefix}: 缺少 evaluation.json")
    for row in artifact.generation:
        if row.result is None:
            continue
        for o in row.result.outcomes:
            agg.cells[(row.checkpoint_id, o.metric)] = sm.MetricCell(row.checkpoint_id, o.metric, o.status, o.score, o.reason, o.error)
            agg.observed_checkpoints.add((row.event_id, row.checkpoint_id))
    for cp in artifact.assertions:
        if cp.outcomes:
            agg.observed_checkpoints.add((cp.event_id, cp.checkpoint_id))
    agg.observed_events = [e.event_id for e in artifact.events]
    checked.recomputed_state = agg.state
    return checked, agg

def load_scenario_source(path: Path, dataset: EvaluationDataset) -> ScenarioSource:
    source = ScenarioSource(path=Path(path))
    source.root, file, error = _resolve_source(path, "sdk-run.json")
    if error:
        _add(source.issues, error)
        return source
    doc, error = _read_json(file)
    if error:
        _add(source.issues, error)
        return source
    if not isinstance(doc, dict):
        _add(source.issues, "场景来源必须为 JSON 对象")
        return source
    source.document, source.available = doc, True
    source.run_id, source.purpose, source.recorded_status = doc.get("run_id"), doc.get("purpose"), doc.get("status")
    source.started_at, source.finished_at = doc.get("started_at"), doc.get("finished_at")
    platform = SCENARIO_PLATFORMS.get(doc.get("schema"))
    if platform is None:
        _add(source.issues, "场景来源 Schema 不符")
        source.available = False
        return source
    sdk = lfs if platform == es.LANGFUSE_PLATFORM else lss
    source.platform = platform
    try:
        source.feedback_version = sdk.feedback_version(doc)
    except sdk.ScenarioSDKError as error:
        _add(source.issues, str(error))
        source.available = False
        return source
    if source.feedback_version == sdk.EXTERNAL_FEEDBACK_VERSION:
        _add(source.issues, "外部裁判运行由 evaluation.sdk_summary 协议分发读取，旧场景加载器不解析该反馈协议")
        source.available = False
        return source
    if not isinstance(source.run_id, str) or not source.run_id:
        _add(source.issues, "场景来源缺少 run_id")
    if source.purpose not in {"validation", "formal"}:
        _add(source.issues, "场景来源 purpose 非法")
    for attr, key in (("dataset_identity", "dataset"), ("generation", "generation"), ("judge", "judge"),
                      ("index", "index"), ("code_identity", "code_identity"), ("experiment", "experiment"),
                      ("concurrency", "concurrency"), ("coverage_recorded", "coverage")):
        setattr(source, attr, doc.get(key) if isinstance(doc.get(key), dict) else {})
    for msg in _identity_mismatches(source.dataset_identity, dataset.identity(), "场景数据身份"):
        _add(source.issues, msg)
    for cond, msg in (
        (doc.get("dataset_name") != sdk.dataset_name(dataset), "场景数据集名称与批准数据不一致"),
        (not doc.get("dataset_id"), "场景来源缺少 dataset_id"),
        (doc.get("max_concurrency") != sdk.MAX_CONCURRENCY, "场景并发配置与冻结上限不一致"),
        (doc.get("num_repetitions") != sdk.NUM_REPETITIONS, "场景重复次数与冻结配置不一致"),
    ):
        if cond:
            _add(source.issues, msg)
    example_ids = doc.get("example_ids")
    if not isinstance(example_ids, dict):
        _add(source.issues, "场景来源缺少 example_ids")
    elif example_ids != {s["scenario_id"]: sdk.stable_example_id(sdk.dataset_name(dataset), s["scenario_id"]) for s in dataset.scenarios}:
        _add(source.issues, "SDK 场景样例 ID 映射与批准数据不一致")
    try:
        current_code = scenario_code_identity()
    except Exception as error:
        current_code = None
        _add(source.issues, f"当前场景代码身份无法生成: {type(error).__name__}: {error}")
    if current_code is not None:
        for msg in _code_identity_mismatches(source.code_identity, current_code, "场景代码身份", ("commit", "dirty", "lock_sha256", "source_sha256")):
            _add(source.issues, msg)
    for cond, msg in (
        (not valid_model_identity(parse_json_dict(source.generation.get("model"))), "生成模型身份缺失或非法"),
        (not isinstance(source.generation.get("prompt_version"), str) or not source.generation.get("prompt_version"), "生成提示身份缺失"),
        (not isinstance(source.judge.get("model"), str) or not source.judge.get("model"), "裁判模型身份缺失"),
        (not is_hex64(source.judge.get("endpoint_sha256")), "裁判端点身份缺失或非法"),
        (not source.index.get("collection") or not source.index.get("manifest_sha256"), "场景物理索引身份缺失"),
        (not source.experiment.get("id"), f"场景来源缺少 {_sdk_label(sdk)} 实验 ID"),
    ):
        if cond:
            _add(source.issues, msg)
    expected_ids = _scenario_expected_ids(sdk, dataset, source.purpose, source.issues)
    source.expected_ids = expected_ids
    check_scope_ids(doc.get("sample_scope"), "scenario_ids", expected_ids, "场景来源", source.issues)
    scenarios = {s["scenario_id"]: s for s in dataset.scenarios}
    raw_samples = doc.get("samples")
    if not isinstance(raw_samples, list):
        _add(source.issues, "场景来源缺少 samples")
        raw_samples = []
    by_scenario: dict[str, dict] = {}
    dups: set[str] = set()
    for sample in raw_samples:
        sid = sample.get("scenario_id") if isinstance(sample, dict) else None
        if not isinstance(sid, str) or not sid:
            _add(source.issues, "场景样本缺少 scenario_id")
        elif sid in by_scenario:
            dups.add(sid)
        else:
            by_scenario[sid] = sample
    exp_set = set(expected_ids)
    for cond, msg in (
        (bool(dups), f"场景样本重复: {sorted(dups)[:3]}"),
        (bool(exp_set - set(by_scenario)), f"场景样本缺失: {sorted(exp_set - set(by_scenario))[:3]}"),
        (bool(set(by_scenario) - exp_set), f"场景样本包含未知 ID: {sorted(set(by_scenario) - exp_set)[:3]}"),
    ):
        if cond:
            _add(source.issues, msg)
    raw_records = doc.get("scenarios")
    if not isinstance(raw_records, list):
        _add(source.issues, "场景来源缺少 scenarios 记录")
        raw_records = []
    source.scenario_records = collect_records(raw_records, "scenario_id", duplicate_msg=lambda sid: f"场景记录重复: {sid}",
                                              invalid_msg="场景记录非法", issues=source.issues)
    if set(source.scenario_records) != exp_set:
        _add(source.issues, "场景记录集合与批准场景集不一致")
    for sid in expected_ids:
        scenario, sample = scenarios[sid], by_scenario.get(sid)
        if sample is None:
            source.aggregates[sid] = _empty_aggregate(scenario, "missing", f"scenario:{sid}: 缺少场景样本")
            source.samples[sid] = ScenarioSample(scenario_id=sid, example_id="", recomputed_state="missing")
            continue
        checked, agg = _load_scenario_sample(sdk=sdk, dataset=dataset, source=source, sample=sample, scenario=scenario, record=source.scenario_records.get(sid))
        source.samples[sid], source.aggregates[sid] = checked, agg
        for issue in checked.issues:
            _add(source.issues, issue)
    run_id = source.run_id or ""
    layout = sm.RunLayout(
        run_dir=source.root or BACKEND, run={}, plan=build_execution_plan(dataset, select_scenarios(dataset, expected_ids), run_id),
        dataset=dataset, dataset_scenarios=scenarios,
        full_plan=build_execution_plan(dataset, list(dataset.scenarios), run_id), aggregates=source.aggregates,
    )
    coverage = sm._coverage(layout)
    coverage["status"] = "complete" if coverage_complete(coverage) else "incomplete"
    layout.run["coverage"] = coverage
    sm._coverage_issues(layout, coverage)
    for issue in layout.issues:
        _add(source.issues, issue)
    if source.coverage_recorded.get("status") != coverage["status"]:
        _add(source.issues, "场景来源覆盖状态与重算结果不一致")
    observed = sum(1 for c in source.samples.values() if c.recomputed_state == "complete" and c.recorded_status == "complete" and not c.incomplete)
    ok = source.available and len(source.samples) == len(expected_ids) and observed == len(expected_ids) and not any(_is_blocking_scenario_issue(i) for i in source.issues)
    source.recomputed_status = "complete" if ok else "incomplete"
    if source.recorded_status != source.recomputed_status:
        _add(source.issues, "场景来源状态与重算结果不一致")
    try:
        if source.evidence:
            identity = run_judge_identity(source.evidence).model_dump(mode="json")
            source.run_judge_identity = identity
            if source.judge.get("model") != identity.get("model"):
                _add(source.issues, "裁判身份与真实评分证据不一致")
    except Exception as error:
        _add(source.issues, f"裁判身份无法从证据生成: {type(error).__name__}: {error}")
    metric_ids: dict[str, set[str]] = {}
    for ev in source.evidence:
        metric_ids.setdefault(ev.metric, set()).add(json.dumps({
            "metric_class": ev.metric_class, "metric_version": ev.metric_version,
            "prompt_digest": ev.prompt_digest, "judge_model": ev.judge_model,
        }, ensure_ascii=False, sort_keys=True))
    source.metric_identities = {m: sorted(v) for m, v in metric_ids.items()}
    for m, ids in source.metric_identities.items():
        if len(ids) != 1:
            _add(source.issues, f"指标 {m} 存在多个评分身份")
    return source

def _is_blocking_scenario_issue(issue: str) -> bool:
    return not issue.startswith("场景代码身份 与当前工作区不一致")

def _retrieval_formal_issues(source: RetrievalSource, dataset: EvaluationDataset) -> list[str]:
    if not source.available:
        return ["正式检索来源不可用"]
    rm = _retrieval_sdk_module(source.document)
    issues = []
    if source.purpose != "formal":
        issues.append("正式检索来源必须为 formal")
    if set(source.expected_ids) != {q["query_id"] for q in dataset.queries} or len(source.expected_ids) != len(dataset.queries):
        issues.append("正式检索必须覆盖全部批准查询")
    if set(source.groups) != set(GROUP_ORDER):
        issues.append("正式检索必须包含 BM25、dense、Hybrid 三组")
    for group in GROUP_ORDER:
        res = source.groups.get(group)
        if res is None:
            issues.append(f"正式检索缺少 {group} 组")
            continue
        issues.extend(msg for cond, msg in (
            (res.recomputed_status != "complete", f"{group} 组不完整"),
            (res.coverage.get("status") != "complete", f"{group} 组样本覆盖不完整"),
            (res.metrics is None, f"{group} 组缺少指标"),
            (bool(res.unknown_candidates), f"{group} 组存在未审阅候选"),
            (not res.index.get("collection") or not res.index.get("manifest_sha256"), f"{group} 组缺少物理索引身份"),
            (bool(res.vector_cache_required and not res.vector_cache_identity_sha256), f"{group} 组缺少查询向量缓存身份"),
            (not res.experiment.get("experiment_id"), f"{group} 组缺少 {_sdk_label(rm)} 实验"),
            (res.concurrency.get("max_in_flight") is None or res.concurrency["max_in_flight"] > rm.MAX_CONCURRENCY, f"{group} 组并发证据非法"),
            (not res.concurrency.get("overlap_pairs"), f"{group} 组未观察到并发重叠"),
        ) if cond)
    try:
        expected_params = rm.validated_parameters()
    except Exception:
        expected_params = None
    if expected_params is not None and source.parameters != expected_params:
        issues.append("正式检索参数与冻结基线不一致")
    return issues

def _scenario_formal_issues(source: ScenarioSource, dataset: EvaluationDataset, coverage: dict, generation: dict, assertions: dict) -> list[str]:
    if not source.available:
        return ["正式场景来源不可用"]
    sdk = _scenario_sdk_module(source.document)
    issues = [msg for cond, msg in (
        (source.purpose != "formal", "正式场景来源必须为 formal"),
        (len(source.expected_ids) != len(dataset.scenarios) or set(source.expected_ids) != {s["scenario_id"] for s in dataset.scenarios}, "正式场景必须覆盖全部批准场景"),
        (source.coverage_recorded.get("status") != coverage.get("status"), "正式场景来源覆盖状态与重算结果不一致"),
        (coverage["observed_scenarios"] != coverage["expected_scenarios"], "正式场景覆盖不完整"),
        (coverage["observed_events"] != coverage["expected_events"], "正式事件覆盖不完整"),
        (coverage["observed_checkpoints"] != coverage["expected_checkpoints"], "正式检查点覆盖不完整"),
        (coverage["observed_metrics"] != coverage["expected_metrics"], "正式指标覆盖不完整"),
        (bool(coverage["blocked_scenarios"]), "正式场景存在 blocked"),
        (bool(coverage["failed_scenarios"]), "正式场景存在 failed"),
        (bool(coverage["unmarked_scenarios"]), "正式场景存在状态不明"),
        (bool(assertions["failed"]), "正式场景存在失败断言"),
        (bool(assertions["missing"]), "正式场景存在未执行断言"),
    ) if cond]
    for metric, row in generation["metrics"].items():
        issues.extend(msg for cond, msg in (
            (bool(row["failed_checkpoints"]), f"正式生成指标 {metric} 存在失败检查点"),
            (bool(row["applicable_checkpoints"]), f"正式生成指标 {metric} 存在尚无结果的适用检查点"),
            (bool(row["missing_checkpoints"]), f"正式生成指标 {metric} 存在未执行检查点"),
            (row["succeeded_checkpoints"] + row["not_applicable_checkpoints"] != row["expected_checkpoints"], f"正式生成指标 {metric} 分母不完整"),
        ) if cond)
    for sid, c in source.samples.items():
        issues.extend(msg for cond, msg in (
            (c.recomputed_state != "complete", f"正式场景 {sid} 未完成"),
            (bool(c.incomplete), f"正式场景 {sid} 评分不完整"),
            (c.recorded_status != "complete", f"正式场景 {sid} 来源状态不为 complete"),
            (bool(c.run_error), f"正式场景 {sid} 存在运行错误"),
            (c.execution_status != "completed", f"正式场景 {sid} 执行未完成"),
            (c.feedback.get("scenario_status") != 1.0, f"正式场景 {sid} scenario_status 不为成功"),
        ) if cond)
    if source.run_judge_identity is None:
        issues.append("正式场景缺少真实裁判身份证据")
    issues.extend(f"正式场景指标 {m} 存在身份冲突" for m, ids in source.metric_identities.items() if len(ids) != 1)
    issues.extend(msg for cond, msg in (
        (not source.index.get("collection") or not source.index.get("manifest_sha256"), "正式场景缺少物理索引身份"),
        (not source.experiment.get("id"), f"正式场景缺少 {_sdk_label(sdk)} 实验"),
        (source.concurrency.get("max_in_flight") is None or source.concurrency["max_in_flight"] > sdk.MAX_CONCURRENCY, "正式场景并发证据非法"),
        (not source.concurrency.get("overlap_pairs"), "正式场景未观察到并发重叠"),
        (not parse_json_dict(source.generation.get("model")).get("model"), "正式场景缺少生成模型身份"),
    ) if cond)
    return issues

def _combined_issues(retrieval: RetrievalSource, scenario: ScenarioSource) -> list[str]:
    if not (retrieval.available and scenario.available):
        return []
    return combined_source_issues(
        retrieval.dataset_identity, scenario.dataset_identity, retrieval.code_identity, scenario.code_identity,
        retrieval.parameters, retrieval.groups, scenario.index, retrieval.document, scenario.document,
    )

def _scenario_protocol(path: Path) -> tuple[int, str] | None:
    _, file, error = _resolve_source(path, "sdk-run.json")
    if error:
        return None
    doc, error = _read_json(file)
    if error or not isinstance(doc, dict):
        return None
    sdk = _scenario_sdk_module(doc)
    try:
        version, mode = sdk.feedback_version(doc), sdk.run_scoring_mode(doc)
    except (lss.ScenarioSDKError, lfs.ScenarioSDKError) as error:
        raise SDKSummaryError(str(error)) from None
    if mode == "external" and version != sdk.EXTERNAL_FEEDBACK_VERSION:
        raise SDKSummaryError("外部评分模式与反馈版本不一致")
    return version, mode

def _external_combined_issues(retrieval: RetrievalSource, source: es.ExternalScenarioSource) -> list[str]:
    if not retrieval.available or source.root is None:
        return []
    doc = source.document
    return combined_source_issues(
        retrieval.dataset_identity, doc.get("dataset"), retrieval.code_identity, doc.get("code_identity") or {},
        retrieval.parameters, retrieval.groups, doc.get("index") or {}, retrieval.document, doc,
    )

def _retrieval_view_update(retrieval: RetrievalSource) -> dict:
    return {
        "groups": {g: _group_summary(r) for g, r in retrieval.groups.items()},
        "overall_status": retrieval.recomputed_status,
        "all_groups_complete": set(retrieval.groups) >= set(GROUP_ORDER) and all(
            r.recomputed_status == "complete" for g, r in retrieval.groups.items() if g in GROUP_ORDER or g in OPTIONAL_GROUPS
        ),
        "expected_groups": [*GROUP_ORDER, *OPTIONAL_GROUPS],
    }

def _external_retrieval_view(retrieval: RetrievalSource, dataset: EvaluationDataset, source: es.ExternalScenarioSource) -> tuple[dict, list[str]]:
    valid_ids = {s["scenario_id"] for s in dataset.scenarios}
    run_id = source.run_id or ""
    layout = sm.RunLayout(
        run_dir=source.root or BACKEND, run={},
        plan=build_execution_plan(dataset, select_scenarios(dataset, [sid for sid in source.expected_scenario_ids if sid in valid_ids]), run_id),
        dataset=dataset, dataset_scenarios={i["scenario_id"]: i for i in dataset.scenarios},
        full_plan=build_execution_plan(dataset, list(dataset.scenarios), run_id), aggregates={},
    )
    summary = sm._retrieval_summary(layout, [])
    first_group = next(iter(retrieval.groups.values()), None)
    searches = sum(len(r.execution.retrieval) for r in (source.evidence.scenarios if source.evidence else ()))
    with_search = sum(1 for r in (source.evidence.scenarios if source.evidence else ()) if r.execution.retrieval)
    summary.update({"searches": searches, "scenarios_with_search": with_search, "experiment": retrieval.document.get("experiment"),
                    "rerank": retrieval.document.get("rerank_identity"), "index": None if first_group is None else first_group.index,
                    **_retrieval_view_update(retrieval)})
    blocking = list(retrieval.issues)
    if source.purpose == "formal":
        if not retrieval.available:
            blocking.append("正式检索来源不可用")
        elif retrieval.purpose != "formal":
            blocking.append("正式检索来源必须为 formal")
        else:
            blocking.extend(_retrieval_formal_issues(retrieval, dataset))
    blocking.extend(_external_combined_issues(retrieval, source))
    return summary, sorted(set(blocking))

def build_summary(retrieval_path: Path, scenario_path: Path, dataset_path: Path, *, scope: str = "auto") -> dict:
    dataset = load_for_evaluation(dataset_path)
    retrieval = load_retrieval_source(retrieval_path, dataset)
    protocol = _scenario_protocol(scenario_path)
    if protocol is not None and protocol[1] == "external":
        source = es.load_external_scenario_source(scenario_path if scenario_path.is_dir() else scenario_path.parent, dataset)
        ret_summary, ret_blocking = _external_retrieval_view(retrieval, dataset, source)
        return es.build_summary(source, scope=scope, retrieval=ret_summary, retrieval_blocking=ret_blocking)
    scenario = load_scenario_source(scenario_path, dataset)
    run_id = scenario.run_id or ""
    layout = sm.RunLayout(
        run_dir=scenario.root or BACKEND, run={},
        plan=build_execution_plan(dataset, select_scenarios(dataset, scenario.expected_ids), run_id),
        dataset=dataset, dataset_scenarios={i["scenario_id"]: i for i in dataset.scenarios},
        full_plan=build_execution_plan(dataset, list(dataset.scenarios), run_id), aggregates=scenario.aggregates,
    )
    for issue in retrieval.issues + scenario.issues:
        _add(layout.issues, issue)
    generation, coverage = sm._aggregate(layout), sm._coverage(layout)
    coverage["status"] = "complete" if coverage_complete(coverage) else "incomplete"
    layout.run["coverage"] = coverage
    sm._coverage_issues(layout, coverage)
    assertions = sm._assertion_summary(layout)
    if assertions["failed"]:
        _add(layout.issues, "assertion:存在失败的确定性断言")
    if assertions["missing"]:
        _add(layout.issues, "assertion:存在未执行的确定性断言")
    for metric, row in generation["metrics"].items():
        for key, label in (("failed_checkpoints", "失败"), ("applicable_checkpoints", "尚无结果的适用"), ("missing_checkpoints", "未执行")):
            if row[key]:
                _add(layout.issues, f"generation:{metric} 存在{label}检查点")
    scope_name, plan_formal = sm._scope(layout, scope)
    formal = plan_formal and scope_name == "formal" and retrieval.purpose == "formal" and scenario.purpose == "formal"
    if not formal:
        _add(layout.issues, "release:来源未满足正式全量范围")
    if scenario.available and retrieval.available:
        for issue in _combined_issues(retrieval, scenario):
            _add(layout.issues, issue)
    if retrieval.available and retrieval.purpose == "formal":
        for issue in _retrieval_formal_issues(retrieval, dataset):
            _add(layout.issues, issue)
    if scenario.available and scenario.purpose == "formal":
        for issue in _scenario_formal_issues(scenario, dataset, coverage, generation, assertions):
            _add(layout.issues, issue)
    for agg in layout.aggregates.values():
        for issue in agg.issues:
            _add(layout.issues, issue)
    blocking = sorted(set(layout.issues))
    scenario_retrieval = {**sm._retrieval_summary(layout, scenario.retrieval_records), **_retrieval_view_update(retrieval)}
    scenario_rows = sm._scenario_rows(layout)
    for sid, c in scenario.samples.items():
        if c.artifact is not None:
            scenario_rows[sid]["assertion_checkpoints"] = [
                {"checkpoint_id": cp.checkpoint_id, "event_id": cp.event_id,
                 "passed": sum(1 for o in cp.outcomes if o.passed), "failed": sum(1 for o in cp.outcomes if not o.passed),
                 "binding_error": cp.binding_error, "runner_error": cp.runner_error}
                for cp in c.artifact.assertions
            ]
    return {"schema": SUMMARY_SCHEMA, "run_id": f"{retrieval.run_id or 'missing'}|{scenario.run_id or 'missing'}", "scope": scope_name, "formal_scope": formal, "generated_at": datetime.now(UTC).isoformat(), "sources": {"retrieval": _source_summary(retrieval, dataset), "scenario": _source_summary(scenario, dataset)}, "run": {"purpose": scenario.purpose, "started_at": scenario.started_at, "finished_at": scenario.finished_at, "dataset": scenario.dataset_identity, "identity": {"code": scenario.code_identity, "retrieval_code": retrieval.code_identity, "generation": scenario.generation, "judge": scenario.judge, "judge_evidence": scenario.run_judge_identity, "metric_identities": scenario.metric_identities, "index": scenario.index, "retrieval_index": {g: r.index for g, r in retrieval.groups.items()}}, "blocked": coverage["blocked_scenarios"], "failed": coverage["failed_scenarios"], "incomplete": [f"{sid}:{i}" for sid, c in scenario.samples.items() for i in c.incomplete], "context_gaps": [f"{sid}:{g.reason}" for sid, c in scenario.samples.items() if c.artifact is not None for g in c.artifact.context_gaps]}, "coverage": coverage, "generation": generation, "assertions": assertions, "retrieval": scenario_retrieval, "scenarios": scenario_rows, "evidence": {"judge_records": len(scenario.evidence), "attempt_models": sorted(scenario.attempt_models), "scoring_artifacts": sum(1 for c in scenario.samples.values() if c.artifact), "execution_artifacts": sum(1 for c in scenario.samples.values() if c.execution), "retrieval_groups": len(retrieval.groups), "retrieval_samples": sum(len(r.samples) for r in retrieval.groups.values())}, "sdk": _sdk_evidence(retrieval, scenario, dataset), "warnings": sorted(set(layout.warnings)), "release": {"effective": formal and not blocking, "blocking_issues": blocking}}

def _group_summary(result: RetrievalGroupResult) -> dict:
    return {
        "status": "blocked_unreviewed_candidates" if result.unknown_candidates else result.recomputed_status,
        **{k: getattr(result, k) for k in ("recomputed_status", "recorded_status", "error", "coverage", "metrics", "index",
                                           "vector_cache_identity_sha256", "vector_cache_required", "experiment", "concurrency",
                                           "milvus_rpc", "latency", "unknown_candidates", "issues")},
    }

def _source_summary(source: RetrievalSource | ScenarioSource, dataset: EvaluationDataset) -> dict:
    is_ret = isinstance(source, RetrievalSource)
    groups = {} if not is_ret else {
        g: {"status": r.recomputed_status, "recorded_status": r.recorded_status, "coverage": r.coverage, "error": r.error, "experiment": r.experiment}
        for g, r in source.groups.items()
    }
    return {
        "kind": "retrieval" if is_ret else "scenario", "path": _display_path(source.path), "root": _display_path(source.root),
        **{k: getattr(source, k) for k in ("available", "platform", "run_id", "purpose", "recorded_status", "recomputed_status", "started_at", "finished_at")},
        "experiment": None if is_ret else source.experiment, "parameters": source.parameters if is_ret else None,
        "max_concurrency": source.document.get("max_concurrency"), "num_repetitions": source.document.get("num_repetitions"),
        "feedback_version": None if is_ret else source.feedback_version,
        "dataset_identity": source.dataset_identity, "code_identity": source.code_identity, "groups": groups, "issues": source.issues,
    }

def _sdk_evidence(retrieval: RetrievalSource, scenario: ScenarioSource, dataset: EvaluationDataset) -> dict:
    rm, smod = _retrieval_sdk_module(retrieval.document), _scenario_sdk_module(scenario.document)
    group_ev = {
        g: {
            "latency": r.latency,
            "requests": {"target_calls": r.concurrency.get("calls"), "milvus_rpc_calls": r.milvus_rpc.get("calls")},
            "concurrency": {k: r.concurrency.get(k) for k in ("calls", "max_in_flight", "overlap_pairs")},
            "experiment": r.experiment, "remote_feedback_tolerance": rm.REMOTE_SCORE_TOLERANCE,
            "max_feedback_difference": max((abs(r.remote_feedback[q][k] - v) for q, vals in r.local_scores.items()
                                            for k, v in vals.items() if k in r.remote_feedback.get(q, {})), default=None),
        } for g, r in retrieval.groups.items()
    }
    model_calls = tool_calls = input_tokens = output_tokens = 0
    token_seen = False
    for c in scenario.samples.values():
        if c.artifact is None:
            continue
        for ev in c.artifact.events:
            model_calls += len(ev.model_calls)
            tool_calls += len(ev.tool_calls)
            for call in ev.model_calls:
                if call.input_tokens is not None:
                    input_tokens += call.input_tokens
                    token_seen = True
                if call.output_tokens is not None:
                    output_tokens += call.output_tokens
                    token_seen = True
    return {"retrieval": {"started_at": retrieval.started_at, "finished_at": retrieval.finished_at, "duration_seconds": _duration_seconds(retrieval.started_at, retrieval.finished_at), "groups": group_ev, "remote_verification": f"来源记录 coverage/parity；本次未重连 {_sdk_label(rm)}"}, "scenario": {"started_at": scenario.started_at, "finished_at": scenario.finished_at, "duration_seconds": _duration_seconds(scenario.started_at, scenario.finished_at), "latency": _latency_report([{"run_start_time": c.run_start_time, "run_end_time": c.run_end_time} for c in scenario.samples.values() if c.run_start_time and c.run_end_time]), "requests": {"target_calls": scenario.concurrency.get("calls"), "model_calls": model_calls, "tool_calls": tool_calls, "judge_calls": sum(len(e.judge_calls) for e in scenario.evidence), "judge_chain_steps": sum(len(e.chain_steps) for e in scenario.evidence)}, "usage": {"input_tokens": input_tokens if token_seen else None, "output_tokens": output_tokens if token_seen else None}, "concurrency": {k: scenario.concurrency.get(k) for k in ("calls", "max_in_flight", "overlap_pairs")}, "experiment": scenario.experiment, "remote_verification": f"来源记录 coverage/与本地评分一致性；本次未重连 {_sdk_label(smod)}"}, "dataset": dataset.identity()}

def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    return md_table(headers, rows, _value)

def _metric_cells(stats: dict | None) -> list[Any]:
    s = stats or {}
    return [s.get("with_labels", 0), s.get("empty_expectation_queries", 0),
            *(s.get(k) for k in ("recall@20", "hit@5", "mrr@5", "ndcg@5", "precision@5", "false_return_rate"))]

def _metric_row(name: str, stats: dict | None, status: str | None = None) -> list[Any]:
    cells = _metric_cells(stats)
    return [name, *cells] if status is None else [name, status, *cells, (stats or {}).get("empty_returned")]

def report_lines(summary: dict) -> list[str]:
    if summary.get("schema") == es.EXTERNAL_SUMMARY_SCHEMA:
        return es.report_lines(summary)
    sources, rel, run = summary["sources"], summary["release"], summary["run"]
    ident = run.get("identity", {})
    ret_groups = summary["retrieval"].get("groups", {})
    lines = [
        f"# SDK 评测汇总 `{summary['run_id']}`", "",
        f"- 范围：{'正式全量' if summary['formal_scope'] else '定向验证（仅诊断）'}。",
        f"- 有效发布：{'是' if rel['effective'] else '否'}。",
        f"- 数据版本：`{run.get('dataset', {}).get('version', '未采集')}`。",
        f"- 检索来源：`{sources['retrieval']['run_id'] or '未采集'}`，状态 `{sources['retrieval']['recomputed_status']}`。",
        f"- 场景来源：`{sources['scenario']['run_id'] or '未采集'}`，状态 `{sources['scenario']['recomputed_status']}`。",
        f"- 起止时间：`{sources['scenario']['started_at'] or '未采集'}` 至 `{sources['scenario']['finished_at'] or '未采集'}`。",
        "", "## 检索指标", "",
        *_table(
            ["组", "状态", "有答案", "无答案", "Recall@20", "Hit@5", "MRR@5", "nDCG@5", "Precision@5", "误返回率", "空返回数"],
            [[g, *["未执行"] * 10] if (r := ret_groups.get(g)) is None else _metric_row(g, (r.get("metrics") or {}).get("overall"), r.get("status"))
             for g in (*GROUP_ORDER, *OPTIONAL_GROUPS)],
        ),
        f"- 三组完整：{'是' if summary['retrieval'].get('all_groups_complete') else '否'}；检索来源状态：`{summary['retrieval'].get('overall_status')}`。", "",
    ]
    for g in GROUP_ORDER:
        res = ret_groups.get(g)
        if res is None:
            lines.append(f"- `{g}`：未执行或被阻断。")
            continue
        if res.get("error"):
            lines.append(f"- `{g}`：{res['error']}。")
        metrics = res.get("metrics") or {}
        for key, label in (("by_purpose", "用途"), ("by_tag", "标签")):
            if metrics.get(key):
                lines.extend(["", f"### {g} 按{label}", "",
                              *_table([label, "有答案", "无答案", "Recall@20", "Hit@5", "MRR@5", "nDCG@5", "Precision@5", "误返回率"],
                                      [_metric_row(n, st) for n, st in metrics[key].items()])])
    cov, asrt = summary["coverage"], summary["assertions"]
    lines.extend([
        "", "## 生成指标", "",
        *_table(
            ["指标", "预期检查点", "succeeded", "failed", "N/A", "applicable", "未执行", "可用场景", "完整场景", "含部分成功均值", "仅完整成功均值"],
            [[m, r["expected_checkpoints"], r["succeeded_checkpoints"], r["failed_checkpoints"], r["not_applicable_checkpoints"],
              r["applicable_checkpoints"], r["missing_checkpoints"], r["available_scenarios"], r["complete_scenarios"],
              r["mean_including_partial"], r["mean_complete_only"]] for m, r in summary["generation"]["metrics"].items()],
        ), "", "## 覆盖与断言", "",
        *_table(["项目", "预期", "已完成", "缺失"], [
            ["场景", cov["expected_scenarios"], cov["observed_scenarios"], len(cov["missing_scenarios"])],
            ["事件", cov["expected_events"], cov["observed_events"], len(cov["missing_events"])],
            ["检查点", cov["expected_checkpoints"], cov["observed_checkpoints"], len(cov["missing_checkpoints"])],
            ["生成指标", cov["expected_metrics"], cov["observed_metrics"], cov["unexecuted_metrics"]],
            ["确定性断言", asrt["expected"], asrt["observed"], len(asrt["missing"])],
        ]),
        f"- 指标状态：succeeded {cov['succeeded_metrics']}；failed {cov['failed_metrics']}；not_applicable {cov['not_applicable_metrics']}；applicable {cov['applicable_metrics']}。",
        f"- 断言失败 {asrt['failed']}；未执行 {len(asrt['missing'])}。",
    ])
    for label, key in (("blocked 场景", "blocked_scenarios"), ("failed 场景", "failed_scenarios"), ("状态不明场景", "unmarked_scenarios"), ("未执行指标", "missing_metrics")):
        if vals := cov[key]:
            lines.append(f"- {label}：{', '.join(vals) if isinstance(vals, list) else vals}。")
    gaps = run.get("context_gaps", [])
    lines.append(f"- 上下文缺口：{len(gaps)}。")
    lines.extend(f"  - {g}" for g in gaps[:20])
    lines.extend(["", "## 场景与检查点", ""])
    for sid, row in summary["scenarios"].items():
        lines.append(f"- `{sid}`：状态 {row['state']}；事件 {row['observed_events']}/{row['expected_events']}；检查点 {row['observed_checkpoints']}/{row['expected_checkpoints']}；断言失败 {row['assertions']['failed']}。")
        if metrics := row.get("metrics"):
            lines.extend(_table(["指标", "检查点", "状态", "分数", "原因/错误"],
                                [[m, c["checkpoint_id"], c["status"], c["score"], c["reason"] or c["error"] or "无"]
                                 for m, cells in metrics.items() for c in cells]))
        if acps := row.get("assertion_checkpoints"):
            lines.extend(_table(["断言检查点", "事件", "通过", "失败", "绑定错误", "装配错误"],
                                [[i["checkpoint_id"], i["event_id"], i["passed"], i["failed"], i["binding_error"] or "无", i["runner_error"] or "无"] for i in acps]))
    lines.extend(["", "## 证据采集", ""])
    sdk = summary["sdk"]
    for g, ev in sdk["retrieval"].get("groups", {}).items():
        lat, req, conc = ev.get("latency") or {}, ev.get("requests") or {}, ev.get("concurrency") or {}
        lines.extend([
            f"- 检索 `{g}`：样本延迟 min/mean/max {_value(lat.get('min_seconds'))}/{_value(lat.get('mean_seconds'))}/{_value(lat.get('max_seconds'))} 秒；"
            f"target 调用 {_value(req.get('target_calls'))}；Milvus RPC {_value(req.get('milvus_rpc_calls'))}；"
            f"并发上限 {_value(conc.get('max_in_flight'))}；重叠对 {_value(conc.get('overlap_pairs'))}。",
            f"- 检索 `{g}` 远端 feedback 容差 {_value(ev.get('remote_feedback_tolerance'))}；最大差异 {_value(ev.get('max_feedback_difference'))}。",
        ])
    sc_sdk = sdk["scenario"]
    lat, req, usage, conc = (sc_sdk.get(k) or {} for k in ("latency", "requests", "usage", "concurrency"))
    lines.extend([
        f"- 场景：样本延迟 min/mean/max {_value(lat.get('min_seconds'))}/{_value(lat.get('mean_seconds'))}/{_value(lat.get('max_seconds'))} 秒；"
        f"target 调用 {_value(req.get('target_calls'))}；模型调用 {_value(req.get('model_calls'))}；工具调用 {_value(req.get('tool_calls'))}；"
        f"裁判调用 {_value(req.get('judge_calls'))}；裁判链步骤 {_value(req.get('judge_chain_steps'))}。",
        f"- 场景用量：输入 tokens {_value(usage.get('input_tokens'))}；输出 tokens {_value(usage.get('output_tokens'))}。"
        f"并发上限 {_value(conc.get('max_in_flight'))}；重叠对 {_value(conc.get('overlap_pairs'))}。",
        f"- SDK 配置：检索 max_concurrency {_value(sources['retrieval'].get('max_concurrency'))}，num_repetitions {_value(sources['retrieval'].get('num_repetitions'))}；"
        f"场景 max_concurrency {_value(sources['scenario'].get('max_concurrency'))}，num_repetitions {_value(sources['scenario'].get('num_repetitions'))}。",
    ])
    for kind in ("retrieval", "scenario"):
        exp = (next((r.get("experiment") for r in ret_groups.values() if r.get("experiment", {}).get("experiment_id")), None)
               if kind == "retrieval" else (sources[kind].get("experiment") or sc_sdk.get("experiment")))
        if exp:
            label = PLATFORM_LABELS.get(sources[kind].get("platform"), PLATFORM_LABELS[es.LANGSMITH_PLATFORM])
            lines.append(f"- {label} {kind}：ID `{exp.get('experiment_id') or exp.get('id') or '未采集'}`；链接 `{exp.get('experiment_url') or exp.get('url') or '未采集'}`。")
    ds_id = sources["scenario"]["dataset_identity"] or {}
    je = ident.get("judge_evidence") or {}
    lines.extend([
        f"- 远端核验：{sdk['retrieval']['remote_verification']}；{sc_sdk['remote_verification']}。", "", "## 身份与来源", "",
        f"- 检索来源目录：`{sources['retrieval']['root'] or '未采集'}`。",
        f"- 场景来源目录：`{sources['scenario']['root'] or '未采集'}`。",
        f"- 批准数据：version `{ds_id.get('version', '未采集')}`；manifest `{ds_id.get('manifest_sha256', '未采集')}`；content `{ds_id.get('content_sha256', '未采集')}`；corpus `{ds_id.get('corpus_sha256', '未采集')}`。",
        f"- 检索参数：`{_value(sources['retrieval'].get('parameters'))}`。",
        f"- 场景代码提交：`{ident.get('code', {}).get('commit', '未采集')}`；dirty `{_value(ident.get('code', {}).get('dirty'))}`。",
        f"- 场景物理索引：`{ident.get('index', {}).get('collection', '未采集')}`；清单 `{ident.get('index', {}).get('manifest_sha256', '未采集')}`。",
        f"- 生成模型：`{ident.get('generation', {}).get('model', '未采集')}`。",
        f"- 生成提示：`{ident.get('generation', {}).get('prompt_version', '未采集')}`。",
        f"- 裁判模型：`{ident.get('judge', {}).get('model', '未采集')}`。",
        f"- 裁判证据身份：model `{je.get('model', '未采集')}`；prompt `{je.get('prompt_version', '未采集')}`；metric `{je.get('metric_version', '未采集')}`。",
    ])
    for m, ids in sorted((ident.get("metric_identities") or {}).items()):
        lines.append(f"- 指标身份 `{m}`：{ids[0]}。" if len(ids) == 1 else f"- 指标身份 `{m}`：身份冲突 {len(ids)} 项。")
    return append_release_sections(lines, rel, summary["warnings"], heading="## 门禁")

def write_summary_files(output: Path, summary: dict) -> dict[str, str]:
    return write_summary_bundle(output, summary, report_lines(summary), summary_name=sm.SUMMARY_NAME, report_name=sm.REPORT_NAME, atomic=True)

def write_v3(path: Path, summary: dict) -> Path:
    current = path.read_text(encoding="utf-8") if path.is_file() else ""
    block = "\n".join([START_MARKER, *report_lines(summary), END_MARKER])
    starts, ends = current.count(START_MARKER), current.count(END_MARKER)
    if starts or ends:
        if starts != 1 or ends != 1:
            raise SDKSummaryError("v3 汇总标记不唯一，拒绝覆盖")
        start, end = current.index(START_MARKER), current.index(END_MARKER)
        if end <= start:
            raise SDKSummaryError("v3 汇总标记顺序非法，拒绝覆盖")
        candidate = current[:start] + block + current[end + len(END_MARKER):]
    else:
        candidate = f"{current.rstrip()}\n\n{block}\n" if current.strip() else f"{block}\n"
    if candidate.count(START_MARKER) != 1 or candidate.count(END_MARKER) != 1:
        raise SDKSummaryError("v3 候选内容标记校验失败")
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, candidate)
    return path

def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    def _configure(cmd: argparse.ArgumentParser, name: str) -> None:
        cmd.add_argument("--retrieval", type=Path, required=True, help="检索 SDK run.json 或运行目录")
        cmd.add_argument("--scenarios", type=Path, required=True, help="场景 SDK sdk-run.json 或运行目录")
        cmd.add_argument("--dataset", type=Path, required=True, help="批准数据版本目录")
        cmd.add_argument("--scope", choices=("auto", "formal", "validation"), default="auto", help="发布范围；定向范围始终不能作为有效发布")
        cmd.add_argument("--output", type=Path, required=name in {"report", "write-v3"}, default=None, help="汇总输出目录" if name in {"report", "write-v3"} else None)
        if name == "write-v3":
            cmd.add_argument("--v3", type=Path, required=True, help="v3 文档路径")

    return parse_summary_args(argv, "SDK 评测汇总、诊断报告与正式门禁", ("report", "check", "write-v3"), _configure)

def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    summary = build_summary(args.retrieval, args.scenarios, args.dataset, scope=args.scope)
    if args.command == "report":
        print(release_payload(summary, **write_summary_files(args.output, summary)))
        return 0
    if args.command == "write-v3":
        paths = write_summary_files(args.output, summary)
        print(release_payload(summary, v3=str(write_v3(args.v3, summary)), **paths))
        return 0
    print(release_payload(summary))
    return 0 if summary["release"]["effective"] else 1

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except DatasetError as error:
        raise SystemExit(f"评测数据未就绪: {error}") from None
    except (SDKSummaryError, es.ExternalSummaryError) as error:
        raise SystemExit(str(error)) from None
