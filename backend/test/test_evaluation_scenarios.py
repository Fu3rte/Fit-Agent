import base64
import json
import shutil
import uuid
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.agent.compaction_summary import (
    COMPACTION_SUMMARY_PREFIX,
    COMPACTION_SUMMARY_SUFFIX,
)
from app.ai.messages import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from app.application.business.retrieval_conditions import EvaluatedConditions
from app.application.business.retrieval_response import (
    SearchObservation,
    build_search_stage,
)
from app.application.business.retrieval_search import (
    RetrievalCandidate,
    SearchConditions,
)
from app.application.session.positions import set_leaf
from app.domain.business.errors import ProfileProposalInvalidated
from app.domain.business.models import (
    BusinessContext,
    CatalogSearchArguments,
    PendingProposalArguments,
    PendingProposalCancellation,
    PlanContent,
    PlanRecord,
    ProfileContent,
    ProfileProposal,
    ProfileSnapshot,
    WorkoutContent,
    WorkoutExercise,
    WorkoutRecord,
    WorkoutSet,
)
from app.domain.session.attachments import AttachmentMetadata, attachment_storage_ref
from app.domain.session.errors import SessionNotFound
from app.domain.session.models import CompactionEntry, SessionMessageEntry, SessionRun
from evaluation.contracts import (
    BusinessProjection,
    CheckpointResult,
    ContextItem,
    EvidenceLink,
    MessageNode,
    MetricOutcome,
    ProfilePendingProposal,
    ProposalBinding,
    ToolNode,
)
from evaluation.dataset import BACKEND, load_for_evaluation
from evaluation.deterministic_assertions import (
    AssertionEvidence,
    AssertionInputError,
    CancellationEvidence,
    ContextEvidence,
    EventIdentity,
    EventTarget,
    ToolResultEvidence,
    evaluate_checkpoint,
    load_catalog,
)
from evaluation.generation_scoring import JudgeConfig, run_judge_identity
from evaluation.scenario_evidence import (
    CancelEvidence,
    ContextMappingError,
    EvaluationCallRecorder,
    build_proposal_bindings,
    canonical_json,
    context_items_from_request,
    current_input_entry_ids,
    model_identity_summary,
    normalize_tool_id,
    read_business_projection,
    read_business_projection_with_cancellations,
    read_cancel_evidence,
    read_request_nodes,
    sanitize_error_text,
    search_evidence_from_tool,
    sha256_text,
    tool_nodes_by_visible,
)
from evaluation.scenarios import (
    DEFAULT_JUDGE_TIMEOUT,
    SCENARIO_ROOT,
    AssertionCheckpointArtifact,
    EventCapture,
    GenerationCheckpointArtifact,
    RunAggregate,
    RuntimeHandle,
    ScenarioArtifact,
    ScenarioBlocked,
    SearchStageRecord,
    ToolCallCapture,
    _assertion_evidence,
    _attachments_for_event,
    _cancel_driving_capture,
    _current_input_text,
    _incomplete_items,
    _judge_config,
    _not_applicable_generation,
    _parse_args,
    _partial_artifact,
    _run_message_event,
    _seed_initial_state,
    _seed_prior_messages,
    _verify_initial_projection,
    _write_json,
    accumulate_artifact,
    accumulate_partial,
    build_coverage,
    build_execution_plan,
    executed_index_identity,
    judge_attempt_identity,
    run_selected,
    scenario_plan,
    select_scenarios,
)

MODEL = type("EvaluationModel", (), {"api": "openai-completions", "provider": "evaluation", "id": "evaluation-model", "model": "evaluation-model", "api_key": "not-a-secret"})()
ZERO_USAGE = Usage(input=0, output=0, cache_read=0, cache_write=0, total_tokens=0)
NOW = 1_760_000_000_000


def _profile(goal="增肌", experience="新手"):
    return ProfileContent(height_cm=170, body_weight_kg=70, goal=goal, experience=experience, gender="male")


def _msg_entry(sid, eid, parent_id, run_id, msg, stamp):
    return SessionMessageEntry(session_id=sid, id=eid, parent_id=parent_id, run_id=run_id, type="message", messages=[msg], created_at=stamp)


def _run_row(sid, rid, req_id, stamp):
    return SessionRun(session_id=sid, id=rid, request_entry_id=req_id, last_entry_id=None, status="running", started_at=stamp, finished_at=None, error_code=None, error_message=None, stop_reason=None, stop_diagnostic=None)


def _asst_msg(content, stop_reason, stamp):
    return AssistantMessage(role="assistant", content=content, api="openai-completions", provider="evaluation", model="evaluation-model", usage=ZERO_USAGE, stop_reason=stop_reason, timestamp=stamp)


def _tool_res_msg(call_id, name, text_body, stamp, is_error=False):
    return ToolResultMessage(role="toolResult", tool_call_id=call_id, tool_name=name, content=[TextContent(type="text", text=text_body)], is_error=is_error, timestamp=stamp)


def test_judge_timeout_default_and_override():
    assert _parse_args([]).judge_timeout == 300.0
    assert _parse_args(["--judge-timeout", "600"]).judge_timeout == 600.0


@pytest.fixture(scope="module")
def dataset():
    return load_for_evaluation(BACKEND / "dataset" / "evaluation" / "rebuild-v7")


@pytest.fixture
def root():
    path = SCENARIO_ROOT / "tests" / uuid4().hex
    path.mkdir(parents=True, exist_ok=False)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@asynccontextmanager
async def open_runtime(root: Path):
    runtime = RuntimeHandle(root=root)
    await runtime.open()
    try:
        yield runtime
    finally:
        await runtime.close()


def test_frozen_dataset_plan_has_full_coverage(dataset):
    plan = build_execution_plan(dataset, select_scenarios(dataset, None), "run")
    assert (plan.expected_scenarios, plan.expected_events, plan.expected_checkpoints) == (40, 70, 66)
    assert {item.scenario_id for item in plan.scenarios} == {s["scenario_id"] for s in dataset.scenarios}


def test_selection_rejects_unknown_and_duplicate_ids(dataset):
    with pytest.raises(Exception, match="未知 scenario_id"):
        select_scenarios(dataset, ["s-unknown-01"])
    with pytest.raises(Exception, match="不得重复"):
        select_scenarios(dataset, ["s-plan-generation-01", "s-plan-generation-01"])


def test_input_message_is_not_a_second_send(dataset):
    scenario = next(s for s in dataset.scenarios if s["scenario_id"] == "s-plan-generation-01")
    assert [e["content"] for e in scenario["events"] if e["type"] == "message"] == [scenario["input"]["message"]]
    assert scenario_plan(scenario).event_ids == ["e01"]


async def test_message_event_binds_admission_signature(dataset, root):
    scenario = next(s for s in dataset.scenarios if s["scenario_id"] == "s-plan-generation-01")
    idx, event = next((i, e) for i, e in enumerate(scenario["events"]) if e["type"] == "message")
    async with open_runtime(root) as runtime:
        with pytest.raises(SessionNotFound):
            await _run_message_event(runtime, dataset, scenario, event, idx, str(uuid4()), [], NOW, model=MODEL)


async def test_rebuild_v6_all_scenario_initial_states_round_trip(dataset, root):
    for scenario in dataset.scenarios:
        sr = root / scenario["scenario_id"]
        sr.mkdir()
        async with open_runtime(sr) as runtime:
            sid = str(uuid4())
            await runtime.service.create_session_result(sid, scenario["scenario_id"])
            state = scenario["initial_state"]
            await _seed_initial_state(runtime, state, NOW)
            proj = await read_business_projection(runtime.business_repository, [sid])
            verified = _verify_initial_projection(proj, state)
            assert verified["profile_present"] == (state["profile"] is not None)
            assert verified["current_plan_id"] == state["current_plan_id"]
    assert len(dataset.scenarios) == 40


