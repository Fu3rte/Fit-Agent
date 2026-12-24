import asyncio
import inspect
import json
import re
import traceback
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import CancelledError as FuturesCancelled
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field, make_dataclass
from threading import Event, Lock, Thread, current_thread
from time import monotonic, perf_counter, time_ns
from typing import Literal

from pydantic import BaseModel, ValidationError

from app.agent import governance as G
from app.agent.telemetry import TraceSpan
from app.ai.messages import (
    JsonObject,
    TextContent,
    ToolCall,
    ToolResultMessage,
    text_projection,
)
from app.ai.messages import Tool as ToolDeclaration

ExecutionMode = Literal["parallel", "sequential"]
UpdateCallback = Callable[["AgentToolResult"], None]
ExecuteFunction = Callable[[str, BaseModel, Event | None, UpdateCallback | None], "AgentToolResult | Awaitable[AgentToolResult]"]
PrepareArguments = Callable[[JsonObject], JsonObject]
CredentialCheck = Callable[[str], bool]
OnToolUpdate = Callable[[str, str, "AgentToolResult"], None]
BeforeToolCall = Callable[["BeforeToolCallContext", Event | None], Awaitable["BeforeToolCallResult | None"]]
AfterToolCall = Callable[["AfterToolCallContext", Event | None], Awaitable["AfterToolCallResult | None"]]
OnToolStart = Callable[[ToolCall], Awaitable[None]]
OnToolFinalized = Callable[["FinalizedToolCall"], Awaitable[None]]

class CredentialDetectedError(Exception):
    pass
class _ResultProtocolError(TypeError):
    pass
class _UpdatePublicationError(RuntimeError):
    pass
class ToolExecutionTimeout(Exception):
    pass
class _CancelledExecution(asyncio.CancelledError):
    def __init__(self, result):
        self.result = result

PermissionDecision = Literal["allow", "block", "check_failed", "not_required"]
_CONTROLLED_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

def _controlled_error_code(code: str | None) -> str | None:
    if code is None:
        return None
    if _CONTROLLED_ERROR_CODE.fullmatch(code):
        return code
    prefix = code.split(".", 1)[0]
    return prefix if _CONTROLLED_ERROR_CODE.fullmatch(prefix) else "tool_failed"

AgentToolResult = make_dataclass("AgentToolResult", [("content", list[TextContent]), ("is_error", bool, False)], frozen=True)
BeforeToolCallContext = make_dataclass("BeforeToolCallContext", [("tool_call", ToolCall), ("arguments", BaseModel), ("trusted_context", BaseModel | None, None)], frozen=True)
BeforeToolCallResult = make_dataclass("BeforeToolCallResult", [("block", bool, False), ("reason", str | None, None)], frozen=True)
AfterToolCallContext = make_dataclass("AfterToolCallContext", [("tool_call", ToolCall), ("arguments", BaseModel), ("result", AgentToolResult), ("is_error", bool), ("duration_ms", float)], frozen=True)
AfterToolCallResult = make_dataclass("AfterToolCallResult", [("content", list[TextContent] | None, None), ("is_error", bool | None, None)], frozen=True)
PreparedToolCall = make_dataclass("PreparedToolCall", [("index", int), ("tool_call", ToolCall), ("tool", "AgentTool"), ("arguments", BaseModel), ("timestamp", int), ("permission_decision", PermissionDecision | None, None)], frozen=True)
FinalizedToolCall = make_dataclass("FinalizedToolCall", [("index", int), ("message", ToolResultMessage), ("duration_ms", float | None, None), ("postprocess_ms", float | None, None), ("cancelled", bool, False), ("error_code", str | None, None), ("truncated", bool, False), ("output_chars", int, 0), ("permission_decision", PermissionDecision | None, None), ("block_reason", str | None, None)], frozen=True)
ToolBatchResult = make_dataclass("ToolBatchResult", [("messages", list[ToolResultMessage]), ("prepare_started_at", float), ("first_result_at", float | None), ("finalized_at", float), ("failure", BaseException | None, None), ("inflight", tuple["ToolExecutionHandle", ...], ()), ("tracker", "ToolExecutionTracker | None", None)], frozen=True)

