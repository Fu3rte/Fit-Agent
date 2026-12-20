import asyncio
import json
import math
import os
import random
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from langfuse import Evaluation, Langfuse
from langfuse.api.commons.types.observation_level import ObservationLevel
from langfuse.api.core.api_error import ApiError

from app.application.business import retrieval_text as rt
from app.application.business.retrieval_embedding import EmbeddingClient
from app.application.business.retrieval_index import MilvusConnection, RetrievalCorpus
from app.application.business.retrieval_search import HybridRetriever
from evaluation import retrieval_platform as rp
from evaluation import retrieval_support as support
from evaluation.dataset import (
    EvaluationDataset,
    load_for_evaluation,
    retrieval_corpus_identity,
)
from evaluation.retrieval_metrics import evaluate, require

_REEXPORTS = (
    "GROUPS", "PURPOSES", "RERANK_GROUP", "RUN_GROUPS", "ConcurrencyRecorder", "RpcRecorder",
    "_labels", "comparison_report", "expected_feedback", "expected_feedback_keys", "now",
    "parity_report", "require_reviewed_candidates", "review_evidence", "stable_example_id",
    "target_query", "EXPERIMENT_METADATA_KEYS", "MAX_CONCURRENCY", "NUM_REPETITIONS", "REMOTE_SCORE_TOLERANCE",
    "ObservedMilvus", "RetrievalTarget", "_group_failure", "_verify_metadata", "dataset_binding",
    "feedback_scores", "load_vectors", "retrieval_input", "select_formal_queries",
    "select_validation_queries", "unreviewed_in_pool", "validated_parameters", "write_group_evidence",
)
globals().update({k: getattr(rp, k) for k in _REEXPORTS})

SCHEMA = "fit-agent-retrieval-langfuse-1"
PENDING_SCHEMA = "fit-agent-retrieval-langfuse-pending-1"
DATASET_MARKER = "fit-agent-retrieval-sdk-langfuse-1"
DATASET_PREFIX = "fit-agent-retrieval-sdk-langfuse"
DATASET_METADATA_EXTRA = frozenset()
EXAMPLE_METADATA_EXTRA = frozenset()
REMOTE_VERIFY_TIMEOUT_SECONDS = 120.0
REMOTE_VERIFY_POLL_SECONDS = 1.5
SDK_ROOT = support.EVAL_ROOT.parent / "retrieval-langfuse"
DATASET_ROOT = SDK_ROOT / "datasets"
_MOD = sys.modules[__name__]

def dataset_name(dataset: EvaluationDataset) -> str:
    return rp.dataset_name(DATASET_PREFIX, dataset)

def sdk_code_identity() -> dict:
    return rp.sdk_code_identity(_MOD, "evaluation/langfuse_retrieval.py")

def example_rows(dataset: EvaluationDataset) -> list[dict]:
    return rp.example_rows(DATASET_PREFIX, dataset)

def dataset_marker(dataset: EvaluationDataset) -> dict:
    return rp.dataset_marker(DATASET_MARKER, dataset)

def receipt_path(name: str) -> Path:
    return rp.receipt_path(_MOD, name)

def _get_dataset(client: Any, name: str):
    try:
        return client.get_dataset(name)
    except ApiError as error:
        if error.status_code == 404:
            return None
        raise

def _fetch_examples(client: Any, name: str) -> dict[str, Any]:
    return {str(item.id): item for item in client.get_dataset(name).items}

def _resolve_dataset(client: Any, name: str, marker: dict) -> tuple[Any, str]:
    path = receipt_path(name)
    if path.is_file():
        receipt = support.load_document(path)
        if receipt.get("dataset_name") == name:
            remote = _get_dataset(client, name)
            if remote is not None and remote.name == name and str(remote.id) == receipt["dataset_id"]:
                rp._verify_metadata(remote.metadata, marker, DATASET_METADATA_EXTRA, "数据集 metadata")
                return remote, "reused"
    remote = _get_dataset(client, name)
    if remote is not None:
        rp._verify_metadata(remote.metadata, marker, DATASET_METADATA_EXTRA, "数据集 metadata")
        return remote, "reused"
    client.create_dataset(name=name, description="Fit-Agent 批准检索查询集；稳定样例 ID 绑定数据版本与内容摘要。", metadata=marker)
    remote = _get_dataset(client, name)
    require(remote is not None and remote.name == name, "创建后未解析到唯一数据集")
    rp._verify_metadata(remote.metadata, marker, DATASET_METADATA_EXTRA, "数据集 metadata")
    return remote, "created"

