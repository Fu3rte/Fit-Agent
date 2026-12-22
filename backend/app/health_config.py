import json
import os
from collections.abc import Iterable
from pathlib import Path
from threading import RLock
from typing import Any, TypeVar

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

DATA_ROOT = Path(__file__).resolve().parents[1] / "data"
CONFIG_FILE = "mi_band.json"
AUTH_FILE = "mi_band_auth.json"
KEY_FILE = "mi_band.key"
JOURNAL_FILE = "mi_band.journal"
SLEEP_CACHE_FILE = "mi_sleep_cache.json"

_LOCK = RLock()
_MIN_SECRET_LEN = 12
_ModelT = TypeVar("_ModelT", bound=BaseModel)


class HealthConfigError(Exception):
    pass


def validate_region(region: str) -> str:
    if not isinstance(region, str):
        raise HealthConfigError("region 必须是字符串")
    normalized = region.strip().lower()
    if not normalized:
        return "cn"
    compact = normalized.replace("-", "")
    if not compact or not (compact.isascii() and compact.isalnum()):
        raise HealthConfigError(f"不合法的 region: {region}")
    return normalized


def mask_user_id(user_id: str) -> str:
    cleaned = user_id.strip()
    if len(cleaned) > 5:
        return f"{cleaned[:3]}{'*' * (len(cleaned) - 5)}{cleaned[-2:]}"
    if len(cleaned) == 5:
        return f"{cleaned[:1]}***"
    return "***"


class WearableConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    region: str = "cn"

    @field_validator("region")
    @classmethod
    def check_region(cls, v: str) -> str:
        try:
            return validate_region(v)
        except HealthConfigError as error:
            raise ValueError(str(error)) from error


class StoredXiaomiCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    user_id: str
    pass_token: str = Field(repr=False)
    region: str = "cn"

    @field_validator("user_id", "pass_token")
    @classmethod
    def check_nonblank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("字段必须包含非空白内容")
        return v

    @field_validator("region")
    @classmethod
    def check_region(cls, v: str) -> str:
        try:
            return validate_region(v)
        except HealthConfigError as error:
            raise ValueError(str(error)) from error


class StoredSleepCache(BaseModel):
    model_config = ConfigDict(extra="forbid")
    last_synced_at: str | None = None
    records: list[dict[str, Any]] = Field(default_factory=list)


def config_path() -> Path:
    return DATA_ROOT / CONFIG_FILE


def auth_path() -> Path:
    return DATA_ROOT / AUTH_FILE


def key_path() -> Path:
    return DATA_ROOT / KEY_FILE


def journal_path() -> Path:
    return DATA_ROOT / JOURNAL_FILE


def sleep_cache_path() -> Path:
    return DATA_ROOT / SLEEP_CACHE_FILE


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, allow_nan=False)


def _read_text(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise HealthConfigError(f"读取配置文件失败: {path.name}") from error


def _read_bytes(path: Path) -> bytes | None:
    if not path.exists():
        return None
    try:
        return path.read_bytes()
    except OSError as error:
        raise HealthConfigError(f"读取配置文件失败: {path.name}") from error


def _load_model(path: Path, model_cls: type[_ModelT]) -> _ModelT | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        return model_cls.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError) as error:
        raise HealthConfigError(f"{path.name} 内容不合法") from error


def _stage_bytes(path: Path, data: bytes) -> Path:
    tmp = path.with_name(f"{path.name}.tmp")
    fd: int | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 创建 0o600 临时文件，避免凭据与密钥短暂暴露为全局可读。
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(data)
        os.chmod(tmp, 0o600)
    except OSError as error:
        if fd is not None:
            os.close(fd)
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise HealthConfigError(f"写入配置文件失败: {path.name}") from error
    return tmp


def _replace(staged: Path, path: Path) -> None:
    try:
        os.replace(staged, path)
    except OSError as error:
        if staged.exists():
            try:
                staged.unlink()
            except OSError:
                pass
        raise HealthConfigError(f"写入配置文件失败: {path.name}") from error


def _write_text(path: Path, text: str | None) -> None:
    if text is not None:
        _replace(_stage_bytes(path, text.encode("utf-8")), path)
    elif path.exists():
        try:
            path.unlink()
        except OSError as error:
            raise HealthConfigError(f"删除配置文件失败: {path.name}") from error


def _recover() -> None:
    jf = journal_path()
    text = _read_text(jf)
    if text is None:
        return
    try:
        prev = json.loads(text)
    except json.JSONDecodeError as error:
        raise HealthConfigError("手环配置提交日志损坏") from error
    if not isinstance(prev, dict) or not set(prev).issubset({"auth", "cache"}):
        raise HealthConfigError("手环配置提交日志损坏")
    for key, target in (("auth", auth_path()), ("cache", sleep_cache_path())):
        if key not in prev:
            continue
        val = prev[key]
        if val is not None and not isinstance(val, str):
            raise HealthConfigError("手环配置提交日志损坏")
        _write_text(target, val)
    _write_text(jf, None)


