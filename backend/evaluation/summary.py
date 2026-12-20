import argparse
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from statistics import mean
from typing import Any, Iterable, Sequence

from app.application.business.retrieval_response import (
    CANDIDATE_POOL_LIMIT,
    SEARCH_BUDGET,
    SEARCH_LIMIT,
    encoded_length,
)
from evaluation._reporting import (
    DATASET_KEYS,
    MODEL_KEYS,
    add_issue,
    append_release_sections,
    canonical_json,
    check_equal,
    check_link,
    declared_model,
    format_float,
    md_table,
    parse_json_dict,
    parse_summary_args,
    read_json,
    release_payload,
    write_summary_bundle,
)
from evaluation.contracts import GENERATION_METRICS, RequestBoundaryEvidence
from evaluation.dataset import BACKEND, EvaluationDataset, load_for_evaluation
from evaluation.generation_scoring import (
    GenerationMetricEvidence,
    ScoringAttemptSnapshot,
    run_judge_identity,
)
from evaluation.scenario_evidence import (
    ContextMappingError,
    context_items_from_request,
    current_input_entry_ids,
    sha256_text,
)
from evaluation.scenarios import (
    EXTERNAL_PROTOCOL_VERSION,
    RAGAS_PROTOCOL_VERSION,
    AssertionCheckpointArtifact,
    EventCapture,
    ExecutionPlan,
    GenerationCheckpointArtifact,
    ScenarioArtifact,
    ScenarioPlan,
    SearchStageRecord,
    _current_input_text,
    build_execution_plan,
    code_identity,
    generation_reference,
    judge_attempt_identity,
)

SUMMARY_SCHEMA = "fit-agent-evaluation-summary-1"
REPORT_NAME = "report.md"
SUMMARY_NAME = "summary.json"
ARTIFACT_FILES = ("scenario.json", "partial.json", "events.jsonl", "assertions.jsonl", "generation.jsonl", "retrieval.jsonl", "context.jsonl", "initial-state.json", "blocked.json", "failure.json")
_SNAPSHOT_FIELDS = ("metric_class", "metric_parameters", "metric_version", "ragas_version", "dependency_versions", "judge_model", "judge_base_url", "judge_timeout_seconds", "judge_sdk_max_retries", "judge_temperature", "ragas_run_config", "prompt_fingerprints", "prompt_digest", "scoring_input", "contexts", "model_input_truncated", "model_input_omitted_chars", "judge_calls", "chain_steps", "score")
_COVERAGE_KEYS = ("expected_scenarios", "observed_scenarios", "expected_events", "observed_events", "expected_checkpoints", "observed_checkpoints", "expected_metrics", "observed_metrics", "succeeded_metrics", "failed_metrics", "not_applicable_metrics", "unexecuted_metrics")
_add = add_issue
_read_json = read_json
_canonical = canonical_json
_format = format_float

class SummaryError(RuntimeError):
    pass

@dataclass
class MetricCell:
    checkpoint_id: str
    metric: str
    status: str
    score: float | None = None
    reason: str | None = None
    error: str | None = None

@dataclass
class ScenarioAggregate:
    scenario_id: str
    state: str
    expected_events: list[str]
    expected_checkpoints: list[str]
    expected_metrics: dict[str, list[str]]
    cells: dict[tuple[str, str], MetricCell] = field(default_factory=dict)
    observed_events: list[str] = field(default_factory=list)
    observed_checkpoints: set[tuple[str, str]] = field(default_factory=set)
    assertions_expected: int = 0
    assertions_observed: int = 0
    assertions_failed: int = 0
    assertions_missing: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    artifact: ScenarioArtifact | None = None

@dataclass
class RunLayout:
    run_dir: Path
    run: dict[str, Any]
    plan: ExecutionPlan
    dataset: EvaluationDataset
    dataset_scenarios: dict[str, dict[str, Any]]
    full_plan: ExecutionPlan
    aggregates: dict[str, ScenarioAggregate]
    issues: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

def _resolve(path: str | Path) -> Path:
    value = Path(path)
    return value if value.is_absolute() else BACKEND.parent / value

def _dataset_directory(run: dict[str, Any]) -> Path:
    dataset = run.get("dataset")
    if not isinstance(dataset, dict) or not dataset.get("version_dir"):
        raise SummaryError("run.json 缺少数据版本目录")
    return _resolve(dataset["version_dir"])

def _jsonl(path: Path) -> list[Any]:
    rows = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            raise SummaryError(f"{path.name} 第 {n} 行为空")
        rows.append(json.loads(line))
    return rows

def _model_rows(path: Path, model) -> list[Any]:
    return [model.model_validate(row) for row in _jsonl(path)]

def _verify_jsonl(scenario_root: Path, name: str, expected: Sequence[Any], model, issues: list[str], prefix: str) -> None:
    path = scenario_root / name
    if not path.exists():
        if expected:
            _add(issues, f"{prefix}:缺少 {name}")
        return
    try:
        rows = _model_rows(path, model)
    except Exception as error:
        _add(issues, f"{prefix}:{name} 无法解析: {type(error).__name__}: {error}")
        return
    if [r.model_dump(mode="json") for r in rows] != [r.model_dump(mode="json") for r in expected]:
        _add(issues, f"{prefix}:{name} 与场景产物不一致")

def _event_prefix(plan: ScenarioPlan, artifact: ScenarioArtifact, state: str, issues: list[str], prefix: str) -> None:
    observed = [ev.event_id for ev in artifact.events]
    if observed != plan.event_ids[: len(observed)]:
        _add(issues, f"{prefix}:事件顺序或身份与执行计划不一致")
    if state == "complete" and len(observed) != len(plan.event_ids):
        _add(issues, f"{prefix}:完成场景的事件覆盖不完整")
    if len(set(observed)) != len(observed):
        _add(issues, f"{prefix}:事件 ID 重复")
    for ev in artifact.events:
        if ev.scenario_id != plan.scenario_id:
            _add(issues, f"{prefix}:事件 {ev.event_id} 的 scenario_id 不一致")
        if ev.event_id not in plan.event_types:
            _add(issues, f"{prefix}:事件 {ev.event_id} 不在执行计划中")
        elif ev.event_type != plan.event_types[ev.event_id]:
            _add(issues, f"{prefix}:事件 {ev.event_id} 类型与计划不一致")
        if ev.event_type == "message" and ev.error is not None:
            _add(issues, f"{prefix}:消息事件 {ev.event_id} 执行失败: {ev.error}")
        if any(gap.ambiguous for gap in ev.context_gaps):
            _add(issues, f"{prefix}:事件 {ev.event_id} 存在 ambiguous 上下文")

def _expected_applicability(scenario: dict[str, Any], issues: list[str], prefix: str) -> tuple[dict[tuple[str, str], dict], dict[str, str]]:
    applicability: dict[tuple[str, str], dict] = {}
    event_by_checkpoint: dict[str, str] = {}
    for row in scenario["metric_applicability"]:
        if row["metric"] not in GENERATION_METRICS:
            continue
        key = (row["checkpoint_id"], row["metric"])
        if key in applicability:
            _add(issues, f"{prefix}:检查点适用性重复 {key[0]}/{key[1]}")
        applicability[key] = row
        if event_by_checkpoint.setdefault(row["checkpoint_id"], row["event_id"]) != row["event_id"]:
            _add(issues, f"{prefix}:检查点 {row['checkpoint_id']} 跨事件")
    return applicability, event_by_checkpoint

