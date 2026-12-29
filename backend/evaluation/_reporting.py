import argparse
import json
import os
import re
from collections import Counter
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

from evaluation.dataset import BACKEND

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
DATASET_KEYS = ("version", "manifest_sha256", "content_sha256", "corpus_sha256")
MODEL_KEYS = ("api", "provider", "model")
SCENARIO_CHECKPOINT_SECTIONS = ("reference", "rubric", "assertions", "metric_applicability")
SCENARIO_RECORD_KEYS = (
    "status", "execution_status", "execution_sha256", "scoring_relative",
    "scoring_sha256", "feedback_version", "incomplete", "sdk_run_id", "run_error",
)

def is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(HEX64_RE.fullmatch(value))

def add_issue(items: list[str], message: str) -> None:
    if message not in items:
        items.append(message)

def display_path(path: Path | None, root: Path = BACKEND.parent) -> str | None:
    if path is None:
        return None
    resolved, base = Path(path).resolve(), root.resolve()
    return resolved.relative_to(base).as_posix() if resolved.is_relative_to(base) else str(path)

def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))

def read_json_checked(path: Path) -> tuple[Any, str | None]:
    try:
        return read_json(path), None
    except Exception as error:
        return None, f"{display_path(path)} 无法解析: {type(error).__name__}: {error}"

def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

def atomic_write(path: Path, text: str) -> None:
    temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)

def write_text(path: Path, text: str, *, atomic: bool = False) -> None:
    if atomic:
        atomic_write(path, text)
    else:
        path.write_text(text, encoding="utf-8")

def write_summary_bundle(
    directory: Path, summary: dict[str, Any], lines: Sequence[str], *,
    summary_name: str, report_name: str, atomic: bool = False,
) -> dict[str, str]:
    directory.mkdir(parents=True, exist_ok=True)
    summary_path, report_path = directory / summary_name, directory / report_name
    summary_text = json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    write_text(summary_path, summary_text, atomic=atomic)
    write_text(report_path, "\n".join(lines) + "\n", atomic=atomic)
    return {"summary": str(summary_path), "report": str(report_path)}

def format_float(value: float | None) -> str:
    return "null" if value is None else f"{value:.6f}"

def display_value(value: Any) -> str:
    if value is None:
        return "未采集"
    if isinstance(value, bool):
        return "是" if value else "否"
    return repr(value) if isinstance(value, float) else str(value)

def md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]], fmt: Callable[[Any], str] = str) -> list[str]:
    return [
        "| " + " | ".join(headers) + " |",
        "|" + "---|" * len(headers),
        *("| " + " | ".join(fmt(cell) for cell in row) + " |" for row in rows),
    ]

def parse_json_dict(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}

def declared_model(generation: Any) -> dict[str, Any]:
    return parse_json_dict(generation.get("model") if isinstance(generation, dict) else None)

def check_equal(
    left: Mapping[str, Any], right: Mapping[str, Any], keys: Sequence[str],
    msg: Callable[[str], str], issues: list[str],
) -> None:
    for key in keys:
        if left.get(key) != right.get(key):
            add_issue(issues, msg(key))

def check_dict_mismatches(recorded: Any, actual: Mapping[str, Any], label: str, *, missing_msg: str) -> list[str]:
    if not isinstance(recorded, dict):
        return [missing_msg]
    return [f"{label} 不一致: {key}" for key, value in actual.items() if recorded.get(key) != value]

def check_key_mismatches(recorded: Any, current: Mapping[str, Any], keys: Sequence[str], label: str) -> list[str]:
    if not isinstance(recorded, dict):
        return [f"{label} 缺少代码身份"]
    return [f"{label} 与当前工作区不一致: {key}" for key in keys if recorded.get(key) != current.get(key)]

def check_link(
    link: Any, run_id: str, scenario_id: str, event_id: str, checkpoint_id: str,
    message: str, issues: list[str],
) -> None:
    if (link.run_id, link.scenario_id, link.event_id, link.checkpoint_id) != (
        run_id, scenario_id, event_id, checkpoint_id
    ):
        add_issue(issues, message)

def valid_model_identity(model: Any, keys: Sequence[str] = MODEL_KEYS) -> bool:
    return isinstance(model, dict) and all(isinstance(model.get(k), str) and bool(model[k]) for k in keys)

def resolve_source(value: Path, filename: str) -> tuple[Path | None, Path | None, str | None]:
    path = Path(value)
    if path.is_dir():
        root = path.resolve()
        file = root / filename
        return (root, file, None) if file.is_file() else (root, None, f"来源目录缺少 {filename}: {display_path(root)}")
    if path.is_file():
        if path.name != filename:
            return None, None, f"来源文件名必须为 {filename}: {display_path(path)}"
        file = path.resolve()
        return file.parent, file, None
    return None, None, f"来源不存在: {display_path(path)}"

