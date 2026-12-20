import asyncio
import math
from contextlib import suppress
from dataclasses import dataclass, make_dataclass
from threading import Event
from typing import Literal

from pymilvus import AnnSearchRequest, RRFRanker

from app.ai.types import check_cancelled
from app.application.business import retrieval_index as ri
from app.application.business import retrieval_text as rt
from app.application.business.catalog import Catalog
from app.application.business.retrieval_embedding import EmbeddingClient

ENCODE_CANCEL_POLL_SECONDS = 0.05
RetrievalCandidate = make_dataclass("RetrievalCandidate", [("id", str), ("score", float), ("name", str), *((f, str) for f in rt.MAPPING_FIELDS)], frozen=True)
SearchRecall = make_dataclass("SearchRecall", [("candidates", list[RetrievalCandidate]), ("collection", str), ("manifest_json", str)], frozen=True)
SearchExecution = make_dataclass("SearchExecution", [("candidates", list[RetrievalCandidate]), ("collection", str), ("manifest_json", str), ("rerank", object), ("rerank_identity", object)], frozen=True)

@dataclass(frozen=True)
class SearchConditions:
    equipment: str | None = None
    body_part: str | None = None
    target: str | None = None
    muscle_group: str | None = None
    available_equipment: tuple[str, ...] | None = None
    excluded_ids: tuple[str, ...] = ()

    def expression(self, catalog: Catalog) -> str:
        terms = []
        for f in rt.MAPPING_FIELDS:
            if (v := getattr(self, f)) is not None:
                ri.require(isinstance(v, str) and v in {getattr(i, f) for i in catalog.all()}, f"非法字段值: {f}")
                terms.append(f"{f} == {ri.json_text(v)}")
        if self.available_equipment is not None:
            ri.require(isinstance(self.available_equipment, (list, tuple, set, frozenset)) and all(isinstance(v, str) and v in catalog.equipment for v in self.available_equipment), "有效器械集合非法")
            terms.append("equipment in " + ri.json_text(sorted(self.available_equipment)))
        ri.require(isinstance(self.excluded_ids, (list, tuple, set, frozenset)) and all(isinstance(v, str) and v in catalog.exercise_ids for v in self.excluded_ids) and len(self.excluded_ids) == len(set(self.excluded_ids)), "排除 ID 非法或重复")
        if self.excluded_ids:
            terms.append("id not in " + ri.json_text(sorted(self.excluded_ids)))
        return " and ".join(terms)

    def matches(self, exercise) -> bool:
        return all((v := getattr(self, f)) is None or getattr(exercise, f) == v for f in rt.MAPPING_FIELDS) and (self.available_equipment is None or exercise.equipment in self.available_equipment) and exercise.id not in self.excluded_ids

def validate_parameters(query: str, rrf_k: int, limit: int, bm25_depth: int, dense_depth: int) -> str:
    ri.require(isinstance(query, str) and bool(rt.normalize(query)), "查询文本不得为空")
    ri.require(type(rrf_k) is int and 0 < rrf_k < 16384, "rrf_k 必须为 1..16383 的整数")
    for name, value in (("limit", limit), ("bm25_depth", bm25_depth), ("dense_depth", dense_depth)):
        ri.require(not isinstance(value, bool) and isinstance(value, int) and 0 < value <= 16384, f"{name} 必须为 1..16384 的整数")
    return rt.normalize(query)

async def _await_cancellable(coro, signal: Event | None, poll_seconds: float, suppress_exc: type[BaseException] = asyncio.CancelledError):
    if signal is None:
        return await coro
    task = asyncio.ensure_future(coro)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll_seconds)
            if task in done:
                return task.result()
            if signal.is_set():
                task.cancel()
                with suppress(suppress_exc):
                    await task
                check_cancelled(signal)
    except asyncio.CancelledError:
        task.cancel()
        with suppress(suppress_exc):
            await task
        raise

async def _encode_cancellable(embedding: EmbeddingClient, text: str, signal: Event | None) -> list[float]:
    return await _await_cancellable(embedding.encode_query(text), signal, ENCODE_CANCEL_POLL_SECONDS)

