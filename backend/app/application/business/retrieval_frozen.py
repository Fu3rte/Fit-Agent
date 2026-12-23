from app.application.business import retrieval_response as rr

RETRIEVER = "fts5_dual"
THRESHOLD: float | None = 0.0
RECALL_LIMIT = rr.CANDIDATE_POOL_LIMIT


def frozen_values() -> dict:
    return {
        "retriever": RETRIEVER,
        "threshold": THRESHOLD,
        "candidate_pool_limit": rr.CANDIDATE_POOL_LIMIT,
        "final_input_limit": rr.SEARCH_LIMIT,
        "recall_limit": RECALL_LIMIT,
    }
