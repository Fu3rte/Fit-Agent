from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import CancelledError
from copy import deepcopy
from threading import Event
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agent.tool import AgentTool, AgentToolResult, ToolDeclaration
from app.agent.tools import common as C
from app.agent.tools.common import FRAMEWORK_ERRORS
from app.ai.types import check_cancelled
from app.application.health.models import HealthUpstreamError
from app.application.health.service import HealthService
from app.domain.business.models import BusinessContext
from app.health_config import HealthConfigError, HealthNotConfigured

HEALTH_TOOL_BUDGET = 12_000
_TAIL_PRESERVING_KEYS = frozenset({"samples", "points", "buckets", "series", "hourly", "timeline"})
_PROTECTED_KEYS = frozenset({"metric", "start_date", "end_date", "date", "days", "meta", "warnings", "truncated", "code", "message"})
GET_HEALTH_RECOVERY_CONTEXT_DESCRIPTION = "读取用户近期小米运动健康（Mi Health Pro）的只读恢复与状态汇总，包括今日活动/心率/血氧/压力、近 7 天睡眠摘要与最近一晚睡眠、最近身体成分（若有体脂秤数据）、近期运动记录摘要及同步新鲜度。数据来自穿戴设备只读遥测（不含 HRV），不会自动修改个人画像或训练记录。若未配置或上游离线，会返回错误信封而非中断对话。"
GET_HEALTH_METRICS_DESCRIPTION = "按指标类型读取小米运动健康（Mi Health Pro）的只读明细或趋势数据。支持 metric：overview、daily、sleep、workouts、body、heart_rate、spo2、stress、trends。heart_rate/spo2/stress 会自动压缩最近采样点以控制上下文体积；查询 trends 时可通过 trend_metric 指定子指标（如 steps、sleep_minutes、resting_hr、active_kcal、spo2、stress、weight_kg）和 granularity（day/week/month）。"
GET_HEALTH_SYNC_STATUS_DESCRIPTION = "查询小米运动健康（Mi Health Pro）上游服务的账号连接与同步状态、last_synced_at 与 data_as_of 等新鲜度信息（只读）。"
TRIGGER_HEALTH_SYNC_DESCRIPTION = "向小米运动健康（Mi Health Pro）上游服务发起非阻塞的后台数据同步入队请求。仅入队并立即返回，不等待同步完成；同步触发后建议随后用 get_health_sync_status 查看状态。"

__all__ = [
    "FRAMEWORK_ERRORS", "GET_HEALTH_METRICS_DESCRIPTION", "GET_HEALTH_RECOVERY_CONTEXT_DESCRIPTION",
    "GET_HEALTH_SYNC_STATUS_DESCRIPTION", "HEALTH_TOOL_BUDGET", "HealthMetricsArguments",
    "HealthSyncStatusArguments", "RecoveryContextArguments", "TRIGGER_HEALTH_SYNC_DESCRIPTION",
    "TriggerHealthSyncArguments", "bind_health_tools", "health_tool_declarations",
]

class _StrictArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
class RecoveryContextArguments(_StrictArgs):
    date: str | None = Field(default=None, description="目标结束日期（YYYY-MM-DD）；省略时默认使用当前业务日期。")
    days: int = Field(default=7, ge=1, le=30, description="回溯天数（1-30，默认 7）。")
class HealthMetricsArguments(_StrictArgs):
    metric: Literal["overview", "daily", "sleep", "workouts", "body", "heart_rate", "spo2", "stress", "trends"] = Field(description="要查询的健康指标类型。")
    start_date: str | None = Field(default=None, description="起始日期（YYYY-MM-DD）；省略时按指标采用默认窗口。")
    end_date: str | None = Field(default=None, description="结束日期（YYYY-MM-DD）；省略时默认使用当前业务日期。")
    trend_metric: str | None = Field(default=None, description="当 metric='trends' 时指定趋势子指标，如 steps、sleep_minutes、resting_hr、active_kcal、spo2、stress、weight_kg。")
    granularity: Literal["day", "week", "month"] = Field(default="day", description="趋势聚合粒度（仅 metric='trends' 生效）。")
    limit: int | None = Field(default=None, ge=1, le=2000, description="高频采样指标（heart_rate/spo2/stress）的上游拉取条数上限（1-2000）。")
class HealthSyncStatusArguments(_StrictArgs):
    pass
class TriggerHealthSyncArguments(_StrictArgs):
    data_types: list[str] | None = Field(default=None, description="可选，指定要同步的数据类型列表；省略时按默认集合同步。")
    mode: Literal["incremental", "backfill", "full"] = Field(default="incremental", description="同步模式：incremental（增量）、backfill（回填）或 full（全量）。")
    start_date: str | None = Field(default=None, description="可选起始日期（YYYY-MM-DD），常用于 backfill 模式。")
    end_date: str | None = Field(default=None, description="可选结束日期（YYYY-MM-DD），常用于 backfill 模式。")

