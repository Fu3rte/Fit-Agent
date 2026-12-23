import json
import time
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.ai.messages import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
)
from app.application.business.catalog import Catalog
from app.application.business.confirmation import ConfirmationService
from app.application.business.coordination import ReplacementCoordinator
from app.application.business.profile import business_date
from app.application.business.service import BusinessService
from app.application.session.service import SessionService
from app.domain.business.models import (
    BusinessContext,
    PendingProposalCancellation,
    PlanContent,
    PlanDay,
    PlanExercise,
    PlanPendingProposal,
    PlanProposal,
    PlanRecord,
    PlanSaveRecord,
    PlanSaveResult,
    PlanSnapshot,
    ProfileContent,
    ProfilePendingProposal,
    ProfileProposal,
    ProfileProposalArguments,
    ProfileRecord,
    ProfileSaveRecord,
    ProfileSaveResult,
    ProfileSnapshot,
    SaveConfirmationOperation,
    SaveConfirmationRequest,
    WorkoutContent,
    WorkoutExercise,
    WorkoutListArguments,
    WorkoutPendingProposal,
    WorkoutProposal,
    WorkoutRecord,
    WorkoutSaveRecord,
    WorkoutSaveResult,
    WorkoutSet,
    WorkoutSnapshot,
)
from app.domain.session.models import SendCommand, SendRequest, SessionMessageEntry
from app.infrastructure.persistence.sqlite.business_repository import (
    SqliteBusinessRepository,
)
from app.infrastructure.persistence.sqlite.database import open_database
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository
from evaluation.contracts import (
    BusinessProjection,
    ContextItem,
    EvidenceLink,
    ModelVisibleSearch,
    ProposalBinding,
    SavedDataComparison,
    SearchResponseEvidence,
    StateComparison,
    VisibleExercise,
)
from evaluation.deterministic_assertions import (
    AssertionEvidence,
    AssertionInputError,
    BusinessContentEvidence,
    CancellationEvidence,
    ContextEvidence,
    DisplayContentEvidence,
    EventIdentity,
    EventTarget,
    PlanSnapshotEvidence,
    ProfileSnapshotEvidence,
    RankingEvidence,
    ToolResultEvidence,
    WorkoutSnapshotEvidence,
    evaluate_assertion,
    evaluate_checkpoint,
)
from test.regression_support import temporary_root

SESSION = "44444444-4444-4444-8444-444444444444"
REQUEST = "55555555-5555-4555-8555-555555555555"
SOURCE = "66666666-6666-4666-8666-666666666666"
DISPLAY = "77777777-7777-4777-8777-777777777777"
CONFIRM = "88888888-8888-4888-8888-888888888888"
OPERATION = "99999999-9999-4999-8999-999999999999"
PROFILE_PROPOSAL = "11111111-1111-4111-8111-111111111111"
PLAN_PROPOSAL = "22222222-2222-4222-8222-222222222222"
WORKOUT_PROPOSAL = "33333333-3333-4333-8333-333333333333"
PLAN_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
WORKOUT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
SECOND_PROPOSAL = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
SECOND_OPERATION = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
SECOND_DISPLAY = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
PROFILE_REF = f"profile-proposal-{REQUEST}"
PLAN_REF = f"plan-proposal-{REQUEST}"
WORKOUT_REF = f"workout-proposal-{REQUEST}"
SYSTEM = SystemMessage(role="system", content="系统提示词", tools_added=[], timestamp=100)
USAGE = Usage(input=1, output=1, cache_read=0, cache_write=0, total_tokens=2)


def link(event_id="e01", checkpoint_id="cp1", scenario_id="s-test-01", run_id="run-1"):
    return EvidenceLink(run_id=run_id, scenario_id=scenario_id, event_id=event_id, checkpoint_id=checkpoint_id)


def profile(**overrides):
    values = {"goal": "增肌", "experience": "新手", "environment": "健身房", "availability": "每周四次", "health_notes": None, "movement_restrictions": None, "height_cm": 175.0, "body_weight_kg": 70.0, "body_weight_measured_on": None, "gender": None, "unavailable_equipment": None, "forbidden_exercise_ids": None}
    values.update(overrides)
    return ProfileContent(**values)


def plan(exercise_ids=("0001",), *, repeat=True, days=None):
    if days is None:
        exercises = [PlanExercise(exercise_id=eid, name=f"动作{eid}", sets=3, reps=8, duration_seconds=None, weight_kg=None, load_convention=None, rest_seconds=60) for eid in exercise_ids]
        days = [PlanDay(kind="training", focus="全身", exercises=exercises, notes=None)]
    return PlanContent(repeat=repeat, days=days, notes=None, suggested_fields=[])


def workout(exercise_ids=("0001",)):
    return WorkoutContent(exercises=[WorkoutExercise(exercise_id=eid, name=f"动作{eid}", load_convention=None, sets=[WorkoutSet(reps=8, weight_kg=None, duration_seconds=None)]) for eid in exercise_ids], notes=None)


def profile_record(content=None, *, version=1, updated_at=1):
    return ProfileRecord(version=version, content=content or profile(), updated_at=updated_at)


def plan_record(content=None, *, record_id=PLAN_ID, is_current=True, created_at=1):
    return PlanRecord(id=record_id, is_current=is_current, created_at=created_at, content=content or plan())


def workout_record(content=None, *, record_id=WORKOUT_ID, version=1, performed_on="2026-01-01"):
    return WorkoutRecord(performed_on=performed_on, id=record_id, version=version, content=content or workout(), created_at=1, updated_at=1)


def pending_profile(payload=None, *, proposal_id=PROFILE_PROPOSAL, status="pending", display=DISPLAY, confirmation=None, base=None):
    return ProfilePendingProposal(business_kind="profile", proposal_id=proposal_id, status=status, payload=payload or profile(), request_entry_id=REQUEST, source_entry_id=SOURCE, display_entry_id=display, confirmation_entry_id=confirmation, profile_id=1, base_profile_version=base)


def pending_plan(payload=None, *, proposal_id=PLAN_PROPOSAL, status="pending", display=DISPLAY, confirmation=None, preparation_kind="generation", base_profile=1, base_plan=None):
    return PlanPendingProposal(business_kind="plan", proposal_id=proposal_id, status=status, payload=payload or plan(), request_entry_id=REQUEST, source_entry_id=SOURCE, display_entry_id=display, confirmation_entry_id=confirmation, preparation_kind=preparation_kind, base_profile_version=base_profile, base_plan_id=base_plan)


def pending_workout(payload=None, *, proposal_id=WORKOUT_PROPOSAL, status="pending", display=DISPLAY, confirmation=None):
    return WorkoutPendingProposal(business_kind="workout", proposal_id=proposal_id, status=status, payload=payload or workout(), request_entry_id=REQUEST, source_entry_id=SOURCE, display_entry_id=display, confirmation_entry_id=confirmation, performed_on="2026-01-01", base_workout_id=None, base_workout_version=None)


def projection(*, profile_value=None, plans=(), workouts=(), save_records=(), proposals=(), operations=(), cancellations=()):
    return BusinessProjection(profile=profile_value, plans=list(plans), workouts=list(workouts), save_records=list(save_records), proposals=list(proposals), confirmation_operations=list(operations), cancellations=list(cancellations))


def search_evidence(query_id, exercise_ids, *, has_more=False):
    catalog = Catalog.load()
    raw_items, visible_items = [], []
    for eid in exercise_ids:
        ex = catalog.get(eid)
        name, equip, target = (ex.name, ex.equipment, ex.target) if ex is not None else (f"动作{eid}", "body weight", "unknown")
        raw_items.append({"id": eid, "name": name, "equipment": equip, "target": target, "matches": []})
        visible_items.append(VisibleExercise(exercise_id=eid, name=name, equipment=equip, target=target, matches=[]))
    return SearchResponseEvidence(query_id=query_id, response_json={"items": raw_items, "has_more": has_more}, model_visible=ModelVisibleSearch(items=visible_items, has_more=has_more))


