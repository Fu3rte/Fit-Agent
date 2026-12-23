import asyncio
import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, unquote

import httpx
import pytest

from app.application.health.xiaomi import (
    DATA_PATH,
    LOGIN_PATH,
    QR_URL_PATH,
    MiAuthError,
    MiRateLimitError,
    XiaomiSleepClient,
    decrypt_b64,
    encrypt_b64,
    is_allowed_xiaomi_url,
    make_qr_data_url,
    map_sleep_items,
    parse_login_body,
    rc4_crypt,
    signature,
    signed_nonce,
)
from app.health_config import StoredXiaomiCredentials


def _decode_signed_request(request: httpx.Request, ssecurity: bytes) -> tuple[bytes, dict[str, Any]]:
    form = parse_qs(request.content.decode("utf-8"))
    nonce = base64.b64decode(form["_nonce"][0])
    signed = signed_nonce(ssecurity, nonce)
    data = json.loads(decrypt_b64(signed, form["data"][0]))
    return signed, data


def _encrypted_cloud_response(signed: bytes, payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, text=encrypt_b64(signed, json.dumps(payload)))


def test_rc4_crypt_rfc6229_vector_and_round_trip() -> None:
    # RFC 6229 §2 RC4-drop1024 测试向量。
    assert rc4_crypt(bytes(range(1, 33)), bytes(16)).hex() == "7fec5bfd9f9b89ce6548309092d7e958"

    key = b"xiaomi-test-key-0123456789abcdef"
    plain = '{"sleep":"深度睡眠"}'
    cipher = encrypt_b64(key, plain)
    assert decrypt_b64(key, cipher).decode("utf-8") == plain

    with pytest.raises(ValueError):
        rc4_crypt(b"", b"abc")


def test_signature_deterministic_and_parse_login_body() -> None:
    key = b"secret-signing-key"
    values = {"data": '{"key":"sleep"}', "rc4_hash__": "abc=="}
    sig1 = signature("post", DATA_PATH, values, key)
    sig2 = signature("POST", DATA_PATH, values, key)
    expected_raw = f"POST&{DATA_PATH}&data={values['data']}&rc4_hash__=abc==&{base64.b64encode(key).decode()}"
    expected = base64.b64encode(hashlib.sha1(expected_raw.encode()).digest()).decode()
    assert sig1 == sig2 == expected

    parsed = parse_login_body('&&&START&&&{"code":0,"userId":"12345"}')
    assert parsed == {"code": 0, "userId": "12345"}
    assert parse_login_body('{"code":0}') == {"code": 0}

    with pytest.raises(ValueError):
        parse_login_body('&&&START&&&["not-a-dict"]')


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://account.xiaomi.com/longPolling/loginUrl", True),
        ("https://cn.hlth.io.mi.com/app/v1/data/get_fitness_data_by_time", True),
        ("https://hlth.io.mi.com/app/v1/data/get_fitness_data_by_time", True),
        ("https://sg.hlth.io.mi.com/app/v1/data/get_fitness_data_by_time", True),
        ("http://account.xiaomi.com/pass/serviceLogin", False),
        ("https://user:pass@account.xiaomi.com/pass/serviceLogin", False),
        ("https://xiaomi.com.evil.com/phish", False),
        ("https://evil-io.mi.com.attacker.test/", False),
        ("https://notxiaomi.com/", False),
    ],
)
def test_is_allowed_xiaomi_url(url: str, allowed: bool) -> None:
    assert is_allowed_xiaomi_url(url) is allowed


def test_make_qr_data_url_decodes_to_svg() -> None:
    uri = make_qr_data_url("https://account.xiaomi.com/longPolling/login?ticket=abc")
    # segno.svg_data_uri 默认输出 percent-encoded SVG data URI。
    assert uri.startswith("data:image/svg+xml;charset=utf-8,")
    decoded = unquote(uri.split(",", 1)[1])
    assert decoded.startswith("<svg")


