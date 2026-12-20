from __future__ import annotations

import asyncio
from collections.abc import Callable
from threading import Event

import httpx

from app.ai.types import check_cancelled
from app.application.health.cache import AsyncSWRSingleflightCache
from app.application.health.client import MiHealthClient
from app.health_config import HealthConfig, HealthNotConfigured, load_health_config


class MiHealthRuntime:
    # 绑定事件循环，持有可热重配的 MiHealthClient 与 SWR 缓存。
    def __init__(
        self, *, config_loader: Callable[[], HealthConfig] = load_health_config,
        transport_factory: Callable[[], httpx.AsyncBaseTransport | None] | None = None, cache_max_entries: int = 256,
    ) -> None:
        self._config_loader, self._transport_factory = config_loader, transport_factory
        self.cache = AsyncSWRSingleflightCache(max_entries=cache_max_entries)
        self._client = self._config = self._fingerprint = self._loop = None
        self._lock = asyncio.Lock()
    def _bind_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("MiHealthRuntime 属于其它事件循环")
        self._loop = loop
    async def _reset_client(self) -> None:
        if self._client is not None:
            await self._client.aclose()
        self._client = self._config = self._fingerprint = None
    async def ensure_client(self, signal: Event | None = None) -> tuple[MiHealthClient, HealthConfig]:
        self._bind_loop()
        check_cancelled(signal)
        async with self._lock:
            check_cancelled(signal)
            cfg = self._config_loader()
            if not cfg.enabled:
                raise HealthNotConfigured("Mi Health Pro 集成已禁用。")
            fp = (cfg.base_url.rstrip("/"), cfg.api_key or "", float(cfg.timeout_seconds))
            if self._client is not None and self._fingerprint == fp:
                self._config = cfg
                return self._client, cfg
            old_fp = self._fingerprint
            await self._reset_client()
            if old_fp is not None and old_fp != fp:
                self.cache.invalidate_all()
            tr = self._transport_factory() if self._transport_factory is not None else None
            self._client = MiHealthClient(cfg.base_url, api_key=cfg.api_key, timeout_seconds=cfg.timeout_seconds, transport=tr)
            self._config, self._fingerprint = cfg, fp
            return self._client, cfg
    async def _reset_and(self, op: Callable[[], object]) -> None:
        self._bind_loop()
        async with self._lock:
            await self._reset_client()
            res = op()
            if asyncio.iscoroutine(res):
                await res
    async def reconfigure(self) -> None: await self._reset_and(self.cache.invalidate_all)
    async def close(self) -> None: await self._reset_and(self.cache.aclose)
