import argparse
import asyncio
import json
import math
import os
import subprocess
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from statistics import mean
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.application.business import retrieval_text as rt
from app.application.business.catalog import Catalog
from app.application.business.retrieval_embedding import EmbeddingClient
from app.application.business.retrieval_frozen import frozen_values
from app.application.business.retrieval_index import (
    MilvusConnection,
    RetrievalCorpus,
    sha256,
)
from app.application.business.retrieval_rerank import RerankClient, RerankIdentity
from app.application.business.retrieval_response import (
    CANDIDATE_POOL_LIMIT,
    SEARCH_BUDGET,
    SEARCH_LIMIT,
    build_search_stage,
    encoded_length,
)
from app.application.business.retrieval_search import (
    RetrievalCandidate,
    search_vectors,
    validate_parameters,
)
from evaluation import retrieval_support as support
from evaluation.contracts import (
    RETRIEVAL_METRICS,
    RelevanceLabel,
    RetrievalInput,
    RetrievalResult,
    SearchResponseEvidence,
)
from evaluation.dataset import (
    DatasetError,
    EvaluationDataset,
    load_for_evaluation,
    retrieval_corpus_identity,
)
from evaluation.retrieval_metrics import evaluate_staged, require, score_legacy
from evaluation.retrieval_support import load_queries

SCHEMA_STAGED = "fit-agent-retrieval-mteb-2"
SCHEMA_LEGACY = "fit-agent-retrieval-mteb-1"
STAGED_METRICS = RETRIEVAL_METRICS
LEGACY_METRICS = ("hit@5", "recall@5", "precision@5", "mrr@5", "ndcg@5")
LEGACY_RETRIEVAL_LIMIT = 10
RERANK_GROUP = "hybrid-rerank"
RERANK_THRESHOLD_GROUPS = ("hybrid", RERANK_GROUP)
UPLOAD_DATASET_MARKER = "fit-agent-retrieval-upload-langfuse-1"
DISPLAY = {"recall@20": "Recall@20", "hit@5": "Hit@5", "mrr@5": "MRR@5", "ndcg@5": "nDCG@5", "precision@5": "Precision@5", "recall@5": "Recall@5"}

def now() -> str:
    return datetime.now(UTC).isoformat()

def identity() -> dict:
    paths = [
        *sorted((support.BACKEND / "app/application/business").glob("retrieval_*.py")),
        Path(__file__), Path(support.__file__),
        support.BACKEND / "evaluation/contracts.py", support.BACKEND / "evaluation/retrieval_metrics.py",
        support.BACKEND / "evaluation/dataset.py",
        *sorted((support.BACKEND / "dataset/evaluation/schemas").glob("*.schema.json")),
        support.BACKEND / "uv.lock", support.QUERIES_PATH, support.ADAPTATION_PATH,
        support.DATASET / "actions.agent.json", support.DATASET / "action-supplements.published.json",
        support.DATASET / "action-field-mappings.json",
    ]
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=support.REPO, check=True, capture_output=True, text=True, timeout=30).stdout.strip()
    return {"head": head, "files": {p.relative_to(support.BACKEND).as_posix(): sha256(p) for p in paths}, "versions": {n: version(n) for n in ("mteb", "langfuse", "pymilvus", "openai")}}

def _retrieval_inputs(queries: list[dict], projections: dict, catalog: Catalog, evaluated_by_query: dict, expected_threshold: float | None) -> list[RetrievalInput]:
    require(set(projections) == {item["id"] for item in queries}, "候选证据与查询 ID 不一致")
    inputs = []
    for query in queries:
        qid = query["id"]
        proj = projections[qid]
        require(qid in evaluated_by_query, f"缺少批准查询条件: {qid}")
        evaluated = evaluated_by_query[qid]
        for key in ("candidate_pool", "final_model_input", "response", "search_evidence", "scores", "threshold"):
            require(key in proj, f"缺少{key}: {qid}")
        pool, final = proj["candidate_pool"], proj["final_model_input"]
        require(isinstance(pool, list) and len(pool) <= CANDIDATE_POOL_LIMIT, f"候选池非法: {qid}")
        require(isinstance(final, list) and len(final) <= SEARCH_LIMIT, f"最终输入非法: {qid}")
        require(all(eid in catalog.exercise_ids for eid in pool), f"候选池含目录外动作: {qid}")
        require(all(eid in catalog.exercise_ids for eid in final), f"最终输入含目录外动作: {qid}")
        require("budget_compliant" in proj, f"缺少预算标记: {qid}")
        require("hard_constraint_violations" in proj, f"缺少硬约束标记: {qid}")
        require(proj["hard_constraint_violations"] == [], f"硬约束违规: {qid}")
        require(proj["budget_compliant"] is True, f"字符预算违规: {qid}")
        response = proj["response"]
        require(isinstance(response, dict), f"公开响应非法: {qid}")
        actual_chars = encoded_length(response)
        require(proj.get("serialized_chars") == actual_chars, f"响应字符数与证据不一致: {qid}")
        require(proj.get("budget_chars") == SEARCH_BUDGET, f"响应预算与冻结预算不一致: {qid}")
        require(proj.get("item_limit") == SEARCH_LIMIT, f"条目上限与冻结上限不一致: {qid}")
        require(actual_chars <= SEARCH_BUDGET, f"公开响应超出字符预算: {qid}")
        require(response == proj["search_evidence"]["response_json"], f"公开响应与证据不一致: {qid}")
        SearchResponseEvidence.model_validate(proj["search_evidence"]).require_scored_consistency(final)
        scores = proj["scores"]
        require(isinstance(scores, dict) and all(eid in scores for eid in pool), f"原始分数非法或候选池缺少原始分数: {qid}")
        for eid, val in scores.items():
            require(type(val) in (int, float) and math.isfinite(val), f"候选分数非法: {qid}:{eid}")
        threshold = proj["threshold"]
        require(threshold is None or (type(threshold) in (int, float) and math.isfinite(threshold)), f"门槛非法: {qid}")
        require(threshold == expected_threshold, f"门槛与批准参数不一致: {qid}")
        candidates = []
        for eid in pool:
            ex = catalog.get(eid)
            require(evaluated.conditions.matches(ex), f"候选违反查询条件: {qid}:{eid}")
            candidates.append(RetrievalCandidate(id=ex.id, score=scores[eid], name=ex.name, equipment=ex.equipment, body_part=ex.body_part, target=ex.target, muscle_group=ex.muscle_group))
        experiment, rerank_ev = proj.get("experiment"), proj.get("rerank")
        if experiment is None:
            require(rerank_ev is None, f"历史证据不得携带重排字段: {qid}")
            stage = build_search_stage(candidates, evaluated, rerank=None, threshold=threshold)
        elif experiment == support.EXPERIMENT_BASELINE:
            require(rerank_ev is None, f"RRF baseline 携带重排证据: {qid}")
            stage = build_search_stage(candidates, evaluated, rerank=None, threshold=threshold)
        elif experiment == support.EXPERIMENT_RERANK:
            require(isinstance(rerank_ev, dict), f"重排实验缺少证据: {qid}")
            result, rerank_id = support.rebuild_rerank(rerank_ev)
            stage = build_search_stage(candidates, evaluated, rerank=result, rerank_identity=rerank_id, threshold=threshold)
        else:
            raise ValueError(f"实验身份非法: {qid}:{experiment}")
        require([i.id for i in stage.candidate_pool] == pool, f"候选池与共享阶段不一致: {qid}")
        require([i.id for i in stage.final_input] == final, f"最终输入与候选池顺序或裁剪不一致: {qid}")
        require(stage.response.model_dump() == response, f"公开响应与共享阶段不一致: {qid}")
        inputs.append(RetrievalInput(query_id=qid, scenario_id=query.get("scenario_id"), expect_empty=query["expect_empty"], labels=[RelevanceLabel(exercise_id=lb["id"], grade=lb["grade"]) for lb in query["labels"]], candidate_pool=pool, final_model_input=final))
    return inputs