def _upload_examples(client: Any, name: str, _dataset_id: str, missing: list[dict]) -> None:
    for row in missing:
        client.create_dataset_item(dataset_name=name, id=row["id"], input=row["inputs"], expected_output=row["outputs"], metadata=row["metadata"])

_ADAPTER = rp.RetrievalAdapter(
    label="Langfuse", schema=SCHEMA, dataset_marker=DATASET_MARKER, dataset_prefix=DATASET_PREFIX,
    dataset_metadata_extra=DATASET_METADATA_EXTRA, example_metadata_extra=EXAMPLE_METADATA_EXTRA,
    code_identity_key="evaluation/langfuse_retrieval.py", uses_dataset_id=False,
    output_attr="expected_output", output_mismatch_label="expected_output",
    example_input=lambda ex: ex.input, fetch_examples=_fetch_examples,
    resolve_dataset=lambda _m, c, n, mk: _resolve_dataset(c, n, mk),
    upload_examples=_upload_examples, is_langfuse=True,
)

def _verify_example(row: dict, example: Any) -> None:
    rp.verify_example(_ADAPTER, row, example)

def sync_rows(client: Any, *, name: str, rows: list[dict], marker: dict, description: str = "Fit-Agent 批准检索查询集；稳定样例 ID 绑定数据版本与内容摘要。", receipt_extra: dict | None = None) -> dict:
    return rp.sync_rows(_MOD, _ADAPTER, client, name=name, rows=rows, marker=marker, validate_query_id_in_metadata=True, example_id_source="metadata", receipt_extra=receipt_extra)

def sync_dataset(client: Any, dataset: EvaluationDataset) -> dict:
    return sync_rows(client, name=dataset_name(dataset), rows=example_rows(dataset), marker=dataset_marker(dataset), receipt_extra={"dataset": dataset.identity()})

def make_evaluator(group: str, dataset_identity: dict, reviewed: Mapping[str, Collection[str]]):
    async def evaluator(*, input, output, expected_output, metadata, **kwargs):
        item = rp.retrieval_input(input, output, expected_output, group=group, dataset_identity=dataset_identity, reviewed=reviewed)
        return [Evaluation(name=name, value=value) for name, value in rp.feedback_scores(evaluate(item)).items()]

    return evaluator

