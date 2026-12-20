import argparse
import json
import os
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

from dotenv import dotenv_values
from pydantic import ValidationError

from app.application.session.credentials import CredentialFilter
from app.model_config import (
    StoredAuth,
    StoredModelSettings,
    auth_path,
    journal_path,
    models_path,
)
from evaluation._reporting import read_json
from evaluation.contracts import DatasetIdentity
from evaluation.deterministic_assertions import (
    ToolResultEvidence,
    _context_tool_entries,
    _require_context_matches_tool,
)
from evaluation.langfuse_scenarios import SCHEMA, stable_example_id
from evaluation.scenario_evidence import tool_nodes_by_visible
from evaluation.scenarios import EventCapture, load_execution

_SUCCESS_STATUS = {"confirm": "saved", "message": "completed", "cancel": "completed",
                   "session_switch": "completed", "restart": "completed"}

def error_code(content: str | None) -> str | None:
    if not content or not content.lstrip().startswith("{"):
        return None
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        return None
    return payload["code"] if isinstance(payload, dict) and isinstance(payload.get("code"), str) else None

def verify_copies(execution) -> list[str]:
    gaps: list[str] = []
    by_entry: dict[tuple[str, str], tuple[str, object]] = {}
    for event in execution.events:
        for call in event.tool_calls:
            if call.entry_id:
                key = (event.session_id, call.entry_id)
                if key in by_entry and by_entry[key] != (event.event_id, call):
                    raise ValueError("工具结果节点身份冲突")
                by_entry[key] = (event.event_id, call)
            else:
                gaps.append(f"{event.event_id}:missing_tool_entry:{call.tool_call_id}")
            if call.content is None:
                gaps.append(f"{event.event_id}:missing_tool_content:{call.tool_call_id}")
        gaps.extend(f"{event.event_id}:context_gap:{i}" for i, g in enumerate(event.context_gaps)
                    if g.tool_call_id is not None or g.ambiguous)
    events = {e.event_id: e for e in execution.events}
    for cp in execution.generation_checkpoints:
        boundary = cp.request_boundary
        if boundary is None:
            continue
        for node in boundary.tool_nodes:
            entry = by_entry.get((node.session_id, node.entry_id))
            if entry is None:
                gaps.append(f"{cp.checkpoint_id}:unlinked_tool_node:{node.entry_id}")
                continue
            call = entry[1]
            if (node.tool_call_id != call.tool_call_id or node.tool_name != call.tool_name
                    or (call.content is not None and node.content != call.content)
                    or (call.is_error is not None and node.is_error != call.is_error)):
                raise ValueError("请求边界工具结果冲突")
        if cp.checkpoint is not None:
            nodes = tool_nodes_by_visible(boundary.tool_nodes, boundary.api)
            for item in cp.checkpoint.model_input.items:
                if item.source != "tool_result":
                    continue
                node = nodes.get(item.tool_call_id)
                if node is None:
                    gaps.append(f"{cp.checkpoint_id}:unlinked_model_input:{item.tool_call_id}")
                else:
                    _require_context_matches_tool(item, ToolResultEvidence.model_construct(
                        tool_call_id=item.tool_call_id, tool_name=node.tool_name, content=node.content))
    for cp in execution.assertion_checkpoints:
        if cp.evidence is None:
            continue
        event = events[cp.event_id]
        context = _context_tool_entries(cp.evidence)
        for item in context.values():
            matches = [r for r in cp.evidence.tool_results if r.tool_call_id == item.tool_call_id]
            if not matches:
                gaps.append(f"{cp.checkpoint_id}:unlinked_context:{item.tool_call_id}")
            elif len(matches) != 1:
                raise ValueError("检查点工具身份不唯一")
            else:
                _require_context_matches_tool(item, matches[0])
        for result in cp.evidence.tool_results:
            if (result.tool_call_id, result.tool_name) not in context:
                gaps.append(f"{cp.checkpoint_id}:unlinked_result_context:{result.tool_call_id}")
            matches = [e[1] for (session, _), e in by_entry.items()
                       if session == event.session_id and event.tool_identity_map.get(e[1].tool_call_id, e[1].tool_call_id) == result.tool_call_id]
            if not matches:
                gaps.append(f"{cp.checkpoint_id}:unlinked_tool_result:{result.tool_call_id}")
            elif len(matches) != 1:
                raise ValueError("检查点工具身份不唯一")
            elif matches[0].tool_name != result.tool_name or (matches[0].content is not None and matches[0].content != result.content):
                raise ValueError("检查点工具结果冲突")
    return gaps