def _validate_assertions(
    scenario: dict[str, Any], plan: ScenarioPlan, artifact: ScenarioArtifact,
    state: str, run_id: str, issues: list[str], prefix: str,
) -> tuple[int, int, int, list[str]]:
    expected = Counter((r["checkpoint_id"], r["event_id"], r["kind"]) for r in scenario["assertions"])
    observed: Counter[tuple[str, str, str]] = Counter()
    failed = 0
    for cp in artifact.assertions:
        if cp.checkpoint_id not in plan.checkpoint_ids:
            _add(issues, f"{prefix}:断言检查点不在计划中 {cp.checkpoint_id}")
        if cp.event_id not in plan.event_ids:
            _add(issues, f"{prefix}:断言事件不在计划中 {cp.event_id}")
        if cp.binding_error is not None:
            _add(issues, f"{prefix}:断言绑定失败 {cp.checkpoint_id}: {cp.binding_error}")
        if cp.runner_error is not None:
            _add(issues, f"{prefix}:断言装配失败 {cp.checkpoint_id}: {cp.runner_error}")
        for outcome in cp.outcomes:
            check_link(outcome.checkpoint, run_id, plan.scenario_id, cp.event_id, cp.checkpoint_id,
                       f"{prefix}:断言证据身份错绑 {cp.checkpoint_id}/{outcome.kind}", issues)
            observed[(cp.checkpoint_id, cp.event_id, outcome.kind)] += 1
            if not outcome.passed:
                failed += 1
                _add(issues, f"{prefix}:断言失败 {cp.checkpoint_id}/{outcome.kind}")
    missing = ["/".join(key) for key in (expected - observed)]
    for label in missing:
        _add(issues, f"{prefix}:断言未执行 {label}")
    for key in (observed - expected):
        _add(issues, f"{prefix}:断言结果不在冻结定义中 {'/'.join(key)}")
    if state == "complete" and expected != observed:
        _add(issues, f"{prefix}:完成场景的断言覆盖不完整")
    return sum(expected.values()), sum(observed.values()), failed, missing

def _scoring_input_matches(evidence: GenerationMetricEvidence, checkpoint, issues: list[str], prefix: str) -> None:
    si = evidence.scoring_input
    if si.response != checkpoint.answer.visible_text:
        _add(issues, f"{prefix}:评分输入回答与实际回答不一致")
    if evidence.metric == "faithfulness":
        if si.user_input != checkpoint.user_input.message:
            _add(issues, f"{prefix}:忠实性评分输入缺少当前用户输入")
        if si.retrieved_contexts != [item.content for item in checkpoint.model_input.items]:
            _add(issues, f"{prefix}:忠实性评分输入上下文与实际上下文不一致")
        if si.reference is not None:
            _add(issues, f"{prefix}:忠实性评分输入不得携带 reference")
        if evidence.contexts != checkpoint.model_input.items:
            _add(issues, f"{prefix}:忠实性证据上下文与检查点不一致")
    else:
        if checkpoint.reference is None:
            _add(issues, f"{prefix}:事实正确性缺少审阅 reference")
        elif si.reference != checkpoint.reference.answer:
            _add(issues, f"{prefix}:事实正确性评分输入与 reference 不一致")
        if si.user_input is not None or si.retrieved_contexts is not None:
            _add(issues, f"{prefix}:事实正确性评分输入不得携带用户输入或上下文")
        if evidence.contexts:
            _add(issues, f"{prefix}:事实正确性证据不得携带上下文")

def _validate_attempt(
    attempts: Sequence[ScoringAttemptSnapshot], metric: str, checkpoint_link,
    expected_status: str, score: float | None, issues: list[str], prefix: str,
) -> ScoringAttemptSnapshot | None:
    selected = [a for a in attempts if a.metric == metric and a.checkpoint == checkpoint_link]
    if len(selected) != 1:
        _add(issues, f"{prefix}:{metric} 必须有唯一一次真实评分尝试，实际 {len(selected)}")
        return None
    attempt = selected[0]
    if attempt.status != expected_status:
        _add(issues, f"{prefix}:{metric} 尝试状态与结果不一致")
    if expected_status == "succeeded" and attempt.score != score:
        _add(issues, f"{prefix}:{metric} 尝试分数与结果不一致")
    if expected_status == "failed" and attempt.error is None:
        _add(issues, f"{prefix}:{metric} 失败尝试缺少错误依据")
    return attempt

def _validate_generation(
    scenario: dict[str, Any], plan: ScenarioPlan, artifact: ScenarioArtifact, state: str,
    run_id: str, issues: list[str], prefix: str,
    all_evidence: list[GenerationMetricEvidence], all_attempt_models: set[str],
) -> None:
    applicability, event_by_cp = _expected_applicability(scenario, issues, prefix)
    if artifact.generation_metrics != plan.generation_metrics:
        _add(issues, f"{prefix}:场景生成指标声明与执行计划不一致")
    rows: dict[str, GenerationCheckpointArtifact] = {}
    for row in artifact.generation:
        if row.checkpoint_id in rows:
            _add(issues, f"{prefix}:生成检查点产物重复 {row.checkpoint_id}")
            continue
        rows[row.checkpoint_id] = row
        if row.event_id != event_by_cp.get(row.checkpoint_id):
            _add(issues, f"{prefix}:生成检查点事件错绑 {row.checkpoint_id}")
        if row.runner_error is not None:
            _add(issues, f"{prefix}:生成评分执行失败 {row.checkpoint_id}: {row.runner_error}")
        if row.incomplete_metrics:
            _add(issues, f"{prefix}:生成指标未完成 {row.checkpoint_id}/{','.join(row.incomplete_metrics)}")
        if row.checkpoint is not None:
            check_link(row.checkpoint.checkpoint, run_id, plan.scenario_id, row.event_id, row.checkpoint_id,
                       f"{prefix}:生成检查点身份错绑 {row.checkpoint_id}", issues)
        if row.result is None:
            _add(issues, f"{prefix}:生成检查点缺少结果 {row.checkpoint_id}")
            continue
        check_link(row.result.checkpoint, run_id, plan.scenario_id, row.event_id, row.checkpoint_id,
                   f"{prefix}:生成结果身份错绑 {row.checkpoint_id}", issues)
    for cid, metrics in plan.generation_metrics.items():
        row = rows.get(cid)
        result = None if row is None else row.result
        outcomes = {} if result is None else {i.metric: i for i in result.outcomes}
        if result is not None and len(outcomes) != len(result.outcomes):
            _add(issues, f"{prefix}:检查点指标结果重复 {cid}")
        for metric in metrics:
            expected, outcome = applicability.get((cid, metric)), outcomes.get(metric)
            if expected is None:
                _add(issues, f"{prefix}:缺少冻结适用性 {cid}/{metric}")
            if outcome is None:
                _add(issues, f"{prefix}:生成指标未执行 {cid}/{metric}")
                if row is not None and row.checkpoint is not None:
                    _add(issues, f"{prefix}:生成指标缺少真实结果 {cid}/{metric}")
                continue
            if expected is not None and not expected["applicable"]:
                if outcome.status != "not_applicable":
                    _add(issues, f"{prefix}:不适用指标出现结果 {cid}/{metric}")
                elif outcome.reason != expected["reason"]:
                    _add(issues, f"{prefix}:不适用原因偏离冻结记录 {cid}/{metric}")
                continue
            if expected is not None and outcome.status == "not_applicable":
                _add(issues, f"{prefix}:适用指标被标为不适用 {cid}/{metric}")
                continue
            if outcome.status == "applicable":
                _add(issues, f"{prefix}:适用指标尚无结果 {cid}/{metric}")
                continue
            if outcome.status not in {"succeeded", "failed"}:
                _add(issues, f"{prefix}:未知指标状态 {cid}/{metric}/{outcome.status}")
                continue
            if row is None or row.checkpoint is None:
                _add(issues, f"{prefix}:适用指标缺少真实检查点 {cid}/{metric}")
                continue
            sub_prefix = f"{prefix}/{cid}/{metric}"
            if outcome.status == "failed":
                _validate_attempt(row.attempts, metric, row.checkpoint.checkpoint, "failed", None, issues, sub_prefix)
                continue
            matches = [ev for ev in row.evidence if ev.metric == metric and ev.checkpoint == row.checkpoint.checkpoint]
            if len(matches) != 1:
                _add(issues, f"{prefix}:成功指标必须唯一关联评分证据 {cid}/{metric}")
                continue
            evidence = matches[0]
            if evidence.error is not None:
                _add(issues, f"{prefix}:成功指标关联了失败证据 {cid}/{metric}")
            if evidence.score != outcome.score:
                _add(issues, f"{prefix}:结果分数与证据分数不一致 {cid}/{metric}")
            _scoring_input_matches(evidence, row.checkpoint, issues, sub_prefix)
            attempt = _validate_attempt(row.attempts, metric, row.checkpoint.checkpoint, "succeeded", outcome.score, issues, sub_prefix)
            if attempt is not None:
                check_equal(
                    {f: getattr(evidence, f) for f in _SNAPSHOT_FIELDS},
                    {f: getattr(attempt, f) for f in _SNAPSHOT_FIELDS},
                    _SNAPSHOT_FIELDS, lambda f: f"{prefix}:成功证据与评分尝试不一致 {cid}/{metric}/{f}", issues,
                )
        for outcome in outcomes.values():
            if outcome.metric not in metrics:
                _add(issues, f"{prefix}:生成结果包含计划外指标 {cid}/{outcome.metric}")
    for row in artifact.generation:
        link = None if row.checkpoint is None else row.checkpoint.checkpoint
        succeeded = {o.metric for o in ([] if row.result is None else row.result.outcomes) if o.status == "succeeded"}
        for ev in row.evidence:
            if ev.error is not None:
                _add(issues, f"{prefix}:评分证据包含错误 {row.checkpoint_id}/{ev.metric}")
            if link is None or ev.checkpoint != link or ev.metric not in succeeded:
                _add(issues, f"{prefix}:评分证据未绑定成功结果 {row.checkpoint_id}/{ev.metric}")
            all_evidence.append(ev)
        all_attempt_models.update(a.judge_model for a in row.attempts)

