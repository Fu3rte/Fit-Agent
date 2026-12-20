import asyncio
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, make_dataclass
from threading import Event
from typing import Any

import httpx

from app.ai.types import check_cancelled
from app.application.business import retrieval_search as rs
from app.application.business import retrieval_text as rt
from app.application.business.retrieval_config import RerankConfig, load_rerank_config
from app.application.business.retrieval_response import CANDIDATE_POOL_LIMIT

MAX_DOCUMENTS, MAX_QUERY_CHARS, MAX_DOCUMENT_BYTES, RERANK_CANCEL_POLL_SECONDS = CANDIDATE_POOL_LIMIT, 4000, 4096, 0.05

class RerankInputError(ValueError):
    pass

class RerankResponseError(ValueError):
    pass

RerankDocument = make_dataclass("RerankDocument", [("id", str), ("text", str)], frozen=True)
RerankRequest = make_dataclass("RerankRequest", [("query", str), ("documents", tuple[RerankDocument, ...])], frozen=True)
RerankItem = make_dataclass("RerankItem", [("index", int), ("score", float)], frozen=True)
RerankUsage = make_dataclass("RerankUsage", [("requests", int, 0), ("prompt_tokens", int | None, 0), ("total_tokens", int, 0)], frozen=True)
RerankScored = make_dataclass("RerankScored", [("id", str), ("rerank_score", float), ("rrf_rank", int)], frozen=True)
RerankResult = make_dataclass("RerankResult", [("scored", tuple[RerankScored, ...]), ("usage", RerankUsage), ("request_id", str | None, None)], frozen=True)

@dataclass(frozen=True)
class RerankIdentity:
    model: str
    endpoint: str
    text_version: str

    @classmethod
    def from_config(cls, config: RerankConfig) -> "RerankIdentity":
        return cls(config.model, config.endpoint, rt.ENCODING_RULE_VERSION)

def _req(condition: bool, message: str, exc: type[Exception] = RerankResponseError) -> None:
    if not condition:
        raise exc(message)

def _is_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int)

def _prepare_query(query: object) -> str:
    _req(isinstance(query, str) and bool(prepared := rt.normalize(query)), "重排查询必须为非空字符串", RerankInputError)
    _req(len(prepared) <= MAX_QUERY_CHARS, f"重排查询不得超过 {MAX_QUERY_CHARS} 个字符", RerankInputError)
    return prepared

def _prepare_document(exercise_id: object, text: object) -> RerankDocument:
    _req(isinstance(exercise_id, str) and bool(exercise_id.strip()) and isinstance(text, str) and bool(text.strip()), "重排候选 ID 与文本必须为非空字符串", RerankInputError)
    _req(len(text.encode("utf-8")) <= MAX_DOCUMENT_BYTES, f"重排候选文本不得超过 {MAX_DOCUMENT_BYTES} 字节", RerankInputError)
    return RerankDocument(exercise_id, text)

def _collect_documents(items: Sequence[Any], text_for) -> tuple[RerankDocument, ...]:
    _req(len(items) <= MAX_DOCUMENTS, f"重排候选不得超过 {MAX_DOCUMENTS} 条", RerankInputError)
    docs, seen = [], set()
    for item in items:
        _req(item.id not in seen, f"重排候选 ID 重复: {item.id}", RerankInputError)
        seen.add(item.id)
        docs.append(_prepare_document(item.id, text_for(item)))
    return tuple(docs)

def build_request(query: object, candidates: Sequence[rs.RetrievalCandidate], records: Sequence[Mapping[str, Any]]) -> RerankRequest:
    prepared, texts = _prepare_query(query), {r["id"]: r["text"] for r in records}
    def text_for(c: rs.RetrievalCandidate) -> object:
        _req(c.id in texts, f"重排候选不在已发布语料中: {c.id}", RerankInputError)
        return texts[c.id]
    return RerankRequest(prepared, _collect_documents(candidates, text_for))

def _require_usage(usage: RerankUsage) -> RerankUsage:
    _req(all(_is_int(v := getattr(usage, n)) and v >= 0 for n in ("requests", "total_tokens")), "重排 usage.requests/total_tokens 必须为非负整数")
    _req(usage.prompt_tokens is None or (_is_int(usage.prompt_tokens) and usage.prompt_tokens >= 0), "重排 usage.prompt_tokens 必须为非负整数")
    return usage