def _iter_lists(node: Any) -> list[tuple[str, list[Any]]]:
    found: list[tuple[str, list[Any]]] = []
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(v, list) and v:
                found.append((k, v))
                for item in v:
                    found.extend(_iter_lists(item))
            elif isinstance(v, dict):
                found.extend(_iter_lists(v))
    elif isinstance(node, list):
        for item in node:
            found.extend(_iter_lists(item))
    return found

def _fit_payload_to_budget(payload: dict[str, Any], *, budget: int = HEALTH_TOOL_BUDGET) -> dict[str, Any]:
    if len(C.json_text(payload)) <= budget:
        return payload
    trimmed = deepcopy(payload)
    trimmed["truncated"] = True
    while len(C.json_text(trimmed)) > budget and (lists := _iter_lists(trimmed)):
        key, target = max([p for p in lists if len(p[1]) > 1] or lists, key=lambda p: len(C.json_text(p[1])))
        if len(target) <= 1:
            target.clear()
        else:
            keep = max(1, len(target) // 2)
            if key in _TAIL_PRESERVING_KEYS:
                del target[:-keep]
            else:
                del target[keep:]
    while len(C.json_text(trimmed)) > budget and (cands := [k for k in trimmed if k not in _PROTECTED_KEYS]):
        del trimmed[max(cands, key=lambda k: len(C.json_text(trimmed[k])))]
    if len(C.json_text(trimmed)) > budget:
        return {"truncated": True, "message": "健康数据响应超出预算上限，已省略明细。", **{k: v for k in ("metric", "date", "code") if isinstance(v := trimmed.get(k), str)}}
    return trimmed

def _validate_health_output(result: AgentToolResult) -> None:
    C.validate_json_object_output(result, budget=HEALTH_TOOL_BUDGET, label="健康工具")

def _health_envelope(payload: dict[str, Any], is_error: bool = False) -> AgentToolResult:
    result = C.envelope(_fit_payload_to_budget(payload, budget=HEALTH_TOOL_BUDGET), is_error)
    _validate_health_output(result)
    return result

def _framework_error(code: str) -> AgentToolResult:
    return C.format_framework_error(code, _health_envelope, default_message="工具执行失败。")

def _execute_health_call(action: Callable[[], Any], *, signal: Event | None, as_model: bool = False) -> AgentToolResult:
    check_cancelled(signal)
    try:
        raw = action()
    except (CancelledError, asyncio.CancelledError):
        raise
    except HealthNotConfigured:
        return _health_envelope({"code": "health_not_configured", "message": "尚未配置或启用 Mi Health Pro。"}, True)
    except HealthConfigError as exc:
        return _health_envelope({"code": "health_config_error", "message": str(exc)}, True)
    except HealthUpstreamError as exc:
        return _health_envelope(exc.detail(), True)
    payload = raw.model_dump() if as_model else raw
    return _health_envelope(payload if isinstance(payload, dict) else {"data": payload})

_SPECS = tuple(C.ToolSpec(n, d, s, format_error=_framework_error, validate_output=_validate_health_output) for n, d, s in (
    ("get_health_recovery_context", GET_HEALTH_RECOVERY_CONTEXT_DESCRIPTION, RecoveryContextArguments),
    ("get_health_metrics", GET_HEALTH_METRICS_DESCRIPTION, HealthMetricsArguments),
    ("get_health_sync_status", GET_HEALTH_SYNC_STATUS_DESCRIPTION, HealthSyncStatusArguments),
    ("trigger_health_sync", TRIGGER_HEALTH_SYNC_DESCRIPTION, TriggerHealthSyncArguments),
))

def health_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)

def bind_health_tools(service: HealthService, context: BusinessContext, call: C.MainLoopCall) -> dict[str, AgentTool]:
    return C.make_tools(_SPECS, {
        "get_health_recovery_context": lambda _i, p, sig, _u: _execute_health_call(lambda: call(service.get_recovery_context(target_date=p.date or context.business_date, days=p.days, signal=sig)), signal=sig, as_model=True),
        "get_health_metrics": lambda _i, p, sig, _u: _execute_health_call(lambda: call(service.get_metric(p.metric, start_date=p.start_date, end_date=p.end_date or context.business_date, trend_metric=p.trend_metric, granularity=p.granularity, limit=p.limit, signal=sig)), signal=sig),
        "get_health_sync_status": lambda _i, _p, sig, _u: _execute_health_call(lambda: call(service.get_status(signal=sig)), signal=sig),
        "trigger_health_sync": lambda _i, p, sig, _u: _execute_health_call(lambda: call(service.trigger_sync(data_types=p.data_types, mode=p.mode, start_date=p.start_date, end_date=p.end_date, signal=sig)), signal=sig),
    })
