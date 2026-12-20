import argparse
import asyncio
import json
import math
import os
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from dotenv import load_dotenv

from app.application.business.retrieval_embedding import EmbeddingClient
from app.application.business.retrieval_index import MilvusConnection, RetrievalCorpus
from app.application.business.retrieval_search import HybridRetriever
from app.model_config import load_model_config
from evaluation.contracts import GENERATION_METRICS, DatasetIdentity
from evaluation.dataset import (
    BACKEND,
    DatasetError,
    EvaluationDataset,
    load_for_evaluation,
    retrieval_corpus_identity,
    scenario_baseline,
)
from evaluation.generation_scoring import JudgeConfig
from evaluation.scenario_evidence import canonical_json, sha256_text
from evaluation.scenarios import (
    DEFAULT_JUDGE_TIMEOUT,
    DEFAULT_VERSION_DIR,
    EXTERNAL_SCORING_FILENAME,
    RAGAS_PROTOCOL_VERSION,
    ExecutionIdentityError,
    ExternalScenarioScoring,
    ScenarioArtifact,
    ScenarioBlocked,
    ScenarioExecution,
    code_identity,
    execute_scenario,
    frozen_scenario_sha256,
    generation_identity,
    load_execution,
    load_external_scoring,
    require_current_scenario_dataset,
    scenario_plan,
    score_execution,
    score_execution_external,
    select_scenarios,
    write_external_scoring_result,
    write_scoring_result,
)

FEEDBACK_VERSION = 2
LEGACY_FEEDBACK_VERSION = 1
EXTERNAL_FEEDBACK_VERSION = 3
FEEDBACK_VERSION_FIELD = "feedback_version"
ASSERTION_FEEDBACK_FIELDS = ("assertions_passed", "assertions_failed", "assertions_binding_errors", "assertions_runner_errors")
DATASET_METADATA_EXTRA = frozenset({"runtime"})
EXAMPLE_METADATA_EXTRA = frozenset({"dataset_split"})
MAX_CONCURRENCY = 6
NUM_REPETITIONS = 1
REMOTE_SCORE_TOLERANCE = 5e-5
REMOTE_VERIFY_TIMEOUT_SECONDS = 30.0
REMOTE_VERIFY_INTERVAL_SECONDS = 1.5
EXECUTION_NAME = "execution.json"
SCORING_NAME = "scoring.json"
SCORING_STATE_NAME = "scoring-state.json"
EVALUATION_NAME = "evaluation.json"
EXTERNAL_SCORING_NAME = EXTERNAL_SCORING_FILENAME
EXTERNAL_SCORING_STATE_NAME = "external-scoring-state.json"
EXTERNAL_EVALUATION_NAME = "external-evaluation.json"
EXTERNAL_RUN_STATUS = "awaiting_external_scoring"
EXTERNAL_FEEDBACK_FIELDS = ("execution_completed", "assertion_passed", "assertions_passed", "assertions_failed", "assertions_binding_errors", "assertions_runner_errors", "generation_scoring_completed")
SDK_RUN_NAME = "sdk-run.json"
REQUIRED_SCENARIOS = ("s-confirmation-cancellation-state-05", "s-confirmation-cancellation-state-07", "s-confirmation-cancellation-state-08")
EXPERIMENT_METADATA_KEYS = ("local_run_id", "purpose", "feedback_version", "scoring_mode", "protocol_version", "dataset", "code_identity", "sdk_module_sha256", "generation", "judge", "index", "max_concurrency", "num_repetitions", "sample_scope")

class ScenarioSDKError(RuntimeError):
    pass

class ScoringBlocked(ScenarioSDKError):
    pass

@dataclass(frozen=True)
class ScenarioAdapter:
    label: str
    schema: str
    dataset_marker: str
    dataset_prefix: str
    judge_ownership: str
    default_scoring_mode: str
    scoring_mode_help: str
    uses_dataset_id: bool
    output_attr: str
    output_mismatch_label: str
    ref_mismatch_label: str
    require_credentials: Callable[[], None]
    make_client: Callable[[], Any]
    resolve_dataset: Callable[[Any, Any, str, dict], tuple[Any, str]]
    fetch_examples: Callable[[Any, str], dict[str, Any]]
    example_input: Callable[[Any], Any]
    upload_examples: Callable[[Any, str, str, list[dict]], None]
    scoring_protocol: Callable[[str], str]
    external_protocol_version: str
    format_feedback: Callable[[dict[str, float]], Any]
    verify_experiment_metadata: Callable[..., None]
    fetch_remote_runs: Callable[..., tuple[list[Any], dict[str, list[Any]], Callable[[Any], tuple[dict[str, float], int, int]], list[str] | None]]
    item_id: Callable[[Any], str]
    item_error: Callable[[Any], str | None]
    item_times: Callable[[Any], tuple[str | None, str | None]]
    item_output: Callable[[Any], Any]
    has_trace_id: bool
    has_unmapped_scores: bool
    check_non_numeric: bool
    check_evaluator_metadata: bool
    strict_ragas_feedback_fields: bool
    run_remote_experiment: Callable[..., Any]

def now() -> str:
    return datetime.now(UTC).isoformat()

def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ScenarioSDKError(message)

def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)

def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))

def _verify_metadata(actual: Any, expected: dict, allowed_extra: frozenset[str], label: str) -> None:
    _require(isinstance(actual, dict), f"远端 {label} 必须为对象")
    _require(not (unknown := set(actual) - set(expected) - allowed_extra), f"远端 {label} 包含未知字段: {sorted(unknown)[:3]}")
    _require(set(expected) <= set(actual), f"远端 {label} 缺少字段")
    for key, value in expected.items():
        _require(actual[key] == value, f"远端 {label} 字段不符: {key}")

def dataset_name(prefix: str, dataset: EvaluationDataset) -> str:
    return f"{prefix}-{dataset.version}-{dataset.content_sha256[:12]}"

def feedback_version(document: Mapping) -> int:
    value = document.get(FEEDBACK_VERSION_FIELD)
    if value is None:
        return LEGACY_FEEDBACK_VERSION
    _require(not isinstance(value, bool) and value in (LEGACY_FEEDBACK_VERSION, FEEDBACK_VERSION, EXTERNAL_FEEDBACK_VERSION), f"feedback 协议版本不受支持: {value!r}")
    return value

def run_scoring_mode(document: Mapping) -> str:
    value = document.get("scoring_mode")
    if value is None:
        return "external" if feedback_version(document) == EXTERNAL_FEEDBACK_VERSION else "ragas"
    _require(value in ("ragas", "external"), f"scoring_mode 不受支持: {value!r}")
    if feedback_version(document) == EXTERNAL_FEEDBACK_VERSION:
        _require(value == "external", "外部反馈版本必须绑定 external 模式")
    else:
        _require(value == "ragas", "Ragas 反馈版本不得绑定 external 模式")
    return value

def feedback_fields(version: int) -> tuple[str, ...]:
    if version == LEGACY_FEEDBACK_VERSION:
        return (*GENERATION_METRICS, "scenario_status")
    if version == FEEDBACK_VERSION:
        return (*GENERATION_METRICS, "scenario_status", *ASSERTION_FEEDBACK_FIELDS)
    _require(version == EXTERNAL_FEEDBACK_VERSION, f"feedback 协议版本不受支持: {version!r}")
    return EXTERNAL_FEEDBACK_FIELDS

def feedback_required_fields(version: int) -> tuple[str, ...]:
    feedback_fields(version)
    return ("scenario_status",) if version == LEGACY_FEEDBACK_VERSION else (EXTERNAL_FEEDBACK_FIELDS if version == EXTERNAL_FEEDBACK_VERSION else ("scenario_status", *ASSERTION_FEEDBACK_FIELDS))

def feedback_field_set_matches(version: int, fields: Iterable[str]) -> bool:
    return set(feedback_required_fields(version)) <= set(fields) <= set(feedback_fields(version))

