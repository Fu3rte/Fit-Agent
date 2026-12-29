import json
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.ai.types import ModelSpec
from app.model_config import ModelConfig

DATA_ROOT = Path(__file__).resolve().parent / "data"
MODELS_FILE, ENDPOINTS_FILE = "models.json", "endpoints.json"
DEFAULT_CONTEXT_WINDOW, DEFAULT_MAX_TOKENS = 128000, 65536

class CapabilityCatalogError(Exception):
    pass

class ModelCapability(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    context_window: Annotated[int, Field(gt=0)] = DEFAULT_CONTEXT_WINDOW
    max_tokens: Annotated[int, Field(gt=0)] = DEFAULT_MAX_TOKENS

class CapabilityCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    models: dict[str, dict[str, ModelCapability]]
    endpoints: dict[str, dict[str, str]]

_models_adapter = TypeAdapter(dict[str, dict[str, ModelCapability]])
_endpoints_adapter = TypeAdapter(dict[str, dict[str, str]])

def _read(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise CapabilityCatalogError(f"读取能力目录失败: {path.name}") from error
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise CapabilityCatalogError(f"能力目录不是合法 JSON: {path.name}") from error

def normalize_base_url(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, p.fragment))

def load_capability_catalog() -> CapabilityCatalog:
    try:
        models = _models_adapter.validate_python(_read(DATA_ROOT / MODELS_FILE), strict=True)
        endpoints = _endpoints_adapter.validate_python(_read(DATA_ROOT / ENDPOINTS_FILE), strict=True)
    except ValidationError as error:
        raise CapabilityCatalogError("能力目录内容不合法") from error
    for api, mapping in endpoints.items():
        for url, provider in mapping.items():
            if not url or not provider:
                raise CapabilityCatalogError(f"端点映射存在空值: {api}")
            if provider not in models:
                raise CapabilityCatalogError(f"端点 {url} 指向未知 provider: {provider}")
    return CapabilityCatalog(models=models, endpoints=endpoints)

def resolve_capabilities(catalog: CapabilityCatalog, api: str, base_url: str, model_id: str) -> ModelCapability:
    provider = catalog.endpoints.get(api, {}).get(normalize_base_url(base_url))
    return (catalog.models.get(provider, {}).get(model_id) if provider is not None else None) or ModelCapability()

def resolve_model_spec(config: ModelConfig) -> ModelSpec:
    cap = resolve_capabilities(load_capability_catalog(), config.api, config.base_url, config.model)
    return ModelSpec(
        api=config.api, provider=config.provider, id=config.model, base_url=config.base_url,
        context_window=config.context_window if config.context_window is not None else cap.context_window,
        max_tokens=config.max_tokens if config.max_tokens is not None else cap.max_tokens,
        thinking=config.thinking,
    )
