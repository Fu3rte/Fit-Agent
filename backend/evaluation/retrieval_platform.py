import argparse
import asyncio
import json
import math
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from app.application.business import retrieval_text as rt
from app.application.business.retrieval_embedding import EmbeddingClient
from app.application.business.retrieval_frozen import frozen_values
from app.application.business.retrieval_index import (
    MilvusConnection,
    RetrievalCorpus,
    json_text,
)
from app.application.business.retrieval_rerank import RerankClient, RerankIdentity
from evaluation import retrieval_support as support
from evaluation.contracts import RETRIEVAL_METRICS, RelevanceLabel, RetrievalInput
from evaluation.dataset import (
    DatasetError,
    EvaluationDataset,
    load_for_evaluation,
    unreviewed_candidates,
)
from evaluation.retrieval import identity as code_identity
from evaluation.retrieval import validate_projections
from evaluation.retrieval_metrics import evaluate, require

GROUPS = ("bm25", "dense", "hybrid")
RERANK_GROUP = "hybrid-rerank"
RUN_GROUPS = (*GROUPS, RERANK_GROUP)
PURPOSES = ("lookup", "generation", "replacement")
MAX_CONCURRENCY = 6
NUM_REPETITIONS = 1
REMOTE_SCORE_TOLERANCE = 5e-5
EXPERIMENT_METADATA_KEYS = ("local_run_id", "group", "purpose", "dataset", "parameters", "code_identity", "index_collection", "index_manifest_sha256", "vector_cache_identity_sha256", "max_concurrency", "num_repetitions", "sample_scope", "experiment", "rerank_identity")
EXPECTED_PARAMETERS = {"fusion": "rrf", "rrf_k": 60, "bm25_depth": 100, "dense_depth": 100, "threshold": 0.0, "candidate_pool_limit": 20, "final_input_limit": 5, "recall_limit": 20}

@dataclass(frozen=True)
class RetrievalAdapter:
    label: str
    schema: str
    dataset_marker: str
    dataset_prefix: str
    dataset_metadata_extra: frozenset[str]
    example_metadata_extra: frozenset[str]
    code_identity_key: str
    uses_dataset_id: bool
    output_attr: str
    output_mismatch_label: str
    example_input: Callable[[Any], Any]
    fetch_examples: Callable[[Any, str], dict[str, Any]]
    resolve_dataset: Callable[[Any, Any, str, dict], tuple[Any, str]]
    upload_examples: Callable[[Any, str, str, list[dict]], None]
    is_langfuse: bool

def now() -> str:
    return datetime.now(UTC).isoformat()

def unreviewed_in_pool(reviewed: Mapping[str, Collection[str]], query_id: str, candidate_pool: Sequence[str]) -> list[str]:
    return unreviewed_candidates(reviewed, {query_id: candidate_pool}).get(query_id, [])

def review_evidence(reviewed: Mapping[str, Collection[str]], query_id: str, candidate_pool: Sequence[str]) -> dict:
    missing = unreviewed_in_pool(reviewed, query_id, candidate_pool)
    return {"status": "blocked_unreviewed_candidates" if missing else "complete", "query_id": query_id, "unreviewed_candidates": missing}

def require_reviewed_candidates(reviewed: Mapping[str, Collection[str]], query_id: str, candidate_pool: Sequence[str]) -> None:
    missing = unreviewed_in_pool(reviewed, query_id, candidate_pool)
    if missing:
        raise support.EvaluationBlocked(f"{query_id} 存在未审阅候选: {', '.join(missing)}", tuple(missing))

def dataset_name(prefix: str, dataset: EvaluationDataset) -> str:
    return f"{prefix}-{dataset.version}-{dataset.content_sha256[:12]}"

def dataset_binding(dataset: EvaluationDataset) -> dict:
    identity = dataset.identity()
    return {k: identity[k] for k in ("version", "manifest_sha256", "content_sha256", "corpus_sha256")}

def sdk_code_identity(mod: Any, key: str) -> dict:
    identity = code_identity()
    files = dict(identity["files"])
    files[key] = support.sha256(Path(mod.__file__))
    return {**identity, "files": files}

def stable_example_id(name: str, query_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, name + ":" + query_id))

