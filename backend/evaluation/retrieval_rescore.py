import hashlib
import io
import json
import math
import os
import subprocess
from collections import Counter
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

import jsonlines

from app.application.business import retrieval_text as rt
from app.application.business.catalog import Catalog
from app.application.business.retrieval_response import (
    CANDIDATE_POOL_LIMIT,
    SEARCH_LIMIT,
)
from evaluation import retrieval_support as support
from evaluation.dataset import (
    EvaluationDataset,
    load_for_evaluation,
    qrel_digest,
    query_digest,
    scenario_digest,
)
from evaluation.retrieval import (
    RERANK_GROUP,
    SCHEMA_STAGED,
    STAGED_METRICS,
    _group_threshold,
    _validate_staged_evidence,
    bind_dataset,
    validate_projections,
)
from evaluation.retrieval_metrics import require

SCHEMA_RESCORE = "fit-agent-retrieval-rescore-staged-1"
SCHEMA_REVIEW_DRAFT = "fit-agent-retrieval-review-draft-1"
FOLLOWUP_DIR = "followup"
MARKER_PREFIX = "retrieval-rescore-followup"
TEST_REPORT_REFERENCE = "tmp/retrieval-metrics-rescore-fix/report.md"
GRADE_RULES = {
    3: "高度相关：动作与查询目标、条件及用途直接一致",
    2: "相关：动作满足查询意图，存在非关键差异",
    1: "弱相关：仅部分满足查询意图或条件",
    0: "已审阅且不相关：动作不能满足查询意图或条件",
}
NEW_REQUESTS = {"embedding": 0, "rerank": 0, "generation_model": 0, "judge": 0, "langsmith": 0, "milvus": 0, "network": 0}

def now() -> str:
    return datetime.now(UTC).isoformat()

def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()

def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))

def _json_text(document: object, *, indent: int | None = 2) -> str:
    return json.dumps(document, ensure_ascii=False, allow_nan=False, indent=indent, separators=(",", ": ") if indent is not None else (",", ":")) + "\n"

def _jsonl_dumps(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":"))

def _jsonl_text(rows: list[dict]) -> str:
    buf = io.StringIO()
    writer = jsonlines.Writer(buf, dumps=_jsonl_dumps)
    for row in rows:
        writer.write(row)
    return buf.getvalue()

def _fmt(number) -> str:
    return "未测" if number is None else f"{number:.6f}"

def _metrics_cells(row: dict) -> tuple[str, list[str], str]:
    overall = row["metrics"]["overall"] if row["metrics"] is not None else None
    counts = f"{overall['with_labels']} / {overall['empty_expectation_queries']}" if overall is not None else f"{row['metric_denominators']['ranking_with_labels']} / {row['metric_denominators']['expect_empty_false_return']}"
    values = [_fmt(overall[n]) if overall is not None else "未测" for n in STAGED_METRICS]
    return counts, values, _fmt(overall["false_return_rate"]) if overall is not None else "未测"

def _dataset_digest(dataset: EvaluationDataset) -> dict:
    files = dataset.manifest["files"]
    return {"version": dataset.version, "version_dir": dataset.identity()["version_dir"], "manifest_sha256": dataset.manifest_sha256, "content_sha256": dataset.content_sha256, "corpus_sha256": dataset.corpus_sha256, "queries_sha256": files["queries"]["sha256"], "qrels_sha256": files["qrels"]["sha256"], "corpus_file_sha256": files["corpus"]["sha256"], "scenarios_sha256": files["scenarios"]["sha256"], "release_decision_ref": dataset.manifest["release"]["decision_ref"]}

def _implementation_identity() -> dict:
    paths = [
        *sorted((support.BACKEND / "app/application/business").glob("retrieval_*.py")),
        support.BACKEND / "app/application/business/catalog.py", support.BACKEND / "app/domain/business/models.py",
        support.BACKEND / "evaluation/contracts.py", support.BACKEND / "evaluation/dataset.py",
        support.BACKEND / "evaluation/retrieval.py", support.BACKEND / "evaluation/retrieval_metrics.py",
        support.BACKEND / "evaluation/retrieval_rescore.py", support.BACKEND / "evaluation/retrieval_support.py",
        *sorted((support.BACKEND / "dataset/evaluation/schemas").glob("*.schema.json")), support.BACKEND / "uv.lock",
    ]
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=support.REPO, check=True, capture_output=True, text=True, timeout=30).stdout.strip()
    status = subprocess.run(["git", "status", "--porcelain"], cwd=support.REPO, check=True, capture_output=True, text=True, timeout=30).stdout
    files = {p.relative_to(support.BACKEND).as_posix(): support.sha256(p) for p in paths}
    versions = {n: version(n) for n in ("jsonlines", "jsonschema", "mteb", "pydantic")}
    lock_sha = support.sha256(support.BACKEND / "uv.lock")
    digest = support.sha256_text(support.json_text({"head": head, "files": files, "versions": versions, "lockfile_sha256": lock_sha}))
    return {"head": head, "worktree_dirty": bool(status.strip()), "files": files, "versions": versions, "lockfile_sha256": lock_sha, "digest": digest}

def _query_business(query: dict) -> dict:
    return {k: v for k, v in query.items() if k not in ("review", "judgement_scope")}

def _qrel_business(qrel: dict) -> dict:
    return {k: v for k, v in qrel.items() if k != "review"}

