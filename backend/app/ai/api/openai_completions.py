import json
from collections.abc import AsyncGenerator

import httpx
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion, ChatCompletionMessage

from app.ai import messages as M
from app.ai import types as T
from app.ai.context import get_current_system_prompt, get_current_tools
from app.ai.overflow import build_overflow_message, is_context_overflow_error
from app.ai.quota import raise_if_provider_quota_exceeded

API: str = "openai-completions"
REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")
STOP_REASONS = {"stop": "stop", "tool_calls": "toolUse", "length": "length", "content_filter": "error"}

def image_part(block: M.ImageContent) -> dict:
    return {"type": "image_url", "image_url": {"url": f"data:{block.mime_type};base64,{block.data}"}}

def _encode_assistant(message: M.AssistantMessage, model: T.ModelSpec, ids: dict[str, str]) -> dict | None:
    assistant: dict = {"role": "assistant", "content": None}
    if text := "".join(b.text for b in message.content if isinstance(b, M.TextContent)):
        assistant["content"] = text
    calls = []
    for block in message.content:
        if isinstance(block, M.ThinkingContent):
            T._check_thinking_replay(block, message, model, API)
            sig = block.thinking_signature
            if sig in REASONING_FIELDS and not block.redacted:
                assistant[sig] = assistant.get(sig, "") + block.thinking
            elif sig is not None:
                details = json.loads(sig)
                if not isinstance(details, list) or "reasoning_details" in assistant:
                    raise ValueError("无法回放思考签名")
                assistant["reasoning_details"] = details
            elif block.thinking or block.redacted:
                raise ValueError("思考内容缺少可回放的协议签名")
        elif isinstance(block, M.ToolCall):
            if block.thought_signature is not None or block.namespace is not None:
                raise ValueError("Chat Completions 无法回放工具签名或 namespace")
            calls.append({"id": ids[block.id], "type": "function", "function": {"name": block.name, "arguments": json.dumps(block.arguments, ensure_ascii=False, allow_nan=False)}})
    if calls:
        assistant["tool_calls"] = calls
    return assistant if (text or calls or len(assistant) > 2) else None

def to_openai_request(messages: list[M.Message], model: T.ModelSpec, options: T.StreamOptions) -> dict:
    ids = T._normalize_tool_ids(messages, r"[A-Za-z0-9_-]{1,40}", "call_")
    payload: list[dict] = [{"role": "system", "content": prompt}] if (prompt := get_current_system_prompt(messages)) else []
    images: list[dict] = []
    for msg in messages:
        if isinstance(msg, M.SystemMessage):
            continue
        if not isinstance(msg, M.ToolResultMessage) and images:
            payload.append({"role": "user", "content": images})
            images = []
        if isinstance(msg, M.UserMessage):
            content = msg.content if isinstance(msg.content, str) else [{"type": "text", "text": b.text} if isinstance(b, M.TextContent) else image_part(b) for b in msg.content]
            payload.append({"role": "user", "content": content})
        elif isinstance(msg, M.AssistantMessage):
            if (encoded := _encode_assistant(msg, model, ids)) is not None:
                payload.append(encoded)
        elif isinstance(msg, M.ToolResultMessage):
            payload.append({"role": "tool", "tool_call_id": ids[msg.tool_call_id], "content": "\n".join(b.text for b in msg.content if isinstance(b, M.TextContent))})
            if attached := [image_part(b) for b in msg.content if isinstance(b, M.ImageContent)]:
                images.append({"type": "text", "text": f"工具 {msg.tool_name}（调用 {msg.tool_call_id}）返回的图片："})
                images.extend(attached)
    if images:
        payload.append({"role": "user", "content": images})
    req: dict = {"model": model.id, "messages": payload}
    tools = []
    for tool in get_current_tools(messages):
        fn = tool.model_dump(exclude_unset=True, exclude={"constrained_sampling"})
        if isinstance(tool.constrained_sampling, M.GrammarSampling):
            raise ValueError("当前 Chat Completions 适配未声明 grammar 工具能力")
        if isinstance(tool.constrained_sampling, M.JsonSchemaSampling):
            fn["strict"] = True
        tools.append({"type": "function", "function": fn})
    if tools:
        req["tools"] = tools
    req.update({k: v for k in ("max_tokens", "temperature", "reasoning_effort") if (v := options.get(k)) is not None})
    return req

