import os
import sys
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from langfuse import Evaluation, Langfuse
from langfuse.api import NotFoundError

from app.model_config import ModelConfig
from evaluation import retrieval_support as support
from evaluation import scenario_platform as sp
from evaluation.dataset import EvaluationDataset
from evaluation.generation_scoring import JudgeConfig
from evaluation.scenarios import DEFAULT_JUDGE_TIMEOUT, RAGAS_PROTOCOL_VERSION

_REEXPORTS = (
    "ASSERTION_FEEDBACK_FIELDS", "BACKEND", "DATASET_METADATA_EXTRA", "EVALUATION_NAME",
    "EXAMPLE_METADATA_EXTRA", "EXECUTION_NAME", "EXTERNAL_EVALUATION_NAME", "EXTERNAL_FEEDBACK_FIELDS",
    "EXTERNAL_FEEDBACK_VERSION", "EXTERNAL_RUN_STATUS", "EXTERNAL_SCORING_NAME",
    "EXTERNAL_SCORING_STATE_NAME", "FEEDBACK_VERSION", "FEEDBACK_VERSION_FIELD",
    "LEGACY_FEEDBACK_VERSION", "MAX_CONCURRENCY", "NUM_REPETITIONS",
    "REMOTE_SCORE_TOLERANCE", "REMOTE_VERIFY_INTERVAL_SECONDS", "REMOTE_VERIFY_TIMEOUT_SECONDS",
    "REQUIRED_SCENARIOS", "SCORING_NAME", "SCORING_STATE_NAME", "SDK_RUN_NAME",
    "ScenarioConcurrencyRecorder", "ScenarioSDKError", "ScoringBlocked", "_checkpoint_rows", "_claim_state",
    "_finalize_sample", "_load_json", "_require", "_run_status", "_safe_relative", "_scenario_by_id",
    "_verify_metadata", "_write_group_evidence", "_write_json", "assertion_statistics", "asyncio",
    "checkpoint_records", "dataset_binding", "dataset_identity", "execution_summary", "expected_execution_path",
    "external_incomplete_items", "external_scenario_feedback", "feedback_field_set_matches",
    "feedback_fields", "feedback_required_fields", "feedback_version", "incomplete_items", "judge_config",
    "load_model_config",
    "now", "preflight_index", "resolve_inputs", "rows_by_scenario", "run_scoring_mode", "scenario_feedback",
    "scenario_record", "score_execution", "score_relative_path", "scoring_guard", "select_formal_scenarios",
    "select_validation_scenarios", "selection_records", "stable_example_id",
    "verify_existing_external_scoring", "verify_existing_scoring",
)
globals().update({k: getattr(sp, k) for k in _REEXPORTS})

SCHEMA = "fit-agent-scenario-langfuse-1"
DATASET_MARKER = "fit-agent-scenario-sdk-langfuse-1"
DATASET_PREFIX = "fit-agent-scenario-langfuse"
SDK_ROOT = support.EVAL_ROOT.parent / "scenario-langfuse"
DATASET_ROOT = SDK_ROOT / "datasets"
RUNS_ROOT = SDK_ROOT / "runs"
EXTERNAL_PROTOCOL_VERSION = "fit-agent-external-scenario-langfuse-protocol-1"
SCORING_PROTOCOLS: dict[str, str] = {"ragas": RAGAS_PROTOCOL_VERSION, "external": EXTERNAL_PROTOCOL_VERSION}
_MOD = sys.modules[__name__]

def dataset_name(dataset: EvaluationDataset) -> str:
    return sp.dataset_name(DATASET_PREFIX, dataset)

def make_client() -> Langfuse:
    client = Langfuse()
    sp._require(client.auth_check(), "Langfuse 凭据校验失败")
    return client

def require_credentials() -> None:
    sp._require(bool((os.environ.get("LANGFUSE_PUBLIC_KEY") or "").strip()), "缺少 LANGFUSE_PUBLIC_KEY")
    sp._require(bool((os.environ.get("LANGFUSE_SECRET_KEY") or "").strip()), "缺少 LANGFUSE_SECRET_KEY")

def scoring_protocol(scoring_mode: str) -> str:
    try:
        return SCORING_PROTOCOLS[scoring_mode]
    except KeyError as error:
        raise sp.ScenarioSDKError(f"未知 scoring_mode: {scoring_mode!r}") from error