def _inline_refs(schema: JsonObject) -> JsonObject:
    defs = schema.get("$defs") or {}
    def resolve(node):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/") and (target := defs.get(ref.removeprefix("#/$defs/"))) is not None:
                return resolve(target)
            return {k: resolve(v) for k, v in node.items() if k != "$defs"}
        return [resolve(item) for item in node] if isinstance(node, list) else node
    return resolve(schema)

ToolExecutionHandle = make_dataclass("ToolExecutionHandle", [("tool_call_id", str), ("kind", Literal["async", "thread"]), ("started_at", float), ("done", Event, field(default_factory=Event)), ("thread", Thread | None, None), ("task", asyncio.Future | None, None), ("result", AgentToolResult | None, None), ("error", BaseException | None, None)], namespace={"finished": property(lambda self: self.done.is_set()), "wait": lambda self, timeout: self.done.wait(timeout)})

class ToolExecutionTracker:
    def __init__(self) -> None:
        self._lock, self._handles = Lock(), []
    def add(self, handle: ToolExecutionHandle) -> None:
        with self._lock:
            self._handles.append(handle)
    def snapshot(self) -> tuple[ToolExecutionHandle, ...]:
        with self._lock:
            return tuple(self._handles)
    def pending(self) -> tuple[ToolExecutionHandle, ...]:
        with self._lock:
            return tuple(h for h in self._handles if not h.finished)
    def wait_all(self, timeout: float) -> bool:
        end = monotonic() + max(0.0, timeout)
        while pending := self.pending():
            if (rem := end - monotonic()) <= 0:
                return False
            pending[0].wait(min(0.05, rem))
        return True

@dataclass(frozen=True)
class AgentTool:
    name: str
    description: str
    arguments: type[BaseModel]
    execute: ExecuteFunction
    execution_mode: ExecutionMode = "parallel"
    prepare_arguments: PrepareArguments | None = None
    max_output_chars: int | None = 50_000
    trusted_context: BaseModel | None = None
    format_error: Callable[[str], AgentToolResult] | None = None
    validate_output: Callable[[AgentToolResult], None] | None = None
    def definition(self) -> ToolDeclaration:
        return ToolDeclaration(name=self.name, description=self.description, parameters=_inline_refs(self.arguments.model_json_schema()))

def prepare_arguments(tool: AgentTool, tool_call: ToolCall) -> JsonObject:
    args = deepcopy(tool_call.arguments)
    return tool.prepare_arguments(args) if tool.prepare_arguments else args

def validate_arguments(tool: AgentTool, arguments: JsonObject) -> BaseModel:
    return tool.arguments.model_validate(arguments)

def _cancelled(signal: Event | None) -> bool:
    return signal is not None and signal.is_set()

async def _noop_event(_event: object) -> None:
    return None

def _record_tool_stop(run_control: G.RunControl | None, reason: str) -> None:
    if run_control is not None:
        run_control.request_cancel(reason)

def _validate_result(result: AgentToolResult) -> None:
    if not isinstance(result, AgentToolResult) or type(result.is_error) is not bool or not isinstance(result.content, list) or any(not isinstance(b, TextContent) for b in result.content):
        raise _ResultProtocolError("工具返回值违反AgentToolResult协议")

def _reject_credentials(check: CredentialCheck | None, result: AgentToolResult) -> None:
    if check is not None and check(text_projection(result.content)):
        raise CredentialDetectedError()

def _reject_error_credentials(check: CredentialCheck | None, text: str) -> None:
    _reject_credentials(check, AgentToolResult([TextContent(type="text", text=text)], True))

def _formatted_error(tool: AgentTool, code: str) -> AgentToolResult:
    result = tool.format_error(code)
    _validate_result(result)
    if not result.is_error:
        raise _ResultProtocolError("错误格式器必须返回 is_error=True")
    return result

def _validation_error_code(tool: AgentTool, error: ValidationError) -> str:
    loc = error.errors(include_input=False, include_context=False)[0]["loc"]
    root = loc[0] if loc else None
    return f"invalid_arguments.{root if root in tool.arguments.model_fields else 'arguments'}"

