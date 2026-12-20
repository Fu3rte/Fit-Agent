import argparse
import contextlib
import math
import os
import signal
import subprocess
import sys

MAX_TIMEOUT_SECONDS = 300


def _validate_timeout(timeout: float) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout 必须为数值（0 < timeout <= 300）")
    value = float(timeout)
    if not math.isfinite(value) or value <= 0 or value > MAX_TIMEOUT_SECONDS:
        raise ValueError(f"timeout={timeout} 超出允许范围 (0, {MAX_TIMEOUT_SECONDS}]")
    return value


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        with contextlib.suppress(OSError):
            proc.kill()
        return

    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)


def run_command_with_timeout(
    cmd: list[str],
    *,
    timeout: float,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    validated_timeout = _validate_timeout(timeout)
    if not cmd:
        raise ValueError("命令不能为空")

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        start_new_session=(os.name != "nt"),
    )
    try:
        stdout, stderr = proc.communicate(timeout=validated_timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(proc)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.communicate(timeout=5)
        raise TimeoutError(
            f"命令执行超时（>{validated_timeout}s）：{' '.join(cmd)}"
        ) from exc

    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description="带超时与进程树清理的命令执行器")
    parser.add_argument(
        "--timeout",
        type=float,
        required=True,
        help=f"超时秒数（0 < timeout <= {MAX_TIMEOUT_SECONDS}）",
    )
    parser.add_argument("--cwd", type=str, default=None, help="工作目录")

    if "--" in raw_argv:
        sep = raw_argv.index("--")
        opts_argv = raw_argv[:sep]
        cmd = raw_argv[sep + 1 :]
    else:
        opts_argv = raw_argv
        cmd = []

    args = parser.parse_args(opts_argv)
    if not cmd:
        parser.error("必须通过 `-- <cmd...>` 指定待执行命令")

    try:
        result = run_command_with_timeout(cmd, timeout=args.timeout, cwd=args.cwd)
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    except TimeoutError as exc:
        sys.stderr.write(f"{exc}\n")
        return 124

    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.stderr:
        sys.stderr.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
