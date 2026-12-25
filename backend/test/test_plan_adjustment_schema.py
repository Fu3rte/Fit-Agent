import asyncio
import json
import random
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.agent import tool as T
from app.agent.tools.plan_import import (
    bind_plan_import_tools,
    plan_import_tool_declarations,
)
from app.ai.messages import ToolCall
from app.domain.business.models import (
    BusinessContext,
    PlanAdjustmentArguments,
    PlanImportArguments,
    PlanProposalArguments,
)

_MISSING = object()


def _payload() -> dict[str, Any]:
    return {
        "repeat": True,
        "days": [{"kind": "rest", "focus": None, "exercises": [], "notes": None}],
        "notes": None,
        "suggested_fields": [],
    }


def _args(version: Any = 1, plan_id: Any = None) -> dict[str, Any]:
    data: dict[str, Any] = {"base_plan_id": plan_id, "payload": _payload()}
    if version is not _MISSING:
        data["base_profile_version"] = version
    return data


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
    tools = bind_plan_import_tools(service, _context(), asyncio.run, {})
    decls = {d.name: d for d in plan_import_tool_declarations()}
    return tools, decls


def _prepare(tool_name: str, args: dict[str, Any]) -> T.PreparedToolCall | T.FinalizedToolCall:
    tools, decls = _bound()
    call = ToolCall(type="toolCall", id="call-1", name=tool_name, arguments=args)
    return asyncio.run(T.prepare_tool_call(0, call, tools=tools, declared=decls))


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
    raw = _args(version)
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
    prepared = T.prepare_arguments(tool, ToolCall(type="toolCall", id="c", name=tool.name, arguments=_args("None", "None")))
    assert prepared["base_profile_version"] == "None"
    assert prepared["base_plan_id"] is None


def test_plan_import_still_allows_null_base_profile_version() -> None:
    parsed = PlanImportArguments.model_validate(_args(None))
    assert parsed.base_profile_version is None
    for version in (None, "None"):
        outcome = _prepare("prepare_plan_import", _args(version, "None"))
        assert isinstance(outcome, T.PreparedToolCall)
        assert outcome.arguments.base_profile_version is None
        assert outcome.arguments.base_plan_id is None


def test_valid_adjustment_version_and_nullable_plan_id_pass() -> None:
    rng = random.Random(0)
    valid_versions = [1, 2, 99, 2**31, *(rng.randint(1, 10**9) for _ in range(200))]
    for version in valid_versions:
        parsed = PlanAdjustmentArguments.model_validate(_args(version, None))
        assert parsed.base_profile_version == version
        outcome = _prepare("prepare_plan_adjustment", _args(version, None))
        assert isinstance(outcome, T.PreparedToolCall)
        assert outcome.arguments.base_profile_version == version
        assert outcome.arguments.base_plan_id is None

    bad_versions = [0, *( -rng.randint(1, 10**6) for _ in range(200))]
    for version in bad_versions:
        with pytest.raises(ValidationError) as exc_info:
            PlanAdjustmentArguments.model_validate(_args(version, None))
        assert any(err["loc"] == ("base_profile_version",) for err in exc_info.value.errors())

    plan_id = str(uuid4())
    assert PlanAdjustmentArguments.model_validate(_args(1, plan_id)).base_plan_id == plan_id
