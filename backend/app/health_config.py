import json
import math
import os
from collections.abc import Callable
from pathlib import Path
from threading import RLock
from typing import Literal, TypeVar

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    create_model,
    field_validator,
)

DATA_ROOT = Path(__file__).resolve().parents[1] / "data"
MI_HEALTH_FILE, MI_HEALTH_AUTH_FILE, MI_HEALTH_JOURNAL_FILE = "mi_health.json", "mi_health_auth.json", "mi_health.journal"
ENV_BASE_URL, ENV_API_KEY = "FIT_AGENT_MI_HEALTH_BASE_URL", "FIT_AGENT_MI_HEALTH_API_KEY"
ENV_TIMEOUT_SECONDS, ENV_CACHE_TTL_SECONDS, ENV_ENABLED = "FIT_AGENT_MI_HEALTH_TIMEOUT_SECONDS", "FIT_AGENT_MI_HEALTH_CACHE_TTL_SECONDS", "FIT_AGENT_MI_HEALTH_ENABLED"
DEFAULT_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS = 8.0, 1.0, 25.0
DEFAULT_CACHE_TTL_SECONDS, MIN_CACHE_TTL_SECONDS, MAX_CACHE_TTL_SECONDS = 60, 0, 600
_ENV_FALSE, _ENV_TRUE, _HTTP_URL, _LOCK = {"0", "false", "no"}, {"1", "true", "yes"}, TypeAdapter(AnyHttpUrl), RLock()
_T, _ModelT = TypeVar("_T"), TypeVar("_ModelT", bound=BaseModel)

class HealthConfigError(Exception):
    pass
class HealthNotConfigured(Exception):
    pass
def validate_health_base_url(value: str) -> str:
    stripped = value.strip().rstrip("/") if isinstance(value, str) else ""
    if not stripped:
        raise ValueError("base_url 必须包含非空白内容")
    _HTTP_URL.validate_python(stripped)
    return stripped
def _check_timeout(v: float) -> float:
    if not math.isfinite(v) or not (MIN_TIMEOUT_SECONDS <= v <= MAX_TIMEOUT_SECONDS):
        raise ValueError(f"timeout_seconds 必须是 {MIN_TIMEOUT_SECONDS} 到 {MAX_TIMEOUT_SECONDS} 之间的有限数字")
    return float(v)
def _check_api_key(v: str | None) -> str | None:
    if v is None:
        return None
    stripped = v.strip()
    if not stripped:
        raise ValueError("api_key 必须包含非空白内容")
    return stripped
class StoredHealthSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    base_url: str
    enabled: bool = True
    timeout_seconds: float = Field(default=DEFAULT_TIMEOUT_SECONDS, ge=MIN_TIMEOUT_SECONDS, le=MAX_TIMEOUT_SECONDS, allow_inf_nan=False)
    cache_ttl_seconds: int = Field(default=DEFAULT_CACHE_TTL_SECONDS, ge=MIN_CACHE_TTL_SECONDS, le=MAX_CACHE_TTL_SECONDS)
    _v_url = field_validator("base_url")(validate_health_base_url)
    _v_to = field_validator("timeout_seconds")(_check_timeout)