def calls_from_events(run_id, scenario_id, events, source):
    seen, bad, owners = {}, [], {}
    loc_prefix = (lambda i: f"line {i + 1}") if source.suffix == ".jsonl" else (lambda i: f"events[{i}]")
    for ei, event in enumerate(events):
        for ci, call in enumerate(event.tool_calls):
            if call.entry_id:
                entry = (event.session_id, call.entry_id)
                if entry in owners and owners[entry] != event.event_id:
                    raise ValueError("工具结果节点身份冲突")
                owners[entry] = event.event_id
            if not call.tool_call_id or not call.tool_name:
                raise ValueError("工具调用缺少身份")
            key = (run_id, scenario_id, event.event_id, call.tool_call_id)
            value = call.model_dump(mode="json")
            if key in seen:
                if seen[key] != value:
                    raise ValueError("工具调用身份冲突")
                continue
            seen[key] = value
            if call.is_error is not False:
                code = error_code(call.content)
                vfmt = bool(call.content and call.content.startswith(f'工具 "{call.tool_name}" 参数校验失败：\n')
                            and "\n允许的参数约束：\n" in call.content and "\n收到的参数：\n" in call.content)
                cat = "unknown" if call.is_error is None else (
                    "parameter_validation" if code == "invalid_tool_arguments" or vfmt
                    else "structured_error" if code else "unclassified_error")
                bad.append({
                    "run_id": run_id, "scenario_id": scenario_id, "event_id": event.event_id,
                    "business_run_id": event.run_id or None, "tool_call_id": call.tool_call_id,
                    "tool_name": call.tool_name, "arguments": call.arguments, "is_error": call.is_error,
                    "error_text": call.content, "category": cat,
                    "stage": "parameter_validation" if cat == "parameter_validation" else None,
                    "error_code": code, "source": str(source), "location": f"{loc_prefix(ei)}.tool_calls[{ci}]",
                })
    return seen, bad

def count_calls(seen):
    counts = Counter("unknown" if v["is_error"] is None else "error" if v["is_error"] else "success" for v in seen.values())
    return {"total": len(seen), "success": counts["success"], "error": counts["error"], "unknown": counts["unknown"]}

def error_code_counts(bad):
    return dict(Counter(r["error_code"] for r in bad if r["is_error"] is True and r["error_code"] is not None))

def context_gap_diagnostics(scenario_id, events, source):
    loc = (lambda i: f"line {i + 1}") if source.suffix == ".jsonl" else (lambda i: f"events[{i}]")
    return [{"scenario_id": scenario_id, "event_id": ev.event_id, "source": str(source),
             "location": f"{loc(ei)}.context_gaps[{gi}]", "gap": gap.model_dump(mode="json")}
            for ei, ev in enumerate(events) for gi, gap in enumerate(ev.context_gaps)]

def event_succeeded(event: EventCapture) -> bool:
    return event.error is None and _SUCCESS_STATUS.get(event.event_type) == event.terminal_status

def sealed_counts_complete(scenario_ids, missing, interrupted, event_failures, partial, copy_gaps, counts) -> bool:
    return bool(scenario_ids) and not (missing or interrupted or event_failures or partial or copy_gaps or counts["unknown"])

