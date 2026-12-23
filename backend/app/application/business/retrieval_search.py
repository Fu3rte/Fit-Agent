import asyncio
import math
from contextlib import suppress
from dataclasses import dataclass, make_dataclass
from pathlib import Path
from threading import Event
from typing import Any

from app.ai.types import check_cancelled
from app.application.business import retrieval_fts as rf
from app.application.business import retrieval_index as ri
from app.application.business import retrieval_text as rt
from app.application.business.catalog import Catalog

SEARCH_CANCEL_POLL_SECONDS = 0.05
RetrievalCandidate = make_dataclass(
    "RetrievalCandidate",
    [("id", str), ("score", float), ("name", str), *((f, str) for f in rt.MAPPING_FIELDS)],
    frozen=True,
)
SearchRecall = make_dataclass(
    "SearchRecall",
    [("candidates", list[RetrievalCandidate]), ("collection", str), ("manifest_json", str)],
    frozen=True,
)
SearchExecution = make_dataclass(
    "SearchExecution",
    [
        ("candidates", list[RetrievalCandidate]),
        ("collection", str),
        ("manifest_json", str),
        ("rerank", object),
        ("rerank_identity", object),
    ],
    frozen=True,
)


@dataclass(frozen=True)
class SearchConditions:
    equipment: str | None = None
    body_part: str | None = None
    target: str | None = None
    muscle_group: str | None = None
    available_equipment: tuple[str, ...] | None = None
    excluded_ids: tuple[str, ...] = ()

    def validate(self, catalog: Catalog) -> None:
        for f in rt.MAPPING_FIELDS:
            if (v := getattr(self, f)) is not None:
                ri.require(isinstance(v, str) and v in {getattr(i, f) for i in catalog.all()}, f"非法字段值: {f}")
        if self.available_equipment is not None:
            ri.require(
                isinstance(self.available_equipment, (list, tuple, set, frozenset))
                and all(isinstance(v, str) and v in catalog.equipment for v in self.available_equipment),
                "有效器械集合非法",
            )
        ri.require(
            isinstance(self.excluded_ids, (list, tuple, set, frozenset))
            and all(isinstance(v, str) and v in catalog.exercise_ids for v in self.excluded_ids)
            and len(self.excluded_ids) == len(set(self.excluded_ids)),
            "排除 ID 非法或重复",
        )

    def sql_where(self, catalog: Catalog) -> tuple[str, list[Any]]:
        self.validate(catalog)
        clauses: list[str] = []
        params: list[Any] = []
        for f in rt.MAPPING_FIELDS:
            if (v := getattr(self, f)) is not None:
                clauses.append(f"a.{f} = ?")
                params.append(v)
        if self.available_equipment is not None:
            ordered = sorted(self.available_equipment)
            if not ordered:
                return " AND 1 = 0", []
            placeholders = ",".join("?" for _ in ordered)
            clauses.append(f"a.equipment IN ({placeholders})")
            params.extend(ordered)
        if self.excluded_ids:
            ordered = sorted(self.excluded_ids)
            placeholders = ",".join("?" for _ in ordered)
            clauses.append(f"a.id NOT IN ({placeholders})")
            params.extend(ordered)
        if not clauses:
            return "", []
        return " AND " + " AND ".join(clauses), params

    def matches(self, exercise) -> bool:
        return (
            all((v := getattr(self, f)) is None or getattr(exercise, f) == v for f in rt.MAPPING_FIELDS)
            and (self.available_equipment is None or exercise.equipment in self.available_equipment)
            and exercise.id not in self.excluded_ids
        )


def validate_query(query: str, limit: int) -> str:
    ri.require(isinstance(query, str) and bool(rt.normalize(query)), "查询文本不得为空")
    ri.require(not isinstance(limit, bool) and isinstance(limit, int) and 0 < limit <= 16384, "limit 必须为 1..16384 的整数")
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


class FtsRetriever:
    # Wraps local SQLite FTS5 index with corpus snapshot verification and thread-safe async search.
    def __init__(self, corpus: ri.RetrievalCorpus, engine: rf.FtsIndexEngine, manifest_json: str, db_path: Path) -> None:
        self.corpus = corpus
        self._engine = engine
        self._db_path = db_path
        self._validated: tuple[str, str] = (rf.FTS_COLLECTION, manifest_json)
        self._lock = asyncio.Lock()

    @classmethod
    async def open(cls, corpus: ri.RetrievalCorpus, db_path: Path = rf.DEFAULT_FTS_DB_PATH) -> "FtsRetriever":
        def _init() -> tuple[rf.FtsIndexEngine, str]:
            corpus.validate_sources()
            manifest_json = rf.ensure_fts_database(corpus, db_path)
            engine = rf.FtsIndexEngine(db_path, rt.load_mappings())
            return engine, manifest_json

        engine, manifest_json = await asyncio.to_thread(_init)
        return cls(corpus, engine, manifest_json, db_path)

    async def close(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._engine.close)

    def validation_identity(self) -> tuple[str, str]:
        return self._validated

    async def search(
        self,
        query: str,
        *,
        conditions: SearchConditions = SearchConditions(),
        limit: int = 20,
        signal: Event | None = None,
    ) -> SearchRecall:
        check_cancelled(signal)
        normalized = validate_query(query, limit)
        where_sql, where_params = conditions.sql_where(self.corpus.catalog)
        self.corpus.validate_sources()
        collection, manifest_json = self._validated
        check_cancelled(signal)
        if not any(conditions.matches(ex) for ex in self.corpus.catalog.all()):
            return SearchRecall([], collection, manifest_json)

        async with self._lock:
            raw_hits = await _await_cancellable(
                asyncio.to_thread(self._engine.search_sync, normalized, where_sql, where_params, limit),
                signal,
                SEARCH_CANCEL_POLL_SECONDS,
            )
        check_cancelled(signal)

        candidates: list[RetrievalCandidate] = []
        seen: set[str] = set()
        prev = math.inf
        for eid, score in raw_hits:
            ex = self.corpus.catalog.get(eid)
            ri.require(ex is not None and eid not in seen and conditions.matches(ex), "候选目录身份错误、重复或违反硬约束")
            ri.require(math.isfinite(score) and score <= prev, "候选分数或排序不符")
            prev = score
            seen.add(eid)
            candidates.append(
                RetrievalCandidate(id=eid, score=score, name=ex.name, **{f: getattr(ex, f) for f in rt.MAPPING_FIELDS})
            )
        return SearchRecall(candidates, collection, manifest_json)
