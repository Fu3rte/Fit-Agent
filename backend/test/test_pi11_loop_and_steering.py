from __future__ import annotations

import asyncio
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel

from app.agent.agent_loop import run_agent_loop
from app.agent.budget import RequestBudget
from app.agent.config import AgentLoopConfig
from app.agent.prompts import (
    SYSTEM_PROMPT_SECTIONS,
    build_system_prompt,
    build_system_prompt_sections,
)
from app.agent.tool import AgentTool, AgentToolResult
from app.ai.messages import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    ToolCall,
    Usage,
    UserMessage,
)
from app.ai.stream import AssistantResponse
from app.ai.types import ModelSpec
from app.application.session import execution as session_execution
from app.application.session.runtime import RunState
from app.domain.session.attachments import AttachmentMetadata
from app.domain.session.models import SessionMessageEntry
from app.model_config import ModelConfig

SESSION_ID = "00000000-0000-0000-0000-000000000001"
REPO_ROOT = Path(__file__).resolve().parents[2]


class _LookupArgs(BaseModel):
    query: str
    limit: int = 1


def _assistant(content: list, stop_reason: str) -> AssistantMessage:
    return AssistantMessage(
        role="assistant",
        content=content,
        api="openai-completions",
        provider="local",
        model="test-model",
        usage=Usage(input=10, output=5, cache_read=8, cache_write=0, total_tokens=15),
        stop_reason=stop_reason,
        timestamp=1,
    )


def _scripted_stream(replies: list[AssistantMessage], calls: list[int]):
    idx = 0

    def stream_fn(_spec, _llm_context, _options) -> AssistantResponse:
        nonlocal idx
        calls.append(idx)
        final = replies[idx]
        idx += 1

        async def events():
            partial = _assistant([], "pending")
            yield {"type": "start", "partial": partial}
            yield {"type": "done", "reason": final.stop_reason, "message": final}

        return AssistantResponse(events())

    return stream_fn


def _loop_config(*, max_turns: int = 12, threshold: int | None = 3) -> AgentLoopConfig:
    return AgentLoopConfig(
        model=ModelConfig(
            api="openai-completions",
            base_url="http://127.0.0.1:1/v1",
            model="test-model",
            provider="local",
            api_key="test-key",
        ),
        model_spec=ModelSpec(
            id="test-model",
            api="openai-completions",
            provider="local",
            base_url="http://127.0.0.1:1/v1",
            context_window=16384,
            max_tokens=1024,
        ),
        max_turns=max_turns,
        request_budget=RequestBudget(limit=100),
        max_consecutive_tool_errors=threshold,
    )


def _make_tools(outcomes: list[str], calls: list[tuple[str, str, int]]) -> dict[str, AgentTool]:
    def make_exec(tool_name: str):
        def execute(_id: str, args: _LookupArgs, _signal, _update) -> AgentToolResult:
            outcome = outcomes[len(calls)] if len(calls) < len(outcomes) else "ok"
            calls.append((tool_name, args.query, args.limit))
            return AgentToolResult([TextContent(type="text", text=outcome)], is_error=outcome == "error")

        return execute

    return {
        name: AgentTool(name=name, description=f"{name} tool", arguments=_LookupArgs, execute=make_exec(name))
        for name in ("lookup_item", "other_tool")
    }


def _tool_turn(call_id: str, tool_name: str, args: dict) -> AssistantMessage:
    return _assistant([ToolCall(type="toolCall", id=call_id, name=tool_name, arguments=args)], "toolUse")


async def _noop_emit(_event) -> None:
    return None


def _attachment() -> AttachmentMetadata:
    att_id = str(uuid4())
    return AttachmentMetadata(
        attachment_id=att_id,
        session_id=SESSION_ID,
        file_name="plan.md",
        size_bytes=12,
        storage_ref=f"tmp/sessions/{SESSION_ID}/attachments/{att_id}.md",
        created_at=1,
    )


