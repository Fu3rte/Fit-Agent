# Xiaomi cloud protocol adapted from Mi Health Pro (MIT License, Copyright (c) 2026 Mi Health Pro contributors).
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import random
import struct
import threading
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from datetime import time as dtime
from typing import Any, TypeVar
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import segno

from app.application.health.models import SleepRecord, SleepStage
from app.health_config import (
    StoredXiaomiCredentials,
    load_xiaomi_credentials,
    save_xiaomi_credentials,
    validate_region,
)

logger = logging.getLogger(__name__)

NONCE_BUCKET_SECONDS = 60
RC4_DROP = 1024

ACCOUNT_HOST = "account.xiaomi.com"
LOGIN_PATH = "/pass/serviceLogin"
QR_URL_PATH = "/longPolling/loginUrl"
DATA_PATH = "/app/v1/data/get_fitness_data_by_time"
HEALTH_SID = "miothealth"
HEALTH_STS_CALLBACK = "https://sts-hlth.io.mi.com/healthapp/sts"
ALLOWED_SUFFIXES = ("xiaomi.com", "io.mi.com")
# 与浏览器扫码登录来源保持一致，避免暴露 python-httpx 指纹
XIAOMI_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SLEEP_STATES: dict[int, str] = {2: "deep", 3: "light", 4: "rem", 5: "awake"}
SLEEP_SUMMARY_KEYS: tuple[tuple[str, str], ...] = (
    ("deep", "sleep_deep_duration"),
    ("light", "sleep_light_duration"),
    ("rem", "sleep_rem_duration"),
    ("awake", "sleep_awake_duration"),
)
STAGE_ORDER = ("deep", "light", "rem", "awake")

AUTH_CODES = {401, 403, -6, -10001}
RATE_CODES = {429, -20001}
AUTH_MARKERS = (
    "authentication failed",
    "invalid credential",
    "invalid pass token",
    "invalid passtoken",
    "login required",
    "not logged in",
    "session expired",
    "unauthorized",
)
RATE_MARKERS = (
    "too many requests",
    "rate limit",
    "frequently",
    "system busy",
    "try again later",
    "service busy",
)

CHUNK_DAYS = 7
MAX_PAGES = 20
MIN_SECRET_LEN = 12
_T = TypeVar("_T")


class MiAuthError(RuntimeError):
    """小米账号认证或会话失效异常。"""


class MiCloudError(RuntimeError):
    """小米健康云接口请求失败异常。"""