def test_map_sleep_items_bucketing_stages_dedup_and_malformed() -> None:
    shanghai = timezone(timedelta(hours=8))
    bed = int(datetime(2026, 12, 21, 23, 30, tzinfo=shanghai).timestamp())
    # UTC 为 2026-12-21T23:15:00Z，但在 Asia/Shanghai 醒来日期应归入 2026-12-22。
    wake = int(datetime(2026, 12, 22, 7, 15, tzinfo=shanghai).timestamp())

    raw_items = [
        {
            "sid": "s1",
            "time": wake,
            "zone_offset": 28800,
            "value": json.dumps(
                {
                    "bedtime": bed,
                    "wake_up_time": wake,
                    "duration": 225,
                    "awake_duration": 15,
                    "score": 80,
                    "items": [
                        {"start_time": bed, "end_time": bed + 60 * 60, "state": 2},
                        {"start_time": bed + 60 * 60, "end_time": bed + 150 * 60, "state": 3},
                        {"start_time": bed + 150 * 60, "end_time": bed + 180 * 60, "state": 3},
                        {"start_time": bed + 180 * 60, "end_time": bed + 195 * 60, "state": 5},
                        {"start_time": bed + 195 * 60, "end_time": bed + 240 * 60, "state": 4},
                    ],
                }
            ),
        },
        # 同 anchor 覆盖，验证按 anchor 去重。
        {
            "sid": "s1",
            "time": wake,
            "zone_offset": 28800,
            "value": json.dumps(
                {
                    "bedtime": bed,
                    "wake_up_time": wake,
                    "duration": 225,
                    "awake_duration": 15,
                    "score": 88,
                    "items": [
                        {"start_time": bed, "end_time": bed + 60 * 60, "state": 2},
                        {"start_time": bed + 60 * 60, "end_time": bed + 150 * 60, "state": 3},
                        {"start_time": bed + 150 * 60, "end_time": bed + 180 * 60, "state": 3},
                        {"start_time": bed + 180 * 60, "end_time": bed + 195 * 60, "state": 5},
                        {"start_time": bed + 195 * 60, "end_time": bed + 240 * 60, "state": 4},
                    ],
                }
            ),
        },
        # 异常记录：end <= start、坏 JSON 与非 dict。
        {"sid": "bad1", "time": wake + 1, "value": {"bedtime": wake, "wake_up_time": bed}},
        {"sid": "bad2", "time": wake + 2, "value": "{not-json"},
        "not-a-dict",  # type: ignore[list-item]
    ]

    records = map_sleep_items(raw_items, "1234567890", "Asia/Shanghai")
    assert len(records) == 1
    rec = records[0]
    assert rec.local_date == "2026-12-22"
    assert rec.duration_minutes == 465
    assert rec.time_awake_minutes == 15
    assert rec.time_asleep_minutes == 225
    assert rec.sleep_score == 88
    assert [(st.stage, st.minutes) for st in rec.stages] == [
        ("deep", 60),
        ("light", 120),
        ("rem", 45),
        ("awake", 15),
    ]