def _labels(dataset: EvaluationDataset, query_id: str) -> list[dict]:
    return sorted(
        ({"exercise_id": item["corpus_id"], "grade": item["grade"]} for item in dataset.qrels if item["query_id"] == query_id),
        key=lambda row: row["exercise_id"],
    )

def example_rows(prefix: str, dataset: EvaluationDataset) -> list[dict]:
    name, identity, binding = dataset_name(prefix, dataset), dataset.identity(), dataset_binding(dataset)
    rows = []
    for q in dataset.queries:
        qid = q["query_id"]
        labels = _labels(dataset, qid)
        inputs = {"query_id": qid, "query": q["query"], "purpose": q["purpose"], "conditions": q["conditions"], "dataset": binding}
        outputs = {"query_id": qid, "scenario_id": q["scenario_id"], "expect_empty": q["expect_empty"], "labels": labels}
        metadata = {"query_id": qid, "scenario_id": q["scenario_id"], "purpose": q["purpose"], "tags": list(q["tags"]), "family": q["family"], "expect_empty": q["expect_empty"], "label_count": len(labels), "dataset_version": identity["version"], "manifest_sha256": identity["manifest_sha256"], "dataset_content_sha256": identity["content_sha256"], "corpus_sha256": identity["corpus_sha256"]}
        csha = support.sha256_text(json_text({"inputs": inputs, "outputs": outputs, "metadata": metadata}))
        rows.append({"id": stable_example_id(name, qid), "inputs": inputs, "outputs": outputs, "metadata": {**metadata, "content_sha256": csha}})
    return rows

def dataset_marker(marker: str, dataset: EvaluationDataset) -> dict:
    identity = dataset.identity()
    return {"marker": marker, "version": identity["version"], "manifest_sha256": identity["manifest_sha256"], "content_sha256": identity["content_sha256"], "corpus_sha256": identity["corpus_sha256"], "example_count": len(dataset.queries)}

def receipt_path(mod: Any, name: str) -> Path:
    return mod.DATASET_ROOT / f"{name}.json"

def _verify_metadata(actual: Any, expected: dict, allowed_extra: frozenset[str], label: str) -> None:
    require(isinstance(actual, dict), f"远端 {label} 必须为对象")
    unknown = set(actual) - set(expected) - allowed_extra
    require(not unknown, f"远端 {label} 包含未知字段: {sorted(unknown)[:3]}")
    require(set(expected) <= set(actual), f"远端 {label} 缺少字段")
    for key, value in expected.items():
        require(actual[key] == value, f"远端 {label} 字段不符: {key}")

def verify_example(adapter: RetrievalAdapter, row: dict, example: Any) -> None:
    require(str(example.id) == row["id"], f"远端样例 ID 不符: {row['id']}")
    require(adapter.example_input(example) == row["inputs"], f"远端样例 inputs 不符: {row['id']}")
    require(getattr(example, adapter.output_attr) == row["outputs"], f"远端样例 {adapter.output_mismatch_label} 不符: {row['id']}")
    _verify_metadata(example.metadata, row["metadata"], adapter.example_metadata_extra, f"样例 metadata: {row['id']}")

def sync_rows(
    mod: Any,
    adapter: RetrievalAdapter,
    client: Any,
    *,
    name: str,
    rows: list[dict],
    marker: dict,
    validate_query_id_in_metadata: bool = True,
    example_id_source: str = "metadata",
    receipt_extra: dict | None = None,
) -> dict:
    if validate_query_id_in_metadata:
        for row in rows:
            require(isinstance(row.get("metadata"), dict) and isinstance(row["metadata"].get("query_id"), str) and row["metadata"]["query_id"], "同步样例 metadata 缺少 query_id")
    expected = {row["id"]: row for row in rows}
    if validate_query_id_in_metadata:
        require(len(expected) == len(rows), "同步样例 ID 重复")
    remote, status = adapter.resolve_dataset(mod, client, name, marker)
    dataset_id = str(remote.id)
    remote_key = dataset_id if adapter.uses_dataset_id else name
    existing = adapter.fetch_examples(client, remote_key)
    unexpected = sorted(set(existing) - set(expected))
    require(not unexpected, f"远端数据集包含未知样例: {unexpected[:3]}")
    for eid, ex in existing.items():
        verify_example(adapter, expected[eid], ex)
    missing = [row for row in rows if row["id"] not in existing]
    adapter.upload_examples(client, name, dataset_id, missing)
    remote_examples = adapter.fetch_examples(client, remote_key)
    require(set(remote_examples) == set(expected), "远端样例集合与批准查询集不一致")
    for eid, ex in remote_examples.items():
        verify_example(adapter, expected[eid], ex)
    receipt = {"schema": adapter.schema, "dataset_name": name, "dataset_id": dataset_id, "dataset_status": status, "marker": marker, "example_ids": {row[example_id_source]["query_id"]: row["id"] for row in rows}, "rows_sha256": support.sha256_text(json_text(rows)), "synced_at": now()}
    if receipt_extra is not None:
        receipt.update(receipt_extra)
    support.save_document(receipt_path(mod, name), receipt)
    return receipt

