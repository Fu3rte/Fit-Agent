import asyncio
from concurrent.futures import CancelledError
from copy import deepcopy
from threading import Event
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.agent.tool import AgentTool, AgentToolResult, ToolDeclaration
from app.agent.tools import common as C
from app.ai.types import check_cancelled
from app.application.health.models import (
    SleepMeta,
    SleepPeriodStats,
    SleepSummaryResponse,
)
from app.application.health.service import HealthServiceError, SleepSummaryReader
from app.domain.business.models import BusinessContext
from app.health_config import HealthConfigError

HEALTH_TOOL_BUDGET = 6_000
_SESSIONS_OMITTED_WARNING = (
    "结果已按输出预算精简，已省略分段 sessions 明细（summary 仍覆盖完整查询窗口）。"
)
_BUDGET_FALLBACK_WARNING = "结果已按输出预算裁剪，仅保留状态与摘要警告。"
GET_SLEEP_SUMMARY_DESCRIPTION = (
    "读取小米手环近期的睡眠摘要（默认近 14 天，默认仅读本地缓存且不触发云端同步；"
    "仅在明确需要同步最新数据时传 refresh=true）。"
    "返回本地时区字段（bedtime_local、wake_time_local、last_synced_local）、"
    "按最长片段锚定的起止时间与分段 sessions 明细、"
    "按 nights_with_stages 计算的深睡/浅睡/REM 均值、小睡与未分期时长、"
    "夜间睡眠效率均值（夜间睡眠 / (夜间睡眠 + 夜间清醒)）、清醒均值、"
    "min_asleep/max_asleep/min_awake/max_awake、short_sleep_dates、"
    "nights_7h_plus、last_3_nights_avg_asleep_minutes、"
    "跨午夜排序的 earliest/latest bedtime_local 与 wake_time_local、睡眠评分，"
    "以及 available_metrics/unavailable_metrics。"
    "模块未启用、未配对或登录过期时返回对应状态。"
)

__all__ = [
    "GET_SLEEP_SUMMARY_DESCRIPTION",
    "HEALTH_TOOL_BUDGET",
    "SleepSummaryArguments",
    "bind_health_tools",
    "health_tool_declarations",
]


class SleepSummaryArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    days: int = Field(default=14, ge=1, le=30, description="回溯天数（1-30，默认 14）。")
    start_date: str | None = Field(default=None, description="可选起始日期（YYYY-MM-DD）。")
    end_date: str | None = Field(default=None, description="可选结束日期（YYYY-MM-DD）。")
    refresh: bool = Field(
        default=False,
        description="是否强制触发云端同步（默认 false，仅读本地缓存）。",
    )


def _trim_warning_for_nights(nights: list[Any]) -> str:
    if nights and isinstance(nights[0], dict) and isinstance(nights[-1], dict):
        first = nights[0].get("date")
        last = nights[-1].get("date")
        return (
            f"结果已按输出预算裁剪，仅保留 {first} 至 {last} 最近 {len(nights)} 晚明细"
            "（summary 仍覆盖完整查询窗口）。"
        )
    return "结果已按输出预算裁剪，已省略每日明细（summary 仍覆盖完整查询窗口）。"


def _fit_sleep_payload(
    payload: dict[str, Any], *, budget: int = HEALTH_TOOL_BUDGET
) -> dict[str, Any]:
    if len(C.json_text(payload)) <= budget:
        return payload
    trimmed = deepcopy(payload)
    warnings = trimmed.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
        trimmed["warnings"] = warnings

    # 优先省略各晚的 sessions 分段明细，尽量保留全部夜数和 summary 一致。
    nights = trimmed.get("nights")
    removed_sessions = False
    if isinstance(nights, list):
        for night in nights:
            if isinstance(night, dict) and night.get("sessions"):
                night["sessions"] = []
                removed_sessions = True
    summary = trimmed.get("summary")
    if isinstance(summary, dict) and isinstance(summary.get("latest_night"), dict):
        if summary["latest_night"].get("sessions"):
            summary["latest_night"]["sessions"] = []
            removed_sessions = True
    if removed_sessions and _SESSIONS_OMITTED_WARNING not in warnings:
        warnings.append(_SESSIONS_OMITTED_WARNING)
    if len(C.json_text(trimmed)) <= budget:
        return trimmed

    # 仍超预算时按时间从早到晚裁剪每日明细，并标明保留范围。
    if isinstance(nights, list):
        warn_idx = len(warnings)
        warnings.append(_trim_warning_for_nights(nights))
        while nights and len(C.json_text(trimmed)) > budget:
            nights.pop(0)
            warnings[warn_idx] = _trim_warning_for_nights(nights)
    if len(C.json_text(trimmed)) > budget:
        return {
            "status": str(trimmed.get("status") or "unavailable"),
            "warnings": [_BUDGET_FALLBACK_WARNING],
        }
    return trimmed


def _validate_health_output(result: AgentToolResult) -> None:
    C.validate_json_object_output(result, budget=HEALTH_TOOL_BUDGET, label="健康工具")


def _health_envelope(payload: dict[str, Any], is_error: bool = False) -> AgentToolResult:
    result = C.envelope(_fit_sleep_payload(payload, budget=HEALTH_TOOL_BUDGET), is_error)
    _validate_health_output(result)
    return result


def _framework_error(code: str) -> AgentToolResult:
    return C.format_framework_error(code, _health_envelope, default_message="工具执行失败。")


_SPECS = (
    C.ToolSpec(
        "get_sleep_summary",
        GET_SLEEP_SUMMARY_DESCRIPTION,
        SleepSummaryArguments,
        format_error=_framework_error,
        validate_output=_validate_health_output,
    ),
)


def health_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)


def bind_health_tools(
    health: SleepSummaryReader | None,
    context: BusinessContext,
    call: C.MainLoopCall,
) -> dict[str, AgentTool]:
    del context

    def _run_get_sleep(
        _tool_call_id: str,
        params: BaseModel,
        signal: Event | None,
        _on_update: Any,
    ) -> AgentToolResult:
        assert isinstance(params, SleepSummaryArguments)
        check_cancelled(signal)
        if health is None:
            disabled = SleepSummaryResponse(
                status="disabled",
                meta=SleepMeta(stale=False),
                summary=SleepPeriodStats(days_requested=params.days, nights_with_data=0),
                nights=[],
                warnings=[],
            )
            return _health_envelope(disabled.model_dump(mode="json"))
        try:
            if params.refresh:
                response = call(
                    health.get_sleep_summary(
                        days=params.days,
                        start_date=params.start_date,
                        end_date=params.end_date,
                        force_refresh=True,
                        cancel_event=signal,
                    )
                )
            else:
                response = health.read_cached_sleep_summary(
                    days=params.days,
                    start_date=params.start_date,
                    end_date=params.end_date,
                )
        except (CancelledError, asyncio.CancelledError):
            raise
        except HealthServiceError as exc:
            return _health_envelope({"code": exc.code, "message": exc.message}, True)
        except HealthConfigError as exc:
            return _health_envelope({"code": "wearable_config_error", "message": str(exc)}, True)
        return _health_envelope(response.model_dump(mode="json"))

    return C.make_tools(_SPECS, {"get_sleep_summary": _run_get_sleep})