def example_rows(dataset: EvaluationDataset) -> list[dict]:
    return sp.example_rows(DATASET_PREFIX, dataset)

def dataset_marker(dataset: EvaluationDataset) -> dict:
    return sp.dataset_marker(DATASET_MARKER, dataset)

def receipt_path(name: str) -> Path:
    return sp.receipt_path(_MOD, name)

def _fetch_examples(client: Any, dataset_name: str) -> dict[str, Any]:
    return {str(ex.id): ex for ex in client.get_dataset(dataset_name).items}

def _find_dataset(client: Any, name: str) -> Any | None:
    try:
        return client.get_dataset(name)
    except NotFoundError:
        return None

def _resolve_dataset(client: Any, name: str, marker: dict) -> tuple[Any, str]:
    path = receipt_path(name)
    if path.is_file() and sp._load_json(path).get("dataset_name") == name:
        remote = _find_dataset(client, name)
        if remote is not None and remote.name == name:
            sp._verify_metadata(remote.metadata, marker, sp.DATASET_METADATA_EXTRA, "数据集 metadata")
            return remote, "reused"
    remote = _find_dataset(client, name)
    if remote is not None:
        sp._require(remote.name == name, "远端同名数据集解析失败，拒绝继续")
        sp._verify_metadata(remote.metadata, marker, sp.DATASET_METADATA_EXTRA, "数据集 metadata")
        return remote, "reused"
    client.create_dataset(name=name, description="Fit-Agent 批准场景集；稳定样例 ID 绑定数据版本与场景摘要。", metadata=marker)
    remote = client.get_dataset(name)
    sp._require(remote.name == name, "创建后未解析到唯一数据集")
    sp._verify_metadata(remote.metadata, marker, sp.DATASET_METADATA_EXTRA, "数据集 metadata")
    return remote, "created"

def _upload_examples(client: Any, name: str, _dataset_id: str, missing: list[dict]) -> None:
    for row in missing:
        client.create_dataset_item(dataset_name=name, id=row["id"], input=row["inputs"], expected_output=row["outputs"], metadata=row["metadata"])

def _paginate(fetch: Any) -> list[Any]:
    rows, cursor = [], None
    while True:
        resp = fetch(cursor)
        rows.extend(resp.data)
        cursor = resp.meta.cursor
        if not cursor:
            return rows

def _list_experiments(client: Any, *, experiment_id: str, from_start_time: datetime, fields: str) -> list[Any]:
    return _paginate(lambda c: client.api.experiments.list(from_start_time=from_start_time, id=experiment_id, fields=fields, cursor=c))

def _list_experiment_items(client: Any, *, experiment_id: str, from_start_time: datetime) -> list[Any]:
    return _paginate(lambda c: client.api.experiments.list_items(from_start_time=from_start_time, experiment_id=experiment_id, fields="io", cursor=c))

def _list_experiment_scores(client: Any, *, experiment_id: str) -> list[Any]:
    return _paginate(lambda c: client.api.scores.get_many(experiment_id=experiment_id, fields="details,subject", limit=100, cursor=c))

def verify_experiment_metadata(client: Any, experiment_id: str, expected: dict, *, from_start_time: datetime) -> None:
    matches = [e for e in _list_experiments(client, experiment_id=experiment_id, from_start_time=from_start_time, fields="metadata") if e.id == experiment_id]
    sp._require(len(matches) == 1, "远端实验不存在或身份不唯一")
    sp._check_metadata_keys(matches[0].metadata or {}, expected)

def _score_trace_id(score: Any) -> str | None:
    subject = getattr(score, "subject", None)
    kind = getattr(subject, "kind", None)
    if kind == "trace":
        return subject.id
    return subject.trace_id if kind == "observation" else None

def _trace_feedback(by_trace: dict[str, list[Any]], trace_id: str) -> tuple[dict[str, float], int, int]:
    rows = by_trace.get(trace_id, [])
    feedback: dict[str, float] = {}
    non_numeric = 0
    for score in rows:
        value = score.value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            non_numeric += 1
            continue
        feedback[score.name] = float(value)
    return feedback, non_numeric, len(rows)

