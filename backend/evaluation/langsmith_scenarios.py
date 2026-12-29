import os
import sys
from pathlib import Path
from typing import Any

from langsmith import Client
from langsmith.utils import LangSmithNotFoundError

from app.model_config import ModelConfig
from evaluation import retrieval_support as support
from evaluation import scenario_platform as sp
from evaluation.dataset import EvaluationDataset
from evaluation.generation_scoring import JudgeConfig
from evaluation.scenarios import (
    DEFAULT_JUDGE_TIMEOUT,
    EXTERNAL_PROTOCOL_VERSION,
    scoring_protocol,
)

_REEXPORTS = (
    "ASSERTION_FEEDBACK_FIELDS", "BACKEND", "DATASET_METADATA_EXTRA", "EVALUATION_NAME",
    "EXAMPLE_METADATA_EXTRA", "EXECUTION_NAME", "EXTERNAL_EVALUATION_NAME", "EXTERNAL_FEEDBACK_FIELDS",
    "EXTERNAL_FEEDBACK_VERSION", "EXTERNAL_RUN_STATUS", "EXTERNAL_SCORING_NAME",
    "EXTERNAL_SCORING_STATE_NAME", "FEEDBACK_VERSION", "FEEDBACK_VERSION_FIELD",
    "LEGACY_FEEDBACK_VERSION", "MAX_CONCURRENCY", "NUM_REPETITIONS",
    "REMOTE_SCORE_TOLERANCE", "REMOTE_VERIFY_TIMEOUT_SECONDS", "REQUIRED_SCENARIOS", "SCORING_NAME",
    "SCORING_STATE_NAME", "SDK_RUN_NAME", "ScenarioConcurrencyRecorder", "ScenarioSDKError", "ScoringBlocked",
    "_checkpoint_rows", "_claim_state", "_finalize_sample", "_load_json", "_require", "_run_status",
    "_safe_relative", "_scenario_by_id", "_verify_metadata", "_write_group_evidence", "_write_json",
    "assertion_statistics", "asyncio", "checkpoint_records", "dataset_binding", "dataset_identity", "execution_summary",
    "expected_execution_path", "external_incomplete_items", "external_scenario_feedback",
    "feedback_field_set_matches", "feedback_fields", "feedback_required_fields", "feedback_version",
    "incomplete_items", "judge_config", "load_model_config", "now", "preflight_index", "resolve_inputs", "rows_by_scenario",
    "run_scoring_mode", "scenario_feedback", "scenario_record", "score_execution", "score_relative_path",
    "scoring_guard", "select_formal_scenarios", "select_validation_scenarios", "selection_records",
    "stable_example_id", "verify_existing_external_scoring", "verify_existing_scoring",
)
globals().update({k: getattr(sp, k) for k in _REEXPORTS})

SCHEMA = "fit-agent-scenario-langsmith-1"
DATASET_MARKER = "fit-agent-scenario-sdk-1"
DATASET_PREFIX = "fit-agent-scenario-sdk"
SDK_ROOT = support.EVAL_ROOT.parent / "scenario-langsmith"
DATASET_ROOT = SDK_ROOT / "datasets"
RUNS_ROOT = SDK_ROOT / "runs"
_MOD = sys.modules[__name__]

def dataset_name(dataset: EvaluationDataset) -> str:
    return sp.dataset_name(DATASET_PREFIX, dataset)

def _require_credentials() -> None:
    sp._require(bool(os.environ.get("LANGSMITH_API_KEY")), "缺少 LANGSMITH_API_KEY")

def _make_client() -> Client:
    return Client(auto_batch_tracing=False)

def example_rows(dataset: EvaluationDataset) -> list[dict]:
    return sp.example_rows(DATASET_PREFIX, dataset)

def dataset_marker(dataset: EvaluationDataset) -> dict:
    return sp.dataset_marker(DATASET_MARKER, dataset)

def receipt_path(name: str) -> Path:
    return sp.receipt_path(_MOD, name)

def _fetch_examples(client: Any, dataset_id: str) -> dict[str, Any]:
    return {str(ex.id): ex for ex in client.list_examples(dataset_id=dataset_id)}

