import hashlib
import re
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from threading import Event
from time import time_ns
from typing import Literal, NotRequired, Protocol, TypeAlias, TypedDict

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.agent import governance as G
from app.agent.budget import MAX_MODEL_STEP_ATTEMPTS, RequestBudget
from app.ai import messages as M


@dataclass(frozen=True)
class ModelTimeouts:
    http_connect_seconds: float = G.HTTP_CONNECT_SECONDS
    http_pool_seconds: float = G.HTTP_POOL_SECONDS
    http_write_seconds: float = G.HTTP_WRITE_SECONDS
    http_read_seconds: float = G.HTTP_READ_SECONDS
    first_increment_seconds: float = G.MODEL_FIRST_INCREMENT_SECONDS
    increment_interval_seconds: float = G.MODEL_INCREMENT_INTERVAL_SECONDS
    attempt_seconds: float = G.MODEL_ATTEMPT_SECONDS

@dataclass(frozen=True)
class RetryPolicy:
    backoff_caps: tuple[float, ...] = G.RETRY_BACKOFF_CAPS
    max_wait_seconds: float = G.RETRY_MAX_WAIT_SECONDS
    max_attempts: int = MAX_MODEL_STEP_ATTEMPTS

DEFAULT_MODEL_TIMEOUTS = ModelTimeouts()
DEFAULT_RETRY_POLICY = RetryPolicy()

ReasoningEffort: TypeAlias = Literal["low", "medium", "high"]
LIGHT_DREAMER_REASONING_EFFORT: ReasoningEffort = "low"
DEEP_DREAMER_REASONING_EFFORT: ReasoningEffort = "high"
DREAMER_REASONING_EFFORT: ReasoningEffort = DEEP_DREAMER_REASONING_EFFORT

MAX_TOKENS_PRESETS = (4096, 8192, 16384, 32768, 65536, 131072)
CONTEXT_WINDOW_PRESETS = (65536, 128000, 200000, 262144, 524288, 1000000)
MaxTokensPreset: TypeAlias = Literal[4096, 8192, 16384, 32768, 65536, 131072]
ContextWindowPreset: TypeAlias = Literal[65536, 128000, 200000, 262144, 524288, 1000000]

class ModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    api: str
    provider: str
    id: str
    base_url: str
    context_window: int = Field(gt=0)
    max_tokens: int = Field(gt=0)
    headers: dict[str, str] | None = None
    thinking: ReasoningEffort = "high"

class CallObservation(Protocol):
    @property
    def finished(self) -> bool: ...
    def observe(self, request: dict, model: ModelSpec) -> None: ...
    def finish(self, usage: M.Usage | None, status: str) -> None: ...
    def fail(self, aborted: bool, error_info: dict | None = None) -> None: ...
    def record_first_text(self) -> None: ...

class LlmContext(TypedDict):
    messages: list[M.Message]

class StreamOptions(TypedDict):
    api_key: str
    signal: NotRequired[Event | None]
    deadline: NotRequired[G.RunDeadline | None]
    budget: NotRequired[RequestBudget | None]
    recovery: NotRequired[bool]
    internal: NotRequired[bool]
    run_control: NotRequired[G.RunControl | None]
    timeouts: NotRequired[ModelTimeouts | None]
    retry_policy: NotRequired[RetryPolicy | None]
    max_tokens: NotRequired[int | None]
    temperature: NotRequired[float | None]
    reasoning_effort: NotRequired[ReasoningEffort | None]
    headers: NotRequired[dict[str, str] | None]
    observation: NotRequired[CallObservation | None]
    observation_factory: NotRequired[Callable[[], CallObservation | None] | None]

