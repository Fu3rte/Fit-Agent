import asyncio
import json
import os
import sys
import time
from collections import defaultdict
from collections.abc import Collection, Mapping
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from langsmith import Client
from langsmith.schemas import Example
from langsmith.utils import LangSmithNotFoundError

from app.application.business import retrieval_text as rt
from app.application.business.retrieval_embedding import EmbeddingClient
from app.application.business.retrieval_index import MilvusConnection, RetrievalCorpus
from app.application.business.retrieval_search import HybridRetriever
from evaluation import retrieval_platform as rp
from evaluation import retrieval_support as support
from evaluation.contracts import RETRIEVAL_METRICS
from evaluation.dataset import (
    EvaluationDataset,
    load_for_evaluation,
    retrieval_corpus_identity,
)
from evaluation.retrieval_metrics import evaluate, require

_REEXPORTS = (
    "GROUPS", "PURPOSES", "REMOTE_SCORE_TOLERANCE", "RERANK_GROUP", "RUN_GROUPS",
    "ConcurrencyRecorder", "RpcRecorder", "_labels", "comparison_report", "expected_feedback",
    "expected_feedback_keys", "now", "parity_report", "require_reviewed_candidates",
    "review_evidence", "stable_example_id", "target_query", "EXPERIMENT_METADATA_KEYS",
    "MAX_CONCURRENCY", "NUM_REPETITIONS", "ObservedMilvus", "RetrievalTarget", "_group_failure",
    "_verify_metadata", "dataset_binding", "load_vectors", "retrieval_input",
    "select_formal_queries", "select_validation_queries", "unreviewed_in_pool",
    "validated_parameters", "write_group_evidence",
)
globals().update({k: getattr(rp, k) for k in _REEXPORTS})

SCHEMA = "fit-agent-retrieval-langsmith-1"
DATASET_MARKER = "fit-agent-retrieval-sdk-1"
DATASET_PREFIX = "fit-agent-retrieval-sdk"
DATASET_METADATA_EXTRA = frozenset({"runtime"})
EXAMPLE_METADATA_EXTRA = frozenset({"dataset_split"})
REMOTE_VERIFY_TIMEOUT_SECONDS = 30.0
SDK_ROOT = support.EVAL_ROOT.parent / "retrieval-langsmith"
DATASET_ROOT = SDK_ROOT / "datasets"
_MOD = sys.modules[__name__]

def dataset_name(dataset: EvaluationDataset) -> str:
    return rp.dataset_name(DATASET_PREFIX, dataset)

def sdk_code_identity() -> dict:
    return rp.sdk_code_identity(_MOD, "evaluation/langsmith_retrieval.py")

def example_rows(dataset: EvaluationDataset) -> list[dict]:
    return rp.example_rows(DATASET_PREFIX, dataset)

def dataset_marker(dataset: EvaluationDataset) -> dict:
    return rp.dataset_marker(DATASET_MARKER, dataset)

def receipt_path(name: str) -> Path:
    return rp.receipt_path(_MOD, name)

def _fetch_examples(client: Any, dataset_id: str) -> dict[str, Any]:
    return {str(ex.id): ex for ex in client.list_examples(dataset_id=dataset_id)}

def _resolve_dataset(client: Any, name: str, marker: dict) -> tuple[Any, str]:
    path = receipt_path(name)
    if path.is_file():
        receipt = support.load_document(path)
        if receipt.get("dataset_name") == name:
            try:
                remote = client.read_dataset(dataset_id=receipt["dataset_id"])
            except LangSmithNotFoundError:
                remote = None
            if remote is not None and remote.name == name:
                rp._verify_metadata(remote.metadata, marker, DATASET_METADATA_EXTRA, "数据集 metadata")
                return remote, "reused"
    matches = list(client.list_datasets(dataset_name=name))
    require(len(matches) <= 1, "远端存在多个同名数据集，拒绝继续")
    if matches:
        rp._verify_metadata(matches[0].metadata, marker, DATASET_METADATA_EXTRA, "数据集 metadata")
        return matches[0], "reused"
    client.create_dataset(name, description="Fit-Agent 批准检索查询集；稳定样例 ID 绑定数据版本与内容摘要。", metadata=marker)
    remote = client.read_dataset(dataset_name=name)
    require(remote.name == name, "创建后未解析到唯一数据集")
    rp._verify_metadata(remote.metadata, marker, DATASET_METADATA_EXTRA, "数据集 metadata")
    return remote, "created"

