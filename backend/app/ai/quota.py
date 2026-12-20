import anthropic
import openai


class ProviderQuotaExceeded(Exception):
    pass

_SDK_ERRORS = (openai.OpenAIError, anthropic.AnthropicError)
_QUOTA_CODES = frozenset({"insufficient_quota", "insufficient_credits"})
_QUOTA_PHRASES = (
    "insufficient_quota", "insufficient quota", "insufficient credits", "insufficient credit",
    "insufficient balance", "insufficient funds", "credit balance is too low",
    "exceeded your current quota", "you have exceeded your quota", "quota exhausted",
    "quota has been exhausted", "billing hard limit", "余额不足", "余额已不足", "额度不足",
    "配额不足", "额度已耗尽", "配额已耗尽", "额度已用尽", "配额已用尽", "账户欠费",
)

def is_provider_quota_error(error: BaseException) -> bool:
    if not isinstance(error, _SDK_ERRORS):
        return False
    for value in (getattr(error, "code", None), getattr(error, "type", None)):
        if isinstance(value, str) and value.strip().lower() in _QUOTA_CODES:
            return True
    text = (getattr(error, "message", None) or str(error)).lower()
    return any(phrase in text for phrase in _QUOTA_PHRASES)

def raise_if_provider_quota_exceeded(error: BaseException) -> None:
    if is_provider_quota_error(error):
        raise ProviderQuotaExceeded("模型供应商账户额度不足或配额耗尽") from error
