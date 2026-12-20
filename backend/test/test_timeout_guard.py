import importlib
import subprocess
import sys
import time
from pathlib import Path

import pytest

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent.parent

if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_TEST_DIR) not in sys.path:
    sys.path.insert(0, str(_TEST_DIR))

_checker = importlib.import_module("scripts.check_command_timeouts")
_runner = importlib.import_module("scripts.run_with_timeout")
_conftest = importlib.import_module("conftest")

check_js_source = _checker.check_js_source
check_python_source = _checker.check_python_source
run_command_with_timeout = _runner.run_command_with_timeout
enforce_subprocess_timeout = _conftest.enforce_subprocess_timeout


def test_python_checker_flags_missing_and_invalid_timeouts() -> None:
    cases = [
        ("import subprocess\nsubprocess.run(['echo', 'hi'])\n", "py-subprocess-timeout"),
        ("import subprocess\nsubprocess.run(['echo', 'hi'], timeout=None)\n", "py-subprocess-timeout"),
        ("import subprocess\nsubprocess.run(['echo', 'hi'], timeout=600)\n", "py-subprocess-timeout"),
        ("import subprocess\nsubprocess.run(['echo', 'hi'], timeout=-1)\n", "py-subprocess-timeout"),
        ("import subprocess\nsubprocess.run(['echo', 'hi'], timeout=True)\n", "py-subprocess-timeout"),
        ("import httpx\nhttpx.get('https://example.com')\n", "py-http-timeout"),
        (
            "import subprocess\nproc = subprocess.Popen(['echo'])\nproc.communicate()\n",
            "py-subprocess-communicate-timeout",
        ),
        (
            "import asyncio\nasync def f():\n    await asyncio.create_subprocess_exec('echo')\n",
            "py-async-subprocess-timeout",
        ),
    ]
    for source, expected_rule in cases:
        violations = check_python_source(source, path="sample.py")
        assert any(v.rule_id == expected_rule for v in violations), (
            f"expected {expected_rule} for {source!r}, got {violations}"
        )


def test_python_checker_allows_valid_exempt_and_non_subprocess_waits() -> None:
    source = "\n".join(
        [
            "import asyncio",
            "import subprocess",
            "import threading",
            "subprocess.run(['echo', 'hi'], timeout=10)",
            "subprocess.run(['echo', 'hi'])  # timeout-exempt: daemon",
            "threading.Event().wait()",
            "async def f():",
            "    await asyncio.wait_for(asyncio.create_subprocess_exec('echo'), timeout=5)",
            "async def g():",
            "    async with asyncio.timeout(5):",
            "        await asyncio.create_subprocess_exec('echo')",
        ]
    )
    assert check_python_source(source, path="valid.py") == []


def test_js_checker_flags_missing_and_invalid_timeouts() -> None:
    cases = [
        'execSync("ls");\n',
        'spawnSync("a", [], { timeout: 999999 });\n',
        'child_process.execFileSync("a");\n',
    ]
    for source in cases:
        violations = check_js_source(source, path="sample.mjs")
        assert any(v.rule_id == "js-command-timeout" for v in violations), (
            f"expected js-command-timeout for {source!r}, got {violations}"
        )


def test_js_checker_allows_valid_exempt_and_regex_exec() -> None:
    source = "\n".join(
        [
            'execSync("ls", { timeout: 5000 });',
            'spawnSync("taskkill", [], { stdio: "ignore", timeout: 10_000 });',
            "// timeout-exempt: daemon",
            'execSync("dev");',
            "const m = re.exec(str);",
        ]
    )
    assert check_js_source(source, path="valid.mjs") == []


@pytest.mark.parametrize("bad_timeout", [0, 301, False, float("inf")])
def test_run_command_with_timeout_rejects_invalid_timeout(bad_timeout: float) -> None:
    with pytest.raises(ValueError):
        run_command_with_timeout([sys.executable, "-c", "pass"], timeout=bad_timeout)


def test_run_command_with_timeout_rejects_empty_cmd() -> None:
    with pytest.raises(ValueError):
        run_command_with_timeout([], timeout=1)


def test_run_command_with_timeout_kills_slow_process() -> None:
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        run_command_with_timeout(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=0.3,
        )
    elapsed = time.monotonic() - start
    assert elapsed < 3.0


def test_run_command_with_timeout_succeeds_on_fast_command() -> None:
    result = run_command_with_timeout(
        [sys.executable, "-c", "print('ok')"],
        timeout=10,
    )
    assert result.returncode == 0
    assert "ok" in result.stdout


def test_conftest_subprocess_guard() -> None:
    with pytest.raises(RuntimeError):
        enforce_subprocess_timeout(None)
    with pytest.raises(RuntimeError):
        enforce_subprocess_timeout(301)
    with pytest.raises(RuntimeError):
        enforce_subprocess_timeout(False)
    enforce_subprocess_timeout(10)

    guarded_run = getattr(subprocess, "run")
    with pytest.raises(RuntimeError):
        guarded_run([sys.executable, "-c", "pass"], timeout=None)
    with pytest.raises(RuntimeError):
        guarded_run([sys.executable, "-c", "pass"], timeout=301)

    ok_result = subprocess.run(
        [sys.executable, "-c", "print('ok')"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert ok_result.returncode == 0
    assert "ok" in ok_result.stdout