def _validation_message(call_name: str, arguments: JsonObject, error: ValidationError, parameters: JsonObject) -> str:
    props = parameters.get("properties", {})
    constraints = {(r := str(i["loc"][0]) if i["loc"] else "root"): props[r] if r in props else parameters for i in error.errors()}
    details = "\n".join(f"  - {'.'.join(str(p) for p in i['loc']) or 'root'}: {i['msg']}" for i in error.errors())
    return f'工具 "{call_name}" 参数校验失败：\n{details}\n允许的参数约束：\n{json.dumps(constraints, ensure_ascii=False, indent=2)}\n收到的参数：\n{json.dumps(arguments, ensure_ascii=False, indent=2)}'

def _truncate(tool: AgentTool, result: AgentToolResult) -> AgentToolResult:
    if tool.max_output_chars is None:
        return result
    text = "".join(b.text for b in result.content)
    return result if len(text) <= tool.max_output_chars else AgentToolResult([TextContent(type="text", text=text[: tool.max_output_chars] + f"\n[输出截断：超过 {tool.max_output_chars} 字符]")], result.is_error)

def _finalized(index: int, tool_call: ToolCall, text: str, timestamp: int, *, cancelled: bool = False, tool: AgentTool | None = None, error_code: str = "tool_failed", contains_credentials: CredentialCheck | None = None, permission_decision: PermissionDecision | None = None, block_reason: str | None = None) -> FinalizedToolCall:
    result = _formatted_error(tool, error_code) if tool is not None and tool.format_error is not None and not cancelled else AgentToolResult([TextContent(type="text", text=text)], is_error=True)
    if tool is not None and tool.validate_output is not None and not cancelled:
        _validate_result(result)
        _reject_credentials(contains_credentials, result)
        tool.validate_output(result)
    return FinalizedToolCall(index, ToolResultMessage(role="toolResult", tool_call_id=tool_call.id, tool_name=tool_call.name, content=result.content, is_error=True, timestamp=timestamp), cancelled=cancelled, error_code=None if cancelled else error_code, output_chars=sum(len(b.text) for b in result.content), permission_decision=permission_decision, block_reason=block_reason)

def _coop_deadline(deadline: G.RunDeadline | None, run_control: G.RunControl | None) -> float:
    end = monotonic() + min(G.CANCEL_COOPERATIVE_WAIT_SECONDS, deadline.remaining() if deadline is not None else G.CANCEL_COOPERATIVE_WAIT_SECONDS)
    if run_control is not None:
        run_control.note_stop()
        if (shared := run_control.cooperative_deadline()) is not None:
            end = min(end, shared)
    return end

def _consume_exception(task: asyncio.Future) -> None:
    if not task.cancelled():
        with suppress(Exception):
            task.exception()

async def prepare_tool_call(index: int, tool_call: ToolCall, *, tools: Mapping[str, AgentTool], declared: Mapping[str, ToolDeclaration], before_tool_call: BeforeToolCall | None = None, signal: Event | None = None, contains_credentials: CredentialCheck | None = None) -> PreparedToolCall | FinalizedToolCall:
    ts, name = time_ns() // 1_000_000, tool_call.name
    if (tool := tools.get(name)) is None:
        return _finalized(index, tool_call, f"工具不存在：{name}", ts)
    if (declaration := declared.get(name)) is None:
        return _finalized(index, tool_call, f"工具未授权或已被移除：{name}", ts, tool=tool, error_code="tool_not_authorized", contains_credentials=contains_credentials)
    expected = tool.definition()
    # Allow description drift on persisted sessions; enforce parameter schema.
    if declaration.parameters != expected.parameters:
        raise ValueError(f"工具声明与执行注册表不一致: {name}")
    try:
        prepared = prepare_arguments(tool, tool_call)
    except CredentialDetectedError:
        raise
    except Exception as error:
        if tool.format_error is not None:
            _reject_error_credentials(contains_credentials, str(error))
        return _finalized(index, tool_call, f"参数预处理失败：{error}", ts, tool=None if isinstance(error, FuturesCancelled) else tool, error_code="argument_preparation_failed", contains_credentials=contains_credentials)
    try:
        arguments = validate_arguments(tool, prepared)
    except ValidationError as error:
        if tool.format_error is not None:
            _reject_error_credentials(contains_credentials, json.dumps(tool_call.arguments, ensure_ascii=False))
        return _finalized(index, tool_call, "参数校验失败" if tool.format_error is not None else _validation_message(name, tool_call.arguments, error, declaration.parameters), ts, tool=tool, error_code=_validation_error_code(tool, error) if tool.format_error is not None else "invalid_arguments", contains_credentials=contains_credentials)
    permission_decision: PermissionDecision = "not_required"
    if before_tool_call is not None:
        try:
            decision = await before_tool_call(BeforeToolCallContext(tool_call.model_copy(deep=True), arguments.model_copy(deep=True), deepcopy(tool.trusted_context)), signal)
        except CredentialDetectedError:
            raise
        except Exception as error:
            if tool.format_error is not None:
                _reject_error_credentials(contains_credentials, str(error))
            return _finalized(index, tool_call, f"权限检查失败：{error}", ts, tool=None if isinstance(error, FuturesCancelled) else tool, error_code="permission_check_failed", contains_credentials=contains_credentials, permission_decision="check_failed")
        if _cancelled(signal):
            return _finalized(index, tool_call, "Operation aborted", ts, cancelled=True)
        if decision is not None and decision.block:
            reason = decision.reason or "工具执行被拒绝"
            if tool.format_error is not None:
                _reject_error_credentials(contains_credentials, reason)
            return _finalized(index, tool_call, reason, ts, tool=tool, error_code="tool_blocked", contains_credentials=contains_credentials, permission_decision="block", block_reason=reason)
        permission_decision = "allow"
    return _finalized(index, tool_call, "Operation aborted", ts, cancelled=True) if _cancelled(signal) else PreparedToolCall(index, tool_call, tool, arguments, ts, permission_decision=permission_decision)

