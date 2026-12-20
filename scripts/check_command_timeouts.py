import argparse
import ast
import math
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

MAX_TIMEOUT_SECONDS = 300
MAX_TIMEOUT_MS = 300_000
EXEMPT_MARKER = "timeout-exempt: daemon"
REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_TARGETS = [
    "scripts",
    "backend/app/application/health",
    "backend/app/health_config.py",
    "backend/app/agent/tools/health.py",
    "backend/app/interfaces/http_api/routes/health.py",
    "backend/test/test_health_config.py",
    "backend/test/test_health_cache_client.py",
    "backend/test/test_health_routes_and_tools.py",
    "backend/test/test_timeout_guard.py",
    "backend/test/bench_health_perf.py",
    "backend/test/conftest.py",
]

PYTHON_SUFFIXES = {".py"}
JS_SUFFIXES = {".js", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
IGNORED_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".pytest_cache",
    ".ruff_cache",
    "archive",
}

SUBPROCESS_CALLS = {
    "subprocess.run",
    "subprocess.call",
    "subprocess.check_call",
    "subprocess.check_output",
}
SUBPROCESS_VAR_NAMES = {"proc", "process", "child", "popen"}
HTTP_CALLS = {
    "httpx.get",
    "httpx.post",
    "httpx.put",
    "httpx.delete",
    "httpx.patch",
    "httpx.request",
    "httpx.Client",
    "httpx.AsyncClient",
    "urllib.request.urlopen",
    "urlopen",
    "requests.get",
    "requests.post",
    "requests.put",
    "requests.delete",
    "requests.patch",
    "requests.request",
}
ASYNC_SUBPROCESS_CALLS = {
    "asyncio.create_subprocess_exec",
    "asyncio.create_subprocess_shell",
    "create_subprocess_exec",
    "create_subprocess_shell",
}
JS_CALL_RE = re.compile(
    r"(?<![.\w$])(?:(?:child_process|cp)\.)?(execSync|execFileSync|spawnSync|exec|execFile)\s*\("
)
JS_TIMEOUT_PROP_RE = re.compile(r"\btimeout\s*:\s*([^,}\)\n]+)")
JS_NUMBER_RE = re.compile(r"^-?\d[\d_]*(?:\.[\d_]+)?$")


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule_id: str
    message: str

    def format(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule_id}] {self.message}"


def _is_exempt(lines: list[str], lineno: int) -> bool:
    if 1 <= lineno <= len(lines) and EXEMPT_MARKER in lines[lineno - 1]:
        return True
    if 2 <= lineno <= len(lines) and EXEMPT_MARKER in lines[lineno - 2]:
        return True
    return False


def _dotted_name(node: ast.expr) -> str | None:
    parts: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        return ".".join(reversed(parts))
    return None


