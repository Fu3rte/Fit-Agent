import json
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, ValidationError

from app.agent import tool as T
from app.ai.messages import JsonObject, TextContent
from app.domain.business.errors import BusinessError
from app.domain.business.models import BusinessContext, BusinessModel

T_VAR = TypeVar("T_VAR")
MainLoopCall = Callable[[Awaitable[T_VAR]], T_VAR]
FRAMEWORK_ERRORS = {
    "tool_not_authorized": "工具未授权或已被移除。", "argument_preparation_failed": "参数预处理失败。",
    "permission_check_failed": "权限检查失败。", "tool_blocked": "工具执行被拒绝。",
    "tool_execution_failed": "工具执行失败。", "tool_postprocess_failed": "工具后处理失败；请核对原操作。",
}

class FrozenBusinessContext(BusinessContext):
    model_config = ConfigDict(frozen=True)

@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    schema: type[BaseModel]
    execution_mode: T.ExecutionMode = "parallel"
    prepare_arguments: Callable[[JsonObject], JsonObject] | None = None
    max_output_chars: int | None = None
    format_error: Callable[[str], T.AgentToolResult] | None = None
    validate_output: Callable[[T.AgentToolResult], None] | None = None

_MAX_VALIDATION_ERROR_CHARS = 3_500


@dataclass(frozen=True, slots=True)
class _ValidationContext:
    tool_name: str
    schema: type[BaseModel]
    arguments: Any
    error: ValidationError


# Task-local handoff so tool.py's format_error(code) hook sees the real ValidationError.
_PENDING_VALIDATION: ContextVar[_ValidationContext | None] = ContextVar("pending_tool_validation", default=None)
_ACTIVE_VALIDATION: ContextVar[_ValidationContext | None] = ContextVar("active_tool_validation", default=None)


def _capturing_schema(tool_name: str, schema: type[BaseModel]) -> type[BaseModel]:
    @classmethod
    def model_validate(cls, obj: Any, **kwargs: Any) -> Any:
        _PENDING_VALIDATION.set(None)
        try:
            return schema.model_validate(obj, **kwargs)
        except ValidationError as error:
            _PENDING_VALIDATION.set(_ValidationContext(tool_name, schema, obj, error))
            raise

    return type(schema.__name__, (schema,), {"__module__": schema.__module__, "model_validate": model_validate})


def _wrap_format_error(tool_name: str, formatter: Callable[[str], T.AgentToolResult]) -> Callable[[str], T.AgentToolResult]:
    def format_error(code: str) -> T.AgentToolResult:
        pending = _PENDING_VALIDATION.get()
        _PENDING_VALIDATION.set(None)
        if code.startswith("invalid_arguments.") and pending is not None and pending.tool_name == tool_name:
            token = _ACTIVE_VALIDATION.set(pending)
            try:
                return formatter(code)
            finally:
                _ACTIVE_VALIDATION.reset(token)
        return formatter(code)

    return format_error


def build_tool(spec: ToolSpec, execute: T.ExecuteFunction, *, trusted_context: BaseModel | None = None) -> T.AgentTool:
    if spec.format_error is not None and execute is not unbound:
        schema = _capturing_schema(spec.name, spec.schema)
        format_error: Callable[[str], T.AgentToolResult] | None = _wrap_format_error(spec.name, spec.format_error)
    else:
        schema, format_error = spec.schema, spec.format_error
    return T.AgentTool(spec.name, spec.description, schema, execute, execution_mode=spec.execution_mode, prepare_arguments=spec.prepare_arguments, max_output_chars=spec.max_output_chars, trusted_context=trusted_context, format_error=format_error, validate_output=spec.validate_output)

def make_tools(specs: Sequence[ToolSpec], handlers: dict[str, T.ExecuteFunction], *, trusted_context: BaseModel | None = None) -> dict[str, T.AgentTool]:
    return {s.name: build_tool(s, handlers[s.name], trusted_context=trusted_context) for s in specs}

def declarations(specs: Sequence[ToolSpec]) -> list[T.ToolDeclaration]:
    return [build_tool(s, unbound).definition() for s in specs]

def freeze_context(context: BusinessContext) -> FrozenBusinessContext:
    return FrozenBusinessContext.model_validate(context.model_dump())

_NULL_LITERALS = frozenset({"none", "null", ""})

# Only coercing declared nullable non-free-text fields; returns a new dict and never mutates the input.
def normalize_null_literals(*fields: str) -> Callable[[JsonObject], JsonObject]:
    def prepare(args: JsonObject) -> JsonObject:
        normalized = dict(args)
        for field in fields:
            if field not in normalized:
                continue
            value = normalized[field]
            if isinstance(value, str) and value.strip().lower() in _NULL_LITERALS:
                normalized[field] = None
        return normalized
    return prepare

def json_text(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, allow_nan=False)

def reject_json_constant(value: str) -> None:
    raise ValueError("工具响应包含非法 JSON 常量")

def validate_json_object_output(result: T.AgentToolResult, *, budget: int, label: str) -> None:
    text = "".join(block.text for block in result.content)
    if len(text) > budget:
        raise ValueError(f"{label}响应超出完整 JSON 预算")
    if not isinstance(json.loads(text, parse_constant=reject_json_constant), dict):
        raise ValueError(f"{label}响应必须为 JSON 对象")