def load_remote_items(adapter: RetrievalAdapter, client: Any, remote_key: str, rows: dict[str, dict], selected_ids: list[str]) -> list[Any]:
    remote = adapter.fetch_examples(client, remote_key)
    items = []
    for item_id in selected_ids:
        require(item_id in remote, f"远端缺少验收样例: {item_id}")
        verify_example(adapter, rows[item_id], remote[item_id])
        items.append(remote[item_id])
    return items

def select_validation_queries(dataset: EvaluationDataset) -> list[dict]:
    return support.select_validation_queries(dataset)

def select_formal_queries(dataset: EvaluationDataset) -> list[dict]:
    require(len(dataset.queries) == 150, "正式运行必须覆盖 150 条批准查询")
    return list(dataset.queries)

def validated_parameters() -> dict:
    values = frozen_values()
    require(values == EXPECTED_PARAMETERS, f"冻结检索参数与批准基线不一致: {values}")
    return values

def target_query(inputs: Mapping[str, Any], *, dataset_identity: dict, expected_vector_text: str | None) -> dict:
    require(isinstance(inputs, Mapping), "target inputs 必须为对象")
    qid = inputs.get("query_id")
    require(isinstance(qid, str) and qid, "target inputs 缺少 query_id")
    require(inputs.get("dataset") == dataset_identity, f"target inputs 数据身份不符: {qid}")
    purpose = inputs.get("purpose")
    require(purpose in PURPOSES, f"target inputs 用途非法: {qid}")
    query = inputs.get("query")
    require(isinstance(query, str) and query.strip(), f"target inputs 查询文本非法: {qid}")
    conditions = inputs.get("conditions")
    require(isinstance(conditions, Mapping), f"target inputs 条件非法: {qid}")
    if expected_vector_text is not None:
        require(expected_vector_text == query, f"缓存查询文本与批准查询不一致: {qid}")
    return {"query_id": qid, "query": query, "purpose": purpose, "conditions": dict(conditions)}

def retrieval_input(inputs: Mapping[str, Any], outputs: Mapping[str, Any], reference_outputs: Mapping[str, Any], *, group: str, dataset_identity: dict, reviewed: Mapping[str, Collection[str]]) -> RetrievalInput:
    qid = inputs.get("query_id")
    require(qid == outputs.get("query_id"), "target 输出 query_id 与输入不一致")
    require(qid == reference_outputs.get("query_id"), "金标 query_id 与输入不一致")
    require(inputs.get("dataset") == dataset_identity, f"输入数据身份不符: {qid}")
    require(outputs.get("dataset_content_sha256") == dataset_identity["content_sha256"], f"输出数据摘要不符: {qid}")
    require(outputs.get("strategy") == group, f"输出检索组不符: {qid}")
    if group == RERANK_GROUP:
        require(outputs.get("experiment") == support.EXPERIMENT_RERANK, f"输出实验身份不符: {qid}")
        rerank_evidence = outputs.get("rerank")
        require(isinstance(rerank_evidence, Mapping), f"输出缺少重排证据: {qid}")
        support.rebuild_rerank(rerank_evidence)
        baseline = outputs.get("baseline")
        require(isinstance(baseline, Mapping), f"输出缺少同池基线: {qid}")
        require(baseline.get("candidate_pool") == outputs.get("candidate_pool"), f"同池基线候选不一致: {qid}")
        require(baseline.get("final_model_input") is not None, f"同池基线最终输入缺失: {qid}")
    elif outputs.get("experiment") not in (None, support.EXPERIMENT_BASELINE):
        raise ValueError(f"输出实验身份不符: {qid}")
    reference = reference_outputs.get("labels")
    require(isinstance(reference, list), f"金标 labels 非法: {qid}")
    pool = list(outputs.get("candidate_pool", []))
    require_reviewed_candidates(reviewed, qid, pool)
    return RetrievalInput(
        query_id=qid, scenario_id=reference_outputs.get("scenario_id"),
        expect_empty=reference_outputs.get("expect_empty") is True,
        labels=[RelevanceLabel(exercise_id=item["exercise_id"], grade=item["grade"]) for item in reference],
        candidate_pool=pool, final_model_input=list(outputs.get("final_model_input", [])),
    )