def _upload_examples(client: Any, _name: str, dataset_id: str, missing: list[dict]) -> None:
    if missing:
        client.create_examples(dataset_id=dataset_id, examples=missing, max_concurrency=3)

_ADAPTER = rp.RetrievalAdapter(
    label="LangSmith", schema=SCHEMA, dataset_marker=DATASET_MARKER, dataset_prefix=DATASET_PREFIX,
    dataset_metadata_extra=DATASET_METADATA_EXTRA, example_metadata_extra=EXAMPLE_METADATA_EXTRA,
    code_identity_key="evaluation/langsmith_retrieval.py", uses_dataset_id=True,
    output_attr="outputs", output_mismatch_label="outputs",
    example_input=lambda ex: ex.inputs, fetch_examples=_fetch_examples,
    resolve_dataset=lambda _m, c, n, mk: _resolve_dataset(c, n, mk),
    upload_examples=_upload_examples, is_langfuse=False,
)

def _verify_example(row: dict, example: Any) -> None:
    rp.verify_example(_ADAPTER, row, example)

def sync_dataset(client: Any, dataset: EvaluationDataset) -> dict:
    return rp.sync_rows(_MOD, _ADAPTER, client, name=dataset_name(dataset), rows=example_rows(dataset), marker=dataset_marker(dataset), validate_query_id_in_metadata=False, example_id_source="inputs", receipt_extra={"dataset": dataset.identity()})

def feedback_results(result) -> dict:
    if result.expect_empty:
        return {"results": [{"key": "false_return", "score": float(bool(result.false_return))}]}
    values = {metric.name: metric.value for metric in result.metrics}
    return {"results": [{"key": name, "score": float(values[name])} for name in RETRIEVAL_METRICS]}

def make_evaluator(group: str, dataset_identity: dict, reviewed: Mapping[str, Collection[str]]):
    async def evaluator(inputs, outputs, reference_outputs):
        return feedback_results(evaluate(rp.retrieval_input(inputs, outputs, reference_outputs, group=group, dataset_identity=dataset_identity, reviewed=reviewed)))

    return evaluator

def experiment_metadata(**kwargs) -> dict:
    return rp.experiment_metadata(DATASET_PREFIX, **kwargs)

def _load_examples(client: Any, dataset_id: str, rows: dict[str, dict], selected_ids: list[str]) -> list[Example]:
    return rp.load_remote_items(_ADAPTER, client, dataset_id, rows, selected_ids)

