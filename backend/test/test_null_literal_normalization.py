import asyncio
import json
import random
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.agent import tool as T
from app.agent.tools import common as C
from app.agent.tools.business import (
    bind_plan_import_tools,
    bind_plan_tools,
    bind_profile_tools,
    bind_workout_tools,
    plan_import_tool_declarations,
    plan_tool_declarations,
    profile_tool_declarations,
    workout_tool_declarations,
)
from app.ai.messages import ToolCall
from app.domain.business.models import (
    BusinessContext,
    PlanAdjustmentArguments,
    PlanImportArguments,
    PlanProposalArguments,
)

_MISSING = object()
_NULL_LITERALS = ["None", "none", "null", "NULL", "  null  ", "", "   ", " nOnE "]


def _context() -> BusinessContext:
    return BusinessContext(
        timezone="Asia/Shanghai",
        business_date="2026-12-24",
        session_id=str(uuid4()),
        run_id=str(uuid4()),
        request_entry_id=str(uuid4()),
        source_entry_id=str(uuid4()),
    )


def _bound() -> tuple[dict[str, T.AgentTool], dict[str, Any]]:
    service: Any = SimpleNamespace()
    context = _context()
    tools = {
        **bind_profile_tools(service, context, asyncio.run, {}),
        **bind_workout_tools(service, context, asyncio.run, {}),
        **bind_plan_tools(service, context, asyncio.run, {}),
        **bind_plan_import_tools(service, context, asyncio.run, {}),
    }
    decls = {
        d.name: d
        for d in (
            *profile_tool_declarations(),
            *workout_tool_declarations(),
            *plan_tool_declarations(),
            *plan_import_tool_declarations(),
        )
    }
    return tools, decls


def _prepare(tool_name: str, args: dict[str, Any]) -> T.PreparedToolCall | T.FinalizedToolCall:
    tools, decls = _bound()
    call = ToolCall(type="toolCall", id="call-1", name=tool_name, arguments=args)
    return asyncio.run(T.prepare_tool_call(0, call, tools=tools, declared=decls))


def _profile_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "goal": "增肌",
        "experience": "新手",
        "height_cm": 175.0,
        "body_weight_kg": 70.0,
        "gender": "male",
    }
    payload.update(overrides)
    return payload


def _plan_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "repeat": True,
        "days": [{"kind": "rest", "focus": None, "exercises": [], "notes": None}],
        "notes": None,
        "suggested_fields": [],
    }
    payload.update(overrides)
    return payload


def _workout_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "exercises": [
            {
                "exercise_id": None,
                "name": "深蹲",
                "load_convention": None,
                "sets": [{"reps": 5, "weight_kg": None, "duration_seconds": None}],
            }
        ],
        "notes": None,
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize("literal", _NULL_LITERALS, ids=repr)
def test_declared_nullable_fields_coerce_null_literals(literal: str) -> None:
    original = {"base_profile_version": literal, "base_plan_id": literal, "keep": literal}
    prepared = C.normalize_null_literals("base_profile_version", "base_plan_id")(original)
    assert prepared == {"base_profile_version": None, "base_plan_id": None, "keep": literal}
    assert prepared is not original
    assert original["base_profile_version"] == literal
    assert original["base_plan_id"] == literal


@pytest.mark.parametrize("value", ["None", "null", "", "   ", "  nUlL  "])
def test_undeclared_free_text_fields_are_untouched(value: str) -> None:
    args = {
        "base_plan_id": "None",
        "notes": value,
        "goal": value,
        "payload": {"notes": value},
    }
    prepared = C.normalize_null_literals("base_plan_id")(args)
    assert prepared["base_plan_id"] is None
    assert prepared["notes"] == value
    assert prepared["goal"] == value
    assert prepared["payload"] == {"notes": value}
    assert prepared["payload"] is args["payload"]


@pytest.mark.parametrize("value", [0, 1, False, True, [], {}, 0.0, None], ids=repr)
def test_non_string_values_are_preserved(value: Any) -> None:
    args = {"base_plan_id": value, "base_workout_version": value}
    prepared = C.normalize_null_literals("base_plan_id", "base_workout_version")(args)
    assert prepared["base_plan_id"] == value
    assert type(prepared["base_plan_id"]) is type(value)
    assert prepared["base_workout_version"] == value
    assert type(prepared["base_workout_version"]) is type(value)