async def _execute_with_cancel(tool_call_id: str, tool: AgentTool, arguments: BaseModel, signal: Event | None, on_update: UpdateCallback | None, *, timeout: float = G.TOOL_EXECUTION_SECONDS, deadline: G.RunDeadline | None = None, run_control: G.RunControl | None = None, tracker: ToolExecutionTracker | None = None) -> AgentToolResult:
    budget = timeout if deadline is None else deadline.effective(timeout)
    if budget <= 0:
        _record_tool_stop(run_control, "run_timeout" if deadline is not None and deadline.expired() else "tool_timeout")
        if signal is not None:
            signal.set()
        raise ToolExecutionTimeout(f"工具 {tool.name} 没有可用的执行预算")
    handle = ToolExecutionHandle(tool_call_id=tool_call_id, kind="async" if inspect.iscoroutinefunction(tool.execute) else "thread", started_at=monotonic())
    if tracker is not None:
        tracker.add(handle)
    if handle.kind == "async":
        async def invoke():
            try:
                return await tool.execute(tool_call_id, arguments, signal, on_update)
            finally:
                handle.done.set()
        pending: asyncio.Future = asyncio.ensure_future(invoke())
        handle.task = pending
    else:
        def invoke():
            handle.thread = current_thread()
            try:
                return tool.execute(tool_call_id, arguments, signal, on_update)
            finally:
                handle.done.set()
        pending = asyncio.get_running_loop().run_in_executor(None, invoke)
    pending.add_done_callback(_consume_exception)
    hard_deadline, cooperative_end = monotonic() + budget, None
    try:
        while True:
            if pending.done():
                try:
                    result = pending.result()
                except (CredentialDetectedError, _ResultProtocolError, _UpdatePublicationError):
                    raise
                except Exception as error:
                    handle.error = error
                    raise
                handle.result = result
                return result
            if _cancelled(signal):
                cooperative_end = _coop_deadline(deadline, run_control) if cooperative_end is None else cooperative_end
                if monotonic() >= cooperative_end:
                    raise _CancelledExecution(None)
            elif monotonic() >= hard_deadline:
                _record_tool_stop(run_control, "run_timeout" if deadline is not None and deadline.expired() else "tool_timeout")
                if signal is not None:
                    signal.set()
                raise ToolExecutionTimeout(f"工具 {tool.name} 超过执行时限")
            wait = min(0.05, max(0.001, hard_deadline - monotonic()))
            if cooperative_end is not None:
                wait = min(wait, max(0.001, cooperative_end - monotonic()))
            await asyncio.wait({pending}, timeout=wait)
    except _CancelledExecution:
        raise
    except asyncio.CancelledError:
        if signal is not None:
            signal.set()
        end = _coop_deadline(deadline, run_control)
        while not pending.done() and monotonic() < end:
            with suppress(asyncio.CancelledError):
                await asyncio.wait({pending}, timeout=min(0.05, max(0.001, end - monotonic())))
        if pending.done():
            try:
                result = pending.result()
            except (CredentialDetectedError, _ResultProtocolError, _UpdatePublicationError):
                raise
            except asyncio.CancelledError:
                result = None
            except Exception as error:
                result = AgentToolResult([TextContent(type="text", text=f"工具执行失败：{error}")], is_error=True)
            raise _CancelledExecution(result)
        raise