class StoredHealthAuth(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    api_key: str | None
    _v_key = field_validator("api_key")(_check_api_key)
HealthConfig = create_model(
    "HealthConfig", __config__=ConfigDict(hide_input_in_errors=True),
    base_url=(str, ...), enabled=(bool, ...), timeout_seconds=(float, ...),
    cache_ttl_seconds=(int, ...), api_key=(str | None, Field(default=None, repr=False)),
)
HealthConfigStatus = create_model(
    "HealthConfigStatus", configured=(bool, False), source=(Literal["file", "env", "none"], "none"),
    base_url=(str | None, None), enabled=(bool, False), timeout_seconds=(float, DEFAULT_TIMEOUT_SECONDS),
    cache_ttl_seconds=(int, DEFAULT_CACHE_TTL_SECONDS), has_api_key=(bool, False), api_key_preview=(str | None, None),
)
def mi_health_path() -> Path: return DATA_ROOT / MI_HEALTH_FILE
def mi_health_auth_path() -> Path: return DATA_ROOT / MI_HEALTH_AUTH_FILE
def mi_health_journal_path() -> Path: return DATA_ROOT / MI_HEALTH_JOURNAL_FILE
def mi_health_paths() -> tuple[Path, Path, Path]: return mi_health_path(), mi_health_auth_path(), mi_health_journal_path()
def _mask_api_key(k: str | None) -> str | None: return None if not k else (f"{k[:4]}...{k[-3:]}" if len(k) >= 10 else "***")
def _dump(payload) -> str: return json.dumps(payload, ensure_ascii=False, allow_nan=False)
def _io(action: str, path: Path, fn: Callable[[], _T]) -> _T:
    try:
        return fn()
    except OSError as error:
        raise HealthConfigError(f"{action}配置文件失败: {path.name}") from error
def _read_text(path: Path) -> str | None: return _io("读取", path, lambda: path.read_text(encoding="utf-8")) if path.exists() else None
def _load_stored(path: Path, model: type[_ModelT]) -> _ModelT | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        return model.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError) as error:
        raise HealthConfigError(f"{path.name} 内容不合法") from error
def _stored_settings() -> StoredHealthSettings | None: return _load_stored(mi_health_path(), StoredHealthSettings)
def _stored_api_key() -> str | None: return a.api_key if (a := _load_stored(mi_health_auth_path(), StoredHealthAuth)) else None
def _stage(path: Path, text: str) -> Path:
    tmp = path.with_name(path.name + ".tmp")
    _io("写入", path, lambda: (path.parent.mkdir(parents=True, exist_ok=True), tmp.write_text(text, encoding="utf-8"), os.chmod(tmp, 0o600)))
    return tmp
def _replace(staged: Path, path: Path) -> None: _io("写入", path, lambda: os.replace(staged, path))
def _write(path: Path, text: str | None) -> None:
    if text is not None:
        _replace(_stage(path, text), path)
    elif path.exists():
        _io("写入", path, path.unlink)
