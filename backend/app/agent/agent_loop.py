import json
from asyncio import CancelledError as TaskCancelledError
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import CancelledError
from contextlib import aclosing
from pathlib import PurePosixPath
from sys import exception
from threading import Event
from time import perf_counter
from typing import Literal, NotRequired, TypedDict
from uuid import uuid4

from app.agent.cache_observation import NORMAL_CALL
from app.agent.compaction import (
    ContextBudgetExceeded,
    compaction_scope,
    estimate_context_breakdown,
    should_compact,
)
from app.agent.config import AgentLoopConfig, CompactionHooks
from app.agent.message_context import prepare_message_context
from app.agent.telemetry import TraceSpan
from app.agent.tool import AgentTool, FinalizedToolCall, run_tool_batch
from app.ai import messages as M
from app.ai import types as T
from app.ai.context import get_current_tools
from app.ai.model_capabilities import resolve_model_spec
from app.ai.overflow import ContextOverflowError
from app.ai.stream import AssistantResponse, stream

DEFAULT_MAX_OUTPUT_TOKENS, MAX_COMPACTIONS_PER_CALL = 16384, 4

class LoopEvent(TypedDict):
    type: Literal["trace_start", "trace_end", "turn_start", "turn_end", "message_start", "message_update", "message_end", "tool_start", "tool_execution_end", "tool_result", "compaction_start", "compaction_end", "custom_message"]
    trace_id: NotRequired[str]
    turn_id: NotRequired[str]
    status: NotRequired[Literal["completed", "failed", "cancelled"]]
    compaction_id: NotRequired[str]
    reason: NotRequired[Literal["threshold", "overflow"]]
    entry_id: NotRequired[str]
    parent_id: NotRequired[str]
    run_id: NotRequired[str]
    created_at: NotRequired[int]
    message_id: NotRequired[str]
    message: NotRequired[M.AssistantMessage]
    assistant_event: NotRequired[T.AssistantStreamEvent]
    tool_call_id: NotRequired[str]
    name: NotRequired[str]
    arguments: NotRequired[M.JsonObject]
    content: NotRequired[str]
    is_error: NotRequired[bool]
    duration_ms: NotRequired[float | None]
    postprocess_ms: NotRequired[float | None]
    tool_prepare_started_at: NotRequired[float | None]
    tool_first_result_at: NotRequired[float | None]
    tool_finalized_at: NotRequired[float | None]

AgentContext = TypedDict("AgentContext", {"messages": list[M.Message], "tools": dict[str, AgentTool]})
AgentEventSink = Callable[[LoopEvent], Awaitable[None]]
StreamFn = Callable[[T.ModelSpec, T.LlmContext, T.StreamOptions], AssistantResponse]

class ModelOutputLimitExceeded(Exception):
    pass

def _status(completed: bool) -> Literal["completed", "failed", "cancelled"]:
    return "cancelled" if isinstance(exception(), (CancelledError, TaskCancelledError)) else ("completed" if completed else "failed")

def extract_skill_name(tool_name: str, arguments: Mapping[str, object]) -> str | None:
    """Return skill name when a read call targets skills/<skill_name>/SKILL.md."""
    if tool_name != "read":
        return None
    raw = arguments.get("path")
    if not isinstance(raw, str) or "\x00" in raw or ":" in raw:
        return None
    normalized = raw.strip().replace("\\", "/")
    if not normalized or normalized.startswith("/"):
        return None
    parts = PurePosixPath(normalized).parts
    if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md" and parts[1] not in {"", ".", ".."}:
        return parts[1]
    return None

