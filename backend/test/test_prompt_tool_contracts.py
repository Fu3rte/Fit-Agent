import ast
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.agent.prompts import build_system_prompt
from app.agent.tools.business import bind_business_tools, business_tool_declarations
from app.agent.tools.files import create_file_tools
from app.domain.business.models import BusinessContext
from evaluation.skills_judge import render

TOOL_REF_RE = re.compile(r"(?<![A-Za-z0-9_/.-])(?:get|list|prepare|cancel|search|calculate)_[a-z][a-z0-9_]*(?![A-Za-z0-9_.-])")


def _prompt_tool_refs(prompt: str, file_tool_names: set[str]) -> set[str]:
    refs = set(TOOL_REF_RE.findall(prompt))
    for name in file_tool_names:
        if re.search(rf"(?<![A-Za-z0-9_/.-]){re.escape(name)}(?![A-Za-z0-9_.-])", prompt):
            refs.add(name)
    return refs


def test_prompt_tool_references_are_registered() -> None:
    file_tools = create_file_tools("00000000-0000-0000-0000-000000000001")
    registered = {t.name for t in business_tool_declarations()} | set(file_tools)
    refs = _prompt_tool_refs(build_system_prompt(), set(file_tools))
    assert {"get_profile", "prepare_plan", "read"} <= refs
    assert refs <= registered, f"Prompt 引用了未注册工具: {sorted(refs - registered)}"


def test_business_tools_bound_order_matches_declarations_without_duplicates() -> None:
    context = BusinessContext(
        timezone="Asia/Shanghai",
        business_date="2026-12-24",
        session_id="s",
        run_id="r",
        request_entry_id="re",
        source_entry_id="se",
    )
    bound = bind_business_tools(MagicMock(), context, lambda *a, **kw: None, {}, {}, memory=MagicMock())
    decl_names = [t.name for t in business_tool_declarations()]
    assert len(decl_names) == len(set(decl_names))
    assert list(bound) == decl_names


def test_business_py_dict_literal_has_no_duplicate_or_overwritten_profile_key() -> None:
    source = Path(__file__).resolve().parents[1] / "app" / "agent" / "tools" / "business.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        keys = [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        assert len(keys) == len(set(keys)), f"重复字面量键: {keys}"
        unpacks_bare_profile = any(
            k is None and isinstance(v, ast.Name) and v.id == "profile"
            for k, v in zip(node.keys, node.values, strict=True)
        )
        assert not ("get_profile" in keys and unpacks_bare_profile)


@pytest.fixture
def judge_row() -> dict:
    return {
        "upload": {
            "inputs": {"question": "睡眠如何"},
            "outputs": {"answer": "良好"},
            "reference_outputs": {"answer": "参考"},
        }
    }


def test_judge_render_valid_placeholders(judge_row: dict) -> None:
    rendered = render("输入={{input}} 输出={{output}} 参考={{referenceOutput}}", judge_row)
    assert '"question": "睡眠如何"' in rendered
    assert '"answer": "良好"' in rendered
    assert '"answer": "参考"' in rendered
    assert "{{" not in rendered


@pytest.mark.parametrize(
    "template",
    [
        "{{reference_output}}",
        "{{unknown}}",
        "{{input}} {{unknown_b}} {{unknown_a}}",
    ],
)
def test_judge_render_rejects_unknown_placeholders(template: str, judge_row: dict) -> None:
    with pytest.raises(ValueError, match="未知占位符"):
        render(template, judge_row)


def test_judge_render_lists_all_unknown_variables(judge_row: dict) -> None:
    with pytest.raises(ValueError) as exc_info:
        render("{{unknown_b}} {{input}} {{unknown_a}} {{unknown_b}}", judge_row)
    message = str(exc_info.value)
    assert message.index("unknown_a") < message.index("unknown_b")