def _result_scores(result: RetrievalResult) -> dict[str, float]:
    return {"false_return": float(bool(result.false_return))} if result.expect_empty else {m.name: m.value for m in result.metrics}

def summarize_staged(results: list[RetrievalResult], queries: list[dict]) -> dict:
    metadata = {item["id"]: item for item in queries}
    rows = {r.query_id: {"id": r.query_id, "intent": metadata[r.query_id].get("intent"), "purpose": metadata[r.query_id].get("purpose"), "tags": list(metadata[r.query_id]["tags"]), "split": metadata[r.query_id]["split"], "family": metadata[r.query_id]["family"], "expected_ids": {lb["id"]: lb["grade"] for lb in metadata[r.query_id]["labels"]}, "expect_empty": r.expect_empty, "candidate_pool": list(r.candidate_pool), "final_model_input": list(r.final_model_input), "metrics": [m.model_dump() for m in r.metrics], "scores": _result_scores(r), "false_return": r.false_return} for r in results}

    def summarize(selected: list[dict]) -> dict:
        pos = [r for r in selected if not r["expect_empty"]]
        emp = [r for r in selected if r["expect_empty"]]
        return {"queries": len(selected), "with_labels": len(pos), "empty_expectation_queries": len(emp), **{k: mean(r["scores"][k] for r in pos) if pos else None for k in STAGED_METRICS}, "false_return_rate": mean(r["scores"]["false_return"] for r in emp) if emp else None}

    all_rows = list(rows.values())
    return {"engine": {"name": "mteb", "version": version("mteb"), "entry": "mteb._evaluators.retrieval_metrics.calculate_retrieval_scores", "mrr_entry": "mteb._evaluators.retrieval_metrics.mrr", "relevance": "grade>=1", "ndcg_gain": "2^grade-1", "precision_denominator": "5", "stages": {"recall@20": "candidate_pool", "hit@5": "final_model_input", "mrr@5": "final_model_input", "ndcg@5": "final_model_input", "precision@5": "final_model_input"}, "averaging": "macro over labelled queries from per-query raw scores; expect_empty scored separately", "identity": "staged_candidate_pool_20_final_input_5"}, "overall": summarize(all_rows), "by_intent": {i: summarize([r for r in all_rows if r["intent"] == i]) for i in sorted({it["intent"] for it in queries if it.get("intent") is not None})}, "by_tag": {t: summarize([r for r in all_rows if t in r["tags"]]) for t in sorted({t for it in queries for t in it.get("tags", [])})}, "per_query": rows}

def validate_projections(queries: list[dict], projections: dict, catalog: Catalog, evaluated_by_query: dict, expected_threshold: float | None) -> dict:
    return summarize_staged(evaluate_staged(_retrieval_inputs(queries, projections, catalog, evaluated_by_query, expected_threshold)), queries)

def validate_legacy_projections(queries: list[dict], projections: dict, catalog: Catalog) -> dict:
    require(set(projections) == {item["id"] for item in queries}, "候选证据与查询 ID 不一致")
    rankings = {}
    for qid, proj in projections.items():
        ids = proj.get("final_model_input", proj.get("returned"))
        require(isinstance(ids, list) and len(ids) <= LEGACY_RETRIEVAL_LIMIT, f"返回候选非法: {qid}")
        require(all(eid in catalog.exercise_ids for eid in ids), f"返回目录外动作: {qid}")
        require(proj["budget_compliant"] is True, f"字符预算违规: {qid}")
        require(not proj["hard_constraint_violations"], f"硬约束违规: {qid}")
        rankings[qid] = ids
    return score_legacy(queries, rankings)

def _metric_keys(document: dict) -> list[str]:
    return list(STAGED_METRICS if document.get("schema") == SCHEMA_STAGED else LEGACY_METRICS)

