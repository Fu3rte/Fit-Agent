from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from threading import Event

from app.agent import tool as T
from app.agent.budget import RequestBudget
from app.agent.cache_observation import CacheObserver
from app.agent.governance import TOOL_EXECUTION_SECONDS, RunControl, RunDeadline
from app.agent.message_context import ConvertToLlm, TransformContext, convert_to_llm
from app.agent.telemetry import TraceSpan
from app.ai.messages import Message
from app.ai.types import ModelSpec
from app.domain.session.models import BusinessContextEntry
from app.model_config import ModelConfig


@dataclass(frozen=True)
class LoopCompactionResult:
    entry_id: str
    parent_id: str
    messages: list[Message]
    baseline: BusinessContextEntry | None = None

@dataclass
class CompactionHooks:
    estimate_request: Callable[[], Awaitable[int]]
    compact: Callable[[str, Event | None, TraceSpan], Awaitable[LoopCompactionResult]]
    context_window: int
    reserve_tokens: int

@dataclass
class AgentLoopConfig:
    model: ModelConfig
    max_turns: int
    model_spec: ModelSpec | None = None
    request_budget: RequestBudget | None = None
    deadline: RunDeadline | None = None
    run_control: RunControl | None = None
    tool_tracker: T.ToolExecutionTracker | None = None
    tool_timeout_seconds: float = TOOL_EXECUTION_SECONDS
    compaction: CompactionHooks | None = None
    tool_execution: T.ExecutionMode = "parallel"
    convert_to_llm: ConvertToLlm = convert_to_llm
    transform_context: TransformContext | None = None
    get_steering_messages: Callable[[], Awaitable[list[Message]]] | None = None
    get_steering_messages_or_close: Callable[[], Awaitable[list[Message]]] | None = None
    project_steering: Callable[[list[Message]], list[Message]] | None = None
    on_steering_consumed: Callable[[list[Message]], Awaitable[None]] | None = None
    save_message: Callable[[str, Message], Awaitable[None]] | None = None
    bind_tools: Callable[[str], dict[str, T.AgentTool]] | None = None
    before_tool_call: T.BeforeToolCall | None = None
    after_tool_call: T.AfterToolCall | None = None
    on_tool_update: T.OnToolUpdate | None = None
    contains_credentials: T.CredentialCheck | None = None
    observation: CacheObserver | None = None
    trace_span: TraceSpan | None = None
    max_consecutive_tool_errors: int | None = 3
