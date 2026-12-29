import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agent import tool as T
from app.agent.tools import common as C
from app.agent.tools.business import business_tool_declarations
from app.agent.tools.exercises import bind_exercise_tools, exercise_tool_declarations
from app.agent.tools.health import (
    HEALTH_TOOL_BUDGET,
    SleepSummaryArguments,
    bind_health_tools,
    health_tool_declarations,
)
from app.agent.tools.memory import memory_tool_declarations
from app.ai.messages import ToolCall
from app.application.business.retrieval_response import DETAILS_BUDGET, SEARCH_BUDGET
from app.domain.business.models import (
    BusinessContext,
    CatalogSearchArguments,
    ExerciseDetailsArguments,
)
from evaluation.tool_failure_report import error_code


def _context() -> BusinessContext:
    return BusinessContext(
        timezone="Asia/Shanghai",
        business_date="2026-12-22",
        session_id="11111111-1111-4111-8111-111111111111",
        run_id="22222222-2222-4222-8222-222222222222",
        request_entry_id="33333333-3333-4333-8333-333333333333",
        source_entry_id="44444444-4444-4444-8444-444444444444",
    )


def _bound_tools() -> tuple[dict[str, T.AgentTool], dict[str, T.ToolDeclaration], dict[str, int]]:
    dummy_service: Any = SimpleNamespace(
        search_exercises=lambda *_a, **_kw: None,
        exercise_details=lambda *_a, **_kw: None,
    )
    tools = {
        **bind_exercise_tools(dummy_service, asyncio.run),
        **bind_health_tools(None, _context(), asyncio.run),
    }
    decls = {d.name: d for d in (*exercise_tool_declarations(), *health_tool_declarations())}
    budgets = {
        "search_exercises": SEARCH_BUDGET,
        "get_exercise_details": DETAILS_BUDGET,
        "get_sleep_summary": HEALTH_TOOL_BUDGET,
    }
    return tools, decls, budgets


def test_direct_format_framework_error_preserves_codes_and_field_name() -> None:
    res = C.format_framework_error("invalid_arguments.days", C.envelope)
    assert res.is_error is True
    payload = json.loads(res.content[0].text)
    assert payload["code"] == "invalid_tool_arguments"
    assert payload["parameter"] == "days"
    assert payload["message"] != "参数校验失败。"
    assert "days" in payload["message"]
    assert error_code(res.content[0].text) == "invalid_tool_arguments"

    # Non-validation custom error handling stays unchanged.
    for code, expected in C.FRAMEWORK_ERRORS.items():
        fw = C.format_framework_error(code, C.envelope)
        assert fw.is_error is True
        assert json.loads(fw.content[0].text) == {"code": code, "message": expected}

    custom = C.format_framework_error("unknown_custom_code", C.envelope, default_message="兜底错误。")
    assert json.loads(custom.content[0].text) == {"code": "unknown_custom_code", "message": "兜底错误。"}


def test_declarations_match_raw_pydantic_schemas() -> None:
    tools, decls, _ = _bound_tools()
    raw_schemas: dict[str, type[BaseModel]] = {
        "search_exercises": CatalogSearchArguments,
        "get_exercise_details": ExerciseDetailsArguments,
        "get_sleep_summary": SleepSummaryArguments,
    }
    for name, raw in raw_schemas.items():
        expected = T._inline_refs(raw.model_json_schema())
        assert decls[name].parameters == expected
        assert tools[name].definition().parameters == expected


def test_valid_arguments_preserve_exact_schema_type() -> None:
    tools, _, _ = _bound_tools()
    sleep_args = tools["get_sleep_summary"].arguments.model_validate({"days": 7})
    search_args = tools["search_exercises"].arguments.model_validate({"purpose": "lookup", "name": "深蹲"})
    detail_args = tools["get_exercise_details"].arguments.model_validate({"ids": ["ex-1"]})
    assert type(sleep_args) is SleepSummaryArguments
    assert type(search_args) is CatalogSearchArguments
    assert type(detail_args) is ExerciseDetailsArguments