def _validation_error_payload(
    parameter: str,
    *,
    tool_name: str | None = None,
    error: ValidationError | None = None,
    arguments: Any = None,
    parameters: JsonObject | None = None,
    max_chars: int = _MAX_VALIDATION_ERROR_CHARS,
) -> dict[str, Any]:
    if error is None:
        return {
            "code": "invalid_tool_arguments",
            "message": f"参数校验失败：\n  - {parameter}: 参数无效或不符合约束。",
            "parameter": parameter,
        }
    items = error.errors(include_input=False, include_context=False)
    errors = [
        {"loc": ".".join(str(p) for p in item["loc"]) or "root", "msg": item["msg"], "type": item["type"]}
        for item in items
    ]
    details = "\n".join(f"  - {entry['loc']}: {entry['msg']}" for entry in errors) or f"  - {parameter}: 参数无效或不符合约束。"
    props = (parameters or {}).get("properties", {})
    constraints = {
        (root := str(item["loc"][0]) if item["loc"] else "root"): props[root] if root in props else (parameters or {})
        for item in items
    } if parameters is not None else {}
    label = f'工具 "{tool_name}" ' if tool_name else ""
    header = f"{label}参数校验失败：\n{details}"
    constraints_block = f"\n允许的参数约束：\n{json.dumps(constraints, ensure_ascii=False, indent=2)}" if constraints else ""
    received_block = ""
    if arguments is not None:
        try:
            received_block = f"\n收到的参数：\n{json.dumps(arguments, ensure_ascii=False, indent=2, allow_nan=False)}"
        except (TypeError, ValueError):
            received_block = ""

    # Degrade gracefully from full parity with tool.py so tool output budgets (e.g. 4000 chars) are never exceeded.
    extra = {"constraints": constraints} if constraints else {}
    candidates: list[dict[str, Any]] = []
    if received_block:
        candidates.append({"code": "invalid_tool_arguments", "message": header + constraints_block + received_block, "parameter": parameter, "errors": errors, **extra})
    candidates.append({"code": "invalid_tool_arguments", "message": header + constraints_block, "parameter": parameter, "errors": errors, **extra})
    if constraints:
        candidates.append({"code": "invalid_tool_arguments", "message": header, "parameter": parameter, "errors": errors, **extra})
    candidates.append({"code": "invalid_tool_arguments", "message": header, "parameter": parameter, "errors": errors})
    for candidate in candidates:
        if len(json_text(candidate)) <= max_chars:
            return candidate

    kept: list[dict[str, str]] = []
    for entry in errors:
        kept.append(entry)
        trimmed_details = "\n".join(f"  - {e['loc']}: {e['msg']}" for e in kept)
        payload: dict[str, Any] = {
            "code": "invalid_tool_arguments",
            "message": f"{label}参数校验失败：\n{trimmed_details}\n  - ...(已省略 {len(errors) - len(kept)} 项错误)",
            "parameter": parameter,
            "errors": kept,
        }
        if len(json_text(payload)) > max_chars:
            kept.pop()
            break
    if not kept and errors:
        first = errors[0]
        msg = first["msg"][:max(64, max_chars - 200)]
        return {
            "code": "invalid_tool_arguments",
            "message": f"{label}参数校验失败：\n  - {first['loc']}: {msg}",
            "parameter": parameter,
            "errors": [{"loc": first["loc"], "msg": msg, "type": first["type"]}],
        }
    trimmed_details = "\n".join(f"  - {e['loc']}: {e['msg']}" for e in kept)
    return {
        "code": "invalid_tool_arguments",
        "message": f"{label}参数校验失败：\n{trimmed_details}\n  - ...(已省略 {len(errors) - len(kept)} 项错误)",
        "parameter": parameter,
        "errors": kept,
    }


def format_framework_error(
    code: str,
    wrap: Callable[[dict[str, Any], bool], T.AgentToolResult],
    *,
    default_message: str | None = None,
    tool_name: str | None = None,
    error: ValidationError | None = None,
    arguments: Any = None,
    parameters: JsonObject | None = None,
    max_chars: int = _MAX_VALIDATION_ERROR_CHARS,
) -> T.AgentToolResult:
    if code.startswith("invalid_arguments."):
        active = _ACTIVE_VALIDATION.get() if error is None else None
        if active is not None:
            payload = _validation_error_payload(
                code.removeprefix("invalid_arguments."),
                tool_name=tool_name or active.tool_name,
                error=active.error,
                arguments=arguments if arguments is not None else active.arguments,
                parameters=parameters if parameters is not None else T._inline_refs(active.schema.model_json_schema()),
                max_chars=max_chars,
            )
        else:
            payload = _validation_error_payload(
                code.removeprefix("invalid_arguments."),
                tool_name=tool_name,
                error=error,
                arguments=arguments,
                parameters=parameters,
                max_chars=max_chars,
            )
    else:
        payload = {"code": code, "message": FRAMEWORK_ERRORS[code] if default_message is None else FRAMEWORK_ERRORS.get(code, default_message)}
    return wrap(payload, True)

def envelope(payload: object, is_error: bool = False) -> T.AgentToolResult:
    return T.AgentToolResult([TextContent(type="text", text=json_text(payload))], is_error=is_error)

def business_result(operation: Awaitable[BusinessModel], call: MainLoopCall, on_success: Callable[[BusinessModel], None] | None = None) -> T.AgentToolResult:
    try:
        response = call(operation)
    except BusinessError as error:
        return envelope(error.detail(), True)
    if on_success is not None:
        on_success(response)
    return envelope(response.model_dump())

def unbound(tool_call_id, params, signal, on_update) -> T.AgentToolResult:
    raise RuntimeError("业务工具声明实例不可执行")
