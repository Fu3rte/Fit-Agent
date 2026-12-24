from __future__ import annotations

import asyncio
from copy import deepcopy
from uuid import uuid4

import pytest
from pydantic import BaseModel, Field

from app.agent.agent_loop import run_agent_loop, stream_assistant_response
from app.agent.budget import RequestBudget
from app.agent.config import AgentLoopConfig
from app.agent.telemetry import TraceSpan
from app.agent.tool import (
    AgentTool,
    AgentToolResult,
    PreparedToolCall,
    prepare_tool_call,
)
from app.ai.context import get_current_tools
from app.ai.messages import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    Tool,
    ToolCall,
    Usage,
    UserMessage,
)
from app.ai.stream import AssistantResponse
from app.ai.types import ModelSpec
from app.application.session.service import SessionService
from app.domain.session.models import SendCommand, SendRequest
from app.infrastructure.persistence.sqlite.database import open_database
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository
from app.model_config import ModelConfig
from test.regression_support import temporary_root


class LookupArgs(BaseModel):
    query: str = Field(min_length=1)
    limit: int = Field(default=5, ge=1, le=20)


def _make_tool(description: str = "当前版本工具说明") -> AgentTool:
    def execute(_call_id: str, params: LookupArgs, _signal, _on_update) -> AgentToolResult:
        return AgentToolResult([TextContent(type="text", text=f"{params.query}:{params.limit}")])

    return AgentTool(name="lookup_item", description=description, arguments=LookupArgs, execute=execute)


def _make_config() -> AgentLoopConfig:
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
        max_turns=4,
        request_budget=RequestBudget(),
    )


def _make_assistant_message(content: list, stop_reason: str) -> AssistantMessage:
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


def _scripted_stream(replies: list[AssistantMessage], captured: list[list]):
    idx = 0

    def stream_fn(_spec, llm_context, _options) -> AssistantResponse:
        nonlocal idx
        captured.append(deepcopy(llm_context["messages"]))
        final = replies[idx]
        idx += 1

        async def events():
            partial = _make_assistant_message([], "pending")
            yield {"type": "start", "partial": partial}
            yield {"type": "done", "reason": final.stop_reason, "message": final}

        return AssistantResponse(events())

    return stream_fn


async def _noop_emit(_event) -> None:
    return None


@pytest.mark.parametrize(
    "old_description",
    [
        "",
        "旧版本说明（英文 legacy prose）",
        "第一行说明\n第二行补充说明\n示例：{\"query\": \"深蹲\"}",
        "超长说明" * 200,
    ],
    ids=["empty", "legacy_en", "multiline_json", "long_text"],
)
def test_stream_and_prepare_allow_description_drift_with_same_schema(old_description: str) -> None:
    tool = _make_tool(description="新版本工具说明（已润色文案）")
    persisted_decl = tool.definition().model_copy(update={"description": old_description})
    system = SystemMessage(role="system", content="系统提示词前缀", tools_added=[persisted_decl], timestamp=1)
    user = UserMessage(role="user", content="查一下深蹲", timestamp=2)
    captured: list[list] = []
    stream_fn = _scripted_stream([_make_assistant_message([TextContent(type="text", text="ok")], "stop")], captured)

    async def scenario() -> None:
        result = await stream_assistant_response(
            {"messages": [system, user], "tools": {tool.name: tool}},
            _make_config(),
            None,
            "msg-1",
            _noop_emit,
            stream_fn,
            TraceSpan(),
        )
        assert result.stop_reason == "stop"

        prepared = await prepare_tool_call(
            0,
            ToolCall(type="toolCall", id="call-1", name=tool.name, arguments={"query": "深蹲", "limit": 3}),
            tools={tool.name: tool},
            declared={tool.name: persisted_decl},
        )
        assert isinstance(prepared, PreparedToolCall)
        assert prepared.arguments.query == "深蹲"
        assert prepared.arguments.limit == 3

    asyncio.run(scenario())


def _mutated_schemas(base: dict) -> list[tuple[str, dict]]:
    missing_prop = deepcopy(base)
    del missing_prop["properties"]["limit"]

    added_prop = deepcopy(base)
    added_prop["properties"]["extra"] = {"type": "string"}

    changed_type = deepcopy(base)
    changed_type["properties"]["limit"]["type"] = "string"

    changed_required = deepcopy(base)
    changed_required["required"] = ["query", "limit"]

    changed_constraint = deepcopy(base)
    changed_constraint["properties"]["limit"]["maximum"] = 50

    return [
        ("missing_prop", missing_prop),
        ("added_prop", added_prop),
        ("changed_type", changed_type),
        ("changed_required", changed_required),
        ("changed_constraint", changed_constraint),
    ]


