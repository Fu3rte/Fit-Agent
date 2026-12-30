import asyncio
import base64
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app import health_config
from app.agent.tools.business import business_tool_declarations
from app.agent.tools.health import (
    HEALTH_TOOL_BUDGET,
    SleepSummaryArguments,
    bind_health_tools,
)
from app.application.health.models import (
    SleepDailySummary,
    SleepMeta,
    SleepPeriodStats,
    SleepRecord,
    SleepSessionSummary,
    SleepStage,
    SleepSummaryResponse,
)
from app.application.health.service import (
    REFRESH_TTL_SECONDS,
    SleepSyncService,
    aggregate_sleep,
)
from app.application.health.xiaomi import MiAuthError, MiCloudError
from app.application.session.credentials import CredentialFilter
from app.domain.business.models import BusinessContext
from app.health_config import (
    StoredSleepCache,
    load_sleep_cache,
    load_xiaomi_credentials,
    save_sleep_cache,
    save_xiaomi_credentials,
    wearable_secrets,
)
from app.interfaces.http_api.routes import health as health_routes

_EXPECTED_PREEXISTING_TOOLS = {
    "get_profile",
    "prepare_profile_update",
    "get_profile_update_status",
    "search_exercises",
    "get_exercise_details",
    "calculate_date",
    "get_pending_proposal",
    "cancel_pending_proposal",
    "get_workout",
    "list_workouts",
    "prepare_workout",
    "get_workout_save_status",
    "get_current_plan",
    "get_plan",
    "list_plans",
    "prepare_plan",
    "get_plan_save_status",
    "prepare_plan_import",
    "prepare_plan_adjustment",
}

_EXPECTED_MEMORY_TOOLS = {
    "search_sessions",
    "read_session_entries",
    "search_memory",
    "read_memory",
    "flag_memory_note",
}

_REMOVED_HEALTH_TOOLS = {
    "get_health_recovery_context",
    "get_health_metrics",
    "get_health_sync_status",
    "trigger_health_sync",
}


class FakeXiaomiClient:
    def __init__(self, region: str = "cn") -> None:
        self.region = region
        self.connected = False
        self.fetch_calls = 0
        self.records: list[SleepRecord] = []
        self.fetch_error: Exception | None = None
        self.poll_result: dict[str, Any] = {
            "status": "confirmed",
            "user_id": "1234567890",
            "pass_token": "pt-fake-secret-token-12345",
        }
        self._secrets: tuple[str, ...] = ()

    def is_connected(self) -> bool:
        return self.connected

    async def start_qr(self) -> dict[str, Any]:
        return {
            "login_url": "https://account.xiaomi.com/longPolling/login?ticket=demo",
            "lp": "https://account.xiaomi.com/longPolling/poll?k=demo",
            "qr_data_url": "data:image/svg+xml;charset=utf-8,%3Csvg%3E%3C/svg%3E",
            "expires_in": 300,
        }

    async def poll_qr(self, _lp: str) -> dict[str, Any]:
        return self.poll_result

    async def complete_qr(
        self, user_id: str, pass_token: str, region: str = "cn"
    ) -> None:
        self.connected = True
        ssec_b64 = base64.b64encode(b"0123456789abcdef").decode()
        self._secrets = (pass_token, ssec_b64)
        save_xiaomi_credentials(user_id=user_id, pass_token=pass_token, region=region)

    async def fetch_sleep(self, _start_date: str, _end_date: str) -> list[SleepRecord]:
        self.fetch_calls += 1
        if self.fetch_error is not None:
            raise self.fetch_error
        return list(self.records)

    def runtime_secrets(self) -> tuple[str, ...]:
        return self._secrets

    def forget(self) -> None:
        self.connected = False
        self._secrets = ()

    async def aclose(self) -> None:
        self.connected = False


