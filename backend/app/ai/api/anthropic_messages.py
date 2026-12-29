import json
from collections.abc import AsyncGenerator

from anthropic import AsyncAnthropic

from app.ai import messages as M
from app.ai import types as T
from app.ai.context import get_current_system_prompt, get_current_tools
from app.ai.overflow import build_overflow_message, is_context_overflow_error
from app.ai.quota import raise_if_provider_quota_exceeded

API: str = "anthropic-messages"
_STOP_REASONS: dict[str, M.StopReason] = {
    "end_turn": "stop", "max_tokens": "length", "tool_use": "toolUse",
    "pause_turn": "stop", "stop_sequence": "stop", "model_context_window_exceeded": "length",
}
_THINKING_BUDGETS: dict[str, int] = {"low": 2048, "medium": 8192, "high": 16384}

def normalize_tool_call_id(identifier: str) -> str:
    msg = M.AssistantMessage(role="assistant", content=[M.ToolCall(type="toolCall", id=identifier, name="_", arguments={})], api=API, provider="_", model="_", usage=None, stop_reason="pending", timestamp=0)
    return T._normalize_tool_ids([msg], r"[A-Za-z0-9_-]{1,64}", "toolu_")[identifier]

def _user_blocks(content: list) -> list[dict]:
    out: list[dict] = []
    for b in content:
        if isinstance(b, M.TextContent) and b.text.strip():
            out.append({"type": "text", "text": b.text})
        elif isinstance(b, M.ImageContent):
            out.append({"type": "image", "source": {"type": "base64", "media_type": b.mime_type, "data": b.data}})
    return out

def _assistant_blocks(message: M.AssistantMessage, model: T.ModelSpec, ids: dict[str, str]) -> list[dict]:
    out: list[dict] = []
    for b in message.content:
        if isinstance(b, M.TextContent) and b.text.strip():
            out.append({"type": "text", "text": b.text})
        elif isinstance(b, M.ThinkingContent):
            T._check_thinking_replay(b, message, model, API)
            if not b.thinking_signature:
                raise ValueError("无法回放思考签名" if b.redacted else "思考内容缺少可回放的协议签名")
            out.append({"type": "redacted_thinking", "data": b.thinking_signature} if b.redacted else {"type": "thinking", "thinking": b.thinking, "signature": b.thinking_signature})
        elif isinstance(b, M.ToolCall):
            if b.thought_signature is not None or b.namespace is not None:
                raise ValueError("Anthropic Messages 无法回放工具签名或 namespace")
            out.append({"type": "tool_use", "id": ids[b.id], "name": b.name, "input": b.arguments})
    return out

def _tool_declaration(tool: M.Tool) -> dict:
    if isinstance(tool.constrained_sampling, M.GrammarSampling):
        raise ValueError("Anthropic Messages 适配未声明 grammar 工具能力")
    decl = {"name": tool.name, "description": tool.description, "input_schema": tool.parameters}
    if isinstance(tool.constrained_sampling, M.JsonSchemaSampling):
        decl["strict"] = True
    return decl

def to_anthropic_request(messages: list[M.Message], model: T.ModelSpec, options: T.StreamOptions) -> dict:
    max_tokens = options.get("max_tokens")
    if max_tokens is None or max_tokens <= 0:
        raise ValueError("Anthropic 请求必须提供正整数 max_tokens")
    ids = T._normalize_tool_ids(messages, r"[A-Za-z0-9_-]{1,64}", "toolu_")
    converted: list[dict] = []
    for msg in messages:
        if isinstance(msg, M.SystemMessage):
            continue
        if isinstance(msg, M.UserMessage):
            if isinstance(msg.content, str):
                if msg.content.strip():
                    converted.append({"role": "user", "content": msg.content})
            elif blocks := _user_blocks(msg.content):
                converted.append({"role": "user", "content": blocks})
        elif isinstance(msg, M.AssistantMessage):
            if blocks := _assistant_blocks(msg, model, ids):
                converted.append({"role": "assistant", "content": blocks})
        elif isinstance(msg, M.ToolResultMessage):
            content: str | list[dict] = _user_blocks(msg.content) if any(isinstance(b, M.ImageContent) for b in msg.content) else "\n".join(b.text for b in msg.content if isinstance(b, M.TextContent))
            converted.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": ids[msg.tool_call_id], "content": content, "is_error": msg.is_error}]})
    req: dict = {"model": model.id, "max_tokens": max_tokens, "messages": converted}
    if prompt := get_current_system_prompt(messages):
        req["system"] = prompt
    if tools := get_current_tools(messages):
        req["tools"] = [_tool_declaration(t) for t in tools]
    if (effort := options.get("reasoning_effort")) is not None and max_tokens > 1024:
        budget = min(_THINKING_BUDGETS[effort], max_tokens - 1024)
        req["thinking"] = {"type": "enabled", "budget_tokens": budget}
    elif (temp := options.get("temperature")) is not None:
        req["temperature"] = temp
    return req

