import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from app.ai.messages import UserMessage
from app.application.session.operations import SessionOperations
from app.application.session.runs import SessionRuns
from app.application.session.service import SessionService
from app.domain.session.attachments import AttachmentMetadata
from app.domain.session.errors import RunClosed, SteeringConsumptionConflict
from app.domain.session.models import (
    RunOutcome,
    SteeringCommand,
    SteeringInput,
    SteeringWithdrawal,
    TerminalRunStatus,
)


class _PriorityGate:
    def __init__(self) -> None:
        self._busy, self._consume_waiting, self._cond = False, 0, asyncio.Condition()
    @asynccontextmanager
    async def _acquire(self, *, consume: bool) -> AsyncIterator[None]:
        async with self._cond:
            if consume:
                self._consume_waiting += 1
            try:
                while self._busy or (not consume and self._consume_waiting):
                    await self._cond.wait()
                self._busy = True
            finally:
                if consume:
                    self._consume_waiting -= 1
        try:
            yield
        finally:
            async with self._cond:
                self._busy = False
                self._cond.notify_all()
    def consume_priority(self):
        return self._acquire(consume=True)
    def exclusive(self):
        return self._acquire(consume=False)
@dataclass
class RunSteeringBoundary:
    session_id: str
    notify: Callable[[dict], None]
    queue: deque[SteeringInput] = field(default_factory=deque)
    occupied: dict[int, str] = field(default_factory=dict)
    attachments: dict[int, list[AttachmentMetadata]] = field(default_factory=dict)
    accepting: bool = True
    gate: _PriorityGate = field(default_factory=_PriorityGate)
class SteeringCoordinator:
    def __init__(self, service: SessionService, operations: SessionOperations | None = None, runs: SessionRuns | None = None) -> None:
        self._service = service
        self._operations = operations if operations is not None else service.operations
        self._runs = runs if runs is not None else service.runs
        self._boundaries: dict[str, RunSteeringBoundary] = {}
    def open(self, session_id: str, run_id: str, notify: Callable[[dict], None]) -> None:
        self._boundaries[run_id] = RunSteeringBoundary(session_id, notify)
    def close(self, run_id: str) -> None:
        if (b := self._boundaries.get(run_id)) is not None:
            b.accepting = False
    async def accept(self, run_id: str, command: SteeringCommand, *, credentials: Sequence[str] = ()) -> tuple[bool, SteeringInput]:
        if await self._operations.get_operation(command.operation_id) is not None:
            return False, (await self._service.accept_steering(command, credentials=credentials)).steering
        if (boundary := self._boundaries.get(run_id)) is None:
            if await self._operations.get_operation(command.operation_id) is None:
                raise RunClosed("目标运行已关闭接受入口")
            return False, (await self._service.accept_steering(command, credentials=credentials)).steering
        async with boundary.gate.exclusive():
            b = self._boundaries.get(run_id)
            if (b is None or not b.accepting) and await self._operations.get_operation(command.operation_id) is None:
                raise RunClosed("目标运行已关闭接受入口")
            outcome = await self._service.accept_steering(command, credentials=credentials)
            if outcome.created and b is not None:
                b.queue.append(outcome.steering)
            return outcome.created, outcome.steering
    async def withdraw(self, run_id: str, session_id: str, steering_id: str) -> SteeringWithdrawal:
        if (boundary := self._boundaries.get(run_id)) is not None and steering_id in boundary.occupied.values():
            raise SteeringConsumptionConflict("目标输入正在被消费")
        if boundary is None:
            return await self._runs.withdraw_steering(session_id, run_id, steering_id)
        async with boundary.gate.exclusive():
            if (b := self._boundaries.get(run_id)) is not None and steering_id in b.occupied.values():
                raise SteeringConsumptionConflict("目标输入正在被消费")
            withdrawal = await self._runs.withdraw_steering(session_id, run_id, steering_id)
            if b is not None and withdrawal.changed:
                b.queue = deque(i for i in b.queue if i.id != steering_id)
                b.notify({"steering_id": steering_id, "status": "withdrawn", "entry_id": None, "reason": None})
            return withdrawal
    async def take(self, run_id: str) -> list[UserMessage]:
        b = self._boundary(run_id)
        async with b.gate.consume_priority():
            return self._drain(b)
    async def take_or_close(self, run_id: str) -> list[UserMessage]:
        b = self._boundary(run_id)
        async with b.gate.consume_priority():
            messages = self._drain(b)
            if not messages:
                b.accepting = False
            return messages
    async def attachments_for(self, run_id: str, messages: Sequence[UserMessage]) -> list[list[AttachmentMetadata]]:
        b = self._boundary(run_id)
        return [b.attachments.get(id(m), []) for m in messages]
    async def consume(self, run_id: str, messages: list[UserMessage]) -> str | None:
        b = self._boundary(run_id)
        async with b.gate.consume_priority():
            last_entry_id: str | None = None
            for message in messages:
                if (steering_id := b.occupied.get(id(message))) is None:
                    continue
                result = await self._runs.consume_steering(b.session_id, run_id, steering_id)
                b.occupied.pop(id(message), None)
                b.attachments.pop(id(message), None)
                if result.created:
                    last_entry_id = result.steering.entry_id
                    b.notify({"steering_id": result.steering.id, "status": "consumed", "entry_id": last_entry_id, "reason": None})
            return last_entry_id
    async def finish(self, session_id: str, run_id: str, status: TerminalRunStatus, *, error_code: str | None = None, error_message: str | None = None, stop_reason: str | None = None) -> RunOutcome:
        if (boundary := self._boundaries.get(run_id)) is None:
            return await self._runs.finish_run(session_id, run_id, status, error_code=error_code, error_message=error_message, stop_reason=stop_reason)
        async with boundary.gate.exclusive():
            b = self._boundaries.get(run_id)
            pending = await self._runs.list_pending_steering(session_id, run_id)
            outcome = await self._runs.finish_run(session_id, run_id, status, error_code=error_code, error_message=error_message, stop_reason=stop_reason)
            if b is not None:
                b.accepting = False
                for s in pending:
                    b.notify({"steering_id": s.id, "status": "discarded", "entry_id": None, "reason": status})
                self._boundaries.pop(run_id, None)
            return outcome
    def _boundary(self, run_id: str) -> RunSteeringBoundary:
        if (b := self._boundaries.get(run_id)) is None:
            raise RunClosed("运行已关闭接受入口")
        return b
    def _drain(self, b: RunSteeringBoundary) -> list[UserMessage]:
        messages: list[UserMessage] = []
        while b.queue:
            s = b.queue.popleft()
            b.occupied[id(s.message)] = s.id
            b.attachments[id(s.message)] = s.attachments
            messages.append(s.message)
        return messages
