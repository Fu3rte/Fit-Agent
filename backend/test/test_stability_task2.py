"""任务二定向验证：模型消费边界的时间预算、有限重试、逐次记账与工具真实退出。

模型链路使用真实 SDK、真实 HTTPX 与本地 loopback 随机端口；工具执行使用真实工具。
不替换成功结果、不伪造用量。时间边界通过 ModelTimeouts/RetryPolicy/RunDeadline/工具 timeout 注入缩短值。
"""

from __future__ import annotations

import asyncio
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from uuid import uuid4

import openai
import pytest
from pydantic import BaseModel

from app.agent.agent_loop import run_agent_loop
from app.agent.budget import (
    ModelRequestLimitExceeded,
    RecoveryBudgetExhausted,
    RequestBudget,
)
from app.agent.cache_observation import NORMAL_CALL, CacheObserver, read_observations
from app.agent.compaction import (
    CompactionPreparation,
    compaction_scope,
    generate_compaction_summary,
)
from app.agent.config import AgentLoopConfig
from app.agent.governance import RunControl, RunDeadline
from app.agent.tool import (
    AgentTool,
    AgentToolResult,
    CredentialDetectedError,
    ToolExecutionTimeout,
    ToolExecutionTracker,
    run_tool_batch,
)
from app.ai.messages import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    ToolCall,
    UserMessage,
)
from app.ai.quota import ProviderQuotaExceeded
from app.ai.stream import (
    ModelAttemptTimeout,
    ModelIncrementTimeout,
    RunDeadlineExceeded,
    stream,
)
from app.ai.types import ModelSpec, ModelTimeouts, RetryPolicy
from app.model_config import ModelConfig


def _chunk(cid: str, choices: list, usage: dict | None = None) -> dict:
    body = {"id": cid, "object": "chat.completion.chunk", "created": 1, "model": "test", "choices": choices}
    return body if usage is None else {**body, "usage": usage}


_USAGE = {"prompt_tokens": 15, "completion_tokens": 6, "total_tokens": 21, "prompt_tokens_details": {"cached_tokens": 0}}
OPENAI_SUCCESS_CHUNKS = [
    _chunk("chatcmpl-1", [{"index": 0, "delta": {"role": "assistant", "content": "完成"}, "finish_reason": None}]),
    _chunk("chatcmpl-1", [{"index": 0, "delta": {}, "finish_reason": "stop"}]),
    _chunk("chatcmpl-1", [], _USAGE),
]
OPENAI_TOOL_CALL_CHUNKS = [
    _chunk("chatcmpl-tool", [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "slow", "arguments": ""}}]}, "finish_reason": None}]),
    _chunk("chatcmpl-tool", [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"text":"one"}'}}]}, "finish_reason": None}]),
    _chunk("chatcmpl-tool", [{"index": 0, "delta": {"tool_calls": [{"index": 1, "id": "call_2", "type": "function", "function": {"name": "slow", "arguments": ""}}]}, "finish_reason": None}]),
    _chunk("chatcmpl-tool", [{"index": 0, "delta": {"tool_calls": [{"index": 1, "function": {"arguments": '{"text":"two"}'}}]}, "finish_reason": None}]),
    _chunk("chatcmpl-tool", [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]),
    _chunk("chatcmpl-tool", [], _USAGE),
]
ANTHROPIC_SUCCESS_EVENTS = [
    ("message_start", {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-test", "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}),
    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "完成"}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 5}}),
    ("message_stop", {"type": "message_stop"}),
]
_ERROR_SPECS = {
    "transient_500": (500, "temporary", "server_error", "server_error", {}),
    "transient_500_wait": (500, "temporary", "server_error", "server_error", {"Retry-After": "5"}),
    "non_transient_500": (500, "bad request", "invalid_request_error", "invalid_request_error", {}),
    "auth_401": (401, "invalid key", "invalid_request_error", "invalid_api_key", {}),
    "permission_403": (403, "permission denied", "permission_error", "permission_denied", {}),
    "rate_429": (429, "slow down", "rate_limit_error", "rate_limit_exceeded", {"Retry-After": "0.1"}),
    "quota_429": (429, "quota exhausted", "insufficient_quota", "insufficient_quota", {}),
}