def _validate_retrieval(
    plan: ScenarioPlan, artifact: ScenarioArtifact, run_id: str,
    issues: list[str], prefix: str, records: list[SearchStageRecord],
) -> None:
    if [r.sequence for r in artifact.retrieval] != list(range(len(artifact.retrieval))):
        _add(issues, f"{prefix}:检索序号不连续")
    for rec in artifact.retrieval:
        records.append(rec)
        pool, final = rec.candidate_pool, rec.final_model_input
        checks = (
            (rec.run_id != run_id, f"{prefix}:检索记录 run_id 不一致 {rec.sequence}"),
            (rec.scenario_id != plan.scenario_id, f"{prefix}:检索记录 scenario_id 不一致 {rec.sequence}"),
            (rec.event_id not in plan.event_ids, f"{prefix}:检索记录事件不在计划中 {rec.event_id}"),
            (not rec.index_collection.strip(), f"{prefix}:检索记录缺少物理索引集合"),
            (sha256_text(rec.index_manifest_json) != rec.index_manifest_sha256, f"{prefix}:检索索引清单摘要不一致 {rec.sequence}"),
            (len(pool) > CANDIDATE_POOL_LIMIT, f"{prefix}:候选池超过 {CANDIDATE_POOL_LIMIT} 条"),
            (len(final) > SEARCH_LIMIT, f"{prefix}:最终输入超过 {SEARCH_LIMIT} 条"),
            (len(set(pool)) != len(pool), f"{prefix}:候选池动作 ID 重复"),
            (len(set(final)) != len(final), f"{prefix}:最终输入动作 ID 重复"),
            (not set(final) <= set(pool), f"{prefix}:最终输入不是候选池子集"),
            (len(rec.scores) != len(pool), f"{prefix}:候选分数数量与候选池不一致"),
            (any(type(v) not in (int, float) or not math.isfinite(v) for v in rec.scores), f"{prefix}:候选分数非有限值"),
        )
        for bad, msg in checks:
            if bad:
                _add(issues, msg)
        if rec.experiment == "rerank":
            if rec.rerank is None:
                _add(issues, f"{prefix}:重排实验缺少重排证据")
            else:
                rows = rec.rerank.scored
                if len(rows) != len(pool):
                    _add(issues, f"{prefix}:重排结果数量与候选池不一致")
                if any(r.rrf_rank >= len(pool) for r in rows):
                    _add(issues, f"{prefix}:重排原排名越界")
                elif [r.id for r in rows] != [pool[r.rrf_rank] for r in rows]:
                    _add(issues, f"{prefix}:重排原排名与候选池不一致")
                if {r.id for r in rows} != set(pool):
                    _add(issues, f"{prefix}:重排结果未完整覆盖候选池")
                order = {r.id: idx for idx, r in enumerate(rows)}
                positions = [order[item] for item in final if item in order]
                if len(positions) != len(final) or positions != sorted(positions):
                    _add(issues, f"{prefix}:最终输入未按重排顺序排列")
        elif rec.rerank is not None:
            _add(issues, f"{prefix}:RRF baseline 包含重排证据")
        response = rec.response_json
        if set(response) != {"items", "has_more"}:
            _add(issues, f"{prefix}:公开检索响应字段非法")
            continue
        items = response["items"]
        if not isinstance(items, list) or not isinstance(response["has_more"], bool) or any(not isinstance(i, dict) for i in items):
            _add(issues, f"{prefix}:公开检索响应结构非法")
            continue
        if [i.get("id") for i in items] != final:
            _add(issues, f"{prefix}:公开响应与最终模型输入不一致")
        if len(items) > SEARCH_LIMIT:
            _add(issues, f"{prefix}:公开响应超过 {SEARCH_LIMIT} 条")
        try:
            chars = encoded_length(response)
        except (TypeError, ValueError):
            _add(issues, f"{prefix}:公开响应无法计算字符预算")
        else:
            if chars > SEARCH_BUDGET:
                _add(issues, f"{prefix}:公开响应超出字符预算")

def _read_artifact(scenario_root: Path, scenario_id: str, issues: list[str], prefix: str) -> tuple[str, ScenarioArtifact | None]:
    complete, partial = scenario_root / "scenario.json", scenario_root / "partial.json"
    blocked, failure = scenario_root / "blocked.json", scenario_root / "failure.json"
    if complete.exists() and partial.exists():
        _add(issues, f"{prefix}:同时存在完整产物与部分产物")
    path = complete if complete.exists() else partial
    if not path.exists():
        return "missing", None
    try:
        artifact = ScenarioArtifact.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception as error:
        _add(issues, f"{prefix}:场景产物无法解析 {type(error).__name__}: {error}")
        return "invalid", None
    if artifact.scenario_id != scenario_id:
        _add(issues, f"{prefix}:场景产物 scenario_id 不一致")
    if complete.exists():
        if blocked.exists() or failure.exists():
            _add(issues, f"{prefix}:完整产物同时带失败标记")
        return "complete", artifact
    if blocked.exists():
        return "blocked", artifact
    if failure.exists():
        return "failed", artifact
    _add(issues, f"{prefix}:部分产物缺少 blocked/failure 标记")
    return "unmarked", artifact