def assertion_statistics(artifact: ScenarioArtifact | ExternalScenarioScoring) -> dict[str, int]:
    outcomes = [o for cp in artifact.assertions for o in cp.outcomes]
    return {"passed": sum(1 for o in outcomes if o.passed), "failed": sum(1 for o in outcomes if not o.passed), "binding_errors": sum(1 for cp in artifact.assertions if cp.binding_error is not None), "runner_errors": sum(1 for cp in artifact.assertions if cp.runner_error is not None)}

def dataset_binding(dataset: EvaluationDataset) -> dict:
    identity = dataset.identity()
    return {k: identity[k] for k in ("version", "manifest_sha256", "content_sha256", "corpus_sha256")}

def dataset_identity(dataset: EvaluationDataset) -> DatasetIdentity:
    return DatasetIdentity(**dataset_binding(dataset))

def stable_example_id(name: str, scenario_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, name + ":" + scenario_id))

def _scenario_by_id(dataset: EvaluationDataset) -> dict[str, dict]:
    return {s["scenario_id"]: s for s in dataset.scenarios}

def _checkpoint_rows(scenario: dict) -> dict[str, list[str]]:
    return scenario_plan(scenario).generation_metrics

def rows_by_scenario(rows: list[dict]) -> dict[str, dict]:
    return {row["inputs"]["scenario_id"]: row for row in rows}

def score_relative_path(value: str) -> PurePosixPath:
    return PurePosixPath(value)

def expected_execution_path(example_id: str, scenario_id: str) -> PurePosixPath:
    return PurePosixPath("scenarios") / example_id / scenario_id / EXECUTION_NAME

def _safe_relative(value: Any, label: str) -> PurePosixPath:
    _require(isinstance(value, str) and bool(value), f"{label} 缺少相对引用")
    path = PurePosixPath(value)
    _require(not path.is_absolute() and ".." not in path.parts, f"{label} 不得使用绝对路径或越出受控根目录")
    return path

def example_rows(prefix: str, dataset: EvaluationDataset) -> list[dict]:
    name, binding, identity = dataset_name(prefix, dataset), dataset_binding(dataset), dataset.identity()
    rows = []
    for scenario in dataset.scenarios:
        sid, ssha, plan = scenario["scenario_id"], frozen_scenario_sha256(scenario), scenario_plan(scenario)
        gen_metrics = {cid: list(ms) for cid, ms in plan.generation_metrics.items()}
        inputs = {"scenario_id": sid, "scenario_sha256": ssha, "dataset": binding}
        outputs = {"scenario_id": sid, "scenario_sha256": ssha, "dataset": binding, "event_ids": list(plan.event_ids), "checkpoint_ids": list(plan.checkpoint_ids), "generation_metrics": gen_metrics, "reference": [dict(r) for r in scenario["reference"]], "rubric": [dict(r) for r in scenario["rubric"]], "assertions": [dict(r) for r in scenario["assertions"]], "metric_applicability": [dict(r) for r in scenario["metric_applicability"]]}
        applicable = sum(1 for r in scenario["metric_applicability"] if r["metric"] in GENERATION_METRICS and r["applicable"])
        metadata = {"scenario_id": sid, "scenario_sha256": ssha, "category": scenario["tags"][0], "tags": list(scenario["tags"]), "family": scenario["family"], "event_ids": list(plan.event_ids), "checkpoint_ids": list(plan.checkpoint_ids), "event_count": len(plan.event_ids), "checkpoint_count": len(plan.checkpoint_ids), "generation_metrics": gen_metrics, "applicable_metric_count": applicable, "dataset_version": identity["version"], "manifest_sha256": identity["manifest_sha256"], "dataset_content_sha256": identity["content_sha256"], "corpus_sha256": identity["corpus_sha256"], "release_status": dataset.manifest["release"]["status"], "release_sha256": dataset.manifest["release"]["content_sha256"]}
        csha = sha256_text(canonical_json({"inputs": inputs, "outputs": outputs, "metadata": metadata}))
        rows.append({"id": stable_example_id(name, sid), "inputs": inputs, "outputs": outputs, "metadata": {**metadata, "content_sha256": csha}})
    return rows

def dataset_marker(marker: str, dataset: EvaluationDataset) -> dict:
    identity = dataset.identity()
    return {"marker": marker, "version": identity["version"], "manifest_sha256": identity["manifest_sha256"], "content_sha256": identity["content_sha256"], "corpus_sha256": identity["corpus_sha256"], "release": {"status": dataset.manifest["release"]["status"], "content_sha256": dataset.manifest["release"]["content_sha256"]}, "example_count": len(dataset.scenarios)}

def receipt_path(mod: Any, name: str) -> Path:
    return mod.DATASET_ROOT / f"{name}.json"

def verify_example(adapter: ScenarioAdapter, row: dict, example: Any) -> None:
    _require(str(example.id) == row["id"], f"远端样例 ID 不符: {row['id']}")
    _require(adapter.example_input(example) == row["inputs"], f"远端样例 inputs 不符: {row['id']}")
    _require(getattr(example, adapter.output_attr) == row["outputs"], f"远端样例 {adapter.output_mismatch_label} 不符: {row['id']}")
    _verify_metadata(example.metadata, row["metadata"], EXAMPLE_METADATA_EXTRA, f"样例 metadata: {row['id']}")

def sync_dataset(mod: Any, adapter: ScenarioAdapter, client: Any, dataset: EvaluationDataset) -> dict:
    name = dataset_name(adapter.dataset_prefix, dataset)
    rows = example_rows(adapter.dataset_prefix, dataset)
    expected = {row["id"]: row for row in rows}
    marker = dataset_marker(adapter.dataset_marker, dataset)
    remote, status = adapter.resolve_dataset(mod, client, name, marker)
    dataset_id = str(remote.id)
    remote_key = dataset_id if adapter.uses_dataset_id else name
    existing = adapter.fetch_examples(client, remote_key)
    unexpected = sorted(set(existing) - set(expected))
    _require(not unexpected, f"远端数据集包含未知样例: {unexpected[:3]}")
    for eid, ex in existing.items():
        verify_example(adapter, expected[eid], ex)
    missing = [row for row in rows if row["id"] not in existing]
    adapter.upload_examples(client, name, dataset_id, missing)
    remote_examples = adapter.fetch_examples(client, remote_key)
    _require(set(remote_examples) == set(expected), "远端样例集合与批准场景集不一致")
    for eid, ex in remote_examples.items():
        verify_example(adapter, expected[eid], ex)
    receipt = {"schema": adapter.schema, "dataset_name": name, "dataset_id": dataset_id, "dataset_status": status, "dataset": dataset.identity(), "marker": marker, "example_ids": {row["inputs"]["scenario_id"]: row["id"] for row in rows}, "rows_sha256": sha256_text(canonical_json(rows)), "synced_at": now()}
    _write_json(receipt_path(mod, name), receipt)
    return receipt