async def stream_assistant_response(context: AgentContext, config: AgentLoopConfig, signal: Event | None, node_id: str, emit: AgentEventSink, stream_fn: StreamFn, parent: TraceSpan, *, recovery: bool = False) -> M.AssistantMessage:
    messages = await prepare_message_context(context["messages"], transform_context=config.transform_context, convert_to_llm=config.convert_to_llm, signal=signal)
    for decl in get_current_tools(messages):
        if (tool := context["tools"].get(decl.name)) is None:
            continue
        reg = tool.definition()
        # Only validate schema; prose edits keep persisted sessions runnable.
        if decl.parameters != reg.parameters:
            raise ValueError(f"工具声明与执行注册表不一致: {decl.name}")
    T.check_cancelled(signal)
    spec = config.model_spec or resolve_model_spec(config.model)
    if config.request_budget is None:
        raise RuntimeError("正式运行必须装配共享模型请求预算")
    config.request_budget.ensure_available(recovery=recovery)
    max_tokens = min(DEFAULT_MAX_OUTPUT_TOKENS, spec.max_tokens)
    reserve_tokens = config.compaction.reserve_tokens if config.compaction is not None else 0
    breakdown = estimate_context_breakdown(messages, context_window=spec.context_window, reserve_tokens=reserve_tokens, keep_recent_tokens=0, model=spec.id)
    start_attrs: dict[str, object] = {
        "provider": spec.provider,
        "model": spec.id,
        "call_kind": NORMAL_CALL,
        "message_id": node_id,
        "max_tokens": max_tokens,
        "context_window": spec.context_window,
        "context_tokens_estimated": breakdown.used_tokens,
        "instructions_and_tools_tokens": breakdown.instructions_and_tools_tokens,
        "conversation_tokens": breakdown.conversation_tokens,
        **({"reserve_tokens": config.compaction.reserve_tokens} if config.compaction is not None else {}),
    }
    async def model_op(model_span: TraceSpan) -> M.AssistantMessage:
        options: T.StreamOptions = {"api_key": config.model.api_key, "signal": signal, "deadline": config.deadline, "budget": config.request_budget, "recovery": recovery, "run_control": config.run_control, "max_tokens": max_tokens}
        if (temp := options.get("temperature")) is not None:
            model_span.set_attributes({"temperature": temp})
        if config.observation is not None:
            options["observation_factory"] = lambda: config.observation.start_call(NORMAL_CALL, message_id=node_id, span=model_span)
        response, index = stream_fn(spec, {"messages": messages}, options), None
        async with aclosing(response):
            async for event in response:
                if event["type"] == "start":
                    if index is not None:
                        raise ValueError("重复的助手消息开始事件")
                    partial = event["partial"]
                    index = len(context["messages"])
                    context["messages"].append(partial)
                    await emit({"type": "message_start", "message_id": node_id, "message": partial.model_copy(deep=True)})
                elif event["type"] == "done":
                    if index is None:
                        raise ValueError("助手终止事件缺少开始事件")
                    context["messages"][index] = event["message"]
                else:
                    if index is None:
                        raise ValueError("助手增量事件缺少开始事件")
                    partial = event["partial"]
                    context["messages"][index] = partial
                    snap = partial.model_copy(deep=True)
                    await emit({"type": "message_update", "message_id": node_id, "message": snap, "assistant_event": {**event, "partial": snap}})
        final = await response.result()
        if final.stop_reason == "pending" or (final.usage is None and final.stop_reason != "aborted"):
            raise ValueError("模型流缺少完整的最终消息")
        finish_attrs: dict[str, object] = {}
        if final.stop_reason != "pending":
            finish_attrs["stop_reason"] = final.stop_reason
        if final.raw_stop_reason is not None:
            finish_attrs["raw_stop_reason"] = final.raw_stop_reason
        if final.response_model is not None:
            finish_attrs["response_model"] = final.response_model
        if final.response_id is not None:
            finish_attrs["response_id"] = final.response_id
        if final.usage is not None:
            finish_attrs.update(
                input_tokens=int(final.usage.input),
                output_tokens=int(final.usage.output),
                cache_read_tokens=int(final.usage.cache_read),
                cache_write_tokens=int(final.usage.cache_write),
                total_tokens=int(final.usage.total_tokens),
            )
            if "reasoning" in final.usage.model_fields_set and final.usage.reasoning is not None:
                finish_attrs["reasoning_tokens"] = int(final.usage.reasoning)
            if "cache_write_1h" in final.usage.model_fields_set and final.usage.cache_write_1h is not None:
                finish_attrs["cache_write_1h_tokens"] = int(final.usage.cache_write_1h)
        model_span.set_attributes(finish_attrs)
        return final
    final_message = await parent.start_span("model", start_attrs, model_op)
    if config.save_message is not None:
        await config.save_message(node_id, final_message)
    await emit({"type": "message_end", "message_id": node_id, "message": final_message.model_copy(deep=True)})
    return final_message

