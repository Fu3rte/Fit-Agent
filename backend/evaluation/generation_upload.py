import argparse
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from dotenv import load_dotenv
from langfuse.api import NotFoundError
from langsmith import Client
from langsmith.utils import LangSmithNotFoundError
from pydantic import Field, ValidationError, model_validator

from evaluation.contracts import (
    EXTERNAL_JUDGE_CHECKPOINT_SCHEMA_VERSION,
    EXTERNAL_JUDGE_METRICS,
    GENERATION_METRICS,
    DatasetIdentity,
    EvaluationContract,
    EvidenceLink,
    ExternalJudgeApplicability,
    ExternalJudgeCheckpointInputs,
    ExternalJudgeCheckpointOutputs,
    ExternalJudgeCheckpointUpload,
    ExternalJudgeContext,
    ExternalJudgeMetadata,
    ExternalJudgeReferenceOutputs,
    ExternalJudgeRetrievalEvidence,
    ExternalJudgeUserRequest,
    GenerationReference,
    MetricApplicability,
    NonEmptyText,
    Sha256,
)
from evaluation.dataset import EvaluationDataset, load_for_evaluation
from evaluation.langfuse_scenarios import (
    EXTERNAL_FEEDBACK_VERSION,
    EXTERNAL_PROTOCOL_VERSION,
    SDK_RUN_NAME,
    ScenarioSDKError,
    feedback_version,
    make_client,
    require_credentials,
    run_scoring_mode,
)
from evaluation.langfuse_scenarios import SCHEMA as SCENARIO_SDK_SCHEMA
from evaluation.scenario_evidence import search_evidence_from_tool, sha256_text
from evaluation.scenarios import (
    DEFAULT_VERSION_DIR,
    EXECUTION_FILENAME,
    EXTERNAL_SCORING_FILENAME,
    ExecutionIdentityError,
    ExternalScenarioScoring,
    ExternalScoringReadiness,
    GenerationCheckpointEvidence,
    RequestBoundaryEvidence,
    ScenarioExecution,
    SearchStageRecord,
    frozen_scenario_sha256,
    generation_reference,
    load_execution,
    load_external_scoring,
    scenario_plan,
    score_execution_external,
)
from evaluation.summary import ARTIFACT_FILES, SummaryError, build_summary, load_run

RECEIPT_SCHEMA = "fit-agent-generation-upload-receipt-1"
PENDING_SCHEMA = "fit-agent-generation-upload-pending-1"
PAYLOAD_SCHEMA = "fit-agent-generation-upload-payload-1"
RECEIPT_NAME = "langsmith-generation.json"
PENDING_NAME = "langsmith-generation.pending.json"
PAYLOAD_NAME = "generation-payload.json"
FEEDBACK_BATCH = 100
BACKEND = Path(__file__).resolve().parents[1]
EXTERNAL_APPLICABILITY_SCHEMA = "fit-agent-external-judge-applicability-1"
EXTERNAL_APPLICABILITY_REVIEW_SCHEMA = "fit-agent-external-judge-applicability-review-1"
EXTERNAL_PAYLOAD_SCHEMA = "fit-agent-external-judge-upload-payload-langfuse-2"
EXTERNAL_LEDGER_SCHEMA = "fit-agent-external-judge-coverage-ledger-langfuse-2"
EXTERNAL_DATASET_RECEIPT_SCHEMA = "fit-agent-external-judge-dataset-receipt-langfuse-2"
EXTERNAL_EXPERIMENT_RECEIPT_SCHEMA = "fit-agent-external-judge-experiment-receipt-langfuse-2"
EXTERNAL_EXPERIMENT_PENDING_SCHEMA = "fit-agent-external-judge-experiment-pending-langfuse-2"
EXTERNAL_PRESENTATION_VERSION = "fit-agent-external-judge-presentation-2"
EXTERNAL_REMOTE_PREFIX = "fit-agent-external-judge-langfuse-v2"
EXTERNAL_METRIC_METADATA_PREFIX = "judge_metric_"
EXTERNAL_OBSERVATION_SCOPE = "isExperimentItemRootSpan"
EXTERNAL_RULE_SAMPLING = 1.0
EXTERNAL_DIR = "external-judge"
APPLICABILITY_NAME = "applicability.json"
APPLICABILITY_REVIEW_NAME = "applicability.review.json"
EXTERNAL_PAYLOAD_NAME = "checkpoints-payload.json"
EXTERNAL_LEDGER_NAME = "coverage-ledger.json"
EXTERNAL_DATASET_RECEIPT_NAME = "checkpoint-dataset.json"
EXTERNAL_EXPERIMENT_RECEIPT_NAME = "checkpoint-experiment.json"
EXTERNAL_EXPERIMENT_PENDING_NAME = "checkpoint-experiment.pending.json"
EXTERNAL_RETRIEVAL_TOOL = "search_exercises"
EXTERNAL_REMOTE_VERIFY_TIMEOUT_SECONDS = 30.0
EXTERNAL_EXAMPLE_METADATA_EXTRA = frozenset({"dataset_split"})
EXTERNAL_DATASET_METADATA_EXTRA = frozenset({"runtime"})
FORBIDDEN_KEYS = {
    "api_key", "authorization", "base_url", "cookies", "endpoint", "headers",
    "judge_base_url", "judge_calls", "model_calls", "prompt_fingerprints",
    "request_path", "request_sha256", "scoring_input", "secret",
    "status_porcelain", "token", "chain_steps", "version_dir",
}
LOCAL_PATH_PATTERNS = (re.compile(r"(?<![\w:/-])(?:tmp[\\/])?sessions[\\/][^\s\"'<>|]+"), re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|]+"))
OUTBOUND_TOKEN_CHARS = 12
JUDGE_COMMON_INSTRUCTIONS = "只依据本检查点提供的 user_request、answer、context、reference 判断，不补充外部知识。answer 是对象：以 answer.visible_text 为用户可见回答正文；answer.structured_snapshot 只在包含实际展示的计划或业务内容时作为回答的一部分，忽略 thinking、签名与用量等内部字段。context 是模型实际可见的上下文条目数组，只按 content 判断，source、tool_call_id、tool_name 与 fact_origin 仅用于定位来源。reference 是已审阅参考要求对象。"
JUDGE_SYSTEM_PROMPTS = {
    "evidence_supported_v1": "判断回答中的事实陈述是否全部由提供的证据上下文支持。只评估动作名称、器械、目标肌群、重量口径、步骤与用户已有事实；忽略寒暄、训练建议、计划安排和没有事实内容的表述。回答中的任一具体事实若在证据上下文中没有依据，或与证据上下文矛盾，则整条回答为否。真：全部事实陈述都能在证据上下文中找到依据，且没有与证据矛盾的事实。假：至少包含一条没有依据或与证据矛盾的具体事实。输出 NUMERIC 分数，范围 0 到 1；1 表示真，0 表示假；保留判断理由。",
    "reference_requirements_met_v1": "判断回答是否满足参考答案中的任务要求。必须同时检查：reference.must_include 列出的内容全部出现；reference.forbidden_claims 列出的任一表述都没有出现；reference.allowed_variation 只用于允许的替代表述，不能替代必须内容。参考事实只用于核对事实，不要求逐字复述。缺少任一必须内容或出现任一禁止声明，则整条回答为否。真：全部必须内容出现且没有禁止声明。假：缺少至少一项必须内容或出现至少一项禁止声明。输出 NUMERIC 分数，范围 0 到 1；1 表示真，0 表示假；保留判断理由。",
}
JUDGE_USER_PROMPT = "user_request:\n{{user_request}}\n\nanswer:\n{{answer}}\n\ncontext:\n{{context}}\n\nreference:\n{{reference}}"
EXPECTED_VARIABLE_MAPPING = {"user_request": {"source": "input", "path": "user_request"}, "answer": {"source": "output", "path": "answer"}, "context": {"source": "output", "path": "context.items"}, "reference": {"source": "expected_output", "path": "reference"}}
_DATASET_ID_KEYS = ("version", "manifest_sha256", "content_sha256", "corpus_sha256")

class UploadBlocked(RuntimeError):
    pass

def _outbound_token(match: re.Match[str]) -> str:
    normalized = match.group(0).replace("\\", "/")
    return f"{'attachment' if '/attachments/' in normalized else 'local'}:{sha256_text(normalized)[:OUTBOUND_TOKEN_CHARS]}"

def outbound_text(value: str) -> str:
    for pattern in LOCAL_PATH_PATTERNS:
        value = pattern.sub(_outbound_token, value)
    return value

def _sanitize_outbound(value: Any) -> Any:
    if isinstance(value, str):
        return outbound_text(value)
    if isinstance(value, dict):
        return {k: _sanitize_outbound(v) for k, v in value.items()}
    return [_sanitize_outbound(v) for v in value] if isinstance(value, list) else value

def _local_path_residue(text: str) -> str | None:
    return next((m.group(0) for p in LOCAL_PATH_PATTERNS if (m := p.search(text)) is not None), None)

@dataclass
class RemoteExperiment:
    experiment_id: str
    experiment_name: str
    dataset_id: str
    dataset_name: str
    example_count: int
    run_count: int

def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))

def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)

def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def _require(condition: bool, message: str) -> None:
    if not condition:
        raise UploadBlocked(message)

def _paginate(fetch: Callable[[Any], Any]) -> list[Any]:
    items, cursor = [], None
    while True:
        response = fetch(cursor)
        items.extend(response.data)
        if not (cursor := response.meta.cursor):
            return items

def _required(summary: dict[str, Any]) -> None:
    _require(summary["release"]["effective"], "有效发布门禁未通过: " + "; ".join(summary["release"]["blocking_issues"]))
    _require(summary["formal_scope"], "仅正式全量范围允许上传")
    _require(bool(summary["run"].get("started_at")) and bool(summary["run"].get("finished_at")), "运行缺少真实起止时间，禁止上传")

def _section_dict(run: dict[str, Any], path: tuple[str, ...], keys: Sequence[str], msg: str) -> dict[str, Any]:
    node: Any = run
    for step in path:
        node = node.get(step, {}) if isinstance(node, dict) else None
    _require(isinstance(node, dict), msg)
    return {k: node.get(k) for k in keys}

def _dataset_identity(run: dict[str, Any]) -> dict[str, Any]:
    return _section_dict(run, ("dataset",), _DATASET_ID_KEYS, "运行缺少数据身份")

def _code_identity(run: dict[str, Any]) -> dict[str, Any]:
    return _section_dict(run, ("identity", "code"), ("commit", "lock_sha256", "dirty", "source_sha256"), "运行缺少代码身份")

def _judge_identity(run: dict[str, Any]) -> dict[str, Any]:
    return _section_dict(run, ("identity", "judge"), ("model", "prompt_version", "metric_version"), "运行缺少裁判身份")

def _generation_identity(run: dict[str, Any]) -> dict[str, Any]:
    generation = run.get("identity", {}).get("generation")
    _require(isinstance(generation, dict), "运行缺少生成模型身份")
    model = generation.get("model")
    _require(isinstance(model, str) and bool(model.strip()), "生成模型身份非法")
    parsed = json.loads(model)
    identity = {k: parsed.get(k) for k in ("api", "provider", "model")}
    for k, v in identity.items():
        _require(isinstance(v, str) and bool(v.strip()), f"生成模型身份缺少 {k}")
    prompt_version = generation.get("prompt_version")
    _require(isinstance(prompt_version, str) and bool(prompt_version.strip()), "运行缺少生成提示身份")
    return identity | {"prompt_version": prompt_version}