def selection_records(dataset: EvaluationDataset) -> list[dict]:
    scenarios = sorted(dataset.scenarios, key=lambda item: item["scenario_id"])
    chosen: dict[str, str] = {}
    fixed = {s["scenario_id"]: s for s in scenarios}
    for sid in REQUIRED_SCENARIOS:
        _require(sid in fixed, f"缺少固定验收场景: {sid}")
        chosen.setdefault(fixed[sid]["scenario_id"], "固定验收场景")

    def simple_qa(s: dict) -> bool:
        if [e["type"] for e in s["events"]] != ["message"] or s["events"][0]["attachments"] or s["input"]["attachments"]:
            return False
        if {r["kind"] for r in s["assertions"]} & {"save_authorization", "snapshot_integrity", "saved_state", "state_transition"}:
            return False
        return all(r.get("evidence_kind") not in {"tool_result", "ranking", "snapshot"} for r in s["assertions"] if r["kind"] == "evidence_present")

    def retrieval(s: dict) -> bool:
        kinds = {r.get("evidence_kind") for r in s["assertions"] if r["kind"] == "evidence_present"}
        return (
            bool(kinds & {"tool_result", "ranking"})
            and {e["type"] for e in s["events"]} == {"message"}
            and not any(r["kind"] in {"save_authorization", "snapshot_integrity", "state_transition"} for r in s["assertions"])
        )

    def confirmation(s: dict) -> bool:
        return any(e["type"] == "confirm" for e in s["events"]) and any(
            r.get("expected_saved") is True for r in s["assertions"] if r["kind"] == "save_authorization"
        )

    for pred, rule in (
        (simple_qa, "稳定 ID 顺序首条单轮无工具简单问答"),
        (retrieval, "稳定 ID 顺序首条需要生产检索且无保存事件的场景"),
        (confirmation, "稳定 ID 顺序首条包含真实确认保存事件的场景"),
    ):
        matches = [s for s in scenarios if pred(s)]
        _require(bool(matches), f"缺少职责场景: {rule}")
        chosen.setdefault(matches[0]["scenario_id"], rule)

    records = []
    for s in scenarios:
        sid = s["scenario_id"]
        if sid not in chosen:
            continue
        plan = scenario_plan(s)
        records.append({
            "scenario_id": sid, "rule": chosen[sid],
            "event_count": len(plan.event_ids), "checkpoint_count": len(plan.checkpoint_ids),
            "generation_metrics": {cid: list(ms) for cid, ms in plan.generation_metrics.items()},
            "applicable_metric_count": sum(1 for r in s["metric_applicability"] if r["metric"] in GENERATION_METRICS and r["applicable"]),
        })
    _require(len(records) == 6, "定向验收必须选择 6 个场景")
    return records

def select_validation_scenarios(dataset: EvaluationDataset, scenario_ids: list[str] | None = None) -> tuple[list[dict], list[dict]]:
    records = selection_records(dataset)
    chosen = [r["scenario_id"] for r in records]
    if scenario_ids is not None:
        _require(set(scenario_ids) == set(chosen), "定向验收场景必须与固定选择一致")
    scenarios = select_scenarios(dataset, chosen)
    _require(len(scenarios) == 6, "定向验收必须选择 6 个场景")
    return scenarios, records

def select_formal_scenarios(dataset: EvaluationDataset) -> list[dict]:
    scenarios = select_scenarios(dataset, None)
    expected = scenario_baseline(dataset.version)[0]
    _require(len(scenarios) == expected, f"正式运行必须覆盖 {expected} 个批准场景")
    return scenarios

def judge_config() -> JudgeConfig:
    return JudgeConfig.from_model_config(load_model_config())

async def preflight_index(dataset: EvaluationDataset) -> dict:
    corpus = RetrievalCorpus.load()
    _require(dataset.corpus_sha256 == retrieval_corpus_identity(corpus), "评测语料快照与真实目录不一致")
    async with MilvusConnection.from_env() as db, EmbeddingClient.from_env() as embedding:
        retriever = await HybridRetriever.open(db, corpus, embedding)
        collection, manifest_json = retriever.validation_identity()
    manifest = json.loads(manifest_json)
    return {"collection": collection, "manifest_sha256": sha256_text(manifest_json), "build_id": manifest.get("build_id"), "publisher": manifest.get("publisher")}

def resolve_inputs(inputs: Any, dataset: EvaluationDataset, rows: dict[str, dict]) -> tuple[dict, dict]:
    _require(isinstance(inputs, Mapping), "target inputs 必须为对象")
    _require(set(inputs) == {"scenario_id", "scenario_sha256", "dataset"}, "target inputs 包含未声明字段")
    sid = inputs.get("scenario_id")
    _require(isinstance(sid, str) and bool(sid), "target inputs 缺少 scenario_id")
    _require(sid in rows, f"target inputs 引用未知场景: {sid}")
    row = rows[sid]
    _require(dataset_binding(dataset) == inputs.get("dataset"), f"target inputs 数据身份不符: {sid}")
    scenario = next(item for item in dataset.scenarios if item["scenario_id"] == sid)
    _require(frozen_scenario_sha256(scenario) == inputs.get("scenario_sha256"), f"场景摘要与本地批准内容不一致: {sid}")
    _require(dict(inputs) == row["inputs"], f"target inputs 与批准样例不一致: {sid}")
    return scenario, row

@dataclass
class ScenarioConcurrencyRecorder:
    in_flight: int = 0
    max_in_flight: int = 0
    calls: int = 0
    intervals: list[dict] = field(default_factory=list)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def start(self, example_id: str, scenario_id: str) -> int:
        async with self._lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.calls += 1
        return time.monotonic_ns()

    async def finish(self, example_id: str, scenario_id: str, started: int, status: str) -> None:
        finished = time.monotonic_ns()
        async with self._lock:
            self.in_flight -= 1
            self.intervals.append({"example_id": example_id, "scenario_id": scenario_id, "start_ns": started, "end_ns": finished, "status": status})

    def overlap_pairs(self) -> int:
        ordered = sorted(self.intervals, key=lambda item: item["start_ns"])
        return sum(
            1
            for i, row in enumerate(ordered)
            for other in ordered[i + 1 :]
            if other["start_ns"] < row["end_ns"] and other["end_ns"] > row["start_ns"]
        )

    def report(self) -> dict:
        return {"calls": self.calls, "max_in_flight": self.max_in_flight, "overlap_pairs": self.overlap_pairs(), "intervals": list(self.intervals)}

def execution_summary(execution: ScenarioExecution, *, run_id: str, example_id: str, scenario_id: str, dataset: EvaluationDataset) -> dict:
    relative = expected_execution_path(example_id, scenario_id)
    return {
        "run_id": run_id, "example_id": example_id, "scenario_id": scenario_id,
        "scenario_sha256": execution.scenario_sha256, "execution_sha256": execution.execution_sha256,
        "status": execution.status, "dataset": dataset_binding(dataset),
        "evidence": {"execution": str(relative), "scenario_root": str(relative.parent)},
    }

async def run_target_inputs(target: Any, inputs: Any) -> dict:
    scenario, row = resolve_inputs(inputs, target.dataset, target.rows)
    sid, eid = scenario["scenario_id"], row["id"]
    started = await target.recorder.start(eid, sid)
    status = "failed"
    try:
        try:
            execution = await execute_scenario(target.dataset, scenario, run_id=target.run_id, root=target.run_dir / "scenarios" / eid, enable_model=True, model=target.model)
        except ScenarioBlocked as error:
            execution = error.execution
            _require(execution is not None, f"场景阻断缺少执行结果: {sid}")
            status = execution.status
            return execution_summary(execution, run_id=target.run_id, example_id=eid, scenario_id=sid, dataset=target.dataset)
        status = execution.status
        return execution_summary(execution, run_id=target.run_id, example_id=eid, scenario_id=sid, dataset=target.dataset)
    except ScenarioSDKError:
        raise
    except Exception as error:
        status = "failed"
        raise ScenarioSDKError(f"{type(error).__name__}: 场景执行失败（{sid}），证据保留在本地运行目录") from error
    finally:
        await target.recorder.finish(eid, sid, started, status)

def scenario_feedback(execution: ScenarioExecution, artifact: ScenarioArtifact, *, version: int = FEEDBACK_VERSION) -> dict[str, float]:
    if version == EXTERNAL_FEEDBACK_VERSION:
        raise ScenarioSDKError("外部协议必须使用 external_scenario_feedback")
    feedback_fields(version)
    feedback: dict[str, float] = {}
    for metric in GENERATION_METRICS:
        scores = [
            float(o.score)
            for cp in artifact.generation
            if cp.result is not None
            for o in cp.result.outcomes
            if o.metric == metric and o.status == "succeeded"
        ]
        if scores:
            feedback[metric] = sum(scores) / len(scores)
    complete = execution.status == "completed" and artifact.blocked is None and artifact.runner_error is None
    feedback["scenario_status"] = 1.0 if complete else 0.0
    if version == FEEDBACK_VERSION:
        for key, value in assertion_statistics(artifact).items():
            feedback[f"assertions_{key}"] = float(value)
    return feedback

