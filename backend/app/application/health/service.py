import asyncio
import logging
import secrets
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from app.application.health.models import (
    QrPollResponse,
    QrStartResponse,
    SleepDailySummary,
    SleepExtremum,
    SleepMeta,
    SleepPeriodStats,
    SleepRecord,
    SleepSessionSummary,
    SleepSummaryResponse,
    WearableStatusResponse,
)
from app.application.health.xiaomi import (
    MiAuthError,
    MiCloudError,
    MiRateLimitError,
    XiaomiSleepClient,
    infer_is_nap,
)
from app.health_config import (
    StoredSleepCache,
    clear_xiaomi_credentials,
    load_sleep_cache,
    load_wearable_config,
    load_xiaomi_credentials,
    mask_user_id,
    save_sleep_cache,
    save_wearable_config,
)

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 14
MAX_DAYS = 30
CACHE_RETENTION_DAYS = 60
REFRESH_TTL_SECONDS = 900
ERROR_COOLDOWN_SECONDS = 60
MAX_QR_SESSIONS = 8
SHORT_SLEEP_THRESHOLD_MINUTES = 360
GOOD_SLEEP_THRESHOLD_MINUTES = 420
_DEFAULT_QR_EXPIRES_IN = 300
_COLD_START_DAYS = 21
_WARM_OVERLAP_DAYS = 7
_CANCEL_POLL_INTERVAL = 0.05


