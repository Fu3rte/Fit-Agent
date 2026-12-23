import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from threading import Event

from app.ai.types import check_cancelled
from app.application.business import retrieval_frozen
from app.application.business import retrieval_fts as rf
from app.application.business import retrieval_index as ri
from app.application.business import retrieval_rerank as rr
from app.application.business import retrieval_search as rs
from app.application.business.retrieval_response import CANDIDATE_POOL_LIMIT


class ActionRetrievalRuntime:
    # Lifecycle ops must run on the loop captured at first use; cross-loop calls fail before touching state.
    def __init__(self, db_path: Path = rf.DEFAULT_FTS_DB_PATH) -> None:
        self._db_path = db_path
        self._retriever: rs.FtsRetriever | None = None
        self._rerank: rr.RerankClient | None = None
        self._rerank_identity: rr.RerankIdentity | None = None
        self._stack: AsyncExitStack | None = None
        self._lock, self._loop = asyncio.Lock(), None

    def _bind_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise ri.IndexCompatibilityError("检索运行时属于其它事件循环")

    async def search(
        self,
        query: str,
        *,
        conditions: rs.SearchConditions = rs.SearchConditions(),
        limit: int = retrieval_frozen.RECALL_LIMIT,
        signal: Event | None = None,
    ) -> rs.SearchExecution:
        self._bind_loop()
        retriever = await self._ensure(signal)
        if (rerank := self._rerank) is None or (identity := self._rerank_identity) is None:
            raise RuntimeError("检索运行时未完整初始化")
        recall = await retriever.search(query, conditions=conditions, limit=limit, signal=signal)
        check_cancelled(signal)
        pool = recall.candidates[:CANDIDATE_POOL_LIMIT]
        result = await rerank.rerank(rr.build_request(query, pool, retriever.corpus.records), signal=signal)
        check_cancelled(signal)
        return rs.SearchExecution(pool, recall.collection, recall.manifest_json, result, identity)

    async def _ensure(self, signal: Event | None = None) -> rs.FtsRetriever:
        self._bind_loop()
        async with self._lock:
            if self._retriever is not None:
                return self._retriever
            check_cancelled(signal)
            stack = AsyncExitStack()
            try:
                rerank = await stack.enter_async_context(rr.RerankClient.from_env())
                check_cancelled(signal)
                retriever = await rs.FtsRetriever.open(ri.RetrievalCorpus.load(), self._db_path)
                stack.push_async_callback(retriever.close)
                check_cancelled(signal)
                identity = rr.RerankIdentity.from_config(rerank.config)
            except BaseException:
                await stack.aclose()
                raise
            self._stack, self._retriever, self._rerank, self._rerank_identity = stack, retriever, rerank, identity
            return retriever

    async def close(self) -> None:
        self._bind_loop()
        async with self._lock:
            if self._stack is not None:
                await self._stack.aclose()
            self._stack = self._retriever = self._rerank = self._rerank_identity = None