def _validate_context_projection(
    checkpoint, boundary: RequestBoundaryEvidence | None, event: EventCapture,
    request: dict[str, Any], issues: list[str], prefix: str, checkpoint_id: str,
) -> None:
    if boundary is None:
        _add(issues, f"{prefix}:缺少请求节点身份证据 {checkpoint_id}")
        return
    if (boundary.session_id, boundary.run_id, boundary.request_entry_id) != (event.session_id, event.run_id, event.request_entry_id):
        _add(issues, f"{prefix}:请求节点身份与事件边界不一致 {checkpoint_id}")
        return
    current_ids = current_input_entry_ids(boundary.nodes, boundary.run_id, boundary.request_entry_id)
    try:
        mapping = context_items_from_request(
            request, api=boundary.api, session_id=boundary.session_id,
            current_entry_ids=current_ids, nodes=boundary.nodes, tool_nodes=boundary.tool_nodes,
        )
    except ContextMappingError as error:
        _add(issues, f"{prefix}:请求节点无法重放上下文映射 {checkpoint_id}: {error}")
        return
    if mapping.ambiguous:
        _add(issues, f"{prefix}:请求节点存在无法绑定的上下文 {checkpoint_id}")
        return
    if mapping.tool_identity_map != event.tool_identity_map:
        _add(issues, f"{prefix}:请求工具身份与事件证据不一致 {checkpoint_id}")
    expected_items, actual_items = mapping.items, checkpoint.model_input.items
    if len(expected_items) != len(actual_items):
        _add(issues, f"{prefix}:模型输入上下文条目数量与真实请求不一致 {checkpoint_id}")
    else:
        for exp, act in zip(expected_items, actual_items, strict=True):
            if exp.content != act.content:
                _add(issues, f"{prefix}:模型输入上下文顺序或正文与真实请求不一致 {checkpoint_id}")
                break
            if exp != act:
                _add(issues, f"{prefix}:模型输入上下文来源或身份与真实请求不一致 {checkpoint_id}")
                break
    if checkpoint.user_input.message != _current_input_text(mapping.items, current_ids):
        _add(issues, f"{prefix}:检查点当前输入与请求上下文不一致 {checkpoint_id}")

def _answer_model_call(event: EventCapture):
    if not event.answer_message_id:
        return None
    matching = [c for c in event.model_calls if c.message_id == event.answer_message_id]
    if not matching:
        return None
    stopped = [c for c in matching if c.status == "stop"]
    return stopped[-1] if stopped else matching[-1]

def _read_request_file(calls_root: Path, call, issues: list[str], prefix: str, checkpoint_id: str) -> dict[str, Any] | None:
    rel = PurePosixPath(call.request_path)
    if rel.is_absolute() or ".." in rel.parts or rel.parts[:1] != ("requests",):
        _add(issues, f"{prefix}:模型请求证据路径非法 {checkpoint_id}/{call.request_path}")
        return None
    path = calls_root / call.request_path
    if not path.is_file():
        _add(issues, f"{prefix}:模型请求证据文件缺失 {checkpoint_id}/{call.request_path}")
        return None
    text = path.read_text(encoding="utf-8")
    if sha256_text(text) != call.request_sha256:
        _add(issues, f"{prefix}:模型请求证据摘要不一致 {checkpoint_id}")
        return None
    payload = json.loads(text)
    if not isinstance(payload, dict):
        _add(issues, f"{prefix}:模型请求证据不是合法对象 {checkpoint_id}")
        return None
    return payload

def _frozen_applicability(scenario: dict[str, Any], checkpoint_id: str) -> list[dict[str, Any]]:
    return [{"metric": r["metric"], "applicable": r["applicable"], "reason": r["reason"]}
            for r in scenario["metric_applicability"] if r["checkpoint_id"] == checkpoint_id and r["metric"] in GENERATION_METRICS]

def _verify_checkpoint_call(
    checkpoint, boundary, event: EventCapture | None, declared: dict[str, Any],
    calls_root: Path, issues: list[str], prefix: str, checkpoint_id: str,
) -> bool:
    if event is None:
        _add(issues, f"{prefix}:生成检查点缺少事件捕获 {checkpoint_id}")
        return False
    if event.answer_text is None or event.answer_text != checkpoint.answer.visible_text:
        _add(issues, f"{prefix}:检查点回答与事件捕获不一致 {checkpoint_id}")
    if event.answer_structured != checkpoint.answer.structured_snapshot:
        _add(issues, f"{prefix}:检查点结构化回答与事件捕获不一致 {checkpoint_id}")
    return True

def _replay_checkpoint_request(
    checkpoint, boundary, event: EventCapture, declared: dict[str, Any],
    calls_root: Path, issues: list[str], prefix: str, checkpoint_id: str,
) -> None:
    call = _answer_model_call(event)
    if call is None:
        _add(issues, f"{prefix}:检查点回答未关联真实模型调用 {checkpoint_id}")
        return
    request = _read_request_file(calls_root, call, issues, prefix, checkpoint_id)
    if request is None:
        return
    if tuple(getattr(call, k) for k in MODEL_KEYS) != tuple(declared.get(k) for k in MODEL_KEYS):
        _add(issues, f"{prefix}:检查点模型调用与生成身份不一致 {checkpoint_id}")
    if boundary is not None and boundary.api != call.api:
        _add(issues, f"{prefix}:请求节点身份与模型调用不一致 {checkpoint_id}")
    _validate_context_projection(checkpoint, boundary, event, request, issues, prefix, checkpoint_id)

def _validate_checkpoint_sources(
    layout: RunLayout, plan: ScenarioPlan, scenario: dict[str, Any],
    artifact: ScenarioArtifact, issues: list[str], prefix: str,
) -> None:
    events = {ev.event_id: ev for ev in artifact.events}
    frozen_events = {r["event_id"]: r for r in scenario["events"]}
    declared = declared_model(layout.run.get("identity", {}).get("generation", {}))
    calls_root = layout.run_dir / plan.scenario_id / "model-calls"
    expected_prior = [{"role": i["role"], "content": i["content"]} for i in scenario["input"]["prior_messages"]]
    for row in artifact.generation:
        cp = row.checkpoint
        if cp is None:
            continue
        cid, event = row.checkpoint_id, events.get(row.event_id)
        if not _verify_checkpoint_call(cp, row.request_boundary, event, declared, calls_root, issues, prefix, cid):
            continue
        assert event is not None
        frozen = (frozen_events.get(row.event_id, {}).get("content") or "").strip()
        if frozen and frozen not in cp.user_input.message:
            _add(issues, f"{prefix}:检查点当前输入缺少冻结事件正文 {cid}")
        if [{"role": i.role, "content": i.content} for i in cp.user_input.prior_messages] != expected_prior:
            _add(issues, f"{prefix}:检查点历史输入偏离冻结数据 {cid}")
        exp_app = _frozen_applicability(scenario, cid)
        obs_app = [{"metric": i.metric, "applicable": i.applicable, "reason": i.reason} for i in cp.applicability]
        if sorted(map(_canonical, exp_app)) != sorted(map(_canonical, obs_app)):
            _add(issues, f"{prefix}:检查点适用性偏离冻结数据 {cid}")
        if any(i["applicable"] for i in exp_app) and cp.reference != generation_reference(scenario, cid):
            _add(issues, f"{prefix}:检查点 reference 与冻结数据不一致 {cid}")
        _replay_checkpoint_request(cp, row.request_boundary, event, declared, calls_root, issues, prefix, cid)

