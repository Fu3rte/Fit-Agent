from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, create_model


class HealthUpstreamError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 502) -> None:
        super().__init__(message)
        self.code, self.message, self.http_status = code, message, http_status
    def detail(self) -> dict[str, str]: return {"code": self.code, "message": self.message}

_OS, _OD = (str | None, None), (dict[str, Any] | None, None)
def _lf(t: Any) -> Any: return (t, Field(default_factory=list))

HealthMeta = create_model(
    "HealthMeta", source=(str, "mi_fitness_cloud"), timezone=(str, "Asia/Shanghai"),
    data_as_of=_OS, last_synced_at=_OS, stale=(bool, False), cache_hit=(bool, False),
    cache_fallback=(bool, False), cache_stale_served=(bool, False), fetched_at=_OS,
)
HealthConnectionTestResult = create_model(
    "HealthConnectionTestResult", ok=(bool, ...), message=(str, ...), latency_ms=(int, ...),
    account_connected=(bool | None, None), coverage_types=_lf(list[dict[str, Any]]), last_synced_at=_OS,
)
HealthPerfSnapshot = create_model(
    "HealthPerfSnapshot", cache_entries=(int, ...), hits=(int, ...), misses=(int, ...),
    stale_hits=(int, ...), coalesced=(int, ...), fallbacks=(int, ...), errors=(int, ...),
    evictions=(int, ...), hit_rate=(float, ...), upstream_calls=(int, ...),
    p50_ms=(float, ...), p95_ms=(float, ...), avg_ms=(float, ...), generation=(int, ...),
)
HealthRecoveryContext = create_model(
    "HealthRecoveryContext", date=(str, ...), days=(int, ...), meta=(HealthMeta, ...),
    activity_today=_OD, heart_today=_OD, sleep_summary=_OD, sleep_latest=_OD,
    spo2_today=_OD, stress_today=_OD, body_latest=_OD, recent_workouts=_lf(list[dict[str, Any]]),
    workouts_summary=_OD, sync_summary=_OD, warnings=_lf(list[str]),
)
HealthDashboardResponse = create_model(
    "HealthDashboardResponse", date=(str, ...), days=(int, ...), trend_metric=(str, ...),
    meta=(HealthMeta, ...), overview=_OD, daily=_OD, sleep=_OD, workouts=_OD,
    body=_OD, trends=_OD, status=_OD, perf=(HealthPerfSnapshot | None, None), warnings=_lf(list[str]),
)
_SHORT_TTL = frozenset({"status", "coverage"})
_LONG_TTL = frozenset({"sleep", "workouts", "workout_detail", "trends"})
def ttl_for_endpoint(endpoint_kind: str, base_ttl: int) -> int:
    k = endpoint_kind.strip().lower().replace("-", "_")
    return (
        0 if base_ttl <= 0 else
        max(10, min(15, base_ttl)) if k in _SHORT_TTL else
        max(base_ttl, min(300, base_ttl * 3)) if k in _LONG_TTL else
        max(base_ttl, min(600, base_ttl * 5)) if k == "body" else base_ttl
    )
__all__ = ["BaseModel", "HealthConnectionTestResult", "HealthDashboardResponse", "HealthMeta", "HealthPerfSnapshot", "HealthRecoveryContext", "HealthUpstreamError", "ttl_for_endpoint"]
