import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict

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

def build_tool(spec: ToolSpec, execute: T.ExecuteFunction, *, trusted_context: BaseModel | None = None) -> T.AgentTool:
    return T.AgentTool(spec.name, spec.description, spec.schema, execute, execution_mode=spec.execution_mode, prepare_arguments=spec.prepare_arguments, max_output_chars=spec.max_output_chars, trusted_context=trusted_context, format_error=spec.format_error, validate_output=spec.validate_output)

def make_tools(specs: Sequence[ToolSpec], handlers: dict[str, T.ExecuteFunction], *, trusted_context: BaseModel | None = None) -> dict[str, T.AgentTool]:
    return {s.name: build_tool(s, handlers[s.name], trusted_context=trusted_context) for s in specs}

def declarations(specs: Sequence[ToolSpec]) -> list[T.ToolDeclaration]:
    return [build_tool(s, unbound).definition() for s in specs]

def freeze_context(context: BusinessContext) -> FrozenBusinessContext:
    return FrozenBusinessContext.model_validate(context.model_dump())

def none_to_null(*fields: str) -> Callable[[JsonObject], JsonObject]:
    def prepare(args: JsonObject) -> JsonObject:
        for field in fields:
            if args.get(field) == "None":
                args[field] = None
        return args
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

def format_framework_error(code: str, wrap: Callable[[dict[str, Any], bool], T.AgentToolResult], *, default_message: str | None = None) -> T.AgentToolResult:
    if code.startswith("invalid_arguments."):
        payload: dict[str, Any] = {"code": "invalid_tool_arguments", "message": "参数校验失败。", "parameter": code.removeprefix("invalid_arguments.")}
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