def _user_entry(entry_id: str, text: str, attachments: list[AttachmentMetadata]) -> SessionMessageEntry:
    return SessionMessageEntry(
        session_id=SESSION_ID,
        id=entry_id,
        parent_id=None,
        run_id=None,
        type="message",
        messages=[UserMessage(role="user", content=text, timestamp=1_700_000_000_000)],
        attachments=attachments,
        created_at=1_700_000_000_000,
    )


def _run_execute_harness(monkeypatch, loop_messages: list, on_steering_texts: list[list[UserMessage]] | None = None):
    entries_by_id = {
        "entry-initial": _user_entry("entry-initial", "原始请求", []),
        "entry-steering": _user_entry("entry-steering", "steering", [_attachment()]),
    }

    class _FakeQueries:
        async def get_entry(self, _sid, entry_id):
            return entries_by_id[entry_id]

    class _FakeCoordinator:
        async def consume(self, _run_id, _messages):
            return "entry-steering"

    class _FakeEvents:
        async def emit(self, _event):
            return None

        def tool_update(self, _id, _name, _result):
            return None

        def custom_message(self, _entry):
            return None

    appended_parents: list[str] = []
    request_entry_ids: list[str] = []
    business_dates: list[str] = []
    class _FakeEntries:
        async def append_entry(self, entry, credentials=()):
            appended_parents.append(entry.parent_id)
            return SimpleNamespace(credential_detected=False)

    async def _fake_run_agent_loop(_prompts, _context, config, **_kwargs):
        if on_steering_texts is not None:
            for batch in on_steering_texts:
                await config.on_steering_consumed(batch)
                config.bind_tools("probe")
                await config.save_message(str(uuid4()), _assistant([TextContent(type="text", text="ok")], "stop"))
        return loop_messages

    def _run_coro(coro, _loop):
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro)

    def _fake_bind(_business, ctx, *_args, **_kwargs):
        request_entry_ids.append(ctx.request_entry_id)
        business_dates.append(ctx.business_date)
        return {}

    monkeypatch.setattr(session_execution.asyncio, "run_coroutine_threadsafe", _run_coro)
    monkeypatch.setattr(session_execution, "run_agent_loop", _fake_run_agent_loop)
    monkeypatch.setattr(session_execution, "bind_business_tools", _fake_bind)
    monkeypatch.setattr(
        session_execution,
        "resolve_model_spec",
        lambda _m: SimpleNamespace(id="test", context_window=100_000, max_tokens=4096),
    )
    state = RunState(
        UUID(SESSION_ID),
        create_output=lambda _rid, _ctrl: SimpleNamespace(publish=lambda *_: True, publish_terminal=lambda *_: None, close_normal=lambda: None),
    )
    state.coordinator = _FakeCoordinator()
    run = SimpleNamespace(id="run-1", request_entry_id="entry-initial")
    business = SimpleNamespace(
        profile=SimpleNamespace(),
        workouts=SimpleNamespace(),
        plans=SimpleNamespace(),
        proposals=SimpleNamespace(),
    )

    result = session_execution.execute(
        run=run,
        session_id=SESSION_ID,
        branch=[UserMessage(role="user", content="原始请求", timestamp=1)],
        tools={},
        state=state,
        queries=_FakeQueries(),
        entries=_FakeEntries(),
        business=business,
        loop=SimpleNamespace(),
        model=SimpleNamespace(id="test"),
        secrets=(),
        root=SimpleNamespace(set_attributes=lambda _attrs: None),
        create_events=lambda _guard, _parents: _FakeEvents(),
    )
    return result, request_entry_ids, appended_parents


def test_execute_raises_runtime_error_without_stop_message(monkeypatch):
    no_stop = [
        UserMessage(role="user", content="q", timestamp=1),
        _assistant([ToolCall(type="toolCall", id="c1", name="x", arguments={})], "toolUse"),
    ]
    with pytest.raises(RuntimeError, match="未返回 stop") as exc_info:
        _run_execute_harness(monkeypatch, no_stop)
    assert not isinstance(exc_info.value, StopIteration)


