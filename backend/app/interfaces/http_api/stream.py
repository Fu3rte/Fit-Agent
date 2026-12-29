import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from queue import Empty
from threading import Lock
from time import monotonic
from typing import Literal
from uuid import UUID

from fastapi import Request
from fastapi.responses import StreamingResponse

from app.agent.governance import (
    SSE_EVENT_MAX_BYTES,
    SSE_HEARTBEAT_SECONDS,
    SSE_QUEUE_MAX_BYTES,
    SSE_QUEUE_MAX_EVENTS,
    SSE_SEND_WAIT_SECONDS,
    TERMINAL_DRAIN_TOTAL_SECONDS,
    RunControl,
)
from app.application.session.runtime import OUTPUT_TOO_LARGE_MESSAGE
from app.application.session.runtime import RunState as ApplicationRunState

QUEUE_OK, QUEUE_CLOSED, SSE_HEARTBEAT = "ok", "closed", b": keep-alive\n\n"


@dataclass(frozen=True)
class AgentEvent:
    event: Literal[
        "turn_start", "turn_end",
        "message_start", "message_update", "message_end", "tool_start",
        "tool_execution_update", "tool_execution_end", "tool_result",
        "steering_status", "compaction_start", "compaction_end",
        "custom_message", "done", "error",
    ]
    data: dict


def encode(event: AgentEvent) -> str:
    return f"event: {event.event}\ndata: {json.dumps(event.data, ensure_ascii=False, allow_nan=False)}\n\n"
@dataclass(frozen=True)
class EncodedEvent:
    event: AgentEvent
    payload: bytes
    @property
    def name(self) -> str:
        return self.event.event
class BoundedEventQueue:
    def __init__(self, *, max_events: int = SSE_QUEUE_MAX_EVENTS, max_bytes: int = SSE_QUEUE_MAX_BYTES, max_event_bytes: int = SSE_EVENT_MAX_BYTES) -> None:
        self._lock, self._items, self._bytes, self._accepting = Lock(), deque(), 0, True
        self._terminal: EncodedEvent | None = None
        self._terminal_at: float | None = None
        self.max_events, self.max_bytes, self.max_event_bytes = max_events, max_bytes, max_event_bytes
    @property
    def pending_events(self) -> int:
        with self._lock:
            return len(self._items)
    @property
    def pending_bytes(self) -> int:
        with self._lock:
            return self._bytes
    @property
    def accepting(self) -> bool:
        with self._lock:
            return self._accepting
    @property
    def terminal_filled(self) -> bool:
        with self._lock:
            return self._terminal is not None
    def put(self, event: EncodedEvent) -> str:
        size = len(event.payload)
        with self._lock:
            if size > self.max_event_bytes:
                self._accepting = False
                return "output_too_large"
            if not self._accepting:
                return QUEUE_CLOSED
            if len(self._items) >= self.max_events or self._bytes + size > self.max_bytes:
                self._accepting = False
                return "slow_consumer"
            self._items.append(event)
            self._bytes += size
            return QUEUE_OK
    def put_terminal(self, event: EncodedEvent) -> str:
        with self._lock:
            self._accepting = False
            if self._terminal is not None:
                return QUEUE_CLOSED
            if len(event.payload) > self.max_event_bytes:
                return "output_too_large"
            self._terminal, self._terminal_at = event, monotonic()
            return QUEUE_OK
    def take(self) -> EncodedEvent | None:
        with self._lock:
            if not self._items:
                return None
            ev = self._items.popleft()
            self._bytes -= len(ev.payload)
            return ev
    def empty(self) -> bool:
        with self._lock:
            return not self._items and self._terminal is None
    def get_nowait(self) -> AgentEvent:
        if (ev := self.take()) is not None:
            return ev.event
        with self._lock:
            if self._terminal is not None:
                t, self._terminal = self._terminal, None
                return t.event
        raise Empty
    def take_terminal(self) -> EncodedEvent | None:
        with self._lock:
            return self._terminal
    def terminal_remaining(self) -> float | None:
        with self._lock:
            return None if self._terminal_at is None else TERMINAL_DRAIN_TOTAL_SECONDS - (monotonic() - self._terminal_at)
    def close_normal(self) -> None:
        with self._lock:
            self._accepting = False
