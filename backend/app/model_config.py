import json
import os
from pathlib import Path
from threading import RLock

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from app.ai.stream import ADAPTERS
from app.ai.types import ContextWindowPreset, MaxTokensPreset, ReasoningEffort

DATA_ROOT = Path(__file__).resolve().parents[1] / "data"
MODELS_FILE, AUTH_FILE, JOURNAL_FILE = "models.json", "auth.json", "provider.journal"
API_VALUES = tuple(ADAPTERS)
_HTTP_URL = TypeAdapter(AnyHttpUrl)
_LOCK = RLock()

class ModelConfigError(Exception):
    pass
class ModelNotConfigured(Exception):
    pass

def validate_token_bounds(max_tokens: MaxTokensPreset | None, context_window: ContextWindowPreset | None) -> None:
    if max_tokens is not None and context_window is not None and max_tokens >= context_window:
        raise ValueError("max_tokens 必须小于 context_window")

class StoredModelSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    api: str
    base_url: str
    model: str
    provider: str
    thinking: ReasoningEffort = "high"
    max_tokens: MaxTokensPreset | None = None
    context_window: ContextWindowPreset | None = None
    @field_validator("api")
    @classmethod
    def registered(cls, v: str) -> str:
        if v not in ADAPTERS:
            raise ValueError(f"未注册的协议: {v}")
        return v
    @field_validator("base_url")
    @classmethod
    def http_url(cls, v: str) -> str:
        return validate_http_url(v)
    @field_validator("model", "provider")
    @classmethod
    def nonblank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("字段必须包含非空白内容")
        return v
    @model_validator(mode="after")
    def check_token_bounds(self):
        validate_token_bounds(self.max_tokens, self.context_window)
        return self

class StoredAuth(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    api_key: str | None
    @field_validator("api_key")
    @classmethod
    def nonblank(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("api_key 必须包含非空白内容")
        return v

class ModelConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    api: str
    base_url: str
    model: str
    provider: str
    api_key: str = Field(repr=False)
    thinking: ReasoningEffort = "high"
    max_tokens: MaxTokensPreset | None = None
    context_window: ContextWindowPreset | None = None
    @model_validator(mode="after")
    def check_token_bounds(self):
        validate_token_bounds(self.max_tokens, self.context_window)
        return self

class ProviderStatus(BaseModel):
    api: str | None = None
    base_url: str | None = None
    model: str | None = None
    provider: str | None = None
    api_key: str | None = None
    thinking: ReasoningEffort = "high"
    max_tokens: MaxTokensPreset | None = None
    context_window: ContextWindowPreset | None = None

def validate_http_url(value: str) -> str:
    _HTTP_URL.validate_python(value)
    return value
def models_path() -> Path:
    return DATA_ROOT / MODELS_FILE
def auth_path() -> Path:
    return DATA_ROOT / AUTH_FILE
def journal_path() -> Path:
    return DATA_ROOT / JOURNAL_FILE
def effective_provider(api: str, provider: str | None) -> str:
    return (provider.strip() if provider is not None else "") or api
def _dump(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, allow_nan=False)

def _read_text(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise ModelConfigError(f"读取配置文件失败: {path.name}") from error

def _load_model(path: Path, model_cls: type[BaseModel]):
    text = _read_text(path)
    if text is None:
        return None
    try:
        return model_cls.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError) as error:
        raise ModelConfigError(f"{path.name} 内容不合法") from error

def _stage(path: Path, text: str) -> Path:
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, 0o600)
    except OSError as error:
        raise ModelConfigError(f"写入配置文件失败: {path.name}") from error
    return tmp

def _replace(staged: Path, path: Path) -> None:
    try:
        os.replace(staged, path)
    except OSError as error:
        raise ModelConfigError(f"写入配置文件失败: {path.name}") from error

def _write(path: Path, text: str | None) -> None:
    if text is not None:
        _replace(_stage(path, text), path)
    elif path.exists():
        try:
            path.unlink()
        except OSError as error:
            raise ModelConfigError(f"写入配置文件失败: {path.name}") from error

def _recover() -> None:
    if (text := _read_text(journal_path())) is None:
        return
    try:
        prev = json.loads(text)
        models, auth = prev["models"], prev["auth"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise ModelConfigError("配置提交日志损坏") from error
    _write(models_path(), models)
    _write(auth_path(), auth)
    _write(journal_path(), None)

def _commit_pair(models_text: str | None, auth_text: str | None) -> None:
    prev = {"models": _read_text(models_path()), "auth": _read_text(auth_path())}
    staged = None if models_text is None else (_stage(models_path(), models_text), _stage(auth_path(), auth_text or ""))
    _write(journal_path(), _dump(prev))
    try:
        if staged is None:
            _write(models_path(), None)
            _write(auth_path(), None)
        else:
            _replace(staged[0], models_path())
            _replace(staged[1], auth_path())
    except ModelConfigError:
        _recover()
        raise
    _write(journal_path(), None)

def _status(s: StoredModelSettings, api_key: str | None) -> ProviderStatus:
    return ProviderStatus(api=s.api, base_url=s.base_url, model=s.model, provider=s.provider, api_key=api_key, thinking=s.thinking, max_tokens=s.max_tokens, context_window=s.context_window)

def _read_key() -> str | None:
    auth = _load_model(auth_path(), StoredAuth)
    return None if auth is None else auth.api_key

def load_provider_status() -> ProviderStatus:
    with _LOCK:
        _recover()
        s = _load_model(models_path(), StoredModelSettings)
        return ProviderStatus() if s is None else _status(s, _read_key())

def saved_api_key() -> str | None:
    with _LOCK:
        _recover()
        return _read_key()

def load_model_config() -> ModelConfig:
    with _LOCK:
        _recover()
        if (s := _load_model(models_path(), StoredModelSettings)) is None:
            raise ModelNotConfigured("尚未保存模型配置")
        if not (api_key := _read_key()):
            raise ModelNotConfigured("模型凭据缺失")
        return ModelConfig(api=s.api, base_url=s.base_url, model=s.model, provider=s.provider, api_key=api_key, thinking=s.thinking, max_tokens=s.max_tokens, context_window=s.context_window)

def save_provider(*, api: str, base_url: str, model: str, provider: str | None, api_key: str, thinking: ReasoningEffort = "high", max_tokens: MaxTokensPreset | None = None, context_window: ContextWindowPreset | None = None) -> ProviderStatus:
    s = StoredModelSettings(api=api, base_url=base_url, model=model, provider=effective_provider(api, provider), thinking=thinking, max_tokens=max_tokens, context_window=context_window)
    auth = StoredAuth(api_key=api_key)
    with _LOCK:
        _recover()
        _commit_pair(_dump(s.model_dump()), _dump(auth.model_dump()))
    return _status(s, auth.api_key)

def clear_provider() -> ProviderStatus:
    with _LOCK:
        _recover()
        _load_model(models_path(), StoredModelSettings)
        _read_key()
        _commit_pair(None, None)
    return ProviderStatus()