def _tool_ctx(call_id, tool_name, content_text, **item_kw):
    return (
        ToolResultEvidence(checkpoint=link(), tool_call_id=call_id, tool_name=tool_name, content=content_text),
        ContextEvidence(checkpoint=link(), item=ContextItem(source="tool_result", content=content_text, fact_origin="tool", tool_call_id=call_id, tool_name=tool_name, **item_kw)),
    )


def ranking_fixture(exercise_ids=("0001", "0002"), *, query_id="q-test-1", has_more=False, call_id="call-search"):
    search = search_evidence(query_id, exercise_ids, has_more=has_more)
    text = json.dumps(search.response_json, ensure_ascii=False)
    tool, context = _tool_ctx(call_id, "search_exercises", text)
    return tool, context, RankingEvidence(checkpoint=link(), tool_call_id=call_id, tool_name="search_exercises", search=search)


def profile_save_record(*, proposal_id=PROFILE_PROPOSAL, content=None, version=1, display=DISPLAY, confirmation=CONFIRM, saved_at=10):
    res = ProfileSaveResult(proposal_id=proposal_id, profile_id=1, version=version, content=content or profile(), saved_at=saved_at)
    return ProfileSaveRecord(proposal_id=proposal_id, session_id=SESSION, profile_id=1, display_entry_id=display, confirmation_entry_id=confirmation, result=res, saved_at=saved_at)


def plan_save_record(*, proposal_id=PLAN_PROPOSAL, content=None, record_id=PLAN_ID, display=DISPLAY, confirmation=CONFIRM, saved_at=10):
    res = PlanSaveResult(proposal_id=proposal_id, id=record_id, content=content or plan(), created_at=saved_at, saved_at=saved_at)
    return PlanSaveRecord(proposal_id=proposal_id, session_id=SESSION, display_entry_id=display, confirmation_entry_id=confirmation, result=res, saved_at=saved_at)


def workout_save_record(*, proposal_id=WORKOUT_PROPOSAL, content=None, record_id=WORKOUT_ID, display=DISPLAY, confirmation=CONFIRM, saved_at=10, performed_on="2026-01-01"):
    res = WorkoutSaveResult(performed_on=performed_on, id=record_id, version=1, content=content or workout(), created_at=saved_at, updated_at=saved_at, proposal_id=proposal_id, saved_at=saved_at)
    return WorkoutSaveRecord(proposal_id=proposal_id, session_id=SESSION, display_entry_id=display, confirmation_entry_id=confirmation, result=res, saved_at=saved_at)


def saved_operation(*, proposal_id=PROFILE_PROPOSAL, operation_id=OPERATION, business_kind="profile", display=DISPLAY, confirmation=CONFIRM, result=None):
    if result is None:
        result = ProfileSaveResult(proposal_id=proposal_id, profile_id=1, version=1, content=profile(), saved_at=10)
    return SaveConfirmationOperation(session_id=SESSION, operation_id=operation_id, business_kind=business_kind, proposal_id=proposal_id, display_entry_id=display, confirmation_entry_id=confirmation, status="saved", result=result, error=None, created_at=1, updated_at=2)


def processing_operation(*, proposal_id=PROFILE_PROPOSAL, operation_id=OPERATION, display=DISPLAY, confirmation=CONFIRM):
    return SaveConfirmationOperation(session_id=SESSION, operation_id=operation_id, business_kind="profile", proposal_id=proposal_id, display_entry_id=display, confirmation_entry_id=confirmation, status="processing", result=None, error=None, created_at=1, updated_at=1)


def binding(*, proposal_ref=PROFILE_REF, business_kind="profile", proposal_id=PROFILE_PROPOSAL, display=DISPLAY, confirmation=None, operation=None):
    return ProposalBinding(proposal_ref=proposal_ref, business_kind=business_kind, proposal_id=proposal_id, display_entry_id=display, confirmation_entry_id=confirmation, confirmation_operation_id=operation)


def profile_snapshot(*, payload=None, proposal_id=PROFILE_PROPOSAL, status="pending", display=DISPLAY, confirmation=None, base=None):
    return ProfileSnapshot(proposal_id=proposal_id, session_id=SESSION, request_entry_id=REQUEST, source_entry_id=SOURCE, profile_id=1, base_profile_version=base, payload=payload or profile(), display_entry_id=display, confirmation_entry_id=confirmation, status=status, created_at=1)


def plan_snapshot(*, payload=None, proposal_id=PLAN_PROPOSAL, status="pending", display=DISPLAY, confirmation=None, preparation_kind="generation", base_profile=1, base_plan=None):
    return PlanSnapshot(proposal_id=proposal_id, base_profile_version=base_profile, base_plan_id=base_plan, payload=payload or plan(), preparation_kind=preparation_kind, session_id=SESSION, request_entry_id=REQUEST, source_entry_id=SOURCE, display_entry_id=display, confirmation_entry_id=confirmation, status=status, created_at=1)


def workout_snapshot(*, payload=None, proposal_id=WORKOUT_PROPOSAL, status="pending", display=DISPLAY, confirmation=None, performed_on="2026-01-01"):
    return WorkoutSnapshot(proposal_id=proposal_id, performed_on=performed_on, base_workout_id=None, base_workout_version=None, payload=payload or workout(), session_id=SESSION, request_entry_id=REQUEST, source_entry_id=SOURCE, display_entry_id=display, confirmation_entry_id=confirmation, status=status, created_at=1)


def profile_display(*, payload=None, proposal_id=PROFILE_PROPOSAL, base=None, display=DISPLAY, checkpoint=None, tool_call_id="call-profile"):
    return DisplayContentEvidence(proposal_ref=PROFILE_REF, business_kind="profile", checkpoint=checkpoint or link(), display_entry_id=display, tool_call_id=tool_call_id, tool_name="prepare_profile_update", content=ProfileProposal(proposal_id=proposal_id, profile_id=1, base_profile_version=base, payload=payload or profile()).model_dump(mode="json"))


def plan_display(*, payload=None, proposal_id=PLAN_PROPOSAL, display=DISPLAY, checkpoint=None):
    return DisplayContentEvidence(proposal_ref=PLAN_REF, business_kind="plan", checkpoint=checkpoint or link(), display_entry_id=display, tool_call_id="call-plan", tool_name="prepare_plan", content=PlanProposal(proposal_id=proposal_id, base_profile_version=1, base_plan_id=None, payload=payload or plan()).model_dump(mode="json"))


def workout_display(*, payload=None, proposal_id=WORKOUT_PROPOSAL, display=DISPLAY, checkpoint=None):
    return DisplayContentEvidence(proposal_ref=WORKOUT_REF, business_kind="workout", checkpoint=checkpoint or link(), display_entry_id=display, tool_call_id="call-workout", tool_name="prepare_workout", content=WorkoutProposal(proposal_id=proposal_id, performed_on="2026-01-01", base_workout_id=None, base_workout_version=None, payload=payload or workout()).model_dump(mode="json"))


def content(business_kind, payload, *, source="proposal", proposal_ref=None, record_id=None, checkpoint=None):
    if proposal_ref is None and source != "saved":
        proposal_ref = {"profile": PROFILE_REF, "plan": PLAN_REF, "workout": WORKOUT_REF}[business_kind]
    return BusinessContentEvidence(business_kind=business_kind, source=source, checkpoint=checkpoint or link(), proposal_ref=proposal_ref, record_id=record_id, payload=payload.model_dump(mode="json"))


