import hashlib
import importlib
import json
import math
from pathlib import Path

from jsonschema import Draft202012Validator

from app.application.business import retrieval_text as rt
from app.application.business.catalog import DEFAULT_ACTIONS_PATH, Catalog
from app.application.business.retrieval_conditions import (
    EvaluatedConditions,
    RetrievalProfile,
    evaluate_search_conditions,
)
from app.application.business.retrieval_config import (
    COMPATIBLE_MODE_PATH,
    WORKSPACE_DOMAIN,
)
from app.application.business.retrieval_embedding import EmbeddingClient
from app.application.business.retrieval_index import (
    MilvusConnection,
    RetrievalCorpus,
    json_text,
    sha256,
)
from app.application.business.retrieval_rerank import (
    RerankClient,
    RerankIdentity,
    RerankResult,
    RerankScored,
    RerankUsage,
    build_request,
)
from app.application.business.retrieval_response import (
    CANDIDATE_POOL_LIMIT,
    SEARCH_BUDGET,
    SEARCH_LIMIT,
    build_search_result,
    build_search_stage,
    encoded_length,
)
from app.application.business.retrieval_search import HybridRetriever, search_vectors
from app.domain.business.models import CatalogSearchArguments
from evaluation.contracts import (
    ModelVisibleSearch,
    RerankEvidence,
    SearchResponseEvidence,
    VisibleExercise,
)

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
DATASET = BACKEND / "dataset"
QUERIES_PATH = DATASET / "action-retrieval-queries.json"
ADAPTATION_PATH = DATASET / "action-retrieval-purpose-adaptation.json"
EVAL_ROOT = BACKEND / "temp" / "retrieval-evaluation"
CACHE_ROOT = EVAL_ROOT / "query-vectors"
FROZEN_PATH = EVAL_ROOT / "frozen-parameters.json"
HOLDOUT_LEDGER_PATH = EVAL_ROOT / "holdout-executions.json"
REQUAL_ROOT = BACKEND / "temp" / "retrieval-evaluation-requalification"
REQUAL_AUTH_PATH = REQUAL_ROOT / "authorization.json"
REQUAL_LEDGER_PATH = REQUAL_ROOT / "executions.json"
FROZEN_CONFIG_PATH = BACKEND / "app/application/business/retrieval_frozen.py"
OUTPUT_ROOT = BACKEND / "temp" / "retrieval-mteb"
RECALL_LIMIT = CANDIDATE_POOL_LIMIT
EXPERIMENT_BASELINE = "rrf_baseline"
EXPERIMENT_RERANK = "rerank"
LEGACY_RETRIEVAL_LIMIT = 10
LEGACY_RECALL_LIMIT = LEGACY_RETRIEVAL_LIMIT + 1
APPROVED_INPUTS = {"queries": 128, "labels": 405, "dev": 61, "holdout": 67, "families": 22, "catalog": 1321}
PURPOSES = ("lookup", "generation", "replacement")

class EvaluationBlocked(RuntimeError):
    def __init__(self, reason: str, missing: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.reason, self.missing = reason, missing

def load_document(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))

