from collections.abc import Callable

from app.agent.tool import CredentialDetectedError
from app.ai.messages import ThinkingContent
from app.application.session.credentials import CredentialFilter
from app.interfaces.http_api.projections import (
    public_content,
    public_text_visible,
    public_tool_execution_end,
    public_tool_execution_update,
)


class HttpRunEvents:
    def __init__(self, publish: Callable[[str, dict], None], guard: CredentialFilter, parents: dict[str, str], record_first_text: Callable[[], None]) -> None:
        self._publish, self._guard, self._parents, self._record_first_text = publish, guard, parents, record_first_text
    def _emit_checked(self, kind: str, data: dict) -> None:
        if self._guard.contains(data):
            raise CredentialDetectedError()
        self._publish(kind, data)
    def custom_message(self, entry) -> None:
        self._emit_checked("custom_message", {"type": "custom_message", "entry_id": entry.id, "parent_id": entry.parent_id, "run_id": entry.run_id, "created_at": entry.created_at})
    async def emit(self, event) -> None:
        kind = event["type"]
        if kind in {"message_start", "message_update", "message_end"}:
            msg = event["message"]
            if self._guard.contains(msg.model_dump()):
                raise CredentialDetectedError()
            data = {"message_id": event["message_id"], "content": public_content(msg, self._guard, kind != "message_end")}
            if kind == "message_update":
                idx = event["assistant_event"]["content_index"]
                if isinstance(msg.content[idx], ThinkingContent) and msg.content[idx].redacted:
                    return
                data.update(content_index=idx, update_type=event["assistant_event"]["type"])
            elif kind == "message_end":
                data.update(entry_id=event["message_id"], parent_id=self._parents.get(event["message_id"]), stop_reason=msg.stop_reason)
            if public_text_visible(data["content"]):
                self._record_first_text()
            self._publish(kind, data)
        elif kind == "tool_start":
            self._emit_checked(kind, {"tool_call_id": event["tool_call_id"], "name": event["name"], "arguments": event["arguments"]})
        elif kind == "tool_result":
            self._emit_checked(kind, {"tool_call_id": event["tool_call_id"], "content": event["content"], "is_error": event["is_error"], "entry_id": event["message_id"], "parent_id": self._parents.get(event["message_id"])})
        elif kind == "tool_execution_end":
            self._emit_checked(kind, public_tool_execution_end(event))
        elif kind == "compaction_start":
            self._publish(kind, {"compaction_id": event["compaction_id"], "reason": event["reason"]})
        elif kind == "compaction_end":
            self._publish(kind, {"compaction_id": event["compaction_id"], "entry_id": event["entry_id"], "parent_id": event["parent_id"]})
        elif kind == "custom_message":
            self._emit_checked(kind, {"type": "custom_message", "entry_id": event["entry_id"], "parent_id": event["parent_id"], "run_id": event["run_id"], "created_at": event["created_at"]})
    def tool_update(self, tool_call_id: str, tool_name: str, result) -> None:
        self._publish("tool_execution_update", public_tool_execution_update(tool_call_id, tool_name, result.content, result.is_error))
