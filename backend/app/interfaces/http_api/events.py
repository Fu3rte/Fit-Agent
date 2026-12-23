from collections.abc import Callable
from time import monotonic, time_ns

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
        self._turn_index = 0
        self._turn_started_at: dict[str, float] = {}
        self._last_stop_reason: str | None = None
    def _emit_checked(self, kind: str, data: dict) -> None:
        if self._guard.contains(data):
            raise CredentialDetectedError()
        self._publish(kind, data)
    def custom_message(self, entry) -> None:
        self._emit_checked("custom_message", {"type": "custom_message", "entry_id": entry.id, "parent_id": entry.parent_id, "run_id": entry.run_id, "created_at": entry.created_at})
    async def emit(self, event) -> None:
        kind = event["type"]
        if kind == "turn_start":
            turn_id = event["turn_id"]
            turn_index = event.get("turn_index")
            if turn_index is None:
                turn_index = self._turn_index
                self._turn_index += 1
            timestamp = event.get("timestamp")
            if timestamp is None:
                timestamp = time_ns() // 1_000_000
            self._turn_started_at[turn_id] = monotonic()
            self._last_stop_reason = None
            self._emit_checked(kind, {"turn_id": turn_id, "turn_index": turn_index, "timestamp": timestamp})
        elif kind == "turn_end":
            turn_id = event["turn_id"]
            started = self._turn_started_at.pop(turn_id, None)
            duration_ms = event.get("duration_ms")
            if duration_ms is None and started is not None:
                duration_ms = round(max(0.0, (monotonic() - started) * 1000.0), 3)
            stop_reason = event.get("stop_reason")
            if stop_reason is None:
                stop_reason = self._last_stop_reason
            self._emit_checked(kind, {"turn_id": turn_id, "status": event["status"], "duration_ms": duration_ms, "stop_reason": stop_reason})
        elif kind in {"message_start", "message_update", "message_end"}:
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
                self._last_stop_reason = msg.stop_reason
                data.update(entry_id=event["message_id"], parent_id=self._parents.get(event["message_id"]), stop_reason=msg.stop_reason)
            if public_text_visible(data["content"]):
                self._record_first_text()
            self._publish(kind, data)
        elif kind == "tool_start":
            self._emit_checked(kind, {"tool_call_id": event["tool_call_id"], "name": event["name"], "arguments": event["arguments"]})
        elif kind == "tool_result":
            payload = {"tool_call_id": event["tool_call_id"], "content": event["content"], "is_error": event["is_error"], "entry_id": event["message_id"], "parent_id": self._parents.get(event["message_id"])}
            if "duration_ms" in event:
                payload["duration_ms"] = event["duration_ms"]
            if "postprocess_ms" in event:
                payload["postprocess_ms"] = event["postprocess_ms"]
            self._emit_checked(kind, payload)
        elif kind == "tool_execution_end":
            self._emit_checked(kind, public_tool_execution_end(event))
        elif kind == "compaction_start":
            self._emit_checked(kind, {"compaction_id": event["compaction_id"], "reason": event["reason"]})
        elif kind == "compaction_end":
            self._emit_checked(kind, {"compaction_id": event["compaction_id"], "entry_id": event["entry_id"], "parent_id": event["parent_id"]})
        elif kind == "custom_message":
            self._emit_checked(kind, {"type": "custom_message", "entry_id": event["entry_id"], "parent_id": event["parent_id"], "run_id": event["run_id"], "created_at": event["created_at"]})
    def tool_update(self, tool_call_id: str, tool_name: str, result) -> None:
        self._emit_checked("tool_execution_update", public_tool_execution_update(tool_call_id, tool_name, result.content, result.is_error))