def test_map_sleep_items_state_codes_unknown_and_no_double_subtraction() -> None:
    shanghai = timezone(timedelta(hours=8))
    bed = int(datetime(2026, 12, 21, 23, 0, tzinfo=shanghai).timestamp())
    wake = int(datetime(2026, 12, 22, 6, 0, tzinfo=shanghai).timestamp())

    # 未知/非法 state 不应折叠进 light，且 duration 不应再减去 awake。
    staged = map_sleep_items(
        [
            {
                "sid": "s-staged",
                "time": wake,
                "zone_offset": 28800,
                "value": {
                    "bedtime": bed,
                    "wake_up_time": wake,
                    "duration": 390,
                    "awake_duration": 30,
                    "items": [
                        {"start_time": bed, "end_time": bed + 90 * 60, "state": 2},
                        {"start_time": bed + 90 * 60, "end_time": bed + 300 * 60, "state": 3},
                        {"start_time": bed + 300 * 60, "end_time": bed + 390 * 60, "state": 4},
                        {"start_time": bed + 390 * 60, "end_time": bed + 420 * 60, "state": 5},
                        {"start_time": bed + 420 * 60, "end_time": bed + 450 * 60, "state": 1},
                        {"start_time": bed + 450 * 60, "end_time": bed + 470 * 60, "state": 99},
                        {"start_time": bed + 470 * 60, "end_time": bed + 485 * 60, "state": "bad"},
                    ],
                },
            }
        ],
        "1234567890",
        "Asia/Shanghai",
    )
    assert len(staged) == 1
    assert staged[0].time_asleep_minutes == 390
    assert staged[0].time_awake_minutes == 30
    assert staged[0].duration_minutes == 420
    assert [(st.stage, st.minutes) for st in staged[0].stages] == [
        ("deep", 90),
        ("light", 210),
        ("rem", 90),
        ("awake", 30),
    ]

    # 无分期片段时使用 summary 键，且 asleep 直接取 duration，不重复扣减 awake。
    unstaged = map_sleep_items(
        [
            {
                "sid": "s-summary",
                "time": wake,
                "zone_offset": 28800,
                "value": {
                    "bedtime": bed,
                    "wake_up_time": wake,
                    "duration": 395,
                    "sleep_deep_duration": 80,
                    "sleep_light_duration": 230,
                    "sleep_rem_duration": 85,
                    "sleep_awake_duration": 25,
                },
            }
        ],
        "1234567890",
        "Asia/Shanghai",
    )
    assert len(unstaged) == 1
    assert unstaged[0].time_asleep_minutes == 395
    assert unstaged[0].time_awake_minutes == 25
    assert unstaged[0].duration_minutes == 420
    assert [(st.stage, st.minutes) for st in unstaged[0].stages] == [
        ("deep", 80),
        ("light", 230),
        ("rem", 85),
        ("awake", 25),
    ]


def test_map_sleep_items_zone_offset_dedup_and_negative_awake() -> None:
    # UTC 为 2026-12-21T23:00:00Z，按记录自带 zone_offset=+08:00 应归入 2026-12-22（即使默认 tz 为 UTC）。
    bed = int(datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc).timestamp())
    wake = int(datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc).timestamp())
    longer_wake = wake + 30 * 60

    records = map_sleep_items(
        [
            # 同 (sid, start_at)：先长后短，应保留较长/较晚结束的记录。
            {
                "sid": "band1",
                "time": longer_wake,
                "zone_offset": 28800,
                "value": {
                    "bedtime": bed,
                    "wake_up_time": longer_wake,
                    "duration": 490,
                    "awake_duration": -5,
                    "sleep_awake_duration": 20,
                    "score": 91,
                },
            },
            {
                "sid": "band1",
                "time": wake,
                "zone_offset": 28800,
                "value": {
                    "bedtime": bed,
                    "wake_up_time": wake,
                    "duration": 460,
                    "awake_duration": 20,
                    "score": 70,
                },
            },
            # 不同 sid、相同 time/start_at：不应相互覆盖。
            {
                "sid": "watch1",
                "time": longer_wake,
                "zone_offset": 28800,
                "value": {
                    "bedtime": bed,
                    "wake_up_time": longer_wake,
                    "duration": 500,
                    "score": 85,
                },
            },
        ],
        "1234567890",
        "UTC",
    )
    assert len(records) == 2
    by_sid = {rec.id.split(":")[2]: rec for rec in records}
    assert by_sid["band1"].local_date == "2026-12-22"
    assert by_sid["band1"].duration_minutes == 510
    assert by_sid["band1"].time_asleep_minutes == 490
    assert by_sid["band1"].time_awake_minutes == 20
    assert by_sid["band1"].sleep_score == 91
    assert by_sid["watch1"].local_date == "2026-12-22"
    assert by_sid["watch1"].sleep_score == 85

    client = XiaomiSleepClient(region="sg")
    assert client.zone_name("sg") == "UTC"
    assert client.zone_name("sg", 28800) == "UTC+08:00"
    assert client.zone_name("cn", 28800) == "Asia/Shanghai"
    assert client.zone_name("cn", 32400) == "UTC+09:00"