def _recover() -> None:
    jf = mi_health_journal_path()
    text = _read_text(jf)
    if text is None:
        return
    try:
        prev = json.loads(text)
        settings, auth = prev["settings"], prev["auth"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise HealthConfigError("Mi-Health-Pro 配置提交日志损坏") from error
    if (settings is not None and not isinstance(settings, str)) or (auth is not None and not isinstance(auth, str)):
        raise HealthConfigError("Mi-Health-Pro 配置提交日志损坏")
    _write(mi_health_path(), settings)
    _write(mi_health_auth_path(), auth)
    _write(jf, None)
def _parse_bool(raw: str) -> bool:
    norm = raw.lower()
    if norm in _ENV_FALSE | _ENV_TRUE:
        return norm in _ENV_TRUE
    raise ValueError(raw)
def _env_value(name: str, parse: Callable[[str], _T], default: _T, *, lo: float | None = None, hi: float | None = None) -> _T:
    raw = os.getenv(name)
    if not (raw and raw.strip()):
        return default
    try:
        val = parse(raw.strip())
    except ValueError as error:
        raise HealthConfigError(f"环境变量 {name} 不合法") from error
    if isinstance(val, (int, float)) and lo is not None and hi is not None and (not math.isfinite(val) or not (lo <= val <= hi)):
        raise HealthConfigError(f"环境变量 {name} 必须在 {lo} 到 {hi} 之间")
    return val
def _env_api_key() -> str | None: return (r.strip() or None) if (r := os.getenv(ENV_API_KEY)) is not None else None
def _load_env_config() -> tuple[StoredHealthSettings, str | None] | None:
    raw_url = os.getenv(ENV_BASE_URL)
    if not (raw_url and raw_url.strip()):
        return None
    try:
        settings = StoredHealthSettings(
            base_url=raw_url, enabled=_env_value(ENV_ENABLED, _parse_bool, True),
            timeout_seconds=_env_value(ENV_TIMEOUT_SECONDS, float, DEFAULT_TIMEOUT_SECONDS, lo=MIN_TIMEOUT_SECONDS, hi=MAX_TIMEOUT_SECONDS),
            cache_ttl_seconds=_env_value(ENV_CACHE_TTL_SECONDS, int, DEFAULT_CACHE_TTL_SECONDS, lo=MIN_CACHE_TTL_SECONDS, hi=MAX_CACHE_TTL_SECONDS),
        )
    except ValidationError as error:
        raise HealthConfigError(f"环境变量 {ENV_BASE_URL} 不合法") from error
    return settings, _env_api_key()
def _resolve_raw() -> tuple[StoredHealthSettings, str | None, Literal["file", "env"]] | None:
    _recover()
    if (s := _stored_settings()) is not None:
        return s, _stored_api_key(), "file"
    return (e[0], e[1], "env") if (e := _load_env_config()) is not None else None
def _status(s: StoredHealthSettings, k: str | None, *, source: Literal["file", "env"]) -> HealthConfigStatus:
    return HealthConfigStatus(
        configured=True, source=source, base_url=s.base_url, enabled=s.enabled,
        timeout_seconds=s.timeout_seconds, cache_ttl_seconds=s.cache_ttl_seconds,
        has_api_key=bool(k), api_key_preview=_mask_api_key(k),
    )
def _commit_journaled(sf: Path, af: Path, jf: Path, apply: Callable[[], None]) -> None:
    _write(jf, _dump({"settings": _read_text(sf), "auth": _read_text(af)}))
    try:
        apply()
    except HealthConfigError:
        _recover()
        raise
    _write(jf, None)
def load_health_config_status() -> HealthConfigStatus:
    with _LOCK:
        return HealthConfigStatus() if (r := _resolve_raw()) is None else _status(r[0], r[1], source=r[2])
def saved_health_api_key() -> str | None:
    with _LOCK:
        _recover()
        return _stored_api_key() if mi_health_auth_path().exists() else _env_api_key()
def load_health_config() -> HealthConfig:
    with _LOCK:
        if (r := _resolve_raw()) is None:
            raise HealthNotConfigured("尚未配置 Mi-Health-Pro 服务")
        s, k, _ = r
        if not s.enabled:
            raise HealthNotConfigured("Mi-Health-Pro 服务已禁用")
        return HealthConfig(base_url=s.base_url, enabled=s.enabled, timeout_seconds=s.timeout_seconds, cache_ttl_seconds=s.cache_ttl_seconds, api_key=k)
def save_health_config(
    *, base_url: str, enabled: bool = True, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS, api_key: str | None = None, keep_existing_api_key: bool = False,
) -> HealthConfigStatus:
    s = StoredHealthSettings(base_url=base_url, enabled=enabled, timeout_seconds=timeout_seconds, cache_ttl_seconds=cache_ttl_seconds)
    if api_key is not None:
        StoredHealthAuth(api_key=api_key)
    with _LOCK:
        _recover()
        auth = StoredHealthAuth(api_key=_stored_api_key() if keep_existing_api_key and api_key is None else api_key)
        sf, af, jf = mi_health_paths()
        ss, sa = _stage(sf, _dump(s.model_dump())), _stage(af, _dump(auth.model_dump()))
        _commit_journaled(sf, af, jf, lambda: (_replace(ss, sf), _replace(sa, af)))
    return _status(s, auth.api_key, source="file")
def clear_health_config() -> HealthConfigStatus:
    with _LOCK:
        _recover()
        _stored_settings()
        _stored_api_key()
        sf, af, jf = mi_health_paths()
        _commit_journaled(sf, af, jf, lambda: (_write(sf, None), _write(af, None)))
    return HealthConfigStatus()