def test_execute_returns_stop_reason_when_present(monkeypatch):
    result, _, _ = _run_execute_harness(monkeypatch, [_assistant([TextContent(type="text", text="完成")], "stop")])
    assert result == "stop"


@pytest.mark.parametrize(
    ("steering_text", "expected_request_after"),
    [
        ("", "entry-initial"),
        ("   \n\t ", "entry-initial"),
        ("帮我按这个调整", "entry-steering"),
    ],
)
def test_steering_only_updates_request_anchor_with_nonempty_text(monkeypatch, steering_text, expected_request_after):
    msg = UserMessage(role="user", content=steering_text, timestamp=2)
    result, req_ids, parents = _run_execute_harness(
        monkeypatch,
        [_assistant([TextContent(type="text", text="done")], "stop")],
        on_steering_texts=[[msg]],
    )
    assert result == "stop"
    assert req_ids[0] == "entry-initial"
    assert req_ids[-1] == expected_request_after
    assert parents == ["entry-steering"]


def test_steering_batch_with_text_and_pure_attachment_updates_request_anchor(monkeypatch):
    batch = [
        UserMessage(role="user", content="   ", timestamp=2),
        UserMessage(role="user", content=[TextContent(type="text", text="附带文字")], timestamp=3),
    ]
    _, req_ids, parents = _run_execute_harness(
        monkeypatch,
        [_assistant([TextContent(type="text", text="done")], "stop")],
        on_steering_texts=[batch],
    )
    assert req_ids[-1] == "entry-steering"
    assert parents == ["entry-steering"]


def test_consecutive_identical_tool_errors_trip_circuit_breaker():
    args = {"query": "深蹲", "limit": 2}
    outcomes = ["error"] * 3
    calls: list[tuple[str, str, int]] = []
    model_calls: list[int] = []
    replies = [
        _tool_turn("c1", "lookup_item", dict(args)),
        _tool_turn("c2", "lookup_item", dict(args)),
        _tool_turn("c3", "lookup_item", dict(args)),
        _assistant([TextContent(type="text", text="不应到达")], "stop"),
    ]
    tools = _make_tools(outcomes, calls)
    system = SystemMessage(role="system", content="sys", tools_added=[t.definition() for t in tools.values()], timestamp=1)

    with pytest.raises(RuntimeError, match="lookup_item 使用相同参数连续失败 3 次，已熔断停止"):
        asyncio.run(
            run_agent_loop(
                [UserMessage(role="user", content="go", timestamp=2)],
                {"messages": [system], "tools": tools},
                _loop_config(max_turns=20),
                _noop_emit,
                stream_fn=_scripted_stream(replies, model_calls),
            )
        )
    assert len(calls) == 3
    assert len(model_calls) == 3


@pytest.mark.parametrize("threshold", [0, None, -1])
def test_circuit_breaker_can_be_disabled(threshold):
    args = {"query": "深蹲", "limit": 2}
    calls: list[tuple[str, str, int]] = []
    model_calls: list[int] = []
    outcomes = ["error"] * 5 + ["ok"]
    replies = [_tool_turn(f"c{i}", "lookup_item", dict(args)) for i in range(5)] + [
        _assistant([TextContent(type="text", text="完成")], "stop")
    ]
    tools = _make_tools(outcomes, calls)
    system = SystemMessage(role="system", content="sys", tools_added=[t.definition() for t in tools.values()], timestamp=1)
    result = asyncio.run(
        run_agent_loop(
            [UserMessage(role="user", content="go", timestamp=2)],
            {"messages": [system], "tools": tools},
            _loop_config(max_turns=20, threshold=threshold),
            _noop_emit,
            stream_fn=_scripted_stream(replies, model_calls),
        )
    )
    assert result[-1].stop_reason == "stop"
    assert len(calls) == 5