def expected_feedback_keys(reference_outputs: Mapping[str, Any]) -> set[str]:
    return {"false_return"} if reference_outputs.get("expect_empty") is True else set(RETRIEVAL_METRICS)

def feedback_scores(result: Any) -> dict[str, float]:
    if result.expect_empty:
        return {"false_return": float(bool(result.false_return))}
    return {metric.name: metric.value for metric in result.metrics}

def expected_feedback(group: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any], reference_outputs: Mapping[str, Any], dataset_identity: dict, reviewed: Mapping[str, Collection[str]]) -> dict[str, float]:
    item = retrieval_input(inputs, outputs, reference_outputs, group=group, dataset_identity=dataset_identity, reviewed=reviewed)
    return feedback_scores(evaluate(item))

@dataclass
class ConcurrencyRecorder:
    in_flight: int = 0
    max_in_flight: int = 0
    calls: int = 0
    intervals: list[tuple[str, int, int]] = field(default_factory=list)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def start(self, query_id: str) -> int:
        async with self._lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.calls += 1
        return time.monotonic_ns()

    async def finish(self, query_id: str, started: int) -> None:
        finished = time.monotonic_ns()
        async with self._lock:
            self.in_flight -= 1
            self.intervals.append((query_id, started, finished))

    def overlap_pairs(self) -> int:
        ordered = sorted(self.intervals, key=lambda item: item[1])
        return sum(1 for i, (_, s, e) in enumerate(ordered) for _, os_, oe in ordered[i + 1 :] if os_ < e and oe > s)

    def report(self) -> dict:
        return {"calls": self.calls, "max_in_flight": self.max_in_flight, "overlap_pairs": self.overlap_pairs(), "intervals": [{"query_id": q, "start_ns": s, "end_ns": e} for q, s, e in self.intervals]}

@dataclass
class RpcRecorder:
    calls: int = 0
    in_flight: int = 0
    max_in_flight: int = 0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def start(self) -> None:
        async with self._lock:
            self.calls += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)

    async def finish(self) -> None:
        async with self._lock:
            self.in_flight -= 1

    def report(self) -> dict:
        return {"calls": self.calls, "max_in_flight": self.max_in_flight}

class ObservedMilvus:
    def __init__(self, inner: MilvusConnection) -> None:
        self.inner = inner
        self.recorder = RpcRecorder()

    async def call(self, method: str, *args, **kwargs):
        await self.recorder.start()
        try:
            return await self.inner.call(method, *args, **kwargs)
        finally:
            await self.recorder.finish()

    def report(self) -> dict:
        return self.recorder.report() | {"serialized": True}

