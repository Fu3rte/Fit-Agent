import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable
from concurrent.futures import CancelledError as FutureCancelledError
from contextlib import aclosing, suppress
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from random import uniform
from threading import Event
from time import monotonic
from typing import TypeVar

import anthropic
import httpx
import openai

from app.agent.budget import ModelRequestLimitExceeded, RecoveryBudgetExhausted
from app.agent.governance import RunControl, RunDeadline
from app.ai import types as T
from app.ai.api import anthropic_messages, openai_completions
from app.ai.context import normalize_context
from app.ai.messages import AssistantMessage, ToolCall
from app.ai.quota import ProviderQuotaExceeded, is_provider_quota_error

ADAPTERS: dict[str, T.StreamFunction] = {"openai-completions": openai_completions.stream, "anthropic-messages": anthropic_messages.stream}
_T = TypeVar("_T")
_TRANSIENT_500_TYPES = frozenset({"api_error", "internal_error", "overloaded_error", "server_error", "service_unavailable", "temporarily_unavailable", "upstream_error"})
_NON_RETRYABLE_BASE = (ProviderQuotaExceeded, ModelRequestLimitExceeded, RecoveryBudgetExhausted, openai.AuthenticationError, openai.PermissionDeniedError, anthropic.AuthenticationError, anthropic.PermissionDeniedError)
_RETRYABLE_ERRORS = (openai.APITimeoutError, openai.APIConnectionError, anthropic.APITimeoutError, anthropic.APIConnectionError, httpx.TransportError, httpx.TimeoutException, asyncio.TimeoutError, TimeoutError)

class ModelExecutionTimeout(Exception):
    pass
class RunDeadlineExceeded(ModelExecutionTimeout):
    pass
class ModelAttemptTimeout(ModelExecutionTimeout):
    pass
class ModelIncrementTimeout(ModelExecutionTimeout):
    pass
class ModelServiceError(Exception):
    pass

class AssistantResponse:
    def __init__(self, events: AsyncGenerator[T.AssistantStreamEvent, None]):
        self._source, self._iterator, self._message, self._consumed = events, None, None, False
    def __aiter__(self) -> AsyncIterator[T.AssistantStreamEvent]:
        if self._consumed:
            raise RuntimeError("响应只能消费一次")
        self._consumed, self._iterator = True, self._consume()
        return self._iterator
    async def result(self) -> AssistantMessage:
        if self._message is None:
            raise RuntimeError("模型流尚未完整结束")
        return self._message
    async def aclose(self) -> None:
        if self._iterator is not None:
            await self._iterator.aclose()
        await self._source.aclose()
    async def _consume(self) -> AsyncGenerator[T.AssistantStreamEvent, None]:
        opened, next_index, started, terminated = {}, 0, False, False
        async with aclosing(self._source):
            async for event in self._source:
                if terminated:
                    raise ValueError("终止事件之后禁止继续发出事件")
                kind = event["type"]
                if kind == "done":
                    if not started:
                        raise ValueError("终止事件缺少开始事件")
                    reason = event["reason"]
                    if reason not in {"stop", "length", "toolUse", "error", "aborted"}:
                        raise ValueError(f"非法终止状态: {reason}")
                    if opened and reason != "aborted" and not (reason == "length" and all(k == "toolcall" for k in opened.values())):
                        raise ValueError("终止事件前存在未结束的内容块")
                    message = AssistantMessage.model_validate(event["message"].model_dump(exclude_unset=True))
                    if reason != message.stop_reason:
                        raise ValueError("done.reason 与 message.stop_reason 不一致")
                    if reason in {"length", "aborted"} and any(isinstance(b, ToolCall) for b in message.content):
                        raise ValueError(f"{reason} 最终消息禁止包含工具调用")
                    self._message, terminated = message, True
                    yield {**event, "message": message}
                    continue
                if kind == "start":
                    if started:
                        raise ValueError("重复的开始事件")
                    started = True
                    yield event
                    continue
                if not started:
                    raise ValueError("增量事件缺少开始事件")
                idx = event["content_index"]
                if kind.endswith("_start"):
                    if idx != next_index or idx in opened:
                        raise ValueError("内容块索引不连续或重复")
                    opened[idx], next_index = kind.removesuffix("_start"), next_index + 1
                elif kind.endswith("_delta"):
                    if opened.get(idx) != kind.removesuffix("_delta"):
                        raise ValueError("内容块增量缺少对应的开始事件")
                elif kind.endswith("_end"):
                    if opened.get(idx) != kind.removesuffix("_end"):
                        raise ValueError("内容块结束缺少对应的开始事件")
                    del opened[idx]
                else:
                    raise ValueError(f"未知事件类型: {kind}")
                yield event
        if not terminated:
            raise RuntimeError("模型流缺少终止事件")

