from threading import Lock

MAX_MODEL_REQUESTS, MAX_RECOVERY_REQUESTS, MAX_MODEL_STEP_ATTEMPTS = 64, 4, 3
SAFETY_MARGIN_TOKENS, CHARS_PER_TOKEN = 4096, 3.5

class ModelRequestLimitExceeded(Exception):
    pass
class RecoveryBudgetExhausted(Exception):
    pass

class RequestBudget:
    def __init__(self, limit: int = MAX_MODEL_REQUESTS, *, recovery_limit: int = MAX_RECOVERY_REQUESTS):
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit 必须为正整数")
        if type(recovery_limit) is not int or recovery_limit < 0:
            raise ValueError("recovery_limit 必须为非负整数")
        self._limit, self._used, self._recovery_limit, self._recovery_used, self._lock = limit, 0, recovery_limit, 0, Lock()
    @property
    def limit(self) -> int:
        return self._limit
    @property
    def recovery_limit(self) -> int:
        return self._recovery_limit
    @property
    def used(self) -> int:
        with self._lock:
            return self._used
    @property
    def remaining(self) -> int:
        with self._lock:
            return self._limit - self._used
    @property
    def recovery_used(self) -> int:
        with self._lock:
            return self._recovery_used
    @property
    def recovery_remaining(self) -> int:
        with self._lock:
            return self._recovery_limit - self._recovery_used
    def _ensure_available_locked(self, recovery: bool) -> None:
        if self._used >= self._limit:
            raise ModelRequestLimitExceeded(f"本次运行已达到 {self._limit} 次模型请求上限")
        if recovery and self._recovery_used >= self._recovery_limit:
            raise RecoveryBudgetExhausted(f"本次运行已达到 {self._recovery_limit} 次恢复请求额度")
    def can_reserve(self, *, recovery: bool = False) -> bool:
        with self._lock:
            return self._used < self._limit and (not recovery or self._recovery_used < self._recovery_limit)
    def ensure_available(self, *, recovery: bool = False) -> None:
        with self._lock:
            self._ensure_available_locked(recovery)
    def reserve(self, *, recovery: bool = False) -> int:
        with self._lock:
            self._ensure_available_locked(recovery)
            self._used += 1
            if recovery:
                self._recovery_used += 1
            return self._used
