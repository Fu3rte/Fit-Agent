from pydantic import TypeAdapter

from app.ai.messages import (
    AssistantMessage,
    Message,
    SystemMessage,
    Tool,
    ToolCall,
    ToolResultMessage,
)

_message_list_adapter = TypeAdapter(list[Message])

def _project_messages(messages: list[Message]) -> list[Message]:
    validated = _message_list_adapter.validate_python(messages, strict=True)
    return _message_list_adapter.validate_python([m.model_dump(exclude_unset=True) for m in validated], strict=True)

def validate_tool_pairs(messages: list[Message]) -> None:
    seen: set[str] = set()
    pending: dict[str, str] = {}
    for message in messages:
        if pending and message.role in {"user", "assistant"}:
            raise ValueError("工具结果未完整配对，无法开始下一轮消息")
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolCall):
                    if block.id in seen:
                        raise ValueError(f"重复工具调用 ID: {block.id}")
                    seen.add(block.id)
                    pending[block.id] = block.name
        elif isinstance(message, ToolResultMessage):
            if message.tool_call_id not in pending:
                raise ValueError(f"工具结果缺少待配对调用: {message.tool_call_id}")
            if pending[message.tool_call_id] != message.tool_name:
                raise ValueError(f"工具结果名称不匹配: {message.tool_call_id}")
            del pending[message.tool_call_id]
    if pending:
        raise ValueError(f"工具调用缺少结果: {', '.join(pending)}")

def normalize_context(messages: list[Message]) -> list[Message]:
    projected = _project_messages(messages)
    validate_tool_pairs(projected)
    return projected

def get_current_system_message(messages: list[Message]) -> SystemMessage | None:
    content, sections, tools, timestamp = [], {}, {}, None
    for message in _project_messages(messages):
        if not isinstance(message, SystemMessage):
            continue
        if timestamp is None:
            timestamp = message.timestamp
        if text := message.content if isinstance(message.content, str) else "\n".join(b.text for b in message.content):
            content.append(text)
        for name, value in (message.sections or {}).items():
            sections.pop(name, None) if value is None else sections.__setitem__(name, value)
        for tool in message.tools_removed or ():
            tools.pop(tool.name, None)
        for tool in message.tools_added or ():
            tools[tool.name] = tool
    if timestamp is None:
        return None
    state: dict = {"role": "system", "content": "\n\n".join(content), "timestamp": timestamp}
    if sections:
        state["sections"] = sections
    if tools:
        state["tools_added"] = list(tools.values())
    return SystemMessage.model_validate(state)

def get_current_system_prompt(messages: list[Message]) -> str:
    if (system := get_current_system_message(messages)) is None:
        return ""
    return "\n\n".join(p for p in (system.content, *(system.sections or {}).values()) if p)

def get_current_tools(messages: list[Message]) -> list[Tool]:
    system = get_current_system_message(messages)
    return [] if system is None or system.tools_added is None else system.tools_added
