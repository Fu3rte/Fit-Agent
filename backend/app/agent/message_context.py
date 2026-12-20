from collections.abc import Awaitable, Callable
from concurrent.futures import CancelledError
from inspect import isawaitable
from threading import Event
from typing import Annotated, TypeAlias

from pydantic import Field, TypeAdapter

from app.agent.compaction_summary import (
    COMPACTION_SUMMARY_PREFIX,
    COMPACTION_SUMMARY_SUFFIX,
    CompactionSummaryMessage,
)
from app.ai.context import normalize_context
from app.ai.messages import Message, TextContent, UserMessage
from app.domain.session.models import BusinessContextMessage

AgentMessage: TypeAlias = Annotated[
    Message | CompactionSummaryMessage | BusinessContextMessage,
    Field(discriminator="role"),
]
TransformContext: TypeAlias = Callable[[list[AgentMessage], Event | None], Awaitable[list[AgentMessage]]]
ConvertToLlm: TypeAlias = Callable[[list[AgentMessage]], list[Message] | Awaitable[list[Message]]]
_message_list_adapter = TypeAdapter(list[Message])
_agent_list_adapter = TypeAdapter(list[AgentMessage])


def _revalidate(adapter: TypeAdapter, messages: list):
    validated = adapter.validate_python(messages, strict=True)
    return adapter.validate_python([m.model_dump(exclude_unset=True) for m in validated], strict=True)


def business_context_to_llm(message: BusinessContextMessage) -> Message:
    return UserMessage(role="user", content=[TextContent(type="text", text=message.content)], timestamp=message.timestamp)


def convert_to_llm(messages: list[AgentMessage]) -> list[Message]:
    projected = _revalidate(_agent_list_adapter, messages)
    return _revalidate(_message_list_adapter, [
        UserMessage(
            role="user",
            content=[TextContent(type="text", text=COMPACTION_SUMMARY_PREFIX + m.summary + COMPACTION_SUMMARY_SUFFIX)],
            timestamp=m.timestamp,
        ) if isinstance(m, CompactionSummaryMessage)
        else business_context_to_llm(m) if isinstance(m, BusinessContextMessage)
        else m
        for m in projected
    ])


async def prepare_message_context(
    messages: list[AgentMessage], *, transform_context: TransformContext | None = None,
    convert_to_llm: ConvertToLlm = convert_to_llm, signal: Event | None = None,
) -> list[Message]:
    def checkpoint() -> None:
        if signal is not None and signal.is_set():
            raise CancelledError("请求上下文处理已取消")

    checkpoint()
    projected = _revalidate(_agent_list_adapter, messages)
    checkpoint()
    if transform_context is not None:
        projected = await transform_context(projected, signal)
        checkpoint()
        projected = _revalidate(_agent_list_adapter, projected)
        checkpoint()
    converted = convert_to_llm(projected)
    if isawaitable(converted):
        converted = await converted
    checkpoint()
    normalized = normalize_context(converted)
    checkpoint()
    return normalized
