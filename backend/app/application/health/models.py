from typing import Literal

from pydantic import BaseModel, Field


class SleepStage(BaseModel):
    stage: Literal["deep", "light", "rem", "awake"]
    minutes: int


class SleepRecord(BaseModel):
    id: str
    local_date: str
    start_at: str
    end_at: str
    duration_minutes: int
    time_asleep_minutes: int
    time_awake_minutes: int
    sleep_score: int | None = None
    is_nap: bool = False
    stages: list[SleepStage] = Field(default_factory=list)


class SleepExtremum(BaseModel):
    date: str
    minutes: int


class SleepSessionSummary(BaseModel):
    start_local: str | None = None
    end_local: str | None = None
    asleep_minutes: int
    awake_minutes: int
    has_stages: bool
    is_nap: bool


class SleepDailySummary(BaseModel):
    date: str
    total_asleep_minutes: int
    deep_minutes: int
    light_minutes: int
    rem_minutes: int
    unstaged_minutes: int = 0
    awake_minutes: int
    nap_minutes: int
    sleep_efficiency: float | None = None
    sleep_score: int | None = None
    bedtime: str | None = None
    wake_time: str | None = None
    sessions_count: int = 0
    timezone: str = "Asia/Shanghai"
    bedtime_local: str | None = None
    wake_time_local: str | None = None
    has_stages: bool = False
    sessions: list[SleepSessionSummary] = Field(default_factory=list)


class SleepPeriodStats(BaseModel):
    days_requested: int
    nights_with_data: int
    nights_with_stages: int = 0
    avg_asleep_minutes: int | None = None
    avg_deep_minutes: int | None = None
    avg_light_minutes: int | None = None
    avg_rem_minutes: int | None = None
    avg_awake_minutes: int | None = None
    avg_sleep_efficiency: float | None = None
    avg_sleep_score: float | None = None
    short_sleep_nights: int = 0
    short_sleep_dates: list[str] = Field(default_factory=list)
    nights_7h_plus: int = 0
    last_3_nights_avg_asleep_minutes: int | None = None
    min_asleep: SleepExtremum | None = None
    max_asleep: SleepExtremum | None = None
    min_awake: SleepExtremum | None = None
    max_awake: SleepExtremum | None = None
    earliest_bedtime_local: str | None = None
    latest_bedtime_local: str | None = None
    earliest_wake_time_local: str | None = None
    latest_wake_time_local: str | None = None
    available_metrics: list[str] = Field(default_factory=list)
    unavailable_metrics: list[str] = Field(default_factory=list)
    latest_night: SleepDailySummary | None = None


class SleepMeta(BaseModel):
    data_as_of: str | None = None
    last_synced_at: str | None = None
    last_synced_local: str | None = None
    stale: bool = False
    source: str = "xiaomi_cloud"


class SleepSummaryResponse(BaseModel):
    status: Literal["ok", "disabled", "unpaired", "auth_expired", "unavailable"]
    meta: SleepMeta
    summary: SleepPeriodStats
    nights: list[SleepDailySummary] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class WearableStatusResponse(BaseModel):
    enabled: bool
    paired: bool
    connected: bool
    region: str
    user_id_masked: str | None = None
    last_synced_at: str | None = None
    last_error: str | None = None


class QrStartResponse(BaseModel):
    token: str
    qr_data_url: str
    expires_in: int


class QrPollResponse(BaseModel):
    status: Literal["waiting", "confirmed", "expired", "error"]
    user_id_masked: str | None = None
    error: str | None = None


__all__ = [
    "QrPollResponse",
    "QrStartResponse",
    "SleepDailySummary",
    "SleepExtremum",
    "SleepMeta",
    "SleepPeriodStats",
    "SleepRecord",
    "SleepSessionSummary",
    "SleepStage",
    "SleepSummaryResponse",
    "WearableStatusResponse",
]
