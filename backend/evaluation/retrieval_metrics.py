import math
from importlib.metadata import version
from statistics import mean

from mteb._evaluators.retrieval_metrics import calculate_retrieval_scores, mrr

from evaluation.contracts import (
    RETRIEVAL_METRICS,
    RetrievalInput,
    RetrievalMetric,
    RetrievalResult,
)

DEFAULT_KS = (5,)
GAIN = {1: 1, 2: 3, 3: 7}
FIELDS = {"hit": "success", "recall": "recall", "precision": "P", "mrr": None, "ndcg": "ndcg_cut"}
CANDIDATE_K = 20
FINAL_K = 5


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def metric_aliases(ks) -> dict[str, str]:
    return {f"{name}@{k}": f"{field}_{k}" if field else f"MRR@{k}" for k in ks for name, field in FIELDS.items()}


def _rank_scores(ids: list[str]) -> dict[str, float]:
    return {eid: float(len(ids) - rank) for rank, eid in enumerate(ids)}


def _qrels(item: RetrievalInput) -> dict[str, int]:
    return {label.exercise_id: GAIN[label.grade] for label in item.positive_labels}


def _checked(value: float, qid: str, name: str) -> float:
    require(math.isfinite(value) and 0 <= value <= 1, f"指标超出范围: {qid}/{name}")
    return value


def evaluate_staged(items: list[RetrievalInput]) -> list[RetrievalResult]:
    require(bool(items), "评测查询为空")
    qids = [item.query_id for item in items]
    require(len(set(qids)) == len(qids), "查询 ID 重复")
    labelled = [item for item in items if not item.expect_empty]
    candidate_scores = final_scores = None
    mrr_values: list[float] = []
    if labelled:
        qrels = {item.query_id: _qrels(item) for item in labelled}
        cand_res = {item.query_id: _rank_scores(item.candidate_pool) for item in labelled}
        final_res = {item.query_id: _rank_scores(item.final_model_input) for item in labelled}
        candidate_scores = calculate_retrieval_scores(cand_res, qrels, [CANDIDATE_K])
        final_scores = calculate_retrieval_scores(final_res, qrels, [FINAL_K])
        mrr_values = mrr(qrels, final_res, [FINAL_K])[f"MRR@{FINAL_K}"]
        require(len(mrr_values) == len(labelled), "MRR 逐查询数量不一致")
        for item in labelled:
            require(item.query_id in candidate_scores.all_scores and item.query_id in final_scores.all_scores, f"评分结果缺少查询: {item.query_id}")
    positions = {item.query_id: idx for idx, item in enumerate(labelled)}
    results = []
    for item in items:
        if item.expect_empty:
            results.append(RetrievalResult(query_id=item.query_id, scenario_id=item.scenario_id, expect_empty=True, candidate_pool=item.candidate_pool, final_model_input=item.final_model_input, metrics=[], false_return=bool(item.final_model_input)))
            continue
        raw_c, raw_f = candidate_scores.all_scores[item.query_id], final_scores.all_scores[item.query_id]
        raw_map = {"recall@20": raw_c["recall_20"], "hit@5": raw_f["success_5"], "mrr@5": mrr_values[positions[item.query_id]], "ndcg@5": raw_f["ndcg_cut_5"], "precision@5": raw_f["P_5"]}
        values = {name: _checked(float(val), item.query_id, name) for name, val in raw_map.items()}
        results.append(RetrievalResult(
            query_id=item.query_id, scenario_id=item.scenario_id, expect_empty=False,
            candidate_pool=item.candidate_pool, final_model_input=item.final_model_input,
            metrics=[RetrievalMetric(name=n, stage="candidate_pool" if n == "recall@20" else "final_model_input", k=CANDIDATE_K if n == "recall@20" else FINAL_K, value=values[n]) for n in RETRIEVAL_METRICS],
        ))
    return results


def evaluate(item: RetrievalInput) -> RetrievalResult:
    return evaluate_staged([item])[0]