class ScriptedHttpServer:
    """本地可控真实端点：按场景返回 SSE、错误或延迟；只统计真实请求数。"""

    def __init__(self, scenario: str, protocol: str) -> None:
        self.scenario, self.protocol, self.requests = scenario, protocol, 0
        self.started, self.release, self._stop = Event(), Event(), Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.requests += 1
                outer.started.set()
                try:
                    outer.respond(self)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    self.close_connection = True

            def log_message(self, *_args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def _write_event(self, handler: BaseHTTPRequestHandler, name: str, data: dict) -> None:
        handler.wfile.write(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode())
        handler.wfile.flush()

    def _write_openai(self, handler, chunks) -> None:
        for chunk in chunks:
            handler.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
            handler.wfile.flush()
        handler.wfile.write(b"data: [DONE]\n\n")
        handler.wfile.flush()

    def respond(self, handler: BaseHTTPRequestHandler) -> None:
        if self.scenario == "fail_then_success":
            scenario = "success" if self.requests > 1 else "transient_500"
        elif self.scenario == "truncate_then_success" and self.requests > 1:
            scenario = "success"
        else:
            scenario = self.scenario
        if scenario in _ERROR_SPECS:
            self.respond_error(handler, scenario)
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        truncate = scenario in {"start_then_truncate", "truncate_then_success"}
        if truncate:
            # 承诺比实际发送更多的字节，然后提前关闭：读取以可重试传输错误结束。
            handler.send_header("Content-Length", "4096")
        handler.end_headers()
        if truncate:
            if self.protocol == "anthropic":
                self._write_event(handler, "message_start", ANTHROPIC_SUCCESS_EVENTS[0][1])
            handler.wfile.flush()
            return
        if scenario in {"stall", "delta_then_stall"}:
            if scenario == "delta_then_stall":
                if self.protocol == "anthropic":
                    for name, data in ANTHROPIC_SUCCESS_EVENTS[:3]:
                        self._write_event(handler, name, data)
                else:
                    chunk = _chunk("chatcmpl-1", [{"index": 0, "delta": {"role": "assistant", "content": "开始"}, "finish_reason": None}])
                    handler.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                    handler.wfile.flush()
            while not self._stop.wait(0.02):
                pass
            return
        if scenario == "partial_tool":
            chunk = _chunk("chatcmpl-1", [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "echo", "arguments": '{"text":'}}]}, "finish_reason": None}])
            handler.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
            handler.wfile.flush()
            return
        if scenario == "tool_calls":
            self._write_openai(handler, OPENAI_TOOL_CALL_CHUNKS)
            return
        if scenario == "heartbeat":
            while not self._stop.wait(0.02):
                try:
                    handler.wfile.write(b": heartbeat\n\n")
                    handler.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
            return
        if scenario == "start_then_close":
            if self.protocol == "anthropic":
                self._write_event(handler, "message_start", ANTHROPIC_SUCCESS_EVENTS[0][1])
            return
        if self.protocol == "anthropic":
            for name, data in ANTHROPIC_SUCCESS_EVENTS:
                self._write_event(handler, name, data)
        else:
            self._write_openai(handler, OPENAI_SUCCESS_CHUNKS)

    def respond_error(self, handler: BaseHTTPRequestHandler, scenario: str) -> None:
        status, message, err_type, code, headers = _ERROR_SPECS[scenario]
        err = {"message": message, "type": err_type, "code": code}
        body = {"type": "error", "error": err} if self.protocol == "anthropic" else {"error": err}
        payload = json.dumps(body, ensure_ascii=False).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(payload)
        handler.wfile.flush()

    def __enter__(self) -> "ScriptedHttpServer":
        self._thread.start()
        return self

    def __exit__(self, *_error) -> None:
        self._stop.set()
        self.release.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


def spec(protocol: str, base_url: str) -> ModelSpec:
    return ModelSpec(
        api="openai-completions" if protocol == "openai" else "anthropic-messages",
        provider="local",
        id="test" if protocol == "openai" else "claude-test",
        base_url=base_url,
        context_window=128000,
        max_tokens=16384,
    )


def context() -> dict:
    return {"messages": [UserMessage(role="user", content="hi", timestamp=0)]}