def from_openai_usage(raw: dict) -> M.Usage:
    prompt, output, total = raw["prompt_tokens"], raw["completion_tokens"], raw["total_tokens"]
    details = raw["prompt_tokens_details"]
    cached, written = details["cached_tokens"], details.get("cache_write_tokens", 0)
    if any(type(v) is not int or v < 0 for v in (prompt, output, total, cached, written)):
        raise ValueError("响应 token 计数必须为非负整数")
    if cached + written > prompt or total != prompt + output:
        raise ValueError("响应 token 计数不一致")
    usage: dict = {"input": prompt - cached - written, "output": output, "cache_read": cached, "cache_write": written, "total_tokens": total}
    comp = raw.get("completion_tokens_details")
    if isinstance(comp, dict) and "reasoning_tokens" in comp:
        if type(r := comp["reasoning_tokens"]) is not int or not 0 <= r <= output:
            raise ValueError("reasoning 计数必须包含于 output")
        usage["reasoning"] = r
    if "cache_write_1h_tokens" in details:
        if type(one_h := details["cache_write_1h_tokens"]) is not int or not 0 <= one_h <= written:
            raise ValueError("cache_write_1h 计数必须包含于 cache_write")
        usage["cache_write_1h"] = one_h
    if "cost" in raw:
        usage["cost"] = raw["cost"]
    return M.Usage.model_validate(usage)

def _assistant_message(*, model: T.ModelSpec, content: list, usage: M.Usage | None, finish_reason: str | None, response_id: str | None, response_model: str | None, timestamp: int, aborted: bool = False) -> M.AssistantMessage:
    if (reason := "aborted" if aborted else STOP_REASONS.get(finish_reason)) is None:
        raise ValueError(f"未处理的 Chat Completions finish_reason: {finish_reason}")
    vals: dict = {
        "role": "assistant", "content": [b for b in content if not isinstance(b, M.ToolCall)] if reason in {"length", "aborted"} else content,
        "api": API, "provider": model.provider, "model": model.id, "usage": usage, "stop_reason": reason, "timestamp": timestamp,
        **{k: v for k, v in (("response_id", response_id), ("response_model", response_model), ("raw_stop_reason", finish_reason)) if v is not None},
        **({"error_message": "Provider finish_reason: content_filter"} if reason == "error" else {}),
    }
    return M.AssistantMessage.model_validate(vals)

def _content_blocks(message: ChatCompletionMessage, finish_reason: str) -> list:
    content, fields = [], message.model_dump(exclude_none=True)
    for field in REASONING_FIELDS:
        if field in fields and fields[field] != "":
            content.append(M.ThinkingContent(type="thinking", thinking=fields[field], thinking_signature=field))
            break
    if "reasoning_details" in fields:
        if not isinstance(fields["reasoning_details"], list):
            raise ValueError("reasoning_details 必须为完整 JSON 数组")
        content.append(M.ThinkingContent(type="thinking", thinking="", thinking_signature=json.dumps(fields["reasoning_details"], ensure_ascii=False, allow_nan=False), redacted=True))
    content.extend(M.TextContent(type="text", text=t) for t in (message.content, message.refusal) if t is not None)
    if message.function_call is not None:
        raise ValueError("旧式 function_call 缺少工具调用 ID")
    if message.tool_calls is not None and finish_reason != "length":
        for call in message.tool_calls:
            if call.type != "function":
                raise ValueError("当前仅接受 function 工具调用")
            content.append(M.ToolCall(type="toolCall", id=call.id, name=call.function.name, arguments=json.loads(call.function.arguments)))
    return content

