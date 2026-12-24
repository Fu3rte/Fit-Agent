from collections.abc import Callable, Sequence
from threading import Event

from app.agent.tool import BeforeToolCall, BeforeToolCallContext, BeforeToolCallResult
from app.agent.tools.files import check_file_permission
from app.ai.messages import Message, TextContent, UserMessage

PURE_ATTACHMENT_BLOCKED_REASON = (
    "当前轮次仅包含附件、尚未明确处理意图；请先读取全部附件并询问用户希望如何处理，"
    "待用户文字明确要求后再调用 prepare_* 或 cancel_pending_proposal。"
)


def has_nonempty_user_text(message: Message) -> bool:
    if not isinstance(message, UserMessage):
        return False
    if isinstance(message.content, str):
        return bool(message.content.strip())
    return any(isinstance(block, TextContent) and bool(block.text.strip()) for block in message.content)


def is_pure_attachment_message(message: Message, attachments: Sequence[object]) -> bool:
    return isinstance(message, UserMessage) and bool(attachments) and not has_nonempty_user_text(message)


def is_pure_attachment_blocked_tool(name: str) -> bool:
    return name.startswith("prepare_") or name == "cancel_pending_proposal"


def create_before_tool_call(*, is_pure_attachment: Callable[[], bool] | None = None) -> BeforeToolCall:
    async def before_tool_call(context: BeforeToolCallContext, signal: Event | None) -> BeforeToolCallResult | None:
        if signal is not None and signal.is_set():
            return None
        name = context.tool_call.name
        if is_pure_attachment is not None and is_pure_attachment() and is_pure_attachment_blocked_tool(name):
            return BeforeToolCallResult(block=True, reason=PURE_ATTACHMENT_BLOCKED_REASON)
        return check_file_permission(context) if name in {"write", "edit"} else None

    return before_tool_call