async def search_vectors(
    db: ri.MilvusConnection, collection: str, catalog: Catalog, query: str, vector: list[float],
    *, conditions: SearchConditions = SearchConditions(), rrf_k: int = 60, bm25_depth: int = 50,
    dense_depth: int = 50, limit: int = 10, mode: Literal["bm25", "dense", "hybrid"] = "hybrid",
) -> list[RetrievalCandidate]:
    query, expr, output = validate_parameters(query, rrf_k, limit, bm25_depth, dense_depth), conditions.expression(catalog), list(rt.MAPPING_FIELDS)
    ri.require(mode in ("bm25", "dense", "hybrid"), "非法检索路径")
    if mode == "hybrid":
        reqs = [AnnSearchRequest(data=[query], anns_field="sparse", param={"metric_type": "BM25", "params": {}}, limit=bm25_depth, expr=expr), AnnSearchRequest(data=[vector], anns_field="dense", param={"metric_type": "COSINE", "params": {}}, limit=dense_depth, expr=expr)]
        result = await db.call("hybrid_search", collection, reqs=reqs, ranker=RRFRanker(k=rrf_k), limit=limit, output_fields=output, consistency_level="Strong")
    else:
        bm25 = mode == "bm25"
        result = await db.call("search", collection, data=[query] if bm25 else [vector], anns_field="sparse" if bm25 else "dense", search_params={"metric_type": "BM25" if bm25 else "COSINE", "params": {}}, filter=expr, limit=limit, output_fields=output, consistency_level="Strong")
    ri.require(len(result) == 1 and len(result[0]) <= limit, "检索结果数量不符")
    candidates, seen, prev = [], set(), math.inf
    for hit in result[0]:
        ex = catalog.get(eid) if isinstance(eid := hit["id"], str) else None
        ri.require(ex is not None and eid not in seen and conditions.matches(ex), "候选目录身份错误、重复或违反硬约束")
        ri.require(all(hit["entity"][f] == getattr(ex, f) for f in rt.MAPPING_FIELDS), "候选真实字段不符")
        ri.require(isinstance(score := hit["distance"], (int, float)) and math.isfinite(score) and score <= prev, "候选分数或排序不符")
        prev = score
        seen.add(eid)
        candidates.append(RetrievalCandidate(id=eid, score=score, name=ex.name, **{f: getattr(ex, f) for f in rt.MAPPING_FIELDS}))
    return candidates

class HybridRetriever:
    # Caches validated (collection, manifest_json) so steady-state queries skip full readback.
    def __init__(self, db: ri.MilvusConnection, corpus: ri.RetrievalCorpus, embedding: EmbeddingClient) -> None:
        self.db, self.corpus, self.embedding, self._validated, self._validation_lock = db, corpus, embedding, None, asyncio.Lock()

    @classmethod
    async def open(cls, db: ri.MilvusConnection, corpus: ri.RetrievalCorpus, embedding: EmbeddingClient) -> "HybridRetriever":
        await (retriever := cls(db, corpus, embedding))._validate_published()
        return retriever

    async def _manifest_identity(self, collection: str) -> tuple[tuple[str, str], dict]:
        self.corpus.validate_sources()
        expected = self.corpus.compatibility(self.embedding, await self.db.call("get_server_version"))
        return (collection, ri.json_text(await ri.validated_manifest(self.db, collection, expected))), expected

    async def _ensure_collection(self, collection: str) -> tuple[str, str]:
        async with self._validation_lock:
            identity, expected = await self._manifest_identity(collection)
            if identity != self._validated:
                self._validated = (collection, ri.json_text(await ri.validate_index(self.db, collection, self.corpus, expected)))
            return self._validated

    async def _validate_published(self) -> tuple[str, str]:
        return await self._ensure_collection(await ri.published_collection(self.db))

    def validation_identity(self) -> tuple[str, str]:
        ri.require(self._validated is not None, "检索实例尚未完成发布校验")
        return self._validated

    async def search(self, query: str, *, conditions: SearchConditions = SearchConditions(), rrf_k: int = 60, bm25_depth: int = 50, dense_depth: int = 50, limit: int = 10, signal: Event | None = None) -> SearchRecall:
        check_cancelled(signal)
        query = validate_parameters(query, rrf_k, limit, bm25_depth, dense_depth)
        conditions.expression(self.corpus.catalog)
        collection, manifest_json = await self._validate_published()
        check_cancelled(signal)
        eligible = any(conditions.matches(ex) for ex in self.corpus.catalog.all())
        check_cancelled(signal)
        if not eligible:
            return SearchRecall([], collection, manifest_json)
        vector = await _encode_cancellable(self.embedding, query, signal)
        check_cancelled(signal)
        return SearchRecall(await search_vectors(self.db, collection, self.corpus.catalog, query, vector, conditions=conditions, rrf_k=rrf_k, bm25_depth=bm25_depth, dense_depth=dense_depth, limit=limit), collection, manifest_json)
