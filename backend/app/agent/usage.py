from collections.abc import Sequence

from app.agent.message_context import convert_to_llm
from app.ai.messages import AssistantMessage, Message, ToolResultMessage, Usage


def summarize_usage(messages: list[Message], *, compaction_usage: Sequence[Usage] = ()) -> Usage:
    records: list[Usage] = list(compaction_usage)
    tool_ids: set[str] = set()
    for message in convert_to_llm(messages):
        if isinstance(message, AssistantMessage):
            if message.stop_reason == "pending" or message.usage is None:
                raise ValueError("用量汇总仅接受完整助手消息")
            records.append(message.usage)
        elif isinstance(message, ToolResultMessage):
            if message.tool_call_id in tool_ids:
                raise ValueError(f"重复工具结果: {message.tool_call_id}")
            tool_ids.add(message.tool_call_id)
            if message.usage is not None:
                records.append(message.usage)
    totals: dict = {f: sum(getattr(u, f) for u in records) for f in ("input", "output", "cache_read", "cache_write", "total_tokens")}
    for field in ("reasoning", "cache_write_1h"):
        if reported := [getattr(u, field) for u in records if field in u.model_fields_set]:
            totals[field] = sum(reported)
    if records and all(u.cost is not None for u in records):
        totals["cost"] = {f: sum(getattr(u.cost, f) for u in records) for f in ("input", "output", "cache_read", "cache_write", "total")}
    return Usage.model_validate(totals)