def _report_lines(document: dict) -> list[str]:
    dataset = document.get("dataset")
    lines = [
        f"\n## {document['run_id']}\n",
        f"- 证据 Schema：`{document['schema']}`；类型：`{document['mode']}`；拆分：`{document['split']}`。",
        f"- 评分引擎：MTEB `{version('mteb')}`；相关性 grade>=1；nDCG 增益 `2^grade-1`；Precision@5 固定分母 5。",
        "- 阶段：Recall@20 取候选池；Hit@5、MRR@5、nDCG@5、Precision@5 取最终模型输入。" if document.get("schema") == SCHEMA_STAGED else "- 历史单阶段：仅记录 @5 指标，不推算 Recall@20。",
        f"- 运行身份：`{document['identity']['head']}`。",
        f"- 时间范围：`{document['started_at']}` 至 `{document.get('finished_at', '未完成')}`。",
    ]
    if dataset is not None:
        lines += [f"- 数据版本：`{dataset['version']}`。", f"- manifest SHA-256：`{dataset['manifest_sha256']}`。", f"- 内容摘要：`{dataset['content_sha256']}`。", f"- 语料摘要：`{dataset['corpus_sha256']}`。"]
    else:
        lines += [f"- 数据集 SHA-256：`{document.get('dataset_sha256', '')}`。", f"- 用途适配 SHA-256：`{document.get('adaptation_sha256', '')}`。"]
    if "parameters" in document:
        lines.append(f"- 检索参数：`{json.dumps(document['parameters'], ensure_ascii=False, sort_keys=True)}`。")
    if document.get("status") != "complete":
        lines.append("- 发布门禁：未通过。")
    keys = _metric_keys(document)
    lines += ["| group | 有标注 / 无答案 | " + " | ".join(DISPLAY[k] for k in keys) + " | 无答案误返回率 |", "|" + "---|" * (len(keys) + 3)]
    for group, result in document["groups"].items():
        metrics = result.get("metrics")
        if metrics is None:
            values, counts, false_return = ["未测"] * len(keys), "未测", "未测"
        else:
            stats = metrics["overall"]
            values = ["未测" if stats[k] is None else f"{stats[k]:.6f}" for k in keys]
            counts = f"{stats['with_labels']} / {stats['empty_expectation_queries']}"
            false_return = "未测" if stats["false_return_rate"] is None else f"{stats['false_return_rate']:.6f}"
        lines.append(f"| {group} | {counts} | " + " | ".join([*values, false_return]) + " |")
    for group, result in document["groups"].items():
        if result.get("unknown_candidates"):
            lines.append(f"- `{group}` 未审阅候选（阻止发布）：")
            lines.extend(f"  - `{qid}`：`{', '.join(ids)}`。" for qid, ids in result["unknown_candidates"].items())
    return lines

def record_report(document: dict, artifact: Path) -> Path:
    path = artifact.parent / "report.md"
    path.write_text("\n".join(_report_lines(document)) + "\n", encoding="utf-8")
    return path

def save_result(document: dict) -> Path:
    artifact = support.OUTPUT_ROOT / document["run_id"] / "evaluation.json"
    support.save_document(artifact, document)
    report = record_report(document, artifact)
    groups = {
        n: {
            "status": r.get("status"), "overall": r["metrics"].get("overall") if isinstance(r.get("metrics"), dict) else None,
            **({"unknown_candidates": r["unknown_candidates"]} if r.get("unknown_candidates") else {}),
        }
        for n, r in document["groups"].items()
    }
    print(json.dumps({"artifact": str(artifact), "report": str(report), "status": document.get("status"), "groups": groups}, ensure_ascii=False))
    return artifact

def base_document(mode: str, split: str, *, staged: bool = True) -> dict:
    return {"schema": SCHEMA_STAGED if staged else SCHEMA_LEGACY, "run_id": datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8], "mode": mode, "split": split, "status": "running", "started_at": now(), "identity": identity(), "groups": {}}

def _group_threshold(document: dict, group: str) -> float | None:
    return document["parameters"].get("threshold") if group in RERANK_THRESHOLD_GROUPS else None

def _validate_same_pool(document: dict) -> None:
    groups = document.get("groups")
    require(isinstance(groups, dict), "缺少检索组")
    if RERANK_GROUP not in groups:
        return
    require("hybrid" in groups, "重排实验缺少同池 RRF 基线")
    baseline, reranked = groups["hybrid"], groups[RERANK_GROUP]
    base_proj, rerank_proj = baseline.get("projections"), reranked.get("projections")
    require(isinstance(base_proj, dict) and isinstance(rerank_proj, dict), "同池对照缺少候选证据")
    require(set(base_proj) == set(rerank_proj), "同池对照查询覆盖不一致")
    for qid, base in base_proj.items():
        cur = rerank_proj[qid]
        require(cur.get("experiment") == support.EXPERIMENT_RERANK, f"重排实验身份不符: {qid}")
        require(base.get("experiment") == support.EXPERIMENT_BASELINE, f"同池基线身份不符: {qid}")
        require(cur["candidate_pool"] == base["candidate_pool"], f"同池候选 ID 或顺序不一致: {qid}")
        require(cur["scores"] == base["scores"], f"同池 RRF 分数不一致: {qid}")
        require(cur["threshold"] == base["threshold"], f"同池门槛不一致: {qid}")
        require(cur["hard_constraint_violations"] == [] and cur["budget_compliant"] is True, f"重排候选违反硬约束或超出预算: {qid}")
    if baseline.get("status") != "complete" or reranked.get("status") != "complete":
        return
    base_rows, rerank_rows = baseline["metrics"]["per_query"], reranked["metrics"]["per_query"]
    require(set(base_rows) == set(rerank_rows), "同池对照指标覆盖不一致")
    for qid, row in rerank_rows.items():
        if not row["expect_empty"]:
            b_rec = next(m["value"] for m in base_rows[qid]["metrics"] if m["name"] == "recall@20")
            r_rec = next(m["value"] for m in row["metrics"] if m["name"] == "recall@20")
            require(b_rec == r_rec, f"同池 Recall@20 不一致: {qid}")

def validate_group(dataset: EvaluationDataset, group: str, projections: dict, timings: dict, catalog: Catalog, mappings: dict | None = None, expected_threshold: float | None = None, queries: list[dict] | None = None) -> dict:
    selected = list(queries) if queries is not None else list(dataset.queries)
    selected_ids = [item["query_id"] for item in selected]
    unknown = dataset.unreviewed_candidates({qid: row["candidate_pool"] for qid, row in projections.items()})
    if unknown:
        return {"status": "blocked_unreviewed_candidates", "unknown_candidates": unknown, "metrics": None, "projections": projections, "timings": timings}
    require(catalog is not None and mappings is not None, "评测算分需要 Catalog 与字段映射")
    evaluated = {item["query_id"]: support.dataset_conditions(item, catalog, mappings) for item in selected}
    scoring_map = {item["id"]: item for item in dataset.scoring_queries()}
    require(set(selected_ids) <= set(scoring_map), "子集查询不属于批准查询集")
    return {"status": "complete", "metrics": validate_projections([scoring_map[q] for q in selected_ids], projections, catalog, evaluated, expected_threshold), "projections": projections, "timings": timings}

