from app.ai.messages import (
    AssistantMessage,
    Message,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
    text_projection,
)
from app.application.session.credentials import CredentialFilter
from app.domain.business.models import SaveConfirmationOperation
from app.domain.session.models import (
    BusinessContextEntry,
    CompactionEntry,
    SessionEntry,
    SteeringInput,
)

_NO_CREDENTIALS = CredentialFilter(())
def session_object(s) -> dict:
    return {"session_id": s.id, "title": s.title, "active_leaf_id": s.active_leaf_id, "created_at": s.created_at, "updated_at": s.updated_at}
def run_object(r) -> dict:
    return {"session_id": r.session_id, "run_id": r.id, "request_entry_id": r.request_entry_id, "last_entry_id": r.last_entry_id, "status": r.status, "started_at": r.started_at, "finished_at": r.finished_at, "error_code": r.error_code, "error_message": r.error_message, "stop_reason": r.stop_reason, "stop_diagnostic": r.stop_diagnostic}
def attachment_object(m) -> dict:
    return {"attachment_id": m.attachment_id, "file_name": m.file_name, "size_bytes": m.size_bytes, "created_at": m.created_at}
def steering_object(s) -> dict:
    return {"attachments": [attachment_object(i) for i in s.attachments], "session_id": s.session_id, "run_id": s.run_id, "steering_id": s.id, "status": s.status, "entry_id": s.entry_id, "reason": s.reason, "created_at": s.created_at, "updated_at": s.updated_at}
def send_result(operation_id: str, r) -> dict:
    return {"operation_id": operation_id, "session_id": r.session_id, "run_id": r.id, "request_entry_id": r.request_entry_id, "status": r.status}
def pending_reference(ref) -> dict:
    return {"business_kind": ref.business_kind, "proposal_id": ref.proposal_id, "status": ref.status, "request_entry_id": ref.request_entry_id, "source_entry_id": ref.source_entry_id, "display_entry_id": ref.display_entry_id, "confirmation_entry_id": ref.confirmation_entry_id}
def confirmation_operation_object(operation: SaveConfirmationOperation) -> dict:
    payload = operation.model_dump()
    if payload["error"] is not None and payload["error"]["errors"] is None:
        del payload["error"]["errors"]
    return payload
def public_content(message: AssistantMessage, secrets: CredentialFilter, truncate: bool) -> list[dict]:
    fmt = secrets.tail_safe if truncate else (lambda v: v)
    out = []
    for i, b in enumerate(message.content):
        if isinstance(b, TextContent):
            out.append({"content_index": i, "type": "text", "text": fmt(b.text)})
        elif isinstance(b, ThinkingContent) and not b.redacted:
            out.append({"content_index": i, "type": "thinking", "thinking": fmt(b.thinking)})
        elif isinstance(b, ToolCall):
            out.append({"content_index": i, "type": "tool_call", "tool_call_id": b.id, "name": b.name, "arguments": b.arguments})
    return out
def public_text_visible(content: list[dict]) -> bool:
    return any(b["type"] == "text" and b["text"] for b in content)
def public_tool_execution_end(event: dict) -> dict:
    data = {"tool_call_id": event["tool_call_id"], "tool_name": event["name"], "content": event["content"], "is_error": event["is_error"]}
    if "duration_ms" in event:
        data["duration_ms"] = event["duration_ms"]
    if "postprocess_ms" in event:
        data["postprocess_ms"] = event["postprocess_ms"]
    return data
def public_tool_execution_update(tool_call_id: str, tool_name: str, content: list, is_error: bool) -> dict:
    return {"tool_call_id": tool_call_id, "tool_name": tool_name, "content": text_projection(content), "is_error": is_error}
def public_message(message: Message) -> dict:
    if isinstance(message, SystemMessage):
        return {"role": "system"}
    if isinstance(message, UserMessage):
        return {"role": "user", "attachments": [], "text": text_projection(message.content), "timestamp": message.timestamp}
    if isinstance(message, AssistantMessage):
        return {"role": "assistant", "content": public_content(message, _NO_CREDENTIALS, False), "stop_reason": message.stop_reason, "timestamp": message.timestamp}
    if isinstance(message, ToolResultMessage):
        return {"role": "toolResult", "tool_call_id": message.tool_call_id, "tool_name": message.tool_name, "content": text_projection(message.content), "is_error": message.is_error, "timestamp": message.timestamp}
    raise ValueError("未知消息角色")
def history_entry(entry: SessionEntry) -> dict:
    public = {"type": entry.type, "entry_id": entry.id, "parent_id": entry.parent_id, "run_id": entry.run_id, "created_at": entry.created_at}
    if isinstance(entry, (CompactionEntry, BusinessContextEntry)):
        return public
    msg = public_message(entry.messages[0])
    if msg["role"] == "user":
        msg["attachments"] = [attachment_object(i) for i in entry.attachments]
    return {**public, "message": msg}
def history_steering(s: SteeringInput) -> dict:
    return {**steering_object(s), "text": text_projection(s.message.content), "timestamp": s.message.timestamp}