def options(*, budget: RequestBudget | None = None, control: RunControl | None = None, timeouts: ModelTimeouts | None = None, retry: RetryPolicy | None = None, recovery: bool = False, observation_factory=None) -> dict:
    return {
        "api_key": "test-key",
        "max_tokens": 64,
        "budget": budget,
        "deadline": control.deadline if control is not None else None,
        "signal": control.cancel if control is not None else None,
        "run_control": control,
        "timeouts": timeouts,
        "retry_policy": retry,
        "recovery": recovery,
        "observation_factory": observation_factory,
    }


def _timeouts(**overrides) -> ModelTimeouts:
    defaults = dict(http_connect_seconds=2, http_pool_seconds=1, http_write_seconds=2, http_read_seconds=5, first_increment_seconds=0.2, increment_interval_seconds=0.2, attempt_seconds=5)
    return ModelTimeouts(**{**defaults, **overrides})


def _preparation() -> CompactionPreparation:
    return CompactionPreparation(first_kept_entry_id="kept", messages_to_summarize=[UserMessage(role="user", content="历史" * 50, timestamp=0)], turn_prefix_messages=[], is_split_turn=False, tokens_before=0, previous_summary=None, attachments=[])


async def consume(response) -> AssistantMessage:
    async for _ in response:
        pass
    return await response.result()


FAST_TIMEOUTS = _timeouts()
SLOW_TIMEOUTS = _timeouts(first_increment_seconds=5, increment_interval_seconds=5, attempt_seconds=10)
FAST_RETRY = RetryPolicy(backoff_caps=(0.01, 0.02), max_wait_seconds=1, max_attempts=3)


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_first_increment_timeout(protocol: str) -> None:
    with ScriptedHttpServer("stall", protocol) as server:
        control, budget = RunControl(deadline=RunDeadline(seconds=5)), RequestBudget()
        response = stream(spec(protocol, server.base_url), context(), options(budget=budget, control=control, timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))
        with pytest.raises(ModelIncrementTimeout):
            asyncio.run(consume(response))
        assert server.requests == 1 and budget.used == 1 and budget.recovery_used == 0
        assert control.stop.reason == "model_timeout"
        assert response._source.ag_frame is None


def test_heartbeat_does_not_refresh_progress() -> None:
    with ScriptedHttpServer("heartbeat", "openai") as server:
        response = stream(spec("openai", server.base_url), context(), options(timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))
        with pytest.raises(ModelIncrementTimeout):
            asyncio.run(consume(response))
        assert server.requests == 1


def test_attempt_limit_not_extended_by_valid_increments(tmp_path) -> None:
    class DripServer(ScriptedHttpServer):
        def respond(self, handler) -> None:
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            for index in range(200):
                if self._stop.is_set():
                    return
                chunk = _chunk("chatcmpl-1", [{"index": 0, "delta": {"content": f"{index}"}, "finish_reason": None}])
                handler.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                handler.wfile.flush()
                time.sleep(0.02)

    with DripServer("drip", "openai") as server:
        timeouts = _timeouts(first_increment_seconds=1.0, increment_interval_seconds=1.0, attempt_seconds=1.0)
        response = stream(spec("openai", server.base_url), context(), options(timeouts=timeouts, retry=FAST_RETRY))
        with pytest.raises(ModelAttemptTimeout):
            asyncio.run(consume(response))
        assert server.requests == 1


def test_run_deadline_caps_model_wait() -> None:
    with ScriptedHttpServer("stall", "openai") as server:
        control = RunControl(deadline=RunDeadline(seconds=2.0))
        response = stream(spec("openai", server.base_url), context(), options(control=control, timeouts=SLOW_TIMEOUTS, retry=FAST_RETRY))
        with pytest.raises(RunDeadlineExceeded):
            asyncio.run(consume(response))
        assert server.requests == 1 and control.stop.reason == "run_timeout"