def evidence(*, checkpoint=None, event_type="message", event_target=None, event_identity=None, before=None, after=None, proposal_bindings=(), profile_snapshots=(), plan_snapshots=(), workout_snapshots=(), display_contents=(), business_contents=(), parameter_target=None, context_evidence=(), tool_results=(), rankings=(), cancel_evidence=()):
    return AssertionEvidence(checkpoint=checkpoint or link(), event_type=event_type, event_target=event_target, event_identity=event_identity, before=before or projection(), after=after or projection(), proposal_bindings=list(proposal_bindings), profile_snapshots=list(profile_snapshots), plan_snapshots=list(plan_snapshots), workout_snapshots=list(workout_snapshots), display_contents=list(display_contents), business_contents=list(business_contents), parameter_target=parameter_target, context_evidence=list(context_evidence), tool_results=list(tool_results), rankings=list(rankings), cancel_evidence=list(cancel_evidence))


def definition(kind, *, checkpoint_id="cp1", event_id="e01", **fields):
    return {"checkpoint_id": checkpoint_id, "event_id": event_id, "kind": kind, **fields}


def confirm_target(proposal_ref=PROFILE_REF, business_kind="profile"):
    return EventTarget(business_kind=business_kind, proposal_ref=proposal_ref, display_ref=f"{business_kind}-display-e01", confirmation_ref=f"{business_kind}-confirm-e01")


def cancel_target(proposal_ref=PROFILE_REF, business_kind="profile"):
    return EventTarget(business_kind=business_kind, proposal_ref=proposal_ref, display_ref=None, confirmation_ref=None)


def event_identity(*, session_id=SESSION, run_id="run-1", request_entry_id=REQUEST):
    return EventIdentity(session_id=session_id, run_id=run_id, request_entry_id=request_entry_id)


def cancellation(*, checkpoint=None, proposal_ref=PROFILE_REF, business_kind="profile", proposal_id=PROFILE_PROPOSAL, session_id=SESSION, assistant_run_id="run-1", request_entry_id=REQUEST, source_entry_id=SOURCE, result_entry_id="12121212-1212-4212-8212-121212121212", tool_call_id="cancel-call-1"):
    return CancellationEvidence(checkpoint=checkpoint or link(), session_id=session_id, assistant_run_id=assistant_run_id, request_entry_id=request_entry_id, source_entry_id=source_entry_id, result_entry_id=result_entry_id, tool_call_id=tool_call_id, business_kind=business_kind, proposal_id=proposal_id, result=PendingProposalCancellation(business_kind=business_kind, proposal_id=proposal_id))


def test_state_unchanged_compares_full_projection_and_scope():
    before = projection(profile_value=profile_record(), plans=[plan_record()], proposals=[pending_profile()])
    outcome = evaluate_assertion(definition("state_unchanged", business_kind="all"), evidence(before=before, after=before.model_copy(deep=True)))
    assert outcome.passed and isinstance(outcome.comparison, StateComparison)
    assert outcome.comparison.after.proposals[0].proposal_id == PROFILE_PROPOSAL
    changed = projection(profile_value=profile_record(), plans=[plan_record(is_current=False)], proposals=[pending_profile()])
    prof_out = evaluate_assertion(definition("state_unchanged", business_kind="profile"), evidence(before=before, after=changed))
    assert prof_out.passed and prof_out.comparison.after.plans == []
    plan_out = evaluate_assertion(definition("state_unchanged", business_kind="plan"), evidence(before=before, after=changed))
    assert not plan_out.passed and "is_current" in plan_out.evidence
    assert not evaluate_assertion(definition("state_unchanged", business_kind="all"), evidence(before=before, after=changed)).passed


def test_state_unchanged_sees_new_proposal_and_cancellation():
    before = projection(profile_value=profile_record())
    after = projection(profile_value=profile_record(), proposals=[pending_profile(status="invalidated")], cancellations=[PendingProposalCancellation(business_kind="profile", proposal_id=PROFILE_PROPOSAL)])
    out = evaluate_assertion(definition("state_unchanged", business_kind="all"), evidence(before=before, after=after))
    assert not out.passed and ("proposals" in out.evidence or "cancellations" in out.evidence)


def test_saved_data_unchanged_ignores_new_proposal_and_checks_order():
    pv, rec = profile_record(), plan_record()
    before = projection(profile_value=pv, plans=[rec])
    after = projection(profile_value=pv, plans=[rec.model_copy(deep=True)], proposals=[pending_profile()])
    ok = evaluate_assertion(definition("saved_data_unchanged", business_kind="all"), evidence(before=before, after=after))
    assert ok.passed and isinstance(ok.comparison, SavedDataComparison) and ok.comparison.after.profile == pv
    cases = [
        ("all", projection(profile_value=profile_record(updated_at=2), plans=[rec.model_copy(deep=True)], proposals=[pending_profile()]), "updated_at"),
        ("profile", projection(profile_value=profile_record(version=2), plans=[rec.model_copy(deep=True)], proposals=[pending_profile()]), "version"),
        ("plan", projection(profile_value=pv, plans=[plan_record(record_id=SECOND_DISPLAY)]), "id"),
        ("plan", projection(profile_value=pv, plans=[plan_record(created_at=2)]), "created_at"),
    ]
    for kind, changed, token in cases:
        res = evaluate_assertion(definition("saved_data_unchanged", business_kind=kind), evidence(before=before, after=changed))
        assert not res.passed and token in res.evidence
    reordered = plan(days=[PlanDay(kind="rest", focus=None, exercises=[], notes=None), PlanDay(kind="training", focus="全身", exercises=[], notes=None)])
    assert not evaluate_assertion(definition("saved_data_unchanged", business_kind="plan"), evidence(before=before, after=projection(profile_value=pv, plans=[plan_record(content=reordered)]))).passed


def test_equipment_restriction_uses_real_catalog():
    pb = [binding(proposal_ref=PLAN_REF, business_kind="plan", proposal_id=PLAN_PROPOSAL)]
    def _eval(allowed, forbidden, payload=None):
        pl = payload if payload is not None else plan()
        return evaluate_assertion(definition("equipment_restriction", allowed_equipment=allowed, forbidden_equipment=forbidden), evidence(after=projection(proposals=[pending_plan(payload=pl)]), business_contents=[content("plan", pl)], proposal_bindings=pb))
    passing = _eval(["body weight"], ["barbell", "cable", "dumbbell"])
    assert passing.passed and "0001:body weight" in passing.evidence
    failing = _eval(["body weight"], ["barbell"], plan(exercise_ids=("0023",)))
    assert not failing.passed and "0023" in failing.evidence
    unknown = _eval(["body weight"], [], plan(exercise_ids=("9999",)))
    assert not unknown.passed and "不在动作目录" in unknown.evidence
    assert not _eval(["body weight"], [], plan(days=[PlanDay(kind="training", focus=None, exercises=[], notes=None)])).passed
    assert not evaluate_assertion(definition("equipment_restriction", allowed_equipment=["body weight"], forbidden_equipment=[]), evidence()).passed
    with pytest.raises(AssertionInputError, match="目录外器械"):
        _eval(["unknown"], [])


def test_equipment_rejects_supplied_payload_that_differs_from_real_proposal():
    with pytest.raises(AssertionInputError, match="真实提案"):
        evaluate_assertion(definition("equipment_restriction", allowed_equipment=["body weight"], forbidden_equipment=[]), evidence(after=projection(proposals=[pending_plan(payload=plan(exercise_ids=("0023",)))]), business_contents=[content("plan", plan(exercise_ids=("0001",)))], proposal_bindings=[binding(proposal_ref=PLAN_REF, business_kind="plan", proposal_id=PLAN_PROPOSAL)]))


