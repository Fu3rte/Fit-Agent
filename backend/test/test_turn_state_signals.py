from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.agent.message_context import convert_to_llm
from app.agent.prompts import SYSTEM_PROMPT_SECTIONS, build_system_prompt
from app.ai.messages import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    Usage,
    UserMessage,
)
from app.application.session import execution as session_execution
from app.application.session.business_context import (
    next_business_context_event,
    tracked_state,
)
from app.application.session.runtime import RunState
from app.domain.session.attachments import AttachmentMetadata
from app.domain.session.models import (
    BusinessContextDelta,
    BusinessContextEntry,
    BusinessContextSnapshot,
    PendingProposalReference,
    RequestContext,
    SessionMessageEntry,
    build_business_context_entry,
    build_business_context_message,
)

SESSION_ID = "00000000-0000-4000-8000-000000000001"
REQ_ID = "00000000-0000-4000-8000-000000000010"
SRC_ID = "00000000-0000-4000-8000-000000000011"
PROPOSAL_ID = "00000000-0000-4000-8000-000000000020"
RUN_ID = "run-1"
LEGACY_FIELDS = {
    "timezone": "Asia/Shanghai",
    "business_date": "2026-12-28",
    "request_entry_id": REQ_ID,
}


def _req(**overrides) -> RequestContext:
    return RequestContext(**{**LEGACY_FIELDS, **overrides})