def _ensure_fernet_key() -> bytes:
    kp = key_path()
    existing = _read_bytes(kp)
    if existing is not None:
        return existing.strip()
    key = Fernet.generate_key()
    _replace(_stage_bytes(kp, key), kp)
    return key


def _build_fernet(key: bytes) -> Fernet:
    try:
        return Fernet(key)
    except (ValueError, TypeError) as error:
        raise HealthConfigError("mi_band.key 内容不合法") from error


def load_wearable_config() -> WearableConfig:
    with _LOCK:
        loaded = _load_model(config_path(), WearableConfig)
        return WearableConfig(enabled=False, region="cn") if loaded is None else loaded


def save_wearable_config(*, enabled: bool, region: str = "cn") -> WearableConfig:
    cfg = WearableConfig(enabled=enabled, region=validate_region(region))
    with _LOCK:
        _write_text(config_path(), _dump(cfg.model_dump()))
    return cfg


def load_xiaomi_credentials() -> StoredXiaomiCredentials | None:
    with _LOCK:
        _recover()
        ap, kp = auth_path(), key_path()
        if not ap.exists() or not kp.exists():
            return None
        auth_text = _read_text(ap)
        if auth_text is None:
            return None
        try:
            wrapper = json.loads(auth_text)
        except json.JSONDecodeError as error:
            raise HealthConfigError(f"{ap.name} 内容不合法") from error
        if not isinstance(wrapper, dict) or not isinstance(wrapper.get("encrypted"), str) or not wrapper["encrypted"]:
            raise HealthConfigError(f"{ap.name} 内容不合法")
        key_raw = _read_bytes(kp)
        if key_raw is None:
            return None
        fernet = _build_fernet(key_raw.strip())
        try:
            plaintext = fernet.decrypt(wrapper["encrypted"].encode("ascii"))
            payload = json.loads(plaintext.decode("utf-8"))
            return StoredXiaomiCredentials.model_validate(payload)
        except (InvalidToken, UnicodeEncodeError, UnicodeDecodeError, json.JSONDecodeError, ValidationError, ValueError) as error:
            raise HealthConfigError("小米凭据解密或校验失败") from error


def save_xiaomi_credentials(*, user_id: str, pass_token: str, region: str = "cn") -> None:
    creds = StoredXiaomiCredentials(
        user_id=user_id,
        pass_token=pass_token,
        region=validate_region(region),
    )
    with _LOCK:
        _recover()
        key = _ensure_fernet_key()
        token = _build_fernet(key).encrypt(_dump(creds.model_dump()).encode("utf-8")).decode("ascii")
        ap, jf = auth_path(), journal_path()
        prev = {"auth": _read_text(ap)}
        staged = _stage_bytes(ap, _dump({"encrypted": token}).encode("utf-8"))
        # journaled atomic replace，确保中断后可通过 _recover 回滚。
        _write_text(jf, _dump(prev))
        try:
            _replace(staged, ap)
        except HealthConfigError:
            _recover()
            raise
        _write_text(jf, None)


def clear_xiaomi_credentials() -> None:
    with _LOCK:
        _recover()
        ap, cp, jf = auth_path(), sleep_cache_path(), journal_path()
        prev_auth, prev_cache = _read_text(ap), _read_text(cp)
        if prev_auth is None and prev_cache is None:
            return
        prev = {"auth": prev_auth, "cache": prev_cache}
        _write_text(jf, _dump(prev))
        try:
            _write_text(ap, None)
            _write_text(cp, None)
        except HealthConfigError:
            _recover()
            raise
        _write_text(jf, None)


def load_sleep_cache() -> StoredSleepCache:
    with _LOCK:
        _recover()
        loaded = _load_model(sleep_cache_path(), StoredSleepCache)
        return StoredSleepCache() if loaded is None else loaded


def save_sleep_cache(cache: StoredSleepCache) -> None:
    payload = cache.model_dump(mode="json")
    with _LOCK:
        _recover()
        _write_text(sleep_cache_path(), _dump(payload))


def wearable_secrets(runtime_secrets: Iterable[str] = ()) -> tuple[str, ...]:
    candidates: list[str] = []
    try:
        kp = key_path()
        if kp.exists():
            raw = _read_bytes(kp)
            if raw is not None:
                candidates.append(raw.decode("utf-8", errors="ignore").strip())
    except HealthConfigError:
        pass
    try:
        creds = load_xiaomi_credentials()
        if creds is not None:
            candidates.append(creds.pass_token)
    except HealthConfigError:
        pass
    candidates.extend(runtime_secrets)
    seen: list[str] = []
    seen_set: set[str] = set()
    # 仅注册长度 >= 12 的密钥值，避免短 user_id 触发 CredentialFilter 误杀。
    for item in candidates:
        if isinstance(item, str) and len(item) >= _MIN_SECRET_LEN and item not in seen_set:
            seen_set.add(item)
            seen.append(item)
    return tuple(seen)