def _structural_publishable(document: dict) -> bool:
    groups, qids = document.get("groups"), document.get("query_ids")
    if not isinstance(groups, dict) or not groups or not isinstance(qids, list) or not qids or len(set(qids)) != len(qids):
        return False
    keys, staged = _metric_keys(document), document.get("schema") == SCHEMA_STAGED
    qset = set(qids)
    for group in groups.values():
        metrics = group.get("metrics")
        if group.get("status") != "complete" or not isinstance(metrics, dict):
            return False
        overall, per_query = metrics.get("overall"), metrics.get("per_query")
        if not isinstance(overall, dict) or not isinstance(per_query, dict) or not per_query or any(k not in overall for k in keys) or set(per_query) != qset:
            return False
        projections = group.get("projections") if staged else None
        if staged and (not isinstance(projections, dict) or set(projections) != qset):
            return False
        for qid, row in per_query.items():
            scores = row.get("scores")
            if not isinstance(scores, dict) or set(scores) != ({"false_return"} if row.get("expect_empty") else set(keys)):
                return False
            if not staged:
                continue
            proj = projections[qid]
            if not isinstance(proj, dict):
                return False
            pool, final, cscores, ev = proj.get("candidate_pool"), proj.get("final_model_input"), proj.get("scores"), proj.get("search_evidence")
            if row.get("candidate_pool") != pool or row.get("final_model_input") != final or not isinstance(pool, list) or len(pool) > CANDIDATE_POOL_LIMIT or not isinstance(final, list) or len(final) > SEARCH_LIMIT or proj.get("hard_constraint_violations") != [] or proj.get("budget_compliant") is not True or not isinstance(cscores, dict) or not set(pool) <= set(cscores) or not isinstance(ev, dict):
                return False
            visible = ev.get("model_visible")
            items = visible.get("items") if isinstance(visible, dict) else None
            if not isinstance(items, list) or len(items) > SEARCH_LIMIT or [i.get("exercise_id") for i in items] != final:
                return False
    return True

def settle_document(document: dict) -> str:
    document["finished_at"] = now()
    document["status"] = "complete" if publishable(document) else "blocked"
    return document["status"]

def _validate_staged_evidence(document: dict) -> None:
    for key, msg in (("dataset", "两阶段证据缺少数据身份"), ("parameters", "两阶段证据缺少批准检索参数"), ("index_identity", "两阶段证据缺少物理索引身份")):
        require(isinstance(document.get(key), dict), msg)
    dataset = bind_dataset(document)
    selected_ids = document.get("query_ids")
    require(isinstance(selected_ids, list) and bool(selected_ids), "查询列表缺失")
    selected_set = set(selected_ids)
    scoring_map = {item["id"]: item for item in dataset.scoring_queries()}
    require(selected_set <= set(scoring_map), "查询列表包含数据版本外查询")
    scoring = [scoring_map[qid] for qid in selected_ids]
    catalog, mappings = Catalog.load(), rt.load_mappings()
    evaluated = {i["query_id"]: support.dataset_conditions(i, catalog, mappings) for i in dataset.queries if i["query_id"] in selected_set}
    for group, result in document["groups"].items():
        projections = result.get("projections")
        require(isinstance(projections, dict) and set(projections) == selected_set and all(isinstance(r, dict) for r in projections.values()), f"{group} 候选证据非法或覆盖不一致")
        threshold, status = _group_threshold(document, group), result.get("status")
        if status == "complete":
            require(validate_projections(scoring, projections, catalog, evaluated, threshold) == result["metrics"], f"{group} 评分与候选、金标或引擎身份不一致")
            require(not dataset.unreviewed_candidates({q: r["candidate_pool"] for q, r in projections.items()}), f"{group} 存在未审阅候选")
        elif status == "blocked_unreviewed_candidates":
            require(result.get("metrics") is None, f"{group} 阻断证据不得携带评分")
            _retrieval_inputs(scoring, projections, catalog, evaluated, threshold)
            unknown = dataset.unreviewed_candidates({q: r["candidate_pool"] for q, r in projections.items()})
            require(bool(unknown) and unknown == result.get("unknown_candidates"), f"{group} 未审阅候选证据不一致")
        else:
            raise ValueError(f"{group} 组状态非法: {status}")
    _validate_same_pool(document)

def replay_document(document: dict) -> dict:
    schema = document.get("schema")
    if schema == SCHEMA_LEGACY:
        catalog = Catalog.load()
        support.require_inputs(catalog)
        support.load_adaptation()
        queries, groups = query_documents_for_upload(document), {}
        for group, result in document["groups"].items():
            metrics = validate_legacy_projections(queries, result["projections"], catalog)
            require(metrics == result["metrics"], f"{group} 历史评分与证据不一致")
            groups[group] = {"metrics": metrics["overall"], "experiment": "historical_single_stage"}
        return {"schema": schema, "status": "complete", "groups": groups}
    if schema != SCHEMA_STAGED:
        raise ValueError("评测证据格式非法")
    _validate_staged_evidence(document)
    groups, blocked = {}, []
    for group, result in document["groups"].items():
        status, metrics = result.get("status"), result.get("metrics")
        if status != "complete":
            blocked.append(group)
        groups[group] = {"status": status, "metrics": metrics["overall"] if isinstance(metrics, dict) else None, "unknown_candidates": result.get("unknown_candidates"), "experiment": document.get("experiments", {}).get(group, support.EXPERIMENT_BASELINE)}
    return {"schema": schema, "status": "blocked" if blocked else "complete", "blocked_groups": blocked, "query_ids": list(document["query_ids"]), "groups": groups}

def replay_command(args) -> None:
    report = replay_document(support.load_document(args.source))
    if args.output is not None:
        support.save_document(args.output, report)
    print(json.dumps(report, ensure_ascii=False))

def publishable(document: dict) -> bool:
    if not _structural_publishable(document):
        return False
    if document.get("schema") == SCHEMA_LEGACY:
        return True
    if document.get("schema") != SCHEMA_STAGED:
        return False
    try:
        _validate_staged_evidence(document)
    except (ValueError, DatasetError):
        return False
    return True

def dataset_directory(document: dict) -> Path:
    path = Path(document["dataset"]["version_dir"])
    return path if path.is_absolute() else support.REPO / path

def bind_dataset(document: dict) -> EvaluationDataset:
    dataset, bound = load_for_evaluation(dataset_directory(document)), document["dataset"]
    for attr in ("version", "manifest_sha256", "content_sha256", "corpus_sha256"):
        require(getattr(dataset, attr) == bound[attr], f"评测数据 {attr} 已变化")
    return dataset