def _sample_records() -> list[SleepRecord]:
    return [
        SleepRecord(
            id="mi:sleep:u1:1",
            local_date="2026-12-20",
            start_at="2026-12-19T16:00:00Z",
            end_at="2026-12-19T22:00:00Z",
            duration_minutes=360,
            time_asleep_minutes=330,
            time_awake_minutes=30,
            sleep_score=70,
            stages=[
                SleepStage(stage="deep", minutes=60),
                SleepStage(stage="light", minutes=210),
                SleepStage(stage="rem", minutes=60),
                SleepStage(stage="awake", minutes=30),
            ],
        ),
        SleepRecord(
            id="mi:sleep:u1:2",
            local_date="2026-12-21",
            start_at="2026-12-20T15:00:00Z",
            end_at="2026-12-20T23:00:00Z",
            duration_minutes=480,
            time_asleep_minutes=450,
            time_awake_minutes=30,
            sleep_score=85,
            stages=[
                SleepStage(stage="deep", minutes=90),
                SleepStage(stage="light", minutes=270),
                SleepStage(stage="rem", minutes=90),
                SleepStage(stage="awake", minutes=30),
            ],
        ),
        SleepRecord(
            id="mi:sleep:u1:3",
            local_date="2026-12-22",
            start_at="2026-12-21T15:30:00Z",
            end_at="2026-12-21T23:00:00Z",
            duration_minutes=450,
            time_asleep_minutes=420,
            time_awake_minutes=30,
            sleep_score=88,
            stages=[
                SleepStage(stage="deep", minutes=90),
                SleepStage(stage="light", minutes=240),
                SleepStage(stage="rem", minutes=90),
                SleepStage(stage="awake", minutes=30),
            ],
        ),
    ]


def _business_context() -> BusinessContext:
    return BusinessContext(
        timezone="Asia/Shanghai",
        business_date="2026-12-22",
        session_id="11111111-1111-4111-8111-111111111111",
        run_id="22222222-2222-4222-8222-222222222222",
        request_entry_id="33333333-3333-4333-8333-333333333333",
        source_entry_id="44444444-4444-4444-8444-444444444444",
    )


def _build_app(service: SleepSyncService) -> FastAPI:
    app = FastAPI()
    app.state.health = service
    app.include_router(health_routes.router)
    return app


@pytest.fixture(autouse=True)
def isolated_data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(health_config, "DATA_ROOT", tmp_path)
    return tmp_path


async def test_routes_disabled_and_qr_validation() -> None:
    fake = FakeXiaomiClient()
    service = SleepSyncService(
        client_factory=lambda region: fake,
        now_fn=lambda: datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc),
    )
    app = _build_app(service)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            timeout=10.0,
        ) as client:
            status_resp = await client.get("/api/health-sync/status")
            assert status_resp.status_code == 200
            assert status_resp.headers["cache-control"] == "no-store"
            assert status_resp.json()["enabled"] is False

            sleep_resp = await client.get("/api/health-sync/sleep?days=14")
            assert sleep_resp.status_code == 200
            assert sleep_resp.headers["cache-control"] == "no-store"
            assert sleep_resp.json()["status"] == "disabled"
            assert fake.fetch_calls == 0

            qr_resp = await client.post("/api/health-sync/qr/start")
            assert qr_resp.status_code == 409
            assert qr_resp.headers["cache-control"] == "no-store"

            missing_poll = await client.get("/api/health-sync/qr/poll?token=missing")
            assert missing_poll.status_code == 404
            assert missing_poll.headers["cache-control"] == "no-store"

            for bad_days in (0, 31):
                bad_resp = await client.get(f"/api/health-sync/sleep?days={bad_days}")
                assert bad_resp.status_code == 422
    finally:
        await service.aclose()