def safe_relative(value: Any, root: Path, label: str, error_cls: type[Exception]) -> Path:
    if not isinstance(value, str) or not value:
        raise error_cls(f"{label} 缺少相对引用")
    if "\\" in value:
        raise error_cls(f"{label} 不得包含反斜杠: {value}")
    relative = PurePosixPath(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise error_cls(f"{label} 越出受控根目录: {value}")
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise error_cls(f"{label} 越出受控根目录: {value}")
    return path

def checkpoint_events_map(scenario: dict[str, Any], *, error_cls: type[Exception] | None = None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for key in SCENARIO_CHECKPOINT_SECTIONS:
        for row in scenario[key]:
            cid, eid = row["checkpoint_id"], row["event_id"]
            if mapping.setdefault(cid, eid) != eid and error_cls is not None:
                raise error_cls(f"冻结场景检查点绑定了多个事件: {cid}")
    return mapping

def collect_records(
    records: Any, id_key: str, *, duplicate_msg: Callable[[str], str], invalid_msg: str, issues: list[str],
) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    if not isinstance(records, list):
        return by_id
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get(id_key), str):
            add_issue(issues, invalid_msg)
            continue
        rid = record[id_key]
        if rid in by_id:
            add_issue(issues, duplicate_msg(rid))
        by_id[rid] = record
    return by_id

def check_scope_ids(
    scope: Any, key: str, expected_ids: Sequence[str], label: str, issues: list[str],
) -> None:
    if not isinstance(scope, dict):
        add_issue(issues, f"{label}缺少 sample_scope")
        return
    ids = scope.get(key)
    if not isinstance(ids, list) or len(set(ids)) != len(ids):
        add_issue(issues, f"{label} sample_scope {'查询 ID' if key == 'query_ids' else 'ID'} 非法或重复")
    elif set(ids) != set(expected_ids):
        add_issue(issues, f"{label} sample_scope 与批准{'查询集' if key == 'query_ids' else '场景集'}不一致")
    if scope.get("count") is not None and scope.get("count") != len(expected_ids):
        add_issue(issues, f"{label} sample_scope 数量不一致")

def duration_seconds(started: str | None, finished: str | None) -> float | None:
    if not started or not finished:
        return None
    try:
        start = datetime.fromisoformat(started.replace("Z", "+00:00"))
        end = datetime.fromisoformat(finished.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (end - start).total_seconds()

def coverage_complete(coverage: Mapping[str, Any]) -> bool:
    return (
        all(coverage[f"observed_{k}"] == coverage[f"expected_{k}"] for k in ("scenarios", "events", "checkpoints", "metrics"))
        and not any(coverage[k] for k in ("blocked_scenarios", "failed_scenarios", "unmarked_scenarios", "failed_metrics", "applicable_metrics", "unexecuted_metrics"))
    )

def combined_source_issues(
    retrieval_dataset: Any, scenario_dataset: Any, retrieval_code: Mapping[str, Any],
    scenario_code: Mapping[str, Any], retrieval_params: Mapping[str, Any],
    retrieval_groups: Mapping[str, Any], scenario_index: Mapping[str, Any],
    retrieval_doc: Mapping[str, Any], scenario_doc: Mapping[str, Any],
) -> list[str]:
    issues: list[str] = []
    if retrieval_dataset != scenario_dataset:
        issues.append("检索与场景数据身份不一致")
    if retrieval_code.get("head") != scenario_code.get("commit"):
        issues.append("检索与场景代码提交不一致")
    if retrieval_params.get("threshold") != 0.0:
        issues.append("检索门槛与冻结基线不一致")
    expected_index = {"collection": scenario_index.get("collection"), "manifest_sha256": scenario_index.get("manifest_sha256")}
    for group, result in retrieval_groups.items():
        if {"collection": result.index.get("collection"), "manifest_sha256": result.index.get("manifest_sha256")} != expected_index:
            issues.append(f"{group} 组物理索引与场景运行不一致")
    for field, msg in (("max_concurrency", "检索与场景并发配置不一致"), ("num_repetitions", "检索与场景重复次数不一致")):
        if retrieval_doc.get(field) != scenario_doc.get(field):
            issues.append(msg)
    return issues

def assertion_totals(rows: Sequence[tuple[str, Mapping[str, Any]]]) -> dict[str, Any]:
    totals: Counter[str] = Counter()
    missing: list[str] = []
    statuses: dict[str, str] = {}
    keys = ("expected", "observed", "passed", "failed", "binding_errors", "runner_errors")
    for scenario_id, row in rows:
        statuses[scenario_id] = row.get("status", "missing")
        for key in keys:
            totals[key] += row.get(key, 0)
        missing.extend(f"{scenario_id}/{item}" for item in row.get("missing_checkpoints", []))
    complete = totals["observed"] == totals["expected"] and not totals["binding_errors"] and not totals["runner_errors"] and not missing
    return {**dict(totals), "missing_checkpoints": missing, "statuses": statuses, "complete": complete, "passed_all": complete and totals["failed"] == 0}

def append_release_sections(
    lines: list[str], release: Mapping[str, Any], warnings: Sequence[str], *,
    heading: str = "## 发布门禁", note: str | None = None,
) -> list[str]:
    lines.extend(["", heading, ""])
    lines.extend([f"- {item}" for item in release["blocking_issues"]] or ["- 无阻塞项。"])
    if note:
        lines.extend(["", note])
    if warnings:
        lines.extend(["", "## 警告", "", *(f"- {item}" for item in warnings)])
    return lines

def release_payload(summary: Mapping[str, Any], /, **extra: Any) -> str:
    return json.dumps({
        "run_id": summary["run_id"],
        "scope": summary["scope"],
        "effective_release": summary["release"]["effective"],
        "blocking_issues": summary["release"]["blocking_issues"],
        **extra,
    }, ensure_ascii=False)

def parse_summary_args(
    argv: Sequence[str] | None, description: str, commands: Sequence[str],
    configure: Callable[[argparse.ArgumentParser, str], None],
) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in commands:
        configure(sub.add_parser(name), name)
    return parser.parse_args(argv)
