import json

import pytest
from pydantic import ValidationError

from app.agent.prompts import SYSTEM_PROMPT
from app.agent.tools.business import (
    PREPARE_PROFILE_UPDATE_DESCRIPTION,
    profile_tool_declarations,
)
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
    "goal": "增肌", "experience": "新手",
    "height_cm": 175.5, "body_weight_kg": 70.25,
    "gender": "male",
}


@pytest.mark.parametrize("field", ["goal", "experience", "gender"])
def test_profile_text_and_gender_reject_null(field):
    with pytest.raises(InvalidBusinessPayload) as caught:
        validate_content(ProfileContent, {**PROFILE, field: None})
    assert any(error.path == f"/payload/{field}" for error in caught.value.errors)


@pytest.mark.parametrize("field", ["goal", "experience"])
@pytest.mark.parametrize("value", ["", "   "])
def test_profile_text_rejects_blank(field, value):
    with pytest.raises(InvalidBusinessPayload) as caught:
        validate_content(ProfileContent, {**PROFILE, field: value})
    assert any(error.path == f"/payload/{field}" for error in caught.value.errors)


@pytest.mark.parametrize("value", ["unknown"])
def test_gender_rejects_invalid_enum(value):
    with pytest.raises(InvalidBusinessPayload) as caught:
        validate_content(ProfileContent, {**PROFILE, "gender": value})
    assert any(error.path == "/payload/gender" for error in caught.value.errors)


def test_profile_five_required_schema_and_prompt_contract():
    prepare = next(d for d in profile_tool_declarations() if d.name == "prepare_profile_update")
    props = prepare.parameters["properties"]["payload"]["properties"]
    for field in ("goal", "experience", "gender"):
        assert props[field].get("type") == "string"
        assert '"null"' not in json.dumps(props[field])
    for text in (SYSTEM_PROMPT, prepare.description, PREPARE_PROFILE_UPDATE_DESCRIPTION):
        assert "gender 取 male/female 或 null" not in text
        assert "gender 为 male/female 或 null" not in text


@pytest.mark.parametrize("field", ["height_cm", "body_weight_kg"])
@pytest.mark.parametrize("value", [None, True, "70", 0, -1, float("inf"), float("nan")])
def test_measurements_reject_invalid_values(field, value):
    with pytest.raises(InvalidBusinessPayload) as caught:
        validate_content(ProfileContent, {**PROFILE, field: value})
    assert any(error.path == f"/payload/{field}" for error in caught.value.errors)


@pytest.mark.parametrize("field", ["height_cm", "body_weight_kg"])
def test_measurements_require_keys(field):
    with pytest.raises(InvalidBusinessPayload) as caught:
        validate_content(ProfileContent, {key: value for key, value in PROFILE.items() if key != field})
    assert any(error.path == f"/payload/{field}" for error in caught.value.errors)


def test_five_key_profile_and_precision():
    assert ProfileContent.model_validate(PROFILE).model_dump() == PROFILE
    precise = {**PROFILE, "height_cm": 175.55, "body_weight_kg": 70.125}
    assert ProfileContent.model_validate(precise).model_dump() == precise
    with pytest.raises(ValidationError):
        ProfileContent.model_validate({**PROFILE, "body_weight_measured_on": "2024-02-29"})
    assert "完整五键" in SYSTEM_PROMPT
    assert "body_weight_measured_on" not in SYSTEM_PROMPT
    expected_keys = {"goal", "experience", "height_cm", "body_weight_kg", "gender"}
    for missing in expected_keys:
        with pytest.raises(ValidationError):
            ProfileContent.model_validate({key: value for key, value in PROFILE.items() if key != missing})
    prepare = next(d for d in profile_tool_declarations() if d.name == "prepare_profile_update")
    payload_schema = prepare.parameters["properties"]["payload"]
    assert set(payload_schema["properties"]) == expected_keys
    assert set(payload_schema["required"]) == expected_keys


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
    assert "body_weight_measured_on" not in LEGACY_PROFILE_KEYS
    with pytest.raises(ValidationError):
        ProfileRecord.model_validate({
            "version": 2,
            "content": {**legacy, "body_weight_measured_on": "2024-02-29"},
            "updated_at": 100,
        })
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