def external_scenario_feedback(record: ExternalScenarioScoring) -> dict[str, float]:
    stats = assertion_statistics(record)
    return {"execution_completed": 1.0 if record.execution_status == "completed" else 0.0, "assertion_passed": 1.0 if record.assertion_status == "passed" else 0.0, "assertions_passed": float(stats["passed"]), "assertions_failed": float(stats["failed"]), "assertions_binding_errors": float(stats["binding_errors"]), "assertions_runner_errors": float(stats["runner_errors"]), "generation_scoring_completed": 0.0}

def external_incomplete_items(record: ExternalScenarioScoring) -> list[str]:
    return list(record.incomplete)

def incomplete_items(artifact: ScenarioArtifact, *, version: int = FEEDBACK_VERSION) -> list[str]:
    if version == EXTERNAL_FEEDBACK_VERSION:
        raise ScenarioSDKError("外部协议必须使用 external_incomplete_items")
    feedback_fields(version)
    items: list[str] = []
    for cp in artifact.assertions:
        if cp.binding_error is not None:
            items.append(f"{cp.checkpoint_id}:binding_error")
        if cp.runner_error is not None:
            items.append(f"{cp.checkpoint_id}:runner_error")
        if version == FEEDBACK_VERSION:
            items.extend(
                f"{cp.event_id}/{cp.checkpoint_id}:assertion_failed:{o.kind}:{idx}"
                for idx, o in enumerate(cp.outcomes) if not o.passed
            )
    for cp in artifact.generation:
        if cp.runner_error is not None:
            items.append(f"{cp.checkpoint_id}:scoring_error")
        if cp.result is not None:
            items.extend(
                f"{cp.checkpoint_id}/{o.metric}:{o.status}"
                for o in cp.result.outcomes if o.status in ("failed", "applicable")
            )
    actual = {(cp.checkpoint_id, o.metric) for cp in artifact.generation if cp.result is not None for o in cp.result.outcomes}
    for cid, metrics in artifact.generation_metrics.items():
        items.extend(f"{cid}/{m}:missing" for m in metrics if (cid, m) not in actual)
    return items

def checkpoint_records(artifact: ScenarioArtifact) -> dict:
    records: dict[str, dict] = {}
    for cp in artifact.generation:
        entry = records.setdefault(cp.checkpoint_id, {"event_id": cp.event_id, "metrics": {}})
        if cp.result is not None:
            for o in cp.result.outcomes:
                entry["metrics"][o.metric] = {"status": o.status, "score": o.score, "error": o.error, "reason": o.reason}
        entry["attempts"] = [item.model_dump(mode="json") for item in cp.attempts]
        entry["incomplete_metrics"] = list(cp.incomplete_metrics)
        entry["runner_error"] = cp.runner_error
    return records

def verify_existing_scoring(execution: ScenarioExecution, path: Path) -> ScenarioArtifact:
    _require(path.is_file(), "评分产物缺失")
    try:
        artifact = ScenarioArtifact.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception as error:
        raise ScoringBlocked(f"已有评分产物无法解析: {type(error).__name__}") from error
    _require(
        artifact.run_id == execution.run_id
        and artifact.scenario_id == execution.scenario_id
        and artifact.session_ids == execution.session_ids
        and [e.event_id for e in artifact.events] == [e.event_id for e in execution.events],
        "已有评分产物身份与执行结果不一致",
    )
    return artifact

def verify_existing_external_scoring(execution: ScenarioExecution, path: Path) -> ExternalScenarioScoring:
    _require(path.is_file(), "外部评分产物缺失")
    try:
        record = load_external_scoring(path, expected_execution_sha256=execution.execution_sha256)
    except Exception as error:
        raise ScoringBlocked(f"已有外部评分产物无法解析: {type(error).__name__}") from error
    _require(record.run_id == execution.run_id and record.scenario_id == execution.scenario_id, "已有外部评分产物身份与执行结果不一致")
    return record

def _claim_state(path: Path, payload: dict) -> None:
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError as error:
        raise ScoringBlocked("评分状态已存在，拒绝重复评分或隐式重评") from error
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, allow_nan=False)

def scoring_guard(scoring_path: Path, state_path: Path, *, scoring_mode: str = "ragas") -> tuple[bool, str]:
    state = _load_json(state_path) if state_path.is_file() else None
    if state is not None:
        recorded_mode = state.get("scoring_mode")
        if recorded_mode is None and scoring_mode != "ragas":
            raise ScoringBlocked("评分状态缺少模式身份，禁止跨模式复用")
        if recorded_mode is not None and recorded_mode != scoring_mode:
            raise ScoringBlocked("评分状态属于其他模式，禁止复用")
        status = state.get("status")
        if status == "completed":
            _require(scoring_path.is_file(), "评分状态为 completed 但评分产物缺失")
            return True, "state_completed"
        if status == "running":
            raise ScoringBlocked("评分正在进行，禁止重复评分")
        raise ScoringBlocked(f"评分状态为 {status}，禁止同一执行隐式重评")
    if scoring_path.is_file():
        return True, "artifact_identity_only"
    return False, "initial"

def validate_evaluator_execution(adapter: ScenarioAdapter, *, inputs: Any, outputs: Any, reference_outputs: Any, metadata: Any = None, rows: dict[str, dict], run_id: str, binding: dict, expected_dataset: Any, run_dir: Path) -> tuple[dict, ScenarioExecution, PurePosixPath, Path]:
    _require(isinstance(inputs, Mapping), "evaluator inputs 必须为对象")
    sid = inputs.get("scenario_id")
    _require(isinstance(sid, str) and sid in rows, "evaluator inputs 引用未知场景")
    row = rows[sid]
    _require(dict(inputs) == row["inputs"], "evaluator inputs 与批准样例不一致")
    _require(isinstance(reference_outputs, Mapping) and dict(reference_outputs) == row["outputs"], f"evaluator {adapter.ref_mismatch_label} 与批准样例不一致")
    if adapter.check_evaluator_metadata:
        _require(metadata == row["metadata"], f"evaluator metadata 与批准样例不一致: {sid}")
    _require(isinstance(outputs, Mapping), "evaluator outputs 必须为对象")
    _require(outputs.get("run_id") == run_id, "target 输出 run_id 不一致")
    _require(outputs.get("scenario_id") == sid, "target 输出 scenario_id 不一致")
    _require(outputs.get("scenario_sha256") == row["inputs"]["scenario_sha256"], "target 输出场景摘要不一致")
    _require(outputs.get("dataset") == binding, "target 输出数据身份不一致")
    _require(outputs.get("status") in {"completed", "blocked", "failed"}, "target 输出状态非法")
    evidence = outputs.get("evidence")
    _require(isinstance(evidence, Mapping), "target 输出缺少证据引用")
    relative = _safe_relative(evidence.get("execution"), "execution")
    _require(relative == expected_execution_path(row["id"], sid), "execution 引用与批准目录不一致")
    path = (run_dir / relative).resolve()
    _require(path.is_relative_to(run_dir.resolve()), "execution 路径越界")
    _require(path.is_file(), "execution 文件不存在")
    try:
        execution = load_execution(path, expected_run_id=run_id, expected_scenario_id=sid, expected_dataset=expected_dataset, expected_scenario_sha256=row["inputs"]["scenario_sha256"])
    except ExecutionIdentityError as error:
        raise ScenarioSDKError(f"执行结果身份校验失败（{sid}）") from error
    _require(execution.execution_sha256 == outputs.get("execution_sha256"), "execution_sha256 与 target 输出不一致")
    _require(execution.status == outputs.get("status"), "target 输出状态与执行结果不一致")
    return row, execution, relative, path.parent