@pytest.mark.parametrize("case_name,bad_parameters", _mutated_schemas(_make_tool().definition().parameters))
def test_stream_and_prepare_reject_parameter_schema_mismatch(case_name: str, bad_parameters: dict) -> None:
    tool = _make_tool()
    bad_decl = Tool(name=tool.name, description=tool.description, parameters=bad_parameters)
    system = SystemMessage(role="system", content="系统提示词前缀", tools_added=[bad_decl], timestamp=1)
    user = UserMessage(role="user", content="查一下深蹲", timestamp=2)
    captured: list[list] = []
    stream_fn = _scripted_stream([_make_assistant_message([TextContent(type="text", text="ok")], "stop")], captured)

    async def scenario() -> None:
        with pytest.raises(ValueError, match=f"工具声明与执行注册表不一致: {tool.name}"):
            await stream_assistant_response(
                {"messages": [system, user], "tools": {tool.name: tool}},
                _make_config(),
                None,
                "msg-1",
                _noop_emit,
                stream_fn,
                TraceSpan(),
            )
        assert captured == [], f"model must not be called on schema mismatch ({case_name})"

        with pytest.raises(ValueError, match=f"工具声明与执行注册表不一致: {tool.name}"):
            await prepare_tool_call(
                0,
                ToolCall(type="toolCall", id="call-1", name=tool.name, arguments={"query": "深蹲"}),
                tools={tool.name: tool},
                declared={tool.name: bad_decl},
            )

    asyncio.run(scenario())


def test_reordered_parameter_keys_with_identical_schema_succeed() -> None:
    tool = _make_tool(description="新说明")
    raw_params = tool.definition().parameters
    reordered_params = {k: raw_params[k] for k in reversed(list(raw_params))}
    persisted_decl = Tool(name=tool.name, description="旧说明", parameters=reordered_params)

    async def scenario() -> None:
        prepared = await prepare_tool_call(
            0,
            ToolCall(type="toolCall", id="call-1", name=tool.name, arguments={"query": "硬拉"}),
            tools={tool.name: tool},
            declared={tool.name: persisted_decl},
        )
        assert isinstance(prepared, PreparedToolCall)

    asyncio.run(scenario())


def test_persisted_session_with_old_description_keeps_prefix_stable_across_turns() -> None:
    old_tool = _make_tool(description="持久化会话创建时的旧说明")
    new_tool = _make_tool(description="代码升级后的新说明")
    frozen_decl = old_tool.definition()
    assert frozen_decl.description != new_tool.description
    assert frozen_decl.parameters == new_tool.definition().parameters

    root = temporary_root("pi09-compat") / uuid4().hex
    root.mkdir(parents=True)

    async def scenario() -> None:
        database = await open_database(root / "session.db")
        try:
            service = SessionService(SqliteSessionRepository(database))
            session_id = str(uuid4())
            await service.create_session(session_id, "compat")
            system = SystemMessage(role="system", content="固定系统提示词前缀", tools_added=[frozen_decl], timestamp=100)
            outcome = await service.accept_send(
                SendCommand(operation_id=str(uuid4()), session_id=session_id, request=SendRequest(text="第一轮")),
                system_message=system,
            )
            projection = await service.queries.get_projection(session_id, outcome.run.request_entry_id)

            captured: list[list] = []
            replies = [
                _make_assistant_message(
                    [ToolCall(type="toolCall", id="call-1", name=new_tool.name, arguments={"query": "深蹲", "limit": 2})],
                    "toolUse",
                ),
                _make_assistant_message([TextContent(type="text", text="已完成查询")], "stop"),
            ]
            loop_messages = await run_agent_loop(
                [],
                {"messages": list(projection.context.messages), "tools": {new_tool.name: new_tool}},
                _make_config(),
                _noop_emit,
                stream_fn=_scripted_stream(replies, captured),
            )
            assert len(captured) == 2
            assert any(msg.role == "toolResult" and not msg.is_error for msg in loop_messages)

            first_turn_tools = get_current_tools(captured[0])
            second_turn_tools = get_current_tools(captured[1])
            assert first_turn_tools == [frozen_decl]
            assert second_turn_tools == [frozen_decl]
            assert second_turn_tools[0].description == "持久化会话创建时的旧说明"
            assert captured[0][0] == captured[1][0]
            assert captured[1][: len(captured[0])] == captured[0]
        finally:
            await database.close()

    asyncio.run(scenario())