def _run_sample_error(item: Any) -> str | None:
    if item.level == "ERROR":
        return item.output if isinstance(item.output, str) else f"experiment item {item.id} marked ERROR"
    return None

def _run_times(item: Any) -> tuple[str | None, str | None]:
    return (item.start_time.isoformat() if item.start_time else None, item.end_time.isoformat() if item.end_time else None)

def _fetch_remote_runs(client: Any, *, experiment_id: str, from_start_time: datetime | None = None):
    sp._require(from_start_time is not None, "远端核验缺少 from_start_time")
    items = _list_experiment_items(client, experiment_id=experiment_id, from_start_time=from_start_time)
    scores = _list_experiment_scores(client, experiment_id=experiment_id)
    by_example: dict[str, list[Any]] = {}
    for item in items:
        sp._require(item.experiment_item_id is not None, f"实验条目缺少样例身份: {item.id}")
        by_example.setdefault(str(item.experiment_item_id), []).append(item)
    by_trace: dict[str, list[Any]] = {}
    unmapped: list[str] = []
    for score in scores:
        tid = _score_trace_id(score)
        if tid is None:
            unmapped.append(str(score.name))
        else:
            by_trace.setdefault(tid, []).append(score)
    return items, by_example, lambda item: _trace_feedback(by_trace, str(item.trace_id)), unmapped

def _run_remote_experiment(client: Any, *, run_id: str, purpose: str, examples: list[Any], target: Any, evaluator: Any, metadata: dict):
    async def _go():
        name = f"{run_id}-{purpose}"
        res = client.run_experiment(name=name, run_name=name, description=f"Fit-Agent 场景评测（{purpose}）", data=examples, task=target.__call__, evaluators=[evaluator], max_concurrency=sp.MAX_CONCURRENCY, metadata=metadata)
        return str(res.experiment_id), res.run_name, res.experiment_url
    return _go()

_ADAPTER = sp.ScenarioAdapter(
    label="Langfuse", schema=SCHEMA, dataset_marker=DATASET_MARKER, dataset_prefix=DATASET_PREFIX,
    judge_ownership="langfuse", default_scoring_mode="external",
    scoring_mode_help="external 只执行确定性断言并等待 Langfuse 外部评分（默认）；ragas 使用本地 Ragas 裁判，需显式指定",
    uses_dataset_id=False, output_attr="expected_output", output_mismatch_label="expected_output", ref_mismatch_label="expected_output",
    require_credentials=require_credentials, make_client=make_client,
    resolve_dataset=lambda _m, c, n, mk: _resolve_dataset(c, n, mk),
    fetch_examples=_fetch_examples, example_input=lambda ex: ex.input, upload_examples=_upload_examples,
    scoring_protocol=scoring_protocol, external_protocol_version=EXTERNAL_PROTOCOL_VERSION,
    format_feedback=lambda fb: [Evaluation(name=k, value=v) for k, v in fb.items()],
    verify_experiment_metadata=verify_experiment_metadata, fetch_remote_runs=_fetch_remote_runs,
    item_id=lambda i: str(i.trace_id), item_error=_run_sample_error, item_times=_run_times, item_output=lambda i: i.output,
    has_trace_id=True, has_unmapped_scores=True, check_non_numeric=True, check_evaluator_metadata=True,
    strict_ragas_feedback_fields=False, run_remote_experiment=_run_remote_experiment,
)

def _verify_example(row: dict, example: Any) -> None:
    sp.verify_example(_ADAPTER, row, example)

def sync_dataset(client: Any, dataset: EvaluationDataset) -> dict:
    return sp.sync_dataset(_MOD, _ADAPTER, client, dataset)

class ScenarioTarget:
    def __init__(self, *, dataset: EvaluationDataset, rows: dict[str, dict], run_id: str, run_dir: Path, model: ModelConfig) -> None:
        self.model, self.dataset, self.rows, self.run_id, self.run_dir = model, dataset, rows, run_id, run_dir
        self.recorder = sp.ScenarioConcurrencyRecorder()

    async def __call__(self, *, item: Any) -> dict:
        return await sp.run_target_inputs(self, item["input"] if isinstance(item, Mapping) else item.input)