async def execute_prepared_tool_call(prepared: PreparedToolCall, *, after_tool_call: AfterToolCall | None = None, signal: Event | None = None, on_update: UpdateCallback | None = None, contains_credentials: CredentialCheck | None = None, deadline: G.RunDeadline | None = None, run_control: G.RunControl | None = None, tracker: ToolExecutionTracker | None = None, timeout: float = G.TOOL_EXECUTION_SECONDS) -> FinalizedToolCall:
    tool_call, tool, arguments = prepared.tool_call, prepared.tool, prepared.arguments
    started_at, cancellation, output_cancelled, framework_error_code, accepting = perf_counter(), None, False, None, True
    def update(partial: AgentToolResult) -> None:
        if accepting and on_update is not None:
            try:
                on_update(partial)
            except (CredentialDetectedError, _ResultProtocolError):
                raise
            except Exception as error:
                if contains_credentials is not None and contains_credentials("".join(traceback.format_exception(error))):
                    raise CredentialDetectedError() from None
                raise _UpdatePublicationError("工具进度发布失败") from error
    try:
        result = await _execute_with_cancel(tool_call.id, tool, arguments, signal, update if on_update is not None else None, timeout=timeout, deadline=deadline, run_control=run_control, tracker=tracker)
    except (CredentialDetectedError, _ResultProtocolError, _UpdatePublicationError, ToolExecutionTimeout):
        raise
    except _CancelledExecution as error:
        cancellation = error
        result = error.result if error.result is not None else AgentToolResult([], is_error=True)
        _validate_result(result)
        result = AgentToolResult([*result.content, TextContent(type="text", text="Operation aborted；工具执行已收尾，副作用可能已发生，请核对原操作。")], is_error=True)
    except Exception as error:
        output_cancelled = isinstance(error, FuturesCancelled)
        framework_error_code = None if output_cancelled else "tool_execution_failed"
        result = AgentToolResult([TextContent(type="text", text=f"工具执行失败：{error}")], is_error=True)
    finally:
        accepting = False
    _validate_result(result)
    executed_at = perf_counter()
    # Scan full output before truncation so secrets in the truncated tail cannot leak.
    _reject_credentials(contains_credentials, result)
    if framework_error_code is not None and tool.format_error is not None:
        result = _formatted_error(tool, framework_error_code)
        _reject_credentials(contains_credentials, result)
    raw_output_chars = sum(len(b.text) for b in result.content)
    truncated = tool.max_output_chars is not None and raw_output_chars > tool.max_output_chars
    result = _truncate(tool, result)
    error_code = framework_error_code
    if after_tool_call is not None:
        try:
            override = await after_tool_call(AfterToolCallContext(tool_call.model_copy(deep=True), arguments.model_copy(deep=True), deepcopy(result), result.is_error, (executed_at - started_at) * 1000), signal)
        except CredentialDetectedError:
            raise
        except Exception as error:
            output_cancelled = output_cancelled or isinstance(error, FuturesCancelled)
            error_code = "tool_postprocess_failed"
            result = AgentToolResult([*result.content, TextContent(type="text", text=f"\n\n工具后处理失败：{error}。工具可能已产生副作用，请勿重复执行。")], is_error=True)
            if tool.format_error is not None and cancellation is None and not isinstance(error, FuturesCancelled):
                _reject_credentials(contains_credentials, result)
                result = _formatted_error(tool, "tool_postprocess_failed")
        else:
            if override is not None:
                result = AgentToolResult(deepcopy(override.content) if override.content is not None else result.content, result.is_error if override.is_error is None else override.is_error)
        _validate_result(result)
        _reject_credentials(contains_credentials, result)
    if cancellation is not None:
        raise cancellation
    if tool.validate_output is not None and not output_cancelled:
        tool.validate_output(result)
    finalized_at = perf_counter()
    if result.is_error and error_code is None and not output_cancelled:
        error_code = "tool_failed"
    return FinalizedToolCall(prepared.index, ToolResultMessage(role="toolResult", tool_call_id=tool_call.id, tool_name=tool_call.name, content=result.content, is_error=result.is_error, timestamp=prepared.timestamp), duration_ms=(executed_at - started_at) * 1000, postprocess_ms=(finalized_at - executed_at) * 1000 if after_tool_call is not None else None, error_code=error_code, truncated=truncated, output_chars=sum(len(b.text) for b in result.content), permission_decision=prepared.permission_decision)