def _check_event_models(scenario_id: str, events, model: dict | None, issues: list[str]) -> int:
    count = 0
    for ev in events:
        count += len(ev.model_calls)
        if ev.event_type == "message" and not ev.model_calls:
            issues.append(f"{scenario_id}/{ev.event_id}:missing_model_calls")
        for call in ev.model_calls:
            if model is None:
                issues.append(f"{scenario_id}/{ev.event_id}:missing_generation_identity")
            elif any(getattr(call, k) != model.get(k) for k in ("api", "provider", "model")):
                issues.append(f"{scenario_id}/{ev.event_id}:model_identity_conflict")
    return count

def collect(run_dir: Path) -> tuple[dict, list[dict]]:
    run_dir = run_dir.resolve()
    run = read_json(run_dir / "sdk-run.json")
    if run["schema"] != SCHEMA or run["run_id"] != run_dir.name:
        raise ValueError("运行身份不一致")
    scenario_ids = run["sample_scope"]["scenario_ids"]
    if len(set(scenario_ids)) != len(scenario_ids) or run["sample_scope"]["count"] != len(scenario_ids):
        raise ValueError("场景范围身份不一致")
    dataset = DatasetIdentity(**{k: run["dataset"][k] for k in ("version", "manifest_sha256", "content_sha256", "corpus_sha256")})
    expected = {stable_example_id(run["dataset_name"], sid): sid for sid in scenario_ids}
    if len(expected) != len(scenario_ids):
        raise ValueError("样例身份冲突")
    if "example_ids" in run and any(run["example_ids"].get(sid) != eid for eid, sid in expected.items()):
        raise ValueError("运行样例身份不一致")
    samples = {item["scenario_id"]: item for item in run.get("scenarios", [])}
    if len(samples) != len(run.get("scenarios", [])) or not set(samples) <= set(scenario_ids):
        raise ValueError("场景结果身份冲突")
    outputs, sample_ids = {}, set()
    for sample in run.get("samples", []):
        sid = sample["scenario_id"]
        if sid in sample_ids or sid not in scenario_ids:
            raise ValueError("远端样例身份冲突")
        sample_ids.add(sid)
        out = json.loads(sample["outputs"]) if isinstance(sample.get("outputs"), str) else sample.get("outputs")
        if out is not None:
            if out.get("scenario_id") != sid or out.get("run_id") != run["run_id"]:
                raise ValueError("远端样例输出身份冲突")
            outputs[sid] = out
    generation = run.get("generation") or {}
    model = json.loads(generation["model"]) if generation.get("model") else None
    model_issues: list[str] = []
    model_call_count = 0
    seen, bad, observed, interrupted, event_failures, copy_gaps, context_gaps = {}, [], [], [], [], [], []
    for path in sorted((run_dir / "scenarios").glob("*/*/execution.json")):
        eid, sid = path.parent.parent.name, path.parent.name
        if expected.get(eid) != sid:
            raise ValueError("执行路径身份不一致")
        ex = load_execution(path, expected_run_id=run["run_id"], expected_scenario_id=sid, expected_dataset=dataset)
        sample, out = samples.get(sid), outputs.get(sid)
        if sample and sample.get("execution_sha256") and sample["execution_sha256"] != ex.execution_sha256:
            raise ValueError("场景结果摘要冲突")
        if out and (out.get("execution_sha256") != ex.execution_sha256 or out.get("scenario_sha256") != ex.scenario_sha256
                    or out.get("example_id") != eid or out.get("dataset") != dataset.model_dump(mode="json")):
            raise ValueError("远端执行身份冲突")
        observed.append(sid)
        copy_gaps.extend(f"{sid}:{gap}" for gap in verify_copies(ex))
        context_gaps.extend(context_gap_diagnostics(sid, ex.events, path))
        if ex.status != "completed":
            interrupted.append({"scenario_id": sid, "status": ex.status, "error": ex.error, "source": str(path)})
        model_call_count += _check_event_models(sid, ex.events, model, model_issues)
        event_failures.extend(
            {"scenario_id": sid, "event_id": ev.event_id, "business_run_id": ev.run_id or None,
             "terminal_status": ev.terminal_status, "error": ev.error, "source": str(path), "location": f"events[{i}]"}
            for i, ev in enumerate(ex.events) if not event_succeeded(ev)
        )
        ec, eb = calls_from_events(run["run_id"], sid, ex.events, path)
        seen.update(ec)
        bad.extend(eb)
    partial, partial_bad = [], []
    for path in sorted((run_dir / "scenarios").glob("*/*/events.jsonl")):
        if (path.parent / "execution.json").is_file():
            continue
        eid, sid = path.parent.parent.name, path.parent.name
        if expected.get(eid) != sid:
            raise ValueError("部分事件路径身份不一致")
        events = [EventCapture.model_validate_json(line) for line in path.read_text(encoding="utf-8").splitlines()]
        if any(ev.scenario_id != sid for ev in events) or len({ev.event_id for ev in events}) != len(events):
            raise ValueError("部分事件身份冲突")
        model_call_count += _check_event_models(sid, events, model, model_issues)
        context_gaps.extend(context_gap_diagnostics(sid, events, path))
        pc, rows = calls_from_events(run["run_id"], sid, events, path)
        partial_bad.extend(rows)
        partial.append({"scenario_id": sid, "example_id": eid, "source": str(path), "event_ids": [ev.event_id for ev in events],
                        "counts": count_calls(pc), "identity": "路径与场景身份已核验；执行结果及事件覆盖未封存"})
    counts = count_calls(seen)
    missing = sorted(set(scenario_ids) - set(observed))
    missing_text = [f"{r['scenario_id']}/{r['event_id']}/{r['tool_call_id']}" for r in bad + partial_bad
                    if r["is_error"] is True and r["error_text"] is None]
    model_status = "conflict" if any("model_identity_conflict" in i for i in model_issues) else (
        "unverified" if model_issues or missing or interrupted or event_failures or partial or not model_call_count else "verified")
    summary = {
        "run_id": run["run_id"], "purpose": run["purpose"], "run_status": run["status"],
        "run_error": {"error_type": run.get("error_type"), "error": run.get("error"), "error_code": error_code(run.get("error")),
                      "source": str(run_dir / "sdk-run.json"), "location": "error_type,error"},
        "dataset": dataset.model_dump(mode="json"), "generation": run.get("generation"),
        "code_identity": run.get("code_identity"), "experiment": run.get("experiment"),
        "model_verification": {"issues": model_issues, "api_provider_model": model_status, "endpoint": "未核验逐调用 endpoint"},
        "semantic_scoring": "external_unverified" if run.get("scoring_mode") == "external" else "unverified",
        "coverage": {"expected": len(scenario_ids), "observed": len(observed), "missing": missing,
                     "interrupted": interrupted, "event_failures": event_failures, "partial_events": partial,
                     "copy_gaps": copy_gaps, "context_gaps": context_gaps, "missing_error_text": missing_text},
        "counts_scope": "仅封存execution中的工具调用；部分事件调用单列，缺失调用数量未知",
        "counts": counts,
        "error_text_counts": [{"text": t, "count": c} for t, c in Counter(i["error_text"] for i in bad if i["is_error"] is True).most_common()],
        "categories": dict(Counter(i["category"] for i in bad)),
        "error_code_counts": error_code_counts(bad),
        "complete": sealed_counts_complete(scenario_ids, missing, interrupted, event_failures, partial, copy_gaps, counts),
        "scoring_mode": run.get("scoring_mode"),
        "sources": ["evaluation.scenarios._tool_calls", "evaluation.scenarios._write_event_evidence",
                    "evaluation.scenarios.load_execution", "evaluation.langfuse_scenarios.ScenarioTarget"],
    }
    for row in partial_bad:
        row["partial_event_only"] = True
    return summary, bad + partial_bad