def score_legacy(queries: list[dict], rankings: dict[str, list[str]], ks=DEFAULT_KS) -> dict:
    require(bool(queries), "评测查询为空")
    require(bool(ks) and all(type(k) is int and k > 0 for k in ks), "k 必须为正整数")
    qids = [item["id"] for item in queries]
    require(len(set(qids)) == len(qids), "查询 ID 重复")
    require(set(rankings) == set(qids), "检索结果必须逐条覆盖查询，缺失结果不能视为空返回")
    labelled, rows = [], {}
    for item in queries:
        qid, ids, labels, tags = item["id"], rankings[item["id"]], item["labels"], item.get("tags", [])
        require(isinstance(ids, list) and all(isinstance(e, str) and e for e in ids), f"候选必须为有序非空字符串列表: {qid}")
        require(len(set(ids)) == len(ids), f"候选 ID 重复: {qid}")
        require(len({lb["id"] for lb in labels}) == len(labels) and all(isinstance(lb["id"], str) and lb["id"] and type(lb["grade"]) is int and 1 <= lb["grade"] <= 3 for lb in labels), f"金标非法或重复: {qid}")
        require(bool(labels) != item["expect_empty"], f"必须为有金标或预期空结果查询: {qid}")
        require(isinstance(tags, list) and all(isinstance(t, str) and t for t in tags) and len(tags) == len(set(tags)), f"标签非法或重复: {qid}")
        require("intent" in item or tags, f"必须提供 intent 或 tags: {qid}")
        rows[qid] = {"id": qid, "intent": item.get("intent"), "tags": list(tags), "split": item["split"], "family": item["family"], "expected_ids": {lb["id"]: lb["grade"] for lb in labels}, "returned_ids": ids, "scores": {"false_return": float(bool(ids))} if item["expect_empty"] else {}}
        if not item["expect_empty"]:
            labelled.append(item)
    aliases = metric_aliases(ks)
    if labelled:
        qrels = {item["id"]: {eid: GAIN[g] for eid, g in rows[item["id"]]["expected_ids"].items()} for item in labelled}
        limit = max(ks)
        results = {item["id"]: _rank_scores(rankings[item["id"]][:limit]) for item in labelled}
        mrr_order = [item["id"] for item in labelled]
        result = calculate_retrieval_scores(results, qrels, list(ks))
        mrr_values = mrr(qrels, results, list(ks))
        for k in ks:
            require(len(mrr_values[aliases[f"mrr@{k}"]]) == len(mrr_order), f"MRR@{k} 逐查询数量不一致")
        for idx, qid in enumerate(mrr_order):
            require(qid in result.all_scores, f"评分结果缺少查询: {qid}")
            raw = result.all_scores[qid]
            scores = {key: float(raw[aliases[key]]) for key in (f"{n}@{k}" for k in ks for n in FIELDS if n != "mrr")}
            scores |= {f"mrr@{k}": float(mrr_values[aliases[f"mrr@{k}"]][idx]) for k in ks}
            require(all(math.isfinite(v) and 0 <= v <= 1 for v in scores.values()), f"指标超出范围: {qid}")
            rows[qid]["scores"] = scores

    def summarize(selected: list[dict]) -> dict:
        pos = [r for r in selected if r["expected_ids"]]
        emp = [r for r in selected if not r["expected_ids"]]
        return {"queries": len(selected), "with_labels": len(pos), "empty_expectation_queries": len(emp), **{k: mean(r["scores"][k] for r in pos) if pos else None for k in aliases}, "false_return_rate": mean(r["scores"]["false_return"] for r in emp) if emp else None}

    all_rows = list(rows.values())
    return {
        "engine": {
            "name": "mteb", "version": version("mteb"), "entry": "mteb._evaluators.retrieval_metrics.calculate_retrieval_scores",
            "mrr_entry": "mteb._evaluators.retrieval_metrics.mrr", "aliases": aliases, "relevance": "grade>=1",
            "ndcg_gain": "2^grade-1", "gain_mapping": {str(g): gain for g, gain in GAIN.items()},
            "precision_denominator": "k", "averaging": "macro over labelled queries from per-query raw scores; expect_empty scored separately",
            "truncation": "top-k by final response order", "mrr_alignment": "results insertion order", "identity": "historical_single_stage",
        },
        "overall": summarize(all_rows),
        "by_intent": {i: summarize([r for r in all_rows if r["intent"] == i]) for i in sorted({it["intent"] for it in queries if it.get("intent") is not None})},
        "by_tag": {t: summarize([r for r in all_rows if t in r["tags"]]) for t in sorted({t for it in queries for t in it.get("tags", [])})},
        "per_query": rows,
    }