async def run_tool_call(tool_call: ToolCall, *, tools: Mapping[str, AgentTool], declared: Mapping[str, ToolDeclaration], before_tool_call: BeforeToolCall | None = None, after_tool_call: AfterToolCall | None = None, signal: Event | None = None, on_update: UpdateCallback | None = None, contains_credentials: CredentialCheck | None = None, deadline: G.RunDeadline | None = None, run_control: G.RunControl | None = None, tracker: ToolExecutionTracker | None = None, timeout: float = G.TOOL_EXECUTION_SECONDS) -> ToolResultMessage:
    outcome = await prepare_tool_call(0, tool_call, tools=tools, declared=declared, before_tool_call=before_tool_call, signal=signal, contains_credentials=contains_credentials)
    if isinstance(outcome, FinalizedToolCall):
        _reject_credentials(contains_credentials, AgentToolResult(outcome.message.content, True))
        return outcome.message
    def update(result: AgentToolResult) -> None:
        _validate_result(result)
        _reject_credentials(contains_credentials, result)
        if on_update is not None:
            on_update(result)
    return (await execute_prepared_tool_call(outcome, after_tool_call=after_tool_call, signal=signal, on_update=update if on_update is not None or contains_credentials is not None else None, contains_credentials=contains_credentials, deadline=deadline, run_control=run_control, tracker=tracker, timeout=timeout)).message