def test_map_sleep_items_filters_sleep_trace_and_infers_daytime_nap() -> None:
    shanghai = timezone(timedelta(hours=8))
    trace_bed = int(datetime(2026, 12, 4, 21, 2, tzinfo=shanghai).timestamp())
    trace_wake = int(datetime(2026, 12, 5, 10, 19, tzinfo=shanghai).timestamp())
    nap_bed = int(datetime(2026, 12, 12, 15, 30, tzinfo=shanghai).timestamp())
    nap_wake = int(datetime(2026, 12, 12, 16, 2, tzinfo=shanghai).timestamp())
    early_bed = int(datetime(2026, 12, 12, 1, 37, tzinfo=shanghai).timestamp())
    early_wake = int(datetime(2026, 12, 12, 2, 22, tzinfo=shanghai).timestamp())

    records = map_sleep_items(
        [
            # 非睡眠追踪记录（含 sleep_trace_duration 和 state=6）应被过滤。
            {
                "sid": "band1",
                "time": trace_wake,
                "zone_offset": 28800,
                "value": {
                    "bedtime": trace_bed,
                    "wake_up_time": trace_wake,
                    "duration": 797,
                    "sleep_trace_duration": 797,
                    "items": [{"start_time": trace_bed, "end_time": trace_wake, "state": 6}],
                },
            },
            # 仅含 state=6 的记录也应被过滤。
            {
                "sid": "band1",
                "time": trace_wake + 60,
                "zone_offset": 28800,
                "value": {
                    "bedtime": trace_bed + 60,
                    "wake_up_time": trace_wake + 60,
                    "duration": 100,
                    "items": [{"start_time": trace_bed + 60, "end_time": trace_wake + 60, "state": 6}],
                },
            },
            # 白天无分期短睡（15:30-16:02）兜底判为小睡。
            {
                "sid": "band1",
                "time": nap_wake,
                "zone_offset": 28800,
                "value": {
                    "bedtime": nap_bed,
                    "wake_up_time": nap_wake,
                    "duration": 32,
                },
            },
            # 凌晨无分期短段（01:37-02:22）不应判为小睡。
            {
                "sid": "band1",
                "time": early_wake,
                "zone_offset": 28800,
                "value": {
                    "bedtime": early_bed,
                    "wake_up_time": early_wake,
                    "duration": 45,
                },
            },
        ],
        "1234567890",
        "Asia/Shanghai",
    )
    assert len(records) == 2
    by_asleep = {rec.time_asleep_minutes: rec for rec in records}
    assert by_asleep[32].is_nap is True
    assert by_asleep[45].is_nap is False