async def evaluate_one(mod: Any, adapter: ScenarioAdapter, *, inputs: Any, outputs: Any, reference_outputs: Any, metadata: Any = None, rows: dict[str, dict], run_id: str, binding: dict, expected_dataset: Any, run_dir: Path, judge: JudgeConfig | None, judge_timeout: float, scoring_mode: str) -> Any:
    row, execution, relative, scenario_root = validate_evaluator_execution(
        adapter, inputs=inputs, outputs=outputs, reference_outputs=reference_outputs, metadata=metadata,
        rows=rows, run_id=run_id, binding=binding, expected_dataset=expected_dataset, run_dir=run_dir,
    )
    sid = execution.scenario_id
    is_ext = scoring_mode == "external"
    scoring_name = EXTERNAL_SCORING_NAME if is_ext else SCORING_NAME
    state_name = EXTERNAL_SCORING_STATE_NAME if is_ext else SCORING_STATE_NAME
    eval_name = EXTERNAL_EVALUATION_NAME if is_ext else EVALUATION_NAME
    scoring_path, state_path, evaluation_path = scenario_root / scoring_name, scenario_root / state_name, scenario_root / eval_name
    reused, binding_mode = scoring_guard(scoring_path, state_path, scoring_mode=scoring_mode)
    if reused:
        if binding_mode == "state_completed":
            state = _load_json(state_path)
            _require(state.get("execution_sha256") == execution.execution_sha256, "已有评分状态与当前执行摘要不一致")
        result = verify_existing_external_scoring(execution, scoring_path) if is_ext else verify_existing_scoring(execution, scoring_path)
    else:
        claim = {"status": "running", "scoring_mode": scoring_mode, "run_id": run_id, "scenario_id": sid, "execution_sha256": execution.execution_sha256, "started_at": now()}
        if is_ext:
            claim["protocol_version"] = adapter.external_protocol_version
        _claim_state(state_path, claim)
        try:
            if is_ext:
                result = score_execution_external(execution, row["outputs"]["assertions"])
                write_external_scoring_result(execution, result, path=scoring_path)
            else:
                result = await mod.score_execution(execution, judge=judge, judge_timeout=judge_timeout)
                write_scoring_result(execution, result, path=scoring_path)
        except BaseException as error:
            _write_json(state_path, {"status": "failed", "scoring_mode": scoring_mode, "run_id": run_id, "scenario_id": sid, "execution_sha256": execution.execution_sha256, "error_type": type(error).__name__, "error": str(error)[:2000], "finished_at": now()})
            msg = f"{type(error).__name__}: 外部场景评分失败（{sid}）" if is_ext else f"{type(error).__name__}: 场景评分失败（{sid}），证据保留在本地运行目录"
            raise ScenarioSDKError(msg) from error
        done_state = {"status": "completed", "scoring_mode": scoring_mode, "run_id": run_id, "scenario_id": sid, "execution_sha256": execution.execution_sha256, "scoring_sha256": sha256_text(scoring_path.read_text(encoding="utf-8")), "finished_at": now()}
        if is_ext:
            done_state["protocol_version"] = adapter.external_protocol_version
        _write_json(state_path, done_state)
    scoring_sha = sha256_text(scoring_path.read_text(encoding="utf-8"))
    if is_ext:
        feedback = external_scenario_feedback(result)
        evaluation = {"schema": adapter.schema, "feedback_version": EXTERNAL_FEEDBACK_VERSION, "scoring_mode": "external", "protocol_version": adapter.external_protocol_version, "run_id": run_id, "example_id": row["id"], "scenario_id": sid, "execution_sha256": execution.execution_sha256, "execution_relative": str(relative), "scoring_relative": str(PurePosixPath(str(relative)).parent / scoring_name), "scoring_sha256": scoring_sha, "reused": reused, "scoring_binding": binding_mode, "execution_status": result.execution_status, "assertion_status": result.assertion_status, "generation_scoring_status": result.generation_scoring_status, "applicability_status": result.applicability_status, "feedback": feedback, "generation": [item.model_dump(mode="json") for item in result.generation], "incomplete": external_incomplete_items(result), "written_at": now()}
        mismatch_msg = "已有外部评分摘要与当前评分产物不一致"
    else:
        feedback = scenario_feedback(execution, result)
        evaluation = {"schema": adapter.schema, "feedback_version": FEEDBACK_VERSION, "scoring_mode": "ragas", "protocol_version": RAGAS_PROTOCOL_VERSION, "run_id": run_id, "example_id": row["id"], "scenario_id": sid, "execution_sha256": execution.execution_sha256, "execution_relative": str(relative), "scoring_relative": str(PurePosixPath(str(relative)).parent / scoring_name), "scoring_sha256": scoring_sha, "reused": reused, "scoring_binding": binding_mode, "execution_status": execution.status, "feedback": feedback, "checkpoints": checkpoint_records(result), "incomplete": incomplete_items(result), "written_at": now()}
        mismatch_msg = "已有评分摘要与当前评分产物不一致"
    if evaluation_path.is_file():
        _require(_load_json(evaluation_path).get("scoring_sha256") == evaluation["scoring_sha256"], mismatch_msg)
    _write_json(evaluation_path, evaluation)
    return adapter.format_feedback(feedback)

def experiment_metadata(mod: Any, adapter: ScenarioAdapter, *, run_id: str, purpose: str, dataset: EvaluationDataset, selections: list[dict], model_identity: dict, judge: JudgeConfig | None, index_identity: dict, code: dict, scoring_mode: str = "ragas") -> dict:
    _require(scoring_mode in ("ragas", "external"), "experiment scoring_mode 非法")
    if scoring_mode == "external":
        fb_ver = EXTERNAL_FEEDBACK_VERSION
        judge_meta = {"ownership": adapter.judge_ownership, "configuration": "external"}
    else:
        fb_ver = FEEDBACK_VERSION
        _require(judge is not None, "Ragas 模式缺少裁判配置")
        judge_meta = {"api": judge.api, "provider": judge.provider, "model": judge.model, "endpoint_sha256": sha256_text(judge.base_url)}
    return {"local_run_id": run_id, "purpose": purpose, "feedback_version": fb_ver, "scoring_mode": scoring_mode, "protocol_version": adapter.scoring_protocol(scoring_mode), "dataset": dataset_binding(dataset), "dataset_name": dataset_name(adapter.dataset_prefix, dataset), "code_identity": {k: code[k] for k in ("commit", "dirty", "lock_sha256", "source_sha256")}, "sdk_module_sha256": sha256_text(Path(mod.__file__).read_text(encoding="utf-8")), "generation": model_identity, "judge": judge_meta, "index": index_identity, "max_concurrency": MAX_CONCURRENCY, "num_repetitions": NUM_REPETITIONS, "blocking": True, "sample_scope": {"scenario_ids": [row["scenario_id"] for row in selections], "count": len(selections), "rule": "固定取消/重启场景 3 条，另按稳定 ID 顺序选择简单问答、生产检索与真实确认保存各 1 条" if purpose == "validation" else f"批准全量 {scenario_baseline(dataset.version)[0]} 个场景", "selection": selections}}

def _check_metadata_keys(remote: Mapping, expected: dict) -> None:
    for key in EXPERIMENT_METADATA_KEYS:
        _require(remote.get(key) == expected[key], f"远端实验 metadata 不符: {key}")