def _status_code(error: BaseException) -> int | None:
    return v if type(v := getattr(error, "status_code", None)) is int else None

def _structured_type(error: BaseException) -> str | None:
    body = getattr(error, "body", None)
    for obj in (error, body.get("error") if isinstance(body, dict) else None):
        if obj is not None:
            for attr in ("type", "code"):
                v = obj.get(attr) if isinstance(obj, dict) else getattr(obj, attr, None)
                if isinstance(v, str) and v.strip():
                    return v.strip().lower()
    return None

def _is_retryable(error: BaseException) -> bool:
    if isinstance(error, (*_NON_RETRYABLE_BASE, ModelExecutionTimeout, ModelServiceError)) or is_provider_quota_error(error):
        return False
    return isinstance(error, _RETRYABLE_ERRORS) or (s := _status_code(error)) in {429, 502, 503, 504} or (s == 500 and _structured_type(error) in _TRANSIENT_500_TYPES)

async def _observed(source: AsyncGenerator[T.AssistantStreamEvent, None], observation: T.CallObservation | None, signal: Event | None, timed_out: list[bool] | None = None) -> AsyncGenerator[T.AssistantStreamEvent, None]:
    async with aclosing(source):
        first_text_seen = False
        try:
            async for event in source:
                if not first_text_seen and observation is not None and event["type"] == "text_delta" and event["delta"]:
                    observation.record_first_text()
                    first_text_seen = True
                yield event
        except BaseException as error:
            if observation is not None and not observation.finished:
                aborted = (isinstance(error, (asyncio.CancelledError, FutureCancelledError)) or (signal is not None and signal.is_set())) and not (timed_out is not None and timed_out[0])
                observation.fail(aborted, {"exception_type": type(error).__name__, "status_code": _status_code(error), "provider_code": _structured_type(error), "retryable": _is_retryable(error)})
            raise
        else:
            if observation is not None and not observation.finished:
                observation.fail(signal is not None and signal.is_set())

def _record_stop(run_control: RunControl | None, reason: str) -> None:
    if run_control is not None:
        run_control.request_cancel(reason)

def _timeout_error(now: float, attempt_limit: float, run_expires_at: float) -> ModelExecutionTimeout:
    return RunDeadlineExceeded("运行预算已耗尽") if now >= run_expires_at else ModelAttemptTimeout("单次模型尝试超过时限") if now >= attempt_limit else ModelIncrementTimeout("模型有效增量超时")

async def _watch_signal(signal: Event, task: asyncio.Future) -> None:
    while not task.done():
        if signal.is_set():
            task.cancel()
            return
        await asyncio.sleep(0.05)

async def _wait_for_next(awaitable: Awaitable[_T], timeout: float, signal: Event | None, timed_out: list[bool]) -> _T:
    task = asyncio.ensure_future(awaitable)
    watcher = asyncio.create_task(_watch_signal(signal, task)) if signal is not None else None
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if task in done:
            return task.result()
        timed_out[0] = True
        task.cancel()
        with suppress(asyncio.CancelledError, StopAsyncIteration):
            await task
        raise asyncio.TimeoutError
    except asyncio.CancelledError:
        task.cancel()
        with suppress(asyncio.CancelledError, StopAsyncIteration):
            await task
        raise
    finally:
        if watcher is not None:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher

def _retry_after(error: BaseException) -> float | None:
    headers = getattr(getattr(error, "response", None), "headers", None) or getattr(error, "headers", None)
    if headers is None or (value := headers.get("retry-after")) is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            moment = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        return max(0.0, ((moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment) - datetime.now(timezone.utc)).total_seconds())

async def _sleep_with_cancel(delay: float, signal: Event | None, deadline: RunDeadline | None, run_control: RunControl | None) -> None:
    end = monotonic() + delay
    while (now := monotonic()) < end:
        T.check_cancelled(signal)
        if deadline is not None and deadline.expired():
            _record_stop(run_control, "run_timeout")
            raise RunDeadlineExceeded("运行预算已耗尽")
        await asyncio.sleep(min(0.05, end - now))

