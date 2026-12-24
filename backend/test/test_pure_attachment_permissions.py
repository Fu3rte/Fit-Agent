import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel

from app.agent.permissions import (
    PURE_ATTACHMENT_BLOCKED_REASON,
    create_before_tool_call,
    is_pure_attachment_blocked_tool,
    is_pure_attachment_message,
)
from app.agent.tool import (
    AgentTool,
    AgentToolResult,
    BeforeToolCallContext,
    FinalizedToolCall,
    PreparedToolCall,
    prepare_tool_call,
    run_tool_call,
)
from app.agent.tools.business import business_tool_declarations
from app.agent.tools.files import create_file_tools
from app.ai.messages import (
    AssistantMessage,
    ImageContent,
    SystemMessage,
    TextContent,
    ToolCall,
    Usage,
    UserMessage,
)
from app.application.session import execution as session_execution
from app.application.session.runtime import RunState
from app.domain.session.attachments import AttachmentMetadata
from app.domain.session.models import SessionMessageEntry

SESSION_ID = "00000000-0000-0000-0000-000000000001"
ALL_BUSINESS_TOOLS = [decl.name for decl in business_tool_declarations()]
BLOCKED_TOOLS = sorted(
    name for name in ALL_BUSINESS_TOOLS if name.startswith("prepare_") or name == "cancel_pending_proposal"
)
READ_ONLY_TOOLS = sorted(
    name for name in ALL_BUSINESS_TOOLS if name not in BLOCKED_TOOLS
)
FILE_READ_TOOLS = ["read", "grep", "find", "ls"]


class _EmptyArgs(BaseModel):
    pass


def _attachment(name: str = "plan.md") -> AttachmentMetadata:
    att_id = str(uuid4())
    return AttachmentMetadata(
        attachment_id=att_id,
        session_id=SESSION_ID,
        file_name=name,
        size_bytes=12,
        storage_ref=f"tmp/sessions/{SESSION_ID}/attachments/{att_id}.md",
        created_at=1,
    )


def _ctx(name: str) -> BeforeToolCallContext:
    return BeforeToolCallContext(
        tool_call=ToolCall(type="toolCall", id=str(uuid4()), name=name, arguments={}),
        arguments=_EmptyArgs(),
    )