def verify_group(client: Any, *, group: str, dataset_identity: dict, reviewed: Mapping[str, Collection[str]], rows: dict[str, dict], selected_example_ids: list[str], experiment_id: str) -> tuple[list[dict], dict]:
    runs = list(client.list_runs(project_id=experiment_id, is_root=True))
    by_example: dict[str, list[Any]] = defaultdict(list)
    for run in runs:
        require(run.reference_example_id is not None, f"运行缺少样例身份: {run.id}")
        by_example[str(run.reference_example_id)].append(run)
    samples = []
    for eid in selected_example_ids:
        row, qid, matched = rows[eid], rows[eid]["inputs"]["query_id"], by_example.get(eid, [])
        if len(matched) != rp.NUM_REPETITIONS:
            samples.append({"query_id": qid, "example_id": eid, "status": "missing" if not matched else "duplicate_runs", "run_ids": [str(r.id) for r in matched], "error": f"期望 {rp.NUM_REPETITIONS} 次运行，实际 {len(matched)} 次"})
            continue
        run = matched[0]
        outputs = run.outputs
        times = {"run_start_time": run.start_time.isoformat() if run.start_time else None, "run_end_time": run.end_time.isoformat() if run.end_time else None}
        pool = outputs.get("candidate_pool") if isinstance(outputs, dict) else None
        unknown = rp.unreviewed_in_pool(reviewed, qid, pool) if isinstance(pool, list) else []
        if unknown:
            samples.append({"query_id": qid, "example_id": eid, "run_id": str(run.id), "status": "blocked_unreviewed_candidates", "outputs": outputs, "reference_outputs": row["outputs"], "unknown_candidates": unknown, "error": f"{qid} 存在未审阅候选: {', '.join(unknown)}", **times})
            continue
        if run.error:
            samples.append({"query_id": qid, "example_id": eid, "status": "failed", "run_id": str(run.id), "error": run.error})
            continue
        if not isinstance(outputs, dict):
            samples.append({"query_id": qid, "example_id": eid, "status": "failed", "run_id": str(run.id), "error": "运行缺少 outputs"})
            continue
        fb_rows = [item for item in client.list_feedback(run_ids=[str(run.id)]) if item.score is not None]
        try:
            require(len({item.key for item in fb_rows}) == len(fb_rows), f"反馈指标重复: {qid}")
            feedback = {item.key: float(item.score) for item in fb_rows}
            rp.verify_sample_feedback(group, row, outputs, dataset_identity, reviewed, feedback, len(fb_rows), qid, len({item.key for item in fb_rows}))
        except (KeyError, TypeError, ValueError) as exc:
            samples.append({"query_id": qid, "example_id": eid, "run_id": str(run.id), "status": "failed", "outputs": run.outputs, "reference_outputs": row["outputs"], "feedback": {item.key: item.score for item in fb_rows}, "error": f"{type(exc).__name__}: {exc}", **times})
            continue
        samples.append({"query_id": qid, "example_id": eid, "run_id": str(run.id), "status": "complete", "outputs": run.outputs, "reference_outputs": row["outputs"], "feedback": feedback, **times})
    return samples, rp.coverage_summary(selected_example_ids, len(runs), by_example, samples)

def verify_experiment_metadata(client: Any, experiment_id: str, expected: dict) -> None:
    remote = (client.read_project(project_id=experiment_id).extra or {}).get("metadata") or {}
    for key in rp.EXPERIMENT_METADATA_KEYS:
        if key in expected:
            require(remote.get(key) == expected[key], f"远端实验 metadata 不符: {key}")

async def verify_group_until_complete(client: Any, **kwargs) -> tuple[list[dict], dict]:
    deadline = time.monotonic() + REMOTE_VERIFY_TIMEOUT_SECONDS
    while True:
        samples, coverage = verify_group(client, **kwargs)
        if coverage["status"] == "complete" or coverage.get("unknown_candidates") or time.monotonic() >= deadline:
            return samples, coverage
        await asyncio.sleep(1.5)