@pytest.mark.parametrize("literal", _NULL_LITERALS, ids=repr)
def test_non_null_required_field_stays_string_and_fails_plan_validation(literal: str) -> None:
    args = {"base_profile_version": literal, "base_plan_id": "null", "payload": _plan_payload()}
    tools, _ = _bound()
    prepared = T.prepare_arguments(
        tools["prepare_plan"], ToolCall(type="toolCall", id="c", name="prepare_plan", arguments=args)
    )
    assert prepared["base_profile_version"] == literal
    assert prepared["base_plan_id"] is None
    with pytest.raises(ValidationError) as exc_info:
        T.validate_arguments(tools["prepare_plan"], prepared)
    assert any(err["loc"] == ("base_profile_version",) for err in exc_info.value.errors())

    outcome = _prepare("prepare_plan", args)
    assert isinstance(outcome, T.FinalizedToolCall)
    assert outcome.message.is_error is True
    assert outcome.error_code == "invalid_arguments"
    assert "base_profile_version" in outcome.message.content[0].text


@pytest.mark.parametrize("literal", _NULL_LITERALS, ids=repr)
def test_non_null_required_field_stays_string_and_fails_adjustment_validation(literal: str) -> None:
    args = {"base_profile_version": literal, "base_plan_id": "None", "payload": _plan_payload()}
    tools, _ = _bound()
    prepared = T.prepare_arguments(
        tools["prepare_plan_adjustment"],
        ToolCall(type="toolCall", id="c", name="prepare_plan_adjustment", arguments=args),
    )
    assert prepared["base_profile_version"] == literal
    assert prepared["base_plan_id"] is None
    with pytest.raises(ValidationError) as exc_info:
        T.validate_arguments(tools["prepare_plan_adjustment"], prepared)
    assert any(err["loc"] == ("base_profile_version",) for err in exc_info.value.errors())

    outcome = _prepare("prepare_plan_adjustment", args)
    assert isinstance(outcome, T.FinalizedToolCall)
    assert outcome.message.is_error is True
    assert outcome.error_code == "invalid_arguments"
    assert "base_profile_version" in outcome.message.content[0].text


@pytest.mark.parametrize("literal", _NULL_LITERALS, ids=repr)
def test_prepare_profile_update_integration(literal: str) -> None:
    args = {
        "profile_id": 1,
        "base_profile_version": literal,
        "payload": _profile_payload(goal="None"),
    }
    outcome = _prepare("prepare_profile_update", args)
    assert isinstance(outcome, T.PreparedToolCall)
    assert outcome.arguments.base_profile_version is None
    assert outcome.arguments.payload.goal == "None"


@pytest.mark.parametrize("literal", _NULL_LITERALS, ids=repr)
def test_prepare_workout_integration(literal: str) -> None:
    args = {
        "performed_on": "2026-12-24",
        "base_workout_id": literal,
        "base_workout_version": literal,
        "payload": _workout_payload(notes="null"),
    }
    outcome = _prepare("prepare_workout", args)
    assert isinstance(outcome, T.PreparedToolCall)
    assert outcome.arguments.base_workout_id is None
    assert outcome.arguments.base_workout_version is None
    assert outcome.arguments.payload.notes == "null"


@pytest.mark.parametrize("literal", _NULL_LITERALS, ids=repr)
def test_prepare_plan_integration(literal: str) -> None:
    args = {
        "base_profile_version": 1,
        "base_plan_id": literal,
        "payload": _plan_payload(notes="None"),
    }
    outcome = _prepare("prepare_plan", args)
    assert isinstance(outcome, T.PreparedToolCall)
    assert outcome.arguments.base_plan_id is None
    assert outcome.arguments.payload.notes == "None"
    assert outcome.arguments.payload.days[0].notes is None


@pytest.mark.parametrize("literal", _NULL_LITERALS, ids=repr)
def test_prepare_plan_import_integration(literal: str) -> None:
    args = {
        "base_profile_version": literal,
        "base_plan_id": literal,
        "payload": _plan_payload(notes=""),
    }
    outcome = _prepare("prepare_plan_import", args)
    assert isinstance(outcome, T.PreparedToolCall)
    assert outcome.arguments.base_profile_version is None
    assert outcome.arguments.base_plan_id is None
    assert outcome.arguments.payload.notes == ""


@pytest.mark.parametrize("literal", _NULL_LITERALS, ids=repr)
def test_prepare_plan_adjustment_integration(literal: str) -> None:
    args = {
        "base_profile_version": 1,
        "base_plan_id": literal,
        "payload": _plan_payload(notes="null"),
    }
    outcome = _prepare("prepare_plan_adjustment", args)
    assert isinstance(outcome, T.PreparedToolCall)
    assert outcome.arguments.base_profile_version == 1
    assert outcome.arguments.base_plan_id is None
    assert outcome.arguments.payload.notes == "null"


def test_missing_declared_field_is_not_injected() -> None:
    args = {"payload": _plan_payload()}
    prepared = C.normalize_null_literals("base_plan_id")(args)
    assert "base_plan_id" not in prepared


def _adjustment_args(version: Any = 1, plan_id: Any = None) -> dict[str, Any]:
    data: dict[str, Any] = {"base_plan_id": plan_id, "payload": _plan_payload()}
    if version is not _MISSING:
        data["base_profile_version"] = version
    return data


