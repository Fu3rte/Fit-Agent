import asyncio
import math
from collections.abc import Sequence
from dataclasses import make_dataclass

from openai import AsyncOpenAI

from app.application.business import retrieval_config as rc
from app.application.business.retrieval_text import normalize

MAX_BATCH_SIZE = 10
EmbeddingUsage = make_dataclass("EmbeddingUsage", [("requests", int, 0), ("prompt_tokens", int, 0), ("total_tokens", int, 0)], frozen=True)

class EmbeddingResponseError(Exception):
    pass

def _req(condition: bool, message: str, exc: type[Exception] = EmbeddingResponseError) -> None:
    if not condition:
        raise exc(message)

def _prepare_text(text: object) -> str:
    _req(isinstance(text, str), "编码输入必须是字符串", TypeError)
    _req(bool(text.strip()) and bool(prepared := normalize(text)), "编码文本不得为空或规范化后为空", ValueError)
    return prepared

def _validate_vector(vector: object, dimensions: int) -> list[float]:
    _req(isinstance(vector, (list, tuple)) and len(vector) == dimensions, f"向量必须是长度为 {dimensions} 的序列")
    cleaned = []
    for value in vector:
        _req(not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(number := float(value)), "向量元素必须是有限数值")
        cleaned.append(number)
    _req(math.sqrt(sum(v * v for v in cleaned)) != 0.0, "向量范数为零")
    return cleaned

def validate_embedding_data(items: Sequence[object], expected_count: int, dimensions: int) -> list[list[float]]:
    _req(not isinstance(expected_count, bool) and isinstance(expected_count, int) and expected_count > 0, "期望数量必须为正整数")
    _req(len(data := list(items)) == expected_count, f"返回数量 {len(data)} 与该批输入数量 {expected_count} 不一致")
    slots: list[list[float] | None] = [None] * expected_count
    for item in data:
        _req(not isinstance(index := getattr(item, "index", None), bool) and isinstance(index, int), "index 必须是整数")
        _req(0 <= index < expected_count and slots[index] is None, f"index {index} 越界或重复")
        slots[index] = _validate_vector(getattr(item, "embedding", None), dimensions)
    _req(not (missing := [i for i, s in enumerate(slots) if s is None]), f"缺少 index: {missing}")
    return [s for s in slots if s is not None]

class EmbeddingClient:
    def __init__(self, config: rc.EmbeddingConfig, *, timeout: float | None = None) -> None:
        self._config, self._timeout = config, rc.validate_timeout(config.timeout if timeout is None else timeout)
        self._client: AsyncOpenAI | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._usage = EmbeddingUsage()

    @classmethod
    def from_env(cls, *, timeout: float | None = None) -> "EmbeddingClient":
        return cls(rc.load_embedding_config(), timeout=timeout)

    async def __aenter__(self) -> "EmbeddingClient":
        _req(self._client is None, "EmbeddingClient 已在上下文中", RuntimeError)
        kwargs: dict[str, object] = {"api_key": self._config.api_key, "base_url": self._config.base_url, "max_retries": 0, **({"timeout": self._timeout} if self._timeout is not None else {})}
        self._loop, self._client = asyncio.get_running_loop(), AsyncOpenAI(**kwargs)
        return self

    async def __aexit__(self, exc_type, exc, exc_tb) -> None:
        if self._client is not None:
            await self.client.close()
            self._client = self._loop = None

    config, effective_timeout, usage = property(lambda s: s._config), property(lambda s: s.client.timeout), property(lambda s: s._usage)

    @property
    def client(self) -> AsyncOpenAI:
        _req(self._client is not None and asyncio.get_running_loop() is self._loop, "EmbeddingClient 必须在所属事件循环的 async with 上下文中使用", RuntimeError)
        return self._client

    async def _embed(self, texts: list[str]):
        response = await self.client.embeddings.create(model=self._config.model, input=texts, dimensions=self._config.dimensions, encoding_format="float")
        u = getattr(response, "usage", None)
        self._usage = EmbeddingUsage(self._usage.requests + 1, self._usage.prompt_tokens + int(getattr(u, "prompt_tokens", 0) or 0), self._usage.total_tokens + int(getattr(u, "total_tokens", 0) or 0))
        return response

    async def encode_query(self, text: str) -> list[float]:
        return (await self.encode_batch([text]))[0]

    async def encode_batch(self, texts: Sequence[str]) -> list[list[float]]:
        _req(bool(prepared := [_prepare_text(t) for t in texts]), "批量编码输入不得为空", ValueError)
        results: list[list[float]] = []
        for s in range(0, len(prepared), MAX_BATCH_SIZE):
            batch = prepared[s : s + MAX_BATCH_SIZE]
            results.extend(validate_embedding_data((await self._embed(batch)).data, len(batch), self._config.dimensions))
        return results
