import asyncio
import logging
from collections.abc import Callable
from contextvars import ContextVar
from math import ceil
from threading import Event, Lock
from time import time
from typing import Literal, Protocol
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from limits import parse
from limits.storage import MemoryStorage
from limits.strategies import MovingWindowRateLimiter

from app.agent.governance import (
    SESSION_RUN_RATE_LIMIT,
    RunControl,
    RunDeadline,
    configured_run_budget_seconds,
)
from app.agent.tool import ToolExecutionTracker
from app.application.session.steering import SteeringCoordinator

OUTPUT_TOO_LARGE_MESSAGE = "输出内容超过单事件上限，已结束本次运行。"
logger = logging.getLogger(__name__)
active, runs_lock, _runtime_lock = Lock(), Lock(), Lock()
accepting_runs = Event()
_run_scope: ContextVar[str] = ContextVar("fit_agent_run_scope", default="")
_run_slots: dict[str, bool] = {}
_fault_states: dict[str, bool] = {}
coordination: set[asyncio.Task] = set()
operation_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
session_gates: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
def current_run_scope() -> str:
    return _run_scope.get() or "global"
def set_run_scope(scope: str):
    return _run_scope.set(scope)
def reset_run_scope(token) -> None:
    _run_scope.reset(token)
def operation_lock(operation_id: str) -> asyncio.Lock:
    return operation_locks.setdefault(operation_id, asyncio.Lock())
def session_gate(session_id: str) -> asyncio.Lock:
    return session_gates.setdefault(session_id, asyncio.Lock())
def acquire_run_slot(scope: str | None = None) -> bool:
    if (key := scope or current_run_scope()) == "global":
        return active.acquire(blocking=False)
    with _runtime_lock:
        if _run_slots.get(key, False):
            return False
        _run_slots[key] = True
        return True
def release_run_slot(scope: str | None = None) -> None:
    if (key := scope or current_run_scope()) == "global":
        active.release()
        return
    with _runtime_lock:
        _run_slots.pop(key, None)
def track(task: asyncio.Task) -> None:
    coordination.add(task)
    def finalized(completed: asyncio.Task) -> None:
        coordination.discard(completed)
        if not completed.cancelled() and (err := completed.exception()) is not None:
            logger.error("运行收尾任务异常（%s），保留数据库真实状态。", type(err).__name__)
    task.add_done_callback(finalized)
class SessionRunRateLimiter:
    def __init__(self, rate: str = SESSION_RUN_RATE_LIMIT) -> None:
        self._rate, self._limiter = parse(rate), MovingWindowRateLimiter(MemoryStorage())
    def available(self, session_id: str) -> bool:
        return self._limiter.test(self._rate, session_id)
    def consume(self, session_id: str) -> bool:
        return self._limiter.hit(self._rate, session_id)
    def remaining(self, session_id: str) -> int:
        return self._limiter.get_window_stats(self._rate, session_id).remaining
    def retry_after(self, session_id: str) -> int:
        return max(1, ceil(self._limiter.get_window_stats(self._rate, session_id).reset_time - time()))
session_run_limits = SessionRunRateLimiter()
def enter_fault_closure(scope: str | None = None) -> None:
    with _runtime_lock:
        _fault_states[scope or current_run_scope()] = True
def is_fault_closed(scope: str | None = None) -> bool:
    with _runtime_lock:
        return _fault_states.get(scope or current_run_scope(), False)
def reset_fault_closure(scope: str | None = None) -> None:
    with _runtime_lock:
        _fault_states.pop(scope or current_run_scope(), None)
class RunOutput(Protocol):
    def publish(self, name: str, data: dict) -> bool: ...
    def publish_terminal(self, name: Literal["done", "error"], data: dict) -> None: ...
    def close_normal(self) -> None: ...
class RunState:
    def __init__(self, session_id: UUID, *, create_output: Callable[[UUID, RunControl], RunOutput], budget_seconds: float | None = None, run_id: UUID | None = None) -> None:
        self.run_id, self.session_id = run_id if run_id is not None else uuid4(), session_id
        self.operation_id = self.request_entry_id = ""
        self.cancel = Event()
        self.control = RunControl(deadline=RunDeadline(configured_run_budget_seconds() if budget_seconds is None else budget_seconds), cancel=self.cancel)
        self.output = create_output(self.run_id, self.control)
        self.tool_tracker = ToolExecutionTracker()
        self.coordinator: SteeringCoordinator | None = None
        self.task: asyncio.Task | None = None
        self.closed_without_terminal = False
        self.secrets: tuple[str, ...] = ()
        self.origin, self.run_scope = "send", "global"
        self.observation_factory: Callable[[], object] | None = None
        self.fault_reason, self.inflight_work = None, None
        self.inflight_tools: tuple = ()
        self.inflight_reads: list[asyncio.Task] = []
        self.diagnostic_tasks: list[asyncio.Task] = []
    def publish(self, name: str, data: dict) -> bool:
        return self.output.publish(name, data)
    def publish_terminal(self, name: Literal["done", "error"], data: dict) -> None:
        self.output.publish_terminal(name, data)
    def disconnect(self) -> None:
        self.control.request_cancel("cancelled")
        if self.coordinator is not None:
            self.coordinator.close(str(self.run_id))
    def mark_fault(self, reason: str, work, tools: tuple) -> None:
        self.fault_reason, self.inflight_work, self.inflight_tools = reason, work, tools
        self.closed_without_terminal = True
        self.output.close_normal()
runs: dict[UUID, RunState] = {}