def _validate_scenario(
    layout: RunLayout, plan: ScenarioPlan, state: str, artifact: ScenarioArtifact | None,
    evidence: list[GenerationMetricEvidence], attempt_models: set[str],
    retrieval_records: list[SearchStageRecord],
) -> ScenarioAggregate:
    scenario = layout.dataset_scenarios[plan.scenario_id]
    agg = ScenarioAggregate(
        scenario_id=plan.scenario_id, state=state, expected_events=list(plan.event_ids),
        expected_checkpoints=list(plan.checkpoint_ids),
        expected_metrics={cid: list(ms) for cid, ms in plan.generation_metrics.items()},
        artifact=artifact,
    )
    prefix = f"scenario:{plan.scenario_id}"
    if artifact is None:
        _add(agg.issues, f"{prefix}:缺少场景产物")
        agg.assertions_missing = [f"{r['checkpoint_id']}/{r['event_id']}/{r['kind']}" for r in scenario["assertions"]]
        return agg
    run_id, sroot = layout.plan.run_id, layout.run_dir / plan.scenario_id
    for cond, msg in (
        (artifact.run_id != run_id, f"{prefix}:场景 run_id 不一致"),
        (artifact.blocked is not None, f"{prefix}:场景 blocked: {artifact.blocked}"),
        (artifact.runner_error is not None, f"{prefix}:场景执行失败: {artifact.runner_error}"),
        (state != "complete", f"{prefix}:场景状态为 {state}"),
    ):
        if cond:
            _add(agg.issues, msg)
    _event_prefix(plan, artifact, state, agg.issues, prefix)
    agg.observed_events = [ev.event_id for ev in artifact.events]
    for name, expected, model in (
        ("events.jsonl", artifact.events, EventCapture),
        ("assertions.jsonl", artifact.assertions, AssertionCheckpointArtifact),
        ("generation.jsonl", artifact.generation, GenerationCheckpointArtifact),
        ("retrieval.jsonl", artifact.retrieval, SearchStageRecord),
    ):
        _verify_jsonl(sroot, name, expected, model, agg.issues, prefix)
    ctx_path = sroot / "context.jsonl"
    if ctx_path.exists():
        try:
            ctx_rows = _jsonl(ctx_path)
        except Exception as error:
            _add(agg.issues, f"{prefix}:context.jsonl 无法解析: {type(error).__name__}: {error}")
            ctx_rows = []
        expected_ctx = [{"event_id": ev.event_id, "tool_identity_map": ev.tool_identity_map,
                         "context_gaps": [g.model_dump(mode="json") for g in ev.context_gaps]} for ev in artifact.events]
        if ctx_rows != expected_ctx:
            _add(agg.issues, f"{prefix}:context.jsonl 与事件证据不一致")
    elif artifact.events:
        _add(agg.issues, f"{prefix}:缺少 context.jsonl")
    agg.assertions_expected, agg.assertions_observed, agg.assertions_failed, agg.assertions_missing = _validate_assertions(
        scenario, plan, artifact, state, run_id, agg.issues, prefix
    )
    _validate_generation(scenario, plan, artifact, state, run_id, agg.issues, prefix, evidence, attempt_models)
    _validate_checkpoint_sources(layout, plan, scenario, artifact, agg.issues, prefix)
    _validate_retrieval(plan, artifact, run_id, agg.issues, prefix, retrieval_records)
    for row in artifact.generation:
        if row.result is None:
            continue
        for o in row.result.outcomes:
            agg.cells[(row.checkpoint_id, o.metric)] = MetricCell(row.checkpoint_id, o.metric, o.status, o.score, o.reason, o.error)
            agg.observed_checkpoints.add((row.event_id, row.checkpoint_id))
    for cp in artifact.assertions:
        if cp.outcomes:
            agg.observed_checkpoints.add((cp.event_id, cp.checkpoint_id))
    return agg

def _compare_dataset(run: dict[str, Any], dataset: EvaluationDataset, issues: list[str]) -> None:
    recorded = run.get("dataset")
    if not isinstance(recorded, dict):
        _add(issues, "identity:run.json 缺少数据身份")
        return
    check_equal(recorded, dataset.identity(), DATASET_KEYS, lambda k: f"identity:数据身份不一致 {k}", issues)

def _compare_plan(layout: RunLayout) -> None:
    ids = {item.scenario_id for item in layout.plan.scenarios}
    expected = build_execution_plan(layout.dataset, [s for s in layout.dataset.scenarios if s["scenario_id"] in ids], layout.plan.run_id)
    if layout.plan != expected:
        _add(layout.issues, "coverage:执行计划与冻结数据不一致")
    if layout.plan != build_execution_plan(layout.dataset, list(layout.dataset.scenarios), layout.plan.run_id):
        _add(layout.warnings, "scope:定向验证范围，仅用于诊断，不能作为有效发布")
        for item in layout.plan.scenarios:
            if item.scenario_id not in layout.dataset_scenarios:
                _add(layout.issues, f"coverage:未知场景 {item.scenario_id}")

def load_run(run_dir: Path, version_dir: Path | None = None) -> RunLayout:
    run_dir = Path(run_dir).resolve()
    if not run_dir.is_dir():
        raise SummaryError(f"运行目录不存在: {run_dir}")
    run_path, plan_path = run_dir / "run.json", run_dir / "plan.json"
    if not run_path.is_file() or not plan_path.is_file():
        raise SummaryError("运行目录缺少 run.json 或 plan.json")
    run = _read_json(run_path)
    mode, protocol = run.get("scoring_mode"), run.get("protocol_version")
    if mode == "external" or protocol == EXTERNAL_PROTOCOL_VERSION:
        if mode != "external" or protocol != EXTERNAL_PROTOCOL_VERSION:
            raise SummaryError("run.json 评分模式与协议版本不一致")
        raise SummaryError("外部裁判运行仅支持 SDK 目录布局 (sdk-run.json)；请使用 python -m evaluation.sdk_summary report/check")
    if mode not in (None, "ragas"):
        raise SummaryError(f"run.json 评分模式不受支持: {mode!r}")
    if protocol is not None and protocol != RAGAS_PROTOCOL_VERSION:
        raise SummaryError(f"run.json 评分协议版本与评分模式不一致: {protocol!r}")
    plan = ExecutionPlan.model_validate(_read_json(plan_path))
    if run.get("run_id") != plan.run_id:
        raise SummaryError("run.json 与 plan.json 的 run_id 不一致")
    dataset = load_for_evaluation(Path(version_dir).resolve() if version_dir is not None else _dataset_directory(run))
    layout = RunLayout(
        run_dir=run_dir, run=run, plan=plan, dataset=dataset,
        dataset_scenarios={s["scenario_id"]: s for s in dataset.scenarios},
        full_plan=build_execution_plan(dataset, list(dataset.scenarios), plan.run_id), aggregates={},
    )
    _compare_dataset(run, dataset, layout.issues)
    _compare_plan(layout)
    planned = {i.scenario_id for i in plan.scenarios}
    for child in sorted(run_dir.iterdir()):
        if child.is_dir() and child.name not in planned:
            _add(layout.issues, f"coverage:未登记的场景目录 {child.name}")
    evidence: list[GenerationMetricEvidence] = []
    attempt_models: set[str] = set()
    retrieval_records: list[SearchStageRecord] = []
    for item in plan.scenarios:
        state, artifact = _read_artifact(run_dir / item.scenario_id, item.scenario_id, layout.issues, f"scenario:{item.scenario_id}")
        layout.aggregates[item.scenario_id] = _validate_scenario(layout, item, state, artifact, evidence, attempt_models, retrieval_records)
    run["_all_evidence"], run["_attempt_models"], run["_retrieval_records"] = evidence, attempt_models, retrieval_records
    _validate_identity(layout, evidence, attempt_models, retrieval_records)
    return layout

