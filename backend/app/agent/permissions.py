from threading import Event

from app.agent.tool import BeforeToolCall, BeforeToolCallContext, BeforeToolCallResult
from app.agent.tools.files import check_file_permission


def create_before_tool_call() -> BeforeToolCall:
    async def before_tool_call(context: BeforeToolCallContext, signal: Event | None) -> BeforeToolCallResult | None:
        if signal is not None and signal.is_set():
            return None
        return check_file_permission(context) if context.tool_call.name in {"write", "edit"} else None

    return before_tool_call
