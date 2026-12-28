import asyncio
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from app.agent.agent_loop import extract_skill_name, run_agent_loop
from app.agent.budget import RequestBudget
from app.agent.cloud_trace import _server_attributes
from app.agent.config import AgentLoopConfig
from app.agent.telemetry import (
    AgentRunAttributes,
    RunTrace,
    SpanRecord,
    open_trace_store,
    uuid4_canonical,
    uuid4_hex,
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
from app.model_config import ModelConfig


class _ReadArgs(BaseModel):
    path: str


class _LookupArgs(BaseModel):
    query: str


def _assistant(content: list, stop_reason: str) -> AssistantMessage:
    return AssistantMessage(
        role="assistant",
        content=content,
        api="openai-completions",
        provider="local",
        model="test-model",
        usage=Usage(input=10, output=5, cache_read=0, cache_write=0, total_tokens=15),
        stop_reason=stop_reason,
        timestamp=1,
    )


def _scripted_stream(replies: list[AssistantMessage]):
    idx = 0

    def stream_fn(_spec, _llm_context, _options) -> AssistantResponse:
        nonlocal idx
        final = replies[idx]
        idx += 1

        async def events():
            yield {"type": "start", "partial": _assistant([], "pending")}
            yield {"type": "done", "reason": final.stop_reason, "message": final}

        return AssistantResponse(events())

    return stream_fn


def _loop_config(trace_span) -> AgentLoopConfig:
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
        max_turns=8,
        request_budget=RequestBudget(limit=20),
        trace_span=trace_span,
    )


async def _noop_emit(_event) -> None:
    return None


@pytest.mark.parametrize(
    ("tool_name", "args", "expected"),
    [
        ("read", {"path": "skills/training-theory/SKILL.md"}, "training-theory"),
        ("read", {"path": r"skills\training-theory\SKILL.md"}, "training-theory"),
        ("read", {"path": "./skills/mobility/SKILL.md"}, "mobility"),
        ("read", {"path": "skills/training-theory/./SKILL.md"}, "training-theory"),
        ("read", {"path": "skills/training-theory/SKILL.md", "offset": 1, "limit": 50}, "training-theory"),
        ("read", {"path": "skills/training-theory/references/progression.md"}, None),
        ("read", {"path": "skills/training-theory/skill.md"}, None),
        ("read", {"path": "skills/../training-theory/SKILL.md"}, None),
        ("read", {"path": "/skills/training-theory/SKILL.md"}, None),
        ("read", {"path": "C:/skills/training-theory/SKILL.md"}, None),
        ("read", {"path": "backend/skills/training-theory/SKILL.md"}, None),
        ("read", {"path": "sessions/abc/workspace/SKILL.md"}, None),
        ("read", {"path": ""}, None),
        ("read", {"path": 123}, None),
        ("read", {}, None),
        ("write", {"path": "skills/training-theory/SKILL.md"}, None),
        ("search_actions", {"path": "skills/training-theory/SKILL.md"}, None),
    ],
)
def test_extract_skill_name(tool_name, args, expected):
    assert extract_skill_name(tool_name, args) == expected


def test_agent_run_attributes_strict_validation():
    parsed = AgentRunAttributes.model_validate(
        {"first_tool_name": "read", "skills_read": ["training-theory"], "tool_error_count": 2}
    )
    assert parsed.first_tool_name == "read"
    assert parsed.skills_read == ["training-theory"]
    assert parsed.tool_error_count == 2

    empty = AgentRunAttributes.model_validate({"skills_read": [], "tool_error_count": 0})
    assert empty.first_tool_name is None
    assert empty.skills_read == []
    assert empty.tool_error_count == 0

    for bad in (
        {"first_tool_name": ""},
        {"skills_read": [""]},
        {"tool_error_count": -1},
        {"unexpected": "x"},
    ):
        with pytest.raises(ValidationError):
            AgentRunAttributes.model_validate(bad)


def test_agent_loop_records_no_tool_routing_telemetry():
    trace = RunTrace(
        session_id=uuid4_canonical(),
        operation_id=uuid4_canonical(),
        run_id=uuid4_canonical(),
        trace_id=uuid4_hex(),
    )
    replies = [_assistant([TextContent(type="text", text="ok")], "stop")]

    async def run():
        async def op(root):
            await run_agent_loop(
                [UserMessage(role="user", content="hi", timestamp=1)],
                {"messages": [], "tools": {}},
                _loop_config(root),
                _noop_emit,
                stream_fn=_scripted_stream(replies),
            )

        await trace.start_span("agent_run", {}, op)

    asyncio.run(run())
    root = next(r for r in trace.records() if r.name.value == "agent_run")
    assert "first_tool_name" not in root.attributes
    assert root.attributes["skills_read"] == []
    assert root.attributes["tool_error_count"] == 0