async def compact_if_needed(context: AgentContext, hooks: CompactionHooks, signal: Event | None, emit: AgentEventSink, parent: TraceSpan) -> None:
    tokens = await hooks.estimate_request()
    for _ in range(MAX_COMPACTIONS_PER_CALL):
        T.check_cancelled(signal)
        if not should_compact(tokens, hooks.context_window, hooks.reserve_tokens):
            return
        before = tokens
        await run_compaction(context, hooks, signal, emit, "threshold", parent)
        tokens = await hooks.estimate_request()
        if not should_compact(tokens, hooks.context_window, hooks.reserve_tokens):
            return
        if tokens >= before:
            raise ContextBudgetExceeded("压缩未减少估算输入，无法满足当前请求预算")
    raise ContextBudgetExceeded("压缩未释放足够的上下文空间，无法满足当前请求预算")

async def run_compaction(context: AgentContext, hooks: CompactionHooks, signal: Event | None, emit: AgentEventSink, reason: str, parent: TraceSpan | None = None) -> None:
    compaction_id = str(uuid4())
    async def op(compaction_span: TraceSpan) -> None:
        await emit({"type": "compaction_start", "compaction_id": compaction_id, "reason": reason})
        with compaction_scope(reason):
            result = await hooks.compact(compaction_id, signal, compaction_span)
        if result.entry_id != compaction_id or not result.parent_id:
            raise ValueError("压缩提交节点身份与阶段事件不一致")
        context["messages"] = result.messages
        await emit({"type": "compaction_end", "compaction_id": compaction_id, "entry_id": result.entry_id, "parent_id": result.parent_id})
        if (b := result.baseline) is not None:
            await emit({"type": "custom_message", "entry_id": b.id, "parent_id": b.parent_id, "run_id": b.run_id, "created_at": b.created_at})
    await (parent if parent is not None else TraceSpan()).start_span("compaction", {"reason": reason, "compaction_id": compaction_id, "context_window": hooks.context_window, "reserve_tokens": hooks.reserve_tokens}, op)

async def recover_context_overflow(context: AgentContext, hooks: CompactionHooks | None, signal: Event | None, emit: AgentEventSink, parent: TraceSpan | None = None) -> None:
    if hooks is None:
        raise ContextBudgetExceeded("未配置压缩，无法恢复上下文溢出")
    await run_compaction(context, hooks, signal, emit, "overflow", parent)
    if should_compact(await hooks.estimate_request(), hooks.context_window, hooks.reserve_tokens):
        raise ContextBudgetExceeded("恢复压缩未释放足够的上下文空间，无法满足当前请求预算")

async def run_agent_loop(prompts: list[M.Message], context: AgentContext, config: AgentLoopConfig, emit: AgentEventSink, signal: Event | None = None, stream_fn: StreamFn = stream) -> list[M.Message]:
    if config.max_turns < 1:
        raise ValueError("max_turns 必须大于 0")
    if any(name != tool.name for name, tool in context["tools"].items()):
        raise ValueError("工具注册表名称不一致")
    messages = list(prompts)
    await run_loop({**context, "messages": [*context["messages"], *messages]}, messages, config, signal, emit, stream_fn)
    return messages

