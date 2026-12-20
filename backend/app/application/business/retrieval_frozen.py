from app.application.business import retrieval_response as rr

FUSION, RRF_K, BM25_DEPTH, DENSE_DEPTH = "rrf", 60, 100, 100
THRESHOLD: float | None = 0.0
RECALL_LIMIT = rr.CANDIDATE_POOL_LIMIT

def frozen_values() -> dict:
    return {"fusion": FUSION, "rrf_k": RRF_K, "bm25_depth": BM25_DEPTH, "dense_depth": DENSE_DEPTH, "threshold": THRESHOLD, "candidate_pool_limit": rr.CANDIDATE_POOL_LIMIT, "final_input_limit": rr.SEARCH_LIMIT, "recall_limit": RECALL_LIMIT}
