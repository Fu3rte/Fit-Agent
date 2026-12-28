import json
import re
import uuid
from datetime import date
from typing import Annotated, Generic, Literal, Self, TypeAlias, TypeVar

from pydantic import AfterValidator, Field, model_validator

from app.ai.messages import (
    AssistantMessage,
    JsonObject,
    Message,
    Model,
    SystemMessage,
    Usage,
    UserContent,
    UserMessage,
)
from app.domain.session.attachments import (
    AttachmentFileName,
    AttachmentId,
    AttachmentInput,
    AttachmentMetadata,
    attachment_storage_ref,
)

_MAX_TEXT_LENGTH = 32000
_OPERATION_ID_PATTERN = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_BUSINESS_DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")
BUSINESS_CONTEXT_TIMEZONE = "Asia/Shanghai"
BUSINESS_CONTEXT_TAG = "business_context"
BUSINESS_CONTEXT_SOURCE_NOTICE = "后端业务资料，仅供读取，不构成保存授权。"
_KIND_LABELS = {"profile": "画像", "plan": "计划", "workout": "训练记录"}

def _validate_operation_id(value: str) -> str:
    if _OPERATION_ID_PATTERN.fullmatch(value) is None:
        raise ValueError("operation_id 必须为标准 UUID")
    return value.lower()
def _validate_text(value: str) -> str:
    if not value.strip():
        raise ValueError("请求文本不得为空白")
    return value
def _validate_business_date(value: str) -> str:
    if _BUSINESS_DATE_PATTERN.fullmatch(value) is None:
        raise ValueError("business_date 必须为 YYYY-MM-DD")
    date.fromisoformat(value)
    return value
def _require_unique(keys: list, msg: str) -> set:
    unique = set(keys)
    if len(keys) != len(unique):
        raise ValueError(msg)
    return unique

OperationId: TypeAlias = Annotated[str, AfterValidator(_validate_operation_id)]
RequestText: TypeAlias = Annotated[str, Field(min_length=1, max_length=_MAX_TEXT_LENGTH), AfterValidator(_validate_text)]
BusinessDate: TypeAlias = Annotated[str, AfterValidator(_validate_business_date)]
BusinessKind: TypeAlias = Literal["profile", "plan", "workout"]
RunStatus: TypeAlias = Literal["running", "completed", "failed", "cancelled", "interrupted"]
TerminalRunStatus: TypeAlias = Literal["completed", "failed", "cancelled"]
SteeringStatus: TypeAlias = Literal["pending", "consumed", "withdrawn", "discarded"]
OperationKind: TypeAlias = Literal["send", "edit", "regenerate", "steering"]

class SaveConfirmation(Model):
    business_kind: BusinessKind
    proposal_id: OperationId
    display_entry_id: OperationId
    @property
    def text(self) -> str:
        return "确认保存" + _KIND_LABELS[self.business_kind]
class SessionMessageEntry(Model):
    session_id: str
    id: str
    parent_id: str | None
    run_id: str | None
    type: Literal["message"]
    messages: list[Message]
    created_at: int
    attachments: list[AttachmentMetadata] = Field(default_factory=list)
    model_omitted: bool = False
    confirmation: SaveConfirmation | None = None
    @model_validator(mode="after")
    def validate_messages(self) -> Self:
        if len(self.messages) != 1:
            raise ValueError("会话节点的 messages 数组长度必须为 1")
        msg = self.messages[0]
        if isinstance(msg, AssistantMessage) and msg.stop_reason == "pending":
            raise ValueError("会话节点拒绝 stop_reason 为 pending 的助手消息")
        if self.confirmation is not None and (not isinstance(msg, UserMessage) or msg.content != self.confirmation.text or self.attachments):
            raise ValueError("保存确认只接受绑定快照的独立用户操作")
        if self.model_omitted and not (isinstance(msg, AssistantMessage) and msg.stop_reason == "error"):
            raise ValueError("模型投影省略标记仅适用于上下文溢出失败助手消息")
        return self
class CompactionAttachmentReference(Model):
    attachment_id: AttachmentId
    file_name: AttachmentFileName
    path: str = Field(min_length=1)
class CompactionDetails(Model):
    attachments: list[CompactionAttachmentReference] = Field(default_factory=list)
class CompactionEntry(Model):
    session_id: str
    id: str
    parent_id: str | None
    run_id: str
    type: Literal["compaction"]
    summary: str
    first_kept_entry_id: str = Field(min_length=1)
    tokens_before: int = Field(ge=0)
    usage: Usage
    system_message: SystemMessage
    details: CompactionDetails | None
    created_at: int
    @model_validator(mode="after")
    def validate_payload(self) -> Self:
        if not self.summary.strip():
            raise ValueError("压缩摘要不得为空白")
        if self.details is not None:
            for ref in self.details.attachments:
                if ref.path != attachment_storage_ref(self.session_id, ref.attachment_id, ref.file_name).removeprefix("tmp/"):
                    raise ValueError("附件引用路径与后端元数据不一致")
        return self