async def collect_dataset(args) -> None:
    dataset, corpus = load_for_evaluation(args.dataset), RetrievalCorpus.load()
    require(dataset.corpus_sha256 == retrieval_corpus_identity(corpus), "评测语料快照与真实目录不一致")
    selected = list(dataset.queries)
    if args.sample is not None:
        selected = support.select_validation_queries(dataset)
    elif args.limit is not None:
        require(type(args.limit) is int and 0 < args.limit <= len(selected), "子集规模必须位于 1 到批准查询数量之间")
        selected = selected[: args.limit]
    require(len({i["query_id"] for i in selected}) == len(selected), "子集查询 ID 重复")
    values = frozen_values()
    params = {"fusion": values["fusion"], "rrf_k": values["rrf_k"] if args.rrf_k is None else args.rrf_k, "bm25_depth": values["bm25_depth"] if args.depth is None else args.depth, "dense_depth": values["dense_depth"] if args.depth is None else args.depth, "threshold": values["threshold"], "candidate_pool_limit": values["candidate_pool_limit"], "final_input_limit": values["final_input_limit"]}
    require(args.frozen is None, "新数据入口不接受冻结来源参数")
    validate_parameters("评测", params["rrf_k"], support.RECALL_LIMIT, params["bm25_depth"], params["dense_depth"])
    require(params["threshold"] is None or math.isfinite(params["threshold"]), "门槛非法")
    groups = list(args.groups)
    if args.rerank:
        require("hybrid" in groups and RERANK_GROUP not in groups, "重排实验必须选择 hybrid 组且由 --rerank 生成独立实验身份")
    dataset_id = dataset.identity()
    vector_id = support.query_vector_identity(EmbeddingClient.from_env().config, corpus, dataset_id)
    vectors = support.read_query_cache(vector_id, [{"id": i["query_id"], "query": i["query"]} for i in selected])[0] if any(g != "bm25" for g in groups) else {}
    document = base_document("live", dataset.version)
    document.update(dataset=dataset_id, parameters=params, query_ids=[i["query_id"] for i in selected], vector_cache_identity=vector_id, embedding_requests=0, timing_scope="cached_vector_search_and_response", observation_scope="new_evaluation_dataset_full_run")
    if args.limit is not None or args.sample is not None:
        document["sample_scope"] = {"kind": "validation_selection" if args.sample is not None else "validation_subset", "limit": args.limit, "query_ids": [i["query_id"] for i in selected]}
        document["observation_scope"] = "new_evaluation_dataset_subset"
    if args.rerank:
        document["experiments"] = {"hybrid": support.EXPERIMENT_BASELINE, RERANK_GROUP: support.EXPERIMENT_RERANK}
    mappings = rt.load_mappings()
    async with AsyncExitStack() as stack:
        db = await stack.enter_async_context(MilvusConnection.from_env())
        rerank_client = rerank_id = None
        if args.rerank:
            rerank_client = await stack.enter_async_context(RerankClient.from_env())
            rerank_id = RerankIdentity.from_config(rerank_client.config)
            document["rerank_identity"] = {"model": rerank_id.model, "endpoint": rerank_id.endpoint, "text_version": rerank_id.text_version}
        collection, document["index_identity"] = await support.open_published(db, corpus)
        for group in groups:
            projections, timings, rerank_projections = {}, {}, {}
            for item in selected:
                qid, started = item["query_id"], now()
                if args.rerank and group == "hybrid":
                    comp = await support.execute_comparison_query(db, collection, corpus, mappings, item, vectors[qid], group=group, rrf_k=params["rrf_k"], bm25_depth=params["bm25_depth"], dense_depth=params["dense_depth"], threshold=params["threshold"], rerank_client=rerank_client, rerank_identity=rerank_id)
                    projections[qid], rerank_projections[qid] = comp[support.EXPERIMENT_BASELINE], comp[support.EXPERIMENT_RERANK]
                else:
                    projections[qid] = await support.execute_query(db, collection, corpus, mappings, item, vectors[qid] if group != "bm25" else [], group=group, rrf_k=params["rrf_k"], bm25_depth=params["bm25_depth"], dense_depth=params["dense_depth"], threshold=params["threshold"])
                timings[qid] = {"start_time": started, "end_time": now()}
            document["groups"][group] = validate_group(dataset, group, projections, timings, corpus.catalog, mappings, params["threshold"] if group in RERANK_THRESHOLD_GROUPS else None, selected)
            if rerank_projections:
                document["groups"][RERANK_GROUP] = validate_group(dataset, RERANK_GROUP, rerank_projections, {q: dict(r) for q, r in timings.items()}, corpus.catalog, mappings, params["threshold"], selected)
    _validate_same_pool(document)
    require(document["identity"] == identity(), "运行期间代码或数据改变，拒绝记录有效结果")
    settle_document(document)
    save_result(document)
    if document["status"] != "complete":
        raise support.EvaluationBlocked("存在未审阅候选，已保留实际证据并阻止发布")

