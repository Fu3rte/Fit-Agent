from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress

from app.application.memory.dreamer import (
    DEEP_INTERVAL_MS,
    DEEP_LIGHT_RUN_THRESHOLD,
    DEEP_MUTATION_THRESHOLD,
    LIGHT_IDLE_MS,
    LIGHT_TURN_THRESHOLD,
    DreamService,
)
from app.application.memory.store import MemoryStore
from app.application.session.queries import SessionQueries
from app.application.session.runtime import session_gate
from app.domain.memory.models import DreamRun, DreamTier

logger = logging.getLogger(__name__)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class DreamScheduler:
    """Background scheduler evaluating Light and Deep Dreaming triggers."""

    def __init__(
        self,
        store: MemoryStore,
        dream_service: DreamService,
        queries: SessionQueries,
        *,
        poll_interval_seconds: float = 60.0,
    ) -> None:
        self._store = store
        self._dream_service = dream_service
        self._queries = queries
        self._poll_interval = poll_interval_seconds
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._last_activity: dict[str, int] = {}
        self._closing = False

    def notify_run_finished(self, session_id: str) -> None:
        """Non-blocking hook invoked when an acting-agent run terminates."""
        self._last_activity[session_id] = _now_ms()
        self._wake.set()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._closing = False
        self._task = asyncio.get_running_loop().create_task(self._loop(), name="dream-scheduler")

    async def aclose(self) -> None:
        self._closing = True
        self._wake.set()
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _loop(self) -> None:
        while not self._closing:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._poll_interval)
            except TimeoutError:
                pass
            self._wake.clear()
            if self._closing:
                break
            try:
                await self.check_once()
            except Exception:
                logger.exception("DreamScheduler tick failed")

    async def _should_run_light(self, session_id: str, high_note_sessions: set[str], now: int) -> str | None:
        if session_gate(session_id).locked():
            return None
        if session_id in high_note_sessions:
            return "high_priority_note"
        turns, delta = await self._dream_service.count_delta_user_turns(session_id)
        if turns >= LIGHT_TURN_THRESHOLD:
            return "turn_threshold"
        if delta:
            last_act = self._last_activity.get(session_id, delta[-1].created_at)
            if now - last_act >= LIGHT_IDLE_MS:
                return "idle_timeout"
        return None

    async def _should_run_deep(self, now: int) -> str | None:
        last_deep = await self._store.last_completed_dream_at(tier="deep")
        if last_deep is None:
            active_count = await self._store.count_active_memories()
            if active_count == 0:
                return None
            since_ms = 0
        else:
            since_ms = last_deep
            if now - last_deep >= DEEP_INTERVAL_MS:
                return "interval_elapsed"
        if await self._store.count_light_dreams_since(since_ms) >= DEEP_LIGHT_RUN_THRESHOLD:
            return "light_run_threshold"
        if await self._store.count_mutations_since(since_ms) >= DEEP_MUTATION_THRESHOLD:
            return "mutation_threshold"
        return None

    async def check_once(self) -> list[DreamRun]:
        if self._lock.locked():
            return []
        async with self._lock:
            now = _now_ms()
            results: list[DreamRun] = []
            high_note_sessions = set(await self._store.list_session_ids_with_pending_notes(high_priority_only=True))
            sessions = await self._queries.list_sessions()
            for s in sessions:
                reason = await self._should_run_light(s.id, high_note_sessions, now)
                if reason is None:
                    continue
                run = await self._dream_service.run_light(s.id, trigger_reason=reason)
                if run is not None:
                    results.append(run)
            deep_reason = await self._should_run_deep(now)
            if deep_reason is not None:
                results.append(await self._dream_service.run_deep(trigger_reason=deep_reason))
            return results

    async def trigger_manual(self, tier: DreamTier, session_id: str | None = None) -> DreamRun | None:
        async with self._lock:
            if tier == "deep":
                return await self._dream_service.run_deep(trigger_reason="manual")
            target = session_id
            if target is None:
                sessions = await self._queries.list_sessions()
                if not sessions:
                    return None
                target = max(sessions, key=lambda s: s.updated_at).id
            return await self._dream_service.run_light(target, trigger_reason="manual")