def _validate_identity(
    layout: RunLayout, evidence: Sequence[GenerationMetricEvidence],
    attempt_models: Iterable[str], retrieval_records: Sequence[SearchStageRecord],
) -> None:
    identity, issues = layout.run.get("identity"), layout.issues
    if not isinstance(identity, dict):
        _add(issues, "identity:缺少运行身份")
        return
    for key in ("dataset", "code", "retrieval", "generation", "judge"):
        if key not in identity:
            _add(issues, f"identity:缺少 {key} 身份")
    if identity.get("missing"):
        _add(issues, f"identity:运行身份缺失 {','.join(sorted(set(identity['missing'])))}")
    if identity.get("status") != "complete":
        _add(issues, "identity:运行身份未完成")
    if identity.get("incomplete"):
        _add(issues, f"identity:运行仍不完整 {','.join(sorted(set(identity['incomplete'])))}")
    if isinstance(identity.get("code"), dict):
        check_equal(identity["code"], code_identity(), ("commit", "lock_sha256", "source_sha256"),
                    lambda k: f"identity:运行代码身份与当前工作区不一致 {k}", issues)
    gen = identity.get("generation")
    if isinstance(gen, dict):
        model = gen.get("model")
        if not isinstance(model, str) or not model.strip():
            _add(issues, "identity:缺少生成模型身份")
        else:
            try:
                parsed = json.loads(model)
            except ValueError:
                _add(issues, "identity:生成模型身份不是合法 JSON")
            else:
                for key in MODEL_KEYS:
                    if not isinstance(parsed.get(key), str) or not parsed[key].strip():
                        _add(issues, f"identity:生成模型身份缺少 {key}")
        if not isinstance(gen.get("prompt_version"), str) or not gen["prompt_version"].strip():
            _add(issues, "identity:缺少生成提示身份")
    judge = identity.get("judge")
    if isinstance(judge, dict):
        if not judge.get("model"):
            _add(issues, "identity:缺少裁判模型身份")
        if not judge.get("prompt_version") or not judge.get("metric_version"):
            _add(issues, "identity:缺少裁判提示或指标版本")
    elif judge is not None:
        _add(issues, "identity:裁判身份结构非法")
    if isinstance(gen, dict) and isinstance(judge, dict):
        gen_model = parse_json_dict(gen.get("model", "{}")).get("model")
        fields, missing_fields = judge_attempt_identity(attempt_models, gen_model, judge.get("model"))
        if missing_fields:
            _add(issues, f"identity:裁判尝试模型冲突 {','.join(missing_fields)}")
        check_equal(identity, fields, tuple(fields), lambda k: f"identity:裁判尝试身份不一致 {k}", issues)
    if evidence:
        try:
            computed = run_judge_identity(evidence).model_dump(mode="json")
        except Exception as error:
            _add(issues, f"identity:裁判身份无法生成 {type(error).__name__}: {error}")
        else:
            if isinstance(judge, dict):
                check_equal(judge, computed, ("model", "prompt_version", "metric_version"),
                            lambda k: f"identity:裁判身份与证据不一致 {k}", issues)
        by_metric: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
        for item in evidence:
            by_metric[item.metric].add((item.metric_class, item.metric_version, item.prompt_digest))
        for metric, values in by_metric.items():
            if len(values) > 1:
                _add(issues, f"identity:同一指标存在多个配置或提示身份 {metric}")
        if len({i.judge_model for i in evidence}) > 1:
            _add(issues, "identity:同一运行存在多个裁判模型身份")
    elif judge is not None:
        _add(issues, "identity:缺少真实裁判评分证据")
    ret = identity.get("retrieval")
    if not isinstance(ret, dict):
        return
    if ret.get("index_conflict"):
        _add(issues, "identity:检索物理索引身份冲突")
    if ret.get("missing"):
        _add(issues, f"identity:检索身份缺失 {','.join(ret['missing'])}")
    index, distinct = ret.get("index"), {(r.index_collection, r.index_manifest_sha256) for r in retrieval_records}
    if len(distinct) > 1:
        _add(issues, "identity:检索记录存在多个物理索引身份")
    elif distinct:
        if not index:
            _add(issues, "identity:检索记录存在但运行身份缺少物理索引")
        else:
            try:
                rec = json.loads(index)
            except ValueError:
                _add(issues, "identity:物理索引身份不是合法 JSON")
            else:
                col, sha = next(iter(distinct))
                if (rec.get("collection"), rec.get("manifest_sha256")) != (col, sha):
                    _add(issues, "identity:物理索引身份与检索记录不一致")
    elif index:
        _add(issues, "identity:未执行检索但运行身份包含物理索引")
    rerank_recs = [r for r in retrieval_records if r.rerank is not None]
    if rerank_recs:
        if any(r.experiment != "rerank" for r in retrieval_records):
            _add(issues, "identity:重排与基线检索记录混合")
        r_ids = {(r.rerank.identity.model, sha256_text(r.rerank.identity.endpoint), r.rerank.identity.text_version)
                 for r in rerank_recs if r.rerank is not None and r.rerank.identity is not None}
        if len(r_ids) > 1:
            _add(issues, "identity:检索记录存在多个重排身份")
        recorded = ret.get("rerank")
        if not recorded:
            _add(issues, "identity:检索记录存在但运行身份缺少重排配置")
        elif r_ids:
            try:
                parsed = json.loads(recorded)
            except ValueError:
                _add(issues, "identity:重排身份不是合法 JSON")
            else:
                m, ep, ver = next(iter(r_ids))
                if (parsed.get("model"), parsed.get("endpoint"), parsed.get("text_version")) != (m, ep, ver):
                    _add(issues, "identity:重排身份与检索记录不一致")
    elif ret.get("rerank"):
        _add(issues, "identity:未执行重排但运行身份包含重排配置")

def _aggregate(layout: RunLayout) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    for metric in GENERATION_METRICS:
        counts: Counter[str] = Counter()
        expected_total = 0
        available: list[float] = []
        complete: list[float] = []
        scenario_values: dict[str, Any] = {}
        for agg in layout.aggregates.values():
            expected = [cid for cid, ms in agg.expected_metrics.items() if metric in ms]
            if not expected:
                continue
            expected_total += len(expected)
            values: list[float] = []
            complete_sc = True
            for cid in expected:
                cell = agg.cells.get((cid, metric))
                status = "missing" if cell is None else (cell.status if cell.status in {"succeeded", "failed", "not_applicable", "applicable"} else "missing")
                counts[status] += 1
                if status == "succeeded":
                    values.append(cell.score)
                elif status != "not_applicable":
                    complete_sc = False
            value = mean(values) if values else None
            if values:
                available.append(value)
                if complete_sc:
                    complete.append(value)
            scenario_values[agg.scenario_id] = {
                "value": value, "complete": complete_sc,
                "succeeded_checkpoints": len(values), "expected_checkpoints": len(expected),
            }
        metrics[metric] = {"expected_checkpoints": expected_total, "succeeded_checkpoints": counts["succeeded"], "failed_checkpoints": counts["failed"], "not_applicable_checkpoints": counts["not_applicable"], "applicable_checkpoints": counts["applicable"], "missing_checkpoints": counts["missing"], "available_scenarios": len(available), "complete_scenarios": len(complete), "mean_including_partial": mean(available) if available else None, "mean_complete_only": mean(complete) if complete else None, "scenario_values": scenario_values}
    return {"aggregation": {"within_scenario": "mean_of_succeeded_checkpoints", "across_scenarios": "macro_mean", "denominators": {"mean_including_partial": "scenarios with at least one succeeded checkpoint", "mean_complete_only": "scenarios with no failed/applicable/missing checkpoints and at least one succeeded checkpoint"}, "not_applicable": "excluded from denominator; retained as reason", "failed": "excluded from denominator; never replaced by zero"}, "metrics": metrics}