def _scenario_digests(dataset: EvaluationDataset) -> dict[str, str]:
    return {s["scenario_id"]: scenario_digest(s, dataset.attachment_hashes(s)) for s in dataset.scenarios}

def _asset_declarations(dataset: EvaluationDataset) -> dict[str, tuple[str, str]]:
    return {r["asset_id"]: (r["path"], r["sha256"]) for r in dataset.manifest["assets"]}

def _source_history_usage(document: dict) -> dict:
    requests = total_tokens = evidence_count = 0
    prompt_tokens: list[int | None] = []
    empty_pools = {}
    for group, result in document["groups"].items():
        empty_pools[group] = sum(1 for p in result["projections"].values() if not p["candidate_pool"])
        for p in result["projections"].values():
            rerank = p.get("rerank")
            if isinstance(rerank, dict):
                evidence_count += 1
                usage = rerank["usage"]
                requests += usage["requests"]
                total_tokens += usage["total_tokens"]
                prompt_tokens.append(usage.get("prompt_tokens"))
    reported_prompt = None if not prompt_tokens or any(v is None for v in prompt_tokens) else sum(prompt_tokens)
    return {"historical_only": True, "embedding_requests": document.get("embedding_requests"), "rerank_requests_recorded": requests, "rerank_total_tokens_recorded": total_tokens, "rerank_prompt_tokens_recorded": reported_prompt, "rerank_projection_count": evidence_count, "empty_pools_by_group": empty_pools, "source_started_at": document.get("started_at"), "source_finished_at": document.get("finished_at")}

def _validate_source(source_path: Path) -> tuple[dict, EvaluationDataset, str]:
    source_sha = support.sha256(source_path)
    document = support.load_document(source_path)
    require(document.get("schema") == SCHEMA_STAGED, "rescore-staged 只接受两阶段冻结证据")
    require(isinstance(document.get("groups"), dict) and bool(document["groups"]), "缺少检索组")
    qids = document.get("query_ids")
    require(isinstance(qids, list) and bool(qids) and len(set(qids)) == len(qids), "缺少或重复查询列表")
    _validate_staged_evidence(document)
    original = bind_dataset(document)
    require(original.content_sha256 == document["dataset"]["content_sha256"], "原始数据内容摘要无法复现")
    return document, original, source_sha

def _validate_compatibility(source: dict, original: EvaluationDataset, scoring: EvaluationDataset) -> tuple[dict, list[dict]]:
    src_qids = list(source["query_ids"])
    sc_qids = [q["query_id"] for q in scoring.queries]
    require(len(sc_qids) == len(set(sc_qids)), "评分数据查询 ID 重复")
    src_set = set(src_qids)
    require(src_set <= set(sc_qids), "评分数据缺少冻结证据中的查询")
    require([q for q in sc_qids if q in src_set] == src_qids, "评分数据查询顺序与冻结证据不一致")
    orig_q = {q["query_id"]: q for q in original.queries}
    sc_q = {q["query_id"]: q for q in scoring.queries}
    for qid in src_qids:
        require(_query_business(orig_q[qid]) == _query_business(sc_q[qid]), f"评分数据查询正文、用途或条件漂移: {qid}")
    require(original.corpus_sha256 == scoring.corpus_sha256, "评分数据语料快照漂移")
    require(original.manifest["source"] == scoring.manifest["source"], "评分数据动作事实或编码语义来源漂移")
    require(_scenario_digests(original) == _scenario_digests(scoring), "评分数据场景内容或引用附件漂移")
    require(_asset_declarations(original) == _asset_declarations(scoring), "评分数据附件集合漂移")
    orig_qr = {(r["query_id"], r["corpus_id"]): r for r in original.qrels}
    sc_qr = {(r["query_id"], r["corpus_id"]): r for r in scoring.qrels}
    require(len(orig_qr) == len(original.qrels) and len(sc_qr) == len(scoring.qrels), "金标组合重复")
    for key, orig in orig_qr.items():
        cur = sc_qr.get(key)
        require(cur is not None, f"评分数据删除了已有金标: {key[0]}/{key[1]}")
        require(_qrel_business(cur) == _qrel_business(orig), f"评分数据修改了已有金标: {key[0]}/{key[1]}")
    added_keys = sorted(set(sc_qr) - set(orig_qr))
    added_qrels = [sc_qr[k] for k in added_keys]
    for qrel in added_qrels:
        rev = qrel["review"]
        require(rev["status"] == "approved" and rev["reviewer_type"] == "user" and rev["reviewer"] and rev["decision_ref"], "新增金标未经用户批准或缺少决定引用")
        require(rev["content_sha256"] == qrel_digest(qrel), "新增金标批准摘要与内容不一致")
    added_queries = {qr["query_id"] for qr in added_qrels}
    for qid in added_queries:
        related = [qr for qr in scoring.qrels if qr["query_id"] == qid]
        require(sc_q[qid]["review"]["content_sha256"] == query_digest(sc_q[qid], related), f"补标后查询审阅摘要未更新: {qid}")
    params = source.get("parameters")
    require(isinstance(params, dict), "冻结证据缺少检索参数")
    require(params.get("candidate_pool_limit") == CANDIDATE_POOL_LIMIT and params.get("final_input_limit") == SEARCH_LIMIT, "冻结候选池或最终输入预算与评分预算不一致")
    threshold = params.get("threshold")
    require(threshold is None or (type(threshold) in (int, float) and math.isfinite(threshold)), "冻结门槛非法")
    src_pairs = {(qid, cid) for g in source["groups"].values() for qid, p in g["projections"].items() for cid in p["candidate_pool"]}
    in_pools = sum(1 for k in added_keys if k in src_pairs)
    return {"source_evidence_valid": True, "source_dataset_identity_verified": True, "scoring_dataset_approved": True, "query_ids_compatible": True, "query_business_fields_equal": True, "corpus_identity_equal": True, "source_facts_and_encoding_equal": True, "scenarios_equal": True, "assets_equal": True, "existing_labels_unchanged": True, "added_labels_approved": True, "added_label_count": len(added_keys), "added_label_grades": dict(sorted(Counter(q["grade"] for q in added_qrels).items())), "queries_with_added_labels": sorted(added_queries), "added_labels_in_source_pools": in_pools, "added_labels_outside_source_pools": len(added_keys) - in_pools, "budget_limits_compatible": True, "thresholds_compatible": True, "same_pool_evidence_valid": True}, added_qrels

