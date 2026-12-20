from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from concurrent.futures import CancelledError
from contextlib import suppress
from threading import Event
from typing import Any, NamedTuple

from app.ai.types import check_cancelled
from app.application.health.models import HealthPerfSnapshot

CANCEL_POLL_SECONDS, LATENCY_WINDOW_SIZE = 0.05, 200
_CANCEL = (CancelledError, asyncio.CancelledError)
_CacheEntry = NamedTuple("_CacheEntry", [("value", Any), ("created_at", float), ("soft_expires_at", float), ("hard_expires_at", float), ("generation", int)])

def _hard_ttl_seconds(ttl: float) -> float: return max(300.0, ttl * 5.0)
def _percentile(vals: list[float], pct: float) -> float:
    if not vals:
        return 0.0
    pos = (len(vals) - 1) * pct
    lo, hi = math.floor(pos), math.ceil(pos)
    return round(vals[lo] if lo == hi else vals[lo] * (1.0 - pos + lo) + vals[hi] * (pos - lo), 2)
def _swallow_unretrieved(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        with suppress(BaseException):
            task.exception()
async def _await_task_with_signal(task: asyncio.Task[Any], signal: Event | None) -> Any:
    if signal is None:
        return await asyncio.shield(task)
    while True:
        done, _ = await asyncio.wait({task}, timeout=CANCEL_POLL_SECONDS)
        if task in done:
            return task.result()
        if signal.is_set():
            check_cancelled(signal)

class AsyncSWRSingleflightCache:
    # 有界 LRU + 软硬双 TTL + singleflight + 代际隔离。
    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries, self._generation = max(1, int(max_entries)), 0
        self._entries: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._inflight: dict[tuple[int, str], asyncio.Task[Any]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._latencies: deque[float] = deque(maxlen=LATENCY_WINDOW_SIZE)
        self._hits = self._misses = self._stale_hits = self._coalesced = 0
        self._fallbacks = self._errors = self._evictions = self._upstream_calls = 0
    def invalidate_all(self) -> int:
        self._generation += 1
        self._entries.clear()
        self._inflight = {k: v for k, v in self._inflight.items() if k[0] == self._generation}
        return self._generation
    def _store_entry(self, key: str, value: Any, *, ttl_seconds: float, generation: int) -> None:
        if generation != self._generation or ttl_seconds <= 0:
            return
        now = time.monotonic()
        self._entries[key] = _CacheEntry(value, now, now + ttl_seconds, now + _hard_ttl_seconds(ttl_seconds), generation)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
            self._evictions += 1
    async def _run_tracked(
        self, gen: int, key: str, loader: Callable[[], Awaitable[Any]], ttl: float, *, bg: bool = False
    ) -> Any:
        self._upstream_calls += 1
        try:
            value = await loader()
        except _CANCEL:
            raise
        except Exception:
            self._errors += 1
            if bg:
                return None  # 后台 SWR 失败已计入 _errors，保留旧条目供回退。
            raise
        self._store_entry(key, value, ttl_seconds=ttl, generation=gen)
        return value
    async def _exec(
        self, gen: int, key: str, loader: Callable[[], Awaitable[Any]], ttl: float, *, track: bool = True, bg: bool = False
    ) -> Any:
        started, cur, fk = time.monotonic(), asyncio.current_task(), (gen, key)
        try:
            return await self._run_tracked(gen, key, loader, ttl, bg=bg)
        finally:
            self._latencies.append((time.monotonic() - started) * 1000.0)
            if track and self._inflight.get(fk) is cur:
                self._inflight.pop(fk, None)
    def _start_flight(self, gen: int, key: str, loader: Callable[[], Awaitable[Any]], ttl: float, *, bg: bool = False) -> asyncio.Task[Any]:
        task = asyncio.create_task(self._exec(gen, key, loader, ttl, bg=bg))
        self._inflight[(gen, key)] = task
        task.add_done_callback(_swallow_unretrieved)
        if bg:
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        return task
    def _grace_fallback(self, key: str, gen: int) -> _CacheEntry | None:
        e = self._entries.get(key)
        if e is not None and e.generation == gen and time.monotonic() < e.hard_expires_at:
            self._entries.move_to_end(key)
            return e
        return None
    async def get_or_load(
        self, key: str, loader: Callable[[], Awaitable[Any]], *, ttl_seconds: float, signal: Event | None = None, swr: bool = True
    ) -> tuple[Any, str]:
        check_cancelled(signal)
        gen = self._generation
        if ttl_seconds <= 0:
            value = await self._exec(gen, key, loader, 0.0, track=False)
            check_cancelled(signal)
            return value, "miss"
        now, e = time.monotonic(), self._entries.get(key)
        if e is not None and e.generation == gen:
            if now < e.soft_expires_at:
                self._entries.move_to_end(key)
                self._hits += 1
                return e.value, "hit"
            if swr and now < e.hard_expires_at:
                self._entries.move_to_end(key)
                self._stale_hits += 1
                ex = self._inflight.get((gen, key))
                if ex is None or ex.done():
                    self._start_flight(gen, key, loader, ttl_seconds, bg=True)
                return e.value, "stale_hit"
        task = self._inflight.get((gen, key))
        if task is not None and not task.done():
            self._coalesced += 1
        else:
            self._misses += 1
            task = self._start_flight(gen, key, loader, ttl_seconds)
        try:
            return await _await_task_with_signal(task, signal), "miss"
        except _CANCEL:
            raise
        except Exception:
            fb = self._grace_fallback(key, gen)
            if fb is None:
                raise
            self._fallbacks += 1
            return fb.value, "fallback"
    def snapshot(self) -> HealthPerfSnapshot:
        lat, denom = sorted(self._latencies), self._hits + self._stale_hits + self._misses
        return HealthPerfSnapshot(
            cache_entries=len(self._entries), hits=self._hits, misses=self._misses, stale_hits=self._stale_hits,
            coalesced=self._coalesced, fallbacks=self._fallbacks, errors=self._errors, evictions=self._evictions,
            hit_rate=round((self._hits + self._stale_hits) / denom, 4) if denom else 0.0, upstream_calls=self._upstream_calls,
            p50_ms=_percentile(lat, 0.50), p95_ms=_percentile(lat, 0.95),
            avg_ms=round(sum(lat) / len(lat), 2) if lat else 0.0, generation=self._generation,
        )
    async def aclose(self) -> None:
        tasks = list(self._bg_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()