@pytest.mark.parametrize(
    ("tool_name", "bad_args", "raw_schema", "expected_parameter"),
    [
        ("get_sleep_summary", {"days": 0}, SleepSummaryArguments, "days"),
        ("get_sleep_summary", {"days": 999}, SleepSummaryArguments, "days"),
        ("get_sleep_summary", {"days": "14"}, SleepSummaryArguments, "days"),
        ("get_sleep_summary", {"refresh": "true"}, SleepSummaryArguments, "refresh"),
        ("get_sleep_summary", {"days": 7, "unknown_key": 1}, SleepSummaryArguments, "arguments"),
        ("search_exercises", {}, CatalogSearchArguments, "purpose"),
        ("search_exercises", {"purpose": "bad", "name": "   "}, CatalogSearchArguments, "purpose"),
        ("search_exercises", {"purpose": "lookup", "name": "深蹲", "extra": 1}, CatalogSearchArguments, "arguments"),
        ("get_exercise_details", {"ids": []}, ExerciseDetailsArguments, "ids"),
        ("get_exercise_details", {"ids": ["a", "b", "c", "d", "e", "f"]}, ExerciseDetailsArguments, "ids"),
        ("get_exercise_details", {"ids": ["dup", "dup"]}, ExerciseDetailsArguments, "ids"),
        ("get_exercise_details", {"ids": ["   "]}, ExerciseDetailsArguments, "ids"),
        ("get_exercise_details", {}, ExerciseDetailsArguments, "ids"),
    ],
)
async def test_wrapped_tools_match_default_field_level_validation_details(
    tool_name: str,
    bad_args: dict[str, Any],
    raw_schema: type[BaseModel],
    expected_parameter: str,
) -> None:
    tools, decls, budgets = _bound_tools()
    with pytest.raises(ValidationError) as exc_info:
        raw_schema.model_validate(bad_args)
    expected_errors = exc_info.value.errors(include_input=False, include_context=False)
    default_msg = T._validation_message(tool_name, bad_args, exc_info.value, decls[tool_name].parameters)

    call = ToolCall(type="toolCall", id=f"tc-{tool_name}", name=tool_name, arguments=bad_args)
    outcome = await T.prepare_tool_call(0, call, tools=tools, declared=decls)
    assert isinstance(outcome, T.FinalizedToolCall)
    assert outcome.message.is_error is True
    assert outcome.error_code == f"invalid_arguments.{expected_parameter}"

    raw_text = outcome.message.content[0].text
    assert len(raw_text) <= budgets[tool_name]
    payload = json.loads(raw_text)
    assert payload["code"] == "invalid_tool_arguments"
    assert payload["parameter"] == expected_parameter
    assert payload["message"] != "参数校验失败。"
    assert payload["message"].startswith(f'工具 "{tool_name}" 参数校验失败：\n')
    # When full schema constraints would exceed tool budget, message degrades to concise field details while structured constraints remain.
    assert payload["constraints"]
    assert error_code(raw_text) == "invalid_tool_arguments"

    # Every Pydantic error loc + msg matches tool.py's default _validation_message.
    assert len(payload["errors"]) == len(expected_errors)
    for err in expected_errors:
        loc = ".".join(str(p) for p in err["loc"]) or "root"
        detail_line = f"  - {loc}: {err['msg']}"
        assert detail_line in default_msg
        assert detail_line in payload["message"]
        assert {"loc": loc, "msg": err["msg"], "type": err["type"]} in payload["errors"]


