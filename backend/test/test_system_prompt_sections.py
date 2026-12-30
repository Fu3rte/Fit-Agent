import hashlib
import json

from app.agent.budget import count_text_tokens
from app.agent.compaction import estimate_tokens
from app.agent.prompts import (
    SYSTEM_PROMPT,
    SYSTEM_PROMPT_SECTIONS,
    build_system_prompt,
    build_system_prompt_sections,
    format_skills_prompt,
)
from app.agent.skills import load_skills
from app.agent.tools.business import business_tool_declarations
from app.agent.tools.files import create_file_tools
from app.ai.context import (
    get_current_system_message,
    get_current_system_prompt,
    normalize_context,
)
from app.ai.messages import SystemMessage, serialize_message
from app.interfaces.http_api.contracts import RunRequest
from app.interfaces.http_api.routes import agent as agent_route
from evaluation.skills_generation import _REMOVED_CLAUSES, group_prompt

EXPECTED_SECTION_KEYS = (
    "persona",
    "business_rules",
    "profile_and_confirmation",
    "proposal_cancellation",
    "workout_tools",
    "plan_display_and_rest",
    "plan_generation",
    "plan_import_and_adjustment",
    "health_sleep",
    "skills_usage",
    "execution_boundary",
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_system_prompt_sections_match_monolithic_prompt_byte_for_byte():
    assert tuple(SYSTEM_PROMPT_SECTIONS.keys()) == EXPECTED_SECTION_KEYS
    assert len(SYSTEM_PROMPT_SECTIONS) == 11
    assert all(isinstance(v, str) and v for v in SYSTEM_PROMPT_SECTIONS.values())
    joined = "\n\n".join(SYSTEM_PROMPT_SECTIONS.values())
    assert joined == SYSTEM_PROMPT
    assert joined.encode("utf-8") == SYSTEM_PROMPT.encode("utf-8")


def test_build_system_prompt_sections_returns_fresh_ordered_dict():
    first = build_system_prompt_sections()
    assert tuple(first.keys()) == (*EXPECTED_SECTION_KEYS, "skills_catalog")
    assert first["skills_catalog"] == format_skills_prompt(load_skills())
    for key, value in SYSTEM_PROMPT_SECTIONS.items():
        assert first[key] == value

    first["persona"] = "mutated"
    first["extra"] = "should-not-persist"
    second = build_system_prompt_sections()
    assert tuple(second.keys()) == (*EXPECTED_SECTION_KEYS, "skills_catalog")
    assert second["persona"] == SYSTEM_PROMPT_SECTIONS["persona"]
    assert "extra" not in second


def test_sections_render_byte_identical_to_build_system_prompt():
    legacy = build_system_prompt()
    msg = SystemMessage(
        role="system",
        content="",
        sections=build_system_prompt_sections(),
        timestamp=1_700_000_000_000,
    )
    rendered = get_current_system_prompt([msg])
    assert rendered == legacy
    assert rendered.encode("utf-8") == legacy.encode("utf-8")
    assert _sha256(rendered) == _sha256(legacy)
    assert estimate_tokens(msg) > 0


def test_sections_rendering_is_deterministic_across_calls():
    digests = set()
    key_orders = set()
    for _ in range(5):
        sections = build_system_prompt_sections()
        key_orders.add(tuple(sections.keys()))
        msg = SystemMessage(role="system", content="", sections=sections, timestamp=0)
        digests.add(_sha256(get_current_system_prompt([msg])))
    assert key_orders == {(*EXPECTED_SECTION_KEYS, "skills_catalog")}
    assert len(digests) == 1


def test_sections_survive_serialize_and_normalize_context_roundtrip():
    legacy = build_system_prompt()
    msg = SystemMessage(
        role="system",
        content="",
        sections=build_system_prompt_sections(),
        timestamp=123,
    )
    raw = serialize_message(msg)
    reloaded = SystemMessage.model_validate(json.loads(raw))
    normalized = normalize_context([reloaded])
    current = get_current_system_message(normalized)
    assert current is not None
    assert current.sections is not None
    assert tuple(current.sections.keys()) == (*EXPECTED_SECTION_KEYS, "skills_catalog")
    assert get_current_system_prompt(normalized) == legacy


def test_skills_generation_ablation_uses_section_keys():
    sections = build_system_prompt_sections()
    assert group_prompt("A1") == build_system_prompt()
    assert group_prompt("A1").encode("utf-8") == build_system_prompt().encode("utf-8")

    expected_ablated = "\n\n".join(
        value for key, value in sections.items() if key not in {"skills_usage", "skills_catalog"}
    )
    for clause in _REMOVED_CLAUSES:
        expected_ablated = expected_ablated.replace(clause, "")

    for group in ("A0", "A2"):
        prompt = group_prompt(group)
        assert prompt == expected_ablated
        assert SYSTEM_PROMPT_SECTIONS["skills_usage"] not in prompt
        assert sections["skills_catalog"] not in prompt
        for key in ("persona", "business_rules", "health_sleep"):
            assert SYSTEM_PROMPT_SECTIONS[key] in prompt


async def test_agent_run_route_constructs_system_message_with_sections(monkeypatch):
    captured: dict[str, SystemMessage] = {}

    class _FakeService:
        async def accept_send(self, command, *, system_message, credentials=()):
            captured["system_message"] = system_message
            return "ok"

    class _FakeRequest:
        query_params = {}

    async def _fake_launch_run(request, *, accept, **kwargs):
        return await accept(_FakeService(), {}, ())

    monkeypatch.setattr(agent_route, "launch_run", _fake_launch_run)
    payload = RunRequest(
        session_id="00000000-0000-4000-8000-000000000001",
        operation_id="00000000-0000-4000-8000-000000000002",
        request="你好",
    )
    result = await agent_route.run(payload, _FakeRequest())
    assert result == "ok"
    raw_sys_msg = captured["system_message"]
    assert callable(raw_sys_msg)
    sys_msg = raw_sys_msg()
    assert sys_msg.content == ""
    assert sys_msg.sections == build_system_prompt_sections()
    assert tuple(sys_msg.sections.keys()) == (*EXPECTED_SECTION_KEYS, "skills_catalog")
    assert get_current_system_prompt([sys_msg]) == build_system_prompt()


def _all_tool_declarations():
    file_decls = [
        tool.definition()
        for tool in create_file_tools("00000000-0000-4000-8000-000000000001").values()
    ]
    return [*business_tool_declarations(), *file_decls]


def test_prompt_and_tool_prefix_size_budgets():
    prompt = build_system_prompt()
    assert len(prompt) <= 8_000
    assert count_text_tokens(prompt) <= 4_000

    biz_decls = business_tool_declarations()
    all_decls = _all_tool_declarations()
    assert len(all_decls) == 26
    for decl in biz_decls:
        assert len(decl.description) <= 265, f"{decl.name}: {len(decl.description)} chars"
    desc_text = "\n".join(f"{d.name}: {d.description}" for d in all_decls)
    assert sum(len(d.description) for d in all_decls) <= 3_400
    assert count_text_tokens(desc_text) <= 1_800


def test_no_stale_none_only_preprocessor_claims():
    stale_phrases = (
        "参数预处理仅将",
        '精确字符串"None"',
        '精确字符串 "None"',
        "仅将两依据字段精确字符串",
        "仅将基础两字段精确字符串",
        "仅将base_plan_id精确字符串",
    )
    corpus = {"system_prompt": build_system_prompt()}
    for decl in _all_tool_declarations():
        corpus[f"tool:{decl.name}"] = decl.description
    for label, text in corpus.items():
        for phrase in stale_phrases:
            assert phrase not in text, f"stale preprocessor claim {phrase!r} in {label}"


def test_cross_cutting_rules_appear_canonically_once():
    prompt = build_system_prompt()
    sections = build_system_prompt_sections()
    assert "聊天文字不构成保存授权" in sections["business_rules"]
    assert prompt.count("聊天文字不构成保存授权") == 1
    assert "纯附件仅授权读取" in sections["execution_boundary"]
    assert prompt.count("纯附件仅授权读取") == 1
    assert "紧急危险症状提示立即寻求急救" in sections["business_rules"]
    assert prompt.count("紧急危险症状提示立即寻求急救") == 1
    assert "session_id、run_id、request_entry_id、source_entry_id" in sections["business_rules"]
    assert prompt.count("session_id、run_id、request_entry_id、source_entry_id") == 1
    assert prompt.count("结构化确认节点不支持模型重新生成") == 3
    for decl in _all_tool_declarations():
        assert "聊天文字不构成保存授权" not in decl.description
        assert "纯附件" not in decl.description
        assert "急救" not in decl.description