async def test_client_start_qr_and_disallowed_lp() -> None:
    responses = [
        {
            "loginUrl": "https://account.xiaomi.com/longPolling/login?ticket=ok",
            "lp": "https://account.xiaomi.com/longPolling/poll?k=1",
            "timeout": 180,
        },
        {
            "loginUrl": "https://account.xiaomi.com/longPolling/login?ticket=bad",
            "lp": "https://xiaomi.com.evil.com/longPolling/poll?k=1",
            "timeout": 180,
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == QR_URL_PATH
        body = "&&&START&&&" + json.dumps(responses.pop(0))
        return httpx.Response(200, text=body)

    client = XiaomiSleepClient(transport=httpx.MockTransport(handler))
    try:
        started = await client.start_qr()
        assert started["lp"] == "https://account.xiaomi.com/longPolling/poll?k=1"
        assert started["expires_in"] == 180
        assert started["qr_data_url"].startswith("data:image/svg+xml;")

        with pytest.raises(MiAuthError):
            await client.start_qr()
    finally:
        await client.aclose()


async def test_client_poll_qr_waiting_and_confirmed() -> None:
    queue: list[httpx.Response] = [
        httpx.Response(503, text="busy"),
        httpx.Response(200, text='&&&START&&&{"code":70016}'),
        httpx.Response(
            200,
            text='&&&START&&&{"code":0,"userId":"1234567890","passToken":"pt-confirmed-123456"}',
        ),
    ]

    def handler(_request: httpx.Request) -> httpx.Response:
        return queue.pop(0)

    client = XiaomiSleepClient(transport=httpx.MockTransport(handler))
    lp = "https://account.xiaomi.com/longPolling/poll?k=1"
    try:
        assert await client.poll_qr(lp) == {"status": "waiting"}
        assert await client.poll_qr(lp) == {"status": "waiting"}
        assert await client.poll_qr(lp) == {
            "status": "confirmed",
            "user_id": "1234567890",
            "pass_token": "pt-confirmed-123456",
        }
        with pytest.raises(MiAuthError):
            await client.poll_qr("https://evil.example/lp")
    finally:
        await client.aclose()


async def test_client_complete_qr_persists_rotated_pass_token() -> None:
    saved: list[dict[str, str]] = []
    ssecurity = b"0123456789abcdef"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LOGIN_PATH:
            return httpx.Response(
                200,
                text="&&&START&&&"
                + json.dumps(
                    {
                        "code": 0,
                        "userId": "9876543210",
                        "passToken": "pt-rotated-token-abcdef",
                        "ssecurity": base64.b64encode(ssecurity).decode(),
                        "location": "https://sts-hlth.io.mi.com/healthapp/sts?ticket=ok",
                    }
                ),
            )
        if request.url.host == "sts-hlth.io.mi.com":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "serviceToken=svc-token-1234567890; Path=/; HttpOnly"},
                text="ok",
            )
        return httpx.Response(404)

    def save_creds(*, user_id: str, pass_token: str, region: str = "cn") -> None:
        saved.append({"user_id": user_id, "pass_token": pass_token, "region": region})

    client = XiaomiSleepClient(
        transport=httpx.MockTransport(handler),
        save_creds=save_creds,
    )
    try:
        session = await client.complete_qr("9876543210", "pt-old-token-123456", region="sg")
        assert client.is_connected() is True
        assert session.pass_token == "pt-rotated-token-abcdef"
        assert "serviceToken=svc-token-1234567890" in session.cookies
        assert saved == [
            {
                "user_id": "9876543210",
                "pass_token": "pt-rotated-token-abcdef",
                "region": "sg",
            }
        ]
    finally:
        await client.aclose()