async def test_routes_pair_cache_stale_auth_expired_and_disconnect() -> None:
    fake = FakeXiaomiClient()
    fake.records = _sample_records()
    service = SleepSyncService(
        client_factory=lambda region: fake,
        now_fn=lambda: datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc),
    )
    app = _build_app(service)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            timeout=10.0,
        ) as client:
            cfg_resp = await client.put(
                "/api/health-sync/config",
                json={"enabled": True, "region": "cn"},
            )
            assert cfg_resp.status_code == 200
            assert cfg_resp.headers["cache-control"] == "no-store"
            assert cfg_resp.json()["enabled"] is True

            start_resp = await client.post("/api/health-sync/qr/start")
            assert start_resp.status_code == 200
            assert start_resp.headers["cache-control"] == "no-store"
            token = start_resp.json()["token"]

            # 配对确认时会尽力触发一次初始同步（fetch_calls == 1）。
            poll_resp = await client.get(f"/api/health-sync/qr/poll?token={token}")
            assert poll_resp.status_code == 200
            assert poll_resp.headers["cache-control"] == "no-store"
            assert poll_resp.json()["status"] == "confirmed"
            assert fake.fetch_calls == 1

            status_resp = await client.get("/api/health-sync/status")
            assert status_resp.json()["paired"] is True
            assert status_resp.json()["connected"] is True

            sleep_1 = await client.get("/api/health-sync/sleep?days=14")
            assert sleep_1.status_code == 200
            assert sleep_1.headers["cache-control"] == "no-store"
            payload = sleep_1.json()
            assert payload["status"] == "ok"
            assert payload["meta"]["stale"] is False
            summary = payload["summary"]
            assert summary["avg_asleep_minutes"] == 400
            assert summary["short_sleep_nights"] == 1
            assert summary["short_sleep_dates"] == ["2026-12-20"]
            assert summary["nights_7h_plus"] == 2
            assert summary["nights_with_stages"] == 3
            assert summary["avg_deep_minutes"] == 80
            assert summary["avg_light_minutes"] == 240
            assert summary["avg_rem_minutes"] == 80
            assert summary["avg_awake_minutes"] == 30
            assert summary["avg_sleep_efficiency"] == 92.9
            assert "avg_duration_minutes" not in summary
            assert "total_duration_minutes" not in summary["latest_night"]
            assert summary["last_3_nights_avg_asleep_minutes"] == 400
            assert summary["avg_sleep_score"] == 81.0
            assert summary["latest_night"]["date"] == "2026-12-22"
            assert payload["meta"]["last_synced_local"] == "2026-12-22 12:00"
            assert fake.fetch_calls == 1

            # 第二次读取命中暖缓存，不再请求上游。
            sleep_2 = await client.get("/api/health-sync/sleep?days=14")
            assert sleep_2.status_code == 200
            assert fake.fetch_calls == 1

            # 强制刷新遇云端错误时回退缓存并标记 stale=True。
            fake.fetch_error = MiCloudError("upstream boom")
            sync_stale = await client.post("/api/health-sync/sync?days=14")
            assert sync_stale.status_code == 200
            assert sync_stale.headers["cache-control"] == "no-store"
            stale_data = sync_stale.json()
            assert stale_data["status"] == "ok"
            assert stale_data["meta"]["stale"] is True
            assert stale_data["warnings"]

            # 上游认证失效时返回 auth_expired 且 stale=True。
            fake.fetch_error = MiAuthError("token expired")
            auth_resp = await client.get("/api/health-sync/sleep?days=14&refresh=true")
            assert auth_resp.status_code == 200
            auth_data = auth_resp.json()
            assert auth_data["status"] == "auth_expired"
            assert auth_data["meta"]["stale"] is True

            disc_resp = await client.post("/api/health-sync/disconnect")
            assert disc_resp.status_code == 200
            assert disc_resp.headers["cache-control"] == "no-store"
            assert disc_resp.json()["paired"] is False
            assert load_xiaomi_credentials() is None
            assert load_sleep_cache().records == []
    finally:
        await service.aclose()