class RetrievalEngine:
    def __init__(self, *, group: str, corpus: RetrievalCorpus, mappings: dict, parameters: dict, vectors: dict[str, list[float]], vector_texts: dict[str, str], vector_identity_sha256: str, dataset_identity: dict, reviewed: Mapping[str, Collection[str]]) -> None:
        self.group, self.corpus, self.mappings, self.parameters = group, corpus, mappings, parameters
        self.vectors, self.vector_texts, self.vector_identity_sha256 = vectors, vector_texts, vector_identity_sha256
        self.dataset_identity, self.reviewed = dataset_identity, reviewed
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._opened, self._terminal = threading.Event(), threading.Event()
        self._stop: asyncio.Event | None = None
        self._failure: BaseException | None = None
        self._startup_failed = False
        self.target: rp.RetrievalTarget | None = None
        self.observed: rp.ObservedMilvus | None = None
        self.collection: str | None = None
        self.index_manifest_sha256: str | None = None
        self.manifest: dict | None = None
        self.rerank_public: dict | None = None

    def open(self) -> None:
        require(self._thread is None, "检索引擎重复打开")
        self._thread = threading.Thread(target=lambda: asyncio.run(self._engine_main()), name="fit-agent-retrieval-engine")
        self._thread.start()
        self._opened.wait()
        if self._failure is not None:
            self._startup_failed, failure = True, self._failure
            self._thread.join()
            self._thread = None
            raise failure

    async def _engine_main(self) -> None:
        self._stop = asyncio.Event()
        try:
            async with AsyncExitStack() as stack:
                await self._open(stack)
                self._opened.set()
                await self._stop.wait()
        except BaseException as exc:
            self._failure = exc
            raise
        finally:
            self._opened.set()
            self._terminal.set()

    async def _open(self, stack: AsyncExitStack) -> None:
        db = await stack.enter_async_context(MilvusConnection.from_env())
        rerank_client, rerank_identity, self.rerank_public = await rp.open_rerank_if_needed(stack, self.group)
        retriever = await HybridRetriever.open(db, self.corpus, EmbeddingClient.from_env())
        collection, manifest_json = retriever.validation_identity()
        self.collection, self.manifest, self.index_manifest_sha256 = collection, json.loads(manifest_json), support.sha256_text(manifest_json)
        self.observed = rp.ObservedMilvus(db)
        self.target = rp.RetrievalTarget(group=self.group, db=self.observed, collection=collection, index_manifest_sha256=self.index_manifest_sha256, corpus=self.corpus, mappings=self.mappings, parameters=self.parameters, vectors=self.vectors, vector_texts=self.vector_texts, vector_identity_sha256=self.vector_identity_sha256, dataset_identity=self.dataset_identity, reviewed=self.reviewed, rerank_client=rerank_client, rerank_identity=rerank_identity)
        self._loop = asyncio.get_running_loop()

    def execute(self, inputs: dict) -> dict:
        require(self._loop is not None and self.target is not None, "检索引擎未打开")
        return asyncio.run_coroutine_threadsafe(self.target(inputs), self._loop).result()

    def close(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._thread = None
        if not self._terminal.is_set():
            asyncio.run_coroutine_threadsafe(self._stop_setter(), self._loop).result()
        thread.join()
        if not self._startup_failed and self._failure is not None:
            raise self._failure

    async def _stop_setter(self) -> None:
        self._stop.set()

def make_task(engine: RetrievalEngine):
    async def task(*, item, **kwargs):
        return await asyncio.to_thread(engine.execute, item["input"] if isinstance(item, dict) else item.input)

    return task

def experiment_metadata(**kwargs) -> dict:
    return rp.experiment_metadata(DATASET_PREFIX, **kwargs)

def _load_items(client: Any, name: str, rows: dict[str, dict], selected_ids: list[str]) -> list[Any]:
    return rp.load_remote_items(_ADAPTER, client, name, rows, selected_ids)

def _paginate(fetch: Any) -> list[Any]:
    rows, cursor = [], None
    while True:
        response = fetch(cursor)
        rows.extend(response.data)
        cursor = response.meta.cursor
        if not cursor:
            return rows

def _list_experiment_items(client: Any, experiment_id: str, from_start_time) -> list:
    return _paginate(lambda c: client.api.experiments.list_items(from_start_time=from_start_time, experiment_id=experiment_id, fields="io,scores,itemMetadata", limit=100, cursor=c))

def _list_experiments(client: Any, *, from_start_time, name: str, dataset_id: str) -> list:
    return _paginate(lambda c: client.api.experiments.list(from_start_time=from_start_time, name=name, dataset_id=dataset_id, fields="core", limit=100, cursor=c))

def _item_scores(item: Any) -> dict[str, float]:
    return {score.name: float(score.value) for score in item.scores or [] if not isinstance(getattr(score, "value", None), bool) and isinstance(getattr(score, "value", None), (int, float))}

def verify_group(client: Any, *, group: str, dataset_identity: dict, reviewed: Mapping[str, Collection[str]], rows: dict[str, dict], selected_example_ids: list[str], experiment_id: str, from_start_time) -> tuple[list[dict], dict]:
    items = _list_experiment_items(client, experiment_id, from_start_time)
    by_example: dict[str, list[Any]] = defaultdict(list)
    for item in items:
        by_example[str(item.experiment_item_id)].append(item)
    samples = []
    for eid in selected_example_ids:
        row, qid, matched = rows[eid], rows[eid]["inputs"]["query_id"], by_example.get(eid, [])
        if len(matched) != rp.NUM_REPETITIONS:
            samples.append({"query_id": qid, "example_id": eid, "status": "missing" if not matched else "duplicate_items", "trace_ids": [i.trace_id for i in matched], "error": f"期望 {rp.NUM_REPETITIONS} 条实验条目，实际 {len(matched)} 条"})
            continue
        item = matched[0]
        outputs = item.output
        times = {"run_start_time": item.start_time.isoformat() if item.start_time else None, "run_end_time": item.end_time.isoformat() if item.end_time else None}
        if item.level == ObservationLevel.ERROR:
            samples.append({"query_id": qid, "example_id": eid, "trace_id": item.trace_id, "status": "failed", "error": outputs if isinstance(outputs, str) else "实验条目标记为 ERROR"})
            continue
        if isinstance(outputs, str) and outputs.lstrip().startswith("{"):
            outputs = json.loads(outputs)
        pool = outputs.get("candidate_pool") if isinstance(outputs, dict) else None
        unknown = rp.unreviewed_in_pool(reviewed, qid, pool) if isinstance(pool, list) else []
        if unknown:
            samples.append({"query_id": qid, "example_id": eid, "trace_id": item.trace_id, "status": "blocked_unreviewed_candidates", "outputs": outputs, "reference_outputs": row["outputs"], "unknown_candidates": unknown, "error": f"{qid} 存在未审阅候选: {', '.join(unknown)}", **times})
            continue
        if not isinstance(outputs, dict):
            samples.append({"query_id": qid, "example_id": eid, "trace_id": item.trace_id, "status": "failed", "error": "实验条目缺少 outputs"})
            continue
        feedback = _item_scores(item)
        try:
            rp.verify_sample_feedback(group, row, outputs, dataset_identity, reviewed, feedback, len(item.scores or []), qid, len(feedback))
        except (KeyError, TypeError, ValueError) as exc:
            samples.append({"query_id": qid, "example_id": eid, "trace_id": item.trace_id, "status": "failed", "outputs": outputs, "reference_outputs": row["outputs"], "feedback": feedback, "error": f"{type(exc).__name__}: {exc}", **times})
            continue
        samples.append({"query_id": qid, "example_id": eid, "trace_id": item.trace_id, "status": "complete", "outputs": outputs, "reference_outputs": row["outputs"], "feedback": feedback, **times})
    return samples, rp.coverage_summary(selected_example_ids, len(items), by_example, samples)

def read_experiment(client: Any, experiment_id: str, from_start_time) -> Any:
    matched = [item for item in client.api.experiments.list(from_start_time=from_start_time, id=experiment_id, fields="metadata").data if item.id == experiment_id]
    require(len(matched) == 1, "远端实验不存在或不唯一")
    return matched[0]

def _flatten_metadata(prefix: str, value: Any) -> list[tuple[str, Any]]:
    if isinstance(value, Mapping):
        return [(prefix, {})] if not value else [pair for k, v in value.items() for pair in _flatten_metadata(f"{prefix}.{k}", v)]
    return [(prefix, value)]

def _flattened_leaf_matches(actual: Any, expected: Any) -> bool:
    if isinstance(expected, bool):
        return (actual is expected) if isinstance(actual, bool) else (actual == ("true" if expected else "false") if isinstance(actual, str) else False)
    if isinstance(expected, int):
        return False if isinstance(actual, bool) else (actual == expected if isinstance(actual, int) else (actual == str(expected) if isinstance(actual, str) else False))
    if isinstance(expected, float):
        if isinstance(actual, bool):
            return False
        if isinstance(actual, (int, float)):
            return actual == expected
        if isinstance(actual, str):
            allowed = {str(expected)} | ({str(int(expected))} if math.isfinite(expected) and expected.is_integer() else set())
            return actual in allowed
        return False
    if isinstance(expected, (list, tuple)):
        return True if actual == expected else (actual == json.dumps(list(expected), separators=(",", ":"), ensure_ascii=False) if isinstance(actual, str) else False)
    return actual == expected

def verify_experiment_metadata(client: Any, experiment_id: str, expected: dict, from_start_time) -> None:
    metadata = read_experiment(client, experiment_id, from_start_time).metadata or {}
    for key in rp.EXPERIMENT_METADATA_KEYS:
        if key not in expected:
            continue
        expected_value = expected[key]
        if isinstance(expected_value, Mapping) and key in metadata:
            require(isinstance(metadata[key], Mapping) and metadata[key] == expected_value, f"远端实验 metadata 不符: {key}")
            continue
        for leaf_key, leaf_value in _flatten_metadata(key, expected_value):
            require(leaf_key in metadata and _flattened_leaf_matches(metadata[leaf_key], leaf_value), f"远端实验 metadata 不符: {leaf_key}")

def verify_uploaded_experiment(client: Any, *, experiment_id: str, dataset_id: str, run_name: str, from_start_time) -> None:
    remote = read_experiment(client, experiment_id, from_start_time)
    require(str(remote.dataset_id) == dataset_id, "远端实验数据集与上传回执不一致")
    require(remote.name == run_name, "远端实验名称与上传回执不一致")

def verify_group_until_complete(client: Any, **kwargs) -> tuple[list[dict], dict]:
    deadline = time.monotonic() + REMOTE_VERIFY_TIMEOUT_SECONDS
    while True:
        samples, coverage = verify_group(client, **kwargs)
        if coverage["status"] == "complete" or coverage.get("unknown_candidates") or time.monotonic() >= deadline:
            return samples, coverage
        time.sleep(REMOTE_VERIFY_POLL_SECONDS)

def run_group(client: Any, *, dataset: EvaluationDataset, receipt: dict, rows: dict[str, dict], selected: list[dict], group: str, run_id: str, purpose: str, identity: dict) -> dict:
    parameters, corpus = rp.validated_parameters(), RetrievalCorpus.load()
    require(dataset.corpus_sha256 == retrieval_corpus_identity(corpus), "评测语料快照与真实目录不一致")
    mappings, reviewed = rt.load_mappings(), dataset.reviewed_corpus_ids()
    vectors, vector_texts, _, vector_sha = rp.load_vectors(dataset, selected, corpus, group)
    selected_ids = [receipt["example_ids"][item["query_id"]] for item in selected]
    items = _load_items(client, receipt["dataset_name"], rows, selected_ids)
    metadata = experiment_metadata(run_id=run_id, group=group, purpose=purpose, dataset=dataset, parameters=parameters, collection="", index_manifest_sha256="", vector_identity_sha256=vector_sha, vector_required=group != "bm25", selected=selected, identity=identity)
    engine = RetrievalEngine(group=group, corpus=corpus, mappings=mappings, parameters=parameters, vectors=vectors, vector_texts=vector_texts, vector_identity_sha256=vector_sha, dataset_identity=rp.dataset_binding(dataset), reviewed=reviewed)
    run_started = datetime.now(UTC)
    try:
        engine.open()
        metadata.update(index_collection=engine.collection, index_manifest_sha256=engine.index_manifest_sha256, index_build_id=engine.manifest.get("build_id"), index_publisher=engine.manifest.get("publisher"))
        if engine.rerank_public is not None:
            metadata["rerank_identity"] = engine.rerank_public
        random.seed()
        results = client.run_experiment(name=f"{run_id}-{group}-{purpose}", run_name=f"{run_id}-{group}-{purpose}", description=f"Fit-Agent {group} 检索实验（{purpose}）", data=items, task=make_task(engine), evaluators=[make_evaluator(group, rp.dataset_binding(dataset), reviewed)], max_concurrency=rp.MAX_CONCURRENCY, metadata=metadata)
    finally:
        engine.close()
    experiment_id = str(results.experiment_id)
    samples, coverage = verify_group_until_complete(client, group=group, dataset_identity=rp.dataset_binding(dataset), reviewed=reviewed, rows=rows, selected_example_ids=selected_ids, experiment_id=experiment_id, from_start_time=run_started)
    concurrency = engine.target.recorder.report()
    verify_experiment_metadata(client, experiment_id, metadata, run_started)
    return rp.build_group_result(group=group, purpose=purpose, experiment_id=experiment_id, experiment_name=results.run_name, experiment_url=results.experiment_url, coverage=coverage, concurrency=concurrency, milvus_rpc=engine.observed.report(), parameters=parameters, collection=engine.collection, index_manifest_sha256=engine.index_manifest_sha256, build_id=engine.manifest.get("build_id"), vector_identity_sha256=vector_sha, experiment_kind=metadata["experiment"], samples=samples, rerank_public=engine.rerank_public, dataset=dataset, selected=selected, corpus=corpus)

def run_experiments(args) -> None:
    client, dataset = make_client(), load_for_evaluation(Path(args.dataset))
    selected = rp.select_validation_queries(dataset) if args.purpose == "validation" else rp.select_formal_queries(dataset)
    identity, receipt = sdk_code_identity(), sync_dataset(client, dataset)
    rows = {row["id"]: row for row in example_rows(dataset)}
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    run_dir, document = rp.init_run_document(_MOD, _ADAPTER, run_id=run_id, purpose=args.purpose, dataset=dataset, receipt=receipt, selected=selected, identity=identity)
    failures = []
    for group in args.groups:
        try:
            result = run_group(client, dataset=dataset, receipt=receipt, rows=rows, selected=selected, group=group, run_id=run_id, purpose=args.purpose, identity=identity)
        except Exception as exc:
            result = rp._group_failure(group, exc)
            failures.append(group)
        document["groups"][group] = result
        support.save_document(run_dir / "run.json", document)
        rp.write_group_evidence(run_dir, group, result.get("samples", []), result)
    rp.finish_run(run_dir, document, failures)

def make_client() -> Langfuse:
    require(bool(os.environ.get("LANGFUSE_PUBLIC_KEY")), "缺少 LANGFUSE_PUBLIC_KEY")
    require(bool(os.environ.get("LANGFUSE_SECRET_KEY")), "缺少 LANGFUSE_SECRET_KEY")
    client = Langfuse(public_key=os.environ["LANGFUSE_PUBLIC_KEY"], secret_key=os.environ["LANGFUSE_SECRET_KEY"], base_url=os.environ.get("LANGFUSE_BASE_URL"), timeout=int(os.environ.get("LANGFUSE_TIMEOUT", "30")))
    client.auth_check()
    return client

def _check_frozen_scores(feedback: Mapping[str, float], expected: Mapping[str, float], query_id: str) -> None:
    require(set(feedback) == set(expected), f"冻结反馈指标集合不符: {query_id}")
    for key, value in expected.items():
        require(math.isclose(feedback[key], value, rel_tol=0.0, abs_tol=rp.REMOTE_SCORE_TOLERANCE), f"远端冻结反馈与本地评分不一致: {query_id}/{key}")

def submit_frozen_experiment(client: Any, *, payload: dict, verify_from, pending_path: Path, source_sha256: str, pending: dict | None = None) -> dict:
    name, run_name, rows = payload["dataset_name"], payload["run_name"], payload["results"]
    query_ids = [row["run_metadata"]["query_id"] for row in rows]
    if pending is not None:
        require(pending.get("schema") == PENDING_SCHEMA, "pending 记录 schema 非法")
        require(pending["source_sha256"] == source_sha256, "pending 记录与源证据不一致")
        require(pending["dataset_name"] == name, "pending 数据集与当前证据不一致")
        require(pending["run_name"] == run_name, "pending 实验名与当前证据不一致")
        require(pending["query_ids"] == query_ids, "pending 样例覆盖与当前证据不一致")
        verify_from, pending_record = datetime.fromisoformat(pending["verify_from"]), pending
    else:
        pending_record = {"schema": PENDING_SCHEMA, "dataset_name": name, "run_name": run_name, "verify_from": verify_from.isoformat(), "source_sha256": source_sha256, "query_ids": query_ids, "status": "pending"}
        support.save_document(pending_path, pending_record)
    prepared = [{"id": r["row_id"], "inputs": r["inputs"], "outputs": r["expected_outputs"], "metadata": r["run_metadata"]} for r in rows]
    receipt = sync_rows(client, name=name, rows=prepared, marker=payload["dataset_marker"], description="Fit-Agent 冻结检索证据；稳定样例 ID 绑定数据身份与内容摘要。")
    outputs_by_qid = {r["run_metadata"]["query_id"]: r["actual_outputs"] for r in rows}
    scores_by_qid = {r["run_metadata"]["query_id"]: {i["key"]: i["score"] for i in r["evaluation_scores"]} for r in rows}
    items = _load_items(client, name, {r["id"]: r for r in prepared}, [r["id"] for r in prepared])
    frozen_outputs = {str(r["row_id"]): r["actual_outputs"] for r in rows}

    def task(*, item, **kwargs):
        return frozen_outputs[str(item["id"] if isinstance(item, dict) else item.id)]

    def evaluator(*, input, output, expected_output, metadata, **kwargs):
        qid = metadata["query_id"]
        require(output == outputs_by_qid[qid], f"冻结输出回放不符: {qid}")
        return [Evaluation(name=key, value=value) for key, value in scores_by_qid[qid].items()]

    experiment = None
    if pending is not None:
        experiment = _await_pending_experiment(client, pending=pending, dataset_id=receipt["dataset_id"]) if pending.get("experiment_id") else _resolve_pending_experiment(client, pending=pending, dataset_id=receipt["dataset_id"])
    submit_items = items
    if experiment is not None:
        existing = _list_experiment_items(client, str(experiment.id), verify_from)
        verified = _verified_frozen_query_ids(existing, query_ids=query_ids, scores_by_qid=scores_by_qid)
        row_id_by_qid = {r["metadata"]["query_id"]: r["id"] for r in prepared}
        missing_ids = {row_id_by_qid[q] for q in query_ids if q not in verified}
        submit_items = [item for item in items if str(item.id) in missing_ids]
    if submit_items or experiment is None:
        results = client.run_experiment(name=run_name, run_name=run_name, description="Fit-Agent 冻结检索证据回放上传", data=submit_items, task=task, evaluators=[evaluator], max_concurrency=rp.MAX_CONCURRENCY, metadata=payload["experiment_metadata"])
        experiment_id, experiment_url = str(results.experiment_id), results.experiment_url
        if experiment is not None:
            require(experiment_id == str(experiment.id), "补投实验未合并进 pending 对应实验")
        _record_pending_experiment(pending_path, pending_record, experiment_id=experiment_id, experiment_url=experiment_url)
    else:
        experiment_id, experiment_url = str(experiment.id), None
    verify_frozen_until_complete(client, experiment_id=experiment_id, expected=scores_by_qid, expected_metadata=payload["experiment_metadata"], from_start_time=verify_from)
    return {"experiment_id": experiment_id, "experiment_url": experiment_url, "dataset_id": receipt["dataset_id"], "dataset_name": name, "run_name": run_name, "verify_from": verify_from.isoformat()}

def verify_frozen_scores(client: Any, *, experiment_id: str, expected: dict[str, dict[str, float]], from_start_time) -> None:
    items = _list_experiment_items(client, experiment_id, from_start_time)
    by_item: dict[str, list[Any]] = defaultdict(list)
    for item in items:
        by_item[str(item.experiment_item_id)].append(item)
    for item in items:
        require(len(by_item[str(item.experiment_item_id)]) == 1, f"实验条目重复: {item.experiment_item_id}")
        qid = (item.experiment_item_metadata or {}).get("query_id")
        require(qid in expected, f"实验条目缺少冻结样例身份: {item.experiment_item_id}")
        _check_frozen_scores(_item_scores(item), expected[qid], qid)
    require(len(by_item) == len(expected), "实验条目覆盖与冻结样例数量不一致")

def _resolve_pending_experiment(client: Any, *, pending: dict, dataset_id: str):
    matched = [e for e in _list_experiments(client, from_start_time=datetime.fromisoformat(pending["verify_from"]), name=pending["run_name"], dataset_id=dataset_id) if e.name == pending["run_name"] and str(e.dataset_id) == dataset_id]
    require(len(matched) <= 1, "pending 对应实验解析到多条记录")
    return matched[0] if matched else None

def _record_pending_experiment(pending_path: Path, pending: dict, *, experiment_id: str, experiment_url) -> dict:
    recorded = {**pending, "experiment_id": experiment_id, "experiment_url": experiment_url, "status": "pending"}
    support.save_document(pending_path, recorded)
    return recorded

def _await_pending_experiment(client: Any, *, pending: dict, dataset_id: str):
    experiment_id, from_start_time = str(pending["experiment_id"]), datetime.fromisoformat(pending["verify_from"])
    deadline = time.monotonic() + REMOTE_VERIFY_TIMEOUT_SECONDS
    while True:
        matched = [i for i in client.api.experiments.list(from_start_time=from_start_time, id=experiment_id, fields="core", limit=100).data if str(i.id) == experiment_id]
        require(len(matched) <= 1, "pending 对应实验解析到多条记录")
        if matched:
            experiment = matched[0]
            require(experiment.name == pending["run_name"], "pending experiment_id 对应实验名与身份不符")
            require(str(experiment.dataset_id) == dataset_id, "pending experiment_id 对应数据集与身份不符")
            if experiment.item_count > 0 and len(_list_experiment_items(client, experiment_id, from_start_time)) >= experiment.item_count:
                return experiment
        if time.monotonic() >= deadline:
            raise ValueError(f"pending 对应实验 {experiment_id} 远端暂不可读，上传身份已保留在 pending 记录，稍后重跑上传命令可恢复")
        time.sleep(REMOTE_VERIFY_POLL_SECONDS)

def _verified_frozen_query_ids(items: list, *, query_ids: Sequence[str], scores_by_qid: Mapping[str, Mapping[str, float]]) -> set[str]:
    grouped: dict[str, list[Any]] = defaultdict(list)
    for item in items:
        qid = (item.experiment_item_metadata or {}).get("query_id")
        require(qid in scores_by_qid, f"实验条目缺少冻结样例身份: {item.experiment_item_id}")
        grouped[qid].append(item)
    verified = set()
    for qid in query_ids:
        matched = grouped.get(qid, [])
        require(len(matched) <= 1, f"实验条目重复: {qid}")
        if matched:
            _check_frozen_scores(_item_scores(matched[0]), scores_by_qid[qid], qid)
            verified.add(qid)
    return verified

def _frozen_items_covered(items: list, expected: Mapping[str, Any]) -> bool:
    counts: dict[str, int] = defaultdict(int)
    for item in items:
        qid = (item.experiment_item_metadata or {}).get("query_id")
        if qid not in expected:
            return False
        counts[qid] += 1
    return set(counts) == set(expected) and all(c == 1 for c in counts.values())

def _experiment_readable(client: Any, experiment_id: str, from_start_time) -> bool:
    try:
        read_experiment(client, experiment_id, from_start_time)
    except ValueError:
        return False
    return True

def verify_frozen_until_complete(client: Any, *, experiment_id: str, expected: dict[str, dict[str, float]], expected_metadata: dict, from_start_time) -> None:
    deadline = time.monotonic() + REMOTE_VERIFY_TIMEOUT_SECONDS
    while True:
        items = _list_experiment_items(client, experiment_id, from_start_time)
        if _frozen_items_covered(items, expected) and _experiment_readable(client, experiment_id, from_start_time):
            verify_frozen_scores(client, experiment_id=experiment_id, expected=expected, from_start_time=from_start_time)
            verify_experiment_metadata(client, experiment_id, expected_metadata, from_start_time)
            return
        if time.monotonic() >= deadline:
            raise ValueError(f"冻结实验落库超时（{REMOTE_VERIFY_TIMEOUT_SECONDS}s 内回读未就绪），上传身份已保留在 pending 记录，重跑上传命令可恢复")
        time.sleep(REMOTE_VERIFY_POLL_SECONDS)

def sync_command(args) -> None:
    rp.sync_command(_MOD, make_client, args)

def main() -> None:
    rp.main(_MOD, "Langfuse", is_async=False)

if __name__ == "__main__":
    rp.run_cli(_MOD, "Langfuse", is_async=False)