def verify_runs(adapter: ScenarioAdapter, client: Any, *, experiment_id: str, examples: list[Any], rows_by_example: dict[str, dict], run_dir: Path, scoring_mode: str = "ragas", from_start_time: datetime | None = None) -> tuple[list[dict], dict]:
    items, by_example, load_feedback, unmapped = adapter.fetch_remote_runs(client, experiment_id=experiment_id, from_start_time=from_start_time)
    is_ext = scoring_mode == "external"
    eval_name = EXTERNAL_EVALUATION_NAME if is_ext else EVALUATION_NAME
    samples = []
    for example in examples:
        eid = str(example.id)
        sid = rows_by_example[eid]["inputs"]["scenario_id"]
        matched = by_example.get(eid, [])
        if len(matched) != NUM_REPETITIONS:
            samples.append({"example_id": eid, "scenario_id": sid, "status": "missing" if not matched else "duplicate_runs", "run_ids": [adapter.item_id(i) for i in matched], "error": f"期望 {NUM_REPETITIONS} 次运行，实际 {len(matched)} 次"})
            continue
        item = matched[0]
        item_id = adapter.item_id(item)
        scenario_root = run_dir / "scenarios" / eid / sid
        evaluation_path = scenario_root / eval_name
        start_time, end_time = adapter.item_times(item)
        run_error = adapter.item_error(item)
        sample: dict[str, Any] = {
            "example_id": eid, "scenario_id": sid, "sdk_run_id": item_id,
            "feedback_version": EXTERNAL_FEEDBACK_VERSION if is_ext else FEEDBACK_VERSION,
            "run_error": run_error, "run_start_time": start_time, "run_end_time": end_time,
        }
        if adapter.has_trace_id:
            sample["trace_id"] = item_id
        if is_ext:
            sample["scoring_mode"] = "external"
        if run_error:
            sample["status"] = "failed"
            exec_path = scenario_root / EXECUTION_NAME
            if exec_path.is_file():
                ex = load_execution(exec_path)
                sample["execution_status"] = ex.status
                sample["execution_sha256"] = ex.execution_sha256
            samples.append(sample)
            continue
        if not evaluation_path.is_file():
            sample["status"] = "failed"
            sample["error"] = "缺少本地外部评分结果" if is_ext else "缺少本地评分结果"
            samples.append(sample)
            continue
        evaluation = _load_json(evaluation_path)
        if is_ext:
            try:
                _require(run_scoring_mode(evaluation) == "external", "本地评分结果不是外部模式")
                version = feedback_version(evaluation)
                _require(version == EXTERNAL_FEEDBACK_VERSION, "本地外部评分反馈版本不受支持")
                expected_fb = {k: float(v) for k, v in evaluation["feedback"].items()}
                _require(feedback_field_set_matches(version, expected_fb), "本地外部反馈字段集合与协议版本不一致")
            except (ScenarioSDKError, KeyError, TypeError) as error:
                sample["status"] = "failed"
                sample["error"] = str(error)
                samples.append(sample)
                continue
        else:
            version = feedback_version(evaluation)
            expected_fb = {k: float(v) for k, v in evaluation["feedback"].items()}
            if adapter.strict_ragas_feedback_fields:
                _require(feedback_field_set_matches(version, expected_fb), "本地反馈字段集合与协议版本不一致")
            else:
                try:
                    _require(feedback_field_set_matches(version, expected_fb), "本地反馈字段集合与协议版本不一致")
                except ScenarioSDKError as error:
                    sample["status"] = "failed"
                    sample["error"] = str(error)
                    samples.append(sample)
                    continue
        feedback, non_numeric, score_rows = load_feedback(item)
        output = adapter.item_output(item)
        update = {
            "execution_sha256": evaluation["execution_sha256"], "execution_status": evaluation["execution_status"],
            "scoring_relative": evaluation["scoring_relative"], "scoring_sha256": evaluation["scoring_sha256"],
            "scoring_reused": evaluation["reused"], "feedback_version": version,
            "incomplete": list(evaluation["incomplete"]), "feedback": feedback, "expected_feedback": expected_fb, "outputs": output,
        }
        if is_ext:
            update["assertion_status"] = evaluation["assertion_status"]
            update["generation_scoring_status"] = evaluation["generation_scoring_status"]
        sample.update(update)
        label = "外部评分" if is_ext else "评分"
        try:
            if adapter.check_non_numeric:
                _require(non_numeric == 0, "远端存在非数值反馈")
            _require(len(feedback) == score_rows, "反馈指标重复")
            _require(set(feedback) == set(expected_fb), f"远端反馈指标集合与本地{label}不一致")
            diffs = {k: abs(feedback[k] - expected_fb[k]) for k in feedback}
            _require(all(math.isclose(feedback[k], expected_fb[k], rel_tol=0.0, abs_tol=REMOTE_SCORE_TOLERANCE) for k in feedback), f"远端反馈与本地{label}不一致")
            _require(isinstance(output, Mapping), "运行缺少 outputs")
            _require(output.get("execution_sha256") == evaluation["execution_sha256"], "远端运行 execution_sha256 与本地不一致")
            _require(output.get("scenario_id") == sid, "远端运行 scenario_id 与本地不一致")
            sample["status"] = "complete"
            sample["max_feedback_difference"] = max(diffs.values(), default=0.0)
        except ScenarioSDKError as error:
            sample["status"] = "failed"
            sample["error"] = str(error)
        samples.append(sample)
    extra = sorted(set(by_example) - {str(e.id) for e in examples})
    ok = not extra and all(s["status"] == "complete" for s in samples) and (not unmapped if adapter.has_unmapped_scores else True)
    coverage: dict[str, Any] = {"status": "complete" if ok else "incomplete", "expected_runs": len(examples), "observed_runs": len(items), "extra_example_ids": extra}
    if adapter.has_unmapped_scores:
        coverage["unmapped_scores"] = sorted(unmapped or [])
    return samples, coverage

async def verify_runs_until_complete(mod: Any, client: Any, **kwargs) -> tuple[list[dict], dict]:
    deadline = time.monotonic() + mod.REMOTE_VERIFY_TIMEOUT_SECONDS
    interval = getattr(mod, "REMOTE_VERIFY_INTERVAL_SECONDS", REMOTE_VERIFY_INTERVAL_SECONDS)
    while True:
        samples, coverage = mod.verify_runs(client, **kwargs)
        if coverage["status"] == "complete" or time.monotonic() >= deadline:
            return samples, coverage
        await asyncio.sleep(interval)

def _write_group_evidence(run_dir: Path, samples: list[dict]) -> None:
    for sample in samples:
        _write_json(run_dir / "samples" / f"{sample['example_id']}.json", sample)

def _run_status(coverage: dict, samples: list[dict], issues: list[str], scoring_mode: str = "ragas") -> str:
    if issues or coverage["status"] != "complete":
        return "incomplete"
    if any(i.get("execution_status") != "completed" for i in samples) or any(i.get("incomplete") for i in samples):
        return "incomplete"
    if any((i.get("feedback") or {}).get("assertions_failed", 0) > 0 for i in samples):
        return "incomplete"
    if scoring_mode == "external":
        if any((i.get("feedback") or {}).get("generation_scoring_completed", 0) > 0 for i in samples):
            return "incomplete"
        if any(i.get("generation_scoring_status") != "pending_external" for i in samples):
            return "incomplete"
        return EXTERNAL_RUN_STATUS
    return "complete"

def scenario_record(run_dir: Path, sample: dict, scoring_mode: str = "ragas") -> dict:
    keys = (
        "example_id", "scenario_id", "status", "execution_status", "execution_sha256",
        "scoring_relative", "scoring_sha256", "scoring_reused", "feedback", "expected_feedback",
        "sdk_run_id", "run_error", "error",
    )
    record: dict[str, Any] = {k: sample.get(k) for k in keys}
    record["scoring_mode"] = scoring_mode
    record["incomplete"] = sample.get("incomplete", [])
    if scoring_mode == "external":
        record["assertion_status"] = sample.get("assertion_status")
        record["generation_scoring_status"] = sample.get("generation_scoring_status")
    if "feedback_version" in sample:
        record["feedback_version"] = sample["feedback_version"]
    scoring = sample.get("scoring_relative")
    if isinstance(scoring, str):
        path = (run_dir / score_relative_path(scoring)).resolve()
        if path.is_relative_to(run_dir.resolve()) and path.is_file():
            eval_name = EXTERNAL_EVALUATION_NAME if scoring_mode == "external" else EVALUATION_NAME
            evaluation = _load_json(path.parent / eval_name)
            record["scoring_binding"] = evaluation.get("scoring_binding") or ("initial" if evaluation.get("reused") is False else "")
            if scoring_mode == "external":
                record["assertions"] = assertion_statistics(ExternalScenarioScoring.model_validate_json(path.read_text(encoding="utf-8")))
                record["generation"] = evaluation.get("generation", [])
            else:
                record["checkpoints"] = evaluation.get("checkpoints", {})
                record["assertions"] = assertion_statistics(ScenarioArtifact.model_validate_json(path.read_text(encoding="utf-8")))
    return record