def test_business_tool_declarations_exact_25_with_single_sleep_tool() -> None:
    names = [decl.name for decl in business_tool_declarations()]
    assert len(names) == 25
    assert len(names) == len(set(names))
    name_set = set(names)
    assert name_set == _EXPECTED_PREEXISTING_TOOLS | _EXPECTED_MEMORY_TOOLS | {"get_sleep_summary"}
    assert name_set.isdisjoint(_REMOVED_HEALTH_TOOLS)


def test_bound_get_sleep_summary_states_and_budget_trim() -> None:
    fake = FakeXiaomiClient()
    fake.records = _sample_records()
    loop = asyncio.new_event_loop()
    service = SleepSyncService(
        client_factory=lambda region: fake,
        now_fn=lambda: datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc),
    )
    tools = bind_health_tools(service, _business_context(), loop.run_until_complete)
    try:
        disabled = tools["get_sleep_summary"].execute(
            "tc-dis", SleepSummaryArguments(), None, None
        )
        assert disabled.is_error is False
        assert json.loads(disabled.content[0].text)["status"] == "disabled"

        loop.run_until_complete(service.set_enabled(True, "cn"))
        unpaired = tools["get_sleep_summary"].execute(
            "tc-unp", SleepSummaryArguments(), None, None
        )
        assert unpaired.is_error is False
        assert json.loads(unpaired.content[0].text)["status"] == "unpaired"

        loop.run_until_complete(
            fake.complete_qr("1234567890", "pt-tool-secret-123456", "cn")
        )
        # 默认 refresh=False 仅读本地缓存：空缓存立即返回 stale=True 且不请求云端。
        empty_cached = tools["get_sleep_summary"].execute(
            "tc-empty", SleepSummaryArguments(), None, None
        )
        assert empty_cached.is_error is False
        empty_payload = json.loads(empty_cached.content[0].text)
        assert empty_payload["status"] == "ok"
        assert empty_payload["meta"]["stale"] is True
        assert empty_payload["nights"] == []
        assert empty_payload["warnings"]
        assert fake.fetch_calls == 0

        # 显式传 refresh=True 才会请求云端并刷新本地缓存。
        refreshed = tools["get_sleep_summary"].execute(
            "tc-refresh", SleepSummaryArguments(refresh=True), None, None
        )
        assert refreshed.is_error is False
        refreshed_payload = json.loads(refreshed.content[0].text)
        assert refreshed_payload["status"] == "ok"
        assert refreshed_payload["meta"]["stale"] is False
        assert refreshed_payload["summary"]["days_requested"] == 14
        assert refreshed_payload["summary"]["avg_asleep_minutes"] == 400
        assert fake.fetch_calls == 1

        # 命中缓存后再次默认调用仍不请求云端。
        ok = tools["get_sleep_summary"].execute(
            "tc-ok", SleepSummaryArguments(), None, None
        )
        assert ok.is_error is False
        ok_payload = json.loads(ok.content[0].text)
        assert ok_payload["status"] == "ok"
        assert ok_payload["meta"]["stale"] is False
        assert ok_payload["summary"]["avg_asleep_minutes"] == 400
        assert fake.fetch_calls == 1
    finally:
        loop.run_until_complete(service.aclose())
        loop.close()

    # 构造超预算响应：验证先省略 sessions，仍超预算再裁剪最早明细并注明范围。
    class OversizedService:
        def _build(self) -> SleepSummaryResponse:
            nights = [
                SleepDailySummary(
                    date=f"2026-11-{day:02d}",
                    total_asleep_minutes=420,
                    deep_minutes=90,
                    light_minutes=240,
                    rem_minutes=90,
                    awake_minutes=30,
                    nap_minutes=0,
                    sleep_efficiency=93.3,
                    sleep_score=85,
                    bedtime=f"2026-11-{day - 1:02d}T15:00:00Z",
                    wake_time=f"2026-11-{day:02d}T23:00:00Z",
                    sessions_count=2,
                    sessions=[
                        SleepSessionSummary(
                            start_local=f"2026-11-{day - 1:02d} 23:00",
                            end_local=f"2026-11-{day:02d} 06:30",
                            asleep_minutes=390,
                            awake_minutes=25,
                            has_stages=True,
                            is_nap=False,
                        ),
                        SleepSessionSummary(
                            start_local=f"2026-11-{day:02d} 13:00",
                            end_local=f"2026-11-{day:02d} 13:35",
                            asleep_minutes=30,
                            awake_minutes=5,
                            has_stages=False,
                            is_nap=True,
                        ),
                    ],
                )
                for day in range(2, 31)
            ]
            return SleepSummaryResponse(
                status="ok",
                meta=SleepMeta(data_as_of="2026-11-30", last_synced_at="2026-11-30T00:00:00Z"),
                summary=SleepPeriodStats(days_requested=30, nights_with_data=len(nights)),
                nights=nights,
                warnings=[],
            )

        def read_cached_sleep_summary(self, **_kwargs: Any) -> SleepSummaryResponse:
            return self._build()

        async def get_sleep_summary(self, **_kwargs: Any) -> SleepSummaryResponse:
            return self._build()

    oversized_tools = bind_health_tools(
        OversizedService(),
        _business_context(),
        asyncio.run,
    )
    trimmed = oversized_tools["get_sleep_summary"].execute(
        "tc-trim", SleepSummaryArguments(days=30), None, None
    )
    assert trimmed.is_error is False
    trimmed_text = trimmed.content[0].text
    assert len(trimmed_text) <= HEALTH_TOOL_BUDGET
    trimmed_payload = json.loads(trimmed_text)
    assert len(trimmed_payload["nights"]) < 29
    assert trimmed_payload["nights"][-1]["date"] == "2026-11-30"
    assert all(n["sessions"] == [] for n in trimmed_payload["nights"])
    first_kept = trimmed_payload["nights"][0]["date"]
    assert any(
        "已省略分段 sessions 明细" in w for w in trimmed_payload["warnings"]
    )
    assert any(
        f"{first_kept} 至 2026-11-30" in w and "summary 仍覆盖完整查询窗口" in w
        for w in trimmed_payload["warnings"]
    )