def save_document(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")

def query_documents() -> list[dict]:
    return load_document(QUERIES_PATH)["queries"]

def load_queries(split: str) -> list[dict]:
    selected = [item for item in query_documents() if item["split"] == split]
    if not selected:
        raise EvaluationBlocked(f"拆分 {split} 没有查询")
    return selected

def select_validation_queries(dataset) -> list[dict]:
    rows = sorted(dataset.queries, key=lambda item: item["query_id"])
    selected = []
    for purpose in PURPOSES:
        for expect_empty in (False, True):
            matches = [i for i in rows if i["purpose"] == purpose and i["expect_empty"] is expect_empty]
            if not matches:
                raise EvaluationBlocked(f"用途 {purpose} 缺少 expect_empty={expect_empty} 的批准查询")
            selected.append(matches[0])
    if len(selected) != 6 or len({i["query_id"] for i in selected}) != 6:
        raise EvaluationBlocked("定向验收必须选择 6 条唯一查询")
    return selected

def verify_inputs(catalog: Catalog) -> dict:
    document = load_document(QUERIES_PATH)
    Draft202012Validator(load_document(DATASET / "action-retrieval-queries.schema.json")).validate(document)
    queries = document["queries"]
    ledger = load_document(DATASET / "action-supplement-reviews.json")
    decision = next(i for i in ledger["decisions"] if i["scope"] == "backend/dataset/action-retrieval-queries.json")
    digest = sha256(QUERIES_PATH)
    counts = {
        "queries": len(queries), "labels": sum(len(i["labels"]) for i in queries),
        "dev": sum(i["split"] == "dev" for i in queries), "holdout": sum(i["split"] == "holdout" for i in queries),
        "families": len({i["family"] for i in queries}), "catalog": len(catalog), "expect_empty": sum(i["expect_empty"] for i in queries),
    }
    family_splits: dict[str, set[str]] = {}
    for item in queries:
        family_splits.setdefault(item["family"], set()).add(item["split"])
    checks = {
        "ledger_hash_bound": decision["content_sha256"] == digest,
        "ledger_approved": ledger["status"] == "approved" and bool(decision["conclusion"]),
        "catalog_hash_bound": document["catalog"]["sha256"] == sha256(DEFAULT_ACTIONS_PATH),
        "catalog_count": len(catalog) == document["catalog"]["count"],
        "label_status": document["label_status"] == "approved" and all(i["label_status"] == "approved" for i in queries),
        "family_not_crossing_splits": all(len(s) == 1 for s in family_splits.values()),
        "unique_query_ids": len({i["id"] for i in queries}) == len(queries),
        "label_ids_unique_per_query": all(len({lb["id"] for lb in i["labels"]}) == len(i["labels"]) for i in queries),
        "labels_reference_catalog": all(lb["id"] in catalog.exercise_ids for i in queries for lb in i["labels"]),
        "saved_references_catalog": all(eid in catalog.exercise_ids for i in queries for eid in i["saved_profile_restrictions"]["forbidden_exercise_ids"]),
        "labels_or_expect_empty": all(bool(i["labels"]) != i["expect_empty"] for i in queries),
        **{f"count_{k}": counts[k] == v for k, v in APPROVED_INPUTS.items()},
    }
    checks["passed"] = all(checks.values())
    return {"checks": checks, "counts": counts, "queries_sha256": digest}

def require_inputs(catalog: Catalog) -> dict:
    verification = verify_inputs(catalog)
    if not verification["checks"]["passed"]:
        raise EvaluationBlocked("批准输入核验未通过", tuple(k for k, v in verification["checks"].items() if not v))
    return verification

def load_adaptation() -> tuple[dict, dict[str, str]]:
    document = load_document(ADAPTATION_PATH)
    if document["status"] != "approved" or document["queries_sha256"] != sha256(QUERIES_PATH):
        raise EvaluationBlocked("用途适配未批准或查询哈希不一致")
    rows = {row["id"]: row for row in document["rows"]}
    if len(rows) != len(document["rows"]) or set(rows) != {i["id"] for i in query_documents()}:
        raise EvaluationBlocked("用途适配必须逐条覆盖金标且 ID 唯一")
    if any(row["purpose"] not in PURPOSES for row in rows.values()):
        raise EvaluationBlocked("用途适配包含非法用途")
    if not set(document["deferred_query_ids"]) <= set(rows):
        raise EvaluationBlocked("暂缓查询引用非法 ID")
    return document, {qid: row["purpose"] for qid, row in rows.items()}

def dataset_conditions(query: dict, catalog: Catalog, mappings: dict) -> EvaluatedConditions:
    c = query["conditions"]
    args = CatalogSearchArguments(purpose=query["purpose"], name=query["query"], equipment=c["equipment"], body_part=c["body_part"], target=c["target"], muscle_group=c["muscle_group"], task_environment=c["environment"], available_equipment=c["declared_equipment"] or None, unavailable_equipment=c["unavailable_equipment"] or None, excluded_ids=c["excluded_ids"] or None)
    saved = c["saved_profile"]
    return evaluate_search_conditions(args, RetrievalProfile(environment=None, unavailable_equipment=saved["unavailable_equipment"] or None, forbidden_exercise_ids=saved["forbidden_exercise_ids"] or None), catalog, mappings)

def effective_conditions(query: dict, catalog: Catalog, mappings: dict, purpose: str, temporary: dict) -> EvaluatedConditions:
    args = CatalogSearchArguments(purpose=purpose, name=query["query"], **query["filters"], task_environment=query["environment"], available_equipment=query["declared_equipment"] or None, unavailable_equipment=temporary.get("unavailable_equipment") or None, excluded_ids=temporary.get("excluded_ids") or None)
    saved = query["saved_profile_restrictions"]
    return evaluate_search_conditions(args, RetrievalProfile(environment=None, unavailable_equipment=saved["unavailable_equipment"] or None, forbidden_exercise_ids=saved["forbidden_exercise_ids"] or None), catalog, mappings)

def _conditions_payload(evaluated: EvaluatedConditions) -> dict:
    c = evaluated.conditions
    return {"equipment": c.equipment, "body_part": c.body_part, "target": c.target, "muscle_group": c.muscle_group, "available_equipment": list(c.available_equipment or ()), "excluded_ids": list(c.excluded_ids), "filtered_fields": list(evaluated.filtered_fields), "condition_notes": list(evaluated.condition_notes)}

def _rerank_payload(result: RerankResult | None, identity: RerankIdentity | None) -> dict | None:
    if result is None:
        if identity is not None:
            raise ValueError("缺少重排结果时不得提供配置身份")
        return None
    if identity is None:
        raise ValueError("缺少重排配置身份")
    return RerankEvidence(
        mode=EXPERIMENT_RERANK,
        identity={"model": identity.model, "endpoint": identity.endpoint, "text_version": identity.text_version},
        scored=[{"id": r.id, "rerank_score": r.rerank_score, "rrf_rank": r.rrf_rank} for r in result.scored],
        usage={"requests": result.usage.requests, "prompt_tokens": result.usage.prompt_tokens, "total_tokens": result.usage.total_tokens},
        request_id=result.request_id,
    ).model_dump(mode="json")

def rebuild_rerank(evidence: object) -> tuple[RerankResult, RerankIdentity]:
    parsed = RerankEvidence.model_validate(evidence)
    if parsed.mode != EXPERIMENT_RERANK:
        raise ValueError("回放重排必须使用 rerank 实验身份")
    if parsed.identity is None or parsed.usage is None:
        raise ValueError("重排证据缺少身份或用量")
    result = RerankResult(scored=tuple(RerankScored(r.id, r.rerank_score, r.rrf_rank) for r in parsed.scored), usage=RerankUsage(requests=parsed.usage.requests, prompt_tokens=parsed.usage.prompt_tokens, total_tokens=parsed.usage.total_tokens), request_id=parsed.request_id)
    return result, RerankIdentity(model=parsed.identity.model, endpoint=parsed.identity.endpoint, text_version=parsed.identity.text_version)

def public_rerank_evidence(evidence: dict | None) -> dict | None:
    if evidence is None:
        return None
    ident = evidence["identity"]
    return {"mode": evidence["mode"], "identity": {"model": ident["model"], "endpoint": sha256_text(ident["endpoint"]), "text_version": ident["text_version"]}, "scored": evidence["scored"], "usage": evidence["usage"], "request_id": evidence["request_id"]}

def project_response(catalog: Catalog, query_id: str, recalled: list, evaluated: EvaluatedConditions, threshold: float | None, *, rerank: RerankResult | None = None, rerank_identity: RerankIdentity | None = None, experiment: str | None = None) -> dict:
    if any(not math.isfinite(item.score) for item in recalled):
        raise ValueError("候选分数非有限值")
    mode = experiment or (EXPERIMENT_RERANK if rerank is not None else EXPERIMENT_BASELINE)
    if mode == EXPERIMENT_BASELINE and rerank is not None:
        raise ValueError("RRF baseline 不得携带重排结果")
    if mode == EXPERIMENT_RERANK and rerank is None:
        raise ValueError("重排实验必须携带真实重排结果")
    stage = build_search_stage(recalled, evaluated, rerank=rerank, rerank_identity=rerank_identity, threshold=threshold)
    payload = stage.response.model_dump()
    chars = encoded_length(payload)
    evidence = SearchResponseEvidence(
        query_id=query_id, response_json=payload,
        model_visible=ModelVisibleSearch(items=[VisibleExercise(exercise_id=i.id, name=i.name, equipment=i.equipment, target=i.target, matches=i.matches) for i in stage.response.items], has_more=stage.response.has_more),
    )
    evidence.require_scored_consistency([i.id for i in stage.final_input])
    return {
        "experiment": mode, "rerank": _rerank_payload(stage.rerank, stage.rerank_identity),
        "recalled": [i.id for i in recalled], "candidate_pool": [i.id for i in stage.candidate_pool],
        "final_model_input": [i.id for i in stage.final_input], "scores": {i.id: i.score for i in recalled},
        "response": payload, "search_evidence": evidence.model_dump(), "conditions": _conditions_payload(evaluated),
        "threshold": threshold, "budget_chars": SEARCH_BUDGET, "item_limit": SEARCH_LIMIT, "serialized_chars": chars,
        "hard_constraint_violations": [i.id for i in stage.candidate_pool if not evaluated.conditions.matches(catalog.get(i.id))],
        "budget_compliant": chars <= SEARCH_BUDGET and len(stage.response.items) <= SEARCH_LIMIT and len(stage.candidate_pool) <= CANDIDATE_POOL_LIMIT,
    }

def project_legacy_response(catalog: Catalog, recalled: list, evaluated: EvaluatedConditions, threshold: float | None) -> dict:
    if any(not math.isfinite(item.score) for item in recalled):
        raise ValueError("候选分数非有限值")
    filtered = [item for item in recalled if threshold is None or item.score >= threshold]
    result = build_search_result(filtered, evaluated, limit=LEGACY_RETRIEVAL_LIMIT)
    payload, chars = result.model_dump(), encoded_length(result.model_dump())
    return {
        "recalled": [i.id for i in recalled], "returned": [i.id for i in result.items],
        "scores": {i.id: i.score for i in recalled}, "response": payload,
        "hard_constraint_violations": [i.id for i in filtered if not evaluated.conditions.matches(catalog.get(i.id))],
        "serialized_chars": chars, "budget_compliant": chars <= SEARCH_BUDGET and len(result.items) <= LEGACY_RETRIEVAL_LIMIT,
    }

async def recall_query(db: MilvusConnection, collection: str, corpus: RetrievalCorpus, mappings: dict, query: dict, vector: list[float], *, group: str, rrf_k: int, bm25_depth: int, dense_depth: int) -> tuple[EvaluatedConditions, list]:
    evaluated = dataset_conditions(query, corpus.catalog, mappings)
    recalled = await search_vectors(db, collection, corpus.catalog, query["query"], vector, conditions=evaluated.conditions, rrf_k=rrf_k, bm25_depth=bm25_depth, dense_depth=dense_depth, limit=RECALL_LIMIT, mode=group)
    return evaluated, recalled

async def execute_query(db: MilvusConnection, collection: str, corpus: RetrievalCorpus, mappings: dict, query: dict, vector: list[float], *, group: str, rrf_k: int, bm25_depth: int, dense_depth: int, threshold: float | None) -> dict:
    evaluated, recalled = await recall_query(db, collection, corpus, mappings, query, vector, group=group, rrf_k=rrf_k, bm25_depth=bm25_depth, dense_depth=dense_depth)
    return project_response(corpus.catalog, query["query_id"], recalled, evaluated, threshold if group == "hybrid" else None, experiment=EXPERIMENT_BASELINE)

async def execute_comparison_query(db: MilvusConnection, collection: str, corpus: RetrievalCorpus, mappings: dict, query: dict, vector: list[float], *, group: str, rrf_k: int, bm25_depth: int, dense_depth: int, threshold: float | None, rerank_client: RerankClient, rerank_identity: RerankIdentity) -> dict[str, dict]:
    if group != "hybrid":
        raise ValueError("重排实验只接受 hybrid 候选池")
    evaluated, recalled = await recall_query(db, collection, corpus, mappings, query, vector, group=group, rrf_k=rrf_k, bm25_depth=bm25_depth, dense_depth=dense_depth)
    baseline = project_response(corpus.catalog, query["query_id"], recalled, evaluated, threshold, experiment=EXPERIMENT_BASELINE)
    result = await rerank_client.rerank(build_request(query["query"], recalled[:CANDIDATE_POOL_LIMIT], corpus.records))
    reranked = project_response(corpus.catalog, query["query_id"], recalled, evaluated, threshold, rerank=result, rerank_identity=rerank_identity, experiment=EXPERIMENT_RERANK)
    if baseline["candidate_pool"] != reranked["candidate_pool"] or baseline["scores"] != reranked["scores"]:
        raise ValueError("同池对照的候选池或 RRF 分数不一致")
    return {EXPERIMENT_BASELINE: baseline, EXPERIMENT_RERANK: reranked}

def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def query_vector_identity(embedding_config, corpus: RetrievalCorpus, dataset_identity: dict | None = None) -> dict:
    identity = {
        "model": embedding_config.model, "dimensions": embedding_config.dimensions,
        "encoding_rule_version": rt.ENCODING_RULE_VERSION, "normalization": "NFKC+whitespace-collapse+casefold",
        "service_fingerprint": sha256_text("endpoint:" + embedding_config.base_url),
        "service_class": WORKSPACE_DOMAIN + COMPATIBLE_MODE_PATH, "sources": corpus.sources,
        "text_sha256": sha256_text(json_text(corpus.records)),
    }
    if dataset_identity is not None:
        identity["dataset"] = dataset_identity
    return identity

def cache_path(identity: dict) -> Path:
    return CACHE_ROOT / f"query-vectors-{sha256_text(json_text(identity))[:20]}.json"

def read_query_cache(identity: dict, queries: list[dict]) -> tuple[dict, dict]:
    path = cache_path(identity)
    if not path.is_file():
        raise EvaluationBlocked("缺少真实查询向量缓存", (str(path),))
    document = load_document(path)
    if document["identity"] != identity:
        raise EvaluationBlocked("查询向量缓存身份不一致")
    entries = {}
    for entry in document["entries"]:
        qid = entry["id"]
        if qid in entries or entry["model"] != identity["model"] or entry["normalized_sha256"] != sha256_text(rt.normalize(entry["query"])):
            raise EvaluationBlocked(f"缓存条目身份不符: {qid}")
        vector = entry["vector"]
        if not isinstance(vector, list) or len(vector) != identity["dimensions"] or any(type(v) not in (int, float) or not math.isfinite(v) for v in vector) or not any(vector):
            raise EvaluationBlocked(f"缓存向量非法: {qid}")
        entries[qid] = entry
    selected = {}
    for item in queries:
        qid = item["id"]
        if qid not in entries or entries[qid]["query"] != item["query"]:
            raise EvaluationBlocked(f"缓存未覆盖查询或文本不符: {qid}")
        selected[qid] = entries[qid]
    return {qid: entry["vector"] for qid, entry in selected.items()}, selected

def load_frozen() -> dict:
    return load_document(FROZEN_PATH)

def frozen_config_identity() -> dict:
    module = importlib.import_module("app.application.business.retrieval_frozen")
    return {"path": str(FROZEN_CONFIG_PATH.relative_to(BACKEND)).replace("\\", "/"), "sha256": sha256(FROZEN_CONFIG_PATH), "values": module.frozen_values()}

async def open_published(db: MilvusConnection, corpus: RetrievalCorpus) -> tuple[str, dict]:
    retriever = await HybridRetriever.open(db, corpus, EmbeddingClient.from_env())
    collection, manifest_json = retriever.validation_identity()
    return collection, {"collection": collection, "manifest_sha256": sha256_text(manifest_json)}