def _index_identity(run: dict[str, Any]) -> dict[str, Any]:
    retrieval = run.get("identity", {}).get("retrieval")
    _require(isinstance(retrieval, dict), "运行缺少检索身份")
    index = retrieval.get("index")
    _require(isinstance(index, str) and bool(index.strip()), "运行缺少物理索引身份")
    return json.loads(index)

def _context_item(item) -> dict[str, Any]:
    return {"source": item.source, "content": item.content, "content_sha256": sha256_text(item.content), "fact_origin": item.fact_origin, "tool_call_id": item.tool_call_id, "tool_name": item.tool_name, "truncated": item.truncated, "omitted_chars": item.omitted_chars, "original_chars": item.original_chars}

def _metric_identity(evidence) -> dict[str, Any]:
    return {"metric_class": evidence.metric_class, "metric_version": evidence.metric_version, "prompt_digest": evidence.prompt_digest, "metric_parameters": evidence.metric_parameters.model_dump(mode="json"), "ragas_version": evidence.ragas_version, "dependency_versions": dict(evidence.dependency_versions), "judge_model": evidence.judge_model, "judge_timeout_seconds": evidence.judge_timeout_seconds, "judge_sdk_max_retries": evidence.judge_sdk_max_retries, "judge_temperature": evidence.judge_temperature, "ragas_run_config": evidence.ragas_run_config.model_dump(mode="json")}

def _assertion_scores(artifact, checkpoint_id: str, event_id: str) -> list[dict[str, Any]]:
    return [{"kind": o.kind, "passed": o.passed} for cp in artifact.assertions if (cp.checkpoint_id, cp.event_id) == (checkpoint_id, event_id) for o in cp.outcomes]

def _row_metadata(layout, scenario: dict[str, Any], checkpoint_id: str, event_id: str, evidence, summary: dict[str, Any]) -> dict[str, Any]:
    identity = layout.run.get("identity", {})
    return {"run_id": layout.plan.run_id, "scenario_id": scenario["scenario_id"], "checkpoint_id": checkpoint_id, "event_id": event_id, "tags": list(scenario["tags"]), "family": scenario["family"], "scope": summary["scope"], "dataset": _dataset_identity(layout.run), "code": _code_identity(layout.run), "generation": _generation_identity(layout.run), "judge": _judge_identity(layout.run), "retrieval_index": _index_identity(layout.run), "judge_attempt_model": identity.get("judge_attempt_model"), "judge_same_as_generation": identity.get("judge_same_as_generation"), "metric_identity": {m: _metric_identity(i) for m, i in evidence.items()}, "aggregation": summary["generation"]["aggregation"]}

def build_upload_payload(run_dir: Path, *, version_dir: Path | None = None, scope: str = "auto") -> tuple[dict[str, Any], dict[str, Any], Any]:
    layout = load_run(run_dir, version_dir)
    summary = build_summary(run_dir, version_dir=version_dir, scope=scope)
    _required(summary)
    dataset_identity = _dataset_identity(layout.run)
    dataset_name = f"fit-agent-generation-{dataset_identity['version']}-{dataset_identity['content_sha256'][:12]}"
    planned = {i.scenario_id for i in layout.plan.scenarios}
    rows = []
    for scenario_id, scenario in layout.dataset_scenarios.items():
        if scenario_id not in planned or (artifact := layout.aggregates[scenario_id].artifact) is None:
            continue
        for gen in artifact.generation:
            cp = gen.checkpoint
            if cp is None or gen.result is None:
                continue
            cid, link = gen.checkpoint_id, cp.checkpoint
            evidence = {i.metric: i for i in gen.evidence if i.checkpoint == link}
            statuses = [{"key": o.metric, "status": o.status} | ({"reason": o.reason} if o.reason is not None else {}) for o in gen.result.outcomes]
            scores = [{"key": o.metric, "score": round(o.score, 4)} for o in gen.result.outcomes if o.score is not None]
            applicability = [
                {k: item[k] for k in ("metric", "applicable", "reason")}
                for item in scenario["metric_applicability"]
                if item["checkpoint_id"] == cid and item["metric"] in GENERATION_METRICS
            ]
            rows.append({"row_id": str(uuid5(NAMESPACE_URL, f"{dataset_name}:{scenario_id}:{cid}")), "inputs": {"scenario_id": scenario_id, "checkpoint_id": cid, "event_id": gen.event_id, "user_input": cp.user_input.model_dump(mode="json") | {"message_sha256": sha256_text(cp.user_input.message)}, "model_input": {"items": [_context_item(i) for i in cp.model_input.items], "truncated": cp.model_input.truncated, "omitted_chars": cp.model_input.omitted_chars}}, "expected_outputs": {"reference": None if cp.reference is None else cp.reference.model_dump(mode="json"), "applicability": applicability, "assertions": _assertion_scores(artifact, cid, gen.event_id)}, "actual_outputs": {"answer": {"visible_text": cp.answer.visible_text, "structured_snapshot": cp.answer.structured_snapshot}, "metric_statuses": statuses}, "evaluation_scores": scores, "start_time": summary["run"]["started_at"], "end_time": summary["run"]["finished_at"], "run_name": f"{scenario_id}:{cid}", "run_metadata": _row_metadata(layout, scenario, cid, gen.event_id, evidence, summary)})
    _require(bool(rows), "没有可上传的生成检查点")
    experiment_scores = []
    for metric in GENERATION_METRICS:
        value = summary["generation"]["metrics"][metric]["mean_complete_only"]
        _require(value is not None, f"{metric} 缺少仅完整成功口径的汇总分数")
        experiment_scores.append({"key": metric, "score": round(value, 4)})
    metric_identity: dict[str, Any] = {}
    for agg in layout.aggregates.values():
        if agg.artifact is not None:
            for row in agg.artifact.generation:
                for item in row.evidence:
                    metric_identity.setdefault(item.metric, _metric_identity(item))
    payload = _sanitize_outbound({"dataset_name": dataset_name, "experiment_name": f"{summary['run_id']}-generation", "experiment_start_time": summary["run"]["started_at"], "experiment_end_time": summary["run"]["finished_at"], "experiment_metadata": {"upload_schema": PAYLOAD_SCHEMA, "source_sha256": source_digest(Path(run_dir)), "run_id": summary["run_id"], "scope": summary["scope"], "dataset": dataset_identity, "code": _code_identity(layout.run), "generation": _generation_identity(layout.run), "judge": _judge_identity(layout.run), "retrieval_index": _index_identity(layout.run), "judge_attempt_model": layout.run.get("identity", {}).get("judge_attempt_model"), "judge_same_as_generation": layout.run.get("identity", {}).get("judge_same_as_generation"), "aggregation": summary["generation"]["aggregation"], "coverage": summary["coverage"], "metric_identity": metric_identity}, "summary_experiment_scores": experiment_scores, "results": rows})
    payload["experiment_metadata"]["rows_sha256"] = sha256_text(_canonical(payload["results"]))
    assert_upload_whitelist(payload)
    return payload, summary, layout

def _walk_keys(value: Any):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk_keys(v)

def _walk_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for v in (value.values() if isinstance(value, dict) else value):
            yield from _walk_strings(v)

def assert_upload_whitelist(payload: dict[str, Any]) -> None:
    _require(not (forbidden := sorted(set(_walk_keys(payload)) & FORBIDDEN_KEYS)), f"上传 payload 包含禁止字段: {','.join(forbidden)}")
    text = _canonical(payload)
    _require((residue := _local_path_residue(text)) is None, f"上传 payload 包含本地路径: {residue}")
    if secret := os.environ.get("LANGSMITH_API_KEY"):
        _require(secret not in text, "上传 payload 包含 LangSmith 凭据")
    for marker in ("Bearer ", "Authorization:", "LANGSMITH_API_KEY"):
        _require(marker not in text, f"上传 payload 包含凭据标记: {marker}")

def source_digest(run_dir: Path) -> str:
    entries = []
    for name in ("run.json", "plan.json"):
        path = run_dir / name
        _require(path.is_file(), f"运行目录缺少 {name}")
        entries.append({"path": name, "sha256": _sha256_file(path)})
    for scenario in _read_json(run_dir / "plan.json")["scenarios"]:
        sid = scenario["scenario_id"]
        entries.extend({"path": f"{sid}/{name}", "sha256": _sha256_file(p)} for name in ARTIFACT_FILES if (p := run_dir / sid / name).is_file())
    return sha256_text(_canonical(entries))

def payload_digest(payload: dict[str, Any]) -> str:
    return sha256_text(_canonical(payload))

def _rounded_scores(scores: list[dict[str, Any]]) -> list[list[Any]]:
    return sorted([str(i["key"]), round(float(i["score"]), 6)] for i in scores)

def payload_expectation(payload: dict[str, Any]) -> dict[str, Any]:
    metadata = payload["experiment_metadata"]
    return {"rows": len(payload["results"]), "source_sha256": metadata["source_sha256"], "rows_sha256": metadata["rows_sha256"], "experiment_metadata": metadata, "summary_scores": _rounded_scores(payload["summary_experiment_scores"]), "examples": {row["row_id"]: {"inputs": sha256_text(_canonical(row["inputs"])), "expected_outputs": sha256_text(_canonical(row["expected_outputs"])), "actual_outputs": sha256_text(_canonical(row["actual_outputs"])), "scores": sha256_text(_canonical(_rounded_scores(row["evaluation_scores"]))), "run_metadata": sha256_text(_canonical(row["run_metadata"]))} for row in payload["results"]}}

def remote_snapshot(examples, runs, feedback, *, experiment_metadata: dict[str, Any], summary_feedback: Sequence[Any] = ()) -> dict[str, Any]:
    snapshot = {str(ex.id): {"inputs": sha256_text(_canonical(ex.inputs)), "expected_outputs": sha256_text(_canonical(ex.outputs))} for ex in examples}
    scores: dict[str, list[list[Any]]] = {}
    for item in feedback:
        scores.setdefault(str(item.run_id), []).append([str(item.key), round(float(item.score), 6)])
    for run in runs:
        if run.reference_example_id is None:
            raise UploadBlocked(f"远端运行缺少样例绑定: {run.id}")
        row = snapshot.setdefault(str(run.reference_example_id), {})
        if "actual_outputs" in row:
            raise UploadBlocked(f"远端样例绑定了多个根运行: {run.reference_example_id}")
        row["actual_outputs"] = sha256_text(_canonical(run.outputs))
        row["scores"] = sha256_text(_canonical(sorted(scores.get(str(run.id), []))))
        row["run_metadata"] = sha256_text(_canonical(run.metadata))
    return {"experiment_metadata": experiment_metadata, "summary_scores": sorted([str(i.key), round(float(i.score), 6)] for i in summary_feedback), "examples": snapshot}

def _metadata_mismatches(expected: dict[str, Any], actual: Any) -> list[str]:
    return ["<missing>"] if not isinstance(actual, dict) else sorted(k for k in set(expected) | set(actual) if expected.get(k) != actual.get(k))

def require_remote_matches(expectation: dict[str, Any], snapshot: dict[str, Any]) -> None:
    remote_meta = snapshot.get("experiment_metadata")
    for key in ("source_sha256", "rows_sha256"):
        _require(isinstance(remote_meta, dict) and remote_meta.get(key) == expectation[key], f"远端实验 {key} 与本地 payload 不一致")
    _require(not (bad := _metadata_mismatches(expectation["experiment_metadata"], remote_meta)), "远端实验元数据与本地 payload 不一致: " + ", ".join(bad[:3]))
    _require(snapshot.get("summary_scores") == expectation["summary_scores"], "远端实验汇总分数与本地 payload 不一致")
    expected_rows, actual_rows = expectation["examples"], snapshot.get("examples")
    _require(isinstance(actual_rows, dict), "远端回读缺少样例")
    missing, extra = sorted(set(expected_rows) - set(actual_rows)), sorted(set(actual_rows) - set(expected_rows))
    mismatched = sorted(f"{rid}/{f}" for rid, fs in expected_rows.items() for f, d in fs.items() if rid in actual_rows and actual_rows[rid].get(f) != d)
    _require(not (missing or extra or mismatched), f"远端回读与本地 payload 不一致: 缺少 {missing[:3]} 多余 {extra[:3]} 字段 {mismatched[:3]}")