async def test_oversized_and_non_json_constant_invalid_arguments_stay_in_budget() -> None:
    tools, decls, budgets = _bound_tools()
    cases = [
        ("search_exercises", {"purpose": "bad", "name": "x" * 20_000}),
        ("get_exercise_details", {"ids": [f"id-{i}" for i in range(400)]}),
        ("get_sleep_summary", {"days": 999, "start_date": "2" * 20_000}),
    ]
    for name, bad_args in cases:
        call = ToolCall(type="toolCall", id=f"tc-big-{name}", name=name, arguments=bad_args)
        outcome = await T.prepare_tool_call(0, call, tools=tools, declared=decls)
        assert isinstance(outcome, T.FinalizedToolCall)
        raw_text = outcome.message.content[0].text
        assert len(raw_text) <= budgets[name]
        payload = json.loads(raw_text, parse_constant=C.reject_json_constant)
        assert payload["code"] == "invalid_tool_arguments"
        assert payload["errors"]
        assert payload["message"] != "参数校验失败。"

    # Non-finite values passed directly to format_framework_error must still yield valid strict JSON.
    with pytest.raises(ValidationError) as exc_info:
        SleepSummaryArguments.model_validate({"days": float("nan")})
    nan_res = C.format_framework_error(
        "invalid_arguments.days",
        C.envelope,
        tool_name="get_sleep_summary",
        error=exc_info.value,
        arguments={"days": float("nan")},
        parameters=T._inline_refs(SleepSummaryArguments.model_json_schema()),
    )
    nan_payload = json.loads(nan_res.content[0].text, parse_constant=C.reject_json_constant)
    assert nan_payload["code"] == "invalid_tool_arguments"
    assert nan_payload["errors"][0]["loc"] == "days"
    assert "收到的参数：" not in nan_payload["message"]


async def test_credential_rejected_without_leaking_context_to_next_call() -> None:
    tools, decls, _ = _bound_tools()
    secret = "sk-super-secret-value-12345"
    leaked_call = ToolCall(type="toolCall", id="tc-secret", name="get_sleep_summary", arguments={"days": 999, "start_date": secret})
    with pytest.raises(T.CredentialDetectedError):
        await T.prepare_tool_call(
            0,
            leaked_call,
            tools=tools,
            declared=decls,
            contains_credentials=lambda text: secret in text,
        )

    # Next prepare_tool_call clears pending validation context so nothing leaks from the rejected call.
    follow_up = ToolCall(type="toolCall", id="tc-clean", name="get_sleep_summary", arguments={"days": 0})
    outcome = await T.prepare_tool_call(0, follow_up, tools=tools, declared=decls)
    assert isinstance(outcome, T.FinalizedToolCall)
    raw_text = outcome.message.content[0].text
    assert secret not in raw_text
    payload = json.loads(raw_text)
    assert payload["parameter"] == "days"
    assert [e["loc"] for e in payload["errors"]] == ["days"]


async def test_concurrent_prepare_tool_calls_do_not_cross_contaminate() -> None:
    tools, decls, _ = _bound_tools()
    calls = [
        ToolCall(type="toolCall", id="c1", name="get_sleep_summary", arguments={"days": 0}),
        ToolCall(type="toolCall", id="c2", name="search_exercises", arguments={"purpose": "invalid", "name": ""}),
        ToolCall(type="toolCall", id="c3", name="get_exercise_details", arguments={"ids": []}),
    ]
    outcomes = await asyncio.gather(*(T.prepare_tool_call(i, c, tools=tools, declared=decls) for i, c in enumerate(calls)))
    expected_locs = [{"days"}, {"purpose", "name"}, {"ids"}]
    for outcome, expected_name, locs in zip(outcomes, [c.name for c in calls], expected_locs, strict=True):
        assert isinstance(outcome, T.FinalizedToolCall)
        payload = json.loads(outcome.message.content[0].text)
        assert f'工具 "{expected_name}" 参数校验失败：' in payload["message"]
        assert {e["loc"] for e in payload["errors"]} == locs


def test_all_business_tools_count_and_non_wrapped_default_path_intact() -> None:
    decls = business_tool_declarations()
    names = [d.name for d in decls]
    core_names = {
        "get_profile", "search_exercises", "get_exercise_details", "calculate_date",
        "prepare_profile_update", "get_profile_update_status", "get_pending_proposal",
        "cancel_pending_proposal", "get_workout", "list_workouts", "prepare_workout",
        "get_workout_save_status", "get_current_plan", "get_plan", "list_plans",
        "prepare_plan", "get_plan_save_status", "prepare_plan_import",
        "prepare_plan_adjustment", "get_sleep_summary",
    }
    memory_names = {d.name for d in memory_tool_declarations()}
    assert len(names) == len(set(names))
    assert set(names) == core_names | memory_names

    class StrictArgs(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        count: int = Field(ge=1)

    plain = C.build_tool(C.ToolSpec("plain_tool", "desc", StrictArgs), C.unbound)
    assert plain.format_error is None
    assert plain.arguments is StrictArgs