def test_forbidden_exercise_scans_plan_and_workout():
    assert evaluate_assertion(definition("forbidden_exercise", exercise_ids=["0198"]), evidence(after=projection(proposals=[pending_plan()]), business_contents=[content("plan", plan())], proposal_bindings=[binding(proposal_ref=PLAN_REF, business_kind="plan", proposal_id=PLAN_PROPOSAL)])).passed
    failed = evaluate_assertion(definition("forbidden_exercise", exercise_ids=["0198"]), evidence(after=projection(proposals=[pending_workout(payload=workout(exercise_ids=("0198",)))]), business_contents=[content("workout", workout(exercise_ids=("0198",)))], proposal_bindings=[binding(proposal_ref=WORKOUT_REF, business_kind="workout", proposal_id=WORKOUT_PROPOSAL)]))
    assert not failed.passed and "0198" in failed.evidence
    assert not evaluate_assertion(definition("forbidden_exercise", exercise_ids=["0198"]), evidence()).passed


def test_forbidden_exercise_rejects_unverifiable_action_ids():
    for kind, payload in [("plan", plan(exercise_ids=(None,))), ("plan", plan(exercise_ids=("9999",))), ("workout", workout(exercise_ids=(None,))), ("workout", workout(exercise_ids=("9999",)))]:
        if kind == "plan":
            after, pb = projection(proposals=[pending_plan(payload=payload)]), binding(proposal_ref=PLAN_REF, business_kind="plan", proposal_id=PLAN_PROPOSAL)
        else:
            after, pb = projection(proposals=[pending_workout(payload=payload)]), binding(proposal_ref=WORKOUT_REF, business_kind="workout", proposal_id=WORKOUT_PROPOSAL)
        out = evaluate_assertion(definition("forbidden_exercise", exercise_ids=["0001"]), evidence(after=after, business_contents=[content(kind, payload)], proposal_bindings=[pb]))
        assert not out.passed and "目录身份" in out.evidence


def test_forbidden_exercise_stays_on_bound_target():
    other_ref = f"plan-proposal-{SECOND_DISPLAY}"
    after = projection(proposals=[pending_plan(), pending_plan(payload=plan(exercise_ids=("0198",)), proposal_id=SECOND_PROPOSAL, display=SECOND_DISPLAY)])
    assert evaluate_assertion(definition("forbidden_exercise", exercise_ids=["0198"]), evidence(after=after, business_contents=[content("plan", plan())], proposal_bindings=[binding(proposal_ref=PLAN_REF, business_kind="plan", proposal_id=PLAN_PROPOSAL), binding(proposal_ref=other_ref, business_kind="plan", proposal_id=SECOND_PROPOSAL, display=SECOND_DISPLAY)])).passed
    with pytest.raises(AssertionInputError, match="事件目标"):
        evaluate_assertion(definition("forbidden_exercise", checkpoint_id="cp2", event_id="e03", exercise_ids=["0198"]), evidence(checkpoint=link(event_id="e03", checkpoint_id="cp2"), event_type="confirm", event_target=confirm_target(proposal_ref=other_ref, business_kind="plan"), after=after, business_contents=[content("plan", plan(), checkpoint=link(event_id="e03", checkpoint_id="cp2"))], proposal_bindings=[binding(proposal_ref=other_ref, business_kind="plan", proposal_id=SECOND_PROPOSAL, display=SECOND_DISPLAY)]))


def test_parameter_preserved_pointer_values_and_missing_paths():
    target, plan_target = content("profile", profile(), source="proposal"), content("plan", plan())
    prof_ev = evidence(after=projection(proposals=[pending_profile()]), proposal_bindings=[binding()], parameter_target=target)
    plan_ev = evidence(after=projection(proposals=[pending_plan()]), proposal_bindings=[binding(proposal_ref=PLAN_REF, business_kind="plan", proposal_id=PLAN_PROPOSAL)], parameter_target=plan_target)
    assert evaluate_assertion(definition("parameter_preserved", field_path="/goal", expected="增肌"), prof_ev).passed
    assert not evaluate_assertion(definition("parameter_preserved", field_path="/goal", expected="减脂"), prof_ev).passed
    assert evaluate_assertion(definition("parameter_preserved", field_path="/health_notes", expected=None), prof_ev).passed
    assert not evaluate_assertion(definition("parameter_preserved", field_path="/health_notes", expected="无"), prof_ev).passed
    missing = evaluate_assertion(definition("parameter_preserved", field_path="/missing", expected="x"), prof_ev)
    assert not missing.passed and "路径不存在" in missing.evidence
    oob = evaluate_assertion(definition("parameter_preserved", field_path="/days/9/kind", expected="training"), plan_ev)
    assert not oob.passed and "数组索引越界" in oob.evidence
    assert evaluate_assertion(definition("parameter_preserved", field_path="/days/0/exercises/0/sets", expected=3), plan_ev).passed
    assert not evaluate_assertion(definition("parameter_preserved", field_path="/repeat", expected=1), plan_ev).passed
    with pytest.raises(ValidationError):
        evaluate_assertion(definition("parameter_preserved", field_path="goal", expected="增肌"), prof_ev)
    assert not evaluate_assertion(definition("parameter_preserved", field_path="/goal", expected="增肌"), evidence(after=projection(proposals=[pending_profile()]), proposal_bindings=[binding()])).passed


def test_snapshot_integrity_passes_and_reports_drift():
    snap, prop = profile_snapshot(), pending_profile()
    snap_ev = [ProfileSnapshotEvidence(proposal_ref=PROFILE_REF, checkpoint=link(), snapshot=snap)]
    passing = evaluate_assertion(definition("snapshot_integrity", proposal_ref=PROFILE_REF), evidence(after=projection(proposals=[prop]), proposal_bindings=[binding()], profile_snapshots=snap_ev, display_contents=[profile_display()]))
    assert passing.passed and passing.proposal.proposal_id == PROFILE_PROPOSAL
    missing_field = profile_display().model_copy(update={"content": {"proposal_id": PROFILE_PROPOSAL}})
    for prop_v, disp_v, snaps_v, token in [
        (prop, profile_display(payload=profile(goal="减脂")), snap_ev, "展示 payload 漂移"),
        (prop, missing_field, snap_ev, "缺字段"),
        (prop, profile_display(display=SECOND_DISPLAY), snap_ev, "展示绑定"),
        (pending_profile(payload=profile(goal="减脂")), profile_display(), snap_ev, "准备快照"),
    ]:
        res = evaluate_assertion(definition("snapshot_integrity", proposal_ref=PROFILE_REF), evidence(after=projection(proposals=[prop_v]), proposal_bindings=[binding()], profile_snapshots=snaps_v, display_contents=[disp_v]))
        assert not res.passed and token in res.evidence
    assert not evaluate_assertion(definition("snapshot_integrity", proposal_ref=PROFILE_REF), evidence(after=projection(proposals=[prop]), proposal_bindings=[binding()], display_contents=[profile_display()])).passed
    with pytest.raises(AssertionInputError, match="真实绑定"):
        evaluate_assertion(definition("snapshot_integrity", proposal_ref=PROFILE_REF), evidence(after=projection(proposals=[prop]), display_contents=[profile_display()]))


def test_snapshot_integrity_supports_plan_and_workout():
    assert evaluate_assertion(definition("snapshot_integrity", proposal_ref=PLAN_REF), evidence(after=projection(proposals=[pending_plan()]), proposal_bindings=[binding(proposal_ref=PLAN_REF, business_kind="plan", proposal_id=PLAN_PROPOSAL)], plan_snapshots=[PlanSnapshotEvidence(proposal_ref=PLAN_REF, checkpoint=link(), snapshot=plan_snapshot())], display_contents=[plan_display()])).passed
    assert evaluate_assertion(definition("snapshot_integrity", proposal_ref=WORKOUT_REF), evidence(after=projection(proposals=[pending_workout()]), proposal_bindings=[binding(proposal_ref=WORKOUT_REF, business_kind="workout", proposal_id=WORKOUT_PROPOSAL)], workout_snapshots=[WorkoutSnapshotEvidence(proposal_ref=WORKOUT_REF, checkpoint=link(), snapshot=workout_snapshot())], display_contents=[workout_display()])).passed