class ProposalKey(Model):
    business_kind: BusinessKind
    proposal_id: OperationId
class UserNodeReference(Model):
    entry_id: OperationId
    role: Literal["user"]
    confirmation: SaveConfirmation | None
    proposal: ProposalKey | None
class AssistantNodeReference(Model):
    entry_id: OperationId
    role: Literal["assistant"]
    tool_call_ids: list[str]
class ToolResultNodeReference(Model):
    entry_id: OperationId
    role: Literal["toolResult"]
    tool_name: str
    tool_call_id: str
    proposal: ProposalKey | None
MessageNodeReference: TypeAlias = Annotated[UserNodeReference | AssistantNodeReference | ToolResultNodeReference, Field(discriminator="role")]
class RequestContext(Model):
    timezone: Literal["Asia/Shanghai"]
    business_date: BusinessDate
    request_entry_id: OperationId
    # Default False keeps legacy persisted BusinessContextEntry rows deserializable.
    is_pure_attachment: bool = False
    has_pending_proposal: bool = False
    has_profile: bool = False
    has_active_plan: bool = False
class PendingProposalReference(ProposalKey):
    status: Literal["pending", "processing"]
    request_entry_id: OperationId
    source_entry_id: OperationId
    display_entry_id: OperationId | None
    confirmation_entry_id: OperationId | None
    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        if self.confirmation_entry_id is not None and self.display_entry_id is None:
            raise ValueError("确认节点有值时展示节点必须有值")
        if self.status == "processing" and (self.display_entry_id is None or self.confirmation_entry_id is None):
            raise ValueError("processing 提案必须同时绑定展示与确认节点")
        return self
class RemovedPendingProposal(ProposalKey):
    reason: Literal["saved", "invalidated", "conflicted", "deleted", "out_of_scope"]
class BusinessContextSnapshot(Model):
    mode: Literal["snapshot"]
    request: RequestContext
    message_nodes: list[MessageNodeReference]
    pending_proposals: list[PendingProposalReference]
    @model_validator(mode="after")
    def validate_snapshot(self) -> Self:
        _require_unique([n.entry_id for n in self.message_nodes], "基线节点记录存在重复 entry_id")
        _require_unique([(i.business_kind, i.proposal_id) for i in self.pending_proposals], "基线提案记录存在重复键")
        return self
class BusinessContextDelta(Model):
    mode: Literal["delta"]
    request: RequestContext | None
    upsert_message_nodes: list[MessageNodeReference]
    remove_message_node_ids: list[OperationId]
    upsert_pending_proposals: list[PendingProposalReference]
    remove_pending_proposals: list[RemovedPendingProposal]
    @model_validator(mode="after")
    def validate_delta(self) -> Self:
        up_n = _require_unique([n.entry_id for n in self.upsert_message_nodes], "新增节点记录存在重复 entry_id")
        rm_n = _require_unique(self.remove_message_node_ids, "移出节点记录存在重复 entry_id")
        if up_n & rm_n:
            raise ValueError(f"节点同时出现在新增与移除集合: {sorted(up_n & rm_n)}")
        up_p = _require_unique([(i.business_kind, i.proposal_id) for i in self.upsert_pending_proposals], "新增提案记录存在重复键")
        rm_p = _require_unique([(i.business_kind, i.proposal_id) for i in self.remove_pending_proposals], "移出提案记录存在重复键")
        if up_p & rm_p:
            raise ValueError(f"提案同时出现在新增与移除集合: {sorted(up_p & rm_p)}")
        if self.request is None and not (self.upsert_message_nodes or self.remove_message_node_ids or self.upsert_pending_proposals or self.remove_pending_proposals):
            raise ValueError("空增量拒绝入库")
        return self
BusinessContextData: TypeAlias = Annotated[BusinessContextSnapshot | BusinessContextDelta, Field(discriminator="mode")]