def parse_result(request: RerankRequest, items: Sequence[RerankItem], usage: RerankUsage, request_id: str | None) -> RerankResult:
    if not request.documents:
        _req(not items, "空候选池不得返回重排结果")
        return RerankResult((), RerankUsage(), None)
    _req(len(items) == len(request.documents), f"重排返回数量 {len(items)} 与输入数量 {len(request.documents)} 不一致")
    slots: list[RerankScored | None] = [None] * len(request.documents)
    for item in items:
        _req(_is_int(item.index) and 0 <= item.index < len(request.documents) and slots[item.index] is None, f"重排索引非法或重复: {item.index}")
        _req(not isinstance(item.score, bool) and isinstance(item.score, (int, float)) and math.isfinite(score := float(item.score)) and 0.0 <= score <= 1.0, "重排分数必须为 0 到 1 之间的有限数值")
        slots[item.index] = RerankScored(request.documents[item.index].id, score, item.index)
    _req(not (missing := [i for i, s in enumerate(slots) if s is None]), f"缺少重排索引: {missing}")
    return RerankResult(tuple(sorted((s for s in slots if s is not None), key=lambda row: (-row.rerank_score, row.rrf_rank))), _require_usage(usage), request_id)

def validate_request(request: object) -> RerankRequest:
    _req(isinstance(request, RerankRequest), "重排请求类型必须为 RerankRequest", RerankInputError)
    prepared = _prepare_query(request.query)
    _req(isinstance(request.documents, tuple) and all(isinstance(d, RerankDocument) for d in request.documents), "重排候选必须为 RerankDocument 元组", RerankInputError)
    return RerankRequest(prepared, _collect_documents(request.documents, lambda d: d.text))

def parse_response(request: RerankRequest, payload: object) -> RerankResult:
    _req(isinstance(payload, Mapping) and isinstance(output := payload.get("output"), Mapping) and isinstance(results := output.get("results"), list), "重排响应结构必须包含 output.results 数组")
    items = []
    for row in results:
        _req(isinstance(row, Mapping) and "index" in row and "relevance_score" in row, "重排响应结果项缺少 index 或 relevance_score")
        items.append(RerankItem(row["index"], row["relevance_score"]))
    usage_payload = payload.get("usage")
    _req(isinstance(usage_payload, Mapping) and _is_int(total_tokens := usage_payload.get("total_tokens")), "重排响应 usage.total_tokens 必须为整数")
    # Omitted prompt_tokens becomes None; explicit null or non-int fails.
    _req("prompt_tokens" not in usage_payload or _is_int(usage_payload["prompt_tokens"]), "重排响应 usage.prompt_tokens 必须为整数")
    _req(isinstance(request_id := payload.get("request_id"), str) and bool(request_id.strip()), "重排响应 request_id 必须为非空字符串")
    return parse_result(request, items, RerankUsage(1, usage_payload.get("prompt_tokens"), total_tokens), request_id)

class RerankClient:
    def __init__(self, config: RerankConfig) -> None:
        _req(isinstance(config, RerankConfig), "RerankClient 需要 RerankConfig", TypeError)
        self._config, self._client, self._loop = config, None, None

    @classmethod
    def from_env(cls) -> "RerankClient":
        return cls(load_rerank_config())

    async def __aenter__(self) -> "RerankClient":
        _req(self._client is None, "RerankClient 已在上下文中", RuntimeError)
        self._loop, self._client = asyncio.get_running_loop(), httpx.AsyncClient(timeout=self._config.timeout, transport=httpx.AsyncHTTPTransport(retries=0))
        return self

    async def __aexit__(self, exc_type, exc, exc_tb) -> None:
        if (client := self._client) is not None:
            _req(asyncio.get_running_loop() is self._loop, "RerankClient 必须在所属事件循环中关闭", RuntimeError)
            await client.aclose()
            self._client = self._loop = None

    config = property(lambda self: self._config)

    def _require_client(self) -> httpx.AsyncClient:
        _req(self._client is not None and asyncio.get_running_loop() is self._loop, "RerankClient 必须在所属事件循环的 async with 上下文中使用", RuntimeError)
        return self._client

    async def rerank(self, request: RerankRequest, *, signal: Event | None = None) -> RerankResult:
        validated, client = validate_request(request), self._require_client()
        if not validated.documents:
            return parse_result(validated, (), RerankUsage(), None)
        check_cancelled(signal)
        payload = {"model": self._config.model, "input": {"query": validated.query, "documents": [d.text for d in validated.documents]}}
        return parse_response(validated, await self._post(client, payload, signal))

    async def _post(self, client: httpx.AsyncClient, payload: dict, signal: Event | None) -> object:
        async def send() -> object:
            response = await client.post(self._config.endpoint, json=payload, headers={"Authorization": f"Bearer {self._config.api_key}", "Content-Type": "application/json"})
            response.raise_for_status()
            return response.json()
        return await rs._await_cancellable(send(), signal, RERANK_CANCEL_POLL_SECONDS, BaseException)