async def test_initial_state_rejects_empty_profile_and_accepts_missing(dataset, root):
    scenario = next(s for s in dataset.scenarios if s["scenario_id"] == "s-profile-update-01")
    state = dict(scenario["initial_state"])
    state["profile"] = None
    mr = root / "missing"
    mr.mkdir()
    async with open_runtime(mr) as runtime:
        sid = str(uuid4())
        await runtime.service.create_session_result(sid, "missing")
        await _seed_initial_state(runtime, state, NOW)
        proj = await read_business_projection(runtime.business_repository, [sid])
        assert proj.profile is None and _verify_initial_projection(proj, state)["profile_present"] is False

    er = root / "empty"
    er.mkdir()
    state["profile"] = dict.fromkeys(("goal", "experience"))
    async with open_runtime(er) as runtime:
        sid = str(uuid4())
        await runtime.service.create_session_result(sid, "empty")
        with pytest.raises(ValidationError) as error:
            await _seed_initial_state(runtime, state, NOW)
        assert {item["loc"] for item in error.value.errors()} == {("goal",), ("experience",), ("height_cm",), ("body_weight_kg",), ("gender",)}
        assert (await read_business_projection(runtime.business_repository, [sid])).profile is None

    nr = root / "nulls"
    nr.mkdir()
    state["profile"] = {"goal": None, "experience": None, "height_cm": 170.0, "body_weight_kg": 70.0, "gender": None}
    async with open_runtime(nr) as runtime:
        sid = str(uuid4())
        await runtime.service.create_session_result(sid, "nulls")
        with pytest.raises(ValidationError) as error:
            await _seed_initial_state(runtime, state, NOW)
        assert {item["loc"] for item in error.value.errors()} == {("goal",), ("experience",), ("gender",)}
        assert (await read_business_projection(runtime.business_repository, [sid])).profile is None


async def test_projection_covers_all_workout_pages(root):
    async with open_runtime(root) as runtime:
        sid = str(uuid4())
        await runtime.service.create_session_result(sid, "paging")
        base_day = date(2025, 1, 1)
        for i in range(205):
            rec = WorkoutRecord(id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"workout:{i}")), performed_on=(base_day + timedelta(days=i)).isoformat(), version=1, content=WorkoutContent(exercises=[WorkoutExercise(exercise_id="0001", name="动作", load_convention=None, sets=[WorkoutSet(reps=8, weight_kg=None, duration_seconds=None)])], notes=None), created_at=NOW + i, updated_at=NOW + i)
            await runtime.business_repository.insert_workout(rec)
        proj = await read_business_projection(runtime.business_repository, [sid])
        assert len(proj.workouts) == 205
        assert proj.workouts == sorted(proj.workouts, key=lambda item: (item.performed_on, item.id), reverse=True)


async def test_initial_plan_and_workout_versions_are_preserved(root):
    prof = _profile(goal="增肌", experience="中级")
    pl = PlanRecord(id=str(uuid4()), is_current=True, created_at=NOW, content=PlanContent(repeat=None, days=[{"kind": "training", "focus": "胸", "exercises": [], "notes": None}], notes=None, suggested_fields=[]))
    wk = WorkoutRecord(id=str(uuid4()), performed_on="2026-10-01", version=2, content=WorkoutContent(exercises=[WorkoutExercise(exercise_id="0001", name="动作", load_convention=None, sets=[WorkoutSet(reps=8, weight_kg=None, duration_seconds=None)])], notes=None), created_at=NOW, updated_at=NOW)
    state = {"profile": prof.model_dump(mode="json"), "plans": [pl.model_dump(mode="json")], "workouts": [wk.model_dump(mode="json")], "current_plan_id": pl.id, "now": "2026-10-18T09:00:00+08:00", "timezone": "Asia/Shanghai"}
    async with open_runtime(root) as runtime:
        sid = str(uuid4())
        await runtime.service.create_session_result(sid, "state")
        await _seed_initial_state(runtime, state, NOW)
        proj = await read_business_projection(runtime.business_repository, [sid])
        assert _verify_initial_projection(proj, state)["current_plan_id"] == pl.id
        assert proj.profile.version == 1 and proj.workouts[0].version == 2
        assert proj.workouts[0].created_at == proj.workouts[0].updated_at


async def test_prior_messages_keep_roles_and_order(root):
    async with open_runtime(root) as runtime:
        sid = str(uuid4())
        await runtime.service.create_session_result(sid, "prior")
        prior = [{"role": "user", "content": "我每周三练"}, {"role": "assistant", "content": "收到，你的时间安排已了解"}, {"role": "user", "content": "继续"}]
        await _seed_prior_messages(runtime, sid, prior, MODEL, {}, NOW)
        history = await runtime.service.queries.get_session_history(sid)
        msgs = [e.messages[0] for e in history.entries if isinstance(e, SessionMessageEntry) and e.messages[0].role in {"user", "assistant"}]
        assert [m.role for m in msgs] == ["user", "assistant", "user"]
        assert [message_text(m) for m in msgs] == ["我每周三练", "收到，你的时间安排已了解", "继续"]


def message_text(message) -> str:
    return message.content if isinstance(message, UserMessage) else "".join(b.text for b in message.content if isinstance(b, TextContent))


def test_attachment_identity_uses_frozen_asset(dataset):
    scenario = next(s for s in dataset.scenarios if s["scenario_id"] == "s-plan-import-file-02")
    assets = scenario["input"]["attachments"] or scenario["events"][0]["attachments"]
    attachments = _attachments_for_event(dataset, assets, 0)
    assert len(attachments) == len(assets)
    for item, aid in zip(attachments, assets, strict=True):
        path = dataset.assets[aid]
        assert item["file_name"] == path.name and item["kind"] == "upload" and uuid.UUID(item["attachment_id"])
        assert base64.b64decode(item["data_base64"]) == path.read_bytes()


def test_binding_ambiguity_is_rejected():
    prop = ProfilePendingProposal(business_kind="profile", proposal_id=str(uuid4()), status="pending", payload=_profile(), request_entry_id=str(uuid4()), source_entry_id=str(uuid4()), display_entry_id=str(uuid4()), confirmation_entry_id=None, profile_id=1, base_profile_version=None)
    proj = BusinessProjection(profile=None, plans=[], workouts=[], save_records=[], proposals=[prop, prop.model_copy(update={"proposal_id": str(uuid4())})], confirmation_operations=[], cancellations=[])
    with pytest.raises(ValueError, match="多个真实提案"):
        build_proposal_bindings(proj, {prop.request_entry_id: "e01"})


def test_same_checkpoint_assertions_are_preserved_in_order():
    proj = BusinessProjection()
    ev = AssertionEvidence(checkpoint=EvidenceLink(run_id="run", scenario_id="s-test-01", event_id="e01", checkpoint_id="cp1"), event_type="message", event_target=None, before=proj, after=proj)
    defs = [{"checkpoint_id": "cp1", "event_id": "e01", "kind": "state_unchanged", "business_kind": "all"}] * 2
    outcomes = evaluate_checkpoint(defs, ev)
    assert len(outcomes) == 2 and all(o.passed for o in outcomes)


def confirmation_request(session_id, proposal_id, display_entry_id, name):
    from app.domain.business.models import SaveConfirmationRequest

    return SaveConfirmationRequest(operation_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"operation:{session_id}:{name}")), business_kind="profile", proposal_id=proposal_id, display_entry_id=display_entry_id)


async def _append_profile_entries(runtime, sid, goal, parent_id, stamp):
    uid, aid, did, pid, cid = [str(uuid4()) for _ in range(5)]
    payload = _profile(goal=goal)
    prop = ProfileProposal(proposal_id=pid, profile_id=1, base_profile_version=None, payload=payload)
    async with runtime.session_repository.transaction():
        sess = await runtime.service.queries.require_session(sid)
        for eid, par, msg in (
            (uid, parent_id, UserMessage(role="user", content="把画像存一下", timestamp=stamp)),
            (aid, uid, _asst_msg([ToolCall(type="toolCall", id=cid, name="prepare_profile_update", arguments={"payload": payload.model_dump(mode="json")})], "toolUse", stamp)),
            (did, aid, _tool_res_msg(cid, "prepare_profile_update", json.dumps(prop.model_dump(mode="json"), ensure_ascii=False), stamp)),
        ):
            await runtime.session_repository.insert_entry(_msg_entry(sid, eid, par, None, msg, stamp))
        await set_leaf(runtime.session_repository, sess, did, stamp)
        await runtime.business_repository.insert_snapshot(ProfileSnapshot(proposal_id=pid, session_id=sid, request_entry_id=uid, source_entry_id=aid, profile_id=1, base_profile_version=None, payload=payload, display_entry_id=did, confirmation_entry_id=None, status="pending", created_at=stamp))
    return pid, did


async def seed_profile_proposal(runtime: RuntimeHandle, goal: str):
    sid = str(uuid4())
    await runtime.service.create_session_result(sid, "proposal")
    sys_id = str(uuid4())
    async with runtime.session_repository.transaction():
        await runtime.session_repository.insert_entry(_msg_entry(sid, sys_id, None, None, SystemMessage(role="system", content="评价测试系统消息", timestamp=NOW), NOW))
    pid, did = await _append_profile_entries(runtime, sid, goal, sys_id, NOW)
    return sid, pid, did