def _resolve_dataset(client: Any, name: str, marker: dict) -> tuple[Any, str]:
    path = receipt_path(name)
    if path.is_file():
        receipt = sp._load_json(path)
        if receipt.get("dataset_name") == name:
            try:
                remote = client.read_dataset(dataset_id=receipt["dataset_id"])
            except LangSmithNotFoundError:
                remote = None
            if remote is not None and remote.name == name:
                sp._verify_metadata(remote.metadata, marker, sp.DATASET_METADATA_EXTRA, "数据集 metadata")
                return remote, "reused"
    matches = list(client.list_datasets(dataset_name=name))
    sp._require(len(matches) <= 1, "远端存在多个同名数据集，拒绝继续")
    if matches:
        sp._verify_metadata(matches[0].metadata, marker, sp.DATASET_METADATA_EXTRA, "数据集 metadata")
        return matches[0], "reused"
    client.create_dataset(name, description="Fit-Agent 批准场景集；稳定样例 ID 绑定数据版本与场景摘要。", metadata=marker)
    remote = client.read_dataset(dataset_name=name)
    sp._require(remote.name == name, "创建后未解析到唯一数据集")
    sp._verify_metadata(remote.metadata, marker, sp.DATASET_METADATA_EXTRA, "数据集 metadata")
    return remote, "created"

def _upload_examples(client: Any, _name: str, dataset_id: str, missing: list[dict]) -> None:
    if missing:
        client.create_examples(dataset_id=dataset_id, examples=missing, max_concurrency=3)

def verify_experiment_metadata(client: Any, experiment_id: str, expected: dict) -> None:
    project = client.read_project(project_id=experiment_id)
    sp._check_metadata_keys((project.extra or {}).get("metadata") or {}, expected)

def _fetch_remote_runs(client: Any, *, experiment_id: str, from_start_time: Any = None):
    runs = list(client.list_runs(project_id=experiment_id, is_root=True))
    by_example: dict[str, list[Any]] = {}
    for run in runs:
        sp._require(run.reference_example_id is not None, f"运行缺少样例身份: {run.id}")
        by_example.setdefault(str(run.reference_example_id), []).append(run)

    def _load_fb(run: Any) -> tuple[dict[str, float], int, int]:
        rows = [item for item in client.list_feedback(run_ids=[str(run.id)]) if item.score is not None]
        return {item.key: float(item.score) for item in rows}, 0, len(rows)

    return runs, by_example, _load_fb, None

async def _run_remote_experiment(client: Any, *, run_id: str, purpose: str, examples: list[Any], target: Any, evaluator: Any, metadata: dict):
    res = await client.aevaluate(
        target.__call__, data=examples, evaluators=[evaluator], metadata=metadata,
        experiment_prefix=f"{run_id}-{purpose}", description=f"Fit-Agent 场景评测（{purpose}）",
        max_concurrency=sp.MAX_CONCURRENCY, num_repetitions=sp.NUM_REPETITIONS, blocking=True, disable_evaluator_tracing=True,
    )
    await res.wait()
    return str(res.experiment_id), res.experiment_name, res.url

_ADAPTER = sp.ScenarioAdapter(
    label="LangSmith", schema=SCHEMA, dataset_marker=DATASET_MARKER, dataset_prefix=DATASET_PREFIX,
    judge_ownership="langsmith", default_scoring_mode="ragas",
    scoring_mode_help="ragas 使用本地 Ragas 裁判；external 只执行确定性断言并等待 LangSmith 外部评分",
    uses_dataset_id=True, output_attr="outputs", output_mismatch_label="outputs", ref_mismatch_label="reference_outputs",
    require_credentials=_require_credentials, make_client=_make_client,
    resolve_dataset=lambda _m, c, n, mk: _resolve_dataset(c, n, mk),
    fetch_examples=_fetch_examples, example_input=lambda ex: ex.inputs, upload_examples=_upload_examples,
    scoring_protocol=scoring_protocol, external_protocol_version=EXTERNAL_PROTOCOL_VERSION,
    format_feedback=lambda fb: {"results": [{"key": k, "score": v} for k, v in fb.items()]},
    verify_experiment_metadata=verify_experiment_metadata, fetch_remote_runs=_fetch_remote_runs,
    item_id=lambda r: str(r.id), item_error=lambda r: r.error,
    item_times=lambda r: (r.start_time.isoformat() if r.start_time else None, r.end_time.isoformat() if r.end_time else None),
    item_output=lambda r: r.outputs,
    has_trace_id=False, has_unmapped_scores=False, check_non_numeric=False, check_evaluator_metadata=False,
    strict_ragas_feedback_fields=True, run_remote_experiment=_run_remote_experiment,
)