def test_http_read_timeout_at_progress_boundary_maps_to_model_timeout() -> None:
    # 生产默认读取超时与首增量期限同为 60s；读取超时赢得竞态时仍按 model_timeout 裁决。
    with ScriptedHttpServer("stall", "openai") as server:
        control = RunControl(deadline=RunDeadline(seconds=5))
        response = stream(spec("openai", server.base_url), context(), options(control=control, timeouts=_timeouts(http_read_seconds=0.5), retry=FAST_RETRY))
        with pytest.raises(ModelIncrementTimeout):
            asyncio.run(consume(response))
        assert server.requests == 1 and control.stop.reason == "model_timeout"


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_retry_before_public_start_success(protocol: str) -> None:
    with ScriptedHttpServer("fail_then_success", protocol) as server:
        budget = RequestBudget()
        message = asyncio.run(consume(stream(spec(protocol, server.base_url), context(), options(budget=budget, timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))))
        assert message.stop_reason == "stop" and message.usage is not None
        assert server.requests == 2 and budget.used == 2 and budget.recovery_used == 1


def test_public_start_closes_retry_window_without_text() -> None:
    with ScriptedHttpServer("start_then_close", "openai") as server:
        budget, seen = RequestBudget(), []
        response = stream(spec("openai", server.base_url), context(), options(budget=budget, timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))

        async def run() -> None:
            async for event in response:
                seen.append(event["type"])

        with pytest.raises(Exception):
            asyncio.run(run())
        assert seen == ["start"] and server.requests == 1 and budget.used == 1 and budget.recovery_used == 0


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_public_start_truncation_is_not_retried(protocol: str) -> None:
    with ScriptedHttpServer("start_then_truncate", protocol) as server:
        budget, seen = RequestBudget(), []
        response = stream(spec(protocol, server.base_url), context(), options(budget=budget, timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))

        async def run() -> None:
            async for event in response:
                seen.append(event["type"])

        with pytest.raises(BaseException):
            asyncio.run(run())
        assert seen == ["start"] and server.requests == 1 and budget.used == 1 and budget.recovery_used == 0


def test_retry_after_is_minimum_wait() -> None:
    with ScriptedHttpServer("rate_429", "openai") as server:
        start = time.monotonic()
        response = stream(spec("openai", server.base_url), context(), options(timeouts=FAST_TIMEOUTS, retry=RetryPolicy(backoff_caps=(0.0, 0.0), max_wait_seconds=1)))
        with pytest.raises(Exception):
            asyncio.run(consume(response))
        assert server.requests == 3 and time.monotonic() - start >= 0.2


def test_auth_error_not_retried() -> None:
    with ScriptedHttpServer("auth_401", "openai") as server:
        with pytest.raises(openai.AuthenticationError):
            asyncio.run(consume(stream(spec("openai", server.base_url), context(), options(timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))))
        assert server.requests == 1


def test_permission_denied_not_retried() -> None:
    with ScriptedHttpServer("permission_403", "openai") as server:
        with pytest.raises(openai.PermissionDeniedError):
            asyncio.run(consume(stream(spec("openai", server.base_url), context(), options(timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))))
        assert server.requests == 1


def test_budget_exhaustion_prevents_send() -> None:
    with ScriptedHttpServer("success", "openai") as server:
        budget = RequestBudget(limit=1)
        budget.reserve()
        with pytest.raises(ModelRequestLimitExceeded):
            asyncio.run(consume(stream(spec("openai", server.base_url), context(), options(budget=budget, timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))))
        assert server.requests == 0 and budget.used == 1


def test_recovery_budget_exhaustion_prevents_retry() -> None:
    with ScriptedHttpServer("fail_then_success", "openai") as server:
        budget = RequestBudget(limit=10, recovery_limit=0)
        with pytest.raises(RecoveryBudgetExhausted):
            asyncio.run(consume(stream(spec("openai", server.base_url), context(), options(budget=budget, timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))))
        assert server.requests == 1 and budget.used == 1


def test_failed_attempt_observation_preserved(tmp_path) -> None:
    observer = CacheObserver(session_id=str(uuid4()), run_id=str(uuid4()), directory=tmp_path)
    with ScriptedHttpServer("fail_then_success", "openai") as server:
        asyncio.run(consume(stream(spec("openai", server.base_url), context(), options(timeouts=FAST_TIMEOUTS, retry=FAST_RETRY, observation_factory=lambda: observer.start_call(NORMAL_CALL)))))
    records = read_observations(tmp_path)
    assert [r.call_index for r in records] == [1, 2]
    assert records[0].status == "failed" and records[0].input_tokens is None
    assert records[1].status == "stop" and records[1].input_tokens == 15


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_increment_interval_timeout(protocol: str) -> None:
    with ScriptedHttpServer("delta_then_stall", protocol) as server:
        with pytest.raises(ModelIncrementTimeout):
            asyncio.run(consume(stream(spec(protocol, server.base_url), context(), options(timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))))
        assert server.requests == 1


