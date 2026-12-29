from contextlib import aclosing
from time import monotonic

from app.ai.messages import SystemMessage, Tool, ToolCall, UserMessage
from app.ai.model_capabilities import resolve_model_spec
from app.ai.stream import stream
from app.ai.types import (
    ContextWindowPreset,
    MaxTokensPreset,
    ReasoningEffort,
    StreamOptions,
)
from app.model_config import ModelConfig

DIAGNOSTIC_TOOL_NAME = "diagnostic_echo"
DIAGNOSTIC_TOKEN = "fit-agent-diagnostic"
_TOOL = Tool(
    name=DIAGNOSTIC_TOOL_NAME,
    description="回显诊断令牌，用于确认模型的原生工具调用能力。",
    parameters={
        "type": "object",
        "properties": {"token": {"type": "string", "description": "诊断令牌"}},
        "required": ["token"],
        "additionalProperties": False,
    },
)
_INSTRUCTIONS = (
    f"这是模型配置诊断请求。你必须调用工具 {DIAGNOSTIC_TOOL_NAME}，"
    f"其 token 参数必须精确等于 {DIAGNOSTIC_TOKEN}。除该工具调用外不要输出其它内容。"
)
_FAILURE_MESSAGES = {
    "AuthenticationError": "模型服务鉴权失败。",
    "PermissionDeniedError": "模型服务拒绝访问。",
    "NotFoundError": "模型或端点不存在。",
    "RateLimitError": "模型服务限流。",
    "APIConnectionError": "无法连接模型服务。",
    "APITimeoutError": "模型服务响应超时。",
}


def _elapsed_ms(started: float) -> int:
    return max(0, int((monotonic() - started) * 1000))


async def run_diagnostic(
    *,
    api: str,
    base_url: str,
    model: str,
    provider: str,
    api_key: str,
    thinking: ReasoningEffort = "high",
    max_tokens: MaxTokensPreset | None = None,
    context_window: ContextWindowPreset | None = None,
) -> dict:
    spec = resolve_model_spec(ModelConfig(
        api=api,
        base_url=base_url,
        model=model,
        provider=provider,
        api_key=api_key,
        thinking=thinking,
        max_tokens=max_tokens,
        context_window=context_window,
    ))
    # Ensure Anthropic high-tier budget (16384) fits with max_tokens > budget + 1024 without exceeding spec.max_tokens.
    options: StreamOptions = {"api_key": api_key, "max_tokens": min(17408, spec.max_tokens), "reasoning_effort": thinking}
    context = {"messages": [
        SystemMessage(role="system", content=_INSTRUCTIONS, tools_added=[_TOOL], timestamp=0),
        UserMessage(role="user", content="执行诊断。", timestamp=0),
    ]}
    started = monotonic()
    try:
        response = stream(spec, context, options)
        saw_toolcall = False
        async with aclosing(response):
            async for event in response:
                if event["type"] == "toolcall_end":
                    saw_toolcall = True
        message = await response.result()
    except Exception as error:
        name = type(error).__name__
        return {"ok": False, "latency_ms": _elapsed_ms(started), "message": _FAILURE_MESSAGES.get(name, f"诊断未通过（{name}）。")}
    latency = _elapsed_ms(started)
    calls = [b for b in message.content if isinstance(b, ToolCall)]
    checks = (
        (message.stop_reason != "toolUse", "模型未以工具调用结束响应。"),
        (not saw_toolcall, "流式响应缺少工具调用事件。"),
        (len(calls) != 1, "诊断工具调用数量不符合预期。"),
        (bool(calls) and calls[0].name != DIAGNOSTIC_TOOL_NAME, "诊断工具名称不符合预期。"),
        (bool(calls) and calls[0].arguments != {"token": DIAGNOSTIC_TOKEN}, "诊断工具参数不符合预期。"),
    )
    for failed, msg in checks:
        if failed:
            return {"ok": False, "latency_ms": latency, "message": msg}
    return {"ok": True, "latency_ms": latency, "message": "诊断通过：流式响应与原生工具调用正常。"}
