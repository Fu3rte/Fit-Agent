import pytest
from pydantic import ValidationError

from app.agent.prompts import SYSTEM_PROMPT
from app.application.business.plans import PlanService
from app.application.business.profile import validate_content
from app.domain.business.errors import (
    InvalidBusinessPayload,
    ProfileRequired,
    ProfileVersionConflict,
)
from app.domain.business.models import (
    LEGACY_PROFILE_KEYS,
    PlanSnapshot,
    ProfileContent,
    ProfileRecord,
    ProfileSaveRecord,
    ProfileSnapshot,
)

PROFILE = {
    "goal": None, "experience": None,
    "height_cm": 175.5, "body_weight_kg": 70.25, "body_weight_measured_on": "2024-02-29",
    "gender": None,
}


@pytest.mark.parametrize("field", ["height_cm", "body_weight_kg"])
@pytest.mark.parametrize("value", [None, True, "70", 0, -1, float("inf"), float("nan")])
def test_measurements_reject_invalid_values(field, value):
    with pytest.raises(InvalidBusinessPayload) as caught:
        validate_content(ProfileContent, {**PROFILE, field: value})
    assert any(error.path == f"/payload/{field}" for error in caught.value.errors)


@pytest.mark.parametrize("field", ["height_cm", "body_weight_kg", "body_weight_measured_on"])
def test_measurements_require_keys(field):
    with pytest.raises(InvalidBusinessPayload) as caught:
        validate_content(ProfileContent, {key: value for key, value in PROFILE.items() if key != field})
    assert any(error.path == f"/payload/{field}" for error in caught.value.errors)


def test_measurement_date_and_precision():
    assert ProfileContent.model_validate(PROFILE).model_dump() == PROFILE
    assert ProfileContent.model_validate({**PROFILE, "body_weight_measured_on": None}).body_weight_measured_on is None
    for value in ("2023-02-29", "2024-2-29", "tomorrow"):
        with pytest.raises(ValidationError):
            ProfileContent.model_validate({**PROFILE, "body_weight_measured_on": value})
    assert "仅更新身高时保留体重及其日期" in SYSTEM_PROMPT
    assert "更新体重时记录本次测量日期，未提供则置 null" in SYSTEM_PROMPT


def test_plan_profile_basis():
    service = object.__new__(PlanService)
    profile = ProfileRecord(version=1, content=ProfileContent.model_validate(PROFILE), updated_at=1)
    for kind in ("generation", "adjustment"):
        assert isinstance(service._plan_profile_conflict(None, None, kind), ProfileRequired)
        assert service._plan_profile_conflict(profile, 1, kind) is None
        assert isinstance(service._plan_profile_conflict(profile, 2, kind), ProfileVersionConflict)
    assert service._plan_profile_conflict(None, None, "import") is None
    assert "生成和调整" in str(ProfileRequired())


def test_adjustment_snapshot_requires_saved_profile_version():
    snapshot = {
        "proposal_id": "00000000-0000-4000-8000-000000000001",
        "session_id": "00000000-0000-4000-8000-000000000002",
        "request_entry_id": "00000000-0000-4000-8000-000000000003",
        "source_entry_id": "00000000-0000-4000-8000-000000000004",
        "base_profile_version": None, "base_plan_id": None,
        "payload": {"repeat": None, "days": [{"kind": "rest", "focus": None, "exercises": [], "notes": None}],
                    "notes": None, "suggested_fields": []},
        "status": "pending", "created_at": 1,
    }
    for kind in ("generation", "adjustment"):
        with pytest.raises(ValidationError):
            PlanSnapshot.model_validate({**snapshot, "preparation_kind": kind})
    assert PlanSnapshot.model_validate({**snapshot, "preparation_kind": "import"}).base_profile_version is None


def test_profile_rejects_removed_keys_on_write_and_strips_on_legacy_read():
    legacy = {
        **PROFILE,
        "environment": "健身房",
        "availability": "每周四次",
        "health_notes": "无伤病",
        "movement_restrictions": "无",
        "unavailable_equipment": ["barbell"],
        "forbidden_exercise_ids": ["0001"],
    }
    assert set(legacy) - set(PROFILE) == LEGACY_PROFILE_KEYS
    for key in LEGACY_PROFILE_KEYS:
        with pytest.raises(ValidationError):
            ProfileContent.model_validate({**PROFILE, key: legacy[key]})
    record = ProfileRecord.model_validate({"version": 2, "content": legacy, "updated_at": 100})
    assert record.content.model_dump() == PROFILE
    with pytest.raises(ValidationError):
        ProfileRecord.model_validate({"version": 2, "content": {**legacy, "unknown_key": 1}, "updated_at": 100})
    snap = ProfileSnapshot.model_validate({
        "proposal_id": "00000000-0000-4000-8000-000000000001",
        "session_id": "00000000-0000-4000-8000-000000000002",
        "request_entry_id": "00000000-0000-4000-8000-000000000003",
        "source_entry_id": "00000000-0000-4000-8000-000000000004",
        "profile_id": 1,
        "base_profile_version": None,
        "payload": legacy,
        "status": "pending",
        "created_at": 100,
    })
    assert snap.payload.model_dump() == PROFILE
    save_rec = ProfileSaveRecord.model_validate({
        "proposal_id": "00000000-0000-4000-8000-000000000001",
        "session_id": "00000000-0000-4000-8000-000000000002",
        "profile_id": 1,
        "display_entry_id": "00000000-0000-4000-8000-000000000005",
        "confirmation_entry_id": "00000000-0000-4000-8000-000000000006",
        "saved_at": 100,
        "result": {
            "proposal_id": "00000000-0000-4000-8000-000000000001",
            "profile_id": 1,
            "version": 2,
            "content": legacy,
            "saved_at": 100,
        },
    })
    assert save_rec.result.content.model_dump() == PROFILE