async def run_group(client: Any, *, dataset: EvaluationDataset, receipt: dict, rows: dict[str, dict], selected: list[dict], group: str, run_id: str, purpose: str, identity: dict) -> dict:
    parameters, corpus = rp.validated_parameters(), RetrievalCorpus.load()
    require(dataset.corpus_sha256 == retrieval_corpus_identity(corpus), "评测语料快照与真实目录不一致")
    mappings, reviewed = rt.load_mappings(), dataset.reviewed_corpus_ids()
    vectors, vector_texts, _, vector_sha = rp.load_vectors(dataset, selected, corpus, group)
    selected_ids = [receipt["example_ids"][item["query_id"]] for item in selected]
    examples = _load_examples(client, receipt["dataset_id"], rows, selected_ids)
    metadata = experiment_metadata(run_id=run_id, group=group, purpose=purpose, dataset=dataset, parameters=parameters, collection="", index_manifest_sha256="", vector_identity_sha256=vector_sha, vector_required=group != "bm25", selected=selected, identity=identity)
    async with AsyncExitStack() as stack:
        db = await stack.enter_async_context(MilvusConnection.from_env())
        rerank_client, rerank_identity, rerank_public = await rp.open_rerank_if_needed(stack, group)
        if rerank_public is not None:
            metadata["rerank_identity"] = rerank_public
        retriever = await HybridRetriever.open(db, corpus, EmbeddingClient.from_env())
        collection, manifest_json = retriever.validation_identity()
        manifest, index_sha = json.loads(manifest_json), support.sha256_text(manifest_json)
        observed = rp.ObservedMilvus(db)
        target = rp.RetrievalTarget(group=group, db=observed, collection=collection, index_manifest_sha256=index_sha, corpus=corpus, mappings=mappings, parameters=parameters, vectors=vectors, vector_texts=vector_texts, vector_identity_sha256=vector_sha, dataset_identity=rp.dataset_binding(dataset), reviewed=reviewed, rerank_client=rerank_client, rerank_identity=rerank_identity)
        metadata.update(index_collection=collection, index_manifest_sha256=index_sha, index_build_id=manifest.get("build_id"), index_publisher=manifest.get("publisher"))
        results = await client.aevaluate(target.__call__, data=examples, evaluators=[make_evaluator(group, rp.dataset_binding(dataset), reviewed)], metadata=metadata, experiment_prefix=f"{run_id}-{group}-{purpose}", description=f"Fit-Agent {group} 检索实验（{purpose}）", max_concurrency=rp.MAX_CONCURRENCY, num_repetitions=rp.NUM_REPETITIONS, blocking=True, disable_evaluator_tracing=True)
        await results.wait()
        experiment_id = str(results.experiment_id)
        samples, coverage = await verify_group_until_complete(client, group=group, dataset_identity=rp.dataset_binding(dataset), reviewed=reviewed, rows=rows, selected_example_ids=selected_ids, experiment_id=experiment_id)
        verify_experiment_metadata(client, experiment_id, metadata)
        return rp.build_group_result(group=group, purpose=purpose, experiment_id=experiment_id, experiment_name=results.experiment_name, experiment_url=results.url, coverage=coverage, concurrency=target.recorder.report(), milvus_rpc=observed.report(), parameters=parameters, collection=collection, index_manifest_sha256=index_sha, build_id=manifest.get("build_id"), vector_identity_sha256=vector_sha, experiment_kind=metadata["experiment"], samples=samples, rerank_public=rerank_public, dataset=dataset, selected=selected, corpus=corpus)

async def run_experiments(args) -> None:
    require(bool(os.environ.get("LANGSMITH_API_KEY")), "缺少 LANGSMITH_API_KEY")
    dataset = load_for_evaluation(Path(args.dataset))
    selected = rp.select_validation_queries(dataset) if args.purpose == "validation" else rp.select_formal_queries(dataset)
    identity, client = sdk_code_identity(), Client(auto_batch_tracing=False)
    receipt = sync_dataset(client, dataset)
    rows = {row["id"]: row for row in example_rows(dataset)}
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    run_dir, document = rp.init_run_document(_MOD, _ADAPTER, run_id=run_id, purpose=args.purpose, dataset=dataset, receipt=receipt, selected=selected, identity=identity)
    failures = []
    for group in args.groups:
        try:
            result = await run_group(client, dataset=dataset, receipt=receipt, rows=rows, selected=selected, group=group, run_id=run_id, purpose=args.purpose, identity=identity)
        except Exception as exc:
            result = rp._group_failure(group, exc)
            failures.append(group)
        document["groups"][group] = result
        support.save_document(run_dir / "run.json", document)
        rp.write_group_evidence(run_dir, group, result.get("samples", []), result)
    rp.finish_run(run_dir, document, failures)

def _make_client() -> Client:
    require(bool(os.environ.get("LANGSMITH_API_KEY")), "缺少 LANGSMITH_API_KEY")
    return Client(auto_batch_tracing=False)

def sync_command(args) -> None:
    rp.sync_command(_MOD, _make_client, args)

def main() -> None:
    rp.main(_MOD, "LangSmith", is_async=True)

if __name__ == "__main__":
    rp.run_cli(_MOD, "LangSmith", is_async=True)
