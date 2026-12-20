import anthropic
import openai

from app.ai.messages import AssistantMessage, Usage

ZERO_USAGE = Usage(input=0, output=0, cache_read=0, cache_write=0, total_tokens=0)
_CAPACITY_STATUS = frozenset({400, 413, 422})
_EXCLUDED_ERRORS = tuple(
    cls for sdk in (openai, anthropic) for cls in (
        sdk.RateLimitError, sdk.AuthenticationError, sdk.PermissionDeniedError,
        sdk.NotFoundError, sdk.APIConnectionError, sdk.APITimeoutError, sdk.InternalServerError,
    )
)
_OVERFLOW_CODES = frozenset({"context_length_exceeded"})
_OVERFLOW_PHRASES = (
    "exceed context limit", "exceeds the context window", "exceeds context window",
    "exceeds the maximum number of tokens", "prompt is too long", "input is too long", "reduce the length",
)
_CONTEXT_TERMS = ("context length", "context window", "context limit")
_EXCEED_TERMS = ("exceed", "too long", "too many tokens", "resulted in", "maximum number of tokens")

class ContextOverflowError(Exception):
    pass

def _structured_code(error: BaseException) -> str | None:
    if isinstance(code := getattr(error, "code", None), str):
        return code
    inner = error.body.get("error") if isinstance(getattr(error, "body", None), dict) else None
    return inner["code"] if isinstance(inner, dict) and isinstance(inner.get("code"), str) else None

def is_context_overflow_error(error: BaseException) -> bool:
    if isinstance(error, _EXCLUDED_ERRORS) or getattr(error, "status_code", None) not in _CAPACITY_STATUS:
        return False
    if _structured_code(error) in _OVERFLOW_CODES:
        return True
    text = (getattr(error, "message", None) or str(error)).lower()
    return any(p in text for p in _OVERFLOW_PHRASES) or (
        any(t in text for t in _CONTEXT_TERMS) and any(t in text for t in _EXCEED_TERMS)
    )

def build_overflow_message(output: AssistantMessage, error: BaseException) -> AssistantMessage:
    return AssistantMessage.model_validate({
        **output.model_dump(exclude_unset=True),
        "content": output.content,
        "usage": output.usage if output.usage is not None else ZERO_USAGE,
        "stop_reason": "error",
        "error_message": getattr(error, "message", None) or str(error),
        "context_overflow": True,
    })