class SleepSummaryReader(Protocol):
    def read_cached_sleep_summary(
        self,
        days: int = DEFAULT_DAYS,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> SleepSummaryResponse: ...

    async def get_sleep_summary(
        self,
        days: int = DEFAULT_DAYS,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        force_refresh: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> SleepSummaryResponse: ...


class HealthServiceError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _resolve_tz(tz_name: str) -> tzinfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name == "Asia/Shanghai":
            return timezone(timedelta(hours=8), name="Asia/Shanghai")
        return timezone.utc


def _parse_utc_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise HealthServiceError(400, "invalid_date_range", "日期格式无效，应为 YYYY-MM-DD") from exc


def _parse_cached_records(raw_records: list[dict[str, Any]]) -> list[SleepRecord]:
    parsed: list[SleepRecord] = []
    for item in raw_records:
        if not isinstance(item, dict):
            continue
        try:
            parsed.append(SleepRecord.model_validate(item))
        except ValidationError:
            continue
    return parsed


def _format_local_datetime(value: str | None, tz: tzinfo) -> str | None:
    parsed = _parse_utc_iso(value)
    if parsed is None:
        return None
    return parsed.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _local_hhmm_to_minutes(hhmm: str) -> int:
    hour_str, minute_str = hhmm.split(":", 1)
    return int(hour_str) * 60 + int(minute_str)


def _bedtime_sort_key(hhmm: str) -> int:
    minutes = _local_hhmm_to_minutes(hhmm)
    # 晚间 12:00-23:59 前移一天，确保 23:40 早于 01:30。
    return minutes - 1440 if minutes >= 720 else minutes


def _record_awake_minutes(rec: SleepRecord) -> int:
    awake_stages = [st.minutes for st in rec.stages if st.stage == "awake"]
    return sum(awake_stages) if awake_stages else rec.time_awake_minutes


def _record_has_stages(rec: SleepRecord) -> bool:
    return any(
        st.stage in ("deep", "light", "rem") and st.minutes > 0 for st in rec.stages
    )


def _record_start_key(rec: SleepRecord) -> tuple[float, str]:
    parsed = _parse_utc_iso(rec.start_at)
    return (parsed.timestamp() if parsed is not None else float("inf"), rec.start_at)


def _record_anchor_key(rec: SleepRecord) -> tuple[int, int, float, str]:
    start_ts, start_raw = _record_start_key(rec)
    return (-rec.time_asleep_minutes, -rec.duration_minutes, start_ts, start_raw)


def _record_is_nap(rec: SleepRecord, tz: tzinfo) -> bool:
    wake_dt = _parse_utc_iso(rec.end_at)
    if wake_dt is None:
        return rec.is_nap
    return infer_is_nap(
        raw_is_nap=rec.is_nap,
        has_stages=_record_has_stages(rec),
        asleep_minutes=rec.time_asleep_minutes,
        wake_dt=wake_dt,
        tz=tz,
    )


def aggregate_sleep(
    records: list[SleepRecord],
    start_date: date,
    end_date: date,
    days_requested: int,
    *,
    tz_name: str = "Asia/Shanghai",
) -> tuple[list[SleepDailySummary], SleepPeriodStats]:
    tz = _resolve_tz(tz_name)
    start_iso = start_date.isoformat()
    end_iso = end_date.isoformat()
    grouped: dict[str, list[SleepRecord]] = defaultdict(list)
    for rec in records:
        if start_iso <= rec.local_date <= end_iso:
            grouped[rec.local_date].append(rec)

    nights: list[SleepDailySummary] = []
    for day_str in sorted(grouped):
        day_records = grouped[day_str]
        nap_flags = {rec.id: _record_is_nap(rec, tz) for rec in day_records}
        total_asleep = sum(r.time_asleep_minutes for r in day_records)

        stage_totals = {"deep": 0, "light": 0, "rem": 0}
        unstaged_minutes = 0
        nap_minutes = 0
        awake_minutes = 0
        night_asleep = 0
        night_awake = 0
        day_has_stages = False
        for rec in day_records:
            rec_awake = _record_awake_minutes(rec)
            rec_has_stages = _record_has_stages(rec)
            awake_minutes += rec_awake
            if nap_flags[rec.id]:
                nap_minutes += rec.time_asleep_minutes
                continue
            night_asleep += rec.time_asleep_minutes
            night_awake += rec_awake
            if rec_has_stages:
                day_has_stages = True
                staged_sum = 0
                for st in rec.stages:
                    if st.stage in stage_totals:
                        stage_totals[st.stage] += st.minutes
                        staged_sum += st.minutes
                if rec.time_asleep_minutes > staged_sum:
                    unstaged_minutes += rec.time_asleep_minutes - staged_sum
            else:
                unstaged_minutes += rec.time_asleep_minutes

        night_denom = night_asleep + night_awake
        sleep_efficiency = (
            round(night_asleep / night_denom * 100, 1) if night_denom > 0 else None
        )

        # 主起止时间优先锚定在夜间最长片段，避免午睡覆盖夜间作息。
        night_records = [r for r in day_records if not nap_flags[r.id]]
        anchor_pool = night_records or day_records
        anchor = min(anchor_pool, key=_record_anchor_key)
        bedtime = anchor.start_at
        wake_time = anchor.end_at

        sleep_score = anchor.sleep_score
        if sleep_score is None:
            scored = [r for r in day_records if r.sleep_score is not None]
            if scored:
                sleep_score = min(scored, key=_record_anchor_key).sleep_score

        sessions = [
            SleepSessionSummary(
                start_local=_format_local_datetime(rec.start_at, tz),
                end_local=_format_local_datetime(rec.end_at, tz),
                asleep_minutes=rec.time_asleep_minutes,
                awake_minutes=_record_awake_minutes(rec),
                has_stages=_record_has_stages(rec),
                is_nap=nap_flags[rec.id],
            )
            for rec in sorted(day_records, key=_record_start_key)
        ]

        nights.append(
            SleepDailySummary(
                date=day_str,
                total_asleep_minutes=total_asleep,
                deep_minutes=stage_totals["deep"],
                light_minutes=stage_totals["light"],
                rem_minutes=stage_totals["rem"],
                unstaged_minutes=unstaged_minutes,
                awake_minutes=awake_minutes,
                nap_minutes=nap_minutes,
                sleep_efficiency=sleep_efficiency,
                sleep_score=sleep_score,
                bedtime=bedtime,
                wake_time=wake_time,
                sessions_count=len(day_records),
                timezone=tz_name,
                bedtime_local=_format_local_datetime(bedtime, tz),
                wake_time_local=_format_local_datetime(wake_time, tz),
                has_stages=day_has_stages,
                sessions=sessions,
            )
        )

    count = len(nights)
    staged_nights = [n for n in nights if n.has_stages]
    nights_with_stages = len(staged_nights)
    scores = [n.sleep_score for n in nights if n.sleep_score is not None]
    efficiencies = [n.sleep_efficiency for n in nights if n.sleep_efficiency is not None]
    short_sleep_dates = [
        n.date for n in nights if n.total_asleep_minutes < SHORT_SLEEP_THRESHOLD_MINUTES
    ]
    bedtimes_hhmm = [
        n.bedtime_local[11:16]
        for n in nights
        if n.bedtime_local is not None and len(n.bedtime_local) >= 16
    ]
    wake_times_hhmm = [
        n.wake_time_local[11:16]
        for n in nights
        if n.wake_time_local is not None and len(n.wake_time_local) >= 16
    ]

    min_asleep_night = min(nights, key=lambda n: n.total_asleep_minutes) if nights else None
    max_asleep_night = max(nights, key=lambda n: n.total_asleep_minutes) if nights else None
    min_awake_night = min(nights, key=lambda n: n.awake_minutes) if nights else None
    max_awake_night = max(nights, key=lambda n: n.awake_minutes) if nights else None
    last_3 = nights[-3:]

    metric_flags = (
        ("asleep_minutes", count > 0),
        ("awake_minutes", count > 0),
        ("sleep_efficiency", bool(efficiencies)),
        ("bedtime_wake_time", bool(bedtimes_hhmm or wake_times_hhmm)),
        ("sleep_stages", nights_with_stages > 0),
        ("sleep_score", bool(scores)),
        ("hrv", False),
        ("sleep_heart_rate", False),
    )
    available_metrics = [name for name, ok in metric_flags if ok]
    unavailable_metrics = [name for name, ok in metric_flags if not ok]

    stats = SleepPeriodStats(
        days_requested=days_requested,
        nights_with_data=count,
        nights_with_stages=nights_with_stages,
        avg_asleep_minutes=(
            round(sum(n.total_asleep_minutes for n in nights) / count) if count else None
        ),
        avg_deep_minutes=(
            round(sum(n.deep_minutes for n in staged_nights) / nights_with_stages)
            if nights_with_stages
            else None
        ),
        avg_light_minutes=(
            round(sum(n.light_minutes for n in staged_nights) / nights_with_stages)
            if nights_with_stages
            else None
        ),
        avg_rem_minutes=(
            round(sum(n.rem_minutes for n in staged_nights) / nights_with_stages)
            if nights_with_stages
            else None
        ),
        avg_awake_minutes=(
            round(sum(n.awake_minutes for n in nights) / count) if count else None
        ),
        avg_sleep_efficiency=(
            round(sum(efficiencies) / len(efficiencies), 1) if efficiencies else None
        ),
        avg_sleep_score=round(sum(scores) / len(scores), 1) if scores else None,
        short_sleep_nights=len(short_sleep_dates),
        short_sleep_dates=short_sleep_dates,
        nights_7h_plus=sum(
            1 for n in nights if n.total_asleep_minutes >= GOOD_SLEEP_THRESHOLD_MINUTES
        ),
        last_3_nights_avg_asleep_minutes=(
            round(sum(n.total_asleep_minutes for n in last_3) / len(last_3))
            if last_3
            else None
        ),
        min_asleep=(
            SleepExtremum(date=min_asleep_night.date, minutes=min_asleep_night.total_asleep_minutes)
            if min_asleep_night is not None
            else None
        ),
        max_asleep=(
            SleepExtremum(date=max_asleep_night.date, minutes=max_asleep_night.total_asleep_minutes)
            if max_asleep_night is not None
            else None
        ),
        min_awake=(
            SleepExtremum(date=min_awake_night.date, minutes=min_awake_night.awake_minutes)
            if min_awake_night is not None
            else None
        ),
        max_awake=(
            SleepExtremum(date=max_awake_night.date, minutes=max_awake_night.awake_minutes)
            if max_awake_night is not None
            else None
        ),
        earliest_bedtime_local=(
            min(bedtimes_hhmm, key=_bedtime_sort_key) if bedtimes_hhmm else None
        ),
        latest_bedtime_local=(
            max(bedtimes_hhmm, key=_bedtime_sort_key) if bedtimes_hhmm else None
        ),
        earliest_wake_time_local=(
            min(wake_times_hhmm, key=_local_hhmm_to_minutes) if wake_times_hhmm else None
        ),
        latest_wake_time_local=(
            max(wake_times_hhmm, key=_local_hhmm_to_minutes) if wake_times_hhmm else None
        ),
        available_metrics=available_metrics,
        unavailable_metrics=unavailable_metrics,
        latest_night=nights[-1] if nights else None,
    )
    return nights, stats


class SleepSyncService:
    def __init__(
        self,
        *,
        client_factory: Callable[[str], XiaomiSleepClient] | None = None,
        tz_name: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        # __init__ 不执行任何磁盘或网络 I/O，客户端在首次使用时按需创建。
        self._client_factory = client_factory
        self._tz_name = tz_name or "Asia/Shanghai"
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._monotonic_fn = monotonic_fn or time.monotonic
        self._client: XiaomiSleepClient | None = None
        self._qr_sessions: dict[str, dict[str, Any]] = {}
        self._sync_task: asyncio.Task[StoredSleepCache] | None = None
        self._sync_lock = asyncio.Lock()
        self._last_error: str | None = None
        self._error_until: float = 0.0

    def _now_utc(self) -> datetime:
        now = self._now_fn()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _business_today(self) -> date:
        return self._now_utc().astimezone(_resolve_tz(self._tz_name)).date()

    def _get_client(self, region: str) -> XiaomiSleepClient:
        if self._client is None:
            if self._client_factory is not None:
                self._client = self._client_factory(region)
            else:
                self._client = XiaomiSleepClient(region=region)
        return self._client

    def _prune_qr_sessions(self) -> None:
        now_mono = self._monotonic_fn()
        expired = [tok for tok, entry in self._qr_sessions.items() if now_mono >= entry["expires_at"]]
        for tok in expired:
            self._qr_sessions.pop(tok, None)
        while len(self._qr_sessions) >= MAX_QR_SESSIONS:
            oldest = next(iter(self._qr_sessions))
            self._qr_sessions.pop(oldest, None)

    async def _cancel_sync_task(self) -> None:
        task = self._sync_task
        self._sync_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(BaseException):
                await task

    def _resolve_window(
        self, days: int, start_date: str | None, end_date: str | None
    ) -> tuple[date, date, int]:
        today = self._business_today()
        if start_date is None and end_date is None:
            clamped = max(1, min(int(days), MAX_DAYS))
            return today - timedelta(days=clamped - 1), today, clamped
        end_d = _parse_iso_date(end_date) if end_date is not None else today
        if start_date is not None:
            start_d = _parse_iso_date(start_date)
        else:
            clamped = max(1, min(int(days), MAX_DAYS))
            start_d = end_d - timedelta(days=clamped - 1)
        if start_d > end_d:
            raise HealthServiceError(400, "invalid_date_range", "起始日期不能晚于结束日期")
        span = (end_d - start_d).days + 1
        if span > MAX_DAYS:
            raise HealthServiceError(400, "invalid_date_range", f"查询日期跨度不能超过 {MAX_DAYS} 天")
        return start_d, end_d, span

    def get_status(self) -> WearableStatusResponse:
        cfg = load_wearable_config()
        if not cfg.enabled:
            return WearableStatusResponse(
                enabled=False,
                paired=False,
                connected=False,
                region=cfg.region,
                user_id_masked=None,
                last_synced_at=None,
                last_error=None,
            )
        creds = load_xiaomi_credentials()
        if creds is None:
            return WearableStatusResponse(
                enabled=True,
                paired=False,
                connected=False,
                region=cfg.region,
                user_id_masked=None,
                last_synced_at=None,
                last_error=self._last_error,
            )
        cache = load_sleep_cache()
        connected = self._client is not None and self._client.is_connected()
        return WearableStatusResponse(
            enabled=True,
            paired=True,
            connected=connected,
            region=creds.region,
            user_id_masked=mask_user_id(creds.user_id),
            last_synced_at=cache.last_synced_at,
            last_error=self._last_error,
        )

    async def set_enabled(self, enabled: bool, region: str | None = None) -> WearableStatusResponse:
        current = load_wearable_config()
        save_wearable_config(enabled=enabled, region=region or current.region)
        if not enabled:
            self._qr_sessions.clear()
            await self._cancel_sync_task()
            if self._client is not None:
                await self._client.aclose()
                self._client = None
            self._last_error = None
            self._error_until = 0.0
        return self.get_status()

    async def start_qr(self) -> QrStartResponse:
        cfg = load_wearable_config()
        if not cfg.enabled:
            raise HealthServiceError(409, "wearable_disabled", "请先启用手环同步")
        self._prune_qr_sessions()
        client = self._get_client(cfg.region)
        try:
            data = await client.start_qr()
        except MiAuthError as exc:
            raise HealthServiceError(502, "qr_start_failed", str(exc)) from exc
        token = secrets.token_urlsafe(24)
        expires_in = int(data.get("expires_in") or _DEFAULT_QR_EXPIRES_IN)
        self._qr_sessions[token] = {
            "lp": data["lp"],
            "expires_at": self._monotonic_fn() + expires_in,
            "status": "waiting",
            "user_id_masked": None,
            "error": None,
            "region": cfg.region,
        }
        return QrStartResponse(
            token=token,
            qr_data_url=str(data["qr_data_url"]),
            expires_in=expires_in,
        )

    async def poll_qr(self, token: str) -> QrPollResponse:
        entry = self._qr_sessions.get(token)
        if entry is None:
            raise HealthServiceError(404, "qr_not_found", "二维码会话不存在")
        if entry["status"] in ("confirmed", "expired", "error"):
            return QrPollResponse(
                status=entry["status"],
                user_id_masked=entry["user_id_masked"],
                error=entry["error"],
            )
        if self._monotonic_fn() >= entry["expires_at"]:
            entry["status"] = "expired"
            return QrPollResponse(status="expired")

        client = self._get_client(entry["region"])
        try:
            result = await client.poll_qr(entry["lp"])
        except MiAuthError as exc:
            entry["status"] = "error"
            entry["error"] = str(exc)
            return QrPollResponse(status="error", error=str(exc))

        if result.get("status") != "confirmed":
            return QrPollResponse(status="waiting")

        user_id = str(result["user_id"])
        pass_token = str(result["pass_token"])
        try:
            await client.complete_qr(user_id, pass_token, entry["region"])
        except MiAuthError as exc:
            entry["status"] = "error"
            entry["error"] = str(exc)
            return QrPollResponse(status="error", error=str(exc))

        masked = mask_user_id(user_id)
        entry["status"] = "confirmed"
        entry["user_id_masked"] = masked
        self._last_error = None
        self._error_until = 0.0

        # 配对成功后尽力做一次初始同步；失败不影响扫码确认结果。
        try:
            await self._execute_sync_singleflight(DEFAULT_DAYS)
        except Exception as exc:
            logger.warning("Initial sleep sync after QR pairing failed: %s", exc)

        return QrPollResponse(status="confirmed", user_id_masked=masked)

    async def disconnect(self) -> WearableStatusResponse:
        self._qr_sessions.clear()
        await self._cancel_sync_task()
        if self._client is not None:
            self._client.forget()
            await self._client.aclose()
            self._client = None
        clear_xiaomi_credentials()
        self._last_error = None
        self._error_until = 0.0
        return self.get_status()

    async def _run_sync_once(self, days: int) -> StoredSleepCache:
        cfg = load_wearable_config()
        creds = load_xiaomi_credentials()
        if creds is None:
            raise MiAuthError("尚未绑定小米账号")

        cache = load_sleep_cache()
        today = self._business_today()
        is_cold = not cache.last_synced_at and not cache.records
        lookback = max(days, _COLD_START_DAYS if is_cold else _WARM_OVERLAP_DAYS)
        start = today - timedelta(days=lookback)

        client = self._get_client(creds.region or cfg.region)
        fetched = await client.fetch_sleep(start.isoformat(), today.isoformat())

        merged_map: dict[str, SleepRecord] = {
            rec.id: rec for rec in _parse_cached_records(cache.records)
        }
        for rec in fetched:
            merged_map[rec.id] = rec

        cutoff = (today - timedelta(days=CACHE_RETENTION_DAYS)).isoformat()
        merged = sorted(
            (rec for rec in merged_map.values() if rec.local_date >= cutoff),
            key=lambda rec: (rec.local_date, rec.start_at),
        )
        now_iso = self._now_utc().isoformat().replace("+00:00", "Z")
        new_cache = StoredSleepCache(
            last_synced_at=now_iso,
            records=[rec.model_dump() for rec in merged],
        )
        save_sleep_cache(new_cache)
        self._last_error = None
        self._error_until = 0.0
        return new_cache

    async def _execute_sync_singleflight(
        self, days: int, cancel_event: threading.Event | None = None
    ) -> StoredSleepCache:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("请求已取消")
        async with self._sync_lock:
            task = self._sync_task
            if task is None or task.done():
                task = asyncio.create_task(self._run_sync_once(days))
                self._sync_task = task

                def _cleanup(done: asyncio.Task[StoredSleepCache]) -> None:
                    if self._sync_task is done:
                        self._sync_task = None
                    if not done.cancelled():
                        with suppress(Exception):
                            done.exception()

                task.add_done_callback(_cleanup)

        # 使用 asyncio.shield 防止单个调用方取消时连带中止共享同步任务。
        if cancel_event is None:
            return await asyncio.shield(task)
        while not task.done():
            if cancel_event.is_set():
                raise asyncio.CancelledError("请求已取消")
            await asyncio.wait({task}, timeout=_CANCEL_POLL_INTERVAL)
        return task.result()

    async def sync_sleep(
        self,
        days: int = DEFAULT_DAYS,
        *,
        cancel_event: threading.Event | None = None,
    ) -> SleepSummaryResponse:
        clamped = max(1, min(int(days), MAX_DAYS))
        return await self.get_sleep_summary(
            days=clamped, force_refresh=True, cancel_event=cancel_event
        )

    def _is_cache_fresh(self, cache: StoredSleepCache) -> bool:
        synced_dt = _parse_utc_iso(cache.last_synced_at)
        return (
            synced_dt is not None
            and (self._now_utc() - synced_dt).total_seconds() < REFRESH_TTL_SECONDS
        )

    def _build_response_from_cache(
        self,
        cache: StoredSleepCache,
        start_d: date,
        end_d: date,
        days_req: int,
        *,
        status: Literal["ok", "disabled", "unpaired", "auth_expired", "unavailable"],
        stale: bool,
        warnings: list[str],
    ) -> SleepSummaryResponse:
        tz = _resolve_tz(self._tz_name)
        nights, stats = aggregate_sleep(
            _parse_cached_records(cache.records),
            start_d,
            end_d,
            days_req,
            tz_name=self._tz_name,
        )
        data_as_of = (
            (stats.latest_night.wake_time or stats.latest_night.date)
            if stats.latest_night is not None
            else None
        )
        return SleepSummaryResponse(
            status=status,
            meta=SleepMeta(
                data_as_of=data_as_of,
                last_synced_at=cache.last_synced_at,
                last_synced_local=_format_local_datetime(cache.last_synced_at, tz),
                stale=stale,
            ),
            summary=stats,
            nights=nights,
            warnings=warnings,
        )

    def read_cached_sleep_summary(
        self,
        days: int = DEFAULT_DAYS,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> SleepSummaryResponse:
        start_d, end_d, days_req = self._resolve_window(days, start_date, end_date)
        cfg = load_wearable_config()
        if not cfg.enabled:
            return SleepSummaryResponse(
                status="disabled",
                meta=SleepMeta(stale=False),
                summary=SleepPeriodStats(days_requested=days_req, nights_with_data=0),
                nights=[],
                warnings=[],
            )
        creds = load_xiaomi_credentials()
        if creds is None:
            return SleepSummaryResponse(
                status="unpaired",
                meta=SleepMeta(stale=False),
                summary=SleepPeriodStats(days_requested=days_req, nights_with_data=0),
                nights=[],
                warnings=[],
            )
        cache = load_sleep_cache()
        stale = not self._is_cache_fresh(cache)
        warnings: list[str] = []
        if stale:
            warnings.append(
                "本地缓存已过期，如需最新数据请显式传 refresh=true 触发同步。"
                if cache.records
                else "暂无本地睡眠缓存，如需拉取最新数据请显式传 refresh=true 触发同步。"
            )
        return self._build_response_from_cache(
            cache,
            start_d,
            end_d,
            days_req,
            status="ok",
            stale=stale,
            warnings=warnings,
        )

    async def get_sleep_summary(
        self,
        days: int = DEFAULT_DAYS,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        force_refresh: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> SleepSummaryResponse:
        start_d, end_d, days_req = self._resolve_window(days, start_date, end_date)
        cfg = load_wearable_config()
        if not cfg.enabled:
            return SleepSummaryResponse(
                status="disabled",
                meta=SleepMeta(stale=False),
                summary=SleepPeriodStats(days_requested=days_req, nights_with_data=0),
                nights=[],
                warnings=[],
            )
        creds = load_xiaomi_credentials()
        if creds is None:
            return SleepSummaryResponse(
                status="unpaired",
                meta=SleepMeta(stale=False),
                summary=SleepPeriodStats(days_requested=days_req, nights_with_data=0),
                nights=[],
                warnings=[],
            )

        cache = load_sleep_cache()
        fresh = self._is_cache_fresh(cache)
        now_mono = self._monotonic_fn()
        should_refresh = force_refresh or (not fresh and now_mono >= self._error_until)

        stale = False
        status: Literal["ok", "disabled", "unpaired", "auth_expired", "unavailable"] = "ok"
        warnings: list[str] = []

        if should_refresh:
            fetch_days = max(days_req, (self._business_today() - start_d).days + 1)
            try:
                cache = await self._execute_sync_singleflight(
                    fetch_days, cancel_event=cancel_event
                )
            except MiAuthError as exc:
                self._last_error = str(exc)
                self._error_until = self._monotonic_fn() + ERROR_COOLDOWN_SECONDS
                status = "auth_expired"
                stale = True
                warnings.append("登录状态已过期，请重新扫码配对")
            except (MiCloudError, MiRateLimitError) as exc:
                self._last_error = str(exc)
                self._error_until = self._monotonic_fn() + ERROR_COOLDOWN_SECONDS
                stale = True
                if cache.records:
                    warnings.append("同步失败，当前展示本地缓存数据")
                else:
                    status = "unavailable"
                    warnings.append(str(exc))
        elif not fresh:
            stale = True
            if self._last_error:
                warnings.append(self._last_error)

        return self._build_response_from_cache(
            cache,
            start_d,
            end_d,
            days_req,
            status=status,
            stale=stale,
            warnings=warnings,
        )

    def runtime_secrets(self) -> tuple[str, ...]:
        if self._client is None:
            return ()
        return self._client.runtime_secrets()

    async def aclose(self) -> None:
        await self._cancel_sync_task()
        if self._client is not None:
            await self._client.aclose()
            self._client = None