def from_openai_response(response: ChatCompletion, model: T.ModelSpec) -> M.AssistantMessage:
    if len(response.choices) != 1:
        raise ValueError("需要且仅接受一个完整助手响应")
    if response.usage is None:
        raise ValueError("响应缺少真实 usage")
    choice = response.choices[0]
    if choice.message.role != "assistant":
        raise ValueError("Chat Completions 响应角色必须为 assistant")
    return _assistant_message(model=model, content=_content_blocks(choice.message, choice.finish_reason), usage=from_openai_usage(response.usage.model_dump(exclude_unset=True)), finish_reason=choice.finish_reason, response_id=response.id, response_model=response.model, timestamp=response.created * 1000)

def _expect_block(blocks: list, index: int, cls: type, label: str):
    if not isinstance(block := blocks[index], cls):
        raise ValueError(f"{label}事件缺少对应{label}块")
    return block

async def stream(model: T.ModelSpec, context: T.LlmContext, options: T.StreamOptions) -> AsyncGenerator[T.AssistantStreamEvent, None]:
    signal = options.get("signal")
    T.check_cancelled(signal)
    request = to_openai_request(context["messages"], model, options)
    if (observation := options.get("observation")) is not None:
        observation.observe(request, model)
    output = T._new_pending_assistant(API, model)
    blocks, tool_index, tool_arguments, open_blocks = output.content, {}, {}, {}
    text_index = thinking_index = thinking_field = reasoning_details = None
    usage = response_id = response_model = created = finish_reason = None
    headers = {**(model.headers or {}), **(options.get("headers") or {})}
    http_timeout = T._build_http_timeout(options)
    async with httpx.AsyncClient(timeout=http_timeout) as http_client:
        async with AsyncOpenAI(api_key=options["api_key"], base_url=model.base_url, max_retries=0, timeout=http_timeout, default_headers=headers or None, http_client=http_client) as client:
            T.check_cancelled(signal)
            try:
                raw = await client.chat.completions.create(**request, stream=True, stream_options={"include_usage": True})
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
                async for chunk in raw:
                    if signal is not None and signal.is_set():
                        break
                    response_id, response_model = response_id or chunk.id or None, response_model or chunk.model or None
                    created = chunk.created * 1000 if (created is None and chunk.created is not None) else created
                    if chunk.usage is not None:
                        usage = from_openai_usage(chunk.usage.model_dump(exclude_unset=True))
                    for choice in chunk.choices:
                        if choice.delta.role is not None and choice.delta.role != "assistant":
                            raise ValueError(f"模型流角色不一致：{choice.delta.role}")
                        if choice.finish_reason is not None:
                            if choice.finish_reason not in STOP_REASONS:
                                raise ValueError(f"未处理的 Chat Completions finish_reason: {choice.finish_reason}")
                            finish_reason = choice.finish_reason
                        delta, fields = choice.delta, choice.delta.model_dump(exclude_none=True)
                        match = next(((f, fields[f]) for f in REASONING_FIELDS if isinstance(fields.get(f), str) and fields[f]), None)
                        if match is not None:
                            if thinking_index is None:
                                thinking_index = len(blocks)
                                blocks.append(M.ThinkingContent(type="thinking", thinking=""))
                                open_blocks[thinking_index] = "thinking"
                                yield T.ThinkingStartEvent(type="thinking_start", content_index=thinking_index, partial=output)
                            thinking_field = thinking_field or match[0]
                            _expect_block(blocks, thinking_index, M.ThinkingContent, "思考").thinking += match[1]
                            yield T.ThinkingDeltaEvent(type="thinking_delta", content_index=thinking_index, delta=match[1], partial=output)
                        if "reasoning_details" in fields:
                            if not isinstance(fields["reasoning_details"], list):
                                raise ValueError("reasoning_details 必须为完整 JSON 数组")
                            reasoning_details = fields["reasoning_details"]
                        piece = delta.content if delta.content is not None else delta.refusal
                        if piece is not None:
                            if text_index is None:
                                text_index = len(blocks)
                                blocks.append(M.TextContent(type="text", text=""))
                                open_blocks[text_index] = "text"
                                yield T.TextStartEvent(type="text_start", content_index=text_index, partial=output)
                            _expect_block(blocks, text_index, M.TextContent, "文本").text += piece
                            yield T.TextDeltaEvent(type="text_delta", content_index=text_index, delta=piece, partial=output)
                        if delta.function_call is not None:
                            raise ValueError("旧式 function_call 缺少工具调用 ID")
                        for td in delta.tool_calls or []:
                            index = tool_index.get(td.index)
                            if index is None:
                                if td.id is None or td.function is None or td.function.name is None:
                                    raise ValueError("工具调用增量缺少 id 或 name")
                                index = len(blocks)
                                blocks.append(M.ToolCall(type="toolCall", id=td.id, name=td.function.name, arguments={}))
                                tool_index[td.index], tool_arguments[index], open_blocks[index] = index, "", "toolcall"
                                yield T.ToolCallStartEvent(type="toolcall_start", content_index=index, partial=output)
                            if fragment := (td.function.arguments if td.function is not None else None):
                                tool_arguments[index] += fragment
                                yield T.ToolCallDeltaEvent(type="toolcall_delta", content_index=index, delta=fragment, partial=output)
    aborted = signal is not None and signal.is_set()
    if thinking_index is not None:
        if thinking_field is None and not aborted:
            raise ValueError("思考内容缺少可回放的协议签名")
        if thinking_field is not None:
            _expect_block(blocks, thinking_index, M.ThinkingContent, "思考").thinking_signature = thinking_field
    if not aborted:
        for index, kind in open_blocks.items():
            if signal is not None and signal.is_set():
                break
            if kind == "text":
                yield T.TextEndEvent(type="text_end", content_index=index, content=_expect_block(blocks, index, M.TextContent, "文本").text, partial=output)
            elif kind == "thinking":
                yield T.ThinkingEndEvent(type="thinking_end", content_index=index, content=_expect_block(blocks, index, M.ThinkingContent, "思考").thinking, partial=output)
            elif finish_reason != "length":
                block = _expect_block(blocks, index, M.ToolCall, "工具")
                if not (raw_args := tool_arguments[index]):
                    raise ValueError("工具调用参数不完整")
                block.arguments = M.ToolCall.model_validate({"type": "toolCall", "id": block.id, "name": block.name, "arguments": json.loads(raw_args)}).arguments
                yield T.ToolCallEndEvent(type="toolcall_end", content_index=index, tool_call=block, partial=output)
    if reasoning_details is not None:
        detail_index = len(blocks)
        blocks.append(M.ThinkingContent(type="thinking", thinking="", thinking_signature=json.dumps(reasoning_details, ensure_ascii=False, allow_nan=False), redacted=True))
        if signal is None or not signal.is_set():
            yield T.ThinkingStartEvent(type="thinking_start", content_index=detail_index, partial=output)
            yield T.ThinkingEndEvent(type="thinking_end", content_index=detail_index, content="", partial=output)
    aborted = signal is not None and signal.is_set()
    if usage is None and not aborted:
        raise ValueError("响应缺少真实 usage")
    final_message = _assistant_message(model=model, content=blocks, usage=usage, finish_reason=finish_reason, response_id=response_id, response_model=response_model, timestamp=created if created is not None else output.timestamp, aborted=aborted)
    if observation is not None:
        observation.finish(final_message.usage, final_message.stop_reason)
    yield T.DoneEvent(type="done", reason=final_message.stop_reason, message=final_message)