def test_quota_429_not_retried() -> None:
    with ScriptedHttpServer("quota_429", "openai") as server:
        with pytest.raises(ProviderQuotaExceeded):
            asyncio.run(consume(stream(spec("openai", server.base_url), context(), options(timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))))
        assert server.requests == 1


def test_backoff_cancel_stops_retry() -> None:
    signal = Event()
    with ScriptedHttpServer("transient_500_wait", "openai") as server:
        # Retry-After 固定为 5s，取消发生在等待期间，避免全抖动过短导致第二次请求。
        opts = {**options(timeouts=FAST_TIMEOUTS, retry=RetryPolicy(backoff_caps=(0.0,), max_wait_seconds=10)), "signal": signal}
        response = stream(spec("openai", server.base_url), context(), opts)

        def cancel_during_backoff() -> None:
            server.started.wait(2)
            time.sleep(0.1)
            signal.set()

        thread = Thread(target=cancel_during_backoff, daemon=True)
        thread.start()
        with pytest.raises(BaseException) as info:
            asyncio.run(consume(response))
        thread.join(1)
        assert type(info.value).__name__ == "CancelledError" and server.requests == 1


def test_partial_tool_arguments_do_not_reach_final_message() -> None:
    with ScriptedHttpServer("partial_tool", "openai") as server:
        seen, response = [], stream(spec("openai", server.base_url), context(), options(timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))

        async def run() -> None:
            async for event in response:
                seen.append(event["type"])

        with pytest.raises(Exception):
            asyncio.run(run())
        assert server.requests == 1 and "toolcall_delta" in seen
        assert "toolcall_end" not in seen and "done" not in seen


def test_normal_success_does_not_consume_recovery() -> None:
    with ScriptedHttpServer("success", "openai") as server:
        budget = RequestBudget()
        asyncio.run(consume(stream(spec("openai", server.base_url), context(), options(budget=budget, timeouts=FAST_TIMEOUTS, retry=FAST_RETRY))))
        assert budget.used == 1 and budget.recovery_used == 0


def test_recovery_resend_consumes_recovery_budget() -> None:
    with ScriptedHttpServer("success", "openai") as server:
        budget = RequestBudget()
        asyncio.run(consume(stream(spec("openai", server.base_url), context(), options(budget=budget, timeouts=FAST_TIMEOUTS, retry=FAST_RETRY, recovery=True))))
        assert budget.used == 1 and budget.recovery_used == 1


def test_threshold_summary_does_not_consume_recovery() -> None:
    with ScriptedHttpServer("success", "openai") as server:
        budget = RequestBudget()
        with compaction_scope("threshold"):
            asyncio.run(generate_compaction_summary(_preparation(), spec("openai", server.base_url), api_key="test-key", budget=budget))
        assert budget.used == 1 and budget.recovery_used == 0


@pytest.mark.parametrize("reason", ["threshold", "overflow"])
def test_summary_uses_run_deadline(reason: str) -> None:
    with ScriptedHttpServer("stall", "openai") as server:
        control = RunControl(deadline=RunDeadline(seconds=1.5))
        with compaction_scope(reason), pytest.raises(RunDeadlineExceeded):
            asyncio.run(generate_compaction_summary(_preparation(), spec("openai", server.base_url), api_key="test-key", budget=RequestBudget(), deadline=control.deadline, run_control=control))
        assert server.requests == 1 and control.stop.reason == "run_timeout"


@pytest.mark.parametrize("reason", ["threshold", "overflow"])
def test_normal_and_summary_share_run_deadline(reason: str) -> None:
    deadline = RunDeadline(seconds=2.0)
    control = RunControl(deadline=deadline)
    with ScriptedHttpServer("stall", "openai") as server:
        with pytest.raises(RunDeadlineExceeded):
            asyncio.run(consume(stream(spec("openai", server.base_url), context(), options(control=control, timeouts=SLOW_TIMEOUTS, retry=FAST_RETRY))))
        assert server.requests == 1
        with compaction_scope(reason), pytest.raises(RunDeadlineExceeded):
            asyncio.run(generate_compaction_summary(_preparation(), spec("openai", server.base_url), api_key="test-key", budget=RequestBudget(), deadline=deadline, run_control=control))
        assert server.requests == 1