def _verify_example(row: dict, example: Any) -> None:
    sp.verify_example(_ADAPTER, row, example)

def sync_dataset(client: Any, dataset: EvaluationDataset) -> dict:
    return sp.sync_dataset(_MOD, _ADAPTER, client, dataset)

class ScenarioTarget:
    def __init__(self, *, dataset: EvaluationDataset, rows: dict[str, dict], run_id: str, run_dir: Path, model: ModelConfig) -> None:
        self.model, self.dataset, self.rows, self.run_id, self.run_dir = model, dataset, rows, run_id, run_dir
        self.recorder = sp.ScenarioConcurrencyRecorder()

    async def __call__(self, inputs: dict) -> dict:
        return await sp.run_target_inputs(self, inputs)

def _evaluator_execution(*, inputs: Any, outputs: Any, reference_outputs: Any, rows: dict[str, dict], run_id: str, binding: dict, expected_dataset: Any, run_dir: Path):
    return sp.validate_evaluator_execution(_ADAPTER, inputs=inputs, outputs=outputs, reference_outputs=reference_outputs, rows=rows, run_id=run_id, binding=binding, expected_dataset=expected_dataset, run_dir=run_dir)

def make_evaluator(*, dataset: EvaluationDataset, rows: dict[str, dict], run_id: str, run_dir: Path, judge: JudgeConfig | None, judge_timeout: float = DEFAULT_JUDGE_TIMEOUT, scoring_mode: str = "ragas"):
    sp._require(scoring_mode in ("ragas", "external"), "evaluator scoring_mode 非法")
    binding, expected_dataset = sp.dataset_binding(dataset), sp.dataset_identity(dataset)

    async def evaluator(inputs, outputs, reference_outputs):
        return await sp.evaluate_one(_MOD, _ADAPTER, inputs=inputs, outputs=outputs, reference_outputs=reference_outputs, rows=rows, run_id=run_id, binding=binding, expected_dataset=expected_dataset, run_dir=run_dir, judge=judge, judge_timeout=judge_timeout, scoring_mode=scoring_mode)

    return evaluator

def experiment_metadata(*, run_id: str, purpose: str, dataset: EvaluationDataset, selections: list[dict], model_identity: dict, judge: JudgeConfig | None, index_identity: dict, code: dict, scoring_mode: str = "ragas") -> dict:
    return sp.experiment_metadata(_MOD, _ADAPTER, run_id=run_id, purpose=purpose, dataset=dataset, selections=selections, model_identity=model_identity, judge=judge, index_identity=index_identity, code=code, scoring_mode=scoring_mode)

def verify_runs(client: Any, *, experiment_id: str, examples: list[Any], rows_by_example: dict[str, dict], run_dir: Path, scoring_mode: str = "ragas") -> tuple[list[dict], dict]:
    return sp.verify_runs(_ADAPTER, client, experiment_id=experiment_id, examples=examples, rows_by_example=rows_by_example, run_dir=run_dir, scoring_mode=scoring_mode)

def _verify_external_runs(client: Any, *, experiment_id: str, examples: list[Any], rows_by_example: dict[str, dict], run_dir: Path) -> tuple[list[dict], dict]:
    return sp.verify_runs(_ADAPTER, client, experiment_id=experiment_id, examples=examples, rows_by_example=rows_by_example, run_dir=run_dir, scoring_mode="external")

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
