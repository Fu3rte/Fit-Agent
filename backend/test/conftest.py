import faulthandler
import math
import os
import subprocess
from typing import Any

import pytest

DEFAULT_TEST_TIMEOUT_SECONDS = 60
MAX_TEST_TIMEOUT_SECONDS = 300

_ORIG_SUBPROCESS_RUN: Any = None


def _resolve_test_timeout() -> float:
    raw = os.environ.get("FIT_AGENT_TEST_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return float(DEFAULT_TEST_TIMEOUT_SECONDS)
    value = float(raw)
    if not math.isfinite(value) or value <= 0 or value > MAX_TEST_TIMEOUT_SECONDS:
        raise ValueError(
            f"FIT_AGENT_TEST_TIMEOUT_SECONDS={raw} 超出允许范围 (0, {MAX_TEST_TIMEOUT_SECONDS}]"
        )
    return value


def enforce_subprocess_timeout(timeout: Any) -> None:
    if (
        timeout is None
        or isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or not (0 < timeout <= MAX_TEST_TIMEOUT_SECONDS)
    ):
        raise RuntimeError("subprocess.run 必须显式指定 timeout (0 < timeout <= 300s)")


def _guarded_subprocess_run(*args: Any, **kwargs: Any) -> Any:
    enforce_subprocess_timeout(kwargs.get("timeout"))
    return _ORIG_SUBPROCESS_RUN(*args, **kwargs)


def pytest_configure(config: pytest.Config) -> None:
    global _ORIG_SUBPROCESS_RUN
    _resolve_test_timeout()
    if _ORIG_SUBPROCESS_RUN is None:
        _ORIG_SUBPROCESS_RUN = subprocess.run
        subprocess.run = _guarded_subprocess_run


def pytest_unconfigure(config: pytest.Config) -> None:
    global _ORIG_SUBPROCESS_RUN
    if _ORIG_SUBPROCESS_RUN is not None:
        subprocess.run = _ORIG_SUBPROCESS_RUN
        _ORIG_SUBPROCESS_RUN = None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item):
    timeout = _resolve_test_timeout()
    faulthandler.dump_traceback_later(timeout, exit=True)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()