class RetrievalTarget:
    def __init__(self, *, group: str, db: ObservedMilvus, collection: str, index_manifest_sha256: str, corpus: RetrievalCorpus, mappings: dict, parameters: dict, vectors: dict[str, list[float]], vector_texts: dict[str, str], vector_identity_sha256: str, dataset_identity: dict, reviewed: Mapping[str, Collection[str]], rerank_client: RerankClient | None = None, rerank_identity: RerankIdentity | None = None) -> None:
        self.group, self.db, self.collection, self.index_manifest_sha256 = group, db, collection, index_manifest_sha256
        self.corpus, self.mappings, self.parameters = corpus, mappings, parameters
        self.vectors, self.vector_texts, self.vector_identity_sha256 = vectors, vector_texts, vector_identity_sha256
        self.dataset_identity, self.reviewed = dataset_identity, reviewed
        self.rerank_client, self.rerank_identity = rerank_client, rerank_identity
        self.recorder = ConcurrencyRecorder()

    async def __call__(self, inputs: dict) -> dict:
        qid = inputs.get("query_id")
        query = target_query(inputs, dataset_identity=self.dataset_identity, expected_vector_text=self.vector_texts.get(qid) if self.group != "bm25" else None)
        started_iso, started = now(), await self.recorder.start(qid)
        baseline = None
        try:
            vector = self.vectors[qid] if self.group != "bm25" else []
            if self.group == RERANK_GROUP:
                require(self.rerank_client is not None and self.rerank_identity is not None, f"重排实验缺少客户端: {qid}")
                comparison = await support.execute_comparison_query(self.db, self.collection, self.corpus, self.mappings, query, vector, group="hybrid", rrf_k=self.parameters["rrf_k"], bm25_depth=self.parameters["bm25_depth"], dense_depth=self.parameters["dense_depth"], threshold=self.parameters["threshold"], rerank_client=self.rerank_client, rerank_identity=self.rerank_identity)
                projection, baseline = comparison[support.EXPERIMENT_RERANK], comparison[support.EXPERIMENT_BASELINE]
            else:
                projection = await support.execute_query(self.db, self.collection, self.corpus, self.mappings, query, vector, group=self.group, rrf_k=self.parameters["rrf_k"], bm25_depth=self.parameters["bm25_depth"], dense_depth=self.parameters["dense_depth"], threshold=self.parameters["threshold"])
        finally:
            await self.recorder.finish(qid, started)
        require(not projection["hard_constraint_violations"], f"硬约束违规: {qid}")
        require(projection["budget_compliant"] is True, f"响应预算违规: {qid}")
        payload = {**projection, "query_id": qid, "strategy": self.group, "parameters": self.parameters, "index_collection": self.collection, "index_manifest_sha256": self.index_manifest_sha256, "dataset_content_sha256": self.dataset_identity["content_sha256"], "vector_cache_identity_sha256": self.vector_identity_sha256, "start_time": started_iso, "end_time": now()}
        if self.group == RERANK_GROUP:
            payload["rerank"] = support.public_rerank_evidence(projection["rerank"])
            payload["baseline"] = {k: baseline[k] for k in ("candidate_pool", "final_model_input", "response", "scores")}
        payload["review"] = review_evidence(self.reviewed, qid, projection["candidate_pool"])
        return payload

def load_vectors(dataset: EvaluationDataset, selected: list[dict], corpus: RetrievalCorpus, group: str) -> tuple[dict[str, list[float]], dict[str, str], dict, str]:
    identity = support.query_vector_identity(EmbeddingClient.from_env().config, corpus, dataset.identity())
    identity_sha256 = support.sha256_text(json_text(identity))
    if group == "bm25":
        return {}, {}, identity, identity_sha256
    queries = [{"id": item["query_id"], "query": item["query"]} for item in selected]
    try:
        vectors, entries = support.read_query_cache(identity, queries)
    except support.EvaluationBlocked as exc:
        raise support.EvaluationBlocked(f"{group} 缺少可核验的查询向量缓存: {exc.reason}", exc.missing) from exc
    return vectors, {qid: entry["query"] for qid, entry in entries.items()}, identity, identity_sha256

def experiment_metadata(prefix: str, *, run_id: str, group: str, purpose: str, dataset: EvaluationDataset, parameters: dict, collection: str, index_manifest_sha256: str, vector_identity_sha256: str, vector_required: bool, selected: list[dict], identity: dict, rerank_identity: dict | None = None) -> dict:
    payload = {"local_run_id": run_id, "group": group, "purpose": purpose, "dataset": dataset.identity(), "dataset_name": dataset_name(prefix, dataset), "parameters": parameters, "code_identity": identity, "index_collection": collection, "index_manifest_sha256": index_manifest_sha256, "vector_cache_identity_sha256": vector_identity_sha256, "vector_cache_required": vector_required, "max_concurrency": MAX_CONCURRENCY, "num_repetitions": NUM_REPETITIONS, "blocking": True, "experiment": support.EXPERIMENT_RERANK if group == RERANK_GROUP else support.EXPERIMENT_BASELINE, "sample_scope": {"query_ids": [item["query_id"] for item in selected], "count": len(selected), "rule": "每个用途各取第一条有答案与第一条无答案查询，按 query_id 升序" if purpose == "validation" else "批准全量 150 条查询"}, "scoring": {"engine": "mteb", "relevance": "grade>=1", "stages": {"recall@20": "candidate_pool", "hit@5": "final_model_input", "mrr@5": "final_model_input", "ndcg@5": "final_model_input", "precision@5": "final_model_input"}}}
    if rerank_identity is not None:
        payload["rerank_identity"] = rerank_identity
    return payload