def _finalize_sample(run_dir: Path, sample: dict, run_id: str | None, scoring_mode: str = "ragas") -> tuple[dict, list[str] | None]:
    scoring = sample.get("scoring_relative")
    current_incomplete = None
    if isinstance(scoring, str):
        path = (run_dir / score_relative_path(scoring)).resolve()
        _require(path.is_relative_to(run_dir.resolve()), "评分路径越界")
        _require(path.is_file(), "评分产物缺失")
        _require(sha256_text(path.read_text(encoding="utf-8")) == sample.get("scoring_sha256"), "评分摘要与样本不一致")
        eval_path = path.parent / (EXTERNAL_EVALUATION_NAME if scoring_mode == "external" else EVALUATION_NAME)
        _require(eval_path.is_file(), "评分摘要缺失")
        evaluation = _load_json(eval_path)
        _require(evaluation.get("scoring_sha256") == sample.get("scoring_sha256"), "评分摘要记录的评分身份与样本不一致")
        _require(evaluation.get("execution_sha256") == sample.get("execution_sha256"), "评分摘要记录的执行身份与样本不一致")
        exec_path = path.parent / EXECUTION_NAME
        _require(exec_path.is_file(), "执行结果缺失")
        execution = load_execution(exec_path, expected_run_id=run_id, expected_scenario_id=sample.get("scenario_id"))
        _require(execution.execution_sha256 == sample.get("execution_sha256"), "执行摘要与样本不一致")
        _require(execution.status == sample.get("execution_status"), "执行状态与样本不一致")
        if scoring_mode == "external":
            current_incomplete = external_incomplete_items(verify_existing_external_scoring(execution, path))
        else:
            current_incomplete = incomplete_items(verify_existing_scoring(execution, path))
    return scenario_record(run_dir, sample, scoring_mode=scoring_mode), current_incomplete

def finalize_run(adapter: ScenarioAdapter, run_dir: Path) -> dict:
    document = _load_json(run_dir / SDK_RUN_NAME)
    _require(document.get("schema") == adapter.schema, "运行摘要版本不受支持")
    scoring_mode = run_scoring_mode(document)
    version = feedback_version(document)
    samples, coverage = document.get("samples") or [], document.get("coverage") or {}
    _require(bool(samples), "运行摘要缺少样本")
    _require(bool(coverage), "运行摘要缺少覆盖结果")
    for sample in samples:
        _require(feedback_version(sample) == version, "样本反馈协议版本与运行摘要不一致")
        if scoring_mode == "external":
            _require(run_scoring_mode(sample) == "external", "样本评分模式与运行摘要不一致")
    records, status_samples = [], []
    for sample in samples:
        record, current_incomplete = _finalize_sample(run_dir, sample, document.get("run_id"), scoring_mode)
        records.append(record)
        status_samples.append(sample if current_incomplete is None else {**sample, "incomplete": current_incomplete})
    document["scoring_mode"] = scoring_mode
    document["protocol_version"] = adapter.scoring_protocol(scoring_mode)
    document["status"] = _run_status(coverage, status_samples, document.get("issues") or [], scoring_mode)
    document["scenarios"] = records
    document.pop("error_type", None)
    document.pop("error", None)
    document["finalized_at"] = now()
    _write_json(run_dir / SDK_RUN_NAME, document)
    return document

async def run_experiment(mod: Any, adapter: ScenarioAdapter, args: Any) -> dict:
    load_dotenv(mod.BACKEND / ".env", override=False)
    scoring_mode = getattr(args, "scoring_mode", adapter.default_scoring_mode)
    _require(scoring_mode in ("ragas", "external"), "scoring_mode 非法")
    dataset = load_for_evaluation(Path(args.dataset))
    require_current_scenario_dataset(dataset)
    if args.purpose == "validation":
        scenarios, selections = select_validation_scenarios(dataset, args.scenario_id)
    else:
        _require(not args.scenario_id, "正式运行不接受场景子集")
        scenarios = select_formal_scenarios(dataset)
        formal_rule = f"批准全量 {scenario_baseline(dataset.version)[0]} 个场景"
        selections = [{"scenario_id": s["scenario_id"], "rule": formal_rule} for s in scenarios]
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    run_dir = mod.RUNS_ROOT / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    document: dict[str, Any] = {"schema": adapter.schema, "run_id": run_id, "purpose": args.purpose, "feedback_version": EXTERNAL_FEEDBACK_VERSION if scoring_mode == "external" else FEEDBACK_VERSION, "scoring_mode": scoring_mode, "protocol_version": adapter.scoring_protocol(scoring_mode), "status": "running", "started_at": now(), "dataset": dataset.identity(), "dataset_name": dataset_name(adapter.dataset_prefix, dataset), "max_concurrency": MAX_CONCURRENCY, "num_repetitions": NUM_REPETITIONS, "sample_scope": {"scenario_ids": [r["scenario_id"] for r in selections], "count": len(selections), "selection": selections}, "scenarios": [], "samples": [], "coverage": {}, "issues": []}
    _write_json(run_dir / SDK_RUN_NAME, document)
    execution_started = False
    try:
        adapter.require_credentials()
        model = mod.load_model_config()
        judge = JudgeConfig.from_model_config(model) if scoring_mode == "ragas" else None
        model_identity = generation_identity(model)
        index_identity = await preflight_index(dataset)
        code = code_identity()
        client = adapter.make_client()
        receipt = mod.sync_dataset(client, dataset)
        document.update(
            dataset_id=receipt["dataset_id"], example_ids=receipt["example_ids"],
            code_identity={k: code[k] for k in ("commit", "dirty", "lock_sha256", "source_sha256")},
            generation=model_identity,
            judge=(
                {"ownership": adapter.judge_ownership, "configuration": "external"}
                if judge is None
                else {"api": judge.api, "provider": judge.provider, "model": judge.model, "endpoint_sha256": sha256_text(judge.base_url)}
            ),
            index=index_identity,
        )
        rows_list = example_rows(adapter.dataset_prefix, dataset)
        rows = rows_by_scenario(rows_list)
        rows_by_example = {row["id"]: row for row in rows_list}
        selected_ids = [receipt["example_ids"][item["scenario_id"]] for item in scenarios]
        remote_key = receipt["dataset_id"] if adapter.uses_dataset_id else receipt["dataset_name"]
        remote_examples = adapter.fetch_examples(client, remote_key)
        examples = []
        for eid in selected_ids:
            _require(eid in remote_examples, f"远端缺少验收样例: {eid}")
            verify_example(adapter, rows_by_example[eid], remote_examples[eid])
            examples.append(remote_examples[eid])
        metadata = mod.experiment_metadata(
            run_id=run_id, purpose=args.purpose, dataset=dataset, selections=selections,
            model_identity=model_identity, judge=judge, index_identity=index_identity, code=code, scoring_mode=scoring_mode,
        )
        _write_json(run_dir / SDK_RUN_NAME, document)
        target = mod.ScenarioTarget(dataset=dataset, rows=rows, run_id=run_id, run_dir=run_dir, model=model)
        evaluator = mod.make_evaluator(dataset=dataset, rows=rows, run_id=run_id, run_dir=run_dir, judge=judge, judge_timeout=args.judge_timeout, scoring_mode=scoring_mode)
        execution_started = True
        experiment_id, exp_name, exp_url = await adapter.run_remote_experiment(client, run_id=run_id, purpose=args.purpose, examples=examples, target=target, evaluator=evaluator, metadata=metadata)
        document["experiment"] = {"id": experiment_id, "name": exp_name, "url": exp_url}
        _write_json(run_dir / SDK_RUN_NAME, document)
        started_dt = datetime.fromisoformat(document["started_at"])
        samples, coverage = await verify_runs_until_complete(
            mod, client, experiment_id=experiment_id, examples=examples, rows_by_example=rows_by_example,
            run_dir=run_dir, scoring_mode=scoring_mode, **({"from_start_time": started_dt} if adapter.has_trace_id else {}),
        )
        issues: list[str] = []
        try:
            adapter.verify_experiment_metadata(client, experiment_id, metadata, **({"from_start_time": started_dt} if adapter.has_trace_id else {}))
        except ScenarioSDKError as error:
            issues.append(str(error))
        concurrency = target.recorder.report()
        _require(concurrency["max_in_flight"] <= MAX_CONCURRENCY, f"在途 target 超过并发上限: {concurrency['max_in_flight']}")
        document.update({
            "finished_at": now(), "status": _run_status(coverage, samples, issues, scoring_mode),
            "concurrency": concurrency, "coverage": coverage, "samples": samples,
            "scenarios": [scenario_record(run_dir, s, scoring_mode=scoring_mode) for s in samples], "issues": issues,
        })
        _write_json(run_dir / SDK_RUN_NAME, document)
        _write_group_evidence(run_dir, samples)
        print(json.dumps({"run_id": run_id, "artifact": str((run_dir / SDK_RUN_NAME).relative_to(mod.BACKEND)), "status": document["status"], "experiment_id": experiment_id, "experiment_url": exp_url, "coverage": coverage, "concurrency": {k: concurrency[k] for k in ("calls", "max_in_flight", "overlap_pairs")}, "samples": [{"scenario_id": s["scenario_id"], "status": s["status"], "execution_status": s.get("execution_status"), "assertion_status": s.get("assertion_status"), "generation_scoring_status": s.get("generation_scoring_status"), "feedback": s.get("feedback"), "incomplete": s.get("incomplete"), "error": s.get("error") or s.get("run_error")} for s in samples]}, ensure_ascii=False))
        expected_status = EXTERNAL_RUN_STATUS if scoring_mode == "external" else "complete"
        if document["status"] != expected_status:
            raise ScenarioSDKError("场景定向验收存在失败或不完整项，证据已保留在 " + str(run_dir.relative_to(mod.BACKEND)))
        return document
    except BaseException as error:
        if document.get("status") == "running":
            document.update(finished_at=now(), status="failed" if execution_started else "blocked", error_type=type(error).__name__, error=str(error)[:2000])
            _write_json(run_dir / SDK_RUN_NAME, document)
        raise