def test_budget_trim_omits_sessions_before_dropping_nights() -> None:
    class SessionsHeavyService:
        def read_cached_sleep_summary(self, **_kwargs: Any) -> SleepSummaryResponse:
            nights = [
                SleepDailySummary(
                    date=f"2026-12-{day:02d}",
                    total_asleep_minutes=420,
                    deep_minutes=90,
                    light_minutes=240,
                    rem_minutes=90,
                    awake_minutes=30,
                    nap_minutes=0,
                    sleep_efficiency=93.3,
                    sleep_score=82,
                    bedtime=f"2026-12-{day - 1:02d}T15:00:00Z",
                    wake_time=f"2026-12-{day:02d}T23:00:00Z",
                    bedtime_local=f"2026-12-{day - 1:02d} 23:00",
                    wake_time_local=f"2026-12-{day:02d} 07:00",
                    has_stages=True,
                    sessions_count=6,
                    sessions=[
                        SleepSessionSummary(
                            start_local=f"2026-12-{day:02d} 0{i}:00",
                            end_local=f"2026-12-{day:02d} 0{i}:45",
                            asleep_minutes=40,
                            awake_minutes=5,
                            has_stages=False,
                            is_nap=i > 0,
                        )
                        for i in range(6)
                    ],
                )
                for day in range(10, 18)
            ]
            return SleepSummaryResponse(
                status="ok",
                meta=SleepMeta(data_as_of="2026-12-17", last_synced_at="2026-12-17T00:00:00Z"),
                summary=SleepPeriodStats(days_requested=8, nights_with_data=len(nights)),
                nights=nights,
                warnings=[],
            )

        async def get_sleep_summary(self, **_kwargs: Any) -> SleepSummaryResponse:
            return self.read_cached_sleep_summary(**_kwargs)

    tools = bind_health_tools(SessionsHeavyService(), _business_context(), asyncio.run)
    res = tools["get_sleep_summary"].execute(
        "tc-sess", SleepSummaryArguments(days=8), None, None
    )
    assert res.is_error is False
    payload = json.loads(res.content[0].text)
    assert len(res.content[0].text) <= HEALTH_TOOL_BUDGET
    assert len(payload["nights"]) == 8
    assert all(n["sessions"] == [] for n in payload["nights"])
    assert any("已省略分段 sessions 明细" in w for w in payload["warnings"])
    assert not any("仅保留" in w for w in payload["warnings"])