class HttpRunOutput:
    def __init__(self, run_id: UUID, control: RunControl) -> None:
        self.run_id, self.control, self.events = run_id, control, BoundedEventQueue()
        self._state_lock, self._last_tool_call_id = Lock(), None
    def close_normal(self) -> None:
        self.events.close_normal()
    def publish(self, name: str, data: dict) -> bool:
        with self._state_lock:
            if name == "tool_start":
                self._last_tool_call_id = data.get("tool_call_id")
            elif name == "tool_result":
                self._last_tool_call_id = None
        ev = AgentEvent(name, {"run_id": str(self.run_id), **data})
        outcome = self.events.put(EncodedEvent(ev, encode(ev).encode("utf-8")))
        if outcome in {"output_too_large", "slow_consumer"}:
            self.control.request_cancel(outcome)
        return outcome == QUEUE_OK
    def publish_terminal(self, name: Literal["done", "error"], data: dict) -> None:
        if name == "error":
            with self._state_lock:
                data = {"tool_call_id": self._last_tool_call_id, **data}
        ev = AgentEvent(name, {"run_id": str(self.run_id), **data})
        if self.events.put_terminal(EncodedEvent(ev, encode(ev).encode("utf-8"))) == "output_too_large":
            fb = AgentEvent("error", {"run_id": str(self.run_id), "status": "failed", "code": "output_too_large", "message": OUTPUT_TOO_LARGE_MESSAGE, "tool_call_id": None})
            self.events.put_terminal(EncodedEvent(fb, encode(fb).encode("utf-8")))
class RunState(ApplicationRunState):
    output: HttpRunOutput
    def __init__(self, session_id: UUID, *, budget_seconds: float | None = None, run_id: UUID | None = None):
        super().__init__(session_id, create_output=HttpRunOutput, budget_seconds=budget_seconds, run_id=run_id)
    @property
    def events(self) -> BoundedEventQueue:
        return self.output.events
def stream(request: Request, state: RunState) -> AsyncIterator[bytes]:
    async def generate() -> AsyncIterator[bytes]:
        last_emit = monotonic()
        while not state.closed_without_terminal:
            if await request.is_disconnected():
                state.disconnect()
                return
            if state.events.terminal_filled and (rem := state.events.terminal_remaining()) is not None and rem <= 0:
                return
            if (ev := state.events.take() or (state.events.take_terminal() if state.events.terminal_filled else None)) is not None:
                yield ev.payload
                last_emit = monotonic()
                if ev.name in {"done", "error"}:
                    return
                continue
            if (idle := monotonic() - last_emit) >= SSE_HEARTBEAT_SECONDS:
                yield SSE_HEARTBEAT
                last_emit = monotonic()
            else:
                await asyncio.sleep(min(0.02, max(0.001, SSE_HEARTBEAT_SECONDS - idle)))
    return generate()
class RunStream(StreamingResponse):
    def __init__(self, state: RunState, body: AsyncIterator[bytes]):
        super().__init__(body, media_type="text/event-stream", headers={
            "Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Session-ID": str(state.session_id),
            "X-Operation-ID": state.operation_id, "X-Run-ID": str(state.run_id), "X-Request-Entry-ID": state.request_entry_id,
        })
        self.state = state
    async def __call__(self, scope, receive, send):
        async def bounded_send(message):
            pending, started = asyncio.ensure_future(send(message)), monotonic()
            try:
                while True:
                    timeout = SSE_SEND_WAIT_SECONDS - (monotonic() - started)
                    if (rem := self.state.events.terminal_remaining()) is not None:
                        timeout = min(timeout, rem)
                    if timeout <= 0:
                        raise TimeoutError("SSE 发送超过时限")
                    if (await asyncio.wait({pending}, timeout=min(0.05, timeout)))[0]:
                        await pending
                        return
            finally:
                if not pending.done():
                    pending.cancel()
        try:
            await super().__call__(scope, receive, bounded_send)
        finally:
            self.state.disconnect()