def _eligible_queries(query_ids: list[str], projections: dict, scoring: EvaluationDataset) -> tuple[list[str], dict[str, dict]]:
    reviewed = scoring.reviewed_corpus_ids()
    eligible, excluded = [], {}
    for qid in query_ids:
        missing = [cid for cid in projections[qid]["candidate_pool"] if cid not in reviewed.get(qid, ())]
        if missing:
            excluded[qid] = {"reason": "unreviewed_candidates", "missing_candidates": missing}
        else:
            eligible.append(qid)
    return eligible, excluded

def _score_subset(scoring: EvaluationDataset, projections: dict, eligible_ids: list[str], catalog: Catalog, mappings: dict, threshold: float | None) -> dict | None:
    if not eligible_ids:
        return None
    selected_set = set(eligible_ids)
    scoring_map = {item["id"]: item for item in scoring.scoring_queries()}
    evaluated = {q["query_id"]: support.dataset_conditions(q, catalog, mappings) for q in scoring.queries if q["query_id"] in selected_set}
    return validate_projections([scoring_map[q] for q in eligible_ids], {q: projections[q] for q in eligible_ids}, catalog, evaluated, threshold)

def _group_diagnostic(source: dict, scoring: EvaluationDataset, group: str, projections: dict, query_ids: list[str], catalog: Catalog, mappings: dict) -> dict:
    eligible, excluded = _eligible_queries(query_ids, projections, scoring)
    metrics = _score_subset(scoring, projections, eligible, catalog, mappings, _group_threshold(source, group))
    scoring_map = {item["query_id"]: item for item in scoring.queries}
    with_labels = sum(1 for q in eligible if not scoring_map[q]["expect_empty"])
    empty_queries = len(eligible) - with_labels
    if metrics is not None:
        overall = metrics["overall"]
        require(overall["queries"] == len(eligible) and overall["with_labels"] == with_labels and overall["empty_expectation_queries"] == empty_queries, f"{group} 诊断分母不一致")
    unknown = {qid: row["missing_candidates"] for qid, row in excluded.items()}
    expected = len(query_ids)
    return {"group": group, "source_status": source["groups"][group]["status"], "status": "diagnostic_available" if metrics is not None else "diagnostic_unavailable", "scope": "full_source_queries" if len(eligible) == expected else "partial_eligible", "expected_query_ids": list(query_ids), "expected_count": expected, "eligible_query_ids": eligible, "eligible_count": len(eligible), "eligible_coverage": len(eligible) / expected, "excluded_query_ids": sorted(excluded), "excluded_count": len(excluded), "exclusion_reasons": excluded, "unreviewed_candidates": unknown, "unreviewed_candidate_count": sum(len(ids) for ids in unknown.values()), "metric_denominators": {"ranking_with_labels": with_labels, "expect_empty_false_return": empty_queries}, "fully_reviewed": len(eligible) == expected, "metrics": metrics}

def _common_intersection(source: dict, scoring: EvaluationDataset, groups: dict[str, dict], projections_by_group: dict[str, dict], query_ids: list[str], catalog: Catalog, mappings: dict) -> dict:
    common = [qid for qid in query_ids if all(qid in set(row["eligible_query_ids"]) for row in groups.values())]
    common_set, scoring_map, result = set(common), {item["query_id"]: item for item in scoring.queries}, {}
    with_labels = sum(1 for q in common if not scoring_map[q]["expect_empty"])
    for group in groups:
        metrics = _score_subset(scoring, projections_by_group[group], common, catalog, mappings, _group_threshold(source, group))
        if metrics is not None:
            require(metrics["overall"]["with_labels"] == with_labels, f"{group} 共同交集有答案分母不一致")
        result[group] = {"status": "diagnostic_available" if metrics is not None else "diagnostic_unavailable", "metrics": metrics, "metric_denominators": {"ranking_with_labels": with_labels, "expect_empty_false_return": len(common) - with_labels}}
    expected = len(query_ids)
    return {"query_ids": common, "count": len(common), "expected_count": expected, "coverage_of_expected": len(common) / expected, "eligible_query_ids_by_group": {g: sorted(common_set & set(r["eligible_query_ids"])) for g, r in groups.items()}, "groups": result}