async def collect_legacy(args) -> None:
    corpus = RetrievalCorpus.load()
    support.require_inputs(corpus.catalog)
    adaptation, purposes = support.load_adaptation()
    deferred = adaptation["deferred_query_ids"]
    selected = [i for i in load_queries(args.legacy_split) if i["id"] not in deferred]
    values = frozen_values()
    params = {"fusion": values["fusion"], "rrf_k": values["rrf_k"] if args.rrf_k is None else args.rrf_k, "bm25_depth": values["bm25_depth"] if args.depth is None else args.depth, "dense_depth": values["dense_depth"] if args.depth is None else args.depth, "threshold": values["threshold"]}
    if args.legacy_split == "holdout":
        require(args.frozen is not None and args.rrf_k is None and args.depth is None, "留出运行需要 --frozen 开发集证据，且不得覆盖参数")
        frozen = support.load_document(args.frozen)
        require(frozen["mode"] == "live" and frozen["split"] == "dev" and frozen["dataset_sha256"] == sha256(support.QUERIES_PATH) and frozen["identity"] == identity(), "冻结来源与当前数据或代码不一致")
        params = frozen["parameters"]
    else:
        require(args.frozen is None, "开发集通过 --rrf-k / --depth 指定参数")
    require(params["fusion"] == "rrf", "冻结来源必须使用 RRF 融合")
    validate_parameters("评测", params["rrf_k"], support.LEGACY_RECALL_LIMIT, params["bm25_depth"], params["dense_depth"])
    require(params["threshold"] is None or math.isfinite(params["threshold"]), "门槛非法")
    vector_id = support.query_vector_identity(EmbeddingClient.from_env().config, corpus)
    vectors = support.read_query_cache(vector_id, selected)[0] if any(g != "bm25" for g in args.groups) else {}
    document = base_document("live", args.legacy_split, staged=False)
    document.update(parameters=params, deferred_query_ids=deferred, query_ids=[i["id"] for i in selected], vector_cache_identity=vector_id, embedding_requests=0, timing_scope="cached_vector_search_and_response", observation_scope="previously_observed_holdout_regression" if args.legacy_split == "holdout" else "development", dataset_sha256=sha256(support.QUERIES_PATH), adaptation_sha256=sha256(support.ADAPTATION_PATH))
    mappings, adapted = rt.load_mappings(), {r["id"]: r for r in adaptation["rows"]}
    async with MilvusConnection.from_env() as db:
        collection, index_id = await support.open_published(db, corpus)
        document["index_identity"] = index_id
        if args.legacy_split == "holdout":
            require(index_id == frozen["index_identity"], "发布索引与开发集冻结来源不一致")
            document["frozen_source_sha256"] = sha256(args.frozen)
        for group in args.groups:
            projections, timings = {}, {}
            for item in selected:
                qid, started = item["id"], now()
                evaluated = support.effective_conditions(item, corpus.catalog, mappings, purposes[qid], adapted[qid]["temporary_mapping"])
                recalled = await search_vectors(db, collection, corpus.catalog, item["query"], vectors[qid] if group != "bm25" else [], conditions=evaluated.conditions, rrf_k=params["rrf_k"], bm25_depth=params["bm25_depth"], dense_depth=params["dense_depth"], limit=support.LEGACY_RECALL_LIMIT, mode=group)
                projections[qid] = support.project_legacy_response(corpus.catalog, recalled, evaluated, params["threshold"] if group == "hybrid" else None)
                timings[qid] = {"start_time": started, "end_time": now()}
            document["groups"][group] = {"status": "complete", "metrics": validate_legacy_projections(selected, projections, corpus.catalog), "projections": projections, "timings": timings}
    require(document["identity"] == identity(), "运行期间代码或数据改变，拒绝记录有效结果")
    settle_document(document)
    save_result(document)

def validate_history(history: dict) -> None:
    require(history["conditions_mode"] == "adapted", "历史证据必须使用已批准用途适配")
    files = history["run_identity"]["file_sha256"]
    require(files["dataset/action-retrieval-queries.json"] == sha256(support.QUERIES_PATH), "历史证据金标哈希不符")
    require(files["dataset/action-retrieval-purpose-adaptation.json"] == sha256(support.ADAPTATION_PATH), "历史证据用途适配哈希不符")

def rescore(args) -> None:
    catalog = Catalog.load()
    support.require_inputs(catalog)
    support.load_adaptation()
    history = support.load_document(args.source)
    validate_history(history)
    selected = [i for i in load_queries(history["split"]) if i["id"] not in history["deferred_query_ids"]]
    document = base_document("historical_rescore", history["split"], staged=False)
    document.update(source=str(args.source.resolve()), source_sha256=sha256(args.source), dataset_sha256=sha256(support.QUERIES_PATH), adaptation_sha256=sha256(support.ADAPTATION_PATH), source_identity=history["run_identity"], index_identity=history["index_identity"], deferred_query_ids=history["deferred_query_ids"], query_ids=[i["id"] for i in selected], timing_scope="offline_batch_rescoring", observation_scope="historical_retrieval_results_only")
    for group, result in history["groups"].items():
        projections, started = result["per_query_projection"], now()
        metrics = validate_legacy_projections(selected, projections, catalog)
        finished = now()
        document["groups"][group] = {"status": "complete", "metrics": metrics, "projections": projections, "timings": {i["id"]: {"start_time": started, "end_time": finished} for i in selected}}
    document["finished_at"], document["status"] = now(), "complete"
    save_result(document)

def _upload_dataset_marker(prepared: list[dict]) -> dict:
    return {"marker": UPLOAD_DATASET_MARKER, "example_count": len(prepared), "rows_sha256": support.sha256_text(support.json_text(prepared))}

def _upload_payload(document: dict, group: str, name: str, rows: list[dict], metadata: dict, summary: list[dict]) -> dict:
    prepared = [{"id": r["row_id"], "inputs": r["inputs"], "outputs": r["expected_outputs"], "metadata": r["run_metadata"]} for r in rows]
    return {"dataset_name": name, "run_name": f"{document['run_id']}-{group}", "dataset_marker": _upload_dataset_marker(prepared), "experiment_metadata": metadata, "summary_experiment_scores": summary, "results": rows}

def _parameter_metadata(document: dict) -> dict:
    if "parameters" not in document:
        return {}
    allowed = ("fusion", "rrf_k", "alpha", "bm25_depth", "dense_depth", "threshold", "candidate_pool_limit", "final_input_limit", "recall_limit")
    return {"parameters": {k: v for k, v in document["parameters"].items() if k in allowed}}

def _check_scores(scores: dict, pool: list, label: str = "上传") -> None:
    require(all(eid in scores for eid in pool), f"{label}候选缺少原始分数")
    require(all(type(v) in (int, float) and math.isfinite(v) for v in scores.values()), f"{label}候选分数非法")