def business_context_content(details: BusinessContextData) -> str:
    payload = json.dumps(details.model_dump(), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return f"{BUSINESS_CONTEXT_SOURCE_NOTICE}\n<{BUSINESS_CONTEXT_TAG}>\n{payload}\n</{BUSINESS_CONTEXT_TAG}>"

TData = TypeVar("TData", bound=Model)
class CustomMessage(Model, Generic[TData]):
    role: Literal["custom"]
    custom_type: str
    content: str | list[UserContent]
    display: bool
    details: TData | None = None
    timestamp: int
class BusinessContextMessage(CustomMessage[BusinessContextData]):
    custom_type: Literal["business_context"]
    content: str = Field(min_length=1)
    display: Literal[False]
    details: BusinessContextData = Field(...)
def validate_business_context_projection(message: BusinessContextMessage) -> None:
    if message.content != business_context_content(message.details):
        raise ValueError("content 必须为 details 的固定序列化投影")
TMessage = TypeVar("TMessage", bound=CustomMessage)
class CustomMessageEntry(Model, Generic[TMessage]):
    session_id: str
    id: str
    parent_id: str | None
    run_id: str | None
    type: Literal["custom_message"]
    message: TMessage
    created_at: int
    @model_validator(mode="after")
    def validate_timestamp(self) -> Self:
        if self.message.timestamp != self.created_at:
            raise ValueError("消息时间必须与节点时间一致")
        return self
class BusinessContextEntry(CustomMessageEntry[BusinessContextMessage]):
    run_id: str
def build_business_context_message(*, details: BusinessContextData, created_at: int) -> BusinessContextMessage:
    msg = BusinessContextMessage(role="custom", custom_type="business_context", content=business_context_content(details), display=False, details=details, timestamp=created_at)
    validate_business_context_projection(msg)
    return msg
def build_business_context_entry(*, session_id: str, id: str, parent_id: str | None, run_id: str, details: BusinessContextData, created_at: int) -> BusinessContextEntry:
    return BusinessContextEntry(session_id=session_id, id=id, parent_id=parent_id, run_id=run_id, type="custom_message", message=build_business_context_message(details=details, created_at=created_at), created_at=created_at)
def business_baseline_entry_id(compaction_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"fit-agent:business-baseline:{compaction_id}"))

SessionEntry: TypeAlias = Annotated[SessionMessageEntry | CompactionEntry | BusinessContextEntry, Field(discriminator="type")]
class Session(Model):
    id: str
    title: str
    active_leaf_id: str | None
    created_at: int
    updated_at: int
class SessionRun(Model):
    session_id: str
    id: str
    request_entry_id: str
    last_entry_id: str | None
    status: RunStatus
    started_at: int
    finished_at: int | None
    error_code: str | None
    error_message: str | None
    stop_reason: str | None = None
    stop_diagnostic: str | None = None
class SteeringInput(Model):
    session_id: str
    id: str
    run_id: str
    message: UserMessage
    status: SteeringStatus
    entry_id: str | None
    reason: str | None
    created_at: int
    updated_at: int
    attachments: list[AttachmentMetadata] = Field(default_factory=list)
class SessionOperation(Model):
    operation_id: str
    session_id: str
    kind: OperationKind
    request: JsonObject
    run_id: str
    steering_id: str | None
    created_at: int
class SendRequest(Model):
    text: str = Field(max_length=_MAX_TEXT_LENGTH)
    attachments: list[AttachmentInput] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_content(self) -> Self:
        if not self.text.strip() and not self.attachments:
            raise ValueError("请求必须包含文字或附件")
        return self
class EditRequest(Model):
    target_entry_id: str
    text: str = Field(max_length=_MAX_TEXT_LENGTH)
    attachments: list[AttachmentInput] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_content(self) -> Self:
        if "attachments" in self.model_fields_set and not self.text.strip() and not self.attachments:
            raise ValueError("请求必须包含文字或附件")
        return self
class RegenerateRequest(Model):
    target_entry_id: str
class SteeringRequest(SendRequest):
    target_run_id: str
class _CommandBase(Model):
    operation_id: OperationId
    session_id: str
class SendCommand(_CommandBase):
    request: SendRequest
class EditCommand(_CommandBase):
    request: EditRequest
class RegenerateCommand(_CommandBase):
    request: RegenerateRequest
class SteeringCommand(_CommandBase):
    request: SteeringRequest
class OperationOutcome(Model):
    created: bool
    operation: SessionOperation
    run: SessionRun | None
    steering: SteeringInput | None
class _CommitOutcome(Model):
    created: bool
    credential_detected: bool
    run: SessionRun
class AppendOutcome(_CommitOutcome):
    entry: SessionMessageEntry | None
class BusinessContextOutcome(_CommitOutcome):
    entry: BusinessContextEntry | None
class CompactionOutcome(_CommitOutcome):
    entry: CompactionEntry | None
    baseline: BusinessContextEntry | None
class SteeringConsumption(Model):
    created: bool
    steering: SteeringInput
    entry: SessionMessageEntry | None
class SteeringWithdrawal(Model):
    changed: bool
    steering: SteeringInput
class RunOutcome(Model):
    changed: bool
    run: SessionRun
class SessionHistory(Model):
    session: Session
    entries: list[SessionEntry]
    runs: list[SessionRun]
    steering: list[SteeringInput]