DoneReason: TypeAlias = Literal["stop", "length", "toolUse", "error", "aborted"]
_Idx = {"content_index": int, "partial": M.AssistantMessage}
StartEvent = TypedDict("StartEvent", {"type": Literal["start"], "partial": M.AssistantMessage})
TextStartEvent = TypedDict("TextStartEvent", {"type": Literal["text_start"], **_Idx})
TextDeltaEvent = TypedDict("TextDeltaEvent", {"type": Literal["text_delta"], "delta": str, **_Idx})
TextEndEvent = TypedDict("TextEndEvent", {"type": Literal["text_end"], "content": str, **_Idx})
ThinkingStartEvent = TypedDict("ThinkingStartEvent", {"type": Literal["thinking_start"], **_Idx})
ThinkingDeltaEvent = TypedDict("ThinkingDeltaEvent", {"type": Literal["thinking_delta"], "delta": str, **_Idx})
ThinkingEndEvent = TypedDict("ThinkingEndEvent", {"type": Literal["thinking_end"], "content": str, **_Idx})
ToolCallStartEvent = TypedDict("ToolCallStartEvent", {"type": Literal["toolcall_start"], **_Idx})
ToolCallDeltaEvent = TypedDict("ToolCallDeltaEvent", {"type": Literal["toolcall_delta"], "delta": str, **_Idx})
ToolCallEndEvent = TypedDict("ToolCallEndEvent", {"type": Literal["toolcall_end"], "tool_call": M.ToolCall, **_Idx})
DoneEvent = TypedDict("DoneEvent", {"type": Literal["done"], "reason": DoneReason, "message": M.AssistantMessage})
AssistantStreamEvent: TypeAlias = (
    StartEvent | TextStartEvent | TextDeltaEvent | TextEndEvent
    | ThinkingStartEvent | ThinkingDeltaEvent | ThinkingEndEvent
    | ToolCallStartEvent | ToolCallDeltaEvent | ToolCallEndEvent | DoneEvent
)
StreamFunction: TypeAlias = Callable[[ModelSpec, LlmContext, StreamOptions], AsyncGenerator[AssistantStreamEvent, None]]

def check_cancelled(signal: Event | None) -> None:
    if signal is not None and signal.is_set():
        raise CancelledError("执行已取消")

def _normalize_tool_ids(messages: list[M.Message], pattern: str, prefix: str) -> dict[str, str]:
    identifiers: dict[str, str] = {}
    used: set[str] = set()
    for message in messages:
        if not isinstance(message, M.AssistantMessage):
            continue
        for block in message.content:
            if isinstance(block, M.ToolCall):
                ident = block.id if re.fullmatch(pattern, block.id) else prefix + hashlib.sha256(block.id.encode()).hexdigest()[:32]
                if ident in used:
                    raise ValueError("规范化工具调用 ID 冲突")
                used.add(ident)
                identifiers[block.id] = ident
    return identifiers

def _check_thinking_replay(block: M.ThinkingContent, message: M.AssistantMessage, model: ModelSpec, api: str) -> None:
    if (block.thinking or block.thinking_signature is not None or block.redacted) and (
        message.api != api or message.provider != model.provider or message.model != model.id
    ):
        raise ValueError("思考回放的 api/provider/model 与目标不一致")

def _new_pending_assistant(api: str, model: ModelSpec) -> M.AssistantMessage:
    return M.AssistantMessage(
        role="assistant", content=[], api=api, provider=model.provider, model=model.id,
        usage=None, stop_reason="pending", timestamp=time_ns() // 1_000_000,
    )

def _build_http_timeout(options: StreamOptions) -> httpx.Timeout:
    timeouts = options.get("timeouts") or DEFAULT_MODEL_TIMEOUTS
    deadline = options.get("deadline")
    rem = max(0.001, deadline.remaining()) if deadline is not None else None
    def lim(v: float) -> float:
        return v if rem is None else min(v, rem)
    return httpx.Timeout(
        connect=lim(timeouts.http_connect_seconds), read=lim(timeouts.http_read_seconds),
        write=lim(timeouts.http_write_seconds), pool=lim(timeouts.http_pool_seconds),
    )