def test_tool_stale_cache_returns_immediately_without_cloud_sync() -> None:
    fake = FakeXiaomiClient()
    fake.records = _sample_records()
    now = datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc)
    stale_synced = (now - timedelta(seconds=REFRESH_TTL_SECONDS + 120)).isoformat().replace(
        "+00:00", "Z"
    )
    loop = asyncio.new_event_loop()
    service = SleepSyncService(client_factory=lambda region: fake, now_fn=lambda: now)
    tools = bind_health_tools(service, _business_context(), loop.run_until_complete)
    try:
        loop.run_until_complete(service.set_enabled(True, "cn"))
        loop.run_until_complete(
            fake.complete_qr("1234567890", "pt-stale-secret-123456", "cn")
        )
        save_sleep_cache(
            StoredSleepCache(
                last_synced_at=stale_synced,
                records=[rec.model_dump() for rec in _sample_records()],
            )
        )
        res = tools["get_sleep_summary"].execute(
            "tc-stale", SleepSummaryArguments(days=14), None, None
        )
        assert res.is_error is False
        payload = json.loads(res.content[0].text)
        assert payload["status"] == "ok"
        assert payload["meta"]["stale"] is True
        assert payload["warnings"]
        assert payload["summary"]["nights_with_data"] == 3
        assert fake.fetch_calls == 0

        refreshed = tools["get_sleep_summary"].execute(
            "tc-sync", SleepSummaryArguments(days=14, refresh=True), None, None
        )
        assert refreshed.is_error is False
        ref_payload = json.loads(refreshed.content[0].text)
        assert ref_payload["meta"]["stale"] is False
        assert fake.fetch_calls == 1
    finally:
        loop.run_until_complete(service.aclose())
        loop.close()