def sync_command(mod: Any, adapter: ScenarioAdapter, args: Any) -> None:
    load_dotenv(mod.BACKEND / ".env", override=False)
    adapter.require_credentials()
    dataset = load_for_evaluation(Path(args.dataset))
    client = adapter.make_client()
    receipt = mod.sync_dataset(client, dataset)
    print(json.dumps({
        "dataset_name": receipt["dataset_name"], "dataset_id": receipt["dataset_id"],
        "dataset_status": receipt["dataset_status"], "example_count": len(receipt["example_ids"]),
        "receipt": str(receipt_path(mod, receipt["dataset_name"]).relative_to(mod.BACKEND)),
    }, ensure_ascii=False))

def finalize_command(mod: Any, args: Any) -> None:
    run_dir = Path(args.run).resolve()
    document = mod.finalize_run(run_dir)
    artifact = run_dir / SDK_RUN_NAME
    print(json.dumps({
        "run_id": document["run_id"], "status": document["status"], "coverage": document["coverage"],
        "artifact": str(artifact.relative_to(mod.BACKEND)) if artifact.is_relative_to(mod.BACKEND) else str(artifact),
    }, ensure_ascii=False))

def main(mod: Any, adapter: ScenarioAdapter) -> None:
    parser = argparse.ArgumentParser(description=f"{adapter.label} 场景评测入口")
    commands = parser.add_subparsers(dest="command", required=True)
    sync = commands.add_parser("sync", help=f"同步批准场景集到 {adapter.label}")
    sync.add_argument("--dataset", type=Path, default=DEFAULT_VERSION_DIR)
    run = commands.add_parser("run", help=f"按场景执行 {adapter.label} SDK 实验")
    run.add_argument("--dataset", type=Path, default=DEFAULT_VERSION_DIR)
    run.add_argument("--purpose", choices=("validation", "formal"), default="validation")
    run.add_argument("--scenario-id", action="append", default=None)
    run.add_argument("--judge-timeout", type=float, default=DEFAULT_JUDGE_TIMEOUT)
    run.add_argument("--scoring-mode", choices=("ragas", "external"), default=adapter.default_scoring_mode, help=adapter.scoring_mode_help)
    finalize = commands.add_parser("finalize", help="从本地样本重算运行摘要状态，不发起外部调用")
    finalize.add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "sync":
        mod.sync_command(args)
        return
    if args.command == "finalize":
        mod.finalize_command(args)
        return
    mod.asyncio.run(mod.run_experiment(args))

def run_cli(mod: Any, adapter: ScenarioAdapter) -> None:
    try:
        main(mod, adapter)
    except DatasetError as exc:
        raise SystemExit(f"评测数据未就绪: {exc}") from None
    except ScenarioSDKError as exc:
        raise SystemExit(f"场景评测被阻止: {exc}") from None

__all__ = [
    "ASSERTION_FEEDBACK_FIELDS", "BACKEND", "DATASET_METADATA_EXTRA", "DEFAULT_JUDGE_TIMEOUT",
    "DEFAULT_VERSION_DIR", "EVALUATION_NAME", "EXAMPLE_METADATA_EXTRA", "EXECUTION_NAME",
    "EXTERNAL_EVALUATION_NAME", "EXTERNAL_FEEDBACK_FIELDS", "EXTERNAL_FEEDBACK_VERSION",
    "EXTERNAL_RUN_STATUS", "EXTERNAL_SCORING_NAME", "EXTERNAL_SCORING_STATE_NAME",
    "FEEDBACK_VERSION", "FEEDBACK_VERSION_FIELD", "LEGACY_FEEDBACK_VERSION", "MAX_CONCURRENCY",
    "NUM_REPETITIONS", "RAGAS_PROTOCOL_VERSION", "REMOTE_SCORE_TOLERANCE",
    "REMOTE_VERIFY_INTERVAL_SECONDS", "REMOTE_VERIFY_TIMEOUT_SECONDS", "REQUIRED_SCENARIOS",
    "SCORING_NAME", "SCORING_STATE_NAME", "SDK_RUN_NAME", "ScenarioAdapter", "ScenarioConcurrencyRecorder",
    "ScenarioSDKError", "ScoringBlocked", "_check_metadata_keys", "_checkpoint_rows", "_claim_state",
    "_finalize_sample", "_load_json", "_require", "_run_status", "_safe_relative", "_scenario_by_id",
    "_verify_metadata", "_write_group_evidence", "_write_json", "assertion_statistics",
    "checkpoint_records", "dataset_binding", "dataset_identity", "dataset_marker", "dataset_name",
    "evaluate_one", "example_rows", "execution_summary", "expected_execution_path", "experiment_metadata",
    "external_incomplete_items", "external_scenario_feedback", "feedback_field_set_matches",
    "feedback_fields", "feedback_required_fields", "feedback_version", "finalize_command", "finalize_run",
    "incomplete_items", "judge_config", "load_model_config", "main", "now", "preflight_index",
    "receipt_path", "resolve_inputs", "rows_by_scenario", "run_cli", "run_experiment", "run_scoring_mode",
    "run_target_inputs", "scenario_feedback", "scenario_record", "score_execution", "score_relative_path",
    "scoring_guard", "select_formal_scenarios", "select_validation_scenarios", "selection_records",
    "stable_example_id", "sync_command", "sync_dataset", "validate_evaluator_execution",
    "verify_example", "verify_existing_external_scoring", "verify_existing_scoring", "verify_runs",
    "verify_runs_until_complete",
]