async def _recovering(model: T.ModelSpec, context: T.LlmContext, options: T.StreamOptions, adapter: T.StreamFunction) -> AsyncGenerator[T.AssistantStreamEvent, None]:
    deadline, budget, run_control, signal = options.get("deadline"), options.get("budget"), options.get("run_control"), options.get("signal")
    timeouts: T.ModelTimeouts = options.get("timeouts") or T.DEFAULT_MODEL_TIMEOUTS
    policy: T.RetryPolicy = options.get("retry_policy") or T.DEFAULT_RETRY_POLICY
    obs_factory, direct_obs = options.get("observation_factory"), options.get("observation")
    request_recovery, internal, attempt = bool(options.get("recovery")), bool(options.get("internal")), 0
    prev_backoff_delay_ms: float | None = None
    while True:
        T.check_cancelled(signal)
        if deadline is not None and deadline.expired():
            _record_stop(run_control, "run_timeout")
            raise RunDeadlineExceeded("运行预算已耗尽")
        if attempt >= policy.max_attempts:
            raise ModelServiceError("模型供应商持续故障，重试次数已耗尽")
        attempt += 1
        if budget is not None:
            budget.reserve(recovery=request_recovery or attempt > 1)
        attempt_start = monotonic()
        attempt_limit, run_expires_at = attempt_start + timeouts.attempt_seconds, (deadline.expires_at if deadline is not None else float("inf"))
        start_observed_at, last_inc, got_inc, published, buffered, timed_out = None, attempt_start, False, False, [], [False]
        obs = obs_factory() if obs_factory is not None else (direct_obs if attempt == 1 else None)
        if obs is not None and (record_attempt := getattr(obs, "record_attempt", None)) is not None:
            record_attempt(attempt_index=attempt, backoff_delay_ms=prev_backoff_delay_ms)
        source = _observed(adapter(model, context, {**options, "observation": obs}), obs, signal, timed_out)
        try:
            iterator = source.__aiter__()
            while True:
                now = monotonic()
                progress = attempt_limit if start_observed_at is None else (last_inc + timeouts.increment_interval_seconds if got_inc else start_observed_at + timeouts.first_increment_seconds)
                if (wait := min(progress, attempt_limit, run_expires_at) - now) <= 0:
                    raise _timeout_error(now, attempt_limit, run_expires_at)
                try:
                    event = await _wait_for_next(iterator.__anext__(), wait, signal, timed_out)
                except StopAsyncIteration:
                    return
                except asyncio.TimeoutError:
                    raise _timeout_error(monotonic(), attempt_limit, run_expires_at) from None
                if event["type"] == "start" and start_observed_at is None:
                    start_observed_at = monotonic()
                if event["type"] in {"text_delta", "thinking_delta", "toolcall_delta"} and event["delta"]:
                    got_inc, last_inc = True, monotonic()
                if internal:
                    buffered.append(event)
                    if event["type"] == "done":
                        for pending_event in buffered:
                            yield pending_event
                        return
                    continue
                published = True
                yield event
                if event["type"] == "done":
                    return
        except ModelExecutionTimeout as error:
            _record_stop(run_control, "run_timeout" if isinstance(error, RunDeadlineExceeded) else "model_timeout")
            raise
        except (ModelRequestLimitExceeded, RecoveryBudgetExhausted, ProviderQuotaExceeded):
            raise
        except BaseException as error:
            if isinstance(error, (asyncio.CancelledError, FutureCancelledError)):
                raise
            retryable = _is_retryable(error)
            if retryable and deadline is not None and deadline.expired():
                _record_stop(run_control, "run_timeout")
                raise RunDeadlineExceeded("运行预算已耗尽") from error
            if retryable and start_observed_at is not None and monotonic() >= (last_inc + timeouts.increment_interval_seconds if got_inc else start_observed_at + timeouts.first_increment_seconds):
                _record_stop(run_control, "model_timeout")
                raise ModelIncrementTimeout("模型有效增量超时") from error
            if published or attempt >= policy.max_attempts or not retryable:
                raise
            delay = max(uniform(0.0, policy.backoff_caps[min(attempt - 1, len(policy.backoff_caps) - 1)]), _retry_after(error) or 0.0)
            if delay > policy.max_wait_seconds or (deadline is not None and delay > deadline.remaining()):
                raise ModelServiceError("模型供应商恢复等待超过时间预算") from error
            prev_backoff_delay_ms = delay * 1000.0
            with suppress(Exception):
                await source.aclose()
            await _sleep_with_cancel(delay, signal, deadline, run_control)
        finally:
            await source.aclose()

def stream(model: T.ModelSpec, context: T.LlmContext, options: T.StreamOptions) -> AssistantResponse:
    if (adapter := ADAPTERS.get(model.api)) is None:
        raise ValueError(f"未注册的协议: {model.api}")
    if not options.get("api_key"):
        raise ValueError("api_key 不能为空")
    normalize_context(context["messages"])
    return AssistantResponse(_recovering(model, context, options, adapter))

async def complete(model: T.ModelSpec, context: T.LlmContext, options: T.StreamOptions) -> AssistantMessage:
    response = stream(model, context, {**options, "internal": True})
    async with aclosing(response):
        async for _ in response:
            pass
    return await response.result()
