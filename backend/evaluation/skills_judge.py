import json
import re
from datetime import datetime
from pathlib import Path

from app.ai.types import ReasoningEffort
from evaluation.skills_generation import identity_digest
from evaluation.skills_scoring import (
    EVALUATORS,
    JUDGE_METHOD,
    KEYS,
    PROGRAMMATIC_CHANNEL,
    QUESTIONS,
    build_payload,
    judge_score_id,
    require,
    resolve_judge_config,
    scoring_dir,
)

CATEGORIES = {key: tuple(EVALUATORS[key]["categories"]) for key in KEYS}
KEY_RE = re.compile(r"\{\{(\w+)\}\}")
SCORE_PAGE_LIMIT = 100


def render(template: str, row: dict) -> str:
    # 与网页裁判变量一致：input/output/referenceOutput 各绑定整对象 JSON。
    u = row["upload"]
    values = {k: json.dumps(u[f], ensure_ascii=False) for k, f in (
        ("input", "inputs"), ("output", "outputs"), ("referenceOutput", "reference_outputs")
    )}
    unknown = sorted(set(KEY_RE.findall(template)) - values.keys())
    if unknown:
        raise ValueError(f"裁判模板包含未知占位符: {', '.join(unknown)}")
    return KEY_RE.sub(lambda m: values[m.group(1)], template)


def ask(openai_client, key: str, row: dict, *, judge_model: str | None = None, thinking: ReasoningEffort | None = None):
    _, resolved_model = resolve_judge_config(model=judge_model)
    instruction = (
        f"\n\n仅返回一个严格 JSON 对象，不要输出多余文本：{{\"{key}\": \"<类别>\", \"comment\": \"<简要中文理由>\"}}。"
        f"其中 {key} 只能是 {list(CATEGORIES[key])} 之一；comment 为理由文本。"
    )
    kwargs: dict = {
        "model": resolved_model,
        "messages": [{"role": "user", "content": render(QUESTIONS[key], row) + instruction}],
        "response_format": {"type": "json_object"},
        "temperature": 0,
    }
    if thinking is not None:
        kwargs["reasoning_effort"] = thinking
    completion = openai_client.chat.completions.create(**kwargs)
    data = json.loads(completion.choices[0].message.content)
    category = data.get(key)
    if category not in CATEGORIES[key]:
        raise ValueError(f"裁判返回类别非法: {key}={category!r}")
    usage = getattr(completion, "usage", None)
    return category, (data.get("comment") or ""), {
        "input_tokens": getattr(usage, "prompt_tokens", None),
        "output_tokens": getattr(usage, "completion_tokens", None),
    }


def trace_score_keys(client, trace_id: str) -> set[str]:
    # 幂等前置：分页读取该 trace 已有 score，跳过已齐键。
    present: set[str] = set()
    cursor = None
    while True:
        resp = client.api.scores.get_many(trace_id=trace_id, fields="details", limit=SCORE_PAGE_LIMIT, cursor=cursor)
        present.update(s.name for s in resp.data if s.name in KEYS)
        cursor = resp.meta.cursor
        if not cursor:
            return present


def judge_score_metadata(key: str, usage: dict, *, judge_model: str | None = None, judge_provider: str | None = None) -> dict:
    resolved_provider, resolved_model = resolve_judge_config(model=judge_model, provider=judge_provider)
    ev = EVALUATORS[key]
    return {"ls_provider": resolved_provider, "model_name": resolved_model, "evaluator_repo_handle": ev["repo_handle"],
            "evaluator_repo_id": ev["repo_id"], "evaluator_commit_hash": ev["commit_hash"],
            "method": JUDGE_METHOD, "judge_usage": usage}


def run_judge(*, source: Path, group: str | None, limit: int, langfuse_client, openai_client, judge_model: str | None = None, judge_provider: str | None = None, thinking: ReasoningEffort | None = None) -> dict:
    resolved_provider, resolved_model = resolve_judge_config(model=judge_model, provider=judge_provider)
    payload = build_payload(source)
    rows = [r for r in payload["rows"] if group is None or r["upload"]["metadata"]["group"] == group]
    receipt = json.loads((scoring_dir(source) / "experiment.json").read_text(encoding="utf-8"))
    require(receipt.get("run_id") == payload["run_id"] and receipt.get("payload_sha256") == identity_digest(payload),
            "实验回执与当前源证据不一致")
    require(all(r["row_id"] in receipt["runs"] for r in rows), "实验回执缺少样本运行映射")
    scored_at = datetime.fromisoformat(receipt["submitted_at"])
    processed = skipped = 0
    for row in rows:
        if processed >= limit:
            break
        trace_id = receipt["runs"][row["row_id"]]
        have = trace_score_keys(langfuse_client, trace_id)
        missing = [k for k in KEYS if k not in have]
        if not missing:
            skipped += 1
            continue
        for key in missing:
            cat, comment, usage = ask(openai_client, key, row, judge_model=resolved_model, thinking=thinking)
            langfuse_client.create_score(
                trace_id=trace_id, name=key, value=cat, data_type=PROGRAMMATIC_CHANNEL["data_type"],
                comment=comment, score_id=judge_score_id(payload["run_id"], row["row_id"], key),
                metadata=judge_score_metadata(key, usage, judge_model=resolved_model, judge_provider=resolved_provider), timestamp=scored_at)
        processed += 1
    return {"rows_in_scope": len(rows), "scored_this_run": processed, "already_complete": skipped}