def test_aggregate_sleep_multisegment_anchor_and_per_record_awake() -> None:
    records = [
        # 未打 is_nap 标签的短片段：无 stages，但有 time_awake_minutes=15。
        SleepRecord(
            id="seg-afternoon",
            local_date="2026-12-20",
            start_at="2026-12-20T05:30:00Z",  # 2026-12-20 13:30 +08:00
            end_at="2026-12-20T06:30:00Z",  # 2026-12-20 14:30 +08:00
            duration_minutes=60,
            time_asleep_minutes=45,
            time_awake_minutes=15,
            is_nap=False,
            stages=[],
        ),
        # 主夜间片段：有 stages，awake=20。
        SleepRecord(
            id="seg-main",
            local_date="2026-12-20",
            start_at="2026-12-19T15:00:00Z",  # 2026-12-19 23:00 +08:00
            end_at="2026-12-19T23:00:00Z",  # 2026-12-20 07:00 +08:00
            duration_minutes=480,
            time_asleep_minutes=460,
            time_awake_minutes=20,
            sleep_score=84,
            is_nap=False,
            stages=[
                SleepStage(stage="deep", minutes=100),
                SleepStage(stage="light", minutes=270),
                SleepStage(stage="rem", minutes=90),
                SleepStage(stage="awake", minutes=20),
            ],
        ),
        # 同入睡时长、不同 duration 与开始时间，验证 tie-break 规则。
        SleepRecord(
            id="tie-shorter-dur",
            local_date="2026-12-21",
            start_at="2026-12-20T16:00:00Z",  # 2026-12-21 00:00
            end_at="2026-12-20T20:00:00Z",  # 2026-12-21 04:00
            duration_minutes=240,
            time_asleep_minutes=200,
            time_awake_minutes=40,
            stages=[],
        ),
        SleepRecord(
            id="tie-longer-dur-later",
            local_date="2026-12-21",
            start_at="2026-12-21T02:00:00Z",  # 2026-12-21 10:00
            end_at="2026-12-21T06:20:00Z",  # 2026-12-21 14:20
            duration_minutes=260,
            time_asleep_minutes=200,
            time_awake_minutes=60,
            stages=[],
        ),
        SleepRecord(
            id="tie-longer-dur-earlier",
            local_date="2026-12-21",
            start_at="2026-12-20T15:30:00Z",  # 2026-12-20 23:30
            end_at="2026-12-20T19:50:00Z",  # 2026-12-21 03:50
            duration_minutes=260,
            time_asleep_minutes=200,
            time_awake_minutes=60,
            stages=[],
        ),
    ]
    nights, _ = aggregate_sleep(records, date(2026, 12, 20), date(2026, 12, 21), 2)
    day_20, day_21 = nights

    assert day_20.bedtime_local == "2026-12-19 23:00"
    assert day_20.wake_time_local == "2026-12-20 07:00"
    assert day_20.total_asleep_minutes == 505
    assert day_20.nap_minutes == 45
    assert day_20.unstaged_minutes == 0
    # 夜间睡眠效率排除午睡：460 / (460 + 20) = 95.8%。
    assert day_20.sleep_efficiency == 95.8
    # 单条记录判定 awake：20 + 15 = 35，无阶段片段的清醒分钟数不被吞掉。
    assert day_20.awake_minutes == 35
    assert day_20.has_stages is True
    assert [s.start_local for s in day_20.sessions] == [
        "2026-12-19 23:00",
        "2026-12-20 13:30",
    ]
    assert [s.awake_minutes for s in day_20.sessions] == [20, 15]
    assert [s.has_stages for s in day_20.sessions] == [True, False]
    assert [s.is_nap for s in day_20.sessions] == [False, True]

    # tie-break: duration 260 > 240, 再取最早 start_at (23:30 < 10:00)。
    assert day_21.bedtime_local == "2026-12-20 23:30"
    assert day_21.wake_time_local == "2026-12-21 03:50"
    assert day_21.unstaged_minutes == 600
    assert day_21.nap_minutes == 0
    # 夜间无分期汇总：600 / (600 + 160) = 78.9%。
    assert day_21.sleep_efficiency == 78.9