def test_canonical_arguments_key_order_is_ignored_for_fingerprint():
    calls: list[tuple[str, str, int]] = []
    model_calls: list[int] = []
    outcomes = ["error"] * 3
    replies = [
        _tool_turn("c1", "lookup_item", {"query": "深蹲", "limit": 2}),
        _tool_turn("c2", "lookup_item", {"limit": 2, "query": "深蹲"}),
        _tool_turn("c3", "lookup_item", {"limit": 2, "query": "深蹲"}),
    ]
    tools = _make_tools(outcomes, calls)
    system = SystemMessage(role="system", content="sys", tools_added=[t.definition() for t in tools.values()], timestamp=1)
    with pytest.raises(RuntimeError, match="连续失败 3 次"):
        asyncio.run(
            run_agent_loop(
                [UserMessage(role="user", content="go", timestamp=2)],
                {"messages": [system], "tools": tools},
                _loop_config(max_turns=20),
                _noop_emit,
                stream_fn=_scripted_stream(replies, model_calls),
            )
        )


def _reference_breaker_trips(steps: list[tuple[str, str, int, str]], threshold: int = 3) -> int | None:
    last_fp = None
    streak = 0
    for idx, (tool_name, query, limit, outcome) in enumerate(steps, 1):
        fp = (tool_name, f'{{"limit":{limit},"query":"{query}"}}')
        if outcome == "ok":
            last_fp, streak = None, 0
        else:
            streak = streak + 1 if fp == last_fp else 1
            last_fp = fp
            if streak >= threshold:
                return idx
    return None


def test_circuit_breaker_reset_property_over_random_sequences():
    rng = random.Random(20261224)
    alphabet = [
        ("lookup_item", "深蹲", 2, "error"),
        ("lookup_item", "深蹲", 2, "error"),
        ("lookup_item", "深蹲", 3, "error"),
        ("lookup_item", "硬拉", 2, "error"),
        ("other_tool", "深蹲", 2, "error"),
        ("lookup_item", "深蹲", 2, "ok"),
    ]
    for case_idx in range(150):
        seq_len = rng.randint(5, 9)
        steps = [rng.choice(alphabet) for _ in range(seq_len)]
        expected_trip_at = _reference_breaker_trips(steps)
        calls: list[tuple[str, str, int]] = []
        outcomes = [s[3] for s in steps] + ["ok"] * (seq_len + 2)
        replies = [
            _tool_turn(f"c{i}", name, {"query": q, "limit": lim})
            for i, (name, q, lim, _outcome) in enumerate(steps)
        ] + [_assistant([TextContent(type="text", text="完成")], "stop")]
        tools = _make_tools(outcomes, calls)
        system = SystemMessage(
            role="system",
            content="sys",
            tools_added=[t.definition() for t in tools.values()],
            timestamp=1,
        )

        def run_case():
            return asyncio.run(
                run_agent_loop(
                    [UserMessage(role="user", content="go", timestamp=2)],
                    {"messages": [system], "tools": tools},
                    _loop_config(max_turns=30),
                    _noop_emit,
                    stream_fn=_scripted_stream(replies, []),
                )
            )

        if expected_trip_at is not None:
            with pytest.raises(RuntimeError, match="连续失败 3 次"):
                run_case()
            assert len(calls) == expected_trip_at, f"case {case_idx}: {steps}"
        else:
            result = run_case()
            assert result[-1].stop_reason == "stop"
            assert len(calls) == len(steps)


