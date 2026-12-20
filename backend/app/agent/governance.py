from __future__ import annotations

import os
from threading import Event, Lock
from time import monotonic
from typing import Callable, Literal, TypeAlias

RUN_EXECUTION_BUDGET_SECONDS, CANCEL_COOPERATIVE_WAIT_SECONDS = 300.0, 10.0
TERMINAL_PERSIST_WAIT_SECONDS, TERMINAL_DRAIN_TOTAL_SECONDS = 10.0, 10.0
DIAGNOSTIC_WRITE_WAIT_SECONDS, SESSION_RUN_RATE_LIMIT = 1.0, "10/minute"
SSE_QUEUE_MAX_EVENTS, SSE_QUEUE_MAX_BYTES, SSE_EVENT_MAX_BYTES = 256, 1024 * 1024, 1024 * 1024
SSE_HEARTBEAT_SECONDS, SSE_SEND_WAIT_SECONDS = 15.0, 10.0
HTTP_CONNECT_SECONDS, HTTP_POOL_SECONDS, HTTP_WRITE_SECONDS, HTTP_READ_SECONDS = 10.0, 5.0, 10.0, 60.0
MODEL_FIRST_INCREMENT_SECONDS, MODEL_INCREMENT_INTERVAL_SECONDS, MODEL_ATTEMPT_SECONDS = 60.0, 60.0, 180.0
TOOL_EXECUTION_SECONDS, RETRY_BACKOFF_CAPS, RETRY_MAX_WAIT_SECONDS = 30.0, (2.0, 4.0), 30.0
RunStopReason: TypeAlias = Literal["model_timeout", "tool_timeout", "run_timeout", "cancelled", "slow_consumer", "output_too_large"]
RunDiagnosticReason: TypeAlias = Literal["worker_stuck", "terminal_persist_failed"]
DIAGNOSTIC_REASONS: frozenset[str] = frozenset({"worker_stuck", "terminal_persist_failed"})
RunStopStatus: TypeAlias = Literal["failed", "cancelled"]
STOP_TERMINAL: dict[RunStopReason, tuple[RunStopStatus, str]] = {
    "model_timeout": ("failed", "model_timeout"), "tool_timeout": ("failed", "tool_timeout"),
    "run_timeout": ("failed", "run_timeout"), "cancelled": ("cancelled", "cancelled"),
    "slow_consumer": ("cancelled", "slow_consumer"), "output_too_large": ("failed", "output_too_large"),
}

def configured_run_budget_seconds() -> float:
    raw = os.environ.get("FIT_AGENT_RUN_BUDGET_SECONDS")
    if raw is None:
        return RUN_EXECUTION_BUDGET_SECONDS
    if (value := float(raw)) <= 0:
        raise ValueError("运行预算必须为正数")
    return value

def stop_terminal(reason: RunStopReason) -> tuple[RunStopStatus, str]:
    return STOP_TERMINAL[reason]

class RunDeadline:
    def __init__(self, seconds: float = RUN_EXECUTION_BUDGET_SECONDS, *, clock: Callable[[], float] = monotonic, started_at: float | None = None) -> None:
        if seconds <= 0:
            raise ValueError("运行预算必须为正数")
        self._clock, self._seconds = clock, float(seconds)
        self._started_at = clock() if started_at is None else started_at
    @property
    def seconds(self) -> float:
        return self._seconds
    @property
    def started_at(self) -> float:
        return self._started_at
    @property
    def expires_at(self) -> float:
        return self._started_at + self._seconds
    def remaining(self) -> float:
        return max(0.0, self.expires_at - self._clock())
    def expired(self) -> bool:
        return self._clock() >= self.expires_at
    def effective(self, ceiling: float) -> float:
        return min(ceiling, self.remaining())

class StopDecision:
    def __init__(self) -> None:
        self._lock, self._reason, self._stopped_at = Lock(), None, None
    def request(self, reason: RunStopReason) -> bool:
        with self._lock:
            if self._reason is not None:
                return False
            self._reason = reason
            self._stopped_at = monotonic() if self._stopped_at is None else self._stopped_at
            return True
    def note_stopped(self) -> None:
        with self._lock:
            if self._stopped_at is None:
                self._stopped_at = monotonic()
    @property
    def reason(self) -> RunStopReason | None:
        with self._lock:
            return self._reason
    @property
    def stopped_at(self) -> float | None:
        with self._lock:
            return self._stopped_at

class RunControl:
    def __init__(self, *, deadline: RunDeadline | None = None, cancel: Event | None = None, stop: StopDecision | None = None) -> None:
        self.cancel, self.deadline, self.stop = (cancel if cancel is not None else Event()), deadline, (stop if stop is not None else StopDecision())
    @property
    def cancelled(self) -> bool:
        return self.cancel.is_set()
    def request_cancel(self, reason: RunStopReason = "cancelled") -> bool:
        recorded = self.stop.request(reason)
        self.cancel.set()
        return recorded
    def note_stop(self) -> None:
        self.stop.note_stopped()
    @property
    def stopped_at(self) -> float | None:
        return self.stop.stopped_at
    def cooperative_deadline(self) -> float | None:
        return None if (s := self.stop.stopped_at) is None else s + CANCEL_COOPERATIVE_WAIT_SECONDS
    def remaining(self) -> float | None:
        return None if self.deadline is None else self.deadline.remaining()
