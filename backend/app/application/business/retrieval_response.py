import json
import math
from dataclasses import make_dataclass

from app.application.business.catalog import Catalog
from app.application.business.retrieval_conditions import EvaluatedConditions
from app.application.business.retrieval_search import RetrievalCandidate
from app.domain.business import errors as be
from app.domain.business import models as bm

CANDIDATE_POOL_LIMIT, SEARCH_LIMIT, SEARCH_BUDGET, DETAILS_LIMIT, DETAILS_BUDGET = 20, 5, 4000, 5, 7000
SearchStage = make_dataclass("SearchStage", [("candidate_pool", tuple[RetrievalCandidate, ...]), ("final_input", tuple[RetrievalCandidate, ...]), ("response", bm.ExerciseSearchResult), ("rerank", object), ("rerank_identity", object)], frozen=True)
SearchObservation = make_dataclass("SearchObservation", [("tool_call_id", str | None), ("arguments", bm.CatalogSearchArguments), ("stage", SearchStage), ("collection", str), ("manifest_json", str)], frozen=True)

def _req(condition: bool, message: str, exc: type[Exception] = ValueError) -> None:
    if not condition:
        raise exc(message)

def encoded_length(payload: object) -> int:
    return len(json.dumps(payload, ensure_ascii=False, allow_nan=False))

def _matches(candidate: RetrievalCandidate, evaluated: EvaluatedConditions) -> list[str]:
    return [*(f"{f}={getattr(candidate, f)}" for f in evaluated.filtered_fields), *evaluated.condition_notes]

def build_search_result(candidates: list[RetrievalCandidate], evaluated: EvaluatedConditions, *, limit: int = SEARCH_LIMIT, budget: int = SEARCH_BUDGET) -> bm.ExerciseSearchResult:
    items: list[bm.ExerciseMatch] = []
    for c in candidates[:limit]:
        item = bm.ExerciseMatch(id=c.id, name=c.name, equipment=c.equipment, target=c.target, matches=_matches(c, evaluated))
        if encoded_length(bm.ExerciseSearchResult(items=[*items, item], has_more=len(candidates) > len(items) + 1).model_dump()) > budget:
            break
        items.append(item)
    return bm.ExerciseSearchResult(items=items, has_more=len(candidates) > len(items))

def _reranked_candidates(pool: tuple[RetrievalCandidate, ...], rerank) -> list[RetrievalCandidate]:
    _req(isinstance(scored := rerank.scored, tuple) and len(scored) == len(pool), "重排结果必须为与候选池等长的元组")
    by_id: dict[str, RetrievalCandidate] = {}
    for c in pool:
        _req(c.id not in by_id, f"候选池 ID 重复: {c.id}")
        by_id[c.id] = c
    seen_ids, seen_ranks, prev, ordered = set(), set(), None, []
    for row in scored:
        eid, score, rank = row.id, row.rerank_score, row.rrf_rank
        _req(isinstance(eid, str) and eid in by_id and eid not in seen_ids, f"重排结果 ID 非法或重复: {eid}")
        _req(not isinstance(rank, bool) and isinstance(rank, int) and 0 <= rank < len(pool) and rank not in seen_ranks and pool[rank].id == eid, f"重排原排名非法或重复: {rank}")
        _req(not isinstance(score, bool) and isinstance(score, (int, float)) and math.isfinite(val := float(score)) and 0.0 <= val <= 1.0, "重排分数必须为 0 到 1 之间的有限值")
        _req(prev is None or val <= prev[0], "重排结果未按分数降序排列")
        _req(prev is None or val != prev[0] or rank >= prev[1], "重排同分未保持原 RRF 顺序")
        prev, ordered = (val, rank), [*ordered, by_id[eid]]
        seen_ids.add(eid)
        seen_ranks.add(rank)
    _req(seen_ids == set(by_id) and len(seen_ranks) == len(pool), "重排结果未完整覆盖候选池")
    return ordered

def build_search_stage(candidates: list[RetrievalCandidate], evaluated: EvaluatedConditions, *, rerank, threshold: float | None, limit: int = SEARCH_LIMIT, budget: int = SEARCH_BUDGET, rerank_identity=None) -> SearchStage:
    _req((rerank is None) == (rerank_identity is None), "重排结果与配置身份必须同时提供")
    pool = tuple(candidates[:CANDIDATE_POOL_LIMIT])
    eligible = [c for c in (list(pool) if rerank is None else _reranked_candidates(pool, rerank)) if threshold is None or c.score >= threshold]
    response = build_search_result(eligible, evaluated, limit=limit, budget=budget)
    return SearchStage(pool, tuple(eligible[: len(response.items)]), response, rerank, rerank_identity)

def build_details_result(ids: list[str], catalog: Catalog, *, budget: int = DETAILS_BUDGET) -> bm.ExerciseDetailResult:
    resolved = []
    for eid in ids:
        _req((exercise := catalog.get(eid)) is not None, "ids: 动作 ID 不存在于动作目录。", be.ExerciseNotFound)
        resolved.append(exercise)
    items: list[bm.CatalogExercise] = []
    for exercise in resolved:
        remaining = ids[len(items) + 1 :]
        if encoded_length(bm.ExerciseDetailResult(items=[*items, exercise], has_more=bool(remaining), remaining_ids=remaining).model_dump()) > budget:
            _req(bool(items), "ids: 单条完整动作详情超出响应预算。", be.ExerciseDetailsTooLarge)
            break
        items.append(exercise)
    remaining = ids[len(items) :]
    return bm.ExerciseDetailResult(items=items, has_more=bool(remaining), remaining_ids=remaining)