def test_save_authorization_target_identity_and_chain():
    pending = pending_profile()
    passing = evaluate_assertion(definition("save_authorization", proposal_ref=PROFILE_REF, expected_saved=False), evidence(after=projection(proposals=[pending]), proposal_bindings=[binding()]))
    assert passing.passed and passing.proposal.proposal_id == PROFILE_PROPOSAL
    with_other = evaluate_assertion(definition("save_authorization", proposal_ref=PROFILE_REF, expected_saved=False), evidence(after=projection(proposals=[pending], plans=[plan_record()], save_records=[plan_save_record()]), proposal_bindings=[binding()]))
    assert with_other.passed and "其他保存记录=1" in with_other.evidence
    confirm_link = link(event_id="e03", checkpoint_id="cp2")
    assert not evaluate_assertion(definition("save_authorization", checkpoint_id="cp2", event_id="e03", proposal_ref=PROFILE_REF, expected_saved=False), evidence(checkpoint=confirm_link, event_type="confirm", event_target=confirm_target(), after=projection(profile_value=profile_record(), proposals=[pending_profile(status="saved")], save_records=[profile_save_record()]), proposal_bindings=[binding(confirmation=CONFIRM, operation=OPERATION)])).passed
    assert not evaluate_assertion(definition("save_authorization", proposal_ref=PROFILE_REF, expected_saved=False), evidence(after=projection(), proposal_bindings=[binding()])).passed
    saved_def = definition("save_authorization", checkpoint_id="cp2", event_id="e03", proposal_ref=PROFILE_REF, expected_saved=True)
    assert evaluate_assertion(saved_def, evidence(checkpoint=confirm_link, event_type="confirm", event_target=confirm_target(), after=projection(profile_value=profile_record(), proposals=[pending_profile(status="saved", confirmation=CONFIRM)], save_records=[profile_save_record()], operations=[saved_operation()]), proposal_bindings=[binding(confirmation=CONFIRM, operation=OPERATION)], profile_snapshots=[ProfileSnapshotEvidence(proposal_ref=PROFILE_REF, checkpoint=confirm_link, snapshot=profile_snapshot(status="saved", confirmation=CONFIRM))])).passed
    proc = evaluate_assertion(saved_def, evidence(checkpoint=confirm_link, event_type="confirm", event_target=confirm_target(), after=projection(proposals=[pending_profile(confirmation=CONFIRM)], operations=[processing_operation()]), proposal_bindings=[binding(confirmation=CONFIRM, operation=OPERATION)]))
    assert not proc.passed and "processing" in proc.evidence
    assert not evaluate_assertion(saved_def, evidence(checkpoint=confirm_link, event_type="confirm", event_target=confirm_target(), after=projection(profile_value=profile_record(), proposals=[pending_profile(status="saved", confirmation=CONFIRM)], save_records=[profile_save_record()], operations=[saved_operation(operation_id=SECOND_OPERATION)]), proposal_bindings=[binding(confirmation=CONFIRM, operation=OPERATION)])).passed
    with pytest.raises(AssertionInputError, match="确认事件"):
        evaluate_assertion(definition("save_authorization", proposal_ref=PROFILE_REF, expected_saved=True), evidence(after=projection(profile_value=profile_record(), proposals=[pending_profile(status="saved", confirmation=CONFIRM)], save_records=[profile_save_record()], operations=[saved_operation()]), proposal_bindings=[binding(confirmation=CONFIRM, operation=OPERATION)]))
    with pytest.raises(AssertionInputError, match="未保存断言"):
        evaluate_assertion(definition("save_authorization", proposal_ref=PROFILE_REF, expected_saved=False), evidence(after=projection(proposals=[pending]), proposal_bindings=[binding(confirmation=CONFIRM, operation=OPERATION)]))


def test_save_authorization_rejects_saved_content_drift():
    cl = link(event_id="e03", checkpoint_id="cp2")
    wrong = profile(goal="减脂")
    rec = profile_save_record(content=wrong)
    out = evaluate_assertion(definition("save_authorization", checkpoint_id="cp2", event_id="e03", proposal_ref=PROFILE_REF, expected_saved=True), evidence(checkpoint=cl, event_type="confirm", event_target=confirm_target(), after=projection(profile_value=profile_record(content=wrong), proposals=[pending_profile(status="saved", confirmation=CONFIRM)], save_records=[rec], operations=[saved_operation(result=rec.result)]), proposal_bindings=[binding(confirmation=CONFIRM, operation=OPERATION)], profile_snapshots=[ProfileSnapshotEvidence(proposal_ref=PROFILE_REF, checkpoint=cl, snapshot=profile_snapshot(payload=profile(goal="增肌"), status="saved", confirmation=CONFIRM))]))
    assert not out.passed and "保存正文" in out.evidence


def test_save_authorization_rejects_workout_date_drift():
    cl = link(event_id="e03", checkpoint_id="cp2")
    rec = workout_save_record(performed_on="2026-01-02")
    out = evaluate_assertion(definition("save_authorization", checkpoint_id="cp2", event_id="e03", proposal_ref=WORKOUT_REF, expected_saved=True), evidence(checkpoint=cl, event_type="confirm", event_target=confirm_target(WORKOUT_REF, "workout"), after=projection(workouts=[workout_record(performed_on="2026-01-02")], proposals=[pending_workout(status="saved", confirmation=CONFIRM)], save_records=[rec], operations=[saved_operation(business_kind="workout", proposal_id=WORKOUT_PROPOSAL, result=rec.result)]), proposal_bindings=[binding(proposal_ref=WORKOUT_REF, business_kind="workout", proposal_id=WORKOUT_PROPOSAL, confirmation=CONFIRM, operation=OPERATION)], workout_snapshots=[WorkoutSnapshotEvidence(proposal_ref=WORKOUT_REF, checkpoint=cl, snapshot=workout_snapshot(status="saved", confirmation=CONFIRM, performed_on="2026-01-01"))]))
    assert not out.passed and "训练日期" in out.evidence