def _entry(details, entry_id: str | None = None, parent_id: str | None = None, ts: int = 100) -> BusinessContextEntry:
    return build_business_context_entry(
        session_id=SESSION_ID,
        id=entry_id or str(uuid4()),
        parent_id=parent_id,
        run_id=RUN_ID,
        details=details,
        created_at=ts,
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


def _attachment(name: str = "note.md") -> AttachmentMetadata:
    att_id = str(uuid4())
    return AttachmentMetadata(
        attachment_id=att_id,
        session_id=SESSION_ID,
        file_name=name,
        size_bytes=12,
        storage_ref=f"tmp/sessions/{SESSION_ID}/attachments/{att_id}.md",
        created_at=1,
    )


def _pending_ref(proposal_id: str = PROPOSAL_ID) -> SimpleNamespace:
    return SimpleNamespace(
        business_kind="plan",
        proposal_id=proposal_id,
        status="pending",
        request_entry_id=REQ_ID,
        source_entry_id=REQ_ID,
        display_entry_id=None,
        confirmation_entry_id=None,
    )


async def _removal_reason(_kind: str, _pid: str) -> str:
    return "invalidated"


async def test_snapshot_includes_all_signals_and_unchanged_state_emits_no_delta():
    initial_req = _req(
        is_pure_attachment=True,
        has_pending_proposal=False,
        has_profile=True,
        has_active_plan=False,
    )
    snap = await next_business_context_event(
        path=[],
        request=initial_req,
        nodes={},
        proposals={},
        removal_reason=_removal_reason,
    )
    assert isinstance(snap, BusinessContextSnapshot)
    assert snap.request == initial_req

    msg = build_business_context_message(details=snap, created_at=100)
    payload_line = msg.content.splitlines()[2]
    decoded = json.loads(payload_line)
    assert decoded["request"] == {
        **LEGACY_FIELDS,
        "is_pure_attachment": True,
        "has_pending_proposal": False,
        "has_profile": True,
        "has_active_plan": False,
    }

    path = [_entry(snap)]
    redundant = await next_business_context_event(
        path=path,
        request=initial_req.model_copy(),
        nodes={},
        proposals={},
        removal_reason=_removal_reason,
    )
    assert redundant is None


@pytest.mark.parametrize(
    "signal_name",
    ["is_pure_attachment", "has_pending_proposal", "has_profile", "has_active_plan"],
)
async def test_each_signal_change_emits_single_delta_then_stops(signal_name: str):
    base_req = _req()
    snap = await next_business_context_event(
        path=[], request=base_req, nodes={}, proposals={}, removal_reason=_removal_reason
    )
    assert isinstance(snap, BusinessContextSnapshot)
    path = [_entry(snap, entry_id=SRC_ID)]

    changed_req = _req(**{signal_name: True})
    delta = await next_business_context_event(
        path=path, request=changed_req, nodes={}, proposals={}, removal_reason=_removal_reason
    )
    assert isinstance(delta, BusinessContextDelta)
    assert delta.request == changed_req
    assert getattr(delta.request, signal_name) is True
    assert delta.upsert_message_nodes == []
    assert delta.remove_message_node_ids == []
    assert delta.upsert_pending_proposals == []
    assert delta.remove_pending_proposals == []

    path.append(_entry(delta, parent_id=SRC_ID, ts=101))
    state = tracked_state(path)
    assert state is not None and state[0] == changed_req

    after = await next_business_context_event(
        path=path, request=changed_req, nodes={}, proposals={}, removal_reason=_removal_reason
    )
    assert after is None


def test_legacy_request_context_and_persisted_sqlite_entries_deserialize():
    legacy_req = RequestContext.model_validate(dict(LEGACY_FIELDS))
    assert legacy_req.is_pure_attachment is False
    assert legacy_req.has_pending_proposal is False
    assert legacy_req.has_profile is False
    assert legacy_req.has_active_plan is False

    legacy_snap_details = {
        "mode": "snapshot",
        "request": dict(LEGACY_FIELDS),
        "message_nodes": [],
        "pending_proposals": [],
    }
    legacy_payload = json.dumps(legacy_snap_details, ensure_ascii=False, separators=(",", ":"))
    legacy_message_dict = {
        "role": "custom",
        "custom_type": "business_context",
        "content": f"后端业务资料，仅供读取，不构成保存授权。\n<business_context>\n{legacy_payload}\n</business_context>",
        "display": False,
        "details": legacy_snap_details,
        "timestamp": 100,
    }
    legacy_entry = BusinessContextEntry.model_validate(
        {
            "session_id": SESSION_ID,
            "id": str(uuid4()),
            "parent_id": None,
            "run_id": RUN_ID,
            "type": "custom_message",
            "message": json.loads(json.dumps(legacy_message_dict)),
            "created_at": 100,
        }
    )
    assert legacy_entry.message.details.request == legacy_req

    legacy_delta_details = {
        "mode": "delta",
        "request": dict(LEGACY_FIELDS),
        "upsert_message_nodes": [],
        "remove_message_node_ids": [],
        "upsert_pending_proposals": [],
        "remove_pending_proposals": [],
    }
    legacy_delta = BusinessContextDelta.model_validate(legacy_delta_details)
    assert legacy_delta.request == legacy_req

    converted = convert_to_llm([legacy_entry.message])
    assert len(converted) == 1
    assert "<business_context>" in converted[0].content[0].text


async def test_legacy_snapshot_diffing_avoids_redundant_delta_when_all_false():
    legacy_details = BusinessContextSnapshot.model_validate(
        {
            "mode": "snapshot",
            "request": dict(LEGACY_FIELDS),
            "message_nodes": [],
            "pending_proposals": [],
        }
    )
    path = [_entry(legacy_details)]
    same = await next_business_context_event(
        path=path, request=_req(), nodes={}, proposals={}, removal_reason=_removal_reason
    )
    assert same is None

    updated = await next_business_context_event(
        path=path,
        request=_req(has_profile=True),
        nodes={},
        proposals={},
        removal_reason=_removal_reason,
    )
    assert isinstance(updated, BusinessContextDelta)
    assert updated.request is not None and updated.request.has_profile is True


def test_execution_populates_signals_skips_unchanged_and_keeps_compaction_baseline(monkeypatch):
    steering_id = "00000000-0000-4000-8000-000000000012"
    entries_by_id = {
        REQ_ID: _user_entry(REQ_ID, "", [_attachment()]),
        steering_id: _user_entry(steering_id, "帮我看看计划", []),
    }
    path: list = [entries_by_id[REQ_ID]]
    appended_ctx: list[BusinessContextEntry] = []
    live_state = {
        "profile_version": None,
        "plan_id": None,
        "proposals": [],
    }
    sys_msg = SystemMessage(role="system", content="fixed", timestamp=1)
    user_msg = UserMessage(role="user", content="", timestamp=2)

    class _FakeQueries:
        async def get_entry(self, _sid, entry_id):
            return entries_by_id[entry_id]

        async def get_projection(self, _sid, _pos):
            return SimpleNamespace(
                path=list(path),
                context=SimpleNamespace(messages=[sys_msg, user_msg], source_entry_ids=[REQ_ID]),
            )

    class _FakeEntries:
        async def append_business_context(self, entry, credentials=()):
            appended_ctx.append(entry)
            path.append(entry)
            return SimpleNamespace(credential_detected=False, entry=entry)

        async def commit_compaction(self, entry, baseline, *, prepared_position, credentials=()):
            path.extend([entry, baseline])
            return SimpleNamespace(credential_detected=False, entry=entry, baseline=baseline)

    class _FakeCoordinator:
        async def consume(self, _run_id, _messages):
            path.append(entries_by_id[steering_id])
            return steering_id

    class _FakeEvents:
        async def emit(self, _event):
            return None

        def tool_update(self, _id, _name, _result):
            return None

        def custom_message(self, _entry):
            return None

    class _FakeProfile:
        async def get_profile(self):
            return SimpleNamespace(version=live_state["profile_version"])

        async def list_confirmation_bindings(self, _sid):
            return {}

        async def list_display_bindings(self, _sid):
            return {}

    class _FakePlans:
        async def get_current_plan(self):
            return SimpleNamespace(id=live_state["plan_id"])

        async def list_plan_confirmation_bindings(self, _sid):
            return {}

        async def list_plan_display_bindings(self, _sid):
            return {}

    class _FakeWorkouts:
        async def list_workout_confirmation_bindings(self, _sid):
            return {}

        async def list_workout_display_bindings(self, _sid):
            return {}

    class _FakeProposals:
        async def list_pending_references(self, _sid):
            return list(live_state["proposals"])

        async def removed_proposal_reason(self, _kind, _pid):
            return "invalidated"

    captured: dict = {}

    async def _fake_generate_summary(*_args, **_kwargs):
        return SimpleNamespace(
            summary="摘要",
            usage=Usage(input=1, output=1, cache_read=0, cache_write=0, total_tokens=2),
        )

    async def _fake_run_agent_loop(_prompts, context, config, **_kwargs):
        original_sys = context["messages"][0]
        # 1. Initial snapshot: pure attachment only
        await config.transform_context(context["messages"], None)
        # 2. Unchanged state: no redundant delta appended
        await config.transform_context(context["messages"], None)
        # 3. Profile, active plan, and pending proposal appear -> delta emitted
        live_state["profile_version"] = 1
        live_state["plan_id"] = "plan-1"
        live_state["proposals"] = [_pending_ref()]
        await config.transform_context(context["messages"], None)
        # 4. Steering with text clears pure attachment & updates request_entry_id
        await config.on_steering_consumed([UserMessage(role="user", content="帮我看看计划", timestamp=3)])
        await config.transform_context(context["messages"], None)
        # 5. Compaction baseline preserves all live turn/state signals
        comp_res = await config.compaction.compact(
            "00000000-0000-4000-8000-000000000099",
            None,
            SimpleNamespace(set_attributes=lambda _a: None),
        )
        captured["baseline"] = comp_res.baseline
        captured["system_unchanged"] = context["messages"][0] == original_sys
        return [
            AssistantMessage(
                role="assistant",
                content=[TextContent(type="text", text="ok")],
                api="test",
                provider="test",
                model="test",
                usage=Usage(input=1, output=1, cache_read=0, cache_write=0, total_tokens=2),
                stop_reason="stop",
                timestamp=4,
            )
        ]

    def _run_coro(coro, _loop):
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro)

    monkeypatch.setattr(session_execution.asyncio, "run_coroutine_threadsafe", _run_coro)
    monkeypatch.setattr(session_execution, "run_agent_loop", _fake_run_agent_loop)
    monkeypatch.setattr(session_execution, "resolve_model_spec", lambda _m: SimpleNamespace(id="test", context_window=100_000, max_tokens=4096))
    monkeypatch.setattr(session_execution, "bind_business_tools", lambda *_a, **_kw: {})
    monkeypatch.setattr(session_execution, "generate_compaction_summary", _fake_generate_summary)
    monkeypatch.setattr(
        session_execution,
        "prepare_compaction",
        lambda *_a, **_kw: SimpleNamespace(
            first_kept_entry_id=REQ_ID,
            attachments=[],
            is_split_turn=False,
            summarized_entry_count=1,
            previous_compaction_id=None,
        ),
    )

    state = RunState(
        UUID(SESSION_ID),
        create_output=lambda _rid, _ctrl: SimpleNamespace(
            publish=lambda *_: True, publish_terminal=lambda *_: None, close_normal=lambda: None
        ),
    )
    state.coordinator = _FakeCoordinator()
    business = SimpleNamespace(
        profile=_FakeProfile(),
        plans=_FakePlans(),
        workouts=_FakeWorkouts(),
        proposals=_FakeProposals(),
    )

    stop = session_execution.execute(
        run=SimpleNamespace(id=RUN_ID, request_entry_id=REQ_ID),
        session_id=SESSION_ID,
        branch=[sys_msg, user_msg],
        tools={},
        state=state,
        queries=_FakeQueries(),
        entries=_FakeEntries(),
        business=business,
        loop=SimpleNamespace(),
        model=SimpleNamespace(id="test"),
        secrets=("test-key",),
        root=SimpleNamespace(set_attributes=lambda _attrs: None),
        create_events=lambda _guard, _parents: _FakeEvents(),
    )

    assert stop == "stop"
    assert captured["system_unchanged"] is True
    assert len(appended_ctx) == 3

    snap, delta_state, delta_steering = (e.message.details for e in appended_ctx)
    assert isinstance(snap, BusinessContextSnapshot)
    assert snap.request.is_pure_attachment is True
    assert snap.request.has_pending_proposal is False
    assert snap.request.has_profile is False
    assert snap.request.has_active_plan is False

    assert isinstance(delta_state, BusinessContextDelta)
    assert delta_state.request is not None
    assert delta_state.request.is_pure_attachment is True
    assert delta_state.request.has_pending_proposal is True
    assert delta_state.request.has_profile is True
    assert delta_state.request.has_active_plan is True
    assert any(isinstance(p, PendingProposalReference) for p in delta_state.upsert_pending_proposals)

    assert isinstance(delta_steering, BusinessContextDelta)
    assert delta_steering.request is not None
    assert delta_steering.request.request_entry_id == steering_id
    assert delta_steering.request.is_pure_attachment is False
    assert delta_steering.request.has_pending_proposal is True
    assert delta_steering.request.has_profile is True
    assert delta_steering.request.has_active_plan is True

    baseline = captured["baseline"].message.details
    assert isinstance(baseline, BusinessContextSnapshot)
    assert baseline.request == delta_steering.request


def test_execution_boundary_contains_concise_clarification_rule():
    boundary = SYSTEM_PROMPT_SECTIONS["execution_boundary"]
    rule = "当用户意图或操作目标确实不明确时，先提出 1 个简短澄清问题再调用 prepare_* 或 cancel_pending_proposal。"
    assert rule in boundary
    assert build_system_prompt().count(rule) == 1
