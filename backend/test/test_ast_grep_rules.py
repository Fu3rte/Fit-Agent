import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_RULES_DIR = _REPO_ROOT / "rules"
_LEGACY_NONE_RULE = _RULES_DIR / "py-forbid-legacy-none-to-null.yml"
_SYSTEM_SECTIONS_RULE = _RULES_DIR / "py-require-system-message-sections.yml"


def _ast_grep_bin() -> str:
    # shutil.which resolves ast-grep.CMD on Windows where bare subprocess lookup fails.
    binary = shutil.which("ast-grep")
    if binary is None:
        pytest.skip("ast-grep CLI is not installed in PATH")
    return binary


def _scan_stdin(rule_path: Path, source: str) -> tuple[int, list[dict[str, Any]]]:
    result = subprocess.run(
        [_ast_grep_bin(), "scan", "-r", str(rule_path), "--stdin", "--json"],
        input=source,
        text=True,
        encoding="utf-8",
        capture_output=True,
        cwd=_REPO_ROOT,
        timeout=30,
    )
    matches = json.loads(result.stdout) if result.stdout.strip() else []
    assert isinstance(matches, list)
    return result.returncode, matches


@pytest.mark.parametrize(
    ("rule_path", "expected_id"),
    [
        (_LEGACY_NONE_RULE, "py-forbid-legacy-none-to-null"),
        (_SYSTEM_SECTIONS_RULE, "py-require-system-message-sections"),
    ],
)
def test_guard_rules_are_scoped_to_backend_app(rule_path: Path, expected_id: str) -> None:
    data = yaml.safe_load(rule_path.read_text(encoding="utf-8"))
    assert data["id"] == expected_id
    assert data["language"] == "python"
    assert data["severity"] == "error"
    assert "backend/app/**/*.py" in data["files"]


def test_repo_ast_grep_scan_passes_cleanly() -> None:
    result = subprocess.run(
        [_ast_grep_bin(), "scan"],
        text=True,
        encoding="utf-8",
        capture_output=True,
        cwd=_REPO_ROOT,
        timeout=60,
    )
    assert result.returncode == 0, f"ast-grep scan failed:\n{result.stdout}\n{result.stderr}"


def test_legacy_none_to_null_rule_matches_only_real_calls() -> None:
    source = "\n".join(
        [
            'none_to_null("x")',
            'C.none_to_null("y")',
            'common.none_to_null("z")',
            'normalize_null_literals("ok")',
            'my_none_to_null("ok")',
            '# none_to_null("comment")',
            's = "none_to_null(\'string\')"',
        ]
    )
    returncode, matches = _scan_stdin(_LEGACY_NONE_RULE, source)
    assert returncode != 0
    assert [m["text"] for m in matches] == [
        'none_to_null("x")',
        'C.none_to_null("y")',
        'common.none_to_null("z")',
    ]
    assert all(m["ruleId"] == "py-forbid-legacy-none-to-null" for m in matches)


def test_system_message_sections_rule_matches_only_legacy_content_kwarg() -> None:
    source = "\n".join(
        [
            'SystemMessage(role="system", content=build_system_prompt(), timestamp=0)',
            'M.SystemMessage(role="system", content=prompts.build_system_prompt(), timestamp=0)',
            'SystemMessage(role="system", content="", sections=build_system_prompt_sections(), timestamp=0)',
            'SystemMessage(role="system", content=SUMMARIZATION_SYSTEM_PROMPT, timestamp=0)',
            'SystemMessage(role="system", content="", sections=build_system_prompt_sections(), other=helper(content=build_system_prompt()))',
            'MySystemMessage(role="system", content=build_system_prompt(), timestamp=0)',
            '# SystemMessage(role="system", content=build_system_prompt(), timestamp=0)',
            's = "SystemMessage(role=\'system\', content=build_system_prompt(), timestamp=0)"',
        ]
    )
    returncode, matches = _scan_stdin(_SYSTEM_SECTIONS_RULE, source)
    assert returncode != 0
    assert [m["text"] for m in matches] == [
        'SystemMessage(role="system", content=build_system_prompt(), timestamp=0)',
        'M.SystemMessage(role="system", content=prompts.build_system_prompt(), timestamp=0)',
    ]
    assert all(m["ruleId"] == "py-require-system-message-sections" for m in matches)