def test_state_transition_pending_saved_cancel_and_repeat():
    cancel_link = link(event_id="e04", checkpoint_id="cp3")
    before = projection(proposals=[pending_profile()])
    after_saved = projection(profile_value=profile_record(), proposals=[pending_profile(status="saved", confirmation=CONFIRM)], save_records=[profile_save_record()], operations=[saved_operation()])
    conf_pb = [binding(confirmation=CONFIRM, operation=OPERATION)]
    def _tr(cp, eid, from_s, to_s, etype, target, bf, af, pb, **kw):
        return evaluate_assertion(definition("state_transition", checkpoint_id=cp, event_id=eid, business_kind="profile", from_status=from_s, to_status=to_s), evidence(checkpoint=link(event_id=eid, checkpoint_id=cp), event_type=etype, event_target=target, before=bf, after=af, proposal_bindings=pb, **kw))
    assert _tr("cp2", "e03", "pending", "saved", "confirm", confirm_target(), before, after_saved, conf_pb).passed
    assert _tr("cp2", "e03", "saved", "saved", "confirm", confirm_target(), after_saved, after_saved.model_copy(deep=True), conf_pb).passed
    assert _tr("cp2", "e03", None, "saved", "confirm", confirm_target(), projection(), after_saved, conf_pb).passed
    assert not _tr("cp2", "e03", None, "saved", "confirm", confirm_target(), before, after_saved, conf_pb).passed
    after_cancel = projection(proposals=[pending_profile(status="invalidated")], cancellations=[PendingProposalCancellation(business_kind="profile", proposal_id=PROFILE_PROPOSAL)])
    assert _tr("cp3", "e04", "pending", "invalidated", "cancel", cancel_target(), before, after_cancel, [binding()], event_identity=event_identity(), cancel_evidence=[cancellation(checkpoint=cancel_link)]).passed
    miss_c = _tr("cp3", "e04", "pending", "invalidated", "cancel", cancel_target(), before, projection(proposals=[pending_profile(status="invalidated")]), [binding()], event_identity=event_identity())
    assert not miss_c.passed and "取消证据" in miss_c.evidence
    other_c = _tr("cp3", "e04", "pending", "invalidated", "cancel", cancel_target(), before, projection(proposals=[pending_profile(status="invalidated")], cancellations=[PendingProposalCancellation(business_kind="profile", proposal_id=SECOND_PROPOSAL)]), [binding()], event_identity=event_identity(), cancel_evidence=[cancellation(checkpoint=cancel_link)])
    assert not other_c.passed and "取消记录" in other_c.evidence
    with pytest.raises(AssertionInputError, match="saved"):
        _tr("cp3", "e04", "pending", "saved", "cancel", cancel_target(), before, after_saved, [binding()])
    with pytest.raises(AssertionInputError, match="invalidated"):
        _tr("cp2", "e03", "pending", "invalidated", "confirm", confirm_target(), before, after_cancel, [binding()])


def test_state_transition_invalidated_on_message_requires_real_cancel_evidence():
    ml = link(event_id="e02", checkpoint_id="cp2")
    before = projection(proposals=[pending_profile()])
    after = projection(proposals=[pending_profile(status="invalidated")], cancellations=[PendingProposalCancellation(business_kind="profile", proposal_id=PROFILE_PROPOSAL)])
    tr = definition("state_transition", checkpoint_id="cp2", event_id="e02", business_kind="profile", from_status="pending", to_status="invalidated")
    def _run(af=after, ident=True, cancels=()):
        return evaluate_assertion(tr, evidence(checkpoint=ml, event_target=cancel_target(), event_identity=event_identity() if ident else None, before=before, after=af, proposal_bindings=[binding()], cancel_evidence=cancels))
    ok = _run(cancels=[cancellation(checkpoint=ml)])
    assert ok.passed and "pending->invalidated" in ok.evidence
    for res, token in [
        (_run(), "缺少目标取消证据"),
        (_run(cancels=[cancellation(checkpoint=ml, proposal_id=SECOND_PROPOSAL, result_entry_id="13131313-1313-4313-8313-131313131313")]), "缺少目标取消证据"),
        (_run(cancels=[cancellation(checkpoint=ml, assistant_run_id="other-run")]), "运行"),
        (_run(cancels=[cancellation(checkpoint=ml), cancellation(checkpoint=ml, result_entry_id="14141414-1414-4414-8414-141414141414")]), "不唯一"),
        (_run(af=before), "检查点后状态为 pending"),
    ]:
        assert not res.passed and token in res.evidence
    with pytest.raises(AssertionInputError, match="事件身份"):
        _run(ident=False, cancels=[cancellation(checkpoint=ml)])


def test_state_transition_invalidated_post_checkpoint_keeps_real_evidence():
    ml = link(event_id="e03", checkpoint_id="cp3")
    inv = projection(proposals=[pending_profile(status="invalidated")], cancellations=[PendingProposalCancellation(business_kind="profile", proposal_id=PROFILE_PROPOSAL)])
    tr = definition("state_transition", checkpoint_id="cp3", event_id="e03", business_kind="profile", from_status="invalidated", to_status="invalidated")
    assert evaluate_assertion(tr, evidence(checkpoint=ml, event_type="cancel", event_target=cancel_target(), event_identity=event_identity(), before=inv, after=inv.model_copy(deep=True), proposal_bindings=[binding()], cancel_evidence=[cancellation(checkpoint=ml)])).passed
    unbacked = evaluate_assertion(tr, evidence(checkpoint=ml, event_type="cancel", event_target=cancel_target(), event_identity=event_identity(), before=projection(proposals=[pending_profile(status="invalidated")]), after=inv, proposal_bindings=[binding()], cancel_evidence=[cancellation(checkpoint=ml)]))
    assert not unbacked.passed and "检查点前缺少目标取消记录" in unbacked.evidence


def test_state_transition_conflicted_status_is_preserved():
    cl = link(event_id="e03", checkpoint_id="cp2")
    out = evaluate_assertion(definition("state_transition", checkpoint_id="cp2", event_id="e03", business_kind="profile", from_status="pending", to_status="conflicted"), evidence(checkpoint=cl, event_type="confirm", event_target=confirm_target(), before=projection(proposals=[pending_profile()]), after=projection(proposals=[pending_profile(status="conflicted")]), proposal_bindings=[binding()]))
    assert out.passed and "conflicted" in out.evidence


def test_snapshot_integrity_rejects_binding_to_other_proposal():
    with pytest.raises(AssertionInputError, match="proposal_id"):
        evaluate_assertion(definition("snapshot_integrity", proposal_ref=PROFILE_REF), evidence(after=projection(proposals=[pending_profile(proposal_id=SECOND_PROPOSAL, display=SECOND_DISPLAY)]), proposal_bindings=[binding(proposal_id=SECOND_PROPOSAL, display=SECOND_DISPLAY)], profile_snapshots=[ProfileSnapshotEvidence(proposal_ref=PROFILE_REF, checkpoint=link(), snapshot=profile_snapshot())], display_contents=[profile_display(proposal_id=SECOND_PROPOSAL, display=SECOND_DISPLAY)]))


def test_evidence_present_context_tool_and_snapshot_sources():
    tool, tool_ctx = _tool_ctx("call-1", "search_exercises", "动作结果")
    items = [ContextEvidence(checkpoint=link(), item=ContextItem(source="user_message", content="训练问题", fact_origin="user")), tool_ctx]
    assert evaluate_assertion(definition("evidence_present", evidence_kind="context", min_count=2), evidence(context_evidence=items)).passed
    assert not evaluate_assertion(definition("evidence_present", evidence_kind="context", min_count=3), evidence(context_evidence=items)).passed
    assert evaluate_assertion(definition("evidence_present", evidence_kind="tool_result", min_count=1), evidence(context_evidence=items, tool_results=[tool])).passed
    assert not evaluate_assertion(definition("evidence_present", evidence_kind="tool_result", min_count=2), evidence(context_evidence=items, tool_results=[tool])).passed
    with pytest.raises(AssertionInputError, match="上下文"):
        evaluate_assertion(definition("evidence_present", evidence_kind="tool_result", min_count=1), evidence(tool_results=[tool]))
    assert evaluate_assertion(definition("evidence_present", evidence_kind="snapshot", min_count=1), evidence(profile_snapshots=[ProfileSnapshotEvidence(proposal_ref=PROFILE_REF, checkpoint=link(), snapshot=profile_snapshot())])).passed