async def run_tool_batch(tool_calls: list[ToolCall], *, tools: Mapping[str, AgentTool], declared: Mapping[str, ToolDeclaration], before_tool_call: BeforeToolCall | None = None, after_tool_call: AfterToolCall | None = None, signal: Event | None = None, execution_mode: ExecutionMode = "parallel", on_tool_start: OnToolStart | None = None, on_tool_finalized: OnToolFinalized | None = None, on_tool_update: OnToolUpdate | None = None, contains_credentials: CredentialCheck | None = None, telemetry_span: TraceSpan | None = None, deadline: G.RunDeadline | None = None, run_control: G.RunControl | None = None, tracker: ToolExecutionTracker | None = None, timeout: float = G.TOOL_EXECUTION_SECONDS) -> ToolBatchResult:
    if len({c.id for c in tool_calls}) != len(tool_calls):
        raise ValueError("工具调用ID重复")
    execution_tracker = tracker if tracker is not None else ToolExecutionTracker()
    messages: list[ToolResultMessage | None] = [None] * len(tool_calls)
    tool_spans: list[TraceSpan | None] = [None] * len(tool_calls)
    first_result_at, prepare_started_at, failure = None, perf_counter(), None
    notify_start, notify_finalized = on_tool_start or _noop_event, on_tool_finalized or _noop_event
    def stop() -> None:
        if signal is not None:
            signal.set()
    def settle_span(finalized: FinalizedToolCall) -> None:
        if (handle := tool_spans[finalized.index]) is None:
            return
        tool_spans[finalized.index] = None
        attrs: dict[str, object] = {
            "is_error": finalized.message.is_error,
            "truncated": finalized.truncated,
            "output_chars": finalized.output_chars,
        }
        if finalized.duration_ms is not None:
            attrs["execution_ms"] = finalized.duration_ms
        if finalized.postprocess_ms is not None:
            attrs["postprocess_ms"] = finalized.postprocess_ms
        if (code := _controlled_error_code(finalized.error_code)) is not None:
            attrs["error_code"] = code
        if finalized.permission_decision is not None:
            attrs["permission_decision"] = finalized.permission_decision
        if finalized.block_reason is not None:
            attrs["block_reason"] = finalized.block_reason
        handle.set_attributes(attrs)
        handle.set_status("cancelled" if finalized.cancelled else "failed" if finalized.message.is_error else "completed")
        handle.settle()
    def deadline_exhausted() -> bool:
        if deadline is not None and deadline.expired():
            _record_tool_stop(run_control, "run_timeout")
            return True
        return False
    async def finalize(finalized: FinalizedToolCall) -> None:
        nonlocal first_result_at
        _reject_credentials(contains_credentials, AgentToolResult(finalized.message.content, finalized.message.is_error))
        await notify_finalized(finalized)
        messages[finalized.index] = finalized.message
        if first_result_at is None:
            first_result_at = perf_counter()
        settle_span(finalized)
    async def exec_and_finalize(prepared: PreparedToolCall) -> None:
        active = [True]
        def update(result: AgentToolResult) -> None:
            if active[0]:
                _validate_result(result)
                _reject_credentials(contains_credentials, result)
                if on_tool_update is not None:
                    on_tool_update(prepared.tool_call.id, prepared.tool_call.name, result)
        try:
            finalized = await execute_prepared_tool_call(prepared, after_tool_call=after_tool_call, signal=signal, on_update=update if (on_tool_update is not None or contains_credentials is not None) else None, contains_credentials=contains_credentials, deadline=deadline, run_control=run_control, tracker=execution_tracker, timeout=timeout)
        finally:
            active[0] = False
        await finalize(finalized)
    sequential = execution_mode == "sequential" or any((t := tools.get(c.name)) is not None and t.execution_mode == "sequential" for c in tool_calls)
    placements: list[PreparedToolCall | FinalizedToolCall | None] = [None] * len(tool_calls)
    for index, call in enumerate(tool_calls):
        if _cancelled(signal):
            break
        if deadline_exhausted():
            failure = ToolExecutionTimeout("运行预算已耗尽")
            stop()
            break
        try:
            await notify_start(call)
            if _cancelled(signal):
                break
            if telemetry_span is not None:
                t = tools.get(call.name)
                tool_spans[index] = telemetry_span.open("tool", {"tool_call_id": call.id, "tool_name": t.name if t is not None else None, "execution_mode": "sequential" if sequential else "parallel"})
            outcome = await prepare_tool_call(index, call, tools=tools, declared=declared, before_tool_call=before_tool_call, signal=signal, contains_credentials=contains_credentials)
            if sequential:
                if isinstance(outcome, FinalizedToolCall):
                    await finalize(outcome)
                elif _cancelled(signal):
                    break
                else:
                    await exec_and_finalize(outcome)
            else:
                placements[index] = outcome
        except BaseException as error:
            failure = error
            stop()
            break
    if not sequential and failure is None:
        prepared_calls: list[PreparedToolCall] = []
        for placement in placements:
            if isinstance(placement, FinalizedToolCall):
                try:
                    await finalize(placement)
                except BaseException as error:
                    failure = error
                    stop()
                    break
            elif isinstance(placement, PreparedToolCall):
                prepared_calls.append(placement)
        if failure is None and deadline_exhausted():
            failure = ToolExecutionTimeout("运行预算已耗尽")
            stop()
        if failure is None and prepared_calls and not _cancelled(signal):
            first_failure: list[BaseException] = []
            def record_failure(error: BaseException) -> None:
                if not first_failure or (isinstance(error, CredentialDetectedError) and not isinstance(first_failure[0], CredentialDetectedError)):
                    first_failure[:] = [error]
                    stop()
            tasks = [asyncio.create_task(exec_and_finalize(p)) for p in prepared_calls]
            for task in tasks:
                task.add_done_callback(lambda t: None if t.cancelled() or t.exception() is None else record_failure(t.exception()))
            try:
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError as error:
                failure = error
            else:
                for outcome in outcomes:
                    if isinstance(outcome, BaseException):
                        record_failure(outcome)
                if first_failure:
                    failure = first_failure[0]
    unfinished_status = "cancelled" if (isinstance(failure, asyncio.CancelledError) or (failure is None and _cancelled(signal))) else "failed"
    for pos, handle in enumerate(tool_spans):
        if handle is not None:
            tool_spans[pos] = None
            handle.set_status(unfinished_status)
            handle.settle()
    return ToolBatchResult([m for m in messages if m is not None], prepare_started_at, first_result_at, perf_counter(), failure, inflight=execution_tracker.pending(), tracker=execution_tracker)