def test_early_close_releases_source() -> None:
    with ScriptedHttpServer("stall", "openai") as server:
        response = stream(spec("openai", server.base_url), context(), options(timeouts=SLOW_TIMEOUTS, retry=FAST_RETRY))

        async def run() -> None:
            event = await response.__aiter__().__anext__()
            assert event["type"] == "start"
            await response.aclose()

        asyncio.run(run())
        assert response._source.ag_frame is None and server.requests == 1


def test_recovery_summary_consumes_recovery_budget() -> None:
    with ScriptedHttpServer("success", "openai") as server:
        budget = RequestBudget()
        with compaction_scope("overflow"):
            asyncio.run(generate_compaction_summary(_preparation(), spec("openai", server.base_url), api_key="test-key", budget=budget, run_control=RunControl(deadline=RunDeadline(seconds=5))))
        assert server.requests == 1 and budget.used == 1 and budget.recovery_used == 1


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
@pytest.mark.parametrize("reason", ["threshold", "overflow"])
def test_summary_truncation_recovers(protocol: str, reason: str) -> None:
    with ScriptedHttpServer("truncate_then_success", protocol) as server:
        budget, control = RequestBudget(), RunControl(deadline=RunDeadline(seconds=10))
        with compaction_scope(reason):
            result = asyncio.run(generate_compaction_summary(_preparation(), spec(protocol, server.base_url), api_key="test-key", budget=budget, deadline=control.deadline, run_control=control))
        assert result.summary == "完成" and server.requests == 2 and budget.used == 2
        assert budget.recovery_used == (2 if reason == "overflow" else 1)


class EchoArguments(BaseModel):
    text: str


def _wait_tracker(tracker: ToolExecutionTracker) -> None:
    for _ in range(100):
        if tracker.wait_all(0.05):
            break
    assert tracker.pending() == ()


def test_sync_tool_timeout_keeps_real_exit_evidence() -> None:
    release, started = Event(), []

    def slow(tool_call_id, params, signal, on_update):
        started.append(params.text)
        release.wait(5)
        return AgentToolResult([TextContent(type="text", text="released")])

    tool = AgentTool("slow", "slow", EchoArguments, slow, execution_mode="sequential")
    tracker, control = ToolExecutionTracker(), RunControl(deadline=RunDeadline(seconds=5))

    async def scenario() -> None:
        calls = [ToolCall(type="toolCall", id="c-1", name="slow", arguments={"text": "one"}), ToolCall(type="toolCall", id="c-2", name="slow", arguments={"text": "two"})]
        result = await run_tool_batch(calls, tools={"slow": tool}, declared={"slow": tool.definition()}, execution_mode="sequential", tracker=tracker, run_control=control, timeout=0.15)
        assert isinstance(result.failure, ToolExecutionTimeout) and started == ["one"]
        assert len(result.inflight) == 1 and not result.inflight[0].finished
        assert control.stop.reason == "tool_timeout"
        release.set()
        _wait_tracker(tracker)

    asyncio.run(scenario())


def test_async_tool_timeout_and_real_exit() -> None:
    started: list[str] = []

    async def slow(tool_call_id, params, signal, on_update):
        started.append(params.text)
        await asyncio.sleep(0.4)
        return AgentToolResult([TextContent(type="text", text="done")])

    tool, tracker = AgentTool("slow", "slow", EchoArguments, slow, execution_mode="sequential"), ToolExecutionTracker()

    async def scenario() -> None:
        result = await run_tool_batch([ToolCall(type="toolCall", id="c-1", name="slow", arguments={"text": "one"})], tools={"slow": tool}, declared={"slow": tool.definition()}, execution_mode="sequential", tracker=tracker, timeout=0.1)
        assert isinstance(result.failure, ToolExecutionTimeout) and started == ["one"]
        assert len(result.inflight) == 1 and not result.inflight[0].finished
        await asyncio.sleep(0.5)
        assert tracker.pending() == ()

    asyncio.run(scenario())