def credential_guard() -> CredentialFilter:
    env = {**dotenv_values(Path(__file__).resolve().parents[1] / ".env"), **os.environ}
    return credential_guard_for(env, auth_path(), journal_path(), models_path())

def credential_guard_for(env, auth_file: Path, journal: Path, models_file: Path) -> CredentialFilter:
    if journal.exists():
        raise ValueError("模型配置journal未恢复，拒绝离线导出")
    secrets = [v for k, v in env.items() if v and any(p in k.upper() for p in ("KEY", "TOKEN", "SECRET", "PASSWORD"))]
    urls = [v for k, v in env.items() if v and ("URI" in k.upper() or "URL" in k.upper())]
    if models_file.is_file():
        try:
            urls.append(StoredModelSettings.model_validate_json(models_file.read_text(encoding="utf-8")).base_url)
        except ValidationError:
            raise ValueError("models.json 内容不合法") from None
    for value in urls:
        parsed = urlsplit(value)
        for part in (parsed.username, parsed.password):
            if part:
                secrets.extend((part, unquote(part)))
    if auth_file.is_file():
        try:
            auth = StoredAuth.model_validate_json(auth_file.read_text(encoding="utf-8"))
        except ValidationError:
            raise ValueError("auth.json 内容不合法") from None
        if auth.api_key:
            secrets.append(auth.api_key)
    if journal.exists():
        raise ValueError("模型配置journal未恢复，拒绝离线导出")
    return CredentialFilter(secrets)