def _same_pool_comparison(source: dict, scoring: EvaluationDataset, groups: dict[str, dict], projections_by_group: dict[str, dict], query_ids: list[str], catalog: Catalog, mappings: dict) -> dict:
    if RERANK_GROUP not in groups or "hybrid" not in groups:
        return {"status": "not_applicable", "reason": "冻结证据缺少 hybrid 与 hybrid-rerank 同池对照"}
    h_el, r_el = set(groups["hybrid"]["eligible_query_ids"]), set(groups[RERANK_GROUP]["eligible_query_ids"])
    pair_ids = [q for q in query_ids if q in h_el and q in r_el]
    base_projs, rerank_projs = projections_by_group["hybrid"], projections_by_group[RERANK_GROUP]
    for qid in pair_ids:
        require(base_projs[qid]["candidate_pool"] == rerank_projs[qid]["candidate_pool"] and base_projs[qid]["scores"] == rerank_projs[qid]["scores"], f"同池诊断候选或 RRF 分数不一致: {qid}")
    base_m = _score_subset(scoring, base_projs, pair_ids, catalog, mappings, _group_threshold(source, "hybrid"))
    rerank_m = _score_subset(scoring, rerank_projs, pair_ids, catalog, mappings, _group_threshold(source, RERANK_GROUP))
    if base_m is None or rerank_m is None:
        return {"status": "no_eligible_queries", "query_ids": pair_ids, "count": len(pair_ids), "baseline": None, "reranked": None}
    base_rows, rerank_rows = base_m["per_query"], rerank_m["per_query"]
    positive_ids = [q for q in pair_ids if not base_rows[q]["expect_empty"]]
    recall_checks = {}
    for qid in positive_ids:
        br = next(m["value"] for m in base_rows[qid]["metrics"] if m["name"] == "recall@20")
        rr = next(m["value"] for m in rerank_rows[qid]["metrics"] if m["name"] == "recall@20")
        require(br == rr, f"同池诊断 Recall@20 不一致: {qid}")
        recall_checks[qid] = br
    reordered = [q for q in pair_ids if base_projs[q]["final_model_input"] != rerank_projs[q]["final_model_input"]]
    deltas = {n: None if base_m["overall"][n] is None or rerank_m["overall"][n] is None else rerank_m["overall"][n] - base_m["overall"][n] for n in STAGED_METRICS}
    return {
        "status": "diagnostic_available", "scope": "same_frozen_candidate_pool_same_labelled_subset",
        "query_ids": pair_ids, "count": len(pair_ids), "positive_query_count": len(positive_ids),
        "recall_at_20_equal": True, "recall_at_20_by_query": recall_checks,
        "final_input_reordered_query_count": len(reordered), "final_input_reordered_query_ids": reordered,
        "baseline": {"metrics": base_m, "mean": base_m["overall"]}, "reranked": {"metrics": rerank_m, "mean": rerank_m["overall"]},
        "observed_metric_deltas": deltas, "note": "同一冻结候选池与同一已审阅子集上的观测差值；不代表新的真实检索或模型提升。",
    }

def _catalog_index() -> tuple[Catalog, dict[str, int], dict, str]:
    actions_path, supp_path = support.DATASET / "actions.agent.json", support.DATASET / "action-supplements.published.json"
    return (
        Catalog.load(),
        {r["id"]: i for i, r in enumerate(support.load_document(actions_path))},
        {r["id"]: (i, r) for i, r in enumerate(support.load_document(supp_path)["entries"])},
        support.sha256(actions_path),
    )

def _supplement_fact(corpus_id: str, supplement_index: dict, supplements_path: Path, supplements_sha256: str) -> dict | None:
    entry = supplement_index.get(corpus_id)
    if entry is None:
        return None
    pos, row = entry
    english = row.get("english_name")
    return {
        "path": supplements_path.relative_to(support.REPO).as_posix(), "json_pointer": f"/entries/{pos}", "sha256": supplements_sha256,
        "english_name": english.get("text") if isinstance(english, dict) else None,
        "aliases": [{"text": a.get("text"), "lang": a.get("lang")} for a in (row.get("aliases") or []) if isinstance(a, dict)],
    }