def _contains_null(node: Any) -> bool:
    if isinstance(node, dict):
        return node.get("type") == "null" or any(_contains_null(v) for v in node.values())
    if isinstance(node, list):
        return any(_contains_null(item) for item in node)
    return False


def test_adjustment_schema_requires_non_null_positive_base_profile_version() -> None:
    schema = PlanAdjustmentArguments.model_json_schema()
    assert "base_profile_version" in schema["required"]
    prop = schema["properties"]["base_profile_version"]
    assert prop["type"] == "integer" and prop["exclusiveMinimum"] == 0
    assert not _contains_null(prop)
    assert _contains_null(schema["properties"]["base_plan_id"])

    import_schema = PlanImportArguments.model_json_schema()
    assert "base_profile_version" in import_schema["required"]
    assert _contains_null(import_schema["properties"]["base_profile_version"])
    proposal_schema = PlanProposalArguments.model_json_schema()
    proposal_prop = proposal_schema["properties"]["base_profile_version"]
    assert proposal_prop["type"] == "integer" and proposal_prop["exclusiveMinimum"] == 0

    tools, decls = _bound()
    expected = T._inline_refs(schema)
    assert decls["prepare_plan_adjustment"].parameters == expected
    assert tools["prepare_plan_adjustment"].definition().parameters == expected
    first = next(d for d in plan_import_tool_declarations() if d.name == "prepare_plan_adjustment")
    second = next(d for d in plan_import_tool_declarations() if d.name == "prepare_plan_adjustment")
    assert first.parameters == second.parameters
    assert json.dumps(decls["prepare_plan_adjustment"].parameters, sort_keys=True) == json.dumps(expected, sort_keys=True)


@pytest.mark.parametrize("version", [None, "None", "null", "", 0, -1, -100, _MISSING], ids=lambda v: "missing" if v is _MISSING else repr(v))
def test_adjustment_rejects_invalid_base_profile_version_at_validation_stage(version: Any) -> None:
    tools, _ = _bound()
    tool = tools["prepare_plan_adjustment"]
    raw = _adjustment_args(version)
    prepared_args = T.prepare_arguments(tool, ToolCall(type="toolCall", id="c", name=tool.name, arguments=raw))
    with pytest.raises(ValidationError) as exc_info:
        T.validate_arguments(tool, prepared_args)
    assert any(err["loc"] and err["loc"][0] == "base_profile_version" for err in exc_info.value.errors())

    outcome = _prepare("prepare_plan_adjustment", raw)
    assert isinstance(outcome, T.FinalizedToolCall)
    assert outcome.message.is_error is True
    assert outcome.error_code == "invalid_arguments"
    assert "base_profile_version" in outcome.message.content[0].text


def test_adjustment_preprocessor_only_converts_base_plan_id_none() -> None:
    tools, _ = _bound()
    tool = tools["prepare_plan_adjustment"]
    prepared = T.prepare_arguments(tool, ToolCall(type="toolCall", id="c", name=tool.name, arguments=_adjustment_args("None", "None")))
    assert prepared["base_profile_version"] == "None"
    assert prepared["base_plan_id"] is None


def test_plan_import_still_allows_null_base_profile_version() -> None:
    parsed = PlanImportArguments.model_validate(_adjustment_args(None))
    assert parsed.base_profile_version is None
    for version in (None, "None"):
        outcome = _prepare("prepare_plan_import", _adjustment_args(version, "None"))
        assert isinstance(outcome, T.PreparedToolCall)
        assert outcome.arguments.base_profile_version is None
        assert outcome.arguments.base_plan_id is None


def test_valid_adjustment_version_and_nullable_plan_id_pass() -> None:
    rng = random.Random(0)
    valid_versions = [1, 2, 99, 2**31, *(rng.randint(1, 10**9) for _ in range(200))]
    for version in valid_versions:
        parsed = PlanAdjustmentArguments.model_validate(_adjustment_args(version, None))
        assert parsed.base_profile_version == version
        outcome = _prepare("prepare_plan_adjustment", _adjustment_args(version, None))
        assert isinstance(outcome, T.PreparedToolCall)
        assert outcome.arguments.base_profile_version == version
        assert outcome.arguments.base_plan_id is None

    bad_versions = [0, *(-rng.randint(1, 10**6) for _ in range(200))]
    for version in bad_versions:
        with pytest.raises(ValidationError) as exc_info:
            PlanAdjustmentArguments.model_validate(_adjustment_args(version, None))
        assert any(err["loc"] == ("base_profile_version",) for err in exc_info.value.errors())

    plan_id = str(uuid4())
    assert PlanAdjustmentArguments.model_validate(_adjustment_args(1, plan_id)).base_plan_id == plan_id