async def run_loop(context: AgentContext, messages: list[M.Message], config: AgentLoopConfig, signal: Event | None, emit: AgentEventSink, stream_fn: StreamFn) -> None:
    parent = config.trace_span if config.trace_span is not None else TraceSpan()
    trace_id = config.trace_span.trace_id if config.trace_span else uuid4().hex
    await emit({"type": "trace_start", "trace_id": trace_id})
    async def emit_tool_start(call: M.ToolCall) -> None:
        await emit({"type": "tool_start", "tool_call_id": call.id, "name": call.name, "arguments": call.arguments})
    async def emit_tool_finalized(finalized: FinalizedToolCall) -> None:
        m = finalized.message
        await emit({"type": "tool_execution_end", "tool_call_id": m.tool_call_id, "name": m.tool_name, "content": M.text_projection(m.content), "is_error": m.is_error, "duration_ms": finalized.duration_ms, "postprocess_ms": finalized.postprocess_ms})
    trace_completed, model_calls, turn_index = False, 0, 0
    first_tool_name: str | None = None
    skills_read: list[str] = []
    skills_read_seen: set[str] = set()
    tool_error_count = 0
    try:
        T.check_cancelled(signal)
        pending = await config.get_steering_messages() if config.get_steering_messages is not None else []
        has_more, recovery_used, skip_threshold, recovery_resend = True, False, False, False
        last_error_fingerprint: tuple[str, str] | None = None
        consecutive_errors = 0
        error_threshold = config.max_consecutive_tool_errors
        while has_more or pending:
            T.check_cancelled(signal)
            if model_calls >= config.max_turns:
                raise RuntimeError(f"Agent 达到 {config.max_turns} 次模型调用上限")
            turn_id, message_id = uuid4().hex, str(uuid4())
            current_turn_index, turn_index = turn_index, turn_index + 1
            await emit({"type": "turn_start", "trace_id": trace_id, "turn_id": turn_id})
            turn_started_perf = perf_counter()
            turn_span, turn_completed, tool_timing = parent.open("turn", {"turn_id": turn_id, "turn_index": current_turn_index}), False, None
            try:
                projected = config.project_steering(pending) if pending and config.project_steering is not None else pending
                context["messages"].extend(projected)
                messages.extend(projected)
                if config.observation is not None and projected:
                    config.observation.note_event("steering")
                if pending and config.on_steering_consumed is not None:
                    await config.on_steering_consumed(pending)
                pending = []
                if config.compaction is not None and not skip_threshold:
                    await compact_if_needed(context, config.compaction, signal, emit, turn_span)
                skip_threshold = False
                message = await stream_assistant_response(context, config, signal, message_id, emit, stream_fn, turn_span, recovery=recovery_resend)
                recovery_resend, model_calls = False, model_calls + 1
                seen = {b.id for item in context["messages"][:-1] if isinstance(item, M.AssistantMessage) for b in item.content if isinstance(b, M.ToolCall)}
                if message.stop_reason == "error" and message.context_overflow:
                    if recovery_used:
                        raise ContextOverflowError(message.error_message or "上下文容量溢出")
                    recovery_used = skip_threshold = has_more = recovery_resend = True
                    await recover_context_overflow(context, config.compaction, signal, emit, turn_span)
                    if config.observation is not None:
                        config.observation.note_event("overflow_recovery")
                    continue
                messages.append(message)
                if message.stop_reason == "aborted":
                    raise CancelledError("模型响应已取消")
                if message.stop_reason == "error":
                    raise RuntimeError(message.error_message)
                if message.stop_reason not in {"stop", "length", "toolUse"}:
                    raise ValueError(f"未知模型终止状态: {message.stop_reason}")
                recovery_used = False
                T.check_cancelled(signal)
                tool_calls = [b for b in message.content if isinstance(b, M.ToolCall)]
                if message.stop_reason == "stop":
                    if tool_calls:
                        raise ValueError("stop 响应包含工具调用")
                    if not "".join(b.text for b in message.content if isinstance(b, M.TextContent)):
                        raise RuntimeError("模型返回了空的最终回答")
                elif message.stop_reason == "length":
                    raise ModelOutputLimitExceeded()
                elif not tool_calls:
                    raise ValueError("toolUse 响应缺少工具调用")
                has_more = message.stop_reason == "toolUse"
                active = {t.name: t for t in get_current_tools(context["messages"])}
                for call in tool_calls:
                    if call.id in seen:
                        raise ValueError(f"重复工具调用 ID: {call.id}")
                    seen.add(call.id)
                batch_tools = config.bind_tools(message_id) if config.bind_tools is not None else context["tools"]
                batch = await run_tool_batch(tool_calls, tools=batch_tools, declared=active, before_tool_call=config.before_tool_call, after_tool_call=config.after_tool_call, signal=signal, execution_mode=config.tool_execution, on_tool_start=emit_tool_start, on_tool_finalized=emit_tool_finalized, on_tool_update=config.on_tool_update, contains_credentials=config.contains_credentials, telemetry_span=turn_span, deadline=config.deadline, run_control=config.run_control, tracker=config.tool_tracker, timeout=config.tool_timeout_seconds)
                tool_timing = batch
                calls_by_id = {c.id: c for c in tool_calls}
                breaker_failure: RuntimeError | None = None
                for tr in batch.messages:
                    context["messages"].append(tr)
                    messages.append(tr)
                    if first_tool_name is None:
                        first_tool_name = tr.tool_name
                    if tr.is_error is True:
                        tool_error_count += 1
                    elif tr.tool_call_id in calls_by_id:
                        skill_name = extract_skill_name(tr.tool_name, calls_by_id[tr.tool_call_id].arguments)
                        if skill_name is not None and skill_name not in skills_read_seen:
                            skills_read_seen.add(skill_name)
                            skills_read.append(skill_name)
                    tool_node_id = str(uuid4())
                    if config.save_message is not None:
                        await config.save_message(tool_node_id, tr)
                    await emit({"type": "tool_result", "message_id": tool_node_id, "tool_call_id": tr.tool_call_id, "content": M.text_projection(tr.content), "is_error": tr.is_error})
                    if breaker_failure is None and error_threshold is not None and error_threshold > 0:
                        args = calls_by_id[tr.tool_call_id].arguments if tr.tool_call_id in calls_by_id else {}
                        fingerprint = (tr.tool_name, json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str))
                        if tr.is_error is True:
                            consecutive_errors = consecutive_errors + 1 if fingerprint == last_error_fingerprint else 1
                            last_error_fingerprint = fingerprint
                            if consecutive_errors >= error_threshold:
                                breaker_failure = RuntimeError(f"工具 {tr.tool_name} 使用相同参数连续失败 {consecutive_errors} 次，已熔断停止")
                        else:
                            last_error_fingerprint, consecutive_errors = None, 0
                if config.observation is not None:
                    config.observation.note_event("tool_batch")
                if breaker_failure is not None:
                    raise breaker_failure
                if batch.failure is not None:
                    raise batch.failure
                T.check_cancelled(signal)
                turn_completed = True
            finally:
                turn_status = _status(turn_completed)
                if tool_timing is not None:
                    turn_attrs: dict[str, object] = {
                        "tool_batch_wait_ms": max(0.0, (tool_timing.finalized_at - tool_timing.prepare_started_at) * 1000),
                        "tool_prepare_started_at_ms": max(0.0, (tool_timing.prepare_started_at - turn_started_perf) * 1000),
                        "tool_finalized_ms": max(0.0, (tool_timing.finalized_at - turn_started_perf) * 1000),
                    }
                    if tool_timing.first_result_at is not None:
                        turn_attrs["tool_first_result_ms"] = max(0.0, (tool_timing.first_result_at - turn_started_perf) * 1000)
                    turn_span.set_attributes(turn_attrs)
                turn_span.set_status(turn_status)
                try:
                    await emit({"type": "turn_end", "trace_id": trace_id, "turn_id": turn_id, "status": turn_status, "tool_prepare_started_at": tool_timing.prepare_started_at if tool_timing is not None else None, "tool_first_result_at": tool_timing.first_result_at if tool_timing is not None else None, "tool_finalized_at": tool_timing.finalized_at if tool_timing is not None else None})
                finally:
                    turn_span.settle(exception())
            T.check_cancelled(signal)
            get_steering = config.get_steering_messages_or_close if not has_more and config.get_steering_messages_or_close is not None else config.get_steering_messages
            pending = await get_steering() if get_steering is not None else []
            T.check_cancelled(signal)
        trace_completed = True
    finally:
        run_attrs: dict[str, object] = {
            "model_calls": model_calls,
            "turn_count": turn_index,
            "skills_read": skills_read,
            "tool_error_count": tool_error_count,
        }
        if first_tool_name is not None:
            run_attrs["first_tool_name"] = first_tool_name
        if config.request_budget is not None:
            run_attrs["request_budget_used"] = config.request_budget.used
            run_attrs["recovery_budget_used"] = config.request_budget.recovery_used
        if config.model_spec is not None:
            run_attrs["context_window"] = config.model_spec.context_window
        parent.set_attributes(run_attrs)
        await emit({"type": "trace_end", "trace_id": trace_id, "status": _status(trace_completed)})
