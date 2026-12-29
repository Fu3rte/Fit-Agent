from typing import Annotated, Literal, TypeAlias
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    RootModel,
    field_validator,
    model_validator,
)

from app.agent.compaction import ContextWindowBreakdown
from app.agent.governance import RunStopReason
from app.agent.telemetry import (
    AgentRunAttributes,
    CompactionAttributes,
    ModelAttributes,
    ToolAttributes,
    TurnAttributes,
)
from app.ai.types import ContextWindowPreset, MaxTokensPreset, ReasoningEffort
from app.domain.business.models import (
    BusinessFieldError,
    SaveConfirmationKind,
    SaveConfirmationResult,
    SaveConfirmationStatus,
    WorkoutListArguments,
)
from app.domain.session.attachments import AttachmentInput
from app.domain.session.models import OperationKind, RunStatus, SteeringStatus
from app.model_config import API_VALUES, validate_http_url, validate_token_bounds


def path_uuid(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("身份必须为字符串")
    canonical = str(UUID(value))
    if value.lower() != canonical:
        raise ValueError("路径身份必须为标准带连字符的 UUID")
    return canonical
PathUUID = Annotated[str, BeforeValidator(path_uuid)]
class _StrictWire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: PathUUID
    title: str = Field(strict=True, min_length=1, max_length=32000)
    @field_validator("title")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("title 必须包含非空文本")
        return value
class RunRequest(_StrictWire):
    session_id: PathUUID
    operation_id: PathUUID
    request: str = Field(max_length=32000)
    attachments: list[AttachmentInput] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_content(self):
        if not self.request.strip() and not self.attachments:
            raise ValueError("请求必须包含文字或附件")
        return self
class EditPayload(_StrictWire):
    session_id: PathUUID
    operation_id: PathUUID
    target_entry_id: PathUUID
    request: str = Field(max_length=32000)
    attachments: list[AttachmentInput] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_content(self):
        if "attachments" in self.model_fields_set and not self.request.strip() and not self.attachments:
            raise ValueError("请求必须包含文字或附件")
        return self
class RegeneratePayload(_StrictWire):
    session_id: PathUUID
    operation_id: PathUUID
    target_entry_id: PathUUID
class SteeringRequest(_StrictWire):
    session_id: PathUUID
    operation_id: PathUUID
    message: str = Field(max_length=32000)
    attachments: list[AttachmentInput] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_content(self):
        if not self.message.strip() and not self.attachments:
            raise ValueError("请求必须包含文字或附件")
        return self
class WithdrawRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: PathUUID
class SaveConfirmationWire(_StrictWire):
    operation_id: PathUUID
    business_kind: Literal["profile", "plan", "workout"]
    proposal_id: PathUUID
    display_entry_id: PathUUID
class ProviderWriteBody(_StrictWire):
    api: str
    base_url: str
    model: str
    api_key: str
    provider: str = ""
    thinking: ReasoningEffort = "high"
    max_tokens: MaxTokensPreset | None = None
    context_window: ContextWindowPreset | None = None
    @field_validator("api")
    @classmethod
    def registered(cls, value: str) -> str:
        if value not in API_VALUES:
            raise ValueError("仅支持 openai-completions 与 anthropic-messages")
        return value
    @field_validator("base_url")
    @classmethod
    def http_url(cls, value: str) -> str:
        return validate_http_url(value)
    @field_validator("model", "api_key")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("字段必须包含非空白内容")
        return value
    @model_validator(mode="after")
    def check_token_bounds(self):
        validate_token_bounds(self.max_tokens, self.context_window)
        return self
class WorkoutQuery(WorkoutListArguments):
    model_config = ConfigDict(extra="forbid", strict=False, allow_inf_nan=False)


class _ResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


ModelApi: TypeAlias = Literal["openai-completions", "anthropic-messages"]
DiscardReason: TypeAlias = Literal["completed", "failed", "cancelled", "interrupted"]
PublicStopReason: TypeAlias = Literal["stop", "length", "toolUse", "error", "aborted"]
UpdateType: TypeAlias = Literal[
    "text_start", "text_delta", "text_end",
    "thinking_start", "thinking_delta", "thinking_end",
    "toolcall_start", "toolcall_delta", "toolcall_end",
]
SseErrorCode: TypeAlias = Literal[
    "execution_failed", "cancelled", "credential_detected", "compaction_failed",
    "context_budget_exceeded", "context_overflow", "model_request_limit_exceeded",
    "model_output_limit_exceeded", "provider_quota_exceeded", "model_timeout",
    "tool_timeout", "run_timeout", "slow_consumer", "output_too_large",
]


class ProviderStatusResponse(_ResponseModel):
    api: ModelApi | None
    base_url: str | None
    model: str | None
    provider: str | None
    api_key: str | None
    thinking: ReasoningEffort
    max_tokens: MaxTokensPreset | None
    context_window: ContextWindowPreset | None


class ProviderTestResponse(_ResponseModel):
    ok: bool
    latency_ms: int
    message: str


class SessionResponse(_ResponseModel):
    session_id: str
    title: str
    active_leaf_id: str | None
    created_at: int
    updated_at: int


class SessionListResponse(_ResponseModel):
    sessions: list[SessionResponse]


class SessionDeleteResponse(_ResponseModel):
    session_id: str
    deleted: Literal[True]


class AttachmentResponse(_ResponseModel):
    attachment_id: str
    file_name: str
    size_bytes: int
    created_at: int


class AttachmentContentResponse(AttachmentResponse):
    text: str


class SessionRunResponse(_ResponseModel):
    session_id: str
    run_id: str
    request_entry_id: str
    last_entry_id: str | None
    status: RunStatus
    started_at: int
    finished_at: int | None
    error_code: str | None
    error_message: str | None
    stop_reason: RunStopReason | None
    stop_diagnostic: str | None = None


class SessionRunListResponse(_ResponseModel):
    session_id: str
    runs: list[SessionRunResponse]


class SendResultResponse(_ResponseModel):
    operation_id: str
    session_id: str
    run_id: str
    request_entry_id: str
    status: RunStatus


class SteeringInputResponse(_ResponseModel):
    attachments: list[AttachmentResponse]
    session_id: str
    run_id: str
    steering_id: str
    status: SteeringStatus
    entry_id: str | None
    reason: DiscardReason | None
    created_at: int
    updated_at: int


class HistorySteeringResponse(SteeringInputResponse):
    text: str
    timestamp: int | float


class RunSteeringListResponse(_ResponseModel):
    session_id: str
    run_id: str
    steering: list[HistorySteeringResponse]


class SteeringReceiveResponse(_ResponseModel):
    operation_id: str
    session_id: str
    run_id: str
    steering_id: str
    created: bool
    status: Literal["accepted", "pending", "consumed", "withdrawn", "discarded"]
    entry_id: str | None
    reason: DiscardReason | None


class SteeringWithdrawResponse(_ResponseModel):
    session_id: str
    run_id: str
    steering_id: str
    status: Literal["withdrawn", "discarded"]
    entry_id: str | None
    reason: DiscardReason | None


class OperationQueryResponse(_ResponseModel):
    operation_id: str
    session_id: str
    accepted: bool
    kind: OperationKind | None
    run: SessionRunResponse | None
    steering: SteeringInputResponse | None


class ClientAttemptReceiptResponse(_ResponseModel):
    status: Literal["recorded", "duplicate", "skipped"]
    observation_id: str
    reason: Literal["cloud_unavailable"] | None = None


class PendingProposalReferenceResponse(_ResponseModel):
    business_kind: SaveConfirmationKind
    proposal_id: str
    status: Literal["pending", "processing"]
    request_entry_id: str
    source_entry_id: str
    display_entry_id: str | None
    confirmation_entry_id: str | None


class ConfirmationErrorResponse(_ResponseModel):
    code: str
    message: str
    errors: list[BusinessFieldError] | None = None


class ConfirmationOperationResponse(_ResponseModel):
    session_id: str
    operation_id: str
    business_kind: SaveConfirmationKind
    proposal_id: str
    display_entry_id: str
    confirmation_entry_id: str
    status: SaveConfirmationStatus
    result: SaveConfirmationResult | None
    error: ConfirmationErrorResponse | None
    created_at: int
    updated_at: int


class PublicTextContent(_ResponseModel):
    content_index: int
    type: Literal["text"]
    text: str


class PublicThinkingContent(_ResponseModel):
    content_index: int
    type: Literal["thinking"]
    thinking: str


class PublicToolCallContent(_ResponseModel):
    content_index: int
    type: Literal["tool_call"]
    tool_call_id: str
    name: str
    arguments: dict[str, JsonValue]


PublicAssistantContent: TypeAlias = Annotated[
    PublicTextContent | PublicThinkingContent | PublicToolCallContent,
    Field(discriminator="type"),
]


class PublicSystemMessage(_ResponseModel):
    role: Literal["system"]


class PublicUserMessage(_ResponseModel):
    role: Literal["user"]
    attachments: list[AttachmentResponse]
    text: str
    timestamp: int | float


class PublicAssistantMessage(_ResponseModel):
    role: Literal["assistant"]
    content: list[PublicAssistantContent]
    stop_reason: PublicStopReason
    timestamp: int | float


class PublicToolResultMessage(_ResponseModel):
    role: Literal["toolResult"]
    tool_call_id: str
    tool_name: str
    content: str
    is_error: bool
    timestamp: int | float


PublicMessageResponse: TypeAlias = Annotated[
    PublicSystemMessage | PublicUserMessage | PublicAssistantMessage | PublicToolResultMessage,
    Field(discriminator="role"),
]


class _HistoryEntryBase(_ResponseModel):
    entry_id: str
    parent_id: str | None
    run_id: str | None
    created_at: int


class HistoryMessageEntryResponse(_HistoryEntryBase):
    type: Literal["message"]
    message: PublicMessageResponse


class HistoryCompactionEntryResponse(_HistoryEntryBase):
    type: Literal["compaction"]


class HistoryCustomMessageEntryResponse(_HistoryEntryBase):
    type: Literal["custom_message"]


HistoryEntryResponse: TypeAlias = Annotated[
    HistoryMessageEntryResponse | HistoryCompactionEntryResponse | HistoryCustomMessageEntryResponse,
    Field(discriminator="type"),
]


class SessionHistoryResponse(_ResponseModel):
    session: SessionResponse
    entries: list[HistoryEntryResponse]
    runs: list[SessionRunResponse]
    steering: list[HistorySteeringResponse]
    confirmations: list[ConfirmationOperationResponse]
    pending_proposals: list[PendingProposalReferenceResponse]


class _SseDataBase(_ResponseModel):
    run_id: str


class SseTurnStartData(_SseDataBase):
    turn_id: str
    turn_index: int | None = None
    timestamp: int | None = None


class SseTurnEndData(_SseDataBase):
    turn_id: str
    status: Literal["completed", "failed", "cancelled"]
    duration_ms: float | None = None
    stop_reason: str | None = None


class SseMessageStartData(_SseDataBase):
    message_id: str
    content: list[PublicAssistantContent]


class SseMessageUpdateData(_SseDataBase):
    message_id: str
    content: list[PublicAssistantContent]
    content_index: int
    update_type: UpdateType


class SseMessageEndData(_SseDataBase):
    message_id: str
    content: list[PublicAssistantContent]
    entry_id: str
    parent_id: str | None
    stop_reason: PublicStopReason


class SseToolStartData(_SseDataBase):
    tool_call_id: str
    name: str
    arguments: dict[str, JsonValue]


class SseToolExecutionUpdateData(_SseDataBase):
    tool_call_id: str
    tool_name: str
    content: str
    is_error: bool


class SseToolExecutionEndData(_SseDataBase):
    tool_call_id: str
    tool_name: str
    content: str
    is_error: bool
    duration_ms: float | None = None
    postprocess_ms: float | None = None


class SseToolResultData(_SseDataBase):
    tool_call_id: str
    content: str
    is_error: bool
    entry_id: str
    parent_id: str | None
    duration_ms: float | None = None
    postprocess_ms: float | None = None


class SseCompactionStartData(_SseDataBase):
    compaction_id: str
    reason: Literal["threshold", "overflow"]


class SseCompactionEndData(_SseDataBase):
    compaction_id: str
    entry_id: str
    parent_id: str


class SseSteeringStatusData(_SseDataBase):
    steering_id: str
    status: Literal["consumed", "withdrawn", "discarded"]
    entry_id: str | None
    reason: DiscardReason | None


class SseCustomMessageData(_SseDataBase):
    type: Literal["custom_message"]
    entry_id: str
    parent_id: str | None
    created_at: int


class SseDoneData(_SseDataBase):
    status: Literal["completed"]
    stop_reason: Literal["stop"]


class SseErrorData(_SseDataBase):
    status: Literal["failed", "cancelled"]
    code: SseErrorCode
    message: str
    tool_call_id: str | None


class SseTurnStartEvent(_ResponseModel):
    event: Literal["turn_start"]
    data: SseTurnStartData


class SseTurnEndEvent(_ResponseModel):
    event: Literal["turn_end"]
    data: SseTurnEndData


class SseMessageStartEvent(_ResponseModel):
    event: Literal["message_start"]
    data: SseMessageStartData


class SseMessageUpdateEvent(_ResponseModel):
    event: Literal["message_update"]
    data: SseMessageUpdateData


class SseMessageEndEvent(_ResponseModel):
    event: Literal["message_end"]
    data: SseMessageEndData


class SseToolStartEvent(_ResponseModel):
    event: Literal["tool_start"]
    data: SseToolStartData


class SseToolExecutionUpdateEvent(_ResponseModel):
    event: Literal["tool_execution_update"]
    data: SseToolExecutionUpdateData


class SseToolExecutionEndEvent(_ResponseModel):
    event: Literal["tool_execution_end"]
    data: SseToolExecutionEndData


class SseToolResultEvent(_ResponseModel):
    event: Literal["tool_result"]
    data: SseToolResultData


class SseCompactionStartEvent(_ResponseModel):
    event: Literal["compaction_start"]
    data: SseCompactionStartData


class SseCompactionEndEvent(_ResponseModel):
    event: Literal["compaction_end"]
    data: SseCompactionEndData


class SseSteeringStatusEvent(_ResponseModel):
    event: Literal["steering_status"]
    data: SseSteeringStatusData


class SseCustomMessageEvent(_ResponseModel):
    event: Literal["custom_message"]
    data: SseCustomMessageData


class SseDoneEvent(_ResponseModel):
    event: Literal["done"]
    data: SseDoneData


class SseErrorEvent(_ResponseModel):
    event: Literal["error"]
    data: SseErrorData


SseEventPayload: TypeAlias = Annotated[
    SseTurnStartEvent
    | SseTurnEndEvent
    | SseMessageStartEvent
    | SseMessageUpdateEvent
    | SseMessageEndEvent
    | SseToolStartEvent
    | SseToolExecutionUpdateEvent
    | SseToolExecutionEndEvent
    | SseToolResultEvent
    | SseCompactionStartEvent
    | SseCompactionEndEvent
    | SseSteeringStatusEvent
    | SseCustomMessageEvent
    | SseDoneEvent
    | SseErrorEvent,
    Field(discriminator="event"),
]


class SseEventEnvelope(RootModel[SseEventPayload]):
    pass


class UsageTokensResponse(_ResponseModel):
    input: int | float
    output: int | float
    cache_read: int | float
    cache_write: int | float
    cache_write_1h: int | float | None = None
    reasoning: int | float | None = None
    total_tokens: int | float


class UsageSummaryResponse(UsageTokensResponse):
    call_count: int
    compaction_call_count: int


class SystemPromptSnapshotResponse(_ResponseModel):
    entry_id: str
    content: str
    sections: dict[str, str | None] | None
    created_at: int


class CompactionSummaryMetaResponse(_ResponseModel):
    entry_id: str
    run_id: str
    created_at: int
    first_kept_entry_id: str
    tokens_before: int
    tokens_after: int | None
    reason: Literal["threshold", "overflow"] | None
    summarized_entry_count: int


class SessionContextResponse(_ResponseModel):
    session_id: str
    system_prompt: SystemPromptSnapshotResponse | None
    breakdown: ContextWindowBreakdown
    usage: UsageSummaryResponse
    run_count: int
    entry_count: int
    trace_available: bool
    latest_compaction: CompactionSummaryMetaResponse | None


class CacheObservationItemResponse(_ResponseModel):
    observation_id: str
    recorded_at: int
    api: str
    provider: str
    model: str
    endpoint: str
    session_id: str
    run_id: str
    message_id: str | None
    compaction_id: str | None
    call_kind: str
    call_index: int
    category: str
    system_hash: str
    tools_hash: str
    message_count: int
    first_difference_index: int | None
    known_events: list[str]
    status: str
    input_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    failure: dict[str, JsonValue] | None
    attempt_index: int | None
    backoff_delay_ms: float | None


class CacheObservationListResponse(_ResponseModel):
    session_id: str
    run_id: str | None
    observations: list[CacheObservationItemResponse]


class TraceRunSummaryResponse(_ResponseModel):
    run_id: str
    session_id: str
    status: RunStatus
    stop_reason: RunStopReason | None
    stop_diagnostic: str | None
    error_code: str | None
    error_message: str | None
    started_at: int
    finished_at: int | None


class _TraceSpanBase(_ResponseModel):
    trace_id: str
    span_id: int
    parent_span_id: int | None
    session_id: str
    run_id: str | None
    operation_id: str
    started_at: int
    finished_at: int
    duration_ms: float
    status: Literal["completed", "failed", "cancelled"]
    error_code: str | None


class TraceAgentRunSpanResponse(_TraceSpanBase):
    name: Literal["agent_run"]
    attributes: AgentRunAttributes


class TraceTurnSpanResponse(_TraceSpanBase):
    name: Literal["turn"]
    attributes: TurnAttributes


class TraceModelSpanResponse(_TraceSpanBase):
    name: Literal["model"]
    attributes: ModelAttributes


class TraceToolSpanResponse(_TraceSpanBase):
    name: Literal["tool"]
    attributes: ToolAttributes


class TraceCompactionSpanResponse(_TraceSpanBase):
    name: Literal["compaction"]
    attributes: CompactionAttributes


TraceSpanResponse: TypeAlias = Annotated[
    TraceAgentRunSpanResponse
    | TraceTurnSpanResponse
    | TraceModelSpanResponse
    | TraceToolSpanResponse
    | TraceCompactionSpanResponse,
    Field(discriminator="name"),
]


class RunCompactionItemResponse(_ResponseModel):
    entry_id: str
    tokens_before: int
    tokens_after: int | None
    reason: Literal["threshold", "overflow"] | None
    first_kept_entry_id: str
    summarized_entry_count: int
    summary: str


class RunTraceResponse(_ResponseModel):
    run: TraceRunSummaryResponse
    trace_available: bool
    spans: list[TraceSpanResponse]
    usage: UsageSummaryResponse
    compactions: list[RunCompactionItemResponse]


class _EntryDetailBase(_ResponseModel):
    entry_id: str
    parent_id: str | None
    run_id: str | None
    created_at: int


class AssistantEntryDetailResponse(_EntryDetailBase):
    detail_type: Literal["assistant"]
    role: Literal["assistant"]
    stop_reason: PublicStopReason
    raw_stop_reason: str | None
    response_id: str | None
    response_model: str | None
    provider: str
    model: str
    api: str
    context_overflow: bool
    error_message: str | None
    usage: UsageTokensResponse | None
    content: list[PublicAssistantContent]


class ToolResultEntryDetailResponse(_EntryDetailBase):
    detail_type: Literal["toolResult"]
    role: Literal["toolResult"]
    tool_call_id: str
    tool_name: str
    is_error: bool
    content: str


class SystemEntryDetailResponse(_EntryDetailBase):
    detail_type: Literal["system"]
    role: Literal["system"]
    content: str
    sections: dict[str, str | None] | None


class CompactionEntryDetailResponse(_EntryDetailBase):
    detail_type: Literal["compaction"]
    summary: str
    first_kept_entry_id: str
    tokens_before: int
    tokens_after: int | None
    reason: Literal["threshold", "overflow"] | None
    summarized_entry_count: int
    summarized_entry_ids: list[str]
    previous_compaction_id: str | None
    usage: UsageTokensResponse
    system_prompt: str | None


class CustomMessageEntryDetailResponse(_EntryDetailBase):
    detail_type: Literal["custom_message"]
    custom_type: str
    display: bool


EntryDetailResponse: TypeAlias = Annotated[
    AssistantEntryDetailResponse
    | ToolResultEntryDetailResponse
    | SystemEntryDetailResponse
    | CompactionEntryDetailResponse
    | CustomMessageEntryDetailResponse,
    Field(discriminator="detail_type"),
]


ContextStreamContentBlock: TypeAlias = Annotated[
    PublicTextContent | PublicToolCallContent,
    Field(discriminator="type"),
]


class ContextStreamToolResponse(_ResponseModel):
    name: str
    description: str
    parameters: dict[str, JsonValue]


class ContextStreamItemResponse(_ResponseModel):
    index: int
    kind: Literal["system", "tools", "user", "assistant", "toolResult", "compaction", "custom_message"]
    role: Literal["system", "user", "assistant", "toolResult"]
    title: str
    entry_id: str | None = None
    created_at: int | None = None
    content: str
    tools: list[ContextStreamToolResponse] | None = None
    blocks: list[ContextStreamContentBlock] | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    is_error: bool | None = None
    tokens_before: int | None = None
    first_kept_entry_id: str | None = None
    custom_type: str | None = None


class ContextStreamResponse(_ResponseModel):
    session_id: str
    active_leaf_id: str | None
    item_count: int
    items: list[ContextStreamItemResponse]


class SpanModelOutputResponse(_ResponseModel):
    entry_id: str
    text: str
    content: list[ContextStreamContentBlock]


class _SpanDetailBase(_ResponseModel):
    session_id: str
    run_id: str
    trace_id: str
    span_id: int
    parent_span_id: int | None
    started_at: int
    finished_at: int
    duration_ms: float
    status: Literal["completed", "failed", "cancelled"]


class ModelSpanDetailResponse(_SpanDetailBase):
    span_name: Literal["model"]
    call_kind: Literal["normal", "history_summary", "turn_prefix_summary"] | None
    message_id: str | None
    compaction_id: str | None
    entry_id: str | None
    matched_by: Literal["entry_id", "message_id", "response_id", "run_order", "none"]
    model: str | None
    response_model: str | None
    stop_reason: PublicStopReason | None
    raw_stop_reason: str | None
    first_text_ms: float | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    input_messages: list[ContextStreamItemResponse]
    output_message: SpanModelOutputResponse | None


class ToolSpanDetailResponse(_SpanDetailBase):
    span_name: Literal["tool"]
    tool_name: str | None
    tool_call_id: str | None
    execution_ms: float | None
    postprocess_ms: float | None
    is_error: bool | None
    error_code: str | None
    arguments: dict[str, JsonValue] | None
    output: str | None
    assistant_entry_id: str | None
    tool_result_entry_id: str | None


class CompactionSpanDetailResponse(_SpanDetailBase):
    span_name: Literal["compaction"]
    compaction_id: str | None
    reason: Literal["threshold", "overflow"] | None
    tokens_before: int | None
    tokens_after: int | None
    summarized_entry_count: int | None
    first_kept_entry_id: str | None
    summary: str | None


SpanDetailResponse: TypeAlias = Annotated[
    ModelSpanDetailResponse | ToolSpanDetailResponse | CompactionSpanDetailResponse,
    Field(discriminator="span_name"),
]