def test_circuit_breaker_batch_persistence_property_over_random_batches():
    rng = random.Random(20261224)
    for case_idx in range(80):
        threshold = rng.randint(2, 4)
        n_turns = rng.randint(2, 5)
        batches = [[rng.choice([1, 2]) for _ in range(rng.randint(1, 5))] for _ in range(n_turns)]

        last_fp, streak = None, 0
        trip_turn, trip_msg = None, None
        for t_idx, limits in enumerate(batches):
            for limit in limits:
                fp = ("lookup_item", f'{{"limit":{limit},"query":"深蹲"}}')
                if limit == 1:
                    last_fp, streak = None, 0
                else:
                    streak = streak + 1 if fp == last_fp else 1
                    last_fp = fp
                    if streak >= threshold and trip_turn is None:
                        trip_turn = t_idx
                        trip_msg = f"工具 lookup_item 使用相同参数连续失败 {streak} 次，已熔断停止"

        executed_turns = batches[: trip_turn + 1] if trip_turn is not None else batches
        expected_tool_call_ids = {
            f"c{t}_{i}" for t in range(len(executed_turns)) for i in range(len(executed_turns[t]))
        }

        def execute(_id: str, args: _LookupArgs, _signal, _update) -> AgentToolResult:
            is_err = args.limit == 2
            return AgentToolResult([TextContent(type="text", text="err" if is_err else "ok")], is_error=is_err)

        tool = AgentTool(name="lookup_item", description="lookup", arguments=_LookupArgs, execute=execute)
        tools = {"lookup_item": tool}
        system = SystemMessage(role="system", content="sys", tools_added=[tool.definition()], timestamp=1)
        replies = [
            _assistant(
                [
                    ToolCall(type="toolCall", id=f"c{t}_{i}", name="lookup_item", arguments={"query": "深蹲", "limit": lim})
                    for i, lim in enumerate(limits)
                ],
                "toolUse",
            )
            for t, limits in enumerate(batches)
        ] + [_assistant([TextContent(type="text", text="done")], "stop")]

        saved: list = []
        emitted: list[dict] = []

        async def save_message(_node_id: str, msg) -> None:
            saved.append(msg)

        async def emit(event: dict) -> None:
            emitted.append(event)

        cfg = _loop_config(max_turns=30, threshold=threshold)
        cfg.save_message = save_message
        ctx = {"messages": [system], "tools": tools}

        def run_case():
            return asyncio.run(
                run_agent_loop(
                    [UserMessage(role="user", content="go", timestamp=2)],
                    ctx,
                    cfg,
                    emit,
                    stream_fn=_scripted_stream(replies, []),
                )
            )

        if trip_msg is not None:
            with pytest.raises(RuntimeError, match=trip_msg):
                run_case()
        else:
            run_case()

        saved_results = [m for m in saved if getattr(m, "tool_call_id", None) is not None]
        saved_call_ids = [m.tool_call_id for m in saved_results]
        emitted_result_ids = [e["tool_call_id"] for e in emitted if e["type"] == "tool_result"]
        saved_assistant_call_ids = {
            b.id
            for m in saved
            if isinstance(m, AssistantMessage)
            for b in m.content
            if isinstance(b, ToolCall)
        }
        case_info = f"case {case_idx}: batches={batches}, threshold={threshold}"
        assert set(saved_call_ids) == expected_tool_call_ids, case_info
        assert len(saved_call_ids) == len(expected_tool_call_ids), case_info
        assert sorted(emitted_result_ids) == sorted(saved_call_ids), case_info
        if trip_turn is not None:
            assert saved_assistant_call_ids == expected_tool_call_ids, case_info


def test_prompts_regenerate_rules_align_with_service_rejection():
    service_src = (REPO_ROOT / "backend/app/application/session/service.py").read_text(encoding="utf-8")
    assert "target.confirmation is not None" in service_src
    assert "结构化确认节点不支持模型重新生成" in service_src

    sections = build_system_prompt_sections()
    assert tuple(sections.keys()) == (*SYSTEM_PROMPT_SECTIONS.keys(), "skills_catalog")
    checks = {
        "profile_and_confirmation": "get_profile_update_status",
        "workout_tools": "get_workout_save_status",
        "plan_generation": "get_plan_save_status",
    }
    for key, status_tool in checks.items():
        text = sections[key]
        assert "重新生成已保存" not in text
        assert "重新生成保存回复" not in text
        assert "结构化确认节点不支持模型重新生成" in text
        assert status_tool in text

    assert build_system_prompt() == "\n\n".join(build_system_prompt_sections().values())
    assert tuple(SYSTEM_PROMPT_SECTIONS.keys()) == tuple(k for k in sections if k != "skills_catalog")