def map_stop_reason(reason: str, stop_details) -> tuple[M.StopReason, str | None]:
    if reason in _STOP_REASONS:
        return (_STOP_REASONS[reason], None)
    if reason == "refusal":
        return ("error", (stop_details.explanation if stop_details is not None else None) or "The model refused to complete the request")
    if reason == "sensitive":
        return ("error", "Provider stopped with: sensitive")
    raise ValueError(f"未处理的 Anthropic stop_reason: {reason}")

def from_anthropic_usage(start, delta) -> M.Usage:
    inp = delta.input_tokens if delta.input_tokens is not None else start.input_tokens
    cache_read = delta.cache_read_input_tokens if delta.cache_read_input_tokens is not None else (start.cache_read_input_tokens or 0)
    cache_write = delta.cache_creation_input_tokens if delta.cache_creation_input_tokens is not None else (start.cache_creation_input_tokens or 0)
    out = delta.output_tokens
    if any(type(v) is not int or v < 0 for v in (inp, cache_read, cache_write, out)):
        raise ValueError("响应 token 计数必须为非负整数")
    usage = {"input": inp, "output": out, "cache_read": cache_read, "cache_write": cache_write, "total_tokens": inp + cache_read + cache_write + out}
    if start.cache_creation is not None:
        one_h = start.cache_creation.ephemeral_1h_input_tokens
        if type(one_h) is not int or not 0 <= one_h <= cache_write:
            raise ValueError("cache_write_1h 计数必须包含于 cache_write")
        usage["cache_write_1h"] = one_h
    if delta.output_tokens_details is not None:
        reasoning = delta.output_tokens_details.thinking_tokens
        if type(reasoning) is not int or not 0 <= reasoning <= out:
            raise ValueError("reasoning 计数必须包含于 output")
        usage["reasoning"] = reasoning
    return M.Usage.model_validate(usage)

