import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class ReplacementCoordinator:
    # 编辑/重新生成登记意图后，确认事务在 COMMIT 瞬间按 pending_count 裁决是否回滚让位。
    def __init__(self) -> None:
        self._condition, self._pending = asyncio.Condition(), {}

    def pending_count(self, session_id: str) -> int: return self._pending.get(session_id, 0)

    @asynccontextmanager
    async def register(self, session_id: str) -> AsyncIterator[None]:
        async with self._condition:
            self._pending[session_id] = self._pending.get(session_id, 0) + 1
            self._condition.notify_all()
        try:
            yield
        finally:
            async with self._condition:
                remaining = self._pending.get(session_id, 0) - 1
                if remaining > 0:
                    self._pending[session_id] = remaining
                else:
                    self._pending.pop(session_id, None)
                self._condition.notify_all()

    async def wait_clear(self, session_id: str) -> None:
        async with self._condition:
            while self._pending.get(session_id):
                await self._condition.wait()