def _evaluator_execution(*, inputs: Any, outputs: Any, reference_outputs: Any, metadata: Any, rows: dict[str, dict], run_id: str, binding: dict, expected_dataset: Any, run_dir: Path):
    return sp.validate_evaluator_execution(_ADAPTER, inputs=inputs, outputs=outputs, reference_outputs=reference_outputs, metadata=metadata, rows=rows, run_id=run_id, binding=binding, expected_dataset=expected_dataset, run_dir=run_dir)

def make_evaluator(*, dataset: EvaluationDataset, rows: dict[str, dict], run_id: str, run_dir: Path, judge: JudgeConfig | None, judge_timeout: float = DEFAULT_JUDGE_TIMEOUT, scoring_mode: str = "ragas"):
    sp._require(scoring_mode in ("ragas", "external"), "evaluator scoring_mode 非法")
    binding, expected_dataset = sp.dataset_binding(dataset), sp.dataset_identity(dataset)

    async def evaluator(*, input, output, expected_output, metadata):
        return await sp.evaluate_one(_MOD, _ADAPTER, inputs=input, outputs=output, reference_outputs=expected_output, metadata=metadata, rows=rows, run_id=run_id, binding=binding, expected_dataset=expected_dataset, run_dir=run_dir, judge=judge, judge_timeout=judge_timeout, scoring_mode=scoring_mode)

    return evaluator

def experiment_metadata(*, run_id: str, purpose: str, dataset: EvaluationDataset, selections: list[dict], model_identity: dict, judge: JudgeConfig | None, index_identity: dict, code: dict, scoring_mode: str = "ragas") -> dict:
    return sp.experiment_metadata(_MOD, _ADAPTER, run_id=run_id, purpose=purpose, dataset=dataset, selections=selections, model_identity=model_identity, judge=judge, index_identity=index_identity, code=code, scoring_mode=scoring_mode)

def verify_runs(client: Any, *, experiment_id: str, examples: list[Any], rows_by_example: dict[str, dict], run_dir: Path, scoring_mode: str = "ragas", from_start_time: datetime | None = None) -> tuple[list[dict], dict]:
    return sp.verify_runs(_ADAPTER, client, experiment_id=experiment_id, examples=examples, rows_by_example=rows_by_example, run_dir=run_dir, scoring_mode=scoring_mode, from_start_time=from_start_time)

def _verify_ragas_runs(items: list[Any], by_example: dict[str, list[Any]], by_trace: dict[str, list[Any]], unmapped_scores: list[str], *, examples: list[Any], rows_by_example: dict[str, dict], run_dir: Path) -> tuple[list[dict], dict]:
    adapter = sp.ScenarioAdapter(**{**_ADAPTER.__dict__, "fetch_remote_runs": lambda _c, **_kw: (items, by_example, lambda item: _trace_feedback(by_trace, str(item.trace_id)), unmapped_scores)})
    return sp.verify_runs(adapter, None, experiment_id="", examples=examples, rows_by_example=rows_by_example, run_dir=run_dir, scoring_mode="ragas")

def _verify_external_runs(items: list[Any], by_example: dict[str, list[Any]], by_trace: dict[str, list[Any]], unmapped_scores: list[str], *, examples: list[Any], rows_by_example: dict[str, dict], run_dir: Path) -> tuple[list[dict], dict]:
    adapter = sp.ScenarioAdapter(**{**_ADAPTER.__dict__, "fetch_remote_runs": lambda _c, **_kw: (items, by_example, lambda item: _trace_feedback(by_trace, str(item.trace_id)), unmapped_scores)})
    return sp.verify_runs(adapter, None, experiment_id="", examples=examples, rows_by_example=rows_by_example, run_dir=run_dir, scoring_mode="external")

async def verify_runs_until_complete(client: Any, **kwargs) -> tuple[list[dict], dict]:
    return await sp.verify_runs_until_complete(_MOD, client, **kwargs)

def finalize_run(run_dir: Path) -> dict:
    return sp.finalize_run(_ADAPTER, run_dir)

async def run_experiment(args) -> dict:
    return await sp.run_experiment(_MOD, _ADAPTER, args)

def sync_command(args) -> None:
    sp.sync_command(_MOD, _ADAPTER, args)

def finalize_command(args) -> None:
    sp.finalize_command(_MOD, args)

def main() -> None:
    sp.main(_MOD, _ADAPTER)

if __name__ == "__main__":
    sp.run_cli(_MOD, _ADAPTER)