def _stub_tool(name: str, called: list[str]) -> AgentTool:
    def execute(_id, _args, _signal, _update):
        called.append(name)
        return AgentToolResult([TextContent(type="text", text="ok")])

    return AgentTool(
        name=name,
        description=f"stub {name}",
        arguments=_EmptyArgs,
        execute=execute,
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


def test_blocked_tool_discovery_covers_all_prepare_and_cancel():
    expected = {
        "prepare_profile_update",
        "prepare_workout",
        "prepare_plan",
        "prepare_plan_import",
        "prepare_plan_adjustment",
        "cancel_pending_proposal",
    }
    assert expected == set(BLOCKED_TOOLS)
    assert all(is_pure_attachment_blocked_tool(name) for name in BLOCKED_TOOLS)
    assert is_pure_attachment_blocked_tool("prepare_future_action")
    assert not any(is_pure_attachment_blocked_tool(name) for name in [*READ_ONLY_TOOLS, *FILE_READ_TOOLS])


@pytest.mark.parametrize("text", ["", " ", "\t\n  "])
def test_is_pure_attachment_message_for_blank_text_with_attachment(text):
    msg = UserMessage(role="user", content=text, timestamp=1)
    assert is_pure_attachment_message(msg, [_attachment()]) is True
    assert is_pure_attachment_message(msg, []) is False


@pytest.mark.parametrize("text", ["你好", " 录入这份计划 ", "a"])
def test_is_pure_attachment_message_false_when_text_present(text):
    msg = UserMessage(role="user", content=text, timestamp=1)
    assert is_pure_attachment_message(msg, [_attachment()]) is False
    assert is_pure_attachment_message(msg, []) is False


def test_is_pure_attachment_message_handles_content_blocks():
    image_only = UserMessage(
        role="user",
        content=[ImageContent(type="image", data="AAAA", mime_type="image/png")],
        timestamp=1,
    )
    blank_text_block = UserMessage(
        role="user",
        content=[TextContent(type="text", text="  \n")],
        timestamp=1,
    )
    text_block = UserMessage(
        role="user",
        content=[TextContent(type="text", text="帮我整理")],
        timestamp=1,
    )
    sys_msg = SystemMessage(role="system", content="", timestamp=1)
    att = [_attachment()]
    assert is_pure_attachment_message(image_only, att) is True
    assert is_pure_attachment_message(blank_text_block, att) is True
    assert is_pure_attachment_message(text_block, att) is False
    assert is_pure_attachment_message(sys_msg, att) is False


@pytest.mark.parametrize("tool_name", BLOCKED_TOOLS)
async def test_pure_attachment_blocks_every_prepare_and_cancel_tool(tool_name):
    called: list[str] = []
    tool = _stub_tool(tool_name, called)
    hook = create_before_tool_call(is_pure_attachment=lambda: True)

    decision = await hook(_ctx(tool_name), None)
    assert decision is not None and decision.block is True
    assert decision.reason == PURE_ATTACHMENT_BLOCKED_REASON
    assert "附件" in decision.reason
    assert "prepare_*" in decision.reason
    assert "cancel_pending_proposal" in decision.reason

    call = ToolCall(type="toolCall", id=str(uuid4()), name=tool_name, arguments={})
    prepared = await prepare_tool_call(
        0,
        call,
        tools={tool_name: tool},
        declared={tool_name: tool.definition()},
        before_tool_call=hook,
    )
    assert isinstance(prepared, FinalizedToolCall)
    assert prepared.permission_decision == "block"
    assert prepared.error_code == "tool_blocked"
    assert prepared.message.is_error is True
    assert prepared.block_reason == PURE_ATTACHMENT_BLOCKED_REASON

    msg = await run_tool_call(
        ToolCall(type="toolCall", id=str(uuid4()), name=tool_name, arguments={}),
        tools={tool_name: tool},
        declared={tool_name: tool.definition()},
        before_tool_call=hook,
    )
    assert msg.is_error is True
    assert msg.content[0].text == PURE_ATTACHMENT_BLOCKED_REASON
    assert called == []


@pytest.mark.parametrize("tool_name", [*READ_ONLY_TOOLS, *FILE_READ_TOOLS])
async def test_pure_attachment_allows_read_only_tools(tool_name):
    hook = create_before_tool_call(is_pure_attachment=lambda: True)
    decision = await hook(_ctx(tool_name), None)
    assert decision is None


async def test_pure_attachment_allows_read_tool_execution(tmp_path: Path):
    file_tools = create_file_tools(SESSION_ID, tmp_root=tmp_path)
    att_dir = tmp_path / "sessions" / SESSION_ID / "attachments"
    att_dir.mkdir(parents=True)
    att_file = att_dir / "note.md"
    att_file.write_text("周一 卧推 3x10", encoding="utf-8")

    hook = create_before_tool_call(is_pure_attachment=lambda: True)
    call = ToolCall(
        type="toolCall",
        id=str(uuid4()),
        name="read",
        arguments={"path": f"sessions/{SESSION_ID}/attachments/note.md"},
    )
    prepared = await prepare_tool_call(
        0,
        call,
        tools=file_tools,
        declared={k: v.definition() for k, v in file_tools.items()},
        before_tool_call=hook,
    )
    assert isinstance(prepared, PreparedToolCall)
    assert prepared.permission_decision == "allow"

    msg = await run_tool_call(
        ToolCall(
            type="toolCall",
            id=str(uuid4()),
            name="read",
            arguments={"path": f"sessions/{SESSION_ID}/attachments/note.md"},
        ),
        tools=file_tools,
        declared={k: v.definition() for k, v in file_tools.items()},
        before_tool_call=hook,
    )
    assert msg.is_error is False
    assert "卧推" in msg.content[0].text


@pytest.mark.parametrize("tool_name", BLOCKED_TOOLS)
async def test_non_empty_text_turn_does_not_block_tools(tool_name):
    called: list[str] = []
    tool = _stub_tool(tool_name, called)
    hook = create_before_tool_call(is_pure_attachment=lambda: False)

    decision = await hook(_ctx(tool_name), None)
    assert decision is None

    call = ToolCall(type="toolCall", id=str(uuid4()), name=tool_name, arguments={})
    prepared = await prepare_tool_call(
        0,
        call,
        tools={tool_name: tool},
        declared={tool_name: tool.definition()},
        before_tool_call=hook,
    )
    assert isinstance(prepared, PreparedToolCall)
    assert prepared.permission_decision == "allow"

    msg = await run_tool_call(
        ToolCall(type="toolCall", id=str(uuid4()), name=tool_name, arguments={}),
        tools={tool_name: tool},
        declared={tool_name: tool.definition()},
        before_tool_call=hook,
    )
    assert msg.is_error is False
    assert called == [tool_name]


async def test_cancelled_signal_skips_pure_attachment_block():
    signal = Event()
    signal.set()
    hook = create_before_tool_call(is_pure_attachment=lambda: True)
    assert await hook(_ctx("prepare_plan"), signal) is None


def test_default_before_tool_call_remains_backward_compatible():
    hook = create_before_tool_call()
    assert callable(hook)


@pytest.mark.parametrize(
    ("initial_text", "initial_has_att", "steering_text", "steering_has_att", "expect_blocked_before", "expect_blocked_after"),
    [
        ("", True, "帮我录入这份计划", False, True, False),
        ("", True, "帮我按这个调整", True, True, False),
        ("", True, "   \n", True, True, True),
        ("帮我生成计划", False, "", True, False, True),
        ("帮我看看", True, "", True, False, True),
    ],
)
def test_execution_wires_pure_attachment_state_and_updates_on_steering(
    monkeypatch,
    initial_text,
    initial_has_att,
    steering_text,
    steering_has_att,
    expect_blocked_before,
    expect_blocked_after,
):
    entries_by_id = {
        "entry-initial": _user_entry("entry-initial", initial_text, [_attachment()] if initial_has_att else []),
        "entry-steering": _user_entry("entry-steering", steering_text, [_attachment("extra.md")] if steering_has_att else []),
    }
    captured = {}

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

    class _FakeLoop:
        pass

    async def _fake_run_agent_loop(_prompts, _context, config, **_kwargs):
        captured["before_tool_call"] = config.before_tool_call
        captured["on_steering_consumed"] = config.on_steering_consumed
        before_decision = await config.before_tool_call(_ctx("prepare_plan"), None)
        captured["before_decision"] = before_decision
        await config.on_steering_consumed([UserMessage(role="user", content=steering_text, timestamp=2)])
        captured["after_decision"] = await config.before_tool_call(_ctx("prepare_plan"), None)
        captured["after_read"] = await config.before_tool_call(_ctx("get_profile"), None)
        return [
            AssistantMessage(
                role="assistant",
                content=[TextContent(type="text", text="done")],
                api="test",
                provider="test",
                model="test",
                usage=Usage(input=1, output=1, cache_read=0, cache_write=0, total_tokens=2),
                stop_reason="stop",
                timestamp=3,
            )
        ]

    def _run_coro(coro, _loop):
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro)

    monkeypatch.setattr(session_execution.asyncio, "run_coroutine_threadsafe", _run_coro)
    monkeypatch.setattr(session_execution, "run_agent_loop", _fake_run_agent_loop)
    monkeypatch.setattr(session_execution, "resolve_model_spec", lambda _m: SimpleNamespace(id="test", context_window=100_000, max_tokens=4096))
    monkeypatch.setattr(session_execution, "bind_business_tools", lambda *_args, **_kwargs: {})

    state = RunState(UUID(SESSION_ID), create_output=lambda _rid, _ctrl: SimpleNamespace(publish=lambda *_: True, publish_terminal=lambda *_: None, close_normal=lambda: None))
    state.coordinator = _FakeCoordinator()
    run = SimpleNamespace(id="run-1", request_entry_id="entry-initial")
    business = SimpleNamespace(
        profile=SimpleNamespace(),
        workouts=SimpleNamespace(),
        plans=SimpleNamespace(),
        proposals=SimpleNamespace(),
    )

    stop = session_execution.execute(
        run=run,
        session_id=SESSION_ID,
        branch=[UserMessage(role="user", content=initial_text, timestamp=1)],
        tools={},
        state=state,
        queries=_FakeQueries(),
        entries=SimpleNamespace(),
        business=business,
        loop=_FakeLoop(),
        model=SimpleNamespace(id="test"),
        secrets=(),
        root=SimpleNamespace(set_attributes=lambda _attrs: None),
        create_events=lambda _guard, _parents: _FakeEvents(),
    )

    assert stop == "stop"
    if expect_blocked_before:
        assert captured["before_decision"] is not None and captured["before_decision"].block is True
        assert captured["before_decision"].reason == PURE_ATTACHMENT_BLOCKED_REASON
    else:
        assert captured["before_decision"] is None

    if expect_blocked_after:
        assert captured["after_decision"] is not None and captured["after_decision"].block is True
        assert captured["after_decision"].reason == PURE_ATTACHMENT_BLOCKED_REASON
    else:
        assert captured["after_decision"] is None

    assert captured["after_read"] is None