def parity_report(dataset: EvaluationDataset, selected: list[dict], samples: list[dict], corpus: RetrievalCorpus, group: str, parameters: dict) -> dict:
    unknown = dataset.unreviewed_candidates({s["query_id"]: s["outputs"].get("candidate_pool", []) for s in samples if isinstance(s.get("outputs"), dict)})
    if unknown:
        raise support.EvaluationBlocked(
            "评分一致性核验存在未审阅候选: " + "；".join(f"{q}: {', '.join(ids)}" for q, ids in unknown.items()),
            tuple(sorted({cid for ids in unknown.values() for cid in ids})),
        )
    projections = {s["query_id"]: s["outputs"] for s in samples if s["status"] == "complete"}
    require(len(projections) == len(selected), "评分一致性核验缺少完整样本")
    mappings = rt.load_mappings()
    evaluated = {item["query_id"]: support.dataset_conditions(item, corpus.catalog, mappings) for item in selected}
    scoring = [item for item in dataset.scoring_queries() if item["id"] in projections]
    metrics = validate_projections(scoring, projections, corpus.catalog, evaluated, parameters["threshold"] if group in ("hybrid", RERANK_GROUP) else None)
    for sample in samples:
        qid = sample["query_id"]
        local = metrics["per_query"][qid]["scores"]
        require(set(local) == set(sample["feedback"]), f"新旧指标集合不一致: {qid}")
        for name, value in local.items():
            require(math.isclose(sample["feedback"][name], value, rel_tol=0.0, abs_tol=REMOTE_SCORE_TOLERANCE), f"新旧评分不一致: {qid}/{name}")
    return {"status": "complete", "metrics": metrics, "query_ids": [s["query_id"] for s in samples], "remote_score_tolerance": REMOTE_SCORE_TOLERANCE}

def comparison_report(samples: list[dict]) -> dict:
    rows = []
    for sample in samples:
        outputs = sample.get("outputs")
        require(isinstance(outputs, dict), f"重排样本缺少输出: {sample.get('query_id')}")
        baseline = outputs.get("baseline")
        require(isinstance(baseline, dict), f"重排样本缺少同池基线: {sample.get('query_id')}")
        require(outputs.get("candidate_pool") == baseline.get("candidate_pool"), f"同池候选不一致: {sample.get('query_id')}")
        require(outputs.get("scores") == baseline.get("scores"), f"同池 RRF 分数不一致: {sample.get('query_id')}")
        rows.append({"query_id": sample.get("query_id"), "candidate_pool_identical": True, "baseline_final_model_input": baseline.get("final_model_input"), "rerank_final_model_input": outputs.get("final_model_input"), "order_changed": baseline.get("final_model_input") != outputs.get("final_model_input")})
    return {"status": "complete", "queries": len(rows), "order_changed": sum(1 for r in rows if r["order_changed"]), "rows": rows}

def write_group_evidence(run_dir: Path, group: str, samples: list[dict], result: dict) -> None:
    group_dir = run_dir / group
    for sample in samples:
        support.save_document(group_dir / "samples" / f"{sample['query_id']}.json", sample)
    support.save_document(group_dir / "result.json", result)

def _group_failure(group: str, error: Exception) -> dict:
    result: dict[str, Any] = {"status": "failed", "group": group, "error": f"{type(error).__name__}: {error}", "samples": [], "coverage": {"status": "failed", "expected_runs": 0, "observed_runs": 0}, "parity": {"status": "not_run"}}
    if isinstance(error, support.EvaluationBlocked):
        result["reason"], result["missing"] = error.reason, list(error.missing)
    return result