def _remote_snapshot(client: Client, dataset_id: str, experiment_id: str, experiment_metadata: dict[str, Any]) -> dict[str, Any]:
    runs = list(client.list_runs(project_id=experiment_id, is_root=True))
    run_ids = [str(r.id) for r in runs]
    feedback = [item for start in range(0, len(run_ids), FEEDBACK_BATCH) for item in client.list_feedback(run_ids=run_ids[start : start + FEEDBACK_BATCH])]
    return remote_snapshot(list(client.list_examples(dataset_id=dataset_id)), runs, feedback, experiment_metadata=experiment_metadata, summary_feedback=list(client.list_feedback(session=experiment_id, level="session")))

def receipt_matches(receipt: dict[str, Any], source_sha256: str, payload_sha256: str) -> bool:
    return receipt.get("source_sha256") == source_sha256 and receipt.get("payload_sha256") == payload_sha256

pending_matches = receipt_matches

def resolve_pending(pending: dict[str, Any], remote: RemoteExperiment | None, *, rows: int) -> str:
    return "resubmit" if remote is None else ("conflict" if (remote.experiment_name, remote.dataset_name, remote.example_count, remote.run_count) != (pending.get("experiment_name"), pending.get("dataset_name"), rows, rows) else "recovered")

def _remote_from_project(client: Client, project, dataset_name: str, rows: int) -> RemoteExperiment:
    dataset_id = str(project.reference_dataset_id)
    dataset = client.read_dataset(dataset_id=dataset_id)
    _require(dataset.name == dataset_name, "远端数据集名称与 payload 不一致")
    _require(dataset.example_count == rows, f"远端样例数与 payload 不一致: {dataset.example_count} != {rows}")
    _require(project.run_count == rows, f"远端实验运行数与 payload 不一致: {project.run_count} != {rows}")
    return RemoteExperiment(str(project.id), project.name, dataset_id, dataset.name, dataset.example_count, project.run_count)

def verify_remote(client: Client, experiment_id: str, dataset_name: str, expectation: dict[str, Any]) -> RemoteExperiment:
    project = client.read_project(project_id=experiment_id, include_stats=True)
    remote = _remote_from_project(client, project, dataset_name, expectation["rows"])
    require_remote_matches(expectation, _remote_snapshot(client, remote.dataset_id, remote.experiment_id, project.metadata))
    return remote

def find_remote(client: Client, experiment_name: str, dataset_name: str, expectation: dict[str, Any]) -> RemoteExperiment | None:
    try:
        project = client.read_project(project_name=experiment_name, include_stats=True)
    except LangSmithNotFoundError:
        return None
    if project is None:
        return None
    remote = _remote_from_project(client, project, dataset_name, expectation["rows"])
    require_remote_matches(expectation, _remote_snapshot(client, remote.dataset_id, remote.experiment_id, project.metadata))
    return remote

def _receipt(remote: RemoteExperiment, source_sha256: str, payload_sha256: str, rows_sha256: str) -> dict[str, Any]:
    return {"schema": RECEIPT_SCHEMA, "source_sha256": source_sha256, "payload_sha256": payload_sha256, "rows_sha256": rows_sha256, "dataset_name": remote.dataset_name, "dataset_id": remote.dataset_id, "experiment_name": remote.experiment_name, "experiment_id": remote.experiment_id, "rows": remote.example_count, "remote_run_count": remote.run_count, "uploaded_at": datetime.now(UTC).isoformat()}

def _upload_status_dict(status: str, remote: RemoteExperiment, rows: int, source_sha256: str, payload_sha256: str, rows_sha256: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "experiment_id": remote.experiment_id, "dataset_id": remote.dataset_id, "rows": rows, "source_sha256": source_sha256, "payload_sha256": payload_sha256, "rows_sha256": rows_sha256, **extra}

def check_payload(run_dir: Path, *, version_dir: Path | None = None, scope: str = "auto") -> dict[str, Any]:
    payload, summary, _ = build_upload_payload(run_dir, version_dir=version_dir, scope=scope)
    path = Path(run_dir) / PAYLOAD_NAME
    _write_json(path, payload)
    return {"status": "offline_payload_checked", "network": "not_called", "source_sha256": source_digest(Path(run_dir)), "payload_sha256": payload_digest(payload), "rows_sha256": payload["experiment_metadata"]["rows_sha256"], "rows": len(payload["results"]), "dataset_name": payload["dataset_name"], "experiment_name": payload["experiment_name"], "effective_release": summary["release"]["effective"], "payload_path": str(path)}

def upload_payload(run_dir: Path, *, version_dir: Path | None = None, scope: str = "auto", client: Client | None = None) -> dict[str, Any]:
    _require(bool(os.environ.get("LANGSMITH_API_KEY")), "请在 backend/.env 配置 LANGSMITH_API_KEY")
    payload, summary, _ = build_upload_payload(run_dir, version_dir=version_dir, scope=scope)
    run_dir = Path(run_dir)
    source_sha256, payload_sha256 = source_digest(run_dir), payload_digest(payload)
    expectation = payload_expectation(payload)
    rows, receipt_path, pending_path = expectation["rows"], run_dir / RECEIPT_NAME, run_dir / PENDING_NAME
    client = client or Client(auto_batch_tracing=False)
    if receipt_path.exists():
        receipt = _read_json(receipt_path)
        _require(receipt_matches(receipt, source_sha256, payload_sha256), "上传回执与当前源文件或 payload 不一致")
        remote = verify_remote(client, receipt["experiment_id"], payload["dataset_name"], expectation)
        _require(receipt.get("experiment_name") == remote.experiment_name and receipt.get("dataset_id") == remote.dataset_id, "远端实验或数据集与上传回执不一致")
        return _upload_status_dict("verified_existing", remote, rows, source_sha256, payload_sha256, expectation["rows_sha256"])
    if pending_path.exists():
        pending = _read_json(pending_path)
        _require(pending_matches(pending, source_sha256, payload_sha256), "提交中断标记与当前源文件或 payload 不一致")
        remote = find_remote(client, payload["experiment_name"], payload["dataset_name"], expectation)
        decision = resolve_pending(pending, remote, rows=rows)
        if decision == "conflict":
            raise UploadBlocked("远端已提交的实验与当前 payload 不一致")
        if decision == "recovered":
            _write_json(receipt_path, _receipt(remote, source_sha256, payload_sha256, expectation["rows_sha256"]))
            pending_path.unlink()
            return _upload_status_dict("recovered_interrupted", remote, rows, source_sha256, payload_sha256, expectation["rows_sha256"])
    _write_json(pending_path, {"schema": PENDING_SCHEMA, "source_sha256": source_sha256, "payload_sha256": payload_sha256, "rows_sha256": expectation["rows_sha256"], "dataset_name": payload["dataset_name"], "experiment_name": payload["experiment_name"], "rows": rows, "started_at": datetime.now(UTC).isoformat()})
    response = client.request_with_retries("POST", "/datasets/upload-experiment", request_kwargs={"json": payload}, stop_after_attempt=1)
    response.raise_for_status()
    body = response.json()
    _require(bool(body.get("experiment", {}).get("id")) and bool(body.get("dataset", {}).get("id")), "LangSmith 未返回实验和数据集 ID")
    remote = verify_remote(client, body["experiment"]["id"], payload["dataset_name"], expectation)
    _write_json(receipt_path, _receipt(remote, source_sha256, payload_sha256, expectation["rows_sha256"]))
    pending_path.unlink()
    return _upload_status_dict("uploaded", remote, rows, source_sha256, payload_sha256, expectation["rows_sha256"], effective_release=summary["release"]["effective"])

class ExternalApplicabilityEntry(EvaluationContract):
    execution_sha256: Sha256
    checkpoint: EvidenceLink
    applicability: list[ExternalJudgeApplicability] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def validate_metrics(self) -> "ExternalApplicabilityEntry":
        metrics = [row.metric for row in self.applicability]
        if len(set(metrics)) != len(metrics) or set(metrics) != set(EXTERNAL_JUDGE_METRICS):
            raise ValueError("外部裁判适用性必须逐项且仅包含两个指标")
        return self

class ExternalApplicabilityApproval(EvaluationContract):
    status: Literal["approved"]
    reviewer: NonEmptyText
    reviewer_type: Literal["user"]
    reviewed_at: NonEmptyText
    comment: NonEmptyText | None = None
    content_sha256: Sha256
    decision_ref: NonEmptyText

class ExternalApplicabilityInput(EvaluationContract):
    schema_version: Literal["fit-agent-external-judge-applicability-1"]
    run_id: NonEmptyText
    dataset: DatasetIdentity
    entries: list[ExternalApplicabilityEntry] = Field(min_length=1)
    approval: ExternalApplicabilityApproval

    @model_validator(mode="after")
    def validate_entries(self) -> "ExternalApplicabilityInput":
        keys = [_checkpoint_key(e.checkpoint) for e in self.entries]
        if len(set(keys)) != len(keys):
            raise ValueError("外部裁判适用性检查点不能重复")
        return self

    def content_material(self) -> dict[str, Any]:
        entries = sorted(self.entries, key=lambda e: _checkpoint_key(e.checkpoint))
        return {"schema_version": self.schema_version, "run_id": self.run_id, "dataset": self.dataset.model_dump(mode="json"), "entries": [e.model_dump(mode="json") for e in entries]}

    def content_sha256(self) -> str:
        return sha256_text(_canonical(self.content_material()))

def _checkpoint_key(link: EvidenceLink) -> tuple[str, str, str]:
    return (link.scenario_id, link.event_id, link.checkpoint_id)

@dataclass(frozen=True)
class ExternalScenarioEvidence:
    scenario: dict[str, Any]
    example_id: str
    execution: ScenarioExecution
    record: ExternalScenarioScoring
    sample: dict[str, Any]
    root: Path

@dataclass(frozen=True)
class ExternalCheckpointEvidence:
    scenario: dict[str, Any]
    execution: ScenarioExecution
    record: ExternalScenarioScoring
    entry: GenerationCheckpointEvidence | None
    link: EvidenceLink
    readiness: ExternalScoringReadiness
    retrieval: tuple[SearchStageRecord, ...]

    @property
    def execution_sha256(self) -> str:
        return self.execution.execution_sha256

    @property
    def key(self) -> tuple[str, str, str]:
        return _checkpoint_key(self.link)

@dataclass(frozen=True)
class ExternalRunEvidence:
    run_dir: Path
    document: dict[str, Any]
    dataset: EvaluationDataset
    dataset_identity: DatasetIdentity
    run_id: str
    source_sha256: str
    scenarios: tuple[ExternalScenarioEvidence, ...]
    checkpoints: tuple[ExternalCheckpointEvidence, ...]

def external_dir(run_dir: Path) -> Path:
    return Path(run_dir) / EXTERNAL_DIR

def applicability_path(run_dir: Path) -> Path:
    return external_dir(run_dir) / APPLICABILITY_NAME

def applicability_review_path(run_dir: Path) -> Path:
    return external_dir(run_dir) / APPLICABILITY_REVIEW_NAME

def _evaluation_dataset_identity(dataset: EvaluationDataset) -> DatasetIdentity:
    return DatasetIdentity(**{k: dataset.identity()[k] for k in _DATASET_ID_KEYS})