def _review_draft(source: dict, scoring: EvaluationDataset, projections_by_group: dict[str, dict], query_ids: list[str], source_sha256: str) -> tuple[list[dict], dict, str]:
    catalog, catalog_indices, supp_index, catalog_sha = _catalog_index()
    supp_path = support.DATASET / "action-supplements.published.json"
    supp_sha = support.sha256(supp_path)
    scoring_map = {q["query_id"]: q for q in scoring.queries}
    unknown_by_group = {g: scoring.unreviewed_candidates({q: p["candidate_pool"] for q, p in projs.items()}) for g, projs in projections_by_group.items()}
    src_unknown_by_group = {g: r.get("unknown_candidates") or {} for g, r in source["groups"].items()}
    records: dict[tuple[str, str], dict] = {}
    for qid in query_ids:
        for group, projs in projections_by_group.items():
            proj = projs[qid]
            missing = set(unknown_by_group[group].get(qid, ()))
            for rank, cid in enumerate(proj["candidate_pool"]):
                if cid not in missing:
                    continue
                rec = records.setdefault((qid, cid), {"appearances": {}})
                rerank = proj.get("rerank")
                rerank_score = next((r["rerank_score"] for r in rerank["scored"] if r["id"] == cid), None) if isinstance(rerank, dict) else None
                rec["appearances"][group] = {"candidate_pool_rank": rank + 1, "final_input_rank": proj["final_model_input"].index(cid) + 1 if cid in proj["final_model_input"] else None, "rrf_score": proj["scores"].get(cid), "rerank_score": rerank_score, "experiment": proj.get("experiment")}
    rows, mappings, eval_cache = [], rt.load_mappings(), {}
    for (qid, cid), rec in records.items():
        query, ex = scoring_map[qid], catalog.get(cid)
        require(ex is not None, f"候选不在动作目录: {cid}")
        evaluated = eval_cache.setdefault(qid, support.dataset_conditions(query, catalog, mappings))
        rows.append({"schema": SCHEMA_REVIEW_DRAFT, "draft_id": str(uuid5(NAMESPACE_URL, f"{source['run_id']}:{qid}:{cid}")), "dedup_key": f"{qid}/{cid}", "query": {"query_id": qid, "text": query["query"], "purpose": query["purpose"], "conditions": query["conditions"], "expect_empty": query["expect_empty"], "tags": list(query["tags"]), "family": query["family"]}, "exercise": {"corpus_id": cid, "name": ex.name, "equipment": ex.equipment, "body_part": ex.body_part, "target": ex.target, "muscle_group": ex.muscle_group, "secondary_muscles": list(ex.secondary_muscles), "load_convention": ex.model_dump(mode="json")["load_convention"], "steps_zh": list(ex.steps.zh), "catalog_ref": {"path": "backend/dataset/actions.agent.json", "json_pointer": f"/{catalog_indices[cid]}", "sha256": catalog_sha}, "supplement_ref": _supplement_fact(cid, supp_index, supp_path, supp_sha)}, "appearances": rec["appearances"], "retrieval_evidence_note": "排名、RRF 分数与重排分数仅作检索证据，不转换为金标等级。", "suggested_grade": None, "suggestion_basis": {"query_intent": {"purpose": query["purpose"], "text": query["query"], "expect_empty": query["expect_empty"]}, "conditions": query["conditions"], "condition_match": evaluated.conditions.matches(ex), "candidate_facts": [f"query={query['query']}", f"name={ex.name}", f"equipment={ex.equipment}", f"body_part={ex.body_part}", f"target={ex.target}", f"muscle_group={ex.muscle_group}"], "grade_rule": GRADE_RULES, "reason": "未获得足以确定 0-3 等级的确定性依据；等待用户审阅。"}, "review_status": "pending_user_review", "review": {"reviewer": None, "reviewer_type": None, "approved_at": None, "decision_ref": None, "content_sha256": None}})
    presence = Counter(len(r["appearances"]) for r in rows)
    grade_counts = Counter("null" if r["suggested_grade"] is None else str(r["suggested_grade"]) for r in rows)
    draft_text = _jsonl_text(rows)
    summary = {"schema": SCHEMA_REVIEW_DRAFT, "source_run_id": source["run_id"], "source_sha256": source_sha256, "path": "review-draft.jsonl", "total_unique_pairs": len(rows), "queries_affected": len({r["query"]["query_id"] for r in rows}), "source_unknown_rows_by_group": {g: sum(len(i) for i in u.values()) for g, u in src_unknown_by_group.items()}, "remaining_unknown_rows_by_group": {g: sum(len(i) for i in u.values()) for g, u in unknown_by_group.items()}, "unique_pairs_by_group": {g: sum(1 for r in rows if g in r["appearances"]) for g in projections_by_group}, "presence_counts": {str(c): presence[c] for c in sorted(presence)}, "suggested_grade_counts": {k: grade_counts[k] for k in ("null", "0", "1", "2", "3")}, "review_status_counts": dict(Counter(r["review_status"] for r in rows)), "draft_sha256": support.sha256_text(draft_text), "rules": {"grades": GRADE_RULES, "retrieval_scores_are_not_labels": True, "unreviewed_is_not_zero": True, "no_model_or_judge_calls": True, "requires_user_approval": True}}
    return rows, summary, draft_text

def _draft_markdown(summary: dict) -> str:
    lines = [
        "# 检索补标草案汇总", "", f"- Schema：`{summary['schema']}`", f"- 来源运行：`{summary['source_run_id']}`",
        f"- 去重后待审组合：{summary['total_unique_pairs']} 条", f"- 涉及查询：{summary['queries_affected']} 条",
        f"- 草案 SHA-256：`{summary['draft_sha256']}`", "", "## 逐组来源", "", "| group | 候选行 | 去重组合 |", "|---|---:|---:|",
        *[f"| {g} | {rows} | {summary['unique_pairs_by_group'][g]} |" for g, rows in summary["remaining_unknown_rows_by_group"].items()],
        "", "## 跨组出现次数", "", "| 出现组数 | 组合数 |", "|---|---:|",
        *[f"| {c} | {t} |" for c, t in summary["presence_counts"].items()],
        "", "## 建议等级", "", "| suggested_grade | 数量 |", "|---|---:|",
        *[f"| {g} | {t} |" for g, t in summary["suggested_grade_counts"].items()],
        "", "全部草案保持 `pending_user_review`；未推断等级、未写入 qrels、未参与正式算分。",
        "0-3 等级规则与逐条事实引用见 `review-draft.jsonl`。", "", "## 逐查询待审清单", "", "| query_id | 待审组合 | 出现组 |", "|---|---:|---|",
    ]
    per_query: dict[str, list[dict]] = {}
    for row in summary["_rows"]:
        per_query.setdefault(row["query"]["query_id"], []).append(row)
    lines.extend(f"| {q} | {len(rs)} | {', '.join(sorted({g for r in rs for g in r['appearances']}))} |" for q, rs in per_query.items())
    return "\n".join(lines) + "\n"