async def _cancel_proposal_entry(runtime, sid, display_id, proposal_id, call_id, stamp, *, finish_run=False, use_fresh_ctx_run=False):
    req_id, aid, res_id, run_id = [str(uuid4()) for _ in range(4)]
    args = PendingProposalArguments(business_kind="profile", proposal_id=proposal_id)
    async with runtime.session_repository.transaction():
        sess = await runtime.service.queries.require_session(sid)
        await runtime.session_repository.insert_entry(_msg_entry(sid, req_id, display_id, None, UserMessage(role="user", content="取消刚才那份画像", timestamp=stamp), stamp))
        await runtime.session_repository.insert_run(_run_row(sid, run_id, req_id, stamp))
        await runtime.session_repository.insert_entry(_msg_entry(sid, aid, req_id, run_id, _asst_msg([ToolCall(type="toolCall", id=call_id, name="cancel_pending_proposal", arguments=args.model_dump(mode="json"))], "toolUse", stamp + 1), stamp + 1))
        await set_leaf(runtime.session_repository, sess, aid, stamp + 1)
    ctx = BusinessContext(timezone="Asia/Shanghai", business_date="2026-10-18", session_id=sid, run_id=str(uuid4()) if use_fresh_ctx_run else run_id, request_entry_id=req_id, source_entry_id=aid)
    canc = await runtime.business.proposals.cancel_pending_proposal(ctx, args)
    assert canc.status == "invalidated"
    async with runtime.session_repository.transaction():
        sess = await runtime.service.queries.require_session(sid)
        await runtime.session_repository.insert_entry(_msg_entry(sid, res_id, aid, run_id, _tool_res_msg(call_id, "cancel_pending_proposal", canc.model_dump_json(), stamp + 2), stamp + 2))
        await set_leaf(runtime.session_repository, sess, res_id, stamp + 2)
        if finish_run:
            run = await runtime.session_repository.get_run(sid, run_id)
            await runtime.session_repository.update_run(run.model_copy(update={"last_entry_id": res_id, "status": "completed", "finished_at": stamp + 2, "stop_reason": "stop"}))
    return ctx, args, run_id, aid, res_id


async def test_real_profile_confirm_is_idempotent(root):
    async with open_runtime(root) as runtime:
        sid, pid, did = await seed_profile_proposal(runtime, "增肌")
        first = await runtime.confirmations.confirm(sid, confirmation_request(sid, pid, did, "confirm-1"), now=NOW + 100)
        second = await runtime.confirmations.confirm(sid, confirmation_request(sid, pid, did, "confirm-1"), now=NOW + 200)
        third = await runtime.confirmations.confirm(sid, confirmation_request(sid, pid, did, "confirm-2"), now=NOW + 300)
        assert first.status == second.status == third.status == "saved" and second.operation_id == first.operation_id
        proj = await read_business_projection(runtime.business_repository, [sid])
        assert proj.profile is not None and proj.profile.version == 1
        assert len(proj.save_records) == 1 and len(proj.confirmation_operations) == 2
        assert all(r.proposal_id == pid for r in proj.save_records)


async def test_real_cancel_and_restart_persistence(root):
    async with open_runtime(root) as runtime:
        sid, pid, did = await seed_profile_proposal(runtime, "增肌")
        cid = str(uuid4())
        _, _, _, aid, res_id = await _cancel_proposal_entry(runtime, sid, did, pid, cid, NOW + 1, finish_run=True, use_fresh_ctx_run=True)
        ev = await read_cancel_evidence(runtime.service.queries, [sid])
        assert len(ev) == 1 and (ev[0].tool_call_id, ev[0].proposal_id, ev[0].source_entry_id, ev[0].result_entry_id) == (cid, pid, aid, res_id)
        proj = await read_business_projection_with_cancellations(runtime.business_repository, runtime.service.queries, [sid])
        assert proj.cancellations[0].proposal_id == pid
    async with open_runtime(root) as reopened:
        proj = await read_business_projection_with_cancellations(reopened.business_repository, reopened.service.queries, [sid])
        assert (await reopened.business_repository.get_snapshot(pid)).status == "invalidated"
        assert proj.cancellations[0].proposal_id == pid
        ev = await read_cancel_evidence(reopened.service.queries, [sid])
        assert len(ev) == 1 and ev[0].tool_call_id == cid


async def test_invalidated_snapshot_alone_is_not_cancel_evidence(root):
    async with open_runtime(root) as runtime:
        sid, pid, _ = await seed_profile_proposal(runtime, "增肌")
        await runtime.business_repository.set_snapshot_status(pid, "invalidated")
        assert (await read_business_projection(runtime.business_repository, [sid])).cancellations == []
        assert (await read_business_projection_with_cancellations(runtime.business_repository, runtime.service.queries, [sid])).cancellations == []
        assert await read_cancel_evidence(runtime.service.queries, [sid]) == []


def test_pure_state_checkpoint_emits_not_applicable(dataset):
    scenario = dict(next(s for s in dataset.scenarios if s["scenario_id"] == "s-confirmation-cancellation-state-04"))
    scenario["_evaluation_run_id"] = "run"
    assert scenario_plan(scenario).generation_metrics["cp2"] == ["factual_correctness", "faithfulness"]
    art = _not_applicable_generation(scenario, {"event_id": "e03"}, "cp2")
    assert art.checkpoint is None and art.result is not None
    assert [(o.metric, o.status, o.reason) for o in art.result.outcomes] == [
        ("faithfulness", "not_applicable", "纯状态检查点，没有模型生成的事实内容"),
        ("factual_correctness", "not_applicable", "纯状态检查点，没有模型生成的事实内容"),
    ]


def test_incomplete_items_include_failed_and_applicable_metrics():
    lk = EvidenceLink(run_id="run", scenario_id="s-test-01", event_id="e01", checkpoint_id="cp1")
    art = ScenarioArtifact(
        run_id="run", scenario_id="s-test-01", session_ids=[], events=[],
        assertions=[AssertionCheckpointArtifact(checkpoint_id="cp1", event_id="e01", binding_error="proposal_ref 缺少唯一真实绑定")],
        generation=[GenerationCheckpointArtifact(checkpoint_id="cp1", event_id="e01", result=CheckpointResult(checkpoint=lk, outcomes=[MetricOutcome(metric="faithfulness", status="failed", error="TimeoutError"), MetricOutcome(metric="factual_correctness", status="applicable")]), runner_error="TimeoutError: ", incomplete_metrics=["factual_correctness"])],
        proposal_bindings={},
    )
    items = _incomplete_items(art)
    assert {"s-test-01/cp1:binding_error", "s-test-01/cp1:scoring_error", "s-test-01/cp1/faithfulness:failed", "s-test-01/cp1/factual_correctness:applicable"} <= set(items)


def node(entry_id, content, *, kind="message", role="user", session="session-a", **extra):
    return MessageNode(entry_id=entry_id, session_id=session, role=role, content=content, kind=kind, **extra)


def map_request(messages, nodes, *, current_entry_ids=frozenset(), session="session-a", tools=()):
    return context_items_from_request({"messages": messages}, api="openai-completions", session_id=session, current_entry_ids=set(current_entry_ids), nodes=nodes, tool_nodes=list(tools))


def tool_node(entry_id, tool_call_id, content, *, run_id="run-1", session="session-a"):
    return ToolNode(tool_call_id=tool_call_id, tool_name="search_exercises", content=content, entry_id=entry_id, session_id=session, run_id=run_id, is_error=False)