def require_detail_identity(summary: dict) -> None:
    generation = summary["generation"] or {}
    model = json.loads(generation["model"]) if generation.get("model") else {}
    code = summary["code_identity"] or {}
    if (summary["purpose"] != "formal"
            or not all(isinstance(model.get(k), str) and model[k] for k in ("api", "provider", "model", "base_url"))
            or not all(isinstance(code.get(k), str) and code[k] for k in ("commit", "source_sha256", "lock_sha256"))
            or not isinstance(code.get("dirty"), bool)):
        raise ValueError("详细导出需要正式运行、模型和代码身份")

def export(run_dir: Path, output: Path, *, include_details: bool = False) -> dict:
    guard = credential_guard()
    summary, bad = collect(run_dir)
    if include_details:
        require_detail_identity(summary)
        summary["privacy_verification"] = "known_credentials_checked;caller_authorized"
    else:
        summary["privacy_verification"] = "unverified"
        summary["run_error"].pop("error")
        for row in summary["coverage"]["interrupted"] + summary["coverage"]["event_failures"]:
            row.pop("error")
        groups = {t: f"error-{i + 1}" for i, t in enumerate(dict.fromkeys(r["error_text"] for r in bad if r["is_error"] is True))}
        summary["error_text_counts"] = [{"group": groups[r["text"]], "count": r["count"]} for r in summary["error_text_counts"]]
        for row in bad:
            text = row.pop("error_text")
            row.pop("arguments")
            row["error_text_available"] = text is not None
            if row["is_error"] is True:
                row["error_text_group"] = groups[text]
    if guard.contains(summary) or guard.contains(bad):
        raise ValueError("输出包含受保护凭据")
    output.mkdir(parents=True, exist_ok=False)
    dumped = json.dumps(summary, ensure_ascii=False, indent=2)
    (output / "summary.json").write_text(dumped, encoding="utf-8")
    (output / "bad-cases.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in bad), encoding="utf-8")
    report = (f"# 工具调用离线统计\n\n```json\n{dumped}\n```\n\n"
              "错误及未知调用清单：bad-cases.jsonl。参数校验失败为输入拒绝证据，计入真实 error。external 模式生成语义评分由外部完成。\n")
    (output / "report.md").write_text(report, encoding="utf-8")
    return summary

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--include-details", action="store_true", help="调用方授权披露本次正式实验原文和参数")
    args = parser.parse_args()
    print(json.dumps(export(args.run_dir, args.output, include_details=args.include_details)["counts"], ensure_ascii=False))

if __name__ == "__main__":
    main()