def test_cooperative_cancel_waits_for_real_exit() -> None:
    started = Event()

    def cooperative(tool_call_id, params, signal, on_update):
        started.set()
        assert signal.wait(2)
        return AgentToolResult([TextContent(type="text", text="stopped")])

    tool, signal = AgentTool("coop", "coop", EchoArguments, cooperative), Event()
    threaded = Thread(target=lambda: (started.wait(2), signal.set()), daemon=True)
    threaded.start()

    async def scenario() -> None:
        result = await run_tool_batch([ToolCall(type="toolCall", id="c-1", name="coop", arguments={"text": "x"})], tools={"coop": tool}, declared={"coop": tool.definition()}, signal=signal, timeout=5)
        assert result.failure is None and result.messages and result.messages[0].tool_call_id == "c-1"

    asyncio.run(scenario())
    threaded.join(1)


def test_tool_deadline_prevents_start() -> None:
    executed: list[str] = []

    def tool_fn(tool_call_id, params, signal, on_update):
        executed.append(params.text)
        return AgentToolResult([TextContent(type="text", text="ok")])

    tool, deadline = AgentTool("t", "t", EchoArguments, tool_fn), RunDeadline(seconds=0.01)
    time.sleep(0.03)

    async def scenario() -> None:
        result = await run_tool_batch([ToolCall(type="toolCall", id="c-1", name="t", arguments={"text": "x"})], tools={"t": tool}, declared={"t": tool.definition()}, deadline=deadline)
        assert isinstance(result.failure, ToolExecutionTimeout) and executed == []

    asyncio.run(scenario())


def test_parallel_timeout_then_credential_prefers_credential() -> None:
    release, started = Event(), []

    def slow(tool_call_id, params, signal, on_update):
        started.append(params.text)
        release.wait(5)
        return AgentToolResult([TextContent(type="text", text="slow done")])

    async def leak(tool_call_id, params, signal, on_update):
        started.append(params.text)
        await asyncio.sleep(0.25)
        return AgentToolResult([TextContent(type="text", text="SECRET token")])

    tools = {"slow": AgentTool("slow", "slow", EchoArguments, slow), "leak": AgentTool("leak", "leak", EchoArguments, leak)}
    declared = {name: tool.definition() for name, tool in tools.items()}
    signal, tracker = Event(), ToolExecutionTracker()

    async def scenario() -> None:
        calls = [ToolCall(type="toolCall", id="c-1", name="slow", arguments={"text": "slow"}), ToolCall(type="toolCall", id="c-2", name="leak", arguments={"text": "leak"})]
        result = await run_tool_batch(calls, tools=tools, declared=declared, execution_mode="parallel", signal=signal, tracker=tracker, timeout=0.15, contains_credentials=lambda text: "SECRET" in text)
        assert isinstance(result.failure, CredentialDetectedError) and set(started) == {"slow", "leak"}
        release.set()
        _wait_tracker(tracker)

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_agent_loop_tool_timeout_stops_next_tool() -> None:
    started: list[str] = []

    def slow(tool_call_id, params, signal, on_update):
        started.append(params.text)
        signal.wait(5)
        return AgentToolResult([TextContent(type="text", text="done")])

    tool, signal = AgentTool("slow", "slow", EchoArguments, slow, execution_mode="sequential"), Event()
    control, tracker = RunControl(deadline=RunDeadline(seconds=5), cancel=signal), ToolExecutionTracker()

    with ScriptedHttpServer("tool_calls", "openai") as server:
        config = AgentLoopConfig(
            model=ModelConfig(api="openai-completions", base_url=server.base_url, model="test", provider="local", api_key="test-key"),
            model_spec=spec("openai", server.base_url),
            max_turns=4,
            request_budget=RequestBudget(),
            run_control=control,
            tool_tracker=tracker,
            tool_timeout_seconds=0.15,
        )
        system = SystemMessage(role="system", content="", tools_added=[tool.definition()], timestamp=0)

        async def emit(_event) -> None:
            return None

        async def scenario() -> None:
            with pytest.raises(ToolExecutionTimeout):
                await run_agent_loop([UserMessage(role="user", content="go", timestamp=0)], {"messages": [system], "tools": {"slow": tool}}, config, emit, signal=signal)
            assert started == ["one"] and server.requests == 1 and control.stop.reason == "tool_timeout"
            _wait_tracker(tracker)

        asyncio.run(scenario())