async def test_client_fetch_sleep_rc4_refresh_coalescing_and_region_host() -> None:
    ssec_v1 = b"ssecurity-v1-000"
    ssec_v2 = b"ssecurity-v2-111"
    login_calls = 0
    data_401_count = 0
    both_hit_401 = asyncio.Event()
    use_v2 = False
    seen_hosts: list[str] = []

    shanghai = timezone(timedelta(hours=8))
    bed = int(datetime(2026, 12, 21, 23, 0, tzinfo=shanghai).timestamp())
    wake = int(datetime(2026, 12, 22, 7, 0, tzinfo=shanghai).timestamp())
    sleep_item = {
        "sid": "band1",
        "time": wake,
        "zone_offset": 28800,
        "value": json.dumps(
            {
                "bedtime": bed,
                "wake_up_time": wake,
                "duration": 460,
                "awake_duration": 20,
                "score": 90,
                "items": [
                    {"start_time": bed, "end_time": bed + 90 * 60, "state": 2},
                    {"start_time": bed + 90 * 60, "end_time": bed + 390 * 60, "state": 3},
                    {"start_time": bed + 390 * 60, "end_time": bed + 460 * 60, "state": 4},
                    {"start_time": bed + 460 * 60, "end_time": bed + 480 * 60, "state": 5},
                ],
            }
        ),
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_calls, data_401_count, use_v2
        if request.url.path == LOGIN_PATH:
            login_calls += 1
            active_ssec = ssec_v1 if login_calls == 1 else ssec_v2
            if login_calls >= 2:
                use_v2 = True
            return httpx.Response(
                200,
                text="&&&START&&&"
                + json.dumps(
                    {
                        "code": 0,
                        "userId": "1234567890",
                        "passToken": f"pt-rotated-v{login_calls}-123456",
                        "ssecurity": base64.b64encode(active_ssec).decode(),
                        "location": "https://sts-hlth.io.mi.com/healthapp/sts?ok=1",
                    }
                ),
            )
        if request.url.host == "sts-hlth.io.mi.com":
            return httpx.Response(200, headers={"Set-Cookie": "serviceToken=tok-v-1234567890"})
        if request.url.path == DATA_PATH:
            seen_hosts.append(request.url.host)
            if not use_v2:
                # 同步阻塞两个并发请求的首次 401，确定性验证 epoch 合并续期。
                data_401_count += 1
                if data_401_count >= 2:
                    both_hit_401.set()
                await asyncio.wait_for(both_hit_401.wait(), timeout=2.0)
                return httpx.Response(401, text="unauthorized")
            signed, body = _decode_signed_request(request, ssec_v2)
            assert body["key"] == "sleep"
            return _encrypted_cloud_response(
                signed,
                {"code": 0, "result": {"data_list": [sleep_item], "has_more": False}},
            )
        return httpx.Response(404)

    creds = StoredXiaomiCredentials(
        user_id="1234567890",
        pass_token="pt-initial-123456",
        region="cn",
    )
    client = XiaomiSleepClient(
        transport=httpx.MockTransport(handler),
        load_creds=lambda: creds,
        save_creds=lambda **_kwargs: None,
        region="cn",
    )
    try:
        await client.complete_qr(creds.user_id, creds.pass_token, region="cn")
        r1, r2 = await asyncio.gather(
            client.fetch_sleep("2026-12-20", "2026-12-22"),
            client.fetch_sleep("2026-12-20", "2026-12-22"),
        )
        assert login_calls == 2
        assert len(r1) == 1 and len(r2) == 1
        assert r1[0].sleep_score == 90
        assert all(host == "hlth.io.mi.com" for host in seen_hosts)
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("region", "expected_host"),
    [
        ("cn", "hlth.io.mi.com"),
        ("sg", "sg.hlth.io.mi.com"),
    ],
)
async def test_client_fetch_sleep_region_host_and_rate_limit(
    region: str, expected_host: str
) -> None:
    ssec = b"region-ssecurity"
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LOGIN_PATH:
            return httpx.Response(
                200,
                text="&&&START&&&"
                + json.dumps(
                    {
                        "code": 0,
                        "userId": "1234567890",
                        "passToken": "pt-region-123456",
                        "ssecurity": base64.b64encode(ssec).decode(),
                        "location": "https://sts-hlth.io.mi.com/healthapp/sts?ok=1",
                    }
                ),
            )
        if request.url.host == "sts-hlth.io.mi.com":
            return httpx.Response(200, headers={"Set-Cookie": "serviceToken=tok-reg-123456"})
        if request.url.path == DATA_PATH:
            seen_hosts.append(request.url.host)
            return httpx.Response(429, headers={"Retry-After": "5"})
        return httpx.Response(404)

    client = XiaomiSleepClient(
        transport=httpx.MockTransport(handler),
        save_creds=lambda **_kwargs: None,
        region=region,
    )
    try:
        await client.complete_qr("1234567890", "pt-region-123456", region=region)
        with pytest.raises(MiRateLimitError) as exc_info:
            await client.fetch_sleep("2026-12-20", "2026-12-22")
        assert exc_info.value.retry_after == 5.0
        assert seen_hosts == [expected_host]
    finally:
        await client.aclose()