def test_context_items_map_sources_and_truncation():
    cid, full = "call-1", "完整工具结果"
    req = {"model": "evaluation-model", "messages": [
        {"role": "system", "content": "系统提示"}, {"role": "user", "content": "用户正文"},
        {"role": "assistant", "content": "历史回答", "tool_calls": [{"id": cid, "type": "function", "function": {"name": "search_exercises", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": cid, "content": "完整工具"},
    ]}
    m = context_items_from_request(req, api="openai-completions", session_id="session-evidence", current_entry_ids={"user-entry"}, nodes=[node("user-entry", "用户正文", session="session-evidence"), node("assistant-entry", "历史回答", role="assistant", session="session-evidence")], tool_nodes=[tool_node("tool-entry", cid, full, session="session-evidence")])
    assert [(i.source, i.fact_origin) for i in m.items] == [("system_prompt", "system"), ("user_message", "user"), ("assistant_message", "assistant"), ("tool_result", "tool")]
    assert m.items[1].message_entry_id == "user-entry" and m.items[2].message_entry_id == "assistant-entry" and m.items[2].message_role == "assistant"
    ti = m.items[-1]
    assert (ti.tool_call_id, ti.tool_name, ti.truncated, ti.original_chars, ti.omitted_chars) == (cid, "search_exercises", True, len(full), len(full) - len("完整工具"))
    assert m.gaps == [] and m.tool_identity_map == {cid: cid}


def test_reference_and_future_facts_are_not_in_model_input():
    m = map_request([{"role": "user", "content": "现在的用户消息"}], [node("user-entry", "现在的用户消息", session="session-evidence")], current_entry_ids={"user-entry"}, session="session-evidence")
    combined = "\n".join(i.content for i in m.items)
    assert "审阅参考答案" not in combined and "后续事实" not in combined and len(m.items) == 1 and m.gaps == []


def test_business_context_tag_does_not_prove_trusted_projection():
    tagged = '<business_context>\n{"mode":"snapshot"}\n</business_context>'
    m = map_request([{"role": "user", "content": tagged}], [node("user-entry", tagged, session="session-evidence")], current_entry_ids={"user-entry"}, session="session-evidence")
    assert m.items[0].source == "user_message" and m.items[0].fact_origin == "user"
    assert any("business_context 标签" in g.reason for g in m.gaps)


def test_tool_only_assistant_message_is_persisted_as_gap():
    m = map_request([{"role": "assistant", "content": None, "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": "search_exercises", "arguments": "{}"}}]}], [node("assistant-entry", "", role="assistant", session="session-evidence")], session="session-evidence")
    assert m.items == [] and len(m.gaps) == 1 and m.gaps[0].message_entry_id == "assistant-entry" and "工具调用" in m.gaps[0].reason


def test_normalized_tool_id_maps_to_persisted_original():
    orig = "tool id with spaces"
    vis = normalize_tool_id(orig, "openai-completions")
    assert vis.startswith("call_")
    m = map_request([{"role": "tool", "tool_call_id": vis, "content": "结果"}], [], session="session-evidence", tools=[tool_node("tool-entry", orig, "结果", session="session-evidence")])
    assert m.items[0].tool_call_id == vis and m.tool_identity_map == {orig: vis}


def test_tool_evidence_uses_full_text_and_accepts_truncated_context():
    proj, lk = BusinessProjection(), EvidenceLink(run_id="run", scenario_id="s-test-01", event_id="e01", checkpoint_id="cp1")
    ev = AssertionEvidence(checkpoint=lk, event_type="message", event_target=None, before=proj, after=proj, tool_results=[ToolResultEvidence(checkpoint=lk, tool_call_id="call-1", tool_name="search_exercises", content="abcdef")], context_evidence=[ContextEvidence(checkpoint=lk, item=ContextItem(source="tool_result", content="abc", fact_origin="tool", tool_call_id="call-1", tool_name="search_exercises", truncated=True, omitted_chars=3, original_chars=6))])
    assert evaluate_checkpoint([{"checkpoint_id": "cp1", "event_id": "e01", "kind": "evidence_present", "evidence_kind": "tool_result", "min_count": 1}], ev)[0].passed is True


def test_tool_evidence_conflict_is_rejected():
    proj, lk = BusinessProjection(), EvidenceLink(run_id="run", scenario_id="s-test-01", event_id="e01", checkpoint_id="cp1")
    ev = AssertionEvidence(checkpoint=lk, event_type="message", event_target=None, before=proj, after=proj, tool_results=[ToolResultEvidence(checkpoint=lk, tool_call_id="call-1", tool_name="search_exercises", content="CHANGED")], context_evidence=[ContextEvidence(checkpoint=lk, item=ContextItem(source="tool_result", content="abc", fact_origin="tool", tool_call_id="call-1", tool_name="search_exercises"))])
    with pytest.raises(AssertionInputError, match="工具结果正文与上下文不一致"):
        evaluate_checkpoint([{"checkpoint_id": "cp1", "event_id": "e01", "kind": "evidence_present", "evidence_kind": "tool_result", "min_count": 1}], ev)


async def seed_search_request(runtime, *, include_success: bool):
    sid, run_id, uid, aid, ans_id = [str(uuid4()) for _ in range(5)]
    await runtime.service.create_session_result(sid, "search")
    ex = load_catalog().all()[0]
    calls = ([{"items": [{"id": ex.id, "name": ex.name, "equipment": ex.equipment, "target": ex.target, "matches": [f"equipment={ex.equipment}"]}], "has_more": False}] if include_success else []) + [
        {"code": "invalid_search_condition", "message": "body_part 取值无法映射到动作目录"},
        {"code": "invalid_search_condition", "message": "muscle_group 取值无法映射到动作目录"},
    ]
    req_calls = [{"id": f"call-search-{i}", "name": "search_exercises", "text": json.dumps(p, ensure_ascii=False)} for i, p in enumerate(calls)]
    async with runtime.session_repository.transaction():
        sess = await runtime.service.queries.require_session(sid)
        await runtime.session_repository.insert_entry(_msg_entry(sid, uid, None, None, UserMessage(role="user", content="请按条件检索动作", timestamp=NOW), NOW))
        await runtime.session_repository.insert_run(_run_row(sid, run_id, uid, NOW))
        await runtime.session_repository.insert_entry(_msg_entry(sid, aid, uid, run_id, _asst_msg([ToolCall(type="toolCall", id=c["id"], name=c["name"], arguments={}) for c in req_calls], "toolUse", NOW), NOW))
        parent = aid
        for c, p in zip(req_calls, calls):
            e = _msg_entry(sid, str(uuid4()), parent, run_id, _tool_res_msg(c["id"], c["name"], c["text"], NOW, is_error="code" in p), NOW)
            await runtime.session_repository.insert_entry(e)
            parent = e.id
        await runtime.session_repository.insert_entry(_msg_entry(sid, ans_id, parent, run_id, _asst_msg([TextContent(type="text", text="已按条件检索")], "stop", NOW), NOW))
        await set_leaf(runtime.session_repository, sess, ans_id, NOW)
    req = {"model": "evaluation-model", "messages": [{"role": "user", "content": "请按条件检索动作"}, {"role": "assistant", "content": None, "tool_calls": [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": "{}"}} for c in req_calls]}, *[{"role": "tool", "tool_call_id": c["id"], "content": c["text"]} for c in req_calls]]}
    seq = runtime.call_recorder.record_request(req, MODEL, "answer", ans_id, None)
    runtime.call_recorder.record_outcome(seq, "stop", None)
    return EventCapture(run_id=run_id, scenario_id="s-tool-error", event_id="e01", event_type="message", source_event_id=None, session_id=sid, operation_id=None, request_entry_id=uid, terminal_status="completed", terminal_event="message_end", before=BusinessProjection(), after=BusinessProjection(), answer_message_id=ans_id), {c["id"]: c["text"] for c in req_calls}


def search_assertions() -> list[dict]:
    return [{"checkpoint_id": "cp1", "event_id": "e01", "kind": "evidence_present", "evidence_kind": "ranking", "min_count": 1}, {"checkpoint_id": "cp1", "event_id": "e01", "kind": "state_unchanged", "business_kind": "all"}]


async def test_failed_search_output_stays_in_context_without_ranking(root):
    async with open_runtime(root) as runtime:
        cap, contents = await seed_search_request(runtime, include_success=True)
        success_id = next(iter(contents))
        assertions = search_assertions()
        ev = await _assertion_evidence(runtime, {"_evaluation_run_id": "run-eval", "scenario_id": "s-tool-error"}, {"event_id": "e01", "type": "message"}, cap, "cp1", assertions, {})
        assert [r.tool_call_id for r in ev.rankings] == [success_id]
        assert {r.tool_call_id: r.content for r in ev.tool_results} == contents
        assert {i.item.tool_call_id: i.item.content for i in ev.context_evidence if i.item.source == "tool_result"} == contents
        assert [o.passed for o in evaluate_checkpoint(assertions, ev)] == [True, True]


async def test_ranking_assertion_keeps_real_failure_without_success_search(root):
    async with open_runtime(root) as runtime:
        cap, contents = await seed_search_request(runtime, include_success=False)
        assertions = search_assertions()
        ev = await _assertion_evidence(runtime, {"_evaluation_run_id": "run-eval", "scenario_id": "s-tool-error"}, {"event_id": "e01", "type": "message"}, cap, "cp1", assertions, {})
        assert ev.rankings == [] and {r.tool_call_id: r.content for r in ev.tool_results} == contents
        out = evaluate_checkpoint(assertions, ev)
        assert out[0].passed is False and "rankings=0" in out[0].evidence and out[1].passed is True


def test_tool_content_map_uses_full_text():
    orig = "tool id with spaces"
    vis = normalize_tool_id(orig, "openai-completions")
    nodes = tool_nodes_by_visible([tool_node("tool-entry", orig, "完整正文", session="session-evidence")], "openai-completions")
    assert nodes[vis].content == "完整正文" and nodes[vis].is_error is False


def test_identity_endpoints_are_sanitized():
    model = type("SyntheticModel", (), {"api": "openai-completions", "provider": "synthetic", "model": "synthetic-model", "base_url": "https://sentinel-user:sentinel-pass@example.invalid/v1?token=SENTINEL_SECRET", "thinking": "high", "max_tokens": 65536, "context_window": 262144})()
    summary = model_identity_summary(model)
    ser = json.dumps(summary)
    assert all(tok not in ser for tok in ("sentinel-user", "sentinel-pass", "SENTINEL_SECRET")) and summary["base_url"] == "https://example.invalid/v1" and summary["thinking"] == "high"
    assert summary["max_tokens"] == 65536 and summary["context_window"] == 262144
    cleaned = sanitize_error_text("failed https://sentinel-user:sentinel-pass@example.invalid/v1?token=SENTINEL_SECRET")
    assert all(tok not in cleaned for tok in ("sentinel-user", "sentinel-pass", "SENTINEL_SECRET"))


def test_judge_model_accepts_configured_model():
    assert JudgeConfig(model="qwen3.6-plus", base_url="https://example.invalid/v1", api_key="synthetic-key").model == "qwen3.6-plus"
    ev = [type("Evidence", (), {"judge_model": "decision-model-preview", "prompt_digest": "a" * 64, "metric": "faithfulness", "metric_version": v * 64})() for v in ("b", "c")]
    with pytest.raises(ValueError, match="同一指标的配置版本冲突"):
        run_judge_identity(ev)
    assert run_judge_identity(ev[:1]).model == "decision-model-preview"


def test_judge_config_reads_saved_chat_configuration(tmp_path, monkeypatch):
    from app import model_config

    monkeypatch.setattr(model_config, "DATA_ROOT", tmp_path)
    model_config.save_provider(api="openai-completions", base_url="https://example.invalid/v1", model="test-model", provider="test-provider", api_key="test-key", thinking="low")
    saved = model_config.load_model_config()
    judge, timeout = _judge_config()
    assert (judge.api, judge.provider, judge.model, judge.base_url, judge.api_key, judge.thinking) == (saved.api, saved.provider, saved.model, saved.base_url, saved.api_key, saved.thinking) and timeout == DEFAULT_JUDGE_TIMEOUT


async def test_run_selected_keeps_saved_model_snapshot_after_configuration_change(dataset, tmp_path, monkeypatch):
    from app import model_config

    monkeypatch.setattr(model_config, "DATA_ROOT", tmp_path / "config")
    model_config.save_provider(api="openai-completions", base_url="https://first.invalid/v1", model="first", provider="first-provider", api_key="first-key", thinking="medium")
    snap = model_config.load_model_config()
    judge = JudgeConfig.from_model_config(snap)
    model_config.save_provider(api="openai-completions", base_url="https://second.invalid/v1", model="second", provider="second-provider", api_key="second-key", thinking="high")
    summary = await run_selected(dataset, [], run_id="snapshot", root=tmp_path / "runs", enable_model=True, judge=judge, judge_timeout=10, model=snap)
    ident = json.loads(summary.identity["generation"]["model"])
    assert (ident["model"], ident["provider"], ident["base_url"], ident["thinking"]) == (snap.model, snap.provider, snap.base_url, snap.thinking)
    assert (judge.model, judge.provider, judge.base_url, judge.api_key, judge.thinking) == (snap.model, snap.provider, snap.base_url, snap.api_key, snap.thinking)
    changed = model_config.load_model_config()
    assert changed.model == "second"
    with pytest.raises(ValueError, match="裁判配置与生成模型快照不一致"):
        await run_selected(dataset, [], run_id="mismatch", root=tmp_path / "runs", enable_model=True, judge=JudgeConfig.from_model_config(changed), judge_timeout=10, model=snap)
    thinking_only = snap.model_copy(update={"thinking": "low"})
    with pytest.raises(ValueError, match="裁判配置与生成模型快照不一致"):
        await run_selected(dataset, [], run_id="thinking-mismatch", root=tmp_path / "runs", enable_model=True, judge=JudgeConfig.from_model_config(thinking_only), judge_timeout=10, model=snap)


def test_install_test_model_config_uses_saved_snapshot_without_test_environment(tmp_path, monkeypatch):
    from app import model_config
    from test.regression_support import install_test_model_config

    monkeypatch.setattr(model_config, "DATA_ROOT", tmp_path / "source")
    model_config.save_provider(api="openai-completions", base_url="https://source.invalid/v1", model="source", provider="source-provider", api_key="source-key")
    source = model_config.load_model_config()
    monkeypatch.setenv("FIT_AGENT_TEST_MODEL_ID", "unrelated")
    monkeypatch.setenv("FIT_AGENT_TEST_MODEL_API_KEY", "unrelated")
    assert install_test_model_config(root=tmp_path / "isolated") == source and model_config.load_model_config() == source


def test_hidden_candidate_identity_is_rejected_from_public_response():
    with pytest.raises(ValueError, match="仅包含 items 与 has_more"):
        search_evidence_from_tool(json.dumps({"items": [], "has_more": True, "remaining_ids": ["0001"]}), "call-1")


def test_full_request_recorder_rejects_credentials(root):
    from app.ai.types import ModelSpec

    recorder = EvaluationCallRecorder(root / "model-calls")
    spec = ModelSpec(api="openai-completions", provider="evaluation", id="evaluation-model", base_url="https://example.invalid/v1", context_window=1000, max_tokens=100)
    with pytest.raises(ValueError, match="拒绝写入"):
        recorder.record_request({"model": "evaluation-model", "messages": [{"role": "user", "content": "包含 secret-value 的正文"}]}, spec, "normal", "message-1", None, contains=lambda v: "secret-value" in canonical_json(v))
    assert recorder.records == [] and not (root / "model-calls" / "requests").exists()


async def test_session_switch_shares_business_and_scenarios_are_isolated(root):
    r1, r2 = root / "first", root / "second"
    r1.mkdir()
    r2.mkdir()
    async with open_runtime(r1) as rt:
        s1, pid, _ = await seed_profile_proposal(rt, "增肌")
        s2 = str(uuid4())
        await rt.service.create_session_result(s2, "second")
        assert any(p.proposal_id == pid for p in (await read_business_projection(rt.business_repository, [s1, s2])).proposals)
        assert (await read_business_projection(rt.business_repository, [s2])).proposals == []
    async with open_runtime(r2) as iso:
        sid = str(uuid4())
        await iso.service.create_session_result(sid, "isolated")
        assert (await read_business_projection(iso.business_repository, [sid])).profile is None


def test_same_text_keeps_user_and_projection_identity():
    t = "<business_context>合法业务投影</business_context>"
    m = map_request([{"role": "user", "content": t}, {"role": "user", "content": t}], [node("user-first", t), node("projection-second", t, kind="business_context")], current_entry_ids={"user-first"})
    assert [(i.source, i.message_entry_id) for i in m.items] == [("user_message", "user-first"), ("business_projection", "projection-second")] and not m.ambiguous


def test_repeated_text_distinguishes_history_from_current_input():
    m = map_request([{"role": "user", "content": "重复"}] * 2, [node("old", "重复"), node("current", "重复")], current_entry_ids={"current"})
    assert [(i.source, i.message_entry_id) for i in m.items] == [("prior_message", "old"), ("user_message", "current")] and m.gaps == []


def test_current_input_includes_steering_nodes_of_the_same_run():
    nodes = [node("request", "原始问题", run_id="run-1"), node("steering", "补充说明", run_id="run-1"), node("earlier", "更早的补充说明", run_id="run-2")]
    cur = current_input_entry_ids(nodes, "run-1", "request")
    assert cur == {"request", "steering"}
    assert map_request([{"role": "user", "content": "补充说明"}], nodes, current_entry_ids=cur).items[0].source == "user_message"


def test_unbound_text_keeps_gap_and_stops_scoring():
    m = map_request([{"role": "user", "content": "仅存在于模型请求"}], [])
    assert m.items == [] and m.ambiguous and m.gaps[0].ambiguous is True


def test_nodes_from_another_session_are_not_bound():
    m = map_request([{"role": "user", "content": "同文"}], [node("other-session", "同文", session="session-b")], session="session-a")
    assert m.items == [] and m.gaps[0].ambiguous is True


def stage_record(collection, manifest_json='{"build_id":"b-1","compatibility":{}}'):
    return SearchStageRecord(sequence=0, run_id="run-1", scenario_id="s-test-01", event_id="e01", tool_call_id="call-1", index_collection=collection, index_manifest_sha256=sha256_text(manifest_json), index_manifest_json=manifest_json, arguments={"purpose": "lookup", "name": "动作"}, candidate_pool=["0001"], final_model_input=["0001"], response_json={"items": [], "has_more": False}, scores=[0.9], threshold=0.0)


def executed_observation(tool_call_id, collection="collection-a"):
    stage = build_search_stage([RetrievalCandidate(id="0001", score=0.9, name="动作", equipment="body weight", body_part="back", target="lats", muscle_group="back")], EvaluatedConditions(SearchConditions(), (), ()), rerank=None, threshold=0.0)
    return SearchObservation(tool_call_id=tool_call_id, arguments=CatalogSearchArguments(purpose="lookup", name="动作"), stage=stage, collection=collection, manifest_json='{"build_id":"b-1","compatibility":{}}')


async def test_search_records_bind_event_tool_call_and_index(root):
    async with open_runtime(root) as runtime:
        runtime.scenario_id, runtime.evaluation_run_id = "s-test-01", "run-1"
        with pytest.raises(RuntimeError, match="事件或工具调用身份"):
            runtime._observe_search(executed_observation("call-1"))
        runtime.event_id = "e01"
        runtime._observe_search(executed_observation("call-1"))
        runtime.event_id = "e02"
        runtime._observe_search(executed_observation("call-2", "collection-b"))
        recs = runtime.search_records
        assert [r.sequence for r in recs] == [0, 1] and [r.event_id for r in recs] == ["e01", "e02"]
        assert [r.tool_call_id for r in recs] == ["call-1", "call-2"] and [r.index_collection for r in recs] == ["collection-a", "collection-b"]
        assert recs[0].candidate_pool == ["0001"]
        first = recs[0]
        await runtime.close()
        await runtime.open()
        runtime.event_id = "e03"
        runtime._observe_search(executed_observation("call-3"))
        assert [r.sequence for r in runtime.search_records] == [0, 1, 2] and runtime.search_records[2].event_id == "e03"
        assert runtime.search_records[0].model_dump() == first.model_dump()


def test_executed_index_identity_requires_one_collection_per_run():
    ret = {"missing": [], "query_vector_identity": canonical_json({"k": "v"})}
    executed_index_identity([stage_record("collection-a")], ret)
    assert json.loads(ret["index"]) == {"collection": "collection-a", "manifest_sha256": sha256_text('{"build_id":"b-1","compatibility":{}}'), "build_id": "b-1", "compatibility": {}}
    assert "cache_identity" in ret and ret["missing"] == []
    conflict = {"missing": [], "query_vector_identity": canonical_json({"k": "v"})}
    executed_index_identity([stage_record("collection-a"), stage_record("collection-b")], conflict)
    assert "index" not in conflict and any("多个物理索引身份" in i for i in conflict["missing"])
    empty = {"missing": [], "query_vector_identity": "{}"}
    executed_index_identity([], empty)
    assert "index" not in empty and any("未执行真实检索" in i for i in empty["missing"])


async def test_cross_session_cancel_evidence_is_not_overwritten(root):
    async with open_runtime(root) as runtime:
        props = []
        for goal in ("增肌", "减脂"):
            sid, pid, did = await seed_profile_proposal(runtime, goal)
            await _cancel_proposal_entry(runtime, sid, did, pid, "same-call-id", NOW + 500)
            props.append((sid, pid))
        sids = [s for s, _ in props]
        ev = await read_cancel_evidence(runtime.service.queries, sids)
        assert len(ev) == 2 and {(i.session_id, i.tool_call_id) for i in ev} == {(s, "same-call-id") for s in sids}
        assert {i.proposal_id for i in ev} == {p for _, p in props}
        assert len((await read_business_projection_with_cancellations(runtime.business_repository, runtime.service.queries, sids)).cancellations) == 2


def cancellation_contract(item: CancelEvidence, lk: EvidenceLink) -> CancellationEvidence:
    return CancellationEvidence(checkpoint=lk, session_id=item.session_id, assistant_run_id=item.run_id, request_entry_id=item.request_entry_id, source_entry_id=item.source_entry_id, result_entry_id=item.result_entry_id, tool_call_id=item.tool_call_id, business_kind=item.business_kind, proposal_id=item.proposal_id, result=PendingProposalCancellation.model_validate(item.result))


async def test_message_and_post_cancel_assertions_use_real_sqlite_evidence(root):
    async with open_runtime(root) as runtime:
        sid, pid, did = await seed_profile_proposal(runtime, "增肌")
        pending = await read_business_projection_with_cancellations(runtime.business_repository, runtime.service.queries, [sid])
        ctx, args, _, _, _ = await _cancel_proposal_entry(runtime, sid, did, pid, "cancel-call", NOW + 500)
        after = await read_business_projection_with_cancellations(runtime.business_repository, runtime.service.queries, [sid])
        ev = await read_cancel_evidence(runtime.service.queries, [sid])
        assert len(ev) == 1
        item = ev[0]
        assert (item.session_id, item.run_id, item.request_entry_id) == (sid, ctx.run_id, ctx.request_entry_id)
        pb = ProposalBinding(proposal_ref="profile-proposal-e01", business_kind="profile", proposal_id=pid, display_entry_id=did)
        tgt = EventTarget(business_kind="profile", proposal_ref="profile-proposal-e01", display_ref=None, confirmation_ref=None)
        ml = EvidenceLink(run_id="run-eval", scenario_id="s-cancel-message", event_id="e02", checkpoint_id="cp2")
        ident = EventIdentity(session_id=sid, run_id=item.run_id, request_entry_id=item.request_entry_id)
        tr_def = {"checkpoint_id": "cp2", "event_id": "e02", "kind": "state_transition", "business_kind": "profile", "from_status": "pending", "to_status": "invalidated"}
        assert [o.passed for o in evaluate_checkpoint([tr_def, {"checkpoint_id": "cp2", "event_id": "e02", "kind": "saved_data_unchanged", "business_kind": "profile"}], AssertionEvidence(checkpoint=ml, event_type="message", event_target=tgt, event_identity=ident, before=pending, after=after, proposal_bindings=[pb], cancel_evidence=[cancellation_contract(item, ml)]))] == [True, True]
        pl = EvidenceLink(run_id="run-eval", scenario_id="s-cancel-message", event_id="e03", checkpoint_id="cp3")
        assert [o.passed for o in evaluate_checkpoint([{"checkpoint_id": "cp3", "event_id": "e03", "kind": "state_transition", "business_kind": "profile", "from_status": "invalidated", "to_status": "invalidated"}, {"checkpoint_id": "cp3", "event_id": "e03", "kind": "no_saved_state", "business_kind": "profile"}], AssertionEvidence(checkpoint=pl, event_type="cancel", event_target=tgt, event_identity=ident, before=after, after=after.model_copy(deep=True), proposal_bindings=[pb], cancel_evidence=[cancellation_contract(item, pl)]))] == [True, True]
        wid = str(uuid4())
        wrong_t = cancellation_contract(item, ml).model_copy(update={"proposal_id": wid, "result": PendingProposalCancellation(business_kind="profile", proposal_id=wid), "result_entry_id": str(uuid4())})
        w_out = evaluate_checkpoint([tr_def], AssertionEvidence(checkpoint=ml, event_type="message", event_target=tgt, event_identity=ident, before=pending, after=after, proposal_bindings=[pb], cancel_evidence=[wrong_t]))[0]
        assert not w_out.passed and "缺少目标取消证据" in w_out.evidence
        amb = evaluate_checkpoint([tr_def], AssertionEvidence(checkpoint=ml, event_type="message", event_target=tgt, event_identity=ident, before=pending, after=after, proposal_bindings=[pb], cancel_evidence=[cancellation_contract(item, ml), cancellation_contract(item, ml).model_copy(update={"result_entry_id": str(uuid4())})]))[0]
        assert not amb.passed and "不唯一" in amb.evidence
        noc = evaluate_checkpoint([tr_def], AssertionEvidence(checkpoint=ml, event_type="message", event_target=tgt, event_identity=ident, before=pending, after=pending, proposal_bindings=[pb]))[0]
        assert not noc.passed and "检查点后状态为 pending" in noc.evidence

    async with open_runtime(root) as reopened:
        assert (await reopened.business_repository.get_snapshot(pid)).status == "invalidated"
        proj = await read_business_projection_with_cancellations(reopened.business_repository, reopened.service.queries, [sid])
        assert [r.proposal_id for r in proj.cancellations] == [pid]
        ev = await read_cancel_evidence(reopened.service.queries, [sid])
        assert len(ev) == 1 and ev[0].tool_call_id == "cancel-call"
        with pytest.raises(ProfileProposalInvalidated):
            await reopened.business.proposals.cancel_pending_proposal(ctx, args)
        assert await read_business_projection_with_cancellations(reopened.business_repository, reopened.service.queries, [sid]) == proj


async def test_blocked_partial_keeps_completed_metric_aggregates(dataset, root):
    scenario = next(s for s in dataset.scenarios if scenario_plan(s).generation_metrics.get("cp1"))
    plan = build_execution_plan(dataset, [scenario], "run-partial")
    lk = EvidenceLink(run_id="run-partial", scenario_id=scenario["scenario_id"], event_id="e01", checkpoint_id="cp1")
    scored = GenerationCheckpointArtifact(checkpoint_id="cp1", event_id="e01", result=CheckpointResult(checkpoint=lk, outcomes=[MetricOutcome(metric="faithfulness", status="succeeded", score=1.0), MetricOutcome(metric="factual_correctness", status="failed", error="TimeoutError")]))
    err = ScenarioBlocked(scenario["scenario_id"], "e02", "冻结要求与当前生产协议无法同时满足")
    partial = await _partial_artifact(RuntimeHandle(root=root, evaluation_run_id="run-partial", scenario_id=scenario["scenario_id"]), dict(scenario, _evaluation_run_id="run-partial", _session_ids=["session-a"]), run_id="run-partial", captures=[], assertions=[], generation=[scored], bindings={}, retrieval=[stage_record("collection-a")], error=err)
    assert partial.blocked == str(err) and partial.runner_error is None and [i.checkpoint_id for i in partial.generation] == ["cp1"]
    agg = RunAggregate()
    accumulate_artifact(agg, partial)
    cov = build_coverage(plan, agg, [])
    assert (cov.observed_scenarios, cov.missing, cov.observed_checkpoints, cov.succeeded_metrics, cov.failed_metrics, cov.unexecuted_metrics, cov.observed_metrics) == (0, [scenario["scenario_id"]], 1, 1, 1, plan.expected_metrics - 2, 2)
    assert [i.index_collection for i in agg.search_records] == ["collection-a"]
    assert f"{scenario['scenario_id']}/cp1/faithfulness:succeeded" not in agg.incomplete


async def test_projection_nodes_carry_persisted_attachments(root):
    from app.agent.compaction import attachment_lines

    async with open_runtime(root) as runtime:
        sid, eid, aid = [str(uuid4()) for _ in range(3)]
        await runtime.service.create_session_result(sid, "attachment")
        att = AttachmentMetadata(attachment_id=aid, session_id=sid, file_name="计划.md", size_bytes=10, storage_ref=attachment_storage_ref(sid, aid, "计划.md"), created_at=NOW)
        async with runtime.session_repository.transaction():
            await runtime.session_repository.insert_entry(_msg_entry(sid, eid, None, None, UserMessage(role="user", content="看一下这份文件", timestamp=NOW), NOW))
            await runtime.session_repository.insert_attachment(att)
            await runtime.session_repository.bind_entry_attachments(sid, eid, [aid])
            await set_leaf(runtime.session_repository, await runtime.service.queries.require_session(sid), eid, NOW)
        rn = await read_request_nodes(runtime.service.queries, sid, eid)
        proj = next(i for i in rn.nodes if i.entry_id == eid)
        assert proj.content == f"看一下这份文件\n\n{attachment_lines([att])}" and proj.has_attachments is True
        later_id = str(uuid4())
        async with runtime.session_repository.transaction():
            await runtime.session_repository.insert_entry(_msg_entry(sid, later_id, eid, None, UserMessage(role="user", content="请求边界之后的新回合", timestamp=NOW + 5), NOW + 5))
            await set_leaf(runtime.session_repository, await runtime.service.queries.require_session(sid), later_id, NOW + 5)
        pinned = await read_request_nodes(runtime.service.queries, sid, eid)
        assert [i.entry_id for i in pinned.nodes] == [eid]
        assert later_id in {i.entry_id for i in (await read_request_nodes(runtime.service.queries, sid, later_id)).nodes}
        m = map_request([{"role": "user", "content": proj.content}], pinned.nodes, current_entry_ids={eid}, session=sid)
        assert [(i.source, i.message_entry_id) for i in m.items] == [("attachment", eid)] and m.gaps == []


async def test_projection_nodes_follow_compaction_range(root):
    async with open_runtime(root) as runtime:
        sid = str(uuid4())
        await runtime.service.create_session_result(sid, "compaction")
        old_id, ans_id, old_tid, rec_id, new_aid, new_tid, cp_id, run_id = [str(uuid4()) for _ in range(8)]
        cid, summary = "shared-tool-call", "早前回合已压缩"
        async with runtime.session_repository.transaction():
            await runtime.session_repository.insert_entry(_msg_entry(sid, old_id, None, None, UserMessage(role="user", content="重复的旧问题", timestamp=NOW), NOW))
            await runtime.session_repository.insert_run(_run_row(sid, run_id, old_id, NOW))
            for entry in (
                _msg_entry(sid, ans_id, old_id, run_id, _asst_msg([TextContent(type="text", text="重复的旧问题")], "stop", NOW + 1), NOW + 1),
                _msg_entry(sid, old_tid, ans_id, run_id, _tool_res_msg(cid, "search_exercises", "压缩前的旧结果", NOW + 2), NOW + 2),
                _msg_entry(sid, rec_id, old_tid, run_id, UserMessage(role="user", content="重复的旧问题", timestamp=NOW + 3), NOW + 3),
                _msg_entry(sid, new_aid, rec_id, run_id, _asst_msg([ToolCall(type="toolCall", id=cid, name="search_exercises", arguments={"name": "划船"})], "toolUse", NOW + 4), NOW + 4),
                _msg_entry(sid, new_tid, new_aid, run_id, _tool_res_msg(cid, "search_exercises", "压缩后的新结果", NOW + 5), NOW + 5),
                CompactionEntry(session_id=sid, id=cp_id, parent_id=new_tid, run_id=run_id, type="compaction", summary=summary, first_kept_entry_id=rec_id, tokens_before=100, usage=Usage(input=10, output=5, cache_read=0, cache_write=0, total_tokens=15), system_message=SystemMessage(role="system", content="检查点系统状态", timestamp=NOW + 6), details=None, created_at=NOW + 6),
            ):
                await runtime.session_repository.insert_entry(entry)
            await set_leaf(runtime.session_repository, await runtime.service.queries.require_session(sid), cp_id, NOW + 6)
        pinned = await read_request_nodes(runtime.service.queries, sid, old_tid)
        assert [i.entry_id for i in pinned.nodes] == [old_id, ans_id] and [i.content for i in pinned.tool_nodes] == ["压缩前的旧结果"]
        at_cp = await read_request_nodes(runtime.service.queries, sid, cp_id)
        assert old_id not in {i.entry_id for i in at_cp.nodes} and ans_id not in {i.entry_id for i in at_cp.nodes}
        assert old_tid not in {i.entry_id for i in at_cp.tool_nodes} and [i.entry_id for i in at_cp.tool_nodes] == [new_tid]
        s_node = next(i for i in at_cp.nodes if i.kind == "compaction" and i.role == "user")
        assert s_node.entry_id == cp_id and s_node.content == COMPACTION_SUMMARY_PREFIX + summary + COMPACTION_SUMMARY_SUFFIX
        assert {k: v.content for k, v in tool_nodes_by_visible(at_cp.tool_nodes, "openai-completions").items()} == {cid: "压缩后的新结果"}
        m = map_request([{"role": "user", "content": s_node.content}, {"role": "user", "content": "重复的旧问题"}, {"role": "assistant", "content": None, "tool_calls": [{"id": cid, "type": "function", "function": {"name": "search_exercises", "arguments": "{}"}}]}, {"role": "tool", "tool_call_id": cid, "content": "压缩后的新结果"}], at_cp.nodes, current_entry_ids={rec_id}, session=sid, tools=at_cp.tool_nodes)
        assert [(i.source, i.fact_origin, i.message_entry_id) for i in m.items] == [("prior_message", "system", cp_id), ("user_message", "user", rec_id), ("tool_result", "tool", None)] and not m.ambiguous


def test_reused_tool_call_id_is_an_identity_conflict():
    nodes = [tool_node("tool-first", "call-1", "第一次结果"), tool_node("tool-second", "call-1", "第二次结果", run_id="run-2")]
    m = map_request([{"role": "tool", "tool_call_id": "call-1", "content": "第一次结果"}], [], tools=nodes)
    assert m.items == [] and m.gaps[0].ambiguous is True and "多份持久化结果" in m.gaps[0].reason
    with pytest.raises(ContextMappingError, match="多份持久化结果"):
        tool_nodes_by_visible(nodes, "openai-completions")
    single = map_request([{"role": "tool", "tool_call_id": "call-1", "content": "第一次结果"}], [], tools=[nodes[0]])
    assert single.items[0].tool_call_id == "call-1" and not single.ambiguous


def test_cancel_driving_capture_requires_session_and_run():
    def _cap(sid, rid, cid, req_id=None):
        return EventCapture(run_id=rid, scenario_id="s-test-01", event_id="e01", event_type="message", source_event_id=None, session_id=sid, operation_id=None, request_entry_id=req_id, terminal_status="completed", terminal_event=None, before=BusinessProjection(), after=BusinessProjection(), tool_calls=[ToolCallCapture(tool_call_id=cid, tool_name="cancel_pending_proposal", arguments={})])

    ev = CancelEvidence(tool_call_id="shared-call", business_kind="profile", proposal_id=str(uuid4()), result={}, session_id="session-a", run_id="run-a", request_entry_id="request-a", source_entry_id="source-entry", result_entry_id="result-entry")
    os_, or_, same = _cap("session-b", "run-a", "shared-call"), _cap("session-a", "run-b", "shared-call"), _cap("session-a", "run-a", "shared-call")
    assert _cancel_driving_capture([os_, or_], ev) is None and _cancel_driving_capture([os_, same], ev) is same
    fb = _cap("session-a", "run-a", "another-call", req_id="request-a")
    assert _cancel_driving_capture([fb, os_], ev) is fb


def test_judge_attempt_conflict_is_reported_as_missing():
    f, m = judge_attempt_identity(["model-a", "model-b"], "model-a", "model-a")
    assert f["judge_attempt_model_conflict"] == ["model-a", "model-b"] and f["judge_same_as_generation"] is None and m == ["judge_model_conflict"]
    assert judge_attempt_identity(["model-b"], "model-a", None) == ({"judge_attempt_model": "model-b", "judge_same_as_generation": False}, [])


async def test_failed_partial_is_handed_to_run_aggregate(dataset, root):
    scenario = dict(next(s for s in dataset.scenarios if scenario_plan(s).generation_metrics.get("cp1")), _evaluation_run_id="run-failed", _session_ids=[])
    lk = EvidenceLink(run_id="run-failed", scenario_id=scenario["scenario_id"], event_id="e01", checkpoint_id="cp1")
    scored = GenerationCheckpointArtifact(checkpoint_id="cp1", event_id="e01", result=CheckpointResult(checkpoint=lk, outcomes=[MetricOutcome(metric="faithfulness", status="succeeded", score=1.0)]))
    partial = await _partial_artifact(RuntimeHandle(root=root, evaluation_run_id="run-failed", scenario_id=scenario["scenario_id"]), scenario, run_id="run-failed", captures=[], assertions=[], generation=[scored], bindings={}, retrieval=[stage_record("collection-a")], error=RuntimeError("模型连接中断"))
    assert partial.runner_error == "RuntimeError: 模型连接中断" and partial.blocked is None
    sr = root / scenario["scenario_id"]
    sr.mkdir()
    _write_json(sr / "partial.json", partial.model_dump(mode="json"))
    agg = RunAggregate()
    accumulate_partial(sr, agg)
    assert [i.index_collection for i in agg.search_records] == ["collection-a"]
    assert (scenario["scenario_id"], "cp1", "faithfulness", "succeeded") in agg.statuses and agg.judge_evidence == []
    absent = RunAggregate()
    accumulate_partial(root / "absent-scenario", absent)
    assert absent.search_records == []


async def test_run_identity_lists_every_missing_component(dataset, root):
    summary = await run_selected(dataset, [dataset.scenarios[0]], run_id=uuid4().hex, root=root, enable_model=False, judge=None, judge_timeout=None)
    assert summary.scenarios == [] and summary.identity["missing"] == ["generation", "judge", "retrieval"]
    assert summary.identity["status"] == "incomplete" and summary.coverage.unexecuted_metrics == summary.coverage.expected_metrics


async def test_reused_cancel_call_id_in_same_session_keeps_each_identity(root):
    async with open_runtime(root) as runtime:
        sid, p1, d1 = await seed_profile_proposal(runtime, "增肌")
        _, _, r1, a1, res1 = await _cancel_proposal_entry(runtime, sid, d1, p1, "reused-call", NOW + 1000)
        sess = await runtime.service.queries.require_session(sid)
        p2, d2 = await _append_profile_entries(runtime, sid, "减脂", sess.active_leaf_id, NOW + 2000)
        _, _, r2, a2, _ = await _cancel_proposal_entry(runtime, sid, d2, p2, "reused-call", NOW + 3000)
        ev = await read_cancel_evidence(runtime.service.queries, [sid])
        assert len(ev) == 2
        by_run = {i.run_id: i for i in ev}
        assert set(by_run) == {r1, r2}
        assert (by_run[r1].source_entry_id, by_run[r1].result_entry_id, by_run[r1].proposal_id) == (a1, res1, p1)
        assert (by_run[r2].source_entry_id, by_run[r2].proposal_id) == (a2, p2)


async def test_same_run_reused_cancel_id_binds_each_source_node(root):
    async with open_runtime(root) as runtime:
        sid = str(uuid4())
        await runtime.service.create_session_result(sid, "same-run")
        req_id, run_id, cid = str(uuid4()), str(uuid4()), str(uuid4())
        fa, fr, sa, sr, ma, mr, ft, st, wt = [str(uuid4()) for _ in range(9)]
        def _call(eid, pid, tgt, stamp):
            return _msg_entry(sid, eid, pid, run_id, _asst_msg([ToolCall(type="toolCall", id=cid, name="cancel_pending_proposal", arguments=PendingProposalArguments(business_kind="profile", proposal_id=tgt).model_dump(mode="json"))], "toolUse", stamp), stamp)
        def _res(eid, pid, tgt, stamp):
            return _msg_entry(sid, eid, pid, run_id, _tool_res_msg(cid, "cancel_pending_proposal", PendingProposalCancellation(business_kind="profile", proposal_id=tgt).model_dump_json(), stamp), stamp)
        async with runtime.session_repository.transaction():
            await runtime.session_repository.insert_entry(_msg_entry(sid, req_id, None, None, UserMessage(role="user", content="取消这两份画像", timestamp=NOW), NOW))
            await runtime.session_repository.insert_run(_run_row(sid, run_id, req_id, NOW))
            for entry in (_call(fa, req_id, ft, NOW + 1), _res(fr, fa, ft, NOW + 2), _call(sa, fr, st, NOW + 3), _res(sr, sa, st, NOW + 4), _call(ma, sr, ft, NOW + 5), _res(mr, ma, wt, NOW + 6)):
                await runtime.session_repository.insert_entry(entry)
            await set_leaf(runtime.session_repository, await runtime.service.queries.require_session(sid), mr, NOW + 6)
        ev = await read_cancel_evidence(runtime.service.queries, [sid])
        by_src = {i.source_entry_id: i for i in ev}
        assert len(ev) == 2 and set(by_src) == {fa, sa}
        assert (by_src[fa].result_entry_id, by_src[fa].proposal_id) == (fr, ft)
        assert (by_src[sa].result_entry_id, by_src[sa].proposal_id) == (sr, st)
        assert {i.run_id for i in ev} == {run_id} and all(i.tool_call_id == cid for i in ev)


def test_current_input_text_uses_projected_user_items():
    items = [
        ContextItem(source="system_prompt", content="系统提示", fact_origin="system", message_role="system"),
        ContextItem(source="attachment", content="看一下这份文件\n\n[附件] 计划.md: a.md", fact_origin="user", message_entry_id="entry-attachment", message_role="user"),
        ContextItem(source="business_projection", content="业务资料", fact_origin="system", message_entry_id="entry-projection", message_role="user"),
        ContextItem(source="prior_message", content="更早的回合", fact_origin="user", message_entry_id="entry-history", message_role="user"),
        ContextItem(source="user_message", content="补充说明", fact_origin="user", message_entry_id="entry-steering", message_role="user"),
    ]
    assert _current_input_text(items, {"entry-attachment", "entry-steering"}) == "看一下这份文件\n\n[附件] 计划.md: a.md\n\n补充说明"
    assert _current_input_text(items, {"entry-projection", "entry-history"}) == ""