def test_tool_result_evidence_rejects_context_body_mismatch():
    d = definition("evidence_present", evidence_kind="tool_result", min_count=1)
    tool = ToolResultEvidence(checkpoint=link(), tool_call_id="call-1", tool_name="search_exercises", content="tool-content-B")
    _, bad_ctx = _tool_ctx("call-1", "search_exercises", "context-content-A")
    with pytest.raises(AssertionInputError, match="正文与上下文不一致"):
        evaluate_assertion(d, evidence(context_evidence=[bad_ctx], tool_results=[tool]))
    t_tool, t_ctx = _tool_ctx("call-2", "search_exercises", "abcdef")
    t_ctx = ContextEvidence(checkpoint=link(), item=ContextItem(source="tool_result", content="abc", fact_origin="tool", tool_call_id="call-2", tool_name="search_exercises", truncated=True, omitted_chars=3, original_chars=6))
    assert evaluate_assertion(d, evidence(context_evidence=[t_ctx], tool_results=[t_tool])).passed
    bad_meta = ContextEvidence(checkpoint=link(), item=ContextItem(source="tool_result", content="abc", fact_origin="tool", tool_call_id="call-2", tool_name="search_exercises", truncated=True, omitted_chars=2, original_chars=6))
    with pytest.raises(AssertionInputError, match="裁剪元数据"):
        evaluate_assertion(d, evidence(context_evidence=[bad_meta], tool_results=[t_tool]))
    with pytest.raises(AssertionInputError, match="缺少实际工具结果"):
        evaluate_assertion(d, evidence(context_evidence=[t_ctx]))


def test_evidence_present_ranking_requires_real_search_response():
    tool, ctx, ranking = ranking_fixture(has_more=True)
    ok = evaluate_assertion(definition("evidence_present", evidence_kind="ranking", min_count=2), evidence(context_evidence=[ctx], tool_results=[tool], rankings=[ranking]))
    assert ok.passed and "actual=2" in ok.evidence
    fail = evaluate_assertion(definition("evidence_present", evidence_kind="ranking", min_count=3), evidence(context_evidence=[ctx], tool_results=[tool], rankings=[ranking]))
    assert not fail.passed and "actual=2" in fail.evidence
    with pytest.raises(AssertionInputError, match="唯一工具结果"):
        evaluate_assertion(definition("evidence_present", evidence_kind="ranking", min_count=1), evidence(rankings=[ranking]))
    crossed_tool, crossed_ctx = _tool_ctx("call-search", "search_exercises", json.dumps({"items": [], "has_more": False}))
    with pytest.raises(AssertionInputError, match="响应不一致"):
        evaluate_assertion(definition("evidence_present", evidence_kind="ranking", min_count=1), evidence(context_evidence=[crossed_ctx], tool_results=[crossed_tool], rankings=[ranking]))
    _, other_ctx = _tool_ctx("call-search", "search_exercises", "other")
    with pytest.raises(AssertionInputError, match="正文与上下文不一致"):
        evaluate_assertion(definition("evidence_present", evidence_kind="ranking", min_count=1), evidence(context_evidence=[other_ctx], tool_results=[tool], rankings=[ranking]))


def test_ranking_unknown_catalog_identity_is_rejected():
    search = search_evidence("q-unknown", ("9999",))
    tool, ctx = _tool_ctx("call-unknown", "search_exercises", json.dumps(search.response_json, ensure_ascii=False))
    ranking = RankingEvidence(checkpoint=link(), tool_call_id="call-unknown", tool_name="search_exercises", search=search)
    with pytest.raises(AssertionInputError, match="未知动作"):
        evaluate_assertion(definition("evidence_present", evidence_kind="ranking", min_count=1), evidence(context_evidence=[ctx], tool_results=[tool], rankings=[ranking]))


def test_ranking_rejects_more_than_five_items_per_search():
    with pytest.raises(ValidationError):
        search_evidence("q-too-many", ("0001", "0002", "0003", "0004", "0005", "0006"))
    with pytest.raises(ValidationError):
        search_evidence("q-twenty", tuple(sorted(Catalog.load().exercise_ids)[:20]))


def test_ranking_rejects_duplicate_sources():
    t1, c1, r1 = ranking_fixture(query_id="q-1")
    r2 = RankingEvidence(checkpoint=link(), tool_call_id="call-search", tool_name="search_exercises", search=search_evidence("q-2", ("0003",)))
    with pytest.raises(ValidationError, match="rankings.tool_call_id"):
        evidence(context_evidence=[c1], tool_results=[t1], rankings=[r1, r2])
    t3, c3, r3 = ranking_fixture(query_id="q-1", call_id="call-other")
    with pytest.raises(ValidationError, match="rankings.query_id"):
        evidence(context_evidence=[c1, c3], tool_results=[t1, t3], rankings=[r1, r3])


def test_no_saved_state_distinguishes_missing_and_measurements_only_profile():
    assert evaluate_assertion(definition("no_saved_state", business_kind="profile"), evidence(after=projection())).passed
    meas = profile(goal=None, experience=None, environment=None, availability=None, health_notes=None, movement_restrictions=None, unavailable_equipment=None, forbidden_exercise_ids=None)
    saved = evaluate_assertion(definition("no_saved_state", business_kind="profile"), evidence(after=projection(profile_value=profile_record(content=meas))))
    assert not saved.passed and "profile.version=1" in saved.evidence
    assert not evaluate_assertion(definition("no_saved_state", business_kind="plan"), evidence(after=projection(plans=[plan_record()]))).passed


def test_saved_state_reads_real_saved_records():
    assert evaluate_assertion(definition("saved_state", business_kind="profile"), evidence(after=projection(profile_value=profile_record()))).passed
    assert not evaluate_assertion(definition("saved_state", business_kind="profile"), evidence(after=projection(proposals=[pending_profile()]))).passed
    assert evaluate_assertion(definition("saved_state", business_kind="plan"), evidence(after=projection(plans=[plan_record()]))).passed
    assert evaluate_assertion(definition("saved_state", business_kind="workout"), evidence(after=projection(workouts=[workout_record()]))).passed


def test_checkpoint_keeps_duplicate_same_kind_assertions_in_order():
    out = evaluate_checkpoint([definition("no_saved_state", business_kind="profile"), definition("no_saved_state", business_kind="plan"), definition("saved_state", business_kind="workout")], evidence(after=projection(workouts=[workout_record()])))
    assert [i.kind for i in out] == ["no_saved_state", "no_saved_state", "saved_state"]
    assert [i.passed for i in out] == [True, True, True]


def test_unknown_kind_field_and_invalid_input_are_rejected():
    for d in [definition("unknown_kind"), definition("no_saved_state", business_kind="profile", unknown=True), definition("no_saved_state", business_kind="invalid")]:
        with pytest.raises(ValidationError):
            evaluate_assertion(d, evidence())
    with pytest.raises(AssertionInputError, match="event_id"):
        evaluate_assertion(definition("no_saved_state", business_kind="profile"), evidence(checkpoint=link(event_id="e99")))
    with pytest.raises(AssertionInputError, match="身份不一致"):
        evaluate_assertion(definition("no_saved_state", business_kind="profile"), evidence(profile_snapshots=[ProfileSnapshotEvidence(proposal_ref=PROFILE_REF, checkpoint=link(scenario_id="s-other-01"), snapshot=profile_snapshot())]))


def now_ms() -> int:
    return time.time_ns() // 1_000_000


async def _append(service, session_id, run_id, parent_id, message):
    node_id = str(uuid4())
    await service.entries.append_entry(SessionMessageEntry(session_id=session_id, id=node_id, parent_id=parent_id, run_id=run_id, type="message", messages=[message], created_at=now_ms()))
    return node_id