def _checkpoint_events(scenario: dict[str, Any]) -> list[tuple[str, str]]:
    return sorted({(r["event_id"], r["checkpoint_id"]) for k in ("reference", "rubric", "assertions", "metric_applicability") for r in scenario[k]})

def _coverage(layout: RunLayout) -> dict[str, Any]:
    exp_metrics = {(i.scenario_id, cid, m) for i in layout.plan.scenarios for cid, ms in i.generation_metrics.items() for m in ms}
    obs_metrics: set[tuple[str, str, str]] = set()
    status_counts: Counter[str] = Counter()
    obs_cps: set[tuple[str, str, str]] = set()
    obs_events: set[tuple[str, str]] = set()
    for agg in layout.aggregates.values():
        for (cid, m), cell in agg.cells.items():
            key = (agg.scenario_id, cid, m)
            if key in exp_metrics:
                obs_metrics.add(key)
                status_counts[cell.status] += 1
        obs_events.update((agg.scenario_id, eid) for eid in agg.observed_events)
        obs_cps.update((agg.scenario_id, eid, cid) for eid, cid in agg.observed_checkpoints)
    exp_cps = {(i.scenario_id, eid, cid) for i in layout.plan.scenarios for eid, cid in _checkpoint_events(layout.dataset_scenarios[i.scenario_id])}
    exp_events = {(i.scenario_id, eid) for i in layout.plan.scenarios for eid in i.event_ids}
    by_state = lambda s: {sid for sid, a in layout.aggregates.items() if a.state == s}  # noqa: E731
    complete, blocked, failed = by_state("complete"), by_state("blocked"), by_state("failed")
    unmarked = {sid for sid, a in layout.aggregates.items() if a.state not in {"complete", "blocked", "failed"}}
    return {"expected_scenarios": len(layout.plan.scenarios), "observed_scenarios": len(complete), "blocked_scenarios": sorted(blocked), "failed_scenarios": sorted(failed), "unmarked_scenarios": sorted(unmarked), "missing_scenarios": sorted(set(layout.aggregates) - complete - blocked - failed), "expected_events": len(exp_events), "observed_events": len(obs_events), "missing_events": sorted("/".join(i) for i in exp_events - obs_events), "expected_checkpoints": len(exp_cps), "observed_checkpoints": len(obs_cps), "missing_checkpoints": sorted("/".join(i) for i in exp_cps - obs_cps), "expected_metrics": len(exp_metrics), "observed_metrics": len(obs_metrics), "succeeded_metrics": status_counts["succeeded"], "failed_metrics": status_counts["failed"], "not_applicable_metrics": status_counts["not_applicable"], "applicable_metrics": status_counts["applicable"], "missing_metrics": sorted("/".join(i) for i in exp_metrics - obs_metrics), "unexecuted_metrics": len(exp_metrics - obs_metrics)}

def _coverage_issues(layout: RunLayout, coverage: dict[str, Any]) -> None:
    for cond, msg in (
        (coverage["observed_scenarios"] != coverage["expected_scenarios"], "coverage:场景覆盖不完整"),
        (coverage["observed_events"] != coverage["expected_events"], "coverage:事件覆盖不完整"),
        (coverage["observed_checkpoints"] != coverage["expected_checkpoints"], "coverage:检查点覆盖不完整"),
        (coverage["observed_metrics"] != coverage["expected_metrics"], "coverage:指标覆盖不完整"),
        (bool(coverage["failed_metrics"]), "coverage:存在失败生成指标"),
        (bool(coverage["applicable_metrics"]), "coverage:存在尚无结果的适用指标"),
        (bool(coverage["missing_metrics"]), "coverage:存在未执行生成指标"),
        (bool(coverage["blocked_scenarios"]), "coverage:存在 blocked 场景"),
        (bool(coverage["failed_scenarios"]), "coverage:存在 failed 场景"),
        (bool(coverage["unmarked_scenarios"]), "coverage:存在状态不明的场景"),
    ):
        if cond:
            _add(layout.issues, msg)
    recorded = layout.run.get("coverage")
    if not isinstance(recorded, dict):
        _add(layout.issues, "coverage:run.json 缺少覆盖统计")
        return
    check_equal(recorded, coverage, _COVERAGE_KEYS, lambda k: f"coverage:run.json 覆盖统计不一致 {k}", layout.issues)

def _assertion_summary(layout: RunLayout) -> dict[str, Any]:
    return {
        "expected": sum(len(layout.dataset_scenarios[i.scenario_id]["assertions"]) for i in layout.plan.scenarios),
        "observed": sum(a.assertions_observed for a in layout.aggregates.values()),
        "failed": sum(a.assertions_failed for a in layout.aggregates.values()),
        "missing": [f"{a.scenario_id}/{item}" for a in layout.aggregates.values() for item in a.assertions_missing],
    }

def _retrieval_summary(layout: RunLayout, records: Sequence[SearchStageRecord]) -> dict[str, Any]:
    identity = layout.run.get("identity", {}).get("retrieval", {})
    ret = identity if isinstance(identity, dict) else {}
    return {"searches": len(records), "scenarios_with_search": len({a.scenario_id for a in layout.aggregates.values() if a.artifact and a.artifact.retrieval}), "experiment": ret.get("experiment"), "rerank": ret.get("rerank"), "rerank_conflict": ret.get("rerank_conflict"), "candidate_pool_limit": CANDIDATE_POOL_LIMIT, "final_input_limit": SEARCH_LIMIT, "character_budget": SEARCH_BUDGET, "index": parse_json_dict(ret.get("index")) or None, "index_conflict": ret.get("index_conflict"), "missing": ret.get("missing", []), "metrics": {"recall@20": "candidate_pool", "hit@5": "final_model_input", "mrr@5": "final_model_input", "ndcg@5": "final_model_input", "precision@5": "final_model_input", "false_return": "final_model_input"}}

def _scope(layout: RunLayout, requested: str) -> tuple[str, bool]:
    formal = layout.plan == layout.full_plan
    if requested == "formal":
        if not formal:
            _add(layout.issues, "scope:定向验证范围不能作为正式发布")
        return "formal", formal
    if requested == "validation":
        _add(layout.issues, "scope:定向验证范围仅用于诊断")
        return "validation", False
    return ("formal" if formal else "validation"), formal