def _upload_dataset_payload(document: dict, group: str) -> dict:
    require(document.get("status") == "complete", "证据未通过发布门禁")
    require("sample_scope" not in document, "子集验证证据不得作为正式实验上传")
    dataset = bind_dataset(document)
    queries, qrels, result = {i["query_id"]: i for i in dataset.queries}, dataset.qrels_by_query(), document["groups"][group]
    require(result.get("status") == "complete", "检索组未通过发布门禁")
    require(set(queries) == set(result["metrics"]["per_query"]) == set(result["projections"]) == set(result["timings"]), "上传样例覆盖不完整")
    require(document["query_ids"] == [i["query_id"] for i in dataset.queries], "上传查询列表与数据版本不一致")
    unknown = dataset.unreviewed_candidates({q: r["candidate_pool"] for q, r in result["projections"].items()})
    require(not unknown, f"存在未审阅候选: {unknown}")
    catalog, mappings = Catalog.load(), rt.load_mappings()
    evaluated = {i["query_id"]: support.dataset_conditions(i, catalog, mappings) for i in dataset.queries}
    require("parameters" in document, "缺少批准检索参数")
    _validate_same_pool(document)
    require(validate_projections(dataset.scoring_queries(), result["projections"], catalog, evaluated, _group_threshold(document, group)) == result["metrics"], "上传评分与实际候选、金标或引擎身份不一致")
    expected_keys = set(STAGED_METRICS)
    dname = f"fit-agent-retrieval-langfuse-{dataset.version}-{dataset.content_sha256[:12]}"
    baseline_projs = document["groups"]["hybrid"]["projections"] if group == RERANK_GROUP else None
    rows = []
    for qid, item in queries.items():
        row, proj = result["metrics"]["per_query"][qid], result["projections"][qid]
        _check_scores(proj["scores"], row["candidate_pool"])
        require(set(row["scores"]) == ({"false_return"} if item["expect_empty"] else expected_keys), "上传排序指标必须为契约字段")
        SearchResponseEvidence.model_validate(proj["search_evidence"]).require_scored_consistency(row["final_model_input"])
        actual_outputs = {"candidate_pool": row["candidate_pool"], "final_model_input": row["final_model_input"], "candidate_scores": {eid: proj["scores"][eid] for eid in row["candidate_pool"]}, "search_response": proj["response"], "search_evidence": proj["search_evidence"], "experiment": proj.get("experiment")}
        if group == RERANK_GROUP:
            public = support.public_rerank_evidence(proj.get("rerank"))
            require(public is not None, f"重排上传缺少结果: {qid}")
            base = baseline_projs[qid]
            actual_outputs["rerank"] = public
            actual_outputs["baseline"] = {"candidate_pool": base["candidate_pool"], "final_model_input": base["final_model_input"], "search_response": base["response"]}
        rows.append({"row_id": str(uuid5(NAMESPACE_URL, dname + ":" + qid)), "inputs": {k: item[k] for k in ("query", "conditions", "purpose", "tags", "family")}, "expected_outputs": {"qrels": [{"corpus_id": qr["corpus_id"], "grade": qr["grade"]} for qr in qrels.get(qid, ())], "expect_empty": item["expect_empty"]}, "actual_outputs": actual_outputs, "evaluation_scores": [{"key": k, "score": float(v)} for k, v in row["scores"].items()] + [{"key": "hard_constraint_violation", "score": 0}, {"key": "budget_compliant", "score": 1}], **result["timings"][qid], "run_name": group, "run_metadata": {"query_id": qid, "tags": item["tags"], "family": item["family"], "dataset_version": dataset.version, "timing_scope": document["timing_scope"]}})
    exp_meta = {"mode": document["mode"], "dataset": document["dataset"], "identity": document["identity"], "index_identity": document["index_identity"], "timing_scope": document["timing_scope"], "observation_scope": document["observation_scope"], "group": group, "experiment": document.get("experiments", {}).get(group), "evidence_replay": True, "dataset_name": dname, "scoring": result["metrics"]["engine"]}
    if group == RERANK_GROUP:
        require(isinstance(document.get("rerank_identity"), dict) and isinstance(document["groups"].get("hybrid", {}).get("projections"), dict), "重排实验缺少配置身份或同池基线证据")
        ident = document["rerank_identity"]
        exp_meta["rerank"] = {"model": ident["model"], "text_version": ident["text_version"], "endpoint_sha256": support.sha256_text(ident["endpoint"])}
    return _upload_payload(document, group, dname, rows, exp_meta | _parameter_metadata(document), [{"key": k, "score": float(v)} for k, v in result["metrics"]["overall"].items() if v is not None and (k in expected_keys or k == "false_return_rate")])

def _upload_legacy_payload(document: dict, group: str) -> dict:
    require(document.get("dataset_sha256") == sha256(support.QUERIES_PATH) and document.get("adaptation_sha256") == sha256(support.ADAPTATION_PATH), "评测证据与当前查询集或用途适配不一致")
    adaptation, purposes = support.load_adaptation()
    adapted = {r["id"]: r for r in adaptation["rows"]}
    queries, result = {i["id"]: i for i in query_documents_for_upload(document)}, document["groups"][group]
    require(set(queries) == set(result["metrics"]["per_query"]) == set(result["projections"]) == set(result["timings"]), "上传样例覆盖不完整")
    require(validate_legacy_projections(list(queries.values()), result["projections"], Catalog.load()) == result["metrics"], "上传评分与实际候选或金标不一致")
    dname = f"fit-agent-retrieval-langfuse-{document['split']}-{document['dataset_sha256'][:12]}-{document['adaptation_sha256'][:12]}"
    rows = []
    for qid, item in queries.items():
        row, proj = result["metrics"]["per_query"][qid], result["projections"][qid]
        _check_scores(proj["scores"], row["returned_ids"])
        rows.append({"row_id": str(uuid5(NAMESPACE_URL, dname + ":" + qid)), "inputs": {k: item[k] for k in ("query", "filters", "environment", "declared_equipment", "saved_profile_restrictions")} | {"purpose": purposes[qid], "temporary_mapping": adapted[qid]["temporary_mapping"]}, "expected_outputs": {"labels": item["labels"], "expect_empty": item["expect_empty"]}, "actual_outputs": {"returned_ids": row["returned_ids"], "candidate_scores": proj["scores"]}, "evaluation_scores": [{"key": k, "score": float(v)} for k, v in row["scores"].items()] + [{"key": "hard_constraint_violation", "score": 0}, {"key": "budget_compliant", "score": 1}], **result["timings"][qid], "run_name": group, "run_metadata": {"query_id": qid, "intent": item["intent"], "family": item["family"], "split": item["split"], "timing_scope": document["timing_scope"]}})
    meta = {k: document[k] for k in ("mode", "split", "dataset_sha256", "adaptation_sha256", "identity", "index_identity", "timing_scope", "observation_scope")} | {"group": group, "evidence_replay": True, "dataset_name": dname, "scoring": result["metrics"]["engine"]} | _parameter_metadata(document)
    return _upload_payload(document, group, dname, rows, meta, [{"key": k, "score": float(v)} for k, v in result["metrics"]["overall"].items() if v is not None])

def upload_payload(document: dict, group: str) -> dict:
    schema = document.get("schema")
    if schema == SCHEMA_STAGED:
        require("dataset" in document, "两阶段证据必须绑定评测数据版本")
        return _upload_dataset_payload(document, group)
    if schema == SCHEMA_LEGACY:
        require("dataset" not in document, "历史格式不接受两阶段数据证据")
        return _upload_legacy_payload(document, group)
    raise ValueError("评测证据格式非法")

