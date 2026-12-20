import math
import os
from collections.abc import Mapping
from typing import Annotated

import pydantic as p

API_KEY_VARIABLE, WORKSPACE_VARIABLE = "DASHSCOPE_API_KEY", "DASHSCOPE_WORKSPACE_ID"
MODEL_VARIABLE, DIMENSIONS_VARIABLE = "FIT_AGENT_EMBEDDING_MODEL", "FIT_AGENT_EMBEDDING_DIMENSIONS"
RERANK_MODEL_VARIABLE, RERANK_ENDPOINT_VARIABLE = "RERANKER_MODEL", "RERANKER_BASE_URL"
RERANK_API_KEY_VARIABLE, RERANK_TIMEOUT_VARIABLE = "RERANKER_API_KEY", "RERANKER_TIMEOUT"
DEFAULT_RERANK_TIMEOUT, DEFAULT_EMBEDDING_MODEL = 10.0, "qwen3.7-text-embedding-flash"
DEFAULT_EMBEDDING_DIMENSIONS, SUPPORTED_EMBEDDING_DIMENSIONS = 1024, (1024,)
WORKSPACE_DOMAIN, COMPATIBLE_MODE_PATH = "cn-beijing.maas.aliyuncs.com", "/compatible-mode/v1"
_HTTP_URL = p.TypeAdapter(p.AnyHttpUrl)

class RetrievalConfigError(Exception):
    pass

class MissingRetrievalConfig(RetrievalConfigError):
    def __init__(self, variables: list[str]) -> None:
        self.variables = tuple(variables)
        super().__init__("缺少必需检索配置: " + ", ".join(self.variables))

class MissingRerankConfig(MissingRetrievalConfig):
    pass

def _check(value, ok: bool, msg: str, exc: type[Exception] = ValueError):
    if not ok:
        raise exc(msg)
    return value

def _build_config[T: p.BaseModel](cls: type[T], label: str, **kwargs: object) -> T:
    try:
        return cls(**kwargs)
    except p.ValidationError as error:
        raise RetrievalConfigError(f"{label}校验失败: {','.join(str(i['loc'][0]) for i in error.errors())}") from error

def _env_source(environ: Mapping[str, str] | None, required: tuple[str, ...], error_cls: type[MissingRetrievalConfig]) -> Mapping[str, str]:
    src: Mapping[str, str] = os.environ if environ is None else environ
    if missing := [n for n in required if not (src.get(n) or "").strip()]:
        raise error_cls(missing)
    return src

def _parse_env(src: Mapping[str, str], var: str, parse, default, msg: str):
    if not (raw := (src.get(var) or "").strip()):
        return default
    try:
        return _check(val := parse(raw), val is not None, msg)
    except ValueError as error:
        raise RetrievalConfigError(msg) from error

def workspace_base_url(workspace_id: str) -> str:
    ws = _check(workspace_id.strip(), bool(workspace_id.strip()), "工作空间 ID 不得为空白", RetrievalConfigError)
    url = f"https://{ws}.{WORKSPACE_DOMAIN}{COMPATIBLE_MODE_PATH}"
    try:
        parsed = _HTTP_URL.validate_python(url)
    except p.ValidationError as error:
        raise RetrievalConfigError("工作空间生成域名不合法") from error
    return _check(url, bool(parsed.host and parsed.host.endswith(WORKSPACE_DOMAIN)), "工作空间生成域名不符合预期", RetrievalConfigError)

def validate_timeout(value: object) -> float | None:
    return None if value is None else _check(float(value) if not isinstance(value, bool) and isinstance(value, (int, float)) else math.nan, not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value)) and float(value) > 0, "timeout 必须是有限正数")

def _check_url(value: str, rerank: bool = False) -> str:
    u = _HTTP_URL.validate_python(value)
    if rerank:
        for bad, msg in ((u.scheme != "https", "重排请求地址必须使用 https"), (u.username or u.password, "重排请求地址不得包含凭据"), (u.query or u.fragment, "重排请求地址不得包含查询参数或片段"), (not u.path or u.path == "/", "重排请求地址必须包含接口路径")):
            _check(u, not bad, msg)
    return value

_EmbNB = p.BeforeValidator(lambda v: _check(v, not isinstance(v, str) or bool(v.strip()), "检索配置字段必须包含非空白内容"))
_RrkNB = p.BeforeValidator(lambda v: _check(v, not isinstance(v, str) or bool(v.strip()), "重排配置字段必须包含非空白内容"))
_CFG = p.ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

class EmbeddingConfig(p.BaseModel):
    model_config = _CFG
    api_key: Annotated[str, _EmbNB] = p.Field(repr=False)
    base_url: Annotated[str, _EmbNB, p.AfterValidator(_check_url)]
    model: Annotated[str, _EmbNB]
    dimensions: Annotated[int, _EmbNB, p.AfterValidator(lambda v: _check(v, v in SUPPORTED_EMBEDDING_DIMENSIONS, "不支持的 Embedding 维度"))]
    timeout: Annotated[float | None, p.BeforeValidator(validate_timeout)] = None

class RerankConfig(p.BaseModel):
    model_config = _CFG
    api_key: Annotated[str, _RrkNB] = p.Field(repr=False)
    endpoint: Annotated[str, _RrkNB, p.AfterValidator(lambda v: _check_url(v, True))]
    model: Annotated[str, _RrkNB]
    timeout: Annotated[float, p.BeforeValidator(lambda v: _check(t := validate_timeout(v), t is not None, "重排超时必须为有限正数"))]

def load_embedding_config(environ: Mapping[str, str] | None = None) -> EmbeddingConfig:
    src = _env_source(environ, (API_KEY_VARIABLE, WORKSPACE_VARIABLE), MissingRetrievalConfig)
    dims = _parse_env(src, DIMENSIONS_VARIABLE, int, DEFAULT_EMBEDDING_DIMENSIONS, f"{DIMENSIONS_VARIABLE} 必须为整数")
    return _build_config(EmbeddingConfig, "检索配置", api_key=src[API_KEY_VARIABLE], base_url=workspace_base_url(src[WORKSPACE_VARIABLE].strip()), model=(src.get(MODEL_VARIABLE) or "").strip() or DEFAULT_EMBEDDING_MODEL, dimensions=dims)

def load_rerank_config(environ: Mapping[str, str] | None = None) -> RerankConfig:
    src = _env_source(environ, (RERANK_MODEL_VARIABLE, RERANK_ENDPOINT_VARIABLE, RERANK_API_KEY_VARIABLE), MissingRerankConfig)
    timeout = _parse_env(src, RERANK_TIMEOUT_VARIABLE, lambda r: validate_timeout(float(r)), DEFAULT_RERANK_TIMEOUT, f"{RERANK_TIMEOUT_VARIABLE} 必须为有限正数")
    return _build_config(RerankConfig, "重排配置", api_key=src[RERANK_API_KEY_VARIABLE], endpoint=src[RERANK_ENDPOINT_VARIABLE].strip(), model=src[RERANK_MODEL_VARIABLE].strip(), timeout=timeout)