def _scenario_rows(layout: RunLayout) -> dict[str, Any]:
    rows = {}
    for sid, agg in layout.aggregates.items():
        metrics: dict[str, Any] = {}
        for cid, exp_metrics in agg.expected_metrics.items():
            for m in exp_metrics:
                cell = agg.cells.get((cid, m))
                metrics.setdefault(m, []).append({
                    "checkpoint_id": cid, "status": "missing" if cell is None else cell.status,
                    "score": None if cell is None else cell.score, "reason": None if cell is None else cell.reason,
                    "error": None if cell is None else cell.error,
                })
        rows[sid] = {
            "state": agg.state, "expected_events": len(agg.expected_events), "observed_events": len(agg.observed_events),
            "expected_checkpoints": len(agg.expected_checkpoints), "observed_checkpoints": len(agg.observed_checkpoints),
            "assertions": {"expected": agg.assertions_expected, "observed": agg.assertions_observed, "failed": agg.assertions_failed},
            "metrics": metrics, "issues": list(agg.issues),
        }
    return rows

def build_summary(run_dir: Path, *, version_dir: Path | None = None, scope: str = "auto") -> dict[str, Any]:
    layout = load_run(run_dir, version_dir)
    scope_name, formal = _scope(layout, scope)
    evidence = layout.run.get("_all_evidence", [])
    attempt_models = layout.run.get("_attempt_models", set())
    retrieval_records = layout.run.get("_retrieval_records", [])
    generation, coverage = _aggregate(layout), _coverage(layout)
    _coverage_issues(layout, coverage)
    assertions = _assertion_summary(layout)
    if assertions["failed"]:
        _add(layout.issues, "assertion:存在失败的确定性断言")
    if assertions["missing"]:
        _add(layout.issues, "assertion:存在未执行的确定性断言")
    for metric, row in generation["metrics"].items():
        for key, label in (("failed_checkpoints", "失败"), ("applicable_checkpoints", "尚无结果的适用"), ("missing_checkpoints", "未执行")):
            if row[key]:
                _add(layout.issues, f"generation:{metric} 存在{label}检查点")
    if not formal:
        _add(layout.issues, "release:定向验证范围不能作为有效发布")
    for agg in layout.aggregates.values():
        for issue in agg.issues:
            _add(layout.issues, issue)
    blocking = sorted(set(layout.issues))
    return {"schema": SUMMARY_SCHEMA, "run_id": layout.plan.run_id, "scope": scope_name, "formal_scope": formal, "generated_at": datetime.now(UTC).isoformat(), "run": {k: layout.run.get(k) for k in ("purpose", "started_at", "finished_at", "dataset", "identity")} | {k: layout.run.get(k, []) for k in ("blocked", "failed", "incomplete", "context_gaps")}, "coverage": coverage, "generation": generation, "assertions": assertions, "retrieval": _retrieval_summary(layout, retrieval_records), "scenarios": _scenario_rows(layout), "evidence": {"judge_records": len(evidence), "attempt_models": sorted(attempt_models)}, "warnings": sorted(set(layout.warnings)), "release": {"effective": formal and not blocking, "blocking_issues": blocking}}

def report_lines(summary: dict[str, Any]) -> list[str]:
    cov, rel, run, ret, asrt = summary["coverage"], summary["release"], summary["run"], summary["retrieval"], summary["assertions"]
    lines = [
        f"# 评测运行汇总 `{summary['run_id']}`", "",
        f"- 范围：{'正式全量' if summary['formal_scope'] else '定向验证（仅诊断）'}。",
        f"- 有效发布：{'是' if rel['effective'] else '否'}。",
        f"- 运行身份：`{run.get('identity', {}).get('code', {}).get('commit', '缺失')}`。",
        f"- 数据版本：`{run.get('dataset', {}).get('version', '缺失')}`。",
        f"- 起止时间：`{run.get('started_at') or '缺失'}` 至 `{run.get('finished_at') or '缺失'}`。",
        "", "## 覆盖", "",
        *md_table(["项目", "预期", "已完成", "缺失"], [
            ["场景", cov["expected_scenarios"], cov["observed_scenarios"], len(cov["missing_scenarios"])],
            ["事件", cov["expected_events"], cov["observed_events"], len(cov["missing_events"])],
            ["检查点", cov["expected_checkpoints"], cov["observed_checkpoints"], len(cov["missing_checkpoints"])],
            ["生成指标", cov["expected_metrics"], cov["observed_metrics"], cov["unexecuted_metrics"]],
        ]), "",
        f"- 指标状态：succeeded {cov['succeeded_metrics']}；failed {cov['failed_metrics']}；not_applicable {cov['not_applicable_metrics']}；applicable {cov['applicable_metrics']}。",
        f"- blocked 场景：{len(cov['blocked_scenarios'])}；failed 场景：{len(cov['failed_scenarios'])}。",
        "", "## 生成指标", "",
        *md_table(
            ["指标", "预期检查点", "succeeded", "failed", "N/A", "applicable", "未执行", "可用场景", "完整场景", "含部分成功均值", "仅完整成功均值"],
            [[m, r["expected_checkpoints"], r["succeeded_checkpoints"], r["failed_checkpoints"], r["not_applicable_checkpoints"],
              r["applicable_checkpoints"], r["missing_checkpoints"], r["available_scenarios"], r["complete_scenarios"],
              _format(r["mean_including_partial"]), _format(r["mean_complete_only"])] for m, r in summary["generation"]["metrics"].items()],
        ), "",
        "## 确定性断言", "",
        f"- 预期 {asrt['expected']}；已执行 {asrt['observed']}；失败 {asrt['failed']}；未执行 {len(asrt['missing'])}。",
        "", "## 检索证据", "",
        f"- 真实搜索调用 {ret['searches']} 次，涉及 {ret['scenarios_with_search']} 个场景。",
        f"- 候选池上限 {ret['candidate_pool_limit']}；最终模型输入上限 {ret['final_input_limit']}；字符预算 {ret['character_budget']}。",
        "- 五项阶段指标：Recall@20 取候选池；Hit@5、MRR@5、nDCG@5、Precision@5 取最终模型输入；无答案误返回按最终模型输入统计。",
        f"- 物理索引：`{ret['index'].get('collection')}`；清单摘要 `{ret['index'].get('manifest_sha256')}`。" if ret.get("index") else "- 物理索引：缺失。",
        "", "## 场景明细", "",
        *md_table(["场景", "状态", "事件", "检查点", "断言失败"], [
            [sid, r["state"], f"{r['observed_events']}/{r['expected_events']}",
             f"{r['observed_checkpoints']}/{r['expected_checkpoints']}", r["assertions"]["failed"]]
            for sid, r in summary["scenarios"].items()
        ]),
    ]
    return append_release_sections(lines, rel, summary["warnings"])

def write_summary(run_dir: Path, summary: dict[str, Any], *, output: Path | None = None) -> dict[str, str]:
    return write_summary_bundle(Path(output) if output is not None else Path(run_dir), summary, report_lines(summary),
                                summary_name=SUMMARY_NAME, report_name=REPORT_NAME)

def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    def _configure(cmd: argparse.ArgumentParser, _name: str) -> None:
        cmd.add_argument("--source", type=Path, required=True, help="运行目录")
        cmd.add_argument("--dataset", type=Path, default=None, help="数据版本目录")
        cmd.add_argument("--scope", choices=("auto", "formal", "validation"), default="auto")
        cmd.add_argument("--output", type=Path, default=None)

    return parse_summary_args(argv, "评测运行汇总、诊断报告与有效发布门禁", ("report", "check"), _configure)

def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    summary = build_summary(args.source, version_dir=args.dataset, scope=args.scope)
    extra = write_summary(args.source, summary, output=args.output) if args.command == "report" else {}
    print(release_payload(summary, **extra))
    return 0 if summary["release"]["effective"] else 1

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SummaryError as error:
        raise SystemExit(str(error)) from None