def test_agent_loop_records_routing_skills_errors_and_sqlite_roundtrip(tmp_path):
    def exec_read(_id: str, args: _ReadArgs, _signal, _update) -> AgentToolResult:
        if "denied" in args.path:
            return AgentToolResult([TextContent(type="text", text="denied")], is_error=True)
        return AgentToolResult([TextContent(type="text", text="content")], is_error=False)

    def exec_lookup(_id: str, args: _LookupArgs, _signal, _update) -> AgentToolResult:
        if args.query == "boom":
            return AgentToolResult([TextContent(type="text", text="failed")], is_error=True)
        return AgentToolResult([TextContent(type="text", text="found")], is_error=False)

    tools = {
        "read": AgentTool(name="read", description="read file", arguments=_ReadArgs, execute=exec_read),
        "lookup": AgentTool(name="lookup", description="lookup item", arguments=_LookupArgs, execute=exec_lookup),
    }
    system = SystemMessage(role="system", content="sys", tools_added=[t.definition() for t in tools.values()], timestamp=1)
    replies = [
        _assistant(
            [
                ToolCall(type="toolCall", id="c1", name="lookup", arguments={"query": "bench"}),
                ToolCall(type="toolCall", id="c2", name="read", arguments={"path": "skills/training-theory/SKILL.md"}),
                ToolCall(type="toolCall", id="c3", name="read", arguments={"path": "skills/training-theory/references/progression.md"}),
                ToolCall(type="toolCall", id="c4", name="read", arguments={"path": "skills/denied/SKILL.md"}),
            ],
            "toolUse",
        ),
        _assistant(
            [
                ToolCall(type="toolCall", id="c5", name="read", arguments={"path": "skills/training-theory/SKILL.md"}),
                ToolCall(type="toolCall", id="c6", name="read", arguments={"path": r"skills\mobility\SKILL.md"}),
                ToolCall(type="toolCall", id="c7", name="lookup", arguments={"query": "boom"}),
            ],
            "toolUse",
        ),
        _assistant([TextContent(type="text", text="done")], "stop"),
    ]
    trace = RunTrace(
        session_id=uuid4_canonical(),
        operation_id=uuid4_canonical(),
        run_id=uuid4_canonical(),
        trace_id=uuid4_hex(),
    )

    async def run():
        async def op(root):
            await run_agent_loop(
                [UserMessage(role="user", content="plan", timestamp=1)],
                {"messages": [system], "tools": tools},
                _loop_config(root),
                _noop_emit,
                stream_fn=_scripted_stream(replies),
            )

        await trace.start_span("agent_run", {}, op)
        store = await open_trace_store(tmp_path / "trace.db")
        try:
            records = trace.records()
            await store.save(records)
            loaded = await store.read_trace(trace.trace_id)
        finally:
            await store.close()
        return loaded

    loaded = asyncio.run(run())
    root = next(r for r in loaded if r.name.value == "agent_run")
    assert root.attributes["first_tool_name"] == "lookup"
    assert root.attributes["skills_read"] == ["training-theory", "mobility"]
    assert root.attributes["tool_error_count"] == 2

    exported = _server_attributes(
        root,
        environment="development",
        release="test",
        metadata={"fit.source": "chat"},
    )
    assert exported["fit.first_tool_name"] == "lookup"
    assert exported["fit.skills_read"] == '["training-theory", "mobility"]'
    assert exported["fit.tool_error_count"] == 2

    no_tool_root = SpanRecord(
        trace_id=uuid4_hex(),
        span_id=1,
        parent_span_id=None,
        session_id=str(uuid4()),
        run_id=str(uuid4()),
        operation_id=str(uuid4()),
        name="agent_run",
        started_at=100,
        finished_at=200,
        duration_ms=100.0,
        status="completed",
        error_code=None,
        attributes={"skills_read": [], "tool_error_count": 0},
    )
    no_tool_exported = _server_attributes(
        no_tool_root,
        environment="development",
        release=None,
        metadata={"fit.source": "chat"},
    )
    assert "fit.first_tool_name" not in no_tool_exported
    assert no_tool_exported["fit.skills_read"] == "[]"
    assert no_tool_exported["fit.tool_error_count"] == 0