def build_group_result(*, group: str, purpose: str, experiment_id: str, experiment_name: str, experiment_url: Any, coverage: dict, concurrency: dict, milvus_rpc: dict, parameters: dict, collection: str, index_manifest_sha256: str, build_id: Any, vector_identity_sha256: str, experiment_kind: str, samples: list[dict], rerank_public: dict | None, dataset: EvaluationDataset, selected: list[dict], corpus: RetrievalCorpus) -> dict:
    require(concurrency["max_in_flight"] <= MAX_CONCURRENCY, f"在途 target 超过并发上限: {concurrency['max_in_flight']}")
    unknown = coverage.get("unknown_candidates") or {}
    result: dict[str, Any] = {"status": "blocked_unreviewed_candidates" if unknown else coverage["status"], "purpose": purpose, "group": group, "experiment_id": experiment_id, "experiment_name": experiment_name, "experiment_url": experiment_url, "coverage": coverage, "concurrency": concurrency, "milvus_rpc": milvus_rpc, "parameters": parameters, "index_collection": collection, "index_manifest_sha256": index_manifest_sha256, "index_build_id": build_id, "vector_cache_identity_sha256": vector_identity_sha256, "vector_cache_required": group != "bm25", "experiment": experiment_kind, "samples": samples}
    if rerank_public is not None:
        result["rerank_identity"] = rerank_public
    if unknown:
        result.update(unknown_candidates=unknown, error="存在未审阅候选，已保留候选与阻断证据", parity={"status": "not_run"})
    elif coverage["status"] == "complete":
        result["parity"] = parity_report(dataset, selected, samples, corpus, group, parameters)
        if group == RERANK_GROUP:
            result["comparison"] = comparison_report(samples)
        if concurrency["overlap_pairs"] <= 0 or concurrency["max_in_flight"] <= 1:
            result.update(status="incomplete", error="未观察到查询重叠执行")
    else:
        result["parity"] = {"status": "not_run"}
    return result

def init_run_document(mod: Any, adapter: RetrievalAdapter, *, run_id: str, purpose: str, dataset: EvaluationDataset, receipt: dict, selected: list[dict], identity: dict) -> tuple[Path, dict]:
    run_dir = mod.SDK_ROOT / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    document = {"schema": adapter.schema, "run_id": run_id, "purpose": purpose, "status": "running", "started_at": now(), "dataset": dataset.identity(), "dataset_name": dataset_name(adapter.dataset_prefix, dataset), "dataset_id": receipt["dataset_id"], "example_ids": receipt["example_ids"], "parameters": validated_parameters(), "code_identity": identity, "max_concurrency": MAX_CONCURRENCY, "num_repetitions": NUM_REPETITIONS, "sample_scope": {"query_ids": [item["query_id"] for item in selected], "rule": "每个用途各取第一条有答案与第一条无答案查询，按 query_id 升序" if purpose == "validation" else "批准全量 150 条查询"}, "groups": {}}
    support.save_document(run_dir / "run.json", document)
    return run_dir, document

def finish_run(run_dir: Path, document: dict, failures: list[str]) -> None:
    document["finished_at"] = now()
    document["status"] = "complete" if not failures and all(item["status"] == "complete" for item in document["groups"].values()) else "incomplete"
    support.save_document(run_dir / "run.json", document)
    print(json.dumps({"run_id": document["run_id"], "artifact": str(run_dir / "run.json"), "status": document["status"], "groups": {g: {"status": i["status"], "experiment_id": i.get("experiment_id"), "coverage": i.get("coverage"), "unknown_candidates": i.get("unknown_candidates"), "error": i.get("error")} for g, i in document["groups"].items()}}, ensure_ascii=False))
    if document["status"] != "complete":
        raise support.EvaluationBlocked("存在失败或不完整检索组，证据已保留在 " + str(run_dir))

def verify_sample_feedback(group: str, row: dict, outputs: dict, dataset_identity: dict, reviewed: Mapping[str, Collection[str]], feedback: dict[str, float], raw_count: int, query_id: str, unique_keys: int) -> None:
    require(unique_keys == raw_count, f"反馈指标重复: {query_id}")
    require(set(feedback) == expected_feedback_keys(row["outputs"]), f"反馈指标集合不符: {query_id}")
    expected = expected_feedback(group, row["inputs"], outputs, row["outputs"], dataset_identity, reviewed)
    for name, value in expected.items():
        require(math.isclose(feedback[name], value, rel_tol=0.0, abs_tol=REMOTE_SCORE_TOLERANCE), f"远端反馈与本地评分不一致: {query_id}/{name}")