async def stream(model: T.ModelSpec, context: T.LlmContext, options: T.StreamOptions) -> AsyncGenerator[T.AssistantStreamEvent, None]:
    signal = options.get("signal")
    T.check_cancelled(signal)
    request = to_anthropic_request(context["messages"], model, options)
    if (observation := options.get("observation")) is not None:
        observation.observe(request, model)
    output = T._new_pending_assistant(API, model)
    blocks, block_index, partial_json, opened, stopped_tools = output.content, {}, {}, set(), set()
    start_usage = delta_usage = None
    headers = {**(model.headers or {}), **(options.get("headers") or {})}
    async with AsyncAnthropic(api_key=options["api_key"], base_url=model.base_url, max_retries=0, timeout=T._build_http_timeout(options), default_headers=headers or None) as client:
        T.check_cancelled(signal)
        try:
            raw = await client.messages.create(**request, stream=True)
        except Exception as error:
            raise_if_provider_quota_exceeded(error)
            if not is_context_overflow_error(error):
                raise
            yield T.StartEvent(type="start", partial=output)
            yield T.DoneEvent(type="done", reason="error", message=build_overflow_message(output, error))
            if observation is not None:
                observation.finish(None, "error")
            return
        async with raw:
            yield T.StartEvent(type="start", partial=output)
            async for event in raw:
                if signal is not None and signal.is_set():
                    break
                etype = event.type
                if etype == "message_start":
                    output.response_id = event.message.id
                    if event.message.model != model.id:
                        output.response_model = event.message.model
                    start_usage = event.message.usage
                elif etype == "content_block_start":
                    if event.index in block_index:
                        raise ValueError("Anthropic 内容块索引重复")
                    block, index = event.content_block, len(blocks)
                    block_index[event.index] = index
                    opened.add(index)
                    if block.type == "text":
                        blocks.append(M.TextContent(type="text", text=block.text or ""))
                        yield T.TextStartEvent(type="text_start", content_index=index, partial=output)
                    elif block.type in {"thinking", "redacted_thinking"}:
                        blocks.append(M.ThinkingContent(type="thinking", thinking="", thinking_signature=block.data, redacted=True) if block.type == "redacted_thinking" else M.ThinkingContent(type="thinking", thinking=block.thinking or "", thinking_signature=block.signature or ""))
                        yield T.ThinkingStartEvent(type="thinking_start", content_index=index, partial=output)
                    elif block.type == "tool_use":
                        blocks.append(M.ToolCall.model_validate({"type": "toolCall", "id": block.id, "name": block.name, "arguments": block.input}))
                        partial_json[index] = ""
                        yield T.ToolCallStartEvent(type="toolcall_start", content_index=index, partial=output)
                    else:
                        raise ValueError(f"不支持的 Anthropic 内容块: {block.type}")
                elif etype == "content_block_delta":
                    index = block_index[event.index]
                    if index not in opened:
                        raise ValueError("Anthropic 增量属于已结束的内容块")
                    block, delta = blocks[index], event.delta
                    if delta.type == "text_delta":
                        if not isinstance(block, M.TextContent):
                            raise ValueError("Anthropic 文本增量缺少文本块")
                        block.text += delta.text
                        yield T.TextDeltaEvent(type="text_delta", content_index=index, delta=delta.text, partial=output)
                    elif delta.type == "thinking_delta":
                        if not isinstance(block, M.ThinkingContent):
                            raise ValueError("Anthropic 思考增量缺少思考块")
                        block.thinking += delta.thinking
                        yield T.ThinkingDeltaEvent(type="thinking_delta", content_index=index, delta=delta.thinking, partial=output)
                    elif delta.type == "signature_delta":
                        if not isinstance(block, M.ThinkingContent):
                            raise ValueError("Anthropic 签名增量缺少思考块")
                        block.thinking_signature = (block.thinking_signature or "") + delta.signature
                    elif delta.type == "input_json_delta":
                        if not isinstance(block, M.ToolCall):
                            raise ValueError("Anthropic 工具增量缺少工具块")
                        partial_json[index] += delta.partial_json
                        yield T.ToolCallDeltaEvent(type="toolcall_delta", content_index=index, delta=delta.partial_json, partial=output)
                    else:
                        raise ValueError(f"不支持的 Anthropic 增量: {delta.type}")
                elif etype == "content_block_stop":
                    index = block_index[event.index]
                    opened.remove(index)
                    block = blocks[index]
                    if isinstance(block, M.TextContent):
                        yield T.TextEndEvent(type="text_end", content_index=index, content=block.text, partial=output)
                    elif isinstance(block, M.ThinkingContent):
                        yield T.ThinkingEndEvent(type="thinking_end", content_index=index, content=block.thinking, partial=output)
                    elif isinstance(block, M.ToolCall):
                        stopped_tools.add(index)
                elif etype == "message_delta":
                    delta_usage = event.usage
                    if event.delta.stop_reason is not None:
                        output.raw_stop_reason = event.delta.stop_reason
                        output.stop_reason, msg = map_stop_reason(event.delta.stop_reason, event.delta.stop_details)
                        if msg is not None:
                            output.error_message = msg
                elif etype != "message_stop":
                    raise ValueError(f"不支持的 Anthropic 事件: {etype}")
    aborted = signal is not None and signal.is_set()
    if not aborted:
        if output.stop_reason == "pending":
            raise RuntimeError("Anthropic 流未返回结束原因")
        for index in opened:
            if output.stop_reason != "length":
                raise ValueError("Anthropic 终止前存在未结束的内容块")
            block = blocks[index]
            if isinstance(block, M.TextContent):
                yield T.TextEndEvent(type="text_end", content_index=index, content=block.text, partial=output)
            elif isinstance(block, M.ThinkingContent):
                yield T.ThinkingEndEvent(type="thinking_end", content_index=index, content=block.thinking, partial=output)
        if output.stop_reason != "length":
            for index in sorted(stopped_tools):
                if signal is not None and signal.is_set():
                    break
                block = blocks[index]
                if partial_json[index]:
                    block.arguments = json.loads(partial_json[index])
                block = M.ToolCall.model_validate(block.model_dump(exclude_unset=True))
                blocks[index] = block
                yield T.ToolCallEndEvent(type="toolcall_end", content_index=index, tool_call=block, partial=output)
    aborted = signal is not None and signal.is_set()
    if start_usage is not None and delta_usage is not None:
        output.usage = from_anthropic_usage(start_usage, delta_usage)
    elif not aborted:
        raise RuntimeError("Anthropic 流缺少真实 usage")
    if aborted:
        output.stop_reason = "aborted"
    if output.stop_reason in {"length", "aborted"}:
        output.content = [b for b in blocks if not isinstance(b, M.ToolCall)]
    if output.stop_reason == "length":
        output.content = [b for b in output.content if not isinstance(b, M.ThinkingContent) or b.thinking_signature]
    final_message = M.AssistantMessage.model_validate(output.model_dump(exclude_unset=True))
    if observation is not None:
        observation.finish(final_message.usage, final_message.stop_reason)
    yield T.DoneEvent(type="done", reason=final_message.stop_reason, message=final_message)