def query_documents_for_upload(document: dict) -> list[dict]:
    selected = [i for i in support.query_documents() if i["id"] in document["query_ids"]]
    require(len(selected) == len(document["query_ids"]), "上传包含非法或重复查询 ID")
    return selected

def upload(args) -> None:
    require(bool(os.environ.get("LANGFUSE_PUBLIC_KEY")) and bool(os.environ.get("LANGFUSE_SECRET_KEY")), "请在 backend/.env 配置 LANGFUSE_PUBLIC_KEY 与 LANGFUSE_SECRET_KEY")
    document = support.load_document(args.source)
    require(document.get("schema") in (SCHEMA_STAGED, SCHEMA_LEGACY), "评测证据格式非法")
    require(document.get("status") == "complete", "证据未通过发布门禁")
    if "dataset" not in document:
        support.require_inputs(Catalog.load())
    from evaluation import langfuse_retrieval
    client, source_sha256 = langfuse_retrieval.make_client(), sha256(args.source)
    for group in document["groups"]:
        receipt_path, pending_path = args.source.parent / f"langfuse-{group}.json", args.source.parent / f"langfuse-{group}.pending.json"
        if receipt_path.exists():
            receipt = support.load_document(receipt_path)
            require(receipt["source_sha256"] == source_sha256, "上传回执与源文件不一致")
            langfuse_retrieval.verify_uploaded_experiment(client, experiment_id=receipt["experiment_id"], dataset_id=receipt["dataset_id"], run_name=receipt["run_name"], from_start_time=datetime.fromisoformat(receipt["verify_from"]))
            if pending_path.exists():
                leftover = support.load_document(pending_path)
                if leftover.get("run_name") == receipt["run_name"] and leftover.get("source_sha256") == source_sha256:
                    pending_path.unlink()
            print(json.dumps({"group": group, "experiment_id": receipt["experiment_id"], "dataset_id": receipt["dataset_id"], "status": "verified_existing"}))
            continue
        upload_started, pending = now(), None
        if pending_path.exists():
            pending = support.load_document(pending_path)
            require(pending.get("source_sha256") == source_sha256, f"{group} 存在未完成上传的 pending 记录且源证据已变更，旧上传身份作废；请人工核对远端实验 {pending.get('run_name')} 后处理 {pending_path}")
        receipt = langfuse_retrieval.submit_frozen_experiment(client, payload=upload_payload(document, group), verify_from=datetime.now(UTC), pending_path=pending_path, source_sha256=source_sha256, pending=pending)
        receipt.update(source_sha256=source_sha256, uploaded_at=now(), upload_timing={"scope": "evidence_replay_upload", "started_at": upload_started, "finished_at": now()})
        support.save_document(receipt_path, receipt)
        pending_path.unlink(missing_ok=True)
        with (args.source.parent / "report.md").open("a", encoding="utf-8") as stream:
            stream.write(f"\n- Langfuse：`{document['run_id']}/{group}`；experiment ID `{receipt['experiment_id']}`；dataset ID `{receipt['dataset_id']}`；上传耗时 `{receipt['upload_timing']['started_at']} → {receipt['upload_timing']['finished_at']}`（证据回放，非真实检索延迟）。\n")
        print(json.dumps({"group": group, "experiment_id": receipt["experiment_id"], "dataset_id": receipt["dataset_id"], "dataset_name": receipt["dataset_name"], "run_name": receipt["run_name"], "resumed": pending is not None}))

def main() -> None:
    parser = argparse.ArgumentParser(description="MTEB 检索评测与 Langfuse 实验上传")
    commands = parser.add_subparsers(dest="command", required=True)
    live = commands.add_parser("run", help="真实检索；新数据绑定版本目录并全量执行，旧拆分显式标记为历史入口")
    source = live.add_mutually_exclusive_group(required=True)
    source.add_argument("--dataset", type=Path, help="新评测数据版本目录（正式门禁）")
    source.add_argument("--legacy-split", choices=("dev", "holdout"), help="历史查询集拆分，仅用于历史身份运行")
    live.add_argument("--groups", choices=("bm25", "dense", "hybrid"), nargs="+", default=["bm25", "dense", "hybrid"])
    live.add_argument("--rerank", action="store_true", help="在同一 hybrid 候选池上执行显式 RRF baseline 与真实重排对照")
    sample = live.add_mutually_exclusive_group()
    sample.add_argument("--limit", type=int, help="仅执行批准查询的前 N 条，用于本地验证，不作为正式成绩上传")
    sample.add_argument("--sample", choices=("validation",), help="使用与 Langfuse 验证一致的 6 条已批准查询，不作为正式成绩上传")
    live.add_argument("--rrf-k", type=int, help="RRF 平滑参数，默认读取正式运行配置")
    live.add_argument("--depth", type=int)
    live.add_argument("--frozen", type=Path)
    replay = commands.add_parser("rescore", help="对历史 compare.json 的实际候选按 MTEB 重新评分")
    replay.add_argument("--source", type=Path, required=True)
    staged = commands.add_parser("rescore-staged", help="对冻结的两阶段检索证据使用批准数据版本离线重评分并生成补标草案")
    staged.add_argument("--source", type=Path, required=True)
    staged.add_argument("--dataset", type=Path, required=True)
    staged.add_argument("--output", type=Path, help="followup 根目录；必须位于源运行目录的 followup/ 下")
    offline = commands.add_parser("replay", help="仅使用已保存证据离线重建响应与评分，不调用模型或数据库检索")
    offline.add_argument("--source", type=Path, required=True)
    offline.add_argument("--output", type=Path)
    publish = commands.add_parser("upload", help="上传已批准评测数据与冻结证据评分到 Langfuse")
    publish.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "run":
        require(len(set(args.groups)) == len(args.groups), "检索组重复")
        if args.dataset is None:
            require(not args.rerank and args.limit is None, "历史入口不支持重排实验或子集限制")
        asyncio.run(collect_dataset(args) if args.dataset is not None else collect_legacy(args))
    elif args.command == "rescore":
        rescore(args)
    elif args.command == "rescore-staged":
        from evaluation.retrieval_rescore import rescore_staged
        rescore_staged(args)
    elif args.command == "replay":
        replay_command(args)
    else:
        upload(args)

if __name__ == "__main__":
    try:
        main()
    except DatasetError as exc:
        raise SystemExit(f"评测数据未就绪: {exc}") from None
    except support.EvaluationBlocked as exc:
        raise SystemExit(f"发布门禁未通过: {exc}") from None