def coverage_summary(expected_ids: list[str], observed_count: int, by_example: Mapping[str, list[Any]], samples: list[dict]) -> dict:
    extra = sorted(set(by_example) - set(expected_ids))
    status = "complete" if not extra and all(item["status"] == "complete" for item in samples) else "incomplete"
    coverage: dict[str, Any] = {"status": status, "expected_runs": len(expected_ids), "observed_runs": observed_count, "extra_example_ids": extra}
    unknown = {item["query_id"]: item["unknown_candidates"] for item in samples if item.get("unknown_candidates")}
    if unknown:
        coverage["unknown_candidates"] = unknown
    return coverage

async def open_rerank_if_needed(stack: Any, group: str) -> tuple[RerankClient | None, RerankIdentity | None, dict | None]:
    if group != RERANK_GROUP:
        return None, None, None
    client = await stack.enter_async_context(RerankClient.from_env())
    ident = RerankIdentity.from_config(client.config)
    return client, ident, {"model": ident.model, "text_version": ident.text_version, "endpoint_sha256": support.sha256_text(ident.endpoint)}

def sync_command(mod: Any, make_client: Callable[[], Any], args: Any) -> None:
    client = make_client()
    dataset = load_for_evaluation(Path(args.dataset))
    receipt = mod.sync_dataset(client, dataset)
    print(json.dumps({"dataset_name": receipt["dataset_name"], "dataset_id": receipt["dataset_id"], "dataset_status": receipt["dataset_status"], "example_count": len(receipt["example_ids"]), "receipt": str(receipt_path(mod, receipt["dataset_name"]))}, ensure_ascii=False))

def main(mod: Any, label: str, *, is_async: bool) -> None:
    parser = argparse.ArgumentParser(description=f"{label} SDK 检索评测入口")
    commands = parser.add_subparsers(dest="command", required=True)
    sync = commands.add_parser("sync", help=f"同步批准查询集到 {label}")
    sync.add_argument("--dataset", type=Path, required=True)
    run = commands.add_parser("run", help=f"按检索组执行 {label} SDK 实验")
    run.add_argument("--dataset", type=Path, required=True)
    run.add_argument("--groups", choices=RUN_GROUPS, nargs="+", default=list(GROUPS))
    run.add_argument("--purpose", choices=("validation", "formal"), default="validation")
    args = parser.parse_args()
    if args.command == "sync":
        mod.sync_command(args)
        return
    require(len(set(args.groups)) == len(args.groups), "检索组重复")
    if is_async:
        asyncio.run(mod.run_experiments(args))
    else:
        mod.run_experiments(args)

def run_cli(mod: Any, label: str, *, is_async: bool) -> None:
    try:
        main(mod, label, is_async=is_async)
    except DatasetError as exc:
        raise SystemExit(f"评测数据未就绪: {exc}") from None
    except support.EvaluationBlocked as exc:
        raise SystemExit(f"评测被阻止: {exc}") from None

__all__ = [
    "ConcurrencyRecorder", "EXPERIMENT_METADATA_KEYS", "GROUPS", "MAX_CONCURRENCY", "NUM_REPETITIONS",
    "ObservedMilvus", "PURPOSES", "REMOTE_SCORE_TOLERANCE", "RERANK_GROUP", "RUN_GROUPS", "RetrievalAdapter",
    "RetrievalTarget", "RpcRecorder", "_group_failure", "_labels", "_verify_metadata", "build_group_result",
    "comparison_report", "coverage_summary", "dataset_binding", "dataset_marker", "dataset_name",
    "example_rows", "expected_feedback", "expected_feedback_keys", "experiment_metadata", "feedback_scores",
    "finish_run", "init_run_document", "load_remote_items", "load_vectors", "main", "now",
    "open_rerank_if_needed", "parity_report", "receipt_path", "require_reviewed_candidates", "retrieval_input",
    "review_evidence", "run_cli", "sdk_code_identity", "select_formal_queries", "select_validation_queries",
    "stable_example_id", "sync_command", "sync_rows", "target_query", "unreviewed_in_pool",
    "validated_parameters", "verify_example", "verify_sample_feedback", "write_group_evidence",
]