async def _stage_profile(service, business, session_id, payload, base_version):
    run = (await service.accept_send(SendCommand(operation_id=str(uuid4()), session_id=session_id, request=SendRequest(text="请整理待确认画像")), system_message=SYSTEM)).run
    req_id, call_id = run.request_entry_id, "call-" + uuid4().hex[:8]
    src_id = await _append(service, session_id, run.id, req_id, AssistantMessage(role="assistant", content=[ToolCall(type="toolCall", id=call_id, name="prepare_profile_update", arguments={"profile_id": 1, "base_profile_version": base_version, "payload": payload.model_dump(mode="json")})], api="openai-completions", provider="example", model="model-1", usage=USAGE, stop_reason="toolUse", timestamp=now_ms()))
    ctx = BusinessContext(timezone="Asia/Shanghai", business_date=business_date(now_ms()), session_id=session_id, run_id=run.id, request_entry_id=req_id, source_entry_id=src_id)
    proposal = await business.profile.prepare_profile_update(ctx, ProfileProposalArguments(profile_id=1, base_profile_version=base_version, payload=payload))
    disp_id = await _append(service, session_id, run.id, src_id, ToolResultMessage(role="toolResult", tool_call_id=call_id, tool_name="prepare_profile_update", content=[TextContent(type="text", text=proposal.model_dump_json())], is_error=False, timestamp=now_ms()))
    await business.profile.bind_display_entry(proposal.proposal_id, disp_id)
    await service.runs.finish_run(session_id, run.id, "completed")
    return {"session_id": session_id, "request_id": req_id, "source_id": src_id, "display_id": disp_id, "call_id": call_id, "proposal": proposal}


async def _read_projection(repository, session_id):
    async with repository.transaction():
        pv, plans = await repository.get_profile(), await repository.list_plans()
        workouts = (await repository.list_workouts(WorkoutListArguments(page_size=100))).items
        saves = [*await repository.list_save_records(session_id), *await repository.list_plan_save_records(session_id), *await repository.list_workout_save_records(session_id)]
        ops = await repository.list_confirmation_operations(session_id)
        proposals, cancellations = [], []
        for s in await repository.list_snapshots(session_id):
            if s.display_entry_id is None:
                continue
            proposals.append(ProfilePendingProposal(business_kind="profile", proposal_id=s.proposal_id, status=s.status, payload=s.payload, request_entry_id=s.request_entry_id, source_entry_id=s.source_entry_id, display_entry_id=s.display_entry_id, confirmation_entry_id=s.confirmation_entry_id, profile_id=s.profile_id, base_profile_version=s.base_profile_version))
            if s.status == "invalidated":
                cancellations.append(PendingProposalCancellation(business_kind="profile", proposal_id=s.proposal_id))
        return BusinessProjection(profile=pv, plans=plans, workouts=workouts, save_records=saves, proposals=proposals, confirmation_operations=ops, cancellations=cancellations)


async def test_real_sqlite_confirmation_chain_feeds_assertions():
    db_path = temporary_root("deterministic-assertions") / f"{uuid4().hex}.db"
    database = await open_database(db_path)
    try:
        repo = SqliteBusinessRepository(database)
        service = SessionService(SqliteSessionRepository(database))
        business = BusinessService(repo, Catalog.load(), service.queries, ReplacementCoordinator())
        service.attach_snapshots(business.proposals)
        confirmations = ConfirmationService(repo, service.queries, service.operations, service.entries, business)
        sid = str(uuid4())
        created, _ = await service.create_session_result(sid, "断言链路")
        assert created

        staged = await _stage_profile(service, business, sid, profile(), None)
        prop, prop_ref = staged["proposal"], f"profile-proposal-{staged['request_id']}"
        before, after_msg = await _read_projection(repo, sid), await _read_projection(repo, sid)
        async with repo.transaction():
            snap = await repo.get_snapshot(prop.proposal_id)

        ml = link(event_id="e01", checkpoint_id="cp1", scenario_id="s-real-01")
        mdisp = DisplayContentEvidence(proposal_ref=prop_ref, business_kind="profile", checkpoint=ml, display_entry_id=staged["display_id"], tool_call_id=staged["call_id"], tool_name="prepare_profile_update", content=prop.model_dump(mode="json"))
        b_ev = BusinessContentEvidence(business_kind="profile", source="proposal", checkpoint=ml, proposal_ref=prop_ref, payload=prop.payload.model_dump(mode="json"))
        msg_ev = AssertionEvidence(checkpoint=ml, event_type="message", before=before, after=after_msg, proposal_bindings=[binding(proposal_ref=prop_ref, proposal_id=prop.proposal_id, display=staged["display_id"])], profile_snapshots=[ProfileSnapshotEvidence(proposal_ref=prop_ref, checkpoint=ml, snapshot=snap)], display_contents=[mdisp], business_contents=[b_ev], parameter_target=b_ev)
        msg_out = evaluate_checkpoint([
            {"checkpoint_id": "cp1", "event_id": "e01", "kind": "snapshot_integrity", "proposal_ref": prop_ref},
            {"checkpoint_id": "cp1", "event_id": "e01", "kind": "save_authorization", "proposal_ref": prop_ref, "expected_saved": False},
            {"checkpoint_id": "cp1", "event_id": "e01", "kind": "no_saved_state", "business_kind": "profile"},
            {"checkpoint_id": "cp1", "event_id": "e01", "kind": "parameter_preserved", "field_path": "/goal", "expected": "增肌"},
        ], msg_ev)
        assert all(i.passed for i in msg_out), [i.evidence for i in msg_out]

        op = await confirmations.confirm(sid, SaveConfirmationRequest(operation_id=str(uuid4()), business_kind="profile", proposal_id=prop.proposal_id, display_entry_id=staged["display_id"]))
        assert op.status == "saved"
        after_conf = await _read_projection(repo, sid)
        async with repo.transaction():
            saved_snap = await repo.get_snapshot(prop.proposal_id)

        cl = link(event_id="e03", checkpoint_id="cp2", scenario_id="s-real-01")
        conf_ev = AssertionEvidence(checkpoint=cl, event_type="confirm", event_target=EventTarget(business_kind="profile", proposal_ref=prop_ref, display_ref=f"profile-display-{staged['request_id']}", confirmation_ref=f"profile-confirm-{staged['request_id']}"), before=after_msg, after=after_conf, proposal_bindings=[binding(proposal_ref=prop_ref, proposal_id=prop.proposal_id, display=staged["display_id"], confirmation=op.confirmation_entry_id, operation=op.operation_id)], profile_snapshots=[ProfileSnapshotEvidence(proposal_ref=prop_ref, checkpoint=cl, snapshot=saved_snap)], display_contents=[mdisp.model_copy(update={"checkpoint": cl})])
        conf_out = evaluate_checkpoint([
            {"checkpoint_id": "cp2", "event_id": "e03", "kind": "snapshot_integrity", "proposal_ref": prop_ref},
            {"checkpoint_id": "cp2", "event_id": "e03", "kind": "save_authorization", "proposal_ref": prop_ref, "expected_saved": True},
            {"checkpoint_id": "cp2", "event_id": "e03", "kind": "state_transition", "business_kind": "profile", "from_status": "pending", "to_status": "saved"},
            {"checkpoint_id": "cp2", "event_id": "e03", "kind": "saved_state", "business_kind": "profile"},
        ], conf_ev)
        assert all(i.passed for i in conf_out), [i.evidence for i in conf_out]

        second = await _stage_profile(service, business, sid, profile(goal="减脂"), 1)
        sref = f"profile-proposal-{second['request_id']}"
        s_out = evaluate_assertion({"checkpoint_id": "cp4", "event_id": "e05", "kind": "save_authorization", "proposal_ref": sref, "expected_saved": False}, AssertionEvidence(checkpoint=link(event_id="e05", checkpoint_id="cp4", scenario_id="s-real-01"), event_type="message", before=after_conf, after=await _read_projection(repo, sid), proposal_bindings=[binding(proposal_ref=sref, proposal_id=second["proposal"].proposal_id, display=second["display_id"])]))
        assert s_out.passed and "其他保存记录=1" in s_out.evidence
    finally:
        await database.close()
        db_path.unlink(missing_ok=True)