def test_aggregate_sleep_stage_denominator_and_unavailable_metrics() -> None:
    partial_records = [
        SleepRecord(
            id="s1",
            local_date="2026-12-20",
            start_at="2026-12-19T15:40:00Z",  # 23:40 +08:00
            end_at="2026-12-19T23:10:00Z",  # 07:10 +08:00
            duration_minutes=450,
            time_asleep_minutes=430,
            time_awake_minutes=20,
            stages=[
                SleepStage(stage="deep", minutes=80),
                SleepStage(stage="light", minutes=250),
                SleepStage(stage="rem", minutes=100),
                SleepStage(stage="awake", minutes=20),
            ],
        ),
        SleepRecord(
            id="s2",
            local_date="2026-12-21",
            start_at="2026-12-20T16:20:00Z",  # 00:20 +08:00
            end_at="2026-12-20T22:50:00Z",  # 06:50 +08:00
            duration_minutes=390,
            time_asleep_minutes=350,
            time_awake_minutes=40,
            stages=[
                SleepStage(stage="deep", minutes=60),
                SleepStage(stage="light", minutes=210),
                SleepStage(stage="rem", minutes=80),
                SleepStage(stage="awake", minutes=40),
            ],
        ),
        SleepRecord(
            id="s3-no-stages",
            local_date="2026-12-22",
            start_at="2026-12-21T17:30:00Z",  # 01:30 +08:00
            end_at="2026-12-22T01:00:00Z",  # 09:00 +08:00
            duration_minutes=450,
            time_asleep_minutes=420,
            time_awake_minutes=30,
            stages=[],
        ),
    ]
    _, stats = aggregate_sleep(
        partial_records, date(2026, 12, 20), date(2026, 12, 22), 3
    )
    assert stats.nights_with_data == 3
    assert stats.nights_with_stages == 2
    assert stats.avg_deep_minutes == 70
    assert stats.avg_light_minutes == 230
    assert stats.avg_rem_minutes == 90
    assert stats.avg_asleep_minutes == 400
    assert stats.avg_awake_minutes == 30
    assert stats.avg_sleep_efficiency == 92.9
    assert "sleep_efficiency" in stats.available_metrics
    assert "duration_minutes" not in stats.available_metrics
    assert stats.min_asleep is not None and (stats.min_asleep.date, stats.min_asleep.minutes) == ("2026-12-21", 350)
    assert stats.max_asleep is not None and (stats.max_asleep.date, stats.max_asleep.minutes) == ("2026-12-20", 430)
    assert stats.min_awake is not None and (stats.min_awake.date, stats.min_awake.minutes) == ("2026-12-20", 20)
    assert stats.max_awake is not None and (stats.max_awake.date, stats.max_awake.minutes) == ("2026-12-21", 40)
    assert stats.short_sleep_dates == ["2026-12-21"]
    assert stats.nights_7h_plus == 2
    assert stats.last_3_nights_avg_asleep_minutes == 400
    # 跨午夜排序：23:40 早于 01:30。
    assert stats.earliest_bedtime_local == "23:40"
    assert stats.latest_bedtime_local == "01:30"
    assert stats.earliest_wake_time_local == "06:50"
    assert stats.latest_wake_time_local == "09:00"
    assert "sleep_stages" in stats.available_metrics
    assert "sleep_score" in stats.unavailable_metrics
    assert "hrv" in stats.unavailable_metrics
    assert "sleep_heart_rate" in stats.unavailable_metrics

    # 无分期夜数时分期均值必须返回 None，而非 0。
    _, no_stage_stats = aggregate_sleep(
        [partial_records[2]], date(2026, 12, 22), date(2026, 12, 22), 1
    )
    assert no_stage_stats.nights_with_stages == 0
    assert no_stage_stats.avg_deep_minutes is None
    assert no_stage_stats.avg_light_minutes is None
    assert no_stage_stats.avg_rem_minutes is None
    assert "sleep_stages" in no_stage_stats.unavailable_metrics


async def test_credential_filter_detects_pass_token_and_ssecurity() -> None:
    fake = FakeXiaomiClient()
    pass_token = "pt-filter-secret-token-9999"
    ssec_b64 = base64.b64encode(b"0123456789abcdef").decode()
    service = SleepSyncService(client_factory=lambda region: fake)
    try:
        await service.set_enabled(True, "cn")
        started = await service.start_qr()
        fake.poll_result = {
            "status": "confirmed",
            "user_id": "1234567890",
            "pass_token": pass_token,
        }
        await service.poll_qr(started.token)

        cred_filter = CredentialFilter(wearable_secrets(service.runtime_secrets()))
        assert cred_filter.contains(f"leaked {pass_token} here") is True
        assert cred_filter.contains(f"leaked {ssec_b64} here") is True
        assert cred_filter.contains("normal sleep summary 420 minutes") is False
    finally:
        await service.aclose()