class MiRateLimitError(MiCloudError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class XiaomiSession:
    user_id: str
    pass_token: str
    ssecurity: bytes
    cookies: str
    region: str
    epoch: int = 0


def gen_nonce(now_ms: int | None = None) -> bytes:
    """生成 8 字节随机数 + 4 字节大端分钟桶（共 12 字节）。"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    return os.urandom(8) + struct.pack(">I", (now_ms // 1000) // NONCE_BUCKET_SECONDS)


def signed_nonce(ssecurity: bytes, nonce: bytes) -> bytes:
    return hashlib.sha256(ssecurity + nonce).digest()


def signature(method: str, path: str, values: dict[str, str], key: bytes) -> str:
    """计算 base64(SHA1("METHOD&path&data=…[&rc4_hash__=…]&" + base64(key)))。"""
    parts = [method.upper(), path, "data=" + values["data"]]
    if "rc4_hash__" in values:
        parts.append("rc4_hash__=" + values["rc4_hash__"])
    parts.append(base64.b64encode(key).decode())
    return base64.b64encode(hashlib.sha1("&".join(parts).encode()).digest()).decode()


def rc4_crypt(key: bytes, payload: bytes) -> bytes:
    """纯 Python RC4-drop1024 实现，匹配 RFC 6229 §2 测试向量。"""
    if not key:
        raise ValueError("RC4 key must not be empty")
    state = list(range(256))
    j = 0
    key_len = len(key)
    for i in range(256):
        j = (j + state[i] + key[i % key_len]) & 0xFF
        state[i], state[j] = state[j], state[i]

    i = 0
    j = 0
    for _ in range(RC4_DROP):
        i = (i + 1) & 0xFF
        j = (j + state[i]) & 0xFF
        state[i], state[j] = state[j], state[i]

    out = bytearray(len(payload))
    for index, byte in enumerate(payload):
        i = (i + 1) & 0xFF
        j = (j + state[i]) & 0xFF
        state[i], state[j] = state[j], state[i]
        out[index] = byte ^ state[(state[i] + state[j]) & 0xFF]
    return bytes(out)


def encrypt_b64(key: bytes, text: str) -> str:
    return base64.b64encode(rc4_crypt(key, text.encode())).decode()


def decrypt_b64(key: bytes, payload: str) -> bytes:
    return rc4_crypt(key, base64.b64decode(payload))


def parse_login_body(text: str) -> dict[str, Any]:
    """剥离小米 passport 响应的 &&&START&&& 前缀并解析 JSON 对象。"""
    prefix = "&&&START&&&"
    if text.startswith(prefix):
        text = text[len(prefix) :]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("登录响应不是 JSON 对象")
    return parsed


def make_qr_data_url(login_url: str) -> str:
    return segno.make(login_url, error="m").svg_data_uri(
        scale=6, border=2, dark="#000000", light="#ffffff"
    )


def is_allowed_xiaomi_url(url: str) -> bool:
    """SSRF 白名单：仅允许无 userinfo 的 https://*.xiaomi.com 与 https://*.io.mi.com。"""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in ALLOWED_SUFFIXES)


def _payload(item: dict[str, Any]) -> dict[str, Any]:
    raw = item.get("value")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _resolve_tz(tz_name: str) -> tzinfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name == "Asia/Shanghai":
            return timezone(timedelta(hours=8), name="Asia/Shanghai")
        return timezone.utc


def _format_tz_offset(offset_seconds: int) -> str:
    if offset_seconds == 0:
        return "UTC"
    sign = "+" if offset_seconds > 0 else "-"
    total_minutes = abs(offset_seconds) // 60
    hours, minutes = divmod(total_minutes, 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _offset(item: dict[str, Any]) -> int:
    try:
        return int(item.get("zone_offset") or 0)
    except (TypeError, ValueError):
        return 0


def _dt(timestamp: Any, offset: int = 0) -> datetime | None:
    try:
        value = int(timestamp)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone(timedelta(seconds=offset)))
    except (OverflowError, OSError, ValueError):
        return None


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _num(value: Any) -> float | None:
    """将缺失、空串、0 或非有限数统一视为 None（上游用 0 表示未测量）。"""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed == 0:
        return None
    return parsed


def _int(value: Any) -> int | None:
    parsed = _num(value)
    return None if parsed is None else int(parsed)


def _sleep_stages(raw_items: Any) -> list[SleepStage]:
    if not isinstance(raw_items, list):
        return []
    totals: dict[str, int] = defaultdict(int)
    for segment in raw_items:
        if not isinstance(segment, dict):
            continue
        try:
            start = int(segment.get("start_time") or 0)
            end = int(segment.get("end_time") or 0)
        except (TypeError, ValueError):
            continue
        minutes = max(0, (end - start) // 60)
        if minutes <= 0:
            continue
        try:
            state = int(segment.get("state"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        stage = SLEEP_STATES.get(state)
        if stage is None:
            continue
        totals[stage] += minutes
    return [
        SleepStage(stage=name, minutes=totals[name])  # type: ignore[arg-type]
        for name in STAGE_ORDER
        if totals.get(name)
    ]


NAP_MAX_MINUTES = 180
NAP_WAKE_HOUR_START = 11
NAP_WAKE_HOUR_END = 17


def is_sleep_trace_payload(payload: dict[str, Any], raw_items: Any) -> bool:
    """识别非睡眠追踪记录（含 sleep_trace_duration 或分段仅含 state=6）。"""
    if _int(payload.get("sleep_trace_duration")) is not None:
        return True
    if isinstance(raw_items, list) and raw_items:
        states: set[int] = set()
        for segment in raw_items:
            if not isinstance(segment, dict):
                continue
            try:
                states.add(int(segment.get("state")))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
        if states and states <= {6}:
            return True
    return False


def infer_is_nap(
    *,
    raw_is_nap: bool,
    has_stages: bool,
    asleep_minutes: int,
    wake_dt: datetime,
    tz: tzinfo,
) -> bool:
    """优先使用上游 is_nap；否则对无分期、短于 180m 且醒来在 11:00-17:59 的片段兜底判为小睡。"""
    if raw_is_nap:
        return True
    if has_stages or asleep_minutes <= 0 or asleep_minutes >= NAP_MAX_MINUTES:
        return False
    return NAP_WAKE_HOUR_START <= wake_dt.astimezone(tz).hour <= NAP_WAKE_HOUR_END


def map_sleep_items(
    items: Iterable[dict[str, Any]], user_id: str, tz_name: str
) -> list[SleepRecord]:
    """将小米原始睡眠记录映射为按醒来日期归档的 SleepRecord 列表。"""
    default_tz = _resolve_tz(tz_name)
    rows: dict[tuple[str, str], SleepRecord] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        payload = _payload(item)
        raw_items = payload.get("items") or []
        if is_sleep_trace_payload(payload, raw_items):
            continue
        raw_offset = item.get("zone_offset")
        offset = _offset(item)
        # 优先使用记录自身的 zone_offset（非 cn 区域也能按真实时区归档日期）
        if raw_offset is not None and raw_offset != "" and offset != 0:
            item_tz: tzinfo = timezone(timedelta(seconds=offset))
        else:
            item_tz = default_tz
        start_raw = (
            payload.get("bedtime")
            or payload.get("device_bedtime")
            or payload.get("bed_timestamp")
        )
        end_raw = (
            payload.get("wake_up_time")
            or payload.get("device_wake_up_time")
            or payload.get("out_bed_timestamp")
            or item.get("time")
        )
        start = _dt(start_raw, offset)
        end = _dt(end_raw, offset)
        if start is None or end is None or end <= start:
            continue
        stages = _sleep_stages(raw_items)
        has_segments = bool(stages)
        if not has_segments:
            summary_totals = {
                name: value
                for name, key in SLEEP_SUMMARY_KEYS
                if (value := _int(payload.get(key))) is not None and value > 0
            }
            if summary_totals:
                stages = [
                    SleepStage(stage=name, minutes=summary_totals[name])  # type: ignore[arg-type]
                    for name in STAGE_ORDER
                    if summary_totals.get(name)
                ]
        by_stage = {st.stage: st.minutes for st in stages}
        in_bed = int((end - start).total_seconds() // 60)
        # 上游 duration 已排除清醒时长；有分期片段时以分期求和为准
        raw_duration = _int(payload.get("duration"))
        raw_awake = _int(payload.get("awake_duration"))
        if raw_awake is None or raw_awake <= 0:
            raw_awake = _int(payload.get("sleep_awake_duration"))
        fallback_awake = raw_awake if raw_awake is not None and raw_awake > 0 else 0
        awake = by_stage.get("awake") or fallback_awake
        if has_segments:
            asleep = by_stage.get("deep", 0) + by_stage.get("light", 0) + by_stage.get("rem", 0)
            if asleep <= 0 and raw_duration is not None and raw_duration > 0:
                asleep = raw_duration
        elif raw_duration is not None and raw_duration > 0:
            asleep = raw_duration
        else:
            asleep = max(0, in_bed - awake)
        duration = max(in_bed, asleep + awake)
        record_id = str(item.get("sid") or user_id)
        start_utc = _iso_utc(start)
        end_utc = _iso_utc(end)
        anchor = str(item.get("time") or int(end.timestamp()))
        has_sleep_stages = any(
            st.stage in ("deep", "light", "rem") and st.minutes > 0 for st in stages
        )
        is_nap = infer_is_nap(
            raw_is_nap=payload.get("is_nap") in (True, 1, "1", "true"),
            has_stages=has_sleep_stages,
            asleep_minutes=int(asleep),
            wake_dt=end,
            tz=item_tz,
        )
        record = SleepRecord(
            id=f"mi:sleep:{record_id}:{anchor}",
            local_date=end.astimezone(item_tz).date().isoformat(),
            start_at=start_utc,
            end_at=end_utc,
            duration_minutes=int(duration),
            time_asleep_minutes=int(asleep),
            time_awake_minutes=int(awake),
            sleep_score=_int(payload.get("score")) or _int(payload.get("sleep_score")),
            is_nap=is_nap,
            stages=stages,
        )
        dedup_key = (record_id, start_utc)
        existing = rows.get(dedup_key)
        if existing is None or (record.duration_minutes, record.end_at) >= (
            existing.duration_minutes,
            existing.end_at,
        ):
            rows[dedup_key] = record
    return list(rows.values())


def _is_auth_error(code: Any, message: str) -> bool:
    text = message.casefold()
    return code in AUTH_CODES or any(marker in text for marker in AUTH_MARKERS)


def _is_rate_limit(code: Any, message: str) -> bool:
    text = message.casefold()
    return code in RATE_CODES or any(marker in text for marker in RATE_MARKERS)


def _retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, min(30.0, float(raw)))
    except ValueError:
        return None


def _default_save_creds(user_id: str, pass_token: str, region: str = "cn") -> None:
    save_xiaomi_credentials(user_id=user_id, pass_token=pass_token, region=region)


async def _await_cancelable(
    coro: Awaitable[_T], cancel_event: threading.Event | None
) -> _T:
    if cancel_event is None:
        return await coro
    if cancel_event.is_set():
        if asyncio.iscoroutine(coro):
            coro.close()
        raise asyncio.CancelledError("请求已取消")
    task = asyncio.ensure_future(coro)
    try:
        while not task.done():
            if cancel_event.is_set():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                raise asyncio.CancelledError("请求已取消")
            done, _ = await asyncio.wait({task}, timeout=0.05)
            if done:
                break
        return task.result()
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        raise


class XiaomiSleepClient:
    """小米健康云睡眠数据异步客户端（含扫码登录、token 续期与签名请求）。"""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        load_creds: Callable[[], StoredXiaomiCredentials | None] = load_xiaomi_credentials,
        save_creds: Callable[..., None] = _default_save_creds,
        region: str = "cn",
    ) -> None:
        self._transport = transport
        self._load_creds = load_creds
        self._save_creds = save_creds
        self._default_region = validate_region(region)
        self._client: httpx.AsyncClient | None = None
        self._session: XiaomiSession | None = None
        self._login_lock = asyncio.Lock()
        self._epoch = 0
        self.last_error: str | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10.0, read=25.0, write=15.0, pool=10.0),
                follow_redirects=False,
                headers={"User-Agent": XIAOMI_USER_AGENT, "Accept": "*/*"},
                transport=self._transport,
            )
        return self._client

    def base_url(self, region: str | None = None) -> str:
        raw = (region if region is not None else self._default_region).strip()
        if not raw or raw.lower() == "cn":
            return "https://hlth.io.mi.com"
        validated = validate_region(raw)
        if validated in ("", "cn"):
            return "https://hlth.io.mi.com"
        return f"https://{validated}.hlth.io.mi.com"

    def zone_name(self, region: str | None = None, offset_seconds: int | None = None) -> str:
        raw = (region if region is not None else self._default_region).strip().lower()
        if offset_seconds is not None:
            if raw in ("", "cn") and offset_seconds == 28800:
                return "Asia/Shanghai"
            return _format_tz_offset(offset_seconds)
        return "Asia/Shanghai" if raw in ("", "cn") else "UTC"

    def is_connected(self) -> bool:
        return self._session is not None

    async def start_qr(self) -> dict[str, Any]:
        """向小米账号服务请求扫码登录地址与长轮询句柄。"""
        client = self._http()
        params = {
            "_qrsize": "480",
            "qs": f"?sid={HEALTH_SID}&_json=true",
            "callback": HEALTH_STS_CALLBACK,
            "_hasLogo": "false",
            "sid": HEALTH_SID,
            "serviceParam": "",
            "_locale": "zh_CN",
            "_dc": str(int(time.time() * 1000)),
        }
        try:
            response = await client.get(f"https://{ACCOUNT_HOST}{QR_URL_PATH}", params=params)
            response.raise_for_status()
            payload = parse_login_body(response.text)
        except (httpx.HTTPError, ValueError) as exc:
            raise MiAuthError(f"无法获取扫码登录地址：{exc}") from exc

        login_url = payload.get("loginUrl")
        lp = payload.get("lp")
        if not login_url or not lp:
            raise MiAuthError("小米未返回扫码登录地址")
        lp_str = str(lp)
        if not is_allowed_xiaomi_url(lp_str):
            raise MiAuthError("小米返回了非白名单的轮询地址")
        login_url_str = str(login_url)
        return {
            "login_url": login_url_str,
            "lp": lp_str,
            "qr_data_url": make_qr_data_url(login_url_str),
            "expires_in": int(payload.get("timeout") or 300),
        }

    async def poll_qr(self, lp: str) -> dict[str, Any]:
        """轮询扫码确认状态；等待中或瞬态错误统一返回 waiting。"""
        if not is_allowed_xiaomi_url(lp):
            raise MiAuthError("非法的轮询地址")
        client = self._http()
        try:
            response = await client.get(lp)
        except httpx.HTTPError as exc:
            logger.debug("QR poll transport error: %s", exc)
            return {"status": "waiting"}
        if response.status_code != 200:
            return {"status": "waiting"}
        try:
            payload = parse_login_body(response.text)
        except ValueError:
            return {"status": "waiting"}
        user_id = payload.get("userId")
        pass_token = payload.get("passToken")
        if payload.get("code") not in (0, "0") or not user_id or not pass_token:
            return {"status": "waiting"}
        return {
            "status": "confirmed",
            "user_id": str(user_id),
            "pass_token": str(pass_token),
        }

    async def complete_qr(
        self, user_id: str, pass_token: str, region: str = "cn"
    ) -> XiaomiSession:
        """用扫码得到的凭据换取会话并持久化。"""
        target_region = validate_region(region) if region and region.strip() else self._default_region
        async with self._login_lock:
            session = await self._exchange_token(user_id, pass_token, target_region)
            self._epoch += 1
            session.epoch = self._epoch
            self._session = session
            self.last_error = None
            return session

    async def _exchange_token(
        self, user_id: str, pass_token: str, region: str
    ) -> XiaomiSession:
        """serviceLogin -> ssecurity -> STS cookies，并立即持久化轮换后的 passToken。"""
        target_region = validate_region(region) if region and region.strip() else self._default_region
        client = self._http()
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                response = await client.get(
                    f"https://{ACCOUNT_HOST}{LOGIN_PATH}",
                    params={"_json": "true", "sid": HEALTH_SID},
                    headers={"Cookie": f"userId={user_id}; passToken={pass_token}"},
                )
                response.raise_for_status()
                payload = parse_login_body(response.text)
                break
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(random.uniform(0.2, 0.5))
                    continue
                raise MiAuthError(f"无法连接小米账号服务：{exc}") from exc
            except (httpx.HTTPError, ValueError) as exc:
                raise MiAuthError(f"小米账号登录失败：{exc}") from exc
        else:
            raise MiAuthError(f"无法连接小米账号服务：{last_exc}")

        code = payload.get("code")
        if code not in (0, "0", None) and not payload.get("ssecurity"):
            raise MiAuthError(str(payload.get("desc") or payload.get("description") or code))

        new_token = str(payload.get("passToken") or pass_token)
        new_user = str(payload.get("userId") or user_id)
        ssecurity_b64 = payload.get("ssecurity")
        location = payload.get("location")
        if not ssecurity_b64 or not location:
            raise MiAuthError("小米未返回有效会话（ssecurity/location 缺失）")
        location_str = str(location)
        if not is_allowed_xiaomi_url(location_str):
            raise MiAuthError("小米返回了非白名单的跳转地址")

        try:
            ssecurity = base64.b64decode(ssecurity_b64)
        except ValueError as exc:
            raise MiAuthError(f"小米返回的 ssecurity 无效：{exc}") from exc

        try:
            redirect = await client.get(location_str)
            redirect.raise_for_status()
        except httpx.HTTPError as exc:
            raise MiAuthError(f"小米 STS 授权失败：{exc}") from exc

        cookie_parts = [
            value.split(";", 1)[0].strip()
            for value in redirect.headers.get_list("set-cookie")
            if value.strip()
        ]
        self._save_creds(user_id=new_user, pass_token=new_token, region=target_region)
        logger.info("Mi session established for user %s***", new_user[:3])
        return XiaomiSession(
            user_id=new_user,
            pass_token=new_token,
            ssecurity=ssecurity,
            cookies="; ".join(cookie_parts),
            region=target_region,
        )

    async def ensure_session(self) -> XiaomiSession:
        if self._session is not None:
            return self._session
        async with self._login_lock:
            if self._session is not None:
                return self._session
            creds = self._load_creds()
            if creds is None:
                raise MiAuthError("尚未绑定小米账号")
            session = await self._exchange_token(creds.user_id, creds.pass_token, creds.region)
            self._epoch += 1
            session.epoch = self._epoch
            self._session = session
            self.last_error = None
            return session

    async def refresh(self, observed_epoch: int) -> bool:
        """在 401/会话失效后刷新；并发调用基于 epoch 合并为一次登录。"""
        async with self._login_lock:
            if self._session is not None and self._epoch != observed_epoch:
                return True
            creds = self._load_creds()
            if creds is None:
                self._session = None
                self.last_error = "尚未绑定小米账号"
                return False
            try:
                session = await self._exchange_token(creds.user_id, creds.pass_token, creds.region)
            except Exception as exc:
                self.last_error = f"登录状态续期失败：{exc}"
                logger.warning("Mi session refresh failed: %s", exc)
                self._session = None
                self._epoch += 1
                return False
            self._epoch += 1
            session.epoch = self._epoch
            self._session = session
            self.last_error = None
            return True

    async def _post_signed(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        for attempt in range(2):
            session = await _await_cancelable(self.ensure_session(), cancel_event)
            observed_epoch = self._epoch
            client = self._http()
            nonce = gen_nonce()
            signed = signed_nonce(session.ssecurity, nonce)
            plain = {"data": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}
            plain["rc4_hash__"] = signature("POST", path, plain, signed)

            encrypted = {key: encrypt_b64(signed, value) for key, value in plain.items()}
            encrypted["signature"] = signature("POST", path, encrypted, signed)
            encrypted["_nonce"] = base64.b64encode(nonce).decode()

            try:
                response = await _await_cancelable(
                    client.post(
                        self.base_url(session.region) + path,
                        headers={
                            "Cookie": session.cookies,
                            "Content-Type": "application/x-www-form-urlencoded",
                        },
                        content=urlencode(encrypted),
                    ),
                    cancel_event,
                )
            except httpx.HTTPError as exc:
                raise MiCloudError(f"小米云端请求失败：{exc}") from exc

            if response.status_code == 429:
                raise MiRateLimitError("HTTP 429", _retry_after(response.headers))
            auth_err: str | None = None
            if response.status_code in (401, 403):
                auth_err = f"HTTP {response.status_code}"
            elif response.status_code >= 500:
                raise MiCloudError(f"小米云端 HTTP {response.status_code}")
            elif response.status_code != 200:
                raise MiCloudError(
                    f"小米云端 HTTP {response.status_code}: {response.text[:120]}"
                )
            else:
                try:
                    body = json.loads(decrypt_b64(signed, response.text.strip()))
                except Exception as exc:
                    raise MiCloudError(f"无法解析小米云端响应：{exc}") from exc
                if not isinstance(body, dict):
                    raise MiCloudError("小米云端响应格式异常")
                code = body.get("code")
                if code in (0, "0"):
                    result = body.get("result")
                    return result if isinstance(result, dict) else {}
                message = str(body.get("message") or body.get("desc") or "unknown error")
                if _is_auth_error(code, message):
                    auth_err = message
                elif _is_rate_limit(code, message):
                    raise MiRateLimitError(message)
                else:
                    raise MiCloudError(message)

            # 遇到认证错误时尝试刷新会话并重试一次
            if attempt == 0:
                refreshed = await _await_cancelable(self.refresh(observed_epoch), cancel_event)
                if not refreshed:
                    raise MiAuthError(auth_err)
                continue
            raise MiAuthError(auth_err)
        raise MiCloudError("小米云端请求失败")

    async def _paginate_sleep(
        self,
        start_ts: int,
        end_ts: int,
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_key: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            body: dict[str, Any] = {
                "start_time": start_ts,
                "end_time": end_ts,
                "key": "sleep",
            }
            if next_key:
                body["next_key"] = next_key
            result = await self._post_signed(DATA_PATH, body, cancel_event=cancel_event)
            chunk = result.get("data_list")
            if isinstance(chunk, list):
                items.extend(item for item in chunk if isinstance(item, dict))
            if not result.get("has_more"):
                return items
            candidate = result.get("next_key")
            if not candidate:
                return items
            cursor = str(candidate)
            if cursor in seen:
                raise MiCloudError("小米云端分页游标重复，已中止以防死循环")
            seen.add(cursor)
            next_key = cursor
        raise MiCloudError("小米云端分页超过安全上限")

    async def fetch_sleep(
        self,
        start_date: str,
        end_date: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[SleepRecord]:
        """按 7 天分片拉取并映射睡眠记录，同时以 session.region 统一端点与时区。"""
        start_d = date.fromisoformat(start_date)
        end_d = date.fromisoformat(end_date)
        if end_d < start_d:
            return []

        session = await _await_cancelable(self.ensure_session(), cancel_event)
        records: dict[str, SleepRecord] = {}
        cursor = start_d
        while cursor <= end_d:
            chunk_end = min(cursor + timedelta(days=CHUNK_DAYS - 1), end_d)
            active = self._session or session
            tz_name = self.zone_name(active.region)
            tz = _resolve_tz(tz_name)
            start_ts = int(datetime.combine(cursor, dtime.min, tzinfo=tz).timestamp())
            end_ts = int(datetime.combine(chunk_end, dtime.max, tzinfo=tz).timestamp())
            raw_items = await self._paginate_sleep(start_ts, end_ts, cancel_event=cancel_event)
            # 若分页过程中触发了 refresh，按最新会话的 region 与 user_id 映射
            current = self._session or active
            mapped = map_sleep_items(raw_items, current.user_id, self.zone_name(current.region))
            for record in mapped:
                records[record.id] = record
            cursor = chunk_end + timedelta(days=1)

        return sorted(records.values(), key=lambda rec: (rec.local_date, rec.start_at))

    def runtime_secrets(self) -> tuple[str, ...]:
        """返回当前活跃会话中长度 >= 12 的敏感凭据片段，供日志脱敏使用。"""
        session = self._session
        if session is None:
            return ()
        values: list[str] = []
        if len(session.pass_token) >= MIN_SECRET_LEN:
            values.append(session.pass_token)
        if session.ssecurity:
            ssec_b64 = base64.b64encode(session.ssecurity).decode()
            if len(ssec_b64) >= MIN_SECRET_LEN:
                values.append(ssec_b64)
        for part in session.cookies.split(";"):
            if "=" in part:
                _, value = part.split("=", 1)
                cleaned = value.strip()
                if len(cleaned) >= MIN_SECRET_LEN:
                    values.append(cleaned)
        return tuple(dict.fromkeys(values))

    def forget(self) -> None:
        self._session = None
        self.last_error = None

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