def _get_keyword(call: ast.Call, name: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _extract_numeric_constant(node: ast.expr) -> tuple[bool, float]:
    if isinstance(node, ast.Constant) and not isinstance(node.value, bool):
        if isinstance(node.value, (int, float)):
            return True, float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        ok, inner = _extract_numeric_constant(node.operand)
        if ok:
            return True, -inner if isinstance(node.op, ast.USub) else inner
    return False, 0.0


def _validate_timeout_node(node: ast.expr | None, *, max_value: float) -> str | None:
    if node is None:
        return "缺少显式 timeout 参数"
    if isinstance(node, ast.Constant):
        if node.value is None:
            return "禁止将 timeout 设为 None"
        if isinstance(node.value, bool):
            return "timeout 不能为布尔值"
    is_num, value = _extract_numeric_constant(node)
    if is_num:
        if not math.isfinite(value) or value <= 0 or value > max_value:
            return f"timeout={value:g} 超出允许范围 (0, {max_value:g}]"
        return None
    # 动态变量或表达式在运行期由上层约束校验
    return None


def _collect_popen_vars(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if _dotted_name(node.value.func) == "subprocess.Popen":
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and isinstance(node.value, ast.Call)
            and _dotted_name(node.value.func) == "subprocess.Popen"
            and isinstance(node.target, ast.Name)
        ):
            names.add(node.target.id)
    return names


def _function_has_async_timeout(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Call):
            name = _dotted_name(sub.func)
            if name in {"wait_for", "asyncio.wait_for"}:
                return True
            if isinstance(sub.func, ast.Attribute) and sub.func.attr == "wait_for":
                return True
        if isinstance(sub, (ast.With, ast.AsyncWith)):
            for item in sub.items:
                ctx = item.context_expr
                if isinstance(ctx, ast.Call):
                    ctx_name = _dotted_name(ctx.func)
                    if ctx_name in {"asyncio.timeout", "timeout"} or (
                        ctx_name is not None and ctx_name.endswith(".timeout")
                    ):
                        return True
    return False


def check_python_source(source: str, path: str = "<string>") -> list[Violation]:
    tree = ast.parse(source, filename=path)
    lines = source.splitlines()
    popen_vars = _collect_popen_vars(tree)
    violations: list[Violation] = []

    def visit(node: ast.AST, enclosing_fn: ast.FunctionDef | ast.AsyncFunctionDef | None) -> None:
        next_fn = enclosing_fn
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            next_fn = node

        if isinstance(node, ast.Call) and not _is_exempt(lines, node.lineno):
            dotted = _dotted_name(node.func)
            if dotted in SUBPROCESS_CALLS:
                err = _validate_timeout_node(
                    _get_keyword(node, "timeout"), max_value=MAX_TIMEOUT_SECONDS
                )
                if err is not None:
                    violations.append(
                        Violation(path, node.lineno, "py-subprocess-timeout", f"{dotted}: {err}")
                    )
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "communicate":
                err = _validate_timeout_node(
                    _get_keyword(node, "timeout"), max_value=MAX_TIMEOUT_SECONDS
                )
                if err is not None:
                    violations.append(
                        Violation(
                            path,
                            node.lineno,
                            "py-subprocess-communicate-timeout",
                            f"communicate(): {err}",
                        )
                    )
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "wait":
                receiver = node.func.value
                is_subprocess_wait = False
                if isinstance(receiver, ast.Call) and _dotted_name(receiver.func) == "subprocess.Popen":
                    is_subprocess_wait = True
                elif isinstance(receiver, ast.Name) and (
                    receiver.id in popen_vars or receiver.id.lower() in SUBPROCESS_VAR_NAMES
                ):
                    is_subprocess_wait = True
                if is_subprocess_wait:
                    err = _validate_timeout_node(
                        _get_keyword(node, "timeout"), max_value=MAX_TIMEOUT_SECONDS
                    )
                    if err is not None:
                        violations.append(
                            Violation(
                                path,
                                node.lineno,
                                "py-subprocess-wait-timeout",
                                f"wait(): {err}",
                            )
                        )
            elif dotted in HTTP_CALLS:
                err = _validate_timeout_node(
                    _get_keyword(node, "timeout"), max_value=MAX_TIMEOUT_SECONDS
                )
                if err is not None:
                    violations.append(
                        Violation(path, node.lineno, "py-http-timeout", f"{dotted}: {err}")
                    )
            elif dotted in ASYNC_SUBPROCESS_CALLS:
                if enclosing_fn is None or not _function_has_async_timeout(enclosing_fn):
                    violations.append(
                        Violation(
                            path,
                            node.lineno,
                            "py-async-subprocess-timeout",
                            f"{dotted} 所在函数必须使用 wait_for 或 asyncio.timeout 包裹",
                        )
                    )

        for child in ast.iter_child_nodes(node):
            visit(child, next_fn)

    visit(tree, None)
    return violations


def _mask_js_non_code(source: str) -> str:
    # 将注释与字符串字面量替换为等长空格，保留换行符以维持行号映射
    chars = list(source)
    n = len(chars)
    i = 0
    while i < n:
        ch = chars[i]
        nxt = chars[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            chars[i] = " "
            chars[i + 1] = " "
            i += 2
            while i < n and chars[i] != "\n":
                chars[i] = " "
                i += 1
            continue
        if ch == "/" and nxt == "*":
            chars[i] = " "
            chars[i + 1] = " "
            i += 2
            while i < n:
                if chars[i] == "*" and i + 1 < n and chars[i + 1] == "/":
                    chars[i] = " "
                    chars[i + 1] = " "
                    i += 2
                    break
                if chars[i] != "\n":
                    chars[i] = " "
                i += 1
            continue
        if ch in {"'", '"', "`"}:
            quote = ch
            chars[i] = " "
            i += 1
            while i < n:
                if chars[i] == "\\":
                    if chars[i] != "\n":
                        chars[i] = " "
                    if i + 1 < n and chars[i + 1] != "\n":
                        chars[i + 1] = " "
                    i += 2
                    continue
                if chars[i] == quote:
                    chars[i] = " "
                    i += 1
                    break
                if chars[i] != "\n":
                    chars[i] = " "
                i += 1
            continue
        i += 1
    return "".join(chars)


def _extract_balanced_args(masked_source: str, open_paren_idx: int) -> str:
    depth = 1
    idx = open_paren_idx + 1
    length = len(masked_source)
    while idx < length and depth > 0:
        ch = masked_source[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return masked_source[open_paren_idx + 1 : idx]
        idx += 1
    return masked_source[open_paren_idx + 1 :]


def check_js_source(source: str, path: str = "<string>") -> list[Violation]:
    lines = source.splitlines()
    masked = _mask_js_non_code(source)
    violations: list[Violation] = []

    for match in JS_CALL_RE.finditer(masked):
        lineno = masked.count("\n", 0, match.start()) + 1
        if _is_exempt(lines, lineno):
            continue
        func_name = match.group(1)
        open_idx = match.end() - 1
        args_text = _extract_balanced_args(masked, open_idx)
        timeout_match = JS_TIMEOUT_PROP_RE.search(args_text)
        if timeout_match is None:
            violations.append(
                Violation(
                    path,
                    lineno,
                    "js-command-timeout",
                    f"{func_name} 调用缺少显式 timeout 配置",
                )
            )
            continue
        raw_value = timeout_match.group(1).strip().rstrip(";")
        if raw_value in {"null", "undefined", "Infinity", "-Infinity", "NaN", "true", "false"}:
            violations.append(
                Violation(
                    path,
                    lineno,
                    "js-command-timeout",
                    f"{func_name} 的 timeout={raw_value} 无效",
                )
            )
            continue
        if JS_NUMBER_RE.match(raw_value):
            numeric = float(raw_value.replace("_", ""))
            if not math.isfinite(numeric) or numeric <= 0 or numeric > MAX_TIMEOUT_MS:
                violations.append(
                    Violation(
                        path,
                        lineno,
                        "js-command-timeout",
                        f"{func_name} 的 timeout={raw_value} 超出允许范围 (0, {MAX_TIMEOUT_MS}]",
                    )
                )

    return violations


def _git_lines(args: list[str]) -> list[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} 执行失败")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _expand_targets(raw_targets: list[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_targets:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = REPO_ROOT / candidate
        if not candidate.exists():
            continue
        if candidate.is_file():
            resolved = candidate.resolve()
            if resolved.suffix in PYTHON_SUFFIXES | JS_SUFFIXES and resolved not in seen:
                seen.add(resolved)
                files.append(resolved)
            continue
        for item in sorted(candidate.rglob("*")):
            if not item.is_file():
                continue
            if any(part in IGNORED_DIRS for part in item.parts):
                continue
            if item.suffix not in PYTHON_SUFFIXES | JS_SUFFIXES:
                continue
            resolved = item.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(resolved)
    return files


def _display_path(file_path: Path) -> str:
    try:
        return file_path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return file_path.as_posix()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查命令与网络调用的显式超时配置")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--paths", nargs="+", help="指定待检查的文件或目录路径")
    group.add_argument("--staged", action="store_true", help="仅检查暂存区文件")
    group.add_argument("--diff-base", help="检查相对指定 git ref 的变更文件")
    group.add_argument("--all", action="store_true", help="检查仓库中所有受追踪源码文件")
    args = parser.parse_args(argv)

    if args.paths:
        raw_targets = args.paths
    elif args.staged:
        raw_targets = _git_lines(["diff", "--cached", "--name-only", "--diff-filter=ACMR"])
    elif args.diff_base:
        raw_targets = _git_lines(
            ["diff", "--name-only", "--diff-filter=ACMR", f"{args.diff_base}...HEAD"]
        )
    elif args.all:
        raw_targets = _git_lines(["ls-files"])
    else:
        raw_targets = DEFAULT_TARGETS

    violations: list[Violation] = []
    for file_path in _expand_targets(raw_targets):
        source = file_path.read_text(encoding="utf-8")
        display = _display_path(file_path)
        if file_path.suffix in PYTHON_SUFFIXES:
            violations.extend(check_python_source(source, path=display))
        elif file_path.suffix in JS_SUFFIXES:
            violations.extend(check_js_source(source, path=display))

    if violations:
        for violation in violations:
            sys.stderr.write(f"{violation.format()}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