def _followup_report(rescore: dict, draft_summary: dict) -> str:
    v = rescore["verification"]
    lines = [
        f"# 冻结检索输出离线复评 {rescore['rescore_id']}", "", "## 身份与边界", "",
        f"- 复评 Schema：`{rescore['schema']}`；类型：`{rescore['kind']}`。",
        f"- 原始运行：`{rescore['source']['run_id']}`；原始状态 `{rescore['source']['status']}`；原始 SHA-256 `{rescore['source']['sha256']}`。",
        f"- 原始数据：`{rescore['source']['dataset']['version']}`；content `{rescore['source']['dataset']['content_sha256']}`。",
        f"- 评分数据：`{rescore['scoring_dataset']['version']}`；content `{rescore['scoring_dataset']['content_sha256']}`。",
        f"- 复评实现：HEAD `{rescore['implementation']['head']}`；文件摘要 `{rescore['implementation']['digest']}`；MTEB `{rescore['implementation']['versions']['mteb']}`。",
        f"- 复评时间：`{rescore['created_at']}`。",
        "- 本文件只使用冻结检索输出与批准数据版本离线算分；未调用 Embedding、重排、生成模型、裁判或 LangSmith，未访问 Milvus。",
        "", "## 数据兼容核验", "", "| 检查 | 结果 |", "|---|---|",
        *[f"| {k} | {'通过' if val else '失败'} |" for k, val in v.items() if isinstance(val, bool)],
        f"| added_label_count | {v['added_label_count']} |", f"| added_labels_in_source_pools | {v['added_labels_in_source_pools']} |",
        f"| added_labels_outside_source_pools | {v['added_labels_outside_source_pools']} |",
        "", "## 逐组诊断", "", "| group | 原始状态 | eligible / 预期 | 覆盖率 | 有答案 / 无答案 | Recall@20 | Hit@5 | MRR@5 | nDCG@5 | Precision@5 | 无答案误返回率 |", "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for group, row in rescore["groups"].items():
        counts, values, fr = _metrics_cells(row)
        lines.append(f"| {group} | {row['source_status']} | {row['eligible_count']} / {row['expected_count']} | {row['eligible_coverage']:.2%} | {counts} | " + " | ".join(values) + f" | {fr} |")
    lines += [
        "", "排除查询与逐条缺标候选记录在 `rescore.json` 的 `groups.<group>.excluded_query_ids` 与 `unreviewed_candidates`。",
        "", "## 共同已审阅交集", "",
        f"- 交集查询数：{rescore['common_intersection']['count']} / {rescore['expected_query_count']}；覆盖率 {rescore['common_intersection']['coverage_of_expected']:.2%}。",
        f"- 查询集合：`{', '.join(rescore['common_intersection']['query_ids'])}`。", "",
        "| group | 查询数 | 有答案 / 无答案 | Recall@20 | Hit@5 | MRR@5 | nDCG@5 | Precision@5 | 无答案误返回率 |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for group, row in rescore["common_intersection"]["groups"].items():
        counts, values, fr = _metrics_cells(row)
        lines.append(f"| {group} | {rescore['common_intersection']['count']} | {counts} | " + " | ".join(values) + f" | {fr} |")
    comp = rescore["same_pool_comparison"]
    lines += ["", "## 同池 baseline 与 rerank", ""]
    if comp["status"] != "diagnostic_available":
        lines.append(f"- 状态：`{comp['status']}`。")
    else:
        lines += [
            f"- 同一 eligible 集合查询数：{comp['count']}；有答案查询 {comp['positive_query_count']} 条；Recall@20 逐查询相等。",
            f"- 最终输入发生换序的查询：{comp['final_input_reordered_query_count']} 条。", "",
            "| 指标 | baseline | rerank | 观测差值 |", "|---|---:|---:|---:|",
            *[f"| {n} | {_fmt(comp['baseline']['mean'][n])} | {_fmt(comp['reranked']['mean'][n])} | {_fmt(comp['observed_metric_deltas'][n])} |" for n in STAGED_METRICS],
            "", comp["note"],
        ]
    lines += [
        "", "## 正式全量状态", "", f"- 状态：`{rescore['formal_metrics']['status']}`。", f"- 原因：{rescore['formal_metrics']['reason']}",
        f"- 上传/发布入口支持：`{rescore['formal_metrics']['upload_schema_supported']}`；该 Schema 不进入现有上传与发布门禁。",
        "", "## 补标草案", "",
        f"- 去重待审组合：{draft_summary['total_unique_pairs']} 条，涉及 {draft_summary['queries_affected']} 条查询。",
        f"- 状态：全部 `pending_user_review`；建议等级为空 {draft_summary['suggested_grade_counts']['null']} 条。",
        f"- 草案 SHA-256：`{draft_summary['draft_sha256']}`。", "- 既有 qrels 未修改；草案不参与正式算分。",
        "", "## 新增请求", "", "- Embedding 0；重排 0；生成模型 0；裁判 0；LangSmith 0；Milvus 0；网络请求 0。",
        f"- 来源历史用量（只读记录）：重排请求 {rescore['source_history_usage']['rerank_requests_recorded']} 次，总 tokens {rescore['source_history_usage']['rerank_total_tokens_recorded']}。",
        "", "## 输出", "", "- `rescore.json`：完整诊断、排除原因、缺标集合、共同交集与同池对照。",
        "- `review-draft.jsonl`：逐条待审草案，带目录事实引用与检索证据。",
        "- `review-summary.json`、`review-summary.md`：草案汇总与逐查询清单。", f"- 修复与测试证据：`{TEST_REPORT_REFERENCE}`。",
    ]
    return "\n".join(lines) + "\n"

def _rescore_id(source: dict, source_sha256: str, scoring: EvaluationDataset, implementation: dict, inputs_sha256: dict) -> str:
    ident = {"source_run_id": source["run_id"], "source_sha256": source_sha256, "source_dataset": source["dataset"]["content_sha256"], "scoring_dataset": _dataset_digest(scoring), "implementation": implementation["digest"], "inputs_sha256": inputs_sha256}
    return "rescore-" + hashlib.sha256(support.json_text(ident).encode("utf-8")).hexdigest()[:20]

def _resolve_followup_root(source_path: Path, output: Path | None) -> tuple[Path, Path]:
    allowed = (source_path.parent / FOLLOWUP_DIR).resolve()
    if output is None:
        return allowed, allowed
    requested = Path(output).resolve()
    require(requested == allowed or allowed in requested.parents, "输出目录必须位于源运行目录的 followup/ 下")
    return allowed, requested

def _reusable_created_at(path: Path, rescore_id: str, inputs_sha256: dict) -> str | None:
    if not path.is_file():
        return None
    existing = support.load_document(path)
    return existing.get("created_at") if existing.get("rescore_id") == rescore_id and existing.get("inputs_sha256") == inputs_sha256 else None

def _append_source_report(source_path: Path, section: str, rescore_id: str) -> Path:
    report_path = source_path.parent / "report.md"
    original = report_path.read_bytes().decode("utf-8") if report_path.is_file() else ""
    nl = "\r\n" if "\r\n" in original else "\n"
    current = section.replace("\n", nl)
    begin, end = f"<!-- {MARKER_PREFIX}:begin {rescore_id} -->", f"<!-- {MARKER_PREFIX}:end {rescore_id} -->"
    bc, ec = original.count(begin), original.count(end)
    require(bc == ec and bc <= 1, "复评追加区段标记损坏或重复")
    if bc == 1:
        bi = original.index(begin)
        ss = original.index(end, bi) + len(end)
        if original.startswith(nl, ss):
            ss += len(nl)
        updated = original[:bi] + current + original[ss:]
    else:
        sep = (nl if original.endswith(nl) else nl + nl) if original else ""
        updated = original + sep + current
    _atomic_write_bytes(report_path, updated.encode("utf-8"))
    return report_path

def _report_section(rescore: dict, draft_summary: dict, rescore_sha256: str) -> str:
    rid = rescore["rescore_id"]
    lines = [
        f"<!-- {MARKER_PREFIX}:begin {rid} -->", f"## 离线金标复评 `{rid}`", "",
        f"- 原始采集：`{rescore['source']['run_id']}`；状态 `{rescore['source']['status']}`，原始 `evaluation.json` 保持原值，未重新检索。",
        f"- 原始数据身份：`{rescore['source']['dataset']['version']}` / `{rescore['source']['dataset']['content_sha256']}`。",
        f"- 评分数据身份：`{rescore['scoring_dataset']['version']}` / `{rescore['scoring_dataset']['content_sha256']}`。",
        f"- 复评实现身份：HEAD `{rescore['implementation']['head']}`；digest `{rescore['implementation']['digest']}`。",
        f"- 复评 JSON SHA-256：`{rescore_sha256}`。",
        f"- 诊断范围：预期 {rescore['expected_query_count']} 条；" + "；".join(f"{g} {r['eligible_count']}/{r['expected_count']}" for g, r in rescore["groups"].items()) + f"；共同交集 {rescore['common_intersection']['count']} 条。",
        f"- 正式全量状态：`{rescore['formal_metrics']['status']}`；原因：{rescore['formal_metrics']['reason']}",
        f"- 补标待批准：{draft_summary['total_unique_pairs']} 条去重组合，涉及 {draft_summary['queries_affected']} 条查询；全部 `pending_user_review`。",
        "- 本次新增模型/检索/云端请求：0（Embedding、重排、生成、裁判、LangSmith、Milvus、网络均为 0）。",
        f"- 修复与测试证据：`{TEST_REPORT_REFERENCE}`。", "",
        "| group | eligible / 预期 | 有答案 / 无答案 | Recall@20 | Hit@5 | MRR@5 | nDCG@5 | Precision@5 | 无答案误返回率 |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for group, row in rescore["groups"].items():
        counts, values, fr = _metrics_cells(row)
        lines.append(f"| {group} | {row['eligible_count']} / {row['expected_count']} | {counts} | " + " | ".join(values) + f" | {fr} |")
    lines += [
        "",
        f"- 复评输出：[rescore.json]({FOLLOWUP_DIR}/{rid}/rescore.json) · [report.md]({FOLLOWUP_DIR}/{rid}/report.md) · [review-draft.jsonl]({FOLLOWUP_DIR}/{rid}/review-draft.jsonl) · [review-summary.md]({FOLLOWUP_DIR}/{rid}/review-summary.md)",
        "- 用户批准兼容补标数据版本后，使用同一 `rescore-staged` 入口复评；新的完整结果以独立区段追加到本报告。",
        f"<!-- {MARKER_PREFIX}:end {rid} -->",
    ]
    return "\n".join(lines) + "\n"

def rescore_staged(args) -> None:
    source_path, scoring_path = Path(args.source), Path(args.dataset)
    before_sha = support.sha256(source_path)
    source, original, source_sha = _validate_source(source_path)
    require(source_sha == before_sha, "读取期间原始证据发生变化")
    _, requested_root = _resolve_followup_root(source_path, args.output)
    scoring = load_for_evaluation(scoring_path)
    verification, _ = _validate_compatibility(source, original, scoring)
    catalog, mappings, query_ids = Catalog.load(), rt.load_mappings(), list(source["query_ids"])
    projs_by_group = {g: r["projections"] for g, r in source["groups"].items()}
    groups = {g: _group_diagnostic(source, scoring, g, p, query_ids, catalog, mappings) for g, p in projs_by_group.items()}
    common = _common_intersection(source, scoring, groups, projs_by_group, query_ids, catalog, mappings)
    same_pool = _same_pool_comparison(source, scoring, groups, projs_by_group, query_ids, catalog, mappings)
    fully_reviewed = all(r["fully_reviewed"] for r in groups.values())
    formal_metrics = {
        "status": "complete_reviewed_full_coverage" if fully_reviewed else "blocked_unreviewed_candidates",
        "reason": "全部冻结查询的候选池均已获得批准标签；结果仍为离线复评，原采集保持原状态。" if fully_reviewed else "仍存在未审阅候选；正式全量 metrics 保持 null，仅输出已审阅子集诊断。",
        "groups": {g: {"fully_reviewed": r["fully_reviewed"], "evaluated_count": r["eligible_count"], "expected_count": r["expected_count"], "metrics": r["metrics"] if r["fully_reviewed"] else None} for g, r in groups.items()},
        "publishable": False, "upload_schema_supported": False,
    }
    draft_rows, draft_summary, draft_text = _review_draft(source, scoring, projs_by_group, query_ids, source_sha)
    draft_summary["_rows"] = draft_rows
    draft_markdown = _draft_markdown(draft_summary)
    draft_summary.pop("_rows")
    impl = _implementation_identity()
    inputs_sha = {"source": source_sha, "source_dataset": _dataset_digest(original), "scoring_dataset": _dataset_digest(scoring), "implementation": impl["digest"], "parameters": support.sha256_text(support.json_text(source["parameters"]))}
    rescore_id = _rescore_id(source, source_sha, scoring, impl, inputs_sha)
    followup_dir = requested_root if requested_root.name == rescore_id else requested_root / rescore_id
    rescore = {"schema": SCHEMA_RESCORE, "rescore_id": rescore_id, "kind": "offline_label_rescore", "collection_scope": "frozen_retrieval_outputs_only", "created_at": _reusable_created_at(followup_dir / "rescore.json", rescore_id, inputs_sha) or now(), "expected_query_count": len(query_ids), "query_ids": query_ids, "source": {"path": source_path.as_posix(), "sha256": source_sha, **{k: source.get(k) for k in ("run_id", "mode", "status", "started_at", "finished_at", "identity", "dataset", "parameters", "experiments", "index_identity", "rerank_identity", "vector_cache_identity", "embedding_requests")}, "query_ids": list(source["query_ids"])}, "scoring_dataset": _dataset_digest(scoring), "implementation": impl, "inputs_sha256": inputs_sha, "parameters": source["parameters"], "verification": verification, "groups": groups, "common_intersection": common, "same_pool_comparison": same_pool, "formal_metrics": formal_metrics, "source_history_usage": _source_history_usage(source), "new_requests": NEW_REQUESTS, "review_draft": draft_summary, "notes": ["对原始冻结检索输出使用批准数据版本离线重评分。", "未执行新的检索、Embedding、重排、生成模型、裁判或 LangSmith 调用。", "原始 evaluation.json 保持原状态与原摘要；正式 blocked 语义不变。", "本 Schema 不属于实时采集格式，不进入现有上传与发布入口。"]}
    report_text, summary_text = _followup_report(rescore, draft_summary), _json_text(draft_summary)
    rescore["outputs"] = {name: {"path": name, "sha256": support.sha256_text(txt)} for name, txt in (("report.md", report_text), ("review-draft.jsonl", draft_text), ("review-summary.json", summary_text), ("review-summary.md", draft_markdown))}
    rescore_text = _json_text(rescore)
    section = _report_section(rescore, draft_summary, support.sha256_text(rescore_text))
    require(support.sha256(source_path) == source_sha, "写入前原始证据发生变化")
    for name, txt in (("review-draft.jsonl", draft_text), ("review-summary.json", summary_text), ("review-summary.md", draft_markdown), ("report.md", report_text), ("rescore.json", rescore_text)):
        _atomic_write_text(followup_dir / name, txt)
    require(support.sha256(source_path) == source_sha, "写入复评输出期间原始证据发生变化")
    source_report = _append_source_report(source_path, section, rescore_id)
    require(support.sha256(source_path) == source_sha, "追加复评索引期间原始证据发生变化")
    print(json.dumps({"rescore_id": rescore_id, "rescore": str(followup_dir / "rescore.json"), "report": str(followup_dir / "report.md"), "draft": str(followup_dir / "review-draft.jsonl"), "source_report": str(source_report), "source_sha256": source_sha, "source_sha256_unchanged": True, "formal_status": formal_metrics["status"], "groups": {g: {"eligible": r["eligible_count"], "expected": r["expected_count"], "coverage": r["eligible_coverage"]} for g, r in groups.items()}, "common_intersection": common["count"], "draft_total": draft_summary["total_unique_pairs"], "new_requests": NEW_REQUESTS}, ensure_ascii=False))