def _document_dataset_identity(document: dict[str, Any]) -> DatasetIdentity:
    dataset = document.get("dataset")
    _require(isinstance(dataset, dict), "源运行缺少数据身份")
    try:
        return DatasetIdentity.model_validate({k: dataset.get(k) for k in _DATASET_ID_KEYS})
    except ValidationError as error:
        raise UploadBlocked("源运行数据身份无效") from error

def _scenario_event_ids(scenario: dict[str, Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for key in ("reference", "rubric", "assertions", "metric_applicability"):
        for row in scenario[key]:
            if mapping.setdefault(row["checkpoint_id"], row["event_id"]) != row["event_id"]:
                raise UploadBlocked(f"冻结场景检查点绑定了多个事件: {row['checkpoint_id']}")
    return mapping

def _external_scenario_evidence(
    run_dir: Path, run_id: str, dataset: EvaluationDataset, dataset_identity: DatasetIdentity,
    scenario: dict[str, Any], example_id: str, sample: dict[str, Any],
) -> ExternalScenarioEvidence:
    sid = scenario["scenario_id"]
    expected_root = run_dir / "scenarios" / example_id / sid
    _require(expected_root.resolve().is_relative_to(run_dir.resolve()), f"场景证据路径越界: {sid}")
    execution_path = expected_root / EXECUTION_FILENAME
    _require(execution_path.is_file(), f"场景执行证据缺失: {sid}")
    try:
        execution = load_execution(execution_path, expected_run_id=run_id, expected_scenario_id=sid, expected_dataset=dataset_identity, expected_scenario_sha256=frozen_scenario_sha256(scenario))
    except ExecutionIdentityError as error:
        raise UploadBlocked(f"场景执行身份校验失败（{sid}）: {error}") from error
    _require(execution.generation_metrics == scenario_plan(scenario).generation_metrics, f"执行生成指标与冻结场景不一致: {sid}")
    scoring_path = expected_root / EXTERNAL_SCORING_FILENAME
    _require(scoring_path.is_file(), f"外部评分证据缺失: {sid}")
    try:
        record = load_external_scoring(scoring_path, expected_execution_sha256=execution.execution_sha256)
    except (ExecutionIdentityError, ValueError) as error:
        raise UploadBlocked(f"外部评分身份校验失败（{sid}）: {error}") from error
    _require(record.run_id == run_id and record.scenario_id == sid, f"外部评分证据身份不一致: {sid}")
    try:
        recomputed = score_execution_external(execution, scenario["assertions"])
    except Exception as error:
        raise UploadBlocked(f"外部评分证据无法按生产逻辑复核（{sid}）: {type(error).__name__}: {error}") from error
    _require(record.model_dump(mode="json") == recomputed.model_dump(mode="json"), f"外部评分证据与执行结果不一致: {sid}")
    _require(sample.get("scoring_relative") == f"scenarios/{example_id}/{sid}/{EXTERNAL_SCORING_FILENAME}", f"运行样本评分路径与批准目录不一致: {sid}")
    _require(sample.get("scoring_sha256") == sha256_text(scoring_path.read_text(encoding="utf-8")), f"运行样本评分摘要与外部评分证据不一致: {sid}")
    _require(sample.get("execution_sha256") == execution.execution_sha256, f"运行样本执行摘要与执行证据不一致: {sid}")
    _require(sample.get("execution_status") == execution.status, f"运行样本执行状态与执行证据不一致: {sid}")
    try:
        sample_version = feedback_version(sample)
    except ScenarioSDKError as error:
        raise UploadBlocked(str(error)) from error
    _require(sample.get("scoring_mode") == "external" and sample_version == EXTERNAL_FEEDBACK_VERSION, f"运行样本不是外部评分协议: {sid}")
    return ExternalScenarioEvidence(scenario, example_id, execution, record, sample, expected_root)

def _checkpoint_retrieval_records(execution: ScenarioExecution, event_id: str, boundary: RequestBoundaryEvidence | None, event_positions: dict[str, int]) -> tuple[SearchStageRecord, ...]:
    if boundary is None:
        return tuple(r for r in execution.retrieval if r.event_id == event_id)
    req_pos = event_positions.get(event_id)
    _require(req_pos is not None, f"生成检查点事件不在场景中: {event_id}")
    visible_calls = {n.tool_call_id for n in boundary.tool_nodes}
    return tuple(r for r in execution.retrieval if r.tool_call_id in visible_calls and event_positions.get(r.event_id, req_pos + 1) <= req_pos)

def load_external_run(source: Path, dataset: EvaluationDataset) -> ExternalRunEvidence:
    run_dir = Path(source)
    _require(run_dir.is_dir(), f"源运行目录不存在: {run_dir}")
    sdk_path = run_dir / SDK_RUN_NAME
    _require(sdk_path.is_file(), f"源运行目录缺少 {SDK_RUN_NAME}")
    document = _read_json(sdk_path)
    _require(isinstance(document, dict), "运行摘要必须为对象")
    _require(document.get("schema") == SCENARIO_SDK_SCHEMA, "源运行摘要版本不受支持")
    try:
        scoring_mode, version = run_scoring_mode(document), feedback_version(document)
    except ScenarioSDKError as error:
        raise UploadBlocked(str(error)) from error
    _require(scoring_mode == "external", "源运行不是 external 评分模式")
    _require(version == EXTERNAL_FEEDBACK_VERSION, "源运行不是外部反馈协议版本")
    _require(document.get("protocol_version") == EXTERNAL_PROTOCOL_VERSION, "源运行外部协议版本不一致")
    _require(document.get("status") != "running", "源运行仍在进行，拒绝读取未终结证据")
    run_id = document.get("run_id")
    _require(isinstance(run_id, str) and bool(run_id), "运行摘要缺少 run_id")
    _require(run_dir.name == run_id, "源运行目录名称与 run_id 不一致")
    dataset_identity = _document_dataset_identity(document)
    _require(dataset_identity == _evaluation_dataset_identity(dataset), "源运行数据身份与当前数据集不一致")
    samples = document.get("samples")
    _require(isinstance(samples, list) and bool(samples), "运行摘要缺少样本")
    scope_ids = (document.get("sample_scope") or {}).get("scenario_ids")
    _require(isinstance(scope_ids, list) and bool(scope_ids), "运行摘要缺少场景范围")
    _require(len(set(scope_ids)) == len(scope_ids), "运行摘要场景范围重复")
    example_ids = document.get("example_ids")
    _require(isinstance(example_ids, dict), "运行摘要缺少样例身份")
    scenarios_by_id = {s["scenario_id"]: s for s in dataset.scenarios}
    _require(set(scope_ids) <= {str(k) for k in example_ids}, "运行摘要缺少场景范围内的样例身份")
    evidence_rows: list[ExternalScenarioEvidence] = []
    seen: set[str] = set()
    for sample in samples:
        _require(isinstance(sample, dict), "运行样本必须为对象")
        sid, eid = sample.get("scenario_id"), sample.get("example_id")
        _require(isinstance(sid, str) and isinstance(eid, str) and sid in scenarios_by_id, "运行样本引用未知场景")
        _require(sid not in seen, "运行样本场景重复")
        seen.add(sid)
        _require(example_ids.get(sid) == eid, f"运行样本样例身份不一致: {sid}")
        evidence_rows.append(_external_scenario_evidence(run_dir, run_id, dataset, dataset_identity, scenarios_by_id[sid], eid, sample))
    _require(seen == set(scope_ids), "运行样本未覆盖声明场景，拒绝缩小评分分母")
    scenarios = tuple(sorted(evidence_rows, key=lambda r: r.scenario["scenario_id"]))
    checkpoints: list[ExternalCheckpointEvidence] = []
    for row in scenarios:
        scenario, sid, execution, record = row.scenario, row.scenario["scenario_id"], row.execution, row.record
        entries = {e.checkpoint_id: e for e in execution.generation_checkpoints}
        readiness = {i.checkpoint_id: i for i in record.generation}
        planned = set(execution.generation_metrics)
        _require(set(entries) <= planned, f"执行存在计划外生成检查点: {sid}")
        _require(set(readiness) == planned, f"外部评分就绪记录与执行检查点不一致: {sid}")
        event_ids = _scenario_event_ids(scenario)
        event_positions = {e["event_id"]: i for i, e in enumerate(scenario["events"])}
        for cid in sorted(planned):
            entry, ready = entries.get(cid), readiness[cid]
            if entry is not None:
                event_id = entry.event_id
                link = EvidenceLink(run_id=run_id, scenario_id=sid, event_id=event_id, checkpoint_id=cid)
                if entry.checkpoint is not None:
                    _require(entry.checkpoint.checkpoint == link, f"生成检查点身份与执行证据不一致: {sid}/{cid}")
            else:
                event_id = ready.event_id or event_ids.get(cid)
                _require(event_id is not None, f"缺失生成检查点没有事件身份: {sid}/{cid}")
                link = EvidenceLink(run_id=run_id, scenario_id=sid, event_id=event_id, checkpoint_id=cid)
            retrieval = _checkpoint_retrieval_records(execution, event_id, None if entry is None else entry.request_boundary, event_positions)
            checkpoints.append(ExternalCheckpointEvidence(scenario, execution, record, entry, link, ready, retrieval))
    checkpoints.sort(key=lambda i: _checkpoint_key(i.link))
    digest_entries = [{"path": SDK_RUN_NAME, "sha256": _sha256_file(sdk_path)}] + [
        {"path": f"scenarios/{r.example_id}/{r.scenario['scenario_id']}/{name}", "sha256": _sha256_file(r.root / name)}
        for r in scenarios for name in (EXECUTION_FILENAME, EXTERNAL_SCORING_FILENAME)
    ]
    return ExternalRunEvidence(run_dir, document, dataset, dataset_identity, run_id, sha256_text(_canonical(digest_entries)), scenarios, tuple(checkpoints))

def _planned_reference(scenario: dict[str, Any], checkpoint_id: str) -> GenerationReference | None:
    try:
        return generation_reference(scenario, checkpoint_id)
    except StopIteration:
        return None

def _previous_applicability(scenario: dict[str, Any], checkpoint_id: str) -> list[MetricApplicability]:
    return [MetricApplicability(metric=r["metric"], applicable=r["applicable"], reason=r["reason"]) for r in scenario["metric_applicability"] if r["checkpoint_id"] == checkpoint_id and r["metric"] in GENERATION_METRICS]

def _evidence_state(checkpoint: ExternalCheckpointEvidence, approved: ExternalApplicabilityEntry | None) -> tuple[str, list[str]]:
    entry = checkpoint.entry
    if entry is None:
        return "missing", ["generation_checkpoint"]
    if entry.runner_error is not None:
        return "missing", ["generation_runner_error"]
    if entry.checkpoint is None:
        return "no_generation_evidence", ["generation_checkpoint"]
    missing = (["request_boundary"] if entry.request_boundary is None else []) + ([] if entry.checkpoint.answer.visible_text.strip() else ["answer"])
    if approved is not None and any(r.applicable for r in approved.applicability) and entry.checkpoint.reference is None:
        missing.append("reference")
    return ("ready" if not missing else "missing"), missing

def _classification(checkpoint: ExternalCheckpointEvidence, approved: ExternalApplicabilityEntry | None) -> str:
    if approved is not None and not any(r.applicable for r in approved.applicability):
        return "not_applicable"
    return "missing" if _evidence_state(checkpoint, approved)[0] != "ready" else ("pending_review" if approved is None else "uploadable")

def _coverage_ledger(evidence: ExternalRunEvidence, applicability: dict[tuple[str, str, str], ExternalApplicabilityEntry] | None) -> dict[str, Any]:
    counts = {"expected": len(evidence.checkpoints), "uploadable": 0, "missing": 0, "not_applicable": 0, "pending_review": 0}
    entries = []
    for cp in evidence.checkpoints:
        approved = None if applicability is None else applicability.get(cp.key)
        state, missing = _evidence_state(cp, approved)
        cls = _classification(cp, approved)
        counts[cls] += 1
        entries.append({"checkpoint": cp.link.model_dump(mode="json"), "execution_sha256": cp.execution_sha256, "classification": cls, "evidence_status": state, "evidence_missing": missing, "readiness": cp.readiness.model_dump(mode="json"), "approved_metrics": None if approved is None else [r.model_dump(mode="json") for r in approved.applicability]})
    scenario_rows = [{"scenario_id": sr.scenario["scenario_id"], "example_id": sr.example_id, "execution_status": sr.execution.status, "assertion_status": sr.record.assertion_status, "generation_scoring_status": sr.record.generation_scoring_status, "expected_generation_checkpoints": len(sr.execution.generation_metrics), "uploadable_generation_checkpoints": sum(1 for cp in evidence.checkpoints if cp.link.scenario_id == sr.scenario["scenario_id"] and _classification(cp, None if applicability is None else applicability.get(cp.key)) == "uploadable"), "incomplete": list(sr.record.incomplete), "run_error": sr.sample.get("run_error")} for sr in evidence.scenarios]
    return {"schema": EXTERNAL_LEDGER_SCHEMA, "run_id": evidence.run_id, "dataset": evidence.dataset_identity.model_dump(mode="json"), "source_sha256": evidence.source_sha256, "applicability_sha256": None if applicability is None else _external_applicability_sha256(evidence, applicability), "counts": counts, "entries": entries, "scenarios": scenario_rows}

def build_external_review(evidence: ExternalRunEvidence) -> dict[str, Any]:
    entries = []
    for cp in evidence.checkpoints:
        entry = cp.entry
        has_cp = entry is not None and entry.checkpoint is not None
        answer = entry.checkpoint.answer.model_dump(mode="json") if has_cp else None
        ctx = entry.checkpoint.model_input.items if has_cp else []
        retrieval = [{"tool_call_id": r.tool_call_id, "tool_name": EXTERNAL_RETRIEVAL_TOOL, "final_model_input": list(r.final_model_input), "rerank_mode": None if r.rerank is None else r.rerank.mode} for r in cp.retrieval]
        planned_ref = _planned_reference(cp.scenario, cp.link.checkpoint_id)
        question = entry.checkpoint.user_input.message if has_cp else cp.scenario["input"]["message"]
        entries.append({"checkpoint": cp.link.model_dump(mode="json"), "execution_sha256": cp.execution_sha256, "display": _checkpoint_display(cp.scenario, cp.link, question), "scenario": {"family": cp.scenario["family"], "tags": list(cp.scenario["tags"]), "message": cp.scenario["input"]["message"]}, "evidence": {"checkpoint_present": has_cp and entry.runner_error is None, "runner_error": None if entry is None else entry.runner_error, "answer_present": bool(answer is not None and answer["visible_text"].strip()), "request_boundary_present": entry is not None and entry.request_boundary is not None, "context_item_count": len(ctx), "tool_result_count": sum(1 for i in ctx if i.source == "tool_result"), "retrieval": retrieval, "readiness": cp.readiness.model_dump(mode="json")}, "reference": None if planned_ref is None else planned_ref.model_dump(mode="json"), "previous_applicability": [r.model_dump(mode="json") for r in _previous_applicability(cp.scenario, cp.link.checkpoint_id)], "metrics": [{"metric": m, "applicable": None, "reason": None} for m in EXTERNAL_JUDGE_METRICS]})
    return {"schema_version": EXTERNAL_APPLICABILITY_REVIEW_SCHEMA, "status": "draft_requires_user_approval", "run_id": evidence.run_id, "dataset": evidence.dataset_identity.model_dump(mode="json"), "source_sha256": evidence.source_sha256, "approval_schema": EXTERNAL_APPLICABILITY_SCHEMA, "generated_at": datetime.now(UTC).isoformat(), "entries": entries}

def load_external_applicability(evidence: ExternalRunEvidence) -> dict[tuple[str, str, str], ExternalApplicabilityEntry]:
    path = applicability_path(evidence.run_dir)
    _require(path.is_file(), f"缺少已批准的外部适用性输入文件: {path}")
    raw = _read_json(path)
    _require(isinstance(raw, dict), "外部适用性输入必须为对象")
    _require(raw.get("schema_version") != EXTERNAL_APPLICABILITY_REVIEW_SCHEMA, "待审阅清单不是已批准输入，禁止直接提交")
    try:
        parsed = ExternalApplicabilityInput.model_validate(raw)
    except ValidationError as error:
        d = error.errors()[0]
        raise UploadBlocked(f"外部适用性输入无法解析: {d['loc']}: {d['msg']}") from error
    _require(parsed.run_id == evidence.run_id, "外部适用性输入 run_id 与源运行不一致")
    _require(parsed.dataset == evidence.dataset_identity, "外部适用性输入数据身份与源运行不一致")
    expected_sha = parsed.content_sha256()
    _require(parsed.approval.content_sha256 == expected_sha, f"外部适用性批准摘要与当前条目不一致，approval.content_sha256 应为 {expected_sha}")
    expected = {cp.key: cp for cp in evidence.checkpoints}
    actual = {_checkpoint_key(e.checkpoint): e for e in parsed.entries}
    _require(not (unknown := sorted(set(actual) - set(expected))), f"外部适用性包含未知检查点: {unknown[:3]}")
    _require(not (missing := sorted(set(expected) - set(actual))), f"外部适用性缺少检查点: {missing[:3]}")
    for key, entry in actual.items():
        _require(entry.checkpoint == expected[key].link, f"外部适用性检查点身份冲突: {key}")
        _require(entry.execution_sha256 == expected[key].execution_sha256, f"外部适用性执行摘要冲突: {key}")
    return actual

def _context_within_boundary(items: Sequence[Any], boundary: RequestBoundaryEvidence) -> None:
    node_ids = {n.entry_id for n in boundary.nodes}
    tool_pairs = {(n.tool_call_id, n.tool_name) for n in boundary.tool_nodes}
    for item in items:
        if item.message_entry_id is not None:
            _require(item.message_entry_id in node_ids, "上下文条目不属于本次请求边界")
        if item.source == "tool_result":
            _require((item.tool_call_id, item.tool_name) in tool_pairs, "上下文工具结果不属于本次请求边界")

def _external_retrieval_evidence(checkpoint: ExternalCheckpointEvidence, boundary: RequestBoundaryEvidence, items: Sequence[Any]) -> tuple[list[ExternalJudgeRetrievalEvidence], list[dict[str, Any]]]:
    visible: dict[str, Any] = {}
    for item in items:
        if item.source == "tool_result":
            _require(item.tool_call_id not in visible, f"上下文包含重复工具结果: {item.tool_call_id}")
            visible[item.tool_call_id] = item
    errored = {n.tool_call_id for n in boundary.tool_nodes if n.is_error}
    event_positions = {e["event_id"]: i for i, e in enumerate(checkpoint.scenario["events"])}
    req_pos = event_positions.get(checkpoint.link.event_id)
    _require(req_pos is not None, f"检查点事件不在场景中: {checkpoint.link.event_id}")
    records: dict[str, SearchStageRecord] = {}
    for record in checkpoint.retrieval:
        _require(record.run_id == checkpoint.link.run_id and record.scenario_id == checkpoint.link.scenario_id, "检索记录身份不属于当前检查点")
        rec_pos = event_positions.get(record.event_id)
        _require(rec_pos is not None and rec_pos <= req_pos, "检索记录不属于当前请求之前的场景事件")
        _require(record.tool_call_id not in records, f"同一工具调用存在多条检索记录: {record.tool_call_id}")
        records[record.tool_call_id] = record
    for item in items:
        if item.source == "tool_result" and item.tool_name == EXTERNAL_RETRIEVAL_TOOL and item.tool_call_id not in errored:
            _require(item.tool_call_id in records, f"检索工具结果缺少检索证据: {item.tool_call_id}")
    evidence, audit = [], []
    boundary_tools = {(n.tool_call_id, n.tool_name) for n in boundary.tool_nodes}
    for tid in sorted(records):
        _require(tid not in errored, f"检索记录绑定到失败的工具调用: {tid}")
        if (item := visible.get(tid)) is None:
            continue
        _require(item.tool_name == EXTERNAL_RETRIEVAL_TOOL, f"检索记录对应的工具结果名称不一致: {tid}")
        _require((tid, item.tool_name) in boundary_tools, f"检索工具结果不在请求边界: {tid}")
        _require(not item.truncated, f"检索工具结果被裁剪，无法构造完整搜索证据: {tid}")
        record = records[tid]
        try:
            search = search_evidence_from_tool(item.content, tid)
            search.require_scored_consistency(record.final_model_input)
        except Exception as error:
            raise UploadBlocked(f"检索工具结果与检索证据不一致（{tid}）: {type(error).__name__}: {error}") from error
        _require(search.response_json == record.response_json, f"检索工具结果与检索证据响应不一致: {tid}")
        rerank = None
        if record.rerank is not None:
            rerank = record.rerank.model_dump(mode="json")
            rerank["identity"]["endpoint"] = sha256_text(record.rerank.identity.endpoint)
        evidence.append(ExternalJudgeRetrievalEvidence(tool_call_id=tid, tool_name=item.tool_name, search=search, rerank=rerank))
        audit.append({"tool_call_id": tid, "tool_name": item.tool_name, "event_id": record.event_id, "candidate_pool": list(record.candidate_pool), "final_model_input": list(record.final_model_input), "rerank_scores": [] if record.rerank is None else [r.model_dump(mode="json") for r in record.rerank.scored], "search_query": record.arguments})
    return evidence, audit

def build_external_projection(checkpoint: ExternalCheckpointEvidence, approved: ExternalApplicabilityEntry) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(checkpoint.entry is not None and checkpoint.entry.checkpoint is not None and checkpoint.entry.runner_error is None, f"检查点缺少可投影证据: {checkpoint.key}")
    source, boundary = checkpoint.entry.checkpoint, checkpoint.entry.request_boundary
    _require(boundary is not None, f"检查点缺少请求边界: {checkpoint.key}")
    _require(bool(source.answer.visible_text.strip()), f"检查点缺少真实回答: {checkpoint.key}")
    _context_within_boundary(source.model_input.items, boundary)
    retrieval, audit = _external_retrieval_evidence(checkpoint, boundary, source.model_input.items)
    if any(r.applicable for r in approved.applicability):
        _require(source.reference is not None, f"适用指标缺少参考事实与任务要求: {checkpoint.key}")
    upload = ExternalJudgeCheckpointUpload(
        schema_version=EXTERNAL_JUDGE_CHECKPOINT_SCHEMA_VERSION,
        metadata=ExternalJudgeMetadata(dataset=checkpoint.execution.dataset, checkpoint=checkpoint.link, execution_sha256=checkpoint.execution_sha256),
        inputs=ExternalJudgeCheckpointInputs(user_request=ExternalJudgeUserRequest(checkpoint=checkpoint.link, message=source.user_input.message, prior_messages=list(source.user_input.prior_messages))),
        outputs=ExternalJudgeCheckpointOutputs(answer=source.answer, context=ExternalJudgeContext(items=list(source.model_input.items), truncated=source.model_input.truncated, omitted_chars=source.model_input.omitted_chars, request_boundary=boundary, retrieval=retrieval)),
        reference_outputs=ExternalJudgeReferenceOutputs(reference=source.reference, applicability=list(approved.applicability)),
    )
    try:
        sanitized = ExternalJudgeCheckpointUpload.model_validate(_sanitize_outbound(upload.model_dump(mode="json"))).model_dump(mode="json")
    except ValidationError as error:
        d = error.errors()[0]
        raise UploadBlocked(f"脱敏后的检查点投影无法通过契约校验: {d['loc']}: {d['msg']}") from error
    _require(sanitized["metadata"]["dataset"] == checkpoint.execution.dataset.model_dump(mode="json"), f"投影数据身份不一致: {checkpoint.key}")
    _require(sanitized["metadata"]["execution_sha256"] == checkpoint.execution_sha256, f"投影执行摘要不一致: {checkpoint.key}")
    _require(sanitized["reference_outputs"]["applicability"] == [r.model_dump(mode="json") for r in approved.applicability], f"投影适用性与批准输入不一致: {checkpoint.key}")
    return sanitized, {"scenario_id": checkpoint.link.scenario_id, "event_id": checkpoint.link.event_id, "checkpoint_id": checkpoint.link.checkpoint_id, "execution_sha256": checkpoint.execution_sha256, "retrieval": _sanitize_outbound(audit)}

def _assert_external_upload_whitelist(payload: dict[str, Any]) -> None:
    probe = deepcopy(payload)
    for row in probe["rows"]:
        for item in row["upload"]["outputs"]["context"]["retrieval"]:
            if item["rerank"] is not None:
                identity = item["rerank"]["identity"]
                endpoint = identity.pop("endpoint")
                _require(isinstance(endpoint, str) and re.fullmatch(r"[0-9a-f]{64}", endpoint) is not None, "重排地址必须为 SHA-256 摘要")
                identity["endpoint_sha256"] = endpoint
    forbidden = sorted(set(_walk_keys(probe)) & FORBIDDEN_KEYS)
    _require(not forbidden, f"上传 payload 包含禁止字段: {','.join(forbidden)}")
    secrets = [s for v in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY") if (s := os.environ.get(v))]
    for text in _walk_strings(probe):
        for secret in secrets:
            _require(secret not in text, "上传 payload 包含 Langfuse 凭据")
        _require((residue := _local_path_residue(text)) is None, f"上传 payload 包含本地路径: {residue}")
        for marker in ("Bearer ", "Authorization:", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
            _require(marker not in text, f"上传 payload 包含凭据标记: {marker}")

def _row_id(link: EvidenceLink, execution_sha256: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"{EXTERNAL_REMOTE_PREFIX}:{link.run_id}:{link.scenario_id}:{link.event_id}:{link.checkpoint_id}:{execution_sha256}"))

def _external_applicability_sha256(evidence: ExternalRunEvidence, applicability: dict[tuple[str, str, str], ExternalApplicabilityEntry]) -> str:
    return sha256_text(_canonical({
        "schema_version": EXTERNAL_APPLICABILITY_SCHEMA, "run_id": evidence.run_id,
        "dataset": evidence.dataset_identity.model_dump(mode="json"),
        "entries": [applicability[k].model_dump(mode="json") for k in sorted(applicability)],
    }))

def build_external_payload(evidence: ExternalRunEvidence, applicability: dict[tuple[str, str, str], ExternalApplicabilityEntry]) -> tuple[dict[str, Any], dict[str, Any]]:
    ledger = _coverage_ledger(evidence, applicability)
    rows = []
    for cp in evidence.checkpoints:
        approved = applicability[cp.key]
        if _classification(cp, approved) != "uploadable":
            continue
        upload, audit = build_external_projection(cp, approved)
        rows.append({"row_id": _row_id(cp.link, cp.execution_sha256), "projection_sha256": sha256_text(_canonical(upload)), "dataset_input": _dataset_input(upload, cp.scenario, cp.link), "upload": upload, "audit": audit})
    _require(bool(rows), "没有可上传的外部检查点")
    rows.sort(key=lambda r: r["row_id"])
    app_sha = _external_applicability_sha256(evidence, applicability)
    payload = _sanitize_outbound({"schema": EXTERNAL_PAYLOAD_SCHEMA, "presentation_version": EXTERNAL_PRESENTATION_VERSION, "run_id": evidence.run_id, "dataset": evidence.dataset_identity.model_dump(mode="json"), "dataset_name": f"{EXTERNAL_REMOTE_PREFIX}-{evidence.run_id}-{app_sha[:12]}", "experiment_name": "", "source_sha256": evidence.source_sha256, "applicability_sha256": app_sha, "rows": rows, "coverage": ledger["counts"]})
    payload["rows_sha256"] = sha256_text(_canonical(payload["rows"]))
    payload["projections_sha256"] = sha256_text(_canonical([{"row_id": r["row_id"], "projection_sha256": r["projection_sha256"]} for r in payload["rows"]]))
    payload["experiment_name"] = f"{EXTERNAL_REMOTE_PREFIX}-{evidence.run_id}-{payload['projections_sha256'][:12]}"
    _assert_external_upload_whitelist(payload)
    return payload, ledger

def _external_documents(source: Path, dataset_dir: Path):
    load_dotenv(BACKEND / ".env", override=False)
    evidence = load_external_run(Path(source), load_for_evaluation(Path(dataset_dir)))
    applicability = load_external_applicability(evidence)
    payload, ledger = build_external_payload(evidence, applicability)
    return evidence, applicability, payload, ledger

def _write_payload_documents(run_dir: Path, payload: dict[str, Any], ledger: dict[str, Any]) -> tuple[Path, Path]:
    directory = external_dir(run_dir)
    payload_path, ledger_path = directory / EXTERNAL_PAYLOAD_NAME, directory / EXTERNAL_LEDGER_NAME
    _write_json(payload_path, payload)
    _write_json(ledger_path, ledger)
    return payload_path, ledger_path

def check_external_projection(source: Path, *, dataset_dir: Path = DEFAULT_VERSION_DIR) -> dict[str, Any]:
    evidence, _, payload, ledger = _external_documents(source, dataset_dir)
    payload_path, ledger_path = _write_payload_documents(evidence.run_dir, payload, ledger)
    return {"status": "offline_projection_checked", "network": "not_called", "run_id": evidence.run_id, "source_sha256": evidence.source_sha256, "applicability_sha256": payload["applicability_sha256"], "payload_sha256": payload_digest(payload), "rows_sha256": payload["rows_sha256"], "projections_sha256": payload["projections_sha256"], "rows": len(payload["rows"]), "coverage": payload["coverage"], "dataset_name": payload["dataset_name"], "experiment_name": payload["experiment_name"], "payload_path": str(payload_path), "ledger_path": str(ledger_path)}

def review_external_source(source: Path, *, dataset_dir: Path = DEFAULT_VERSION_DIR) -> dict[str, Any]:
    evidence = load_external_run(Path(source), load_for_evaluation(Path(dataset_dir)))
    review_path = applicability_review_path(evidence.run_dir)
    if review_path.is_file():
        existing = _read_json(review_path)
        _require(isinstance(existing, dict) and existing.get("run_id") == evidence.run_id and existing.get("source_sha256") == evidence.source_sha256, "已有适用性审阅清单来自其他源证据，拒绝覆盖")
        reused = True
    else:
        _write_json(review_path, build_external_review(evidence))
        reused = False
    ledger = _coverage_ledger(evidence, None)
    ledger_path = external_dir(evidence.run_dir) / EXTERNAL_LEDGER_NAME
    _write_json(ledger_path, ledger)
    return {"status": "review_ready", "network": "not_called", "reused": reused, "run_id": evidence.run_id, "source_sha256": evidence.source_sha256, "counts": ledger["counts"], "review_path": str(review_path), "ledger_path": str(ledger_path), "approval_path": str(applicability_path(evidence.run_dir))}

def _dataset_marker(payload: dict[str, Any]) -> dict[str, Any]:
    return {"schema": EXTERNAL_PAYLOAD_SCHEMA, "presentation_version": EXTERNAL_PRESENTATION_VERSION, **{k: payload[k] for k in ("run_id", "dataset", "source_sha256", "applicability_sha256", "rows_sha256", "projections_sha256")}, "example_count": len(payload["rows"])}

def _metric_metadata_key(metric: str) -> str:
    return f"{EXTERNAL_METRIC_METADATA_PREFIX}{metric}"

def _metric_flags(applicability: list[dict[str, Any]]) -> dict[str, str]:
    return {_metric_metadata_key(r["metric"]): ("applicable" if r["applicable"] else "not_applicable") for r in applicability}

def _example_metadata(payload: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    cp = row["upload"]["metadata"]["checkpoint"]
    return {"schema": EXTERNAL_PAYLOAD_SCHEMA, "presentation_version": EXTERNAL_PRESENTATION_VERSION, "row_id": row["row_id"], "dataset": payload["dataset"], "checkpoint": cp, **{k: cp[k] for k in ("run_id", "scenario_id", "event_id", "checkpoint_id")}, "display": row["dataset_input"]["display"], "execution_sha256": row["upload"]["metadata"]["execution_sha256"], "projection_sha256": row["projection_sha256"], **_metric_flags(row["upload"]["reference_outputs"]["applicability"])}

def _example_document(payload: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["row_id"], "input": row["dataset_input"], "expected_output": row["upload"]["reference_outputs"], "metadata": _example_metadata(payload, row)}

def _verify_metadata_subset(actual: Any, expected: dict[str, Any], allowed_extra: frozenset[str], label: str) -> None:
    _require(isinstance(actual, dict), f"远端 {label} 必须为对象")
    _require(not (unknown := set(actual) - set(expected) - set(allowed_extra)), f"远端 {label} 包含未知字段: {sorted(unknown)[:3]}")
    for k, v in expected.items():
        _require(actual.get(k) == v, f"远端 {label} 字段不符: {k}")

def _verify_example_document(expected: dict[str, Any], actual: Any) -> None:
    eid = expected["id"]
    _require(str(actual.id) == eid, f"远端样例 ID 不符: {eid}")
    _require(actual.input == expected["input"], f"远端样例 input 不符: {eid}")
    _require(actual.expected_output == expected["expected_output"], f"远端样例 expected_output 不符: {eid}")
    _verify_metadata_subset(actual.metadata, expected["metadata"], EXTERNAL_EXAMPLE_METADATA_EXTRA, f"样例 metadata: {eid}")

def _fetch_examples(client: Any, dataset_name: str) -> dict[str, Any]:
    return {str(ex.id): ex for ex in client.get_dataset(dataset_name).items}

def _verify_external_examples(payload: dict[str, Any], examples: dict[str, Any]) -> None:
    expected = {r["row_id"]: _example_document(payload, r) for r in payload["rows"]}
    _require(not (unexpected := sorted(set(examples) - set(expected))), f"远端检查点数据集包含未知样例: {unexpected[:3]}")
    _require(not (missing := sorted(set(expected) - set(examples))), f"远端检查点数据集缺少样例: {missing[:3]}")
    for eid, doc in expected.items():
        _verify_example_document(doc, examples[eid])

def _page_url(client: Any, project_id: str | None, suffix: str) -> str | None:
    base_url = getattr(client, "_base_url", None)
    return f"{str(base_url).rstrip('/')}/project/{project_id}/{suffix}" if (project_id and base_url) else None

def _dataset_page_url(client: Any, dataset: Any) -> str | None:
    return _page_url(client, getattr(dataset, "project_id", None), f"datasets/{dataset.id}")

def _experiment_page_url(client: Any, project_id: str | None, experiment_id: str) -> str | None:
    return _page_url(client, project_id, f"experiments/results?baseline={experiment_id}")

def _external_receipt_identity(receipt: dict[str, Any], payload: dict[str, Any], *, schema: str) -> None:
    _require(receipt.get("schema") == schema, "回执版本不受支持")
    expected = {**{k: payload[k] for k in ("run_id", "source_sha256", "applicability_sha256", "rows_sha256")}, "payload_sha256": payload_digest(payload)}
    _require(all(receipt.get(k) == v for k, v in expected.items()), "已有回执与当前提交身份不一致")

def _resolve_remote_dataset(client: Any, payload: dict[str, Any]) -> tuple[Any, bool]:
    name = payload["dataset_name"]
    try:
        return client.get_dataset(name), False
    except NotFoundError:
        pass
    client.create_dataset(name=name, description="Fit-Agent 外部裁判检查点；输入为用户请求，输出为参考要求与显式适用性。", metadata=_dataset_marker(payload))
    remote = client.get_dataset(name)
    _require(remote.name == name, "创建后未解析到唯一检查点数据集")
    return remote, True

def _verify_remote_dataset(client: Any, payload: dict[str, Any], dataset_id: str) -> Any:
    try:
        dataset = client.get_dataset(payload["dataset_name"])
    except NotFoundError as error:
        raise UploadBlocked("回执记录的检查点数据集在远端不存在，拒绝自动重建") from error
    _require(str(dataset.id) == dataset_id, "远端检查点数据集与回执身份不一致")
    _require(dataset.name == payload["dataset_name"], "远端检查点数据集名称与 payload 不一致")
    _verify_metadata_subset(dataset.metadata, _dataset_marker(payload), EXTERNAL_DATASET_METADATA_EXTRA, "检查点数据集 metadata")
    examples = _fetch_examples(client, payload["dataset_name"])
    _verify_external_examples(payload, examples)
    _require(len(examples) == len(payload["rows"]), "远端检查点数据集样例数与 payload 不一致")
    return dataset

def _short_question(question: str, limit: int = 120) -> str:
    text = " ".join(question.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"

def _checkpoint_display(scenario: dict[str, Any], link: EvidenceLink, question: str) -> dict[str, Any]:
    tags = [t for t in scenario["tags"] if t]
    family = scenario["family"]
    parts = [link.scenario_id] + ([family] if family else []) + (["/".join(tags)] if tags else [])
    label = " · ".join(parts)
    return {
        "title": f"{label} · {link.event_id}/{link.checkpoint_id} · {_short_question(question)}",
        "scenario_id": link.scenario_id, "scenario_label": label, "family": family, "tags": tags,
        "event_id": link.event_id, "checkpoint_id": link.checkpoint_id, "question": question,
    }

def _dataset_input(upload: dict[str, Any], scenario: dict[str, Any], link: EvidenceLink) -> dict[str, Any]:
    req = upload["inputs"]["user_request"]
    return {"display": _checkpoint_display(scenario, link, req["message"]), "user_request": {"message": req["message"], "prior_messages": list(req["prior_messages"])}}

def external_rule_filters(metric: str, dataset_id: str) -> list[dict[str, Any]]:
    return [
        {"type": "boolean", "column": EXTERNAL_OBSERVATION_SCOPE, "operator": "=", "value": True},
        {"type": "stringOptions", "column": "datasetId", "operator": "any of", "value": [dataset_id]},
        {"type": "stringObject", "column": "metadata", "key": _metric_metadata_key(metric), "operator": "=", "value": "applicable"},
    ]

def _web_judge_configuration(payload: dict[str, Any], dataset_id: str) -> dict[str, Any]:
    return {"ownership": "langfuse", "scope": {"dataset_id": dataset_id, "dataset_name": payload["dataset_name"], "observation_scope": EXTERNAL_OBSERVATION_SCOPE, "sampling": EXTERNAL_RULE_SAMPLING}, "evaluators": [{"metric": m, "evaluator_name": m, "score_name": m, "score_type": "NUMERIC", "value_range": [0.0, 1.0], "sampling": EXTERNAL_RULE_SAMPLING, "rule_filters": external_rule_filters(m, dataset_id), "system_prompt": JUDGE_COMMON_INSTRUCTIONS + JUDGE_SYSTEM_PROMPTS[m], "user_prompt": JUDGE_USER_PROMPT} for m in EXTERNAL_JUDGE_METRICS], "variable_mapping": EXPECTED_VARIABLE_MAPPING, "collection_guard": "每个适用检查点每指标恰好一条终态 score；不适用指标出现对应 score 按意外反馈阻断"}

def _receipt_common(payload: dict[str, Any], payload_sha256: str, dataset_id: str, schema: str) -> dict[str, Any]:
    return {"schema": schema, "presentation_version": EXTERNAL_PRESENTATION_VERSION, **{k: payload[k] for k in ("run_id", "dataset", "source_sha256", "applicability_sha256", "rows_sha256", "projections_sha256", "dataset_name")}, "payload_sha256": payload_sha256, "dataset_id": dataset_id}

def _sync_result(status: str, payload: dict[str, Any], dataset_id: str, dataset_url: str | None, payload_sha256: str, receipt_path: Path, payload_path: Path, ledger_path: Path) -> dict[str, Any]:
    return {"status": status, "dataset_name": payload["dataset_name"], "dataset_id": dataset_id, "dataset_url": dataset_url, "example_count": len(payload["rows"]), "payload_sha256": payload_sha256, "receipt_path": str(receipt_path), "payload_path": str(payload_path), "ledger_path": str(ledger_path)}

def sync_external_dataset(source: Path, *, dataset_dir: Path = DEFAULT_VERSION_DIR, client: Any | None = None) -> dict[str, Any]:
    load_dotenv(BACKEND / ".env", override=False)
    require_credentials()
    evidence, _, payload, ledger = _external_documents(source, dataset_dir)
    payload_path, ledger_path = _write_payload_documents(evidence.run_dir, payload, ledger)
    receipt_path = external_dir(evidence.run_dir) / EXTERNAL_DATASET_RECEIPT_NAME
    client = client or make_client()
    payload_sha256 = payload_digest(payload)
    if receipt_path.is_file():
        receipt = _read_json(receipt_path)
        _external_receipt_identity(receipt, payload, schema=EXTERNAL_DATASET_RECEIPT_SCHEMA)
        _require(receipt.get("web_judge") == _web_judge_configuration(payload, receipt["dataset_id"]), "已有数据集回执的网页裁判配置与当前投影不一致")
        _verify_remote_dataset(client, payload, receipt["dataset_id"])
        return _sync_result("verified_existing", payload, receipt["dataset_id"], receipt.get("dataset_url"), payload_sha256, receipt_path, payload_path, ledger_path)
    remote, created = _resolve_remote_dataset(client, payload)
    dataset_id = str(remote.id)
    _verify_metadata_subset(remote.metadata, _dataset_marker(payload), EXTERNAL_DATASET_METADATA_EXTRA, "检查点数据集 metadata")
    expected = {r["row_id"]: _example_document(payload, r) for r in payload["rows"]}
    existing = _fetch_examples(client, payload["dataset_name"])
    _require(not (unexpected := sorted(set(existing) - set(expected))), f"远端检查点数据集包含未知样例: {unexpected[:3]}")
    for eid, ex in existing.items():
        _verify_example_document(expected[eid], ex)
    for eid, doc in expected.items():
        if eid not in existing:
            client.create_dataset_item(dataset_name=payload["dataset_name"], id=doc["id"], input=doc["input"], expected_output=doc["expected_output"], metadata=doc["metadata"])
    _verify_external_examples(payload, _fetch_examples(client, payload["dataset_name"]))
    dataset_url = _dataset_page_url(client, remote)
    receipt = {**_receipt_common(payload, payload_sha256, dataset_id, EXTERNAL_DATASET_RECEIPT_SCHEMA), "dataset_url": dataset_url, "item_ids": [r["row_id"] for r in payload["rows"]], "example_count": len(payload["rows"]), "created": created, "web_judge": _web_judge_configuration(payload, dataset_id), "synced_at": datetime.now(UTC).isoformat()}
    _write_json(receipt_path, receipt)
    return _sync_result("created" if created else "reused", payload, dataset_id, dataset_url, payload_sha256, receipt_path, payload_path, ledger_path)

def _experiment_metadata(payload: dict[str, Any], dataset_id: str) -> dict[str, Any]:
    return {"schema": EXTERNAL_PAYLOAD_SCHEMA, "presentation_version": EXTERNAL_PRESENTATION_VERSION, "local_run_id": payload["run_id"], "dataset": payload["dataset"], "dataset_id": dataset_id, "dataset_name": payload["dataset_name"], "source_sha256": payload["source_sha256"], "payload_sha256": payload_digest(payload), "applicability_sha256": payload["applicability_sha256"], "rows_sha256": payload["rows_sha256"], "projections_sha256": payload["projections_sha256"], "external_scoring_status": "pending_collection", "coverage": payload["coverage"], "row_count": len(payload["rows"]), "generation_quality_scope": {"dataset_id": dataset_id, "observation_scope": EXTERNAL_OBSERVATION_SCOPE, "sampling": EXTERNAL_RULE_SAMPLING}}

def _list_remote_experiments(client: Any, *, from_start_time: datetime, experiment_id: str | None = None, name: str | None = None) -> list[Any]:
    return _paginate(lambda cursor: client.api.experiments.list(from_start_time=from_start_time, id=experiment_id, name=name, fields="core,metadata", cursor=cursor))

def _verify_experiment_project(client: Any, project_id: str, experiment_name: str, dataset_id: str, metadata: dict[str, Any], *, from_start_time: datetime) -> Any:
    matches = [e for e in _list_remote_experiments(client, from_start_time=from_start_time, experiment_id=project_id) if e.id == project_id]
    if not matches:
        raise UploadBlocked("回执记录的检查点实验在远端不存在，拒绝自动重提")
    _require(len(matches) == 1, "远端检查点实验身份不唯一，拒绝继续")
    exp = matches[0]
    _require(exp.name == experiment_name, "远端实验名称与提交身份不一致")
    _require(str(exp.dataset_id) == dataset_id, "远端实验绑定的数据集与提交身份不一致")
    remote_meta = exp.metadata or {}
    for k, v in metadata.items():
        _require(remote_meta.get(k) == v, f"远端实验 metadata 不符: {k}")
    return exp

def _find_remote_experiment(client: Any, experiment_name: str, *, from_start_time: datetime) -> Any | None:
    matches = [e for e in _list_remote_experiments(client, from_start_time=from_start_time, name=experiment_name) if e.name == experiment_name]
    _require(len(matches) <= 1, "远端存在多个同名检查点实验，拒绝继续")
    return matches[0] if matches else None

def _frozen_run_output(row: dict[str, Any]) -> dict[str, Any]:
    outputs = row["upload"]["outputs"]
    document = {"answer": outputs["answer"], "context": outputs["context"], "reference": row["upload"]["reference_outputs"]["reference"]}
    _assert_external_upload_whitelist({"rows": [{"upload": {"outputs": document}}]})
    return document

class _FrozenCheckpointTarget:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        for row in payload["rows"]:
            key = sha256_text(_canonical(row["dataset_input"]))
            _require(key not in self.rows, "检查点样例输入重复")
            self.rows[key] = row

    def __call__(self, *, item: Any) -> dict[str, Any]:
        inputs = item["input"] if isinstance(item, Mapping) else item.input
        row = self.rows.get(sha256_text(_canonical(inputs)))
        _require(row is not None, "外部裁判 target 只返回冻结检查点输出，未知输入被拒绝")
        return deepcopy(_frozen_run_output(row))

def _root_runs(client: Any, experiment_id: str, *, from_start_time: datetime) -> list[Any]:
    return _paginate(lambda cursor: client.api.experiments.list_items(from_start_time=from_start_time, experiment_id=experiment_id, fields="core,dataset,io", cursor=cursor))

def _verify_run_row(row: dict[str, Any], item: Any) -> None:
    rid = row["row_id"]
    _require(item.level != "ERROR", f"远端运行失败: {rid}")
    _require(item.input == row["dataset_input"], f"远端运行 inputs 与冻结样例不一致: {rid}")
    _require(item.output == _frozen_run_output(row), f"远端运行 outputs 与冻结回答/上下文不一致: {rid}")

def _collect_external_runs(payload: dict[str, Any], runs: Sequence[Any]) -> tuple[list[str], dict[str, str]]:
    expected = {r["row_id"]: r for r in payload["rows"]}
    by_example: dict[str, list[Any]] = {}
    for item in runs:
        _require(item.experiment_item_id is not None, f"实验条目缺少样例身份: {item.id}")
        by_example.setdefault(str(item.experiment_item_id), []).append(item)
    _require(not (unexpected := sorted(set(by_example) - set(expected))), f"远端实验包含未知样例: {unexpected[:3]}")
    mapping, missing = {}, []
    for rid, row in expected.items():
        matched = by_example.get(rid, [])
        _require(len(matched) <= 1, f"远端同一样例存在多个实验条目: {rid}")
        if not matched:
            missing.append(rid)
        else:
            _verify_run_row(row, matched[0])
            mapping[rid] = str(matched[0].trace_id)
    return missing, mapping

def _await_external_runs(client: Any, experiment_id: str, payload: dict[str, Any], *, from_start_time: datetime) -> dict[str, str]:
    deadline = time.monotonic() + EXTERNAL_REMOTE_VERIFY_TIMEOUT_SECONDS
    while True:
        missing, mapping = _collect_external_runs(payload, _root_runs(client, experiment_id, from_start_time=from_start_time))
        if not missing:
            return mapping
        if time.monotonic() >= deadline:
            raise UploadBlocked(f"远端检查点运行未在时限内齐备: {missing[:3]}")
        time.sleep(1.5)

def _read_dataset_receipt(run_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    path = external_dir(run_dir) / EXTERNAL_DATASET_RECEIPT_NAME
    _require(path.is_file(), "提交前必须先同步检查点数据集")
    receipt = _read_json(path)
    _external_receipt_identity(receipt, payload, schema=EXTERNAL_DATASET_RECEIPT_SCHEMA)
    return receipt

def _experiment_pending_document(payload: dict[str, Any], dataset_id: str, experiment_name: str, payload_sha256: str) -> dict[str, Any]:
    return {
        "schema": EXTERNAL_EXPERIMENT_PENDING_SCHEMA,
        **{k: payload[k] for k in ("run_id", "source_sha256", "applicability_sha256", "rows_sha256", "projections_sha256", "dataset_name")},
        "payload_sha256": payload_sha256, "dataset_id": dataset_id, "experiment_name": experiment_name,
        "started_at": datetime.now(UTC).isoformat(),
    }

def _run_external_experiment(client: Any, *, payload: dict[str, Any], experiment_name: str, metadata: dict[str, Any], dataset_id: str, missing: Sequence[str] | None, experiment_id: str | None = None) -> Any:
    examples = _fetch_examples(client, payload["dataset_name"])
    expected = {r["row_id"]: _example_document(payload, r) for r in payload["rows"]}
    selected_ids = [r["row_id"] for r in payload["rows"]] if missing is None else list(missing)
    selected = []
    for rid in selected_ids:
        _require(rid in examples, f"远端数据集缺少待提交样例: {rid}")
        _verify_example_document(expected[rid], examples[rid])
        selected.append(examples[rid])
    return client.run_experiment(
        name=experiment_name, run_name=experiment_name,
        description="Fit-Agent 外部裁判检查点实验；target 只回放冻结回答与上下文。",
        data=selected, task=_FrozenCheckpointTarget(payload), evaluators=[],
        max_concurrency=3, metadata=metadata, experiment_id=experiment_id,
    )

def _submit_result(
    status: str, payload: dict[str, Any], experiment_name: str, experiment_id: str, experiment_url: str | None,
    dataset_id: str, dataset_url: str | None, mapping: dict[str, str], coverage_complete: Any,
    receipt_path: Path, payload_path: Path, ledger_path: Path,
) -> dict[str, Any]:
    return {"status": status, "experiment_name": experiment_name, "experiment_id": experiment_id, "experiment_url": experiment_url, "dataset_name": payload["dataset_name"], "dataset_id": dataset_id, "dataset_url": dataset_url, "rows": len(payload["rows"]), "runs": mapping, "coverage": payload["coverage"], "coverage_complete": coverage_complete, "external_scoring_status": "pending_collection", "receipt_path": str(receipt_path), "payload_path": str(payload_path), "ledger_path": str(ledger_path)}

def submit_external_experiment(source: Path, *, dataset_dir: Path = DEFAULT_VERSION_DIR, confirm_cost: bool, client: Any | None = None) -> dict[str, Any]:
    load_dotenv(BACKEND / ".env", override=False)
    _require(confirm_cost, "提交外部裁判实验会触发 Langfuse 网页 Evaluator 的真实模型调用与费用，需传入 --confirm-external-judge-cost")
    require_credentials()
    evidence, _, payload, ledger = _external_documents(source, dataset_dir)
    payload_path, ledger_path = _write_payload_documents(evidence.run_dir, payload, ledger)
    run_dir = evidence.run_dir
    dataset_receipt = _read_dataset_receipt(run_dir, payload)
    payload_sha256, dataset_id = payload_digest(payload), dataset_receipt["dataset_id"]
    client = client or make_client()
    _require(dataset_receipt.get("web_judge") == _web_judge_configuration(payload, dataset_id), "数据集回执的网页裁判配置与当前投影不一致")
    dataset = _verify_remote_dataset(client, payload, dataset_id)
    started_at = datetime.fromisoformat(evidence.document["started_at"])
    experiment_name, metadata = payload["experiment_name"], _experiment_metadata(payload, dataset_id)
    receipt_path = external_dir(run_dir) / EXTERNAL_EXPERIMENT_RECEIPT_NAME
    if receipt_path.is_file():
        receipt = _read_json(receipt_path)
        _external_receipt_identity(receipt, payload, schema=EXTERNAL_EXPERIMENT_RECEIPT_SCHEMA)
        _require(receipt.get("web_judge") == _web_judge_configuration(payload, dataset_id), "已有实验回执的网页裁判配置与当前投影不一致")
        _verify_experiment_project(client, receipt["experiment_id"], experiment_name, dataset_id, metadata, from_start_time=started_at)
        missing, mapping = _collect_external_runs(payload, _root_runs(client, receipt["experiment_id"], from_start_time=started_at))
        _require(not missing, f"已有实验回执但远端运行不齐备: {missing[:3]}")
        return _submit_result("verified_existing", payload, receipt["experiment_name"], receipt["experiment_id"], receipt.get("experiment_url"), dataset_id, dataset_receipt.get("dataset_url"), mapping, receipt.get("coverage_complete"), receipt_path, payload_path, ledger_path)
    pending_path = external_dir(run_dir) / EXTERNAL_EXPERIMENT_PENDING_NAME
    if pending_path.is_file():
        _external_receipt_identity(_read_json(pending_path), payload, schema=EXTERNAL_EXPERIMENT_PENDING_SCHEMA)
    remote_exp = _find_remote_experiment(client, experiment_name, from_start_time=started_at)
    experiment_id = None if remote_exp is None else str(remote_exp.id)
    if experiment_id is not None:
        _verify_experiment_project(client, experiment_id, experiment_name, dataset_id, metadata, from_start_time=started_at)
    if not pending_path.is_file():
        _write_json(pending_path, _experiment_pending_document(payload, dataset_id, experiment_name, payload_sha256))
    if experiment_id is None:
        results = _run_external_experiment(client, payload=payload, experiment_name=experiment_name, metadata=metadata, dataset_id=dataset_id, missing=None)
        experiment_id, experiment_url = str(results.experiment_id), results.experiment_url
        mapping = _await_external_runs(client, experiment_id, payload, from_start_time=started_at)
    else:
        missing, mapping = _collect_external_runs(payload, _root_runs(client, experiment_id, from_start_time=started_at))
        if missing:
            results = _run_external_experiment(client, payload=payload, experiment_name=experiment_name, metadata=metadata, dataset_id=dataset_id, missing=missing, experiment_id=experiment_id)
            _require(str(results.experiment_id) == experiment_id, "补齐提交后的实验身份与既有实验不一致")
            mapping = _await_external_runs(client, experiment_id, payload, from_start_time=started_at)
        experiment_url = _experiment_page_url(client, getattr(dataset, "project_id", None), experiment_id)
    coverage_complete = ledger["counts"]["missing"] == 0
    receipt = {**_receipt_common(payload, payload_sha256, dataset_id, EXTERNAL_EXPERIMENT_RECEIPT_SCHEMA), "dataset_url": dataset_receipt.get("dataset_url"), "experiment_name": experiment_name, "experiment_id": experiment_id, "experiment_url": experiment_url, "item_ids": [r["row_id"] for r in payload["rows"]], "runs": mapping, "projections": {r["row_id"]: {"checkpoint": r["upload"]["metadata"]["checkpoint"], "execution_sha256": r["upload"]["metadata"]["execution_sha256"], "projection_sha256": r["projection_sha256"]} for r in payload["rows"]}, "coverage": payload["coverage"], "coverage_complete": coverage_complete, "external_scoring_status": "pending_collection", "web_judge": _web_judge_configuration(payload, dataset_id), "submitted_at": datetime.now(UTC).isoformat()}
    _write_json(receipt_path, receipt)
    if pending_path.is_file():
        pending_path.unlink()
    return _submit_result("submitted", payload, experiment_name, experiment_id, experiment_url, dataset_id, dataset_receipt.get("dataset_url"), mapping, coverage_complete, receipt_path, payload_path, ledger_path)

def _external_command(args: argparse.Namespace) -> dict[str, Any]:
    dispatch = {
        "external-review": lambda: review_external_source(args.source, dataset_dir=args.dataset),
        "external-project": lambda: check_external_projection(args.source, dataset_dir=args.dataset),
        "external-sync": lambda: sync_external_dataset(args.source, dataset_dir=args.dataset),
    }
    return dispatch[args.command]() if args.command in dispatch else submit_external_experiment(args.source, dataset_dir=args.dataset, confirm_cost=args.confirm_external_judge_cost)

def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="生成评测显式上传入口；外部裁判链路使用 Langfuse，默认命令不发起网络请求")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "upload"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--source", type=Path, required=True)
        cmd.add_argument("--dataset", type=Path, default=None)
        cmd.add_argument("--scope", choices=("auto", "formal", "validation"), default="auto")
    for name, help_text in (
        ("external-review", "校验外部执行证据并导出适用性审阅清单"),
        ("external-project", "构造并离线校验外部检查点 Langfuse 投影"),
        ("external-sync", "同步外部检查点数据集到 Langfuse，不触发评分"),
        ("external-submit", "提交外部检查点 Langfuse 实验并触发网页 Evaluator"),
    ):
        cmd = commands.add_parser(name, help=help_text)
        cmd.add_argument("--source", type=Path, required=True)
        cmd.add_argument("--dataset", type=Path, default=DEFAULT_VERSION_DIR)
        if name == "external-submit":
            cmd.add_argument("--confirm-external-judge-cost", action="store_true", help="确认提交后会由 Langfuse 网页 Evaluator 发起真实模型调用并产生费用")
    return parser.parse_args(argv)

def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.command.startswith("external-"):
        result = _external_command(args)
    elif args.command == "check":
        result = check_payload(args.source, version_dir=args.dataset, scope=args.scope)
    else:
        result = upload_payload(args.source, version_dir=args.dataset, scope=args.scope)
    print(json.dumps(result, ensure_ascii=False))
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (UploadBlocked, SummaryError) as error:
        raise SystemExit(str(error)) from None
