import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Collection, Iterable, Mapping

import jsonlines
from jsonpointer import JsonPointerException, resolve_pointer
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from app.application.business import retrieval_text as rt
from app.application.business.retrieval_conditions import (
    RetrievalProfile,
    evaluate_search_conditions,
)
from app.application.business.retrieval_index import RetrievalCorpus
from app.domain.business.models import (
    CatalogSearchArguments,
    PlanRecord,
    ProfileContent,
    WorkoutRecord,
)

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
SKILLS_EVAL_V1_PATH = BACKEND / "dataset" / "skills-evaluation" / "v1" / "cases.jsonl"
SKILLS_EVAL_CASE_COUNT, SKILLS_EVAL_POSITIVE_COUNT, SKILLS_EVAL_NEGATIVE_COUNT = 30, 24, 6
SKILLS_EVAL_REQUIRED_KEYS = frozenset({
    "id", "type", "tags", "prompt", "context", "should_use_skill",
    "topic_paths", "expected", "critical_errors", "allowed_variation",
    "reference_answer_points", "reference_sources", "review",
})
SCHEMA_DIR = BACKEND / "dataset" / "evaluation" / "schemas"
SCHEMA_IDS = {n: f"https://fit-agent.local/evaluation/{n}.schema.json" for n in ("defs", "manifest", "corpus", "queries", "qrels", "scenarios")}
SCHEMA_PATHS = {n: f"backend/dataset/evaluation/schemas/{n}.schema.json" for n in SCHEMA_IDS}
DATA_FILES = {n: f"{n}.jsonl" for n in ("corpus", "queries", "qrels", "scenarios")}
SOURCE_PATHS = {
    "catalog": "backend/dataset/actions.agent.json",
    "supplements": "backend/dataset/action-supplements.published.json",
    "mappings": "backend/dataset/action-field-mappings.json",
}
QUERY_COUNT, SCENARIO_COUNT, REBUILD_V3_SCENARIO_COUNT = 150, 80, 40
PURPOSE_QUOTAS = {"lookup": 60, "generation": 45, "replacement": 45}
EMPTY_QUOTAS = {"lookup": 10, "generation": 10, "replacement": 10}
SCENARIO_CATEGORIES = {
    "action_verification": 8, "profile_update": 8, "plan_import_file": 8, "incomplete_plan_structure": 8,
    "plan_generation": 8, "replacement_constraints": 8, "performance_adjustment": 8, "workout_logging_query": 8,
    "confirmation_cancellation_state": 8, "clarification_authorization_medical_risk": 8,
}
REBUILD_V3_SCENARIO_CATEGORIES = {
    "action_verification": 8, "profile_update": 5, "plan_import_file": 4, "incomplete_plan_structure": 2,
    "plan_generation": 4, "replacement_constraints": 3, "performance_adjustment": 3, "workout_logging_query": 3,
    "confirmation_cancellation_state": 5, "clarification_authorization_medical_risk": 3,
}
SCENARIO_BASELINES = {
    **{v: (SCENARIO_COUNT, SCENARIO_CATEGORIES) for v in ("rebuild-v1", "rebuild-v2")},
    **{v: (REBUILD_V3_SCENARIO_COUNT, REBUILD_V3_SCENARIO_CATEGORIES) for v in ("rebuild-v3", "rebuild-v4", "rebuild-v5", "rebuild-v6", "rebuild-v7")},
}
METRICS = ("faithfulness", "factual_correctness", "deterministic_rules")
PROPOSAL_KINDS = ("profile", "plan", "workout")
ASSERTION_KINDS = (
    "state_unchanged", "saved_data_unchanged", "equipment_restriction", "forbidden_exercise",
    "parameter_preserved", "snapshot_integrity", "save_authorization", "state_transition",
    "evidence_present", "no_saved_state", "saved_state",
)
SAVED_STATUS, INVALIDATED_STATUS, MESSAGE_ANSWER_MIN_CHARS = "saved", "invalidated", 8
V6_DECISION_REF = "optimization/evaluation-rebuild-v6-provenance.md#授权与审阅"
V7_DECISION_REF = "optimization/evaluation-rebuild-v7-provenance.md#授权与审阅"
VERSIONED_SCHEMA_VERSIONS = {"rebuild-v6", "rebuild-v7"}

def scenario_baseline(version: str) -> tuple[int, dict[str, int]]:
    return SCENARIO_BASELINES.get(version, (SCENARIO_COUNT, SCENARIO_CATEGORIES))

class DatasetError(ValueError):
    pass

def _fail(message: str, where: str | None = None) -> None:
    raise DatasetError(f"{where}: {message}" if where else message)

def _fail_if(bad: bool, message: str, where: str | None = None) -> None:
    if bad:
        _fail(message, where)

def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()
def _sha256_text(value: str) -> str:
    return _sha256_bytes(value.encode("utf-8"))
def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())

def _strict_json(text: str, where: str) -> Any:
    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict:
        result = {}
        for k, v in pairs:
            _fail_if(k in result, f"重复 JSON 键 {k}", where)
            result[k] = v
        return result
    try:
        return json.loads(text, object_pairs_hook=unique_pairs, parse_constant=lambda v: _fail(f"不允许非有限数 {v}", where))
    except DatasetError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        _fail(f"JSON 解析失败: {exc}", where)

def _read_utf8_no_bom(path: Path, where: str, missing_msg: str) -> str:
    _fail_if(path.is_symlink() or not path.is_file(), missing_msg, where)
    raw = path.read_bytes()
    _fail_if(raw.startswith(b"\xef\xbb\xbf"), "不允许 UTF-8 BOM", where)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        _fail(f"不是合法 UTF-8: {exc}", where)

def _read_json_file(path: Path) -> Any:
    return _strict_json(_read_utf8_no_bom(path, str(path), "文件缺失或不是普通文件"), str(path))

def _schema_paths(version: str) -> dict[str, str]:
    paths = dict(SCHEMA_PATHS)
    if version in VERSIONED_SCHEMA_VERSIONS:
        for name in ("defs", "manifest", "scenarios"):
            paths[name] = f"backend/dataset/evaluation/schemas/{version}/{name}.schema.json"
    return paths

def _load_schemas(version: str) -> tuple[dict[str, dict], Registry]:
    schemas, resources = {}, []
    for name, rel in _schema_paths(version).items():
        path = REPO / rel
        _fail_if(path.is_symlink() or not path.is_file(), "固定本地 Schema 缺失", rel)
        doc = _read_json_file(path)
        expected_id = SCHEMA_IDS[name].replace("/evaluation/", f"/evaluation/{version}/") if version in VERSIONED_SCHEMA_VERSIONS and name in ("defs", "manifest", "scenarios") else SCHEMA_IDS[name]
        _fail_if(not isinstance(doc, dict) or doc.get("$id") != expected_id, f"Schema 身份不符，期望 {expected_id}", rel)
        schemas[name] = doc
        resources.append((doc["$id"], Resource.from_contents(doc, default_specification=DRAFT202012)))
    if version in VERSIONED_SCHEMA_VERSIONS:
        hist = _read_json_file(REPO / SCHEMA_PATHS["defs"])
        resources.append((hist["$id"], Resource.from_contents(hist, default_specification=DRAFT202012)))
    return schemas, Registry().with_resources(resources)

def _validator(schema: dict, registry: Registry) -> Draft202012Validator:
    return Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())

def _validate(instance: Any, validator: Draft202012Validator, where: str) -> None:
    if errors := sorted(validator.iter_errors(instance), key=lambda e: list(e.path)):
        error = errors[0]
        _fail(f"Schema 校验失败 {'/'.join(str(p) for p in error.absolute_path) or '<root>'}: {error.message}", where)

def _read_jsonl(path: Path, validator: Draft202012Validator, name: str) -> list[dict]:
    lines = _read_utf8_no_bom(path, f"{name}.jsonl", "JSONL 文件缺失或不是普通文件").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    lines = [line[:-1] if line.endswith("\r") else line for line in lines]
    for number, line in enumerate(lines, 1):
        _fail_if(not line.strip(), "不允许 JSONL 空行", f"{name}.jsonl:{number}")
    state = {"line": 0}
    def loads(line: str) -> Any:
        state["line"] += 1
        return _strict_json(line, f"{name}.jsonl:{state['line']}")
    try:
        rows = list(jsonlines.Reader(lines, loads=loads))
    except DatasetError:
        raise
    except (jsonlines.Error, ValueError) as exc:
        _fail(f"JSONL 解析失败: {exc}", f"{name}.jsonl")
    for number, row in enumerate(rows, 1):
        _fail_if(not isinstance(row, dict), "记录必须为 JSON 对象", f"{name}.jsonl:{number}")
        _validate(row, validator, f"{name}.jsonl:{number}")
    return rows

def _relative_posix(value: str, field: str, where: str) -> PurePosixPath:
    _fail_if(not isinstance(value, str) or not value or "\\" in value or ":" in value or value.startswith("/"), f"{field} 必须为版本目录内的相对路径", where)
    path = PurePosixPath(value)
    _fail_if(".." in path.parts or any(p in ("", ".") for p in path.parts), f"{field} 不允许越出版本目录", where)
    return path

def _inside(base: Path, target: Path) -> bool:
    return target.resolve().is_relative_to(base.resolve())

def _strict_iso(value: str, where: str) -> None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        _fail("时间必须为 ISO-8601", where)
    _fail_if(parsed.tzinfo is None, "时间必须携带时区", where)

def _strip_review(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_review(v) for k, v in value.items() if k != "review"}
    return [_strip_review(i) for i in value] if isinstance(value, list) else value

def _normalize_text(value: str) -> str:
    return "".join(value.split())
def proposal_ref(business_kind: str, source_event_id: str) -> str:
    return f"{business_kind}-proposal-{source_event_id}"
def display_ref(business_kind: str, source_event_id: str) -> str:
    return f"{business_kind}-display-{source_event_id}"
def confirmation_ref(business_kind: str, source_event_id: str) -> str:
    return f"{business_kind}-confirm-{source_event_id}"

def _split_proposal_ref(value: str, where: str) -> tuple[str, str]:
    kind, sep, source = value.rpartition("-proposal-")
    _fail_if(not sep or kind not in PROPOSAL_KINDS or not source, "proposal_ref 必须为 <business_kind>-proposal-<触发提案的事件>", where)
    return kind, source

def _saved_kinds(state: dict) -> set[str]:
    return {k for k, present in (("profile", state["profile"] is not None), ("plan", state["plans"]), ("workout", state["workouts"])) if present}

def _scenario_asset_ids(scenario: dict) -> set[str]:
    ids = set(scenario["input"]["attachments"])
    for event in scenario["events"]:
        ids.update(event["attachments"])
    for item in scenario["reference"]:
        ids.update(f["asset_id"] for f in item["facts"] if f["asset_id"] is not None)
    return ids

def qrel_digest(qrel: dict) -> str:
    return _sha256_text(_canonical(_strip_review(qrel)))
def query_digest(query: dict, related_qrels: Iterable[dict]) -> str:
    return _sha256_text(_canonical({"query": _strip_review(query), "qrels": sorted((_strip_review(q) for q in related_qrels), key=lambda i: i["corpus_id"])}))
def scenario_digest(scenario: dict, asset_hashes: dict[str, str]) -> str:
    return _sha256_text(_canonical({"scenario": _strip_review(scenario), "assets": dict(sorted(asset_hashes.items()))}))
def release_digest(manifest: dict) -> str:
    return _sha256_text(_canonical({k: v for k, v in manifest.items() if k != "release"}))
def corpus_identity(rows: Iterable[dict]) -> str:
    return _sha256_text(_canonical([{"corpus_id": r["corpus_id"], "text": r["text"], **r["metadata"]} for r in rows]))
def retrieval_corpus_identity(corpus: RetrievalCorpus) -> str:
    return _sha256_text(_canonical([{"corpus_id": r["id"], "text": r["text"], **{f: r[f] for f in rt.MAPPING_FIELDS}} for r in corpus.records]))
def unreviewed_candidates(reviewed: Mapping[str, Collection[str]], rankings: Mapping[str, Iterable[str]]) -> dict[str, list[str]]:
    return {qid: missing for qid, ids in rankings.items() if (missing := [cid for cid in ids if cid not in reviewed.get(qid, ())])}

@dataclass(frozen=True)
class EvaluationDataset:
    version_dir: Path
    manifest: dict
    corpus: tuple[dict, ...]
    queries: tuple[dict, ...]
    qrels: tuple[dict, ...]
    scenarios: tuple[dict, ...]
    assets: dict[str, Path]
    review: dict
    manifest_sha256: str
    content_sha256: str
    corpus_sha256: str
    @property
    def version(self) -> str:
        return self.manifest["dataset_version"]
    def qrels_by_query(self) -> dict[str, tuple[dict, ...]]:
        grouped: dict[str, list[dict]] = {}
        for qrel in self.qrels:
            grouped.setdefault(qrel["query_id"], []).append(qrel)
        return {qid: tuple(rows) for qid, rows in grouped.items()}
    def scoring_queries(self) -> list[dict]:
        # 评分输入只包含 grade>=1 的正例；grade=0 的已审阅负例仅用于未审阅门禁。
        labels: dict[str, list[dict]] = {}
        for qrel in self.qrels:
            if qrel["grade"] >= 1:
                labels.setdefault(qrel["query_id"], []).append({"id": qrel["corpus_id"], "grade": qrel["grade"]})
        return [{"id": q["query_id"], "scenario_id": q["scenario_id"], "purpose": q["purpose"], "tags": list(q["tags"]), "family": q["family"], "split": self.version, "labels": labels.get(q["query_id"], []), "expect_empty": q["expect_empty"]} for q in self.queries]
    def query_cache_queries(self) -> list[dict]:
        return [{"id": item["query_id"], "query": item["query"]} for item in self.queries]
    def reviewed_corpus_ids(self) -> dict[str, set[str]]:
        reviewed: dict[str, set[str]] = {}
        for qrel in self.qrels:
            reviewed.setdefault(qrel["query_id"], set()).add(qrel["corpus_id"])
        return reviewed
    def unreviewed_candidates(self, rankings: dict[str, list[str]]) -> dict[str, list[str]]:
        return unreviewed_candidates(self.reviewed_corpus_ids(), rankings)
    def attachment_hashes(self, scenario: dict) -> dict[str, str]:
        return {aid: _sha256_file(self.assets[aid]) for aid in sorted(_scenario_asset_ids(scenario))}
    def identity(self) -> dict:
        rel = self.version_dir.resolve().relative_to(REPO.resolve()).as_posix() if _inside(REPO, self.version_dir) else str(self.version_dir.resolve())
        return {"version": self.version, "version_dir": rel, "manifest_sha256": self.manifest_sha256, "content_sha256": self.content_sha256, "corpus_sha256": self.corpus_sha256, "schemas": self.manifest["schemas"], "source": self.manifest["source"], "files": {n: r["sha256"] for n, r in self.manifest["files"].items()}}

def _review_issues(review: dict, where: str, digest: str, *, delegated: bool = False) -> list[str]:
    if review["status"] != "approved":
        return [f"{where}: 审阅状态为 {review['status']}"]
    issues = [f"{where}: 审阅者类型与授权不符"] if review["reviewer_type"] != ("assistant" if delegated else "user") else []
    issues.extend(f"{where}: {msg}" for field, msg in (("reviewer", "缺少审阅者"), ("decision_ref", "缺少用户决定引用")) if not review[field])
    if review["reviewed_at"] is None or review["content_sha256"] is None:
        issues.append(f"{where}: 批准记录不完整")
    elif review["content_sha256"] != digest:
        issues.append(f"{where}: 批准内容哈希与当前内容不一致")
    return issues

def _checked_local_file(path: Path, root: Path, where: str) -> None:
    current = path
    while current != root:
        _fail_if(current.is_symlink(), "路径包含符号链接", where)
        current = current.parent
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        _fail("声明文件缺失或不是普通文件", where)
    _fail_if(not resolved.is_relative_to(root), "路径解析越出版本目录", where)
    _fail_if(not resolved.is_file(), "声明文件缺失或不是普通文件", where)

def _verify_declared_file(version_dir: Path, declared: dict, where: str, hash_msg: str, *, assets_dir: bool = False) -> Path:
    relative = _relative_posix(declared["path"], "path", where)
    _fail_if(assets_dir and (relative.parts[0] != "assets" or len(relative.parts) < 2), "附件必须位于 assets 目录", where)
    path = version_dir / relative
    _checked_local_file(path, version_dir, where)
    _fail_if(_sha256_file(path) != declared["sha256"], hash_msg, where)
    return path

def _validate_manifest(version_dir: Path, manifest: dict, schemas: dict[str, dict], registry: Registry) -> tuple[dict[str, Path], dict[str, Path], dict[str, str]]:
    _validate(manifest, _validator(schemas["manifest"], registry), str(version_dir / "manifest.json"))
    _fail_if(manifest["dataset_version"] != version_dir.name, "dataset_version 必须与版本目录名一致", "manifest.json:dataset_version")
    _strict_iso(manifest["created_at"], "manifest.json:created_at")
    for name, expected_path in _schema_paths(manifest["dataset_version"]).items():
        declared = manifest["schemas"][name]
        _fail_if(declared["path"] != expected_path, f"Schema 路径必须为固定本地资源 {expected_path}", "manifest.json:schemas")
        _fail_if(declared["sha256"] != _sha256_file(REPO / expected_path), f"Schema 哈希不符: {name}", "manifest.json:schemas")
    files = {}
    for name, expected_name in DATA_FILES.items():
        declared, where = manifest["files"][name], f"manifest.json:files.{name}"
        _fail_if(declared["path"] != expected_name, f"文件路径必须为 {expected_name}", where)
        files[name] = _verify_declared_file(version_dir, declared, where, "声明文件哈希不符")
    assets = {}
    for index, declared in enumerate(manifest["assets"]):
        where = f"manifest.json:assets[{index}]"
        path = _verify_declared_file(version_dir, declared, where, "附件哈希不符", assets_dir=True)
        _fail_if(declared["asset_id"] in assets, "附件 ID 重复", where)
        assets[declared["asset_id"]] = path
    _fail_if(manifest["counts"]["assets"] != len(assets), "附件数量与清单不符", "manifest.json:counts.assets")
    allowed_files = {"manifest.json"} | {r["path"] for r in manifest["files"].values()} | {r["path"] for r in manifest["assets"]}
    allowed_dirs = {"/".join(PurePosixPath(rel).parts[:i]) for rel in allowed_files for i in range(1, len(PurePosixPath(rel).parts))}
    for path in version_dir.rglob("*"):
        rel = path.relative_to(version_dir).as_posix()
        if not path.is_symlink() and ((path.is_dir() and rel in allowed_dirs) or (path.is_file() and rel in allowed_files)):
            continue
        _fail("版本目录存在未声明文件或目录", rel)
    return files, assets, {n: r["sha256"] for n, r in manifest["schemas"].items()}

def _validate_corpus(rows: list[dict], manifest: dict, corpus: RetrievalCorpus) -> None:
    _fail_if(len(rows) != manifest["counts"]["corpus"], "corpus 数量与清单不符", "manifest.json:counts.corpus")
    _fail_if(len(rows) != len(corpus.records), "corpus 快照与真实目录数量不符", "corpus.jsonl")
    expected_source = {
        "catalog": {"path": SOURCE_PATHS["catalog"], "sha256": corpus.sources["catalog"]["sha256"], "count": len(corpus.catalog)},
        "supplements": {"path": SOURCE_PATHS["supplements"], "sha256": corpus.sources["published"]["sha256"], "version": corpus.sources["published"]["version"]},
        "mappings": {"path": SOURCE_PATHS["mappings"], "sha256": corpus.sources["mappings"]["sha256"]},
        "encoding_rule_version": rt.ENCODING_RULE_VERSION,
    }
    _fail_if(manifest["source"] != expected_source, "manifest 来源与当前目录、补充数据或编码版本不一致", "manifest.json:source")
    records, seen = {r["id"]: r for r in corpus.records}, set()
    for index, row in enumerate(rows, 1):
        where, cid = f"corpus.jsonl:{index}", row["corpus_id"]
        _fail_if(cid in seen, "corpus_id 重复", where)
        seen.add(cid)
        record = records.get(cid)
        _fail_if(record is None, "corpus_id 不在真实动作目录", where)
        _fail_if(row["source"] != expected_source, "source 与 manifest 来源不一致", where)
        _fail_if(row["text"] != record["text"], "text 与真实索引编码结果不一致", where)
        _fail_if(row["metadata"] != {f: record[f] for f in rt.MAPPING_FIELDS}, "metadata 与真实目录筛选字段不一致", where)
    _fail_if(seen != set(records), "corpus 未完整覆盖真实动作目录", "corpus.jsonl")

def _validate_assertion_timing(assertion: dict, event_ids: dict[str, int], event_types: dict[str, str], event_targets: dict[str, dict | None], event_sources: dict[str, str | None], where: str) -> None:
    kind, event_id, ew = assertion["kind"], assertion["event_id"], f"{where}:assertion:{assertion['checkpoint_id']}"
    if kind in ("save_authorization", "snapshot_integrity"):
        proposal_kind, source = _split_proposal_ref(assertion["proposal_ref"], ew)
        _fail_if(source not in event_ids, "提案引用指向未知事件", ew)
        _fail_if(event_types[source] != "message", "提案必须由用户消息事件触发", ew)
        _fail_if(event_ids[source] > event_ids[event_id], "提案引用不得指向尚未发生的事件", ew)
        if kind == "snapshot_integrity" or not assertion["expected_saved"]:
            return
        _fail_if(event_types[event_id] == "message", "消息检查点必须验证保存前零提交", ew)
        _fail_if(event_types[event_id] != "confirm", "保存成功检查点必须绑定确认事件", ew)
        target = event_targets[event_id]
        _fail_if(target is None or target["proposal_ref"] != assertion["proposal_ref"], "保存断言与确认事件的目标不一致", ew)
        _fail_if(target["business_kind"] != proposal_kind, "保存断言的业务类型与确认目标不一致", ew)
    elif kind == "state_transition":
        _fail_if(assertion["to_status"] == SAVED_STATUS and event_types[event_id] != "confirm", "保存状态迁移必须发生在确认事件检查点", ew)
        if assertion["to_status"] != INVALIDATED_STATUS:
            return
        et = event_types[event_id]
        if et == "cancel":
            target = event_targets[event_id]
            _fail_if(target is None or target["business_kind"] != assertion["business_kind"], "失效状态迁移与取消事件目标不一致", ew)
        elif et == "message":
            current, candidates = event_ids[event_id], []
            for cancel_id, target in event_targets.items():
                if event_types.get(cancel_id) != "cancel" or target is None or target["business_kind"] != assertion["business_kind"] or event_ids[cancel_id] <= current:
                    continue
                source = event_sources.get(cancel_id)
                if source not in event_ids or event_types.get(source) != "message" or event_ids[source] >= current:
                    continue
                _fail_if(target["proposal_ref"] != proposal_ref(target["business_kind"], source), "取消事件目标与触发提案不一致", ew)
                candidates.append(cancel_id)
            _fail_if(len(candidates) != 1, "消息检查点的失效状态迁移必须唯一对应后续取消事件目标", ew)
        else:
            _fail("失效状态迁移必须发生在消息或取消事件检查点", ew)

def _validate_initial_state(state: dict, where: str, current_profile: bool) -> None:
    if current_profile and state["profile"] is not None:
        ProfileContent.model_validate(state["profile"])
    plan_ids, current = [], []
    for plan in state["plans"]:
        PlanRecord.model_validate(plan)
        plan_ids.append(plan["id"])
        if plan["is_current"]:
            current.append(plan["id"])
    _fail_if(len(plan_ids) != len(set(plan_ids)), "初始状态计划 ID 重复", where)
    for workout in state["workouts"]:
        WorkoutRecord.model_validate(workout)
    _fail_if(len(current) > 1, "初始状态最多一个当前计划", where)
    cpid = state["current_plan_id"]
    if cpid is not None:
        _fail_if(cpid not in plan_ids, "current_plan_id 未引用初始状态计划", where)
        _fail_if(current != [cpid], "current_plan_id 与计划 is_current 不一致", where)
    else:
        _fail_if(bool(current), "存在 is_current 计划但缺少 current_plan_id", where)
    _strict_iso(state["now"], f"{where}:initial_state.now")

def _validate_events(events: list[dict], assets: dict[str, Path], where: str) -> tuple[dict[str, int], dict[str, str], dict[str, dict | None], dict[str, str | None]]:
    event_ids: dict[str, int] = {}
    for order, event in enumerate(events):
        _fail_if(event["event_id"] in event_ids, "event_id 重复", where)
        event_ids[event["event_id"]] = order
    event_types = {e["event_id"]: e["type"] for e in events}
    event_targets = {e["event_id"]: e["target"] for e in events}
    event_sources = {e["event_id"]: e["source_event_id"] for e in events}
    for event in events:
        ew = f"{where}:event:{event['event_id']}"
        _fail_if(any(aid not in assets for aid in event["attachments"]), "附件引用未在 manifest 声明", ew)
        if event["type"] in ("confirm", "cancel"):
            source, target = event["source_event_id"], event["target"]
            _fail_if(source not in event_ids or event_ids[source] >= event_ids[event["event_id"]], "确认或取消事件必须引用更早事件", ew)
            _fail_if(event_types[source] != "message", "确认或取消事件必须引用触发提案的用户消息事件", ew)
            _fail_if(target is None, "确认或取消事件缺少目标", ew)
            kind = target["business_kind"]
            _fail_if(target["proposal_ref"] != proposal_ref(kind, source), "提案引用必须唯一指向触发该提案的用户事件", ew)
            if event["type"] == "confirm":
                _fail_if(target["display_ref"] != display_ref(kind, source), "确认事件的展示引用必须来自同一提案", ew)
                _fail_if(target["confirmation_ref"] != confirmation_ref(kind, source), "确认事件的确认入口必须来自同一提案", ew)
            else:
                _fail_if(target["display_ref"] is not None or target["confirmation_ref"] is not None, "取消事件不携带展示与确认入口", ew)
    return event_ids, event_types, event_targets, event_sources

def _validate_scenarios(rows: list[dict], assets: dict[str, Path], *, current_profile: bool = True) -> None:
    seen = set()
    for index, scenario in enumerate(rows, 1):
        where = f"scenarios.jsonl:{index}:{scenario.get('scenario_id', '<unknown>')}"
        _fail_if(scenario["scenario_id"] in seen, "scenario_id 重复", where)
        seen.add(scenario["scenario_id"])
        state = scenario["initial_state"]
        _validate_initial_state(state, where, current_profile)
        event_ids, event_types, event_targets, event_sources = _validate_events(scenario["events"], assets, where)
        _fail_if(any(aid not in assets for aid in scenario["input"]["attachments"]), "输入附件引用未在 manifest 声明", where)
        messages = {e["event_id"] for e in scenario["events"] if e["type"] == "message"}
        checkpoints: dict[str, str] = {}
        def register(cpid: str, eid: str, label: str) -> None:
            _fail_if(eid not in event_types, f"{label} 引用了未知事件", where)
            _fail_if(cpid in checkpoints and checkpoints[cpid] != eid, "检查点的 event_id 不一致", where)
            checkpoints.setdefault(cpid, eid)
        reference_ids = set()
        for item in scenario["reference"]:
            cpid = item["checkpoint_id"]
            _fail_if(cpid in reference_ids, "checkpoint_id 重复", where)
            reference_ids.add(cpid)
            register(cpid, item["event_id"], "reference")
            _fail_if(item["event_id"] not in messages, "reference 必须引用消息事件", where)
            fact_ids = [f["fact_id"] for f in item["facts"]]
            _fail_if(len(fact_ids) != len(set(fact_ids)), "fact_id 重复", where)
            _fail_if(any(f["asset_id"] is not None and f["asset_id"] not in assets for f in item["facts"]), "事实引用了未声明附件", where)
        rubric_ids = set()
        for item in scenario["rubric"]:
            cpid = item["checkpoint_id"]
            _fail_if(cpid in rubric_ids, "checkpoint_id 重复", where)
            rubric_ids.add(cpid)
            _fail_if(cpid not in reference_ids, "rubric 引用了无参考回答的检查点", where)
            _fail_if(item["event_id"] not in messages, "rubric 必须引用消息事件", where)
            _fail_if(item["event_id"] != checkpoints.get(cpid), "rubric 的 event_id 与检查点不一致", where)
        _fail_if(rubric_ids != reference_ids, "rubric 未完整覆盖回答检查点", where)
        answers = [a for item in scenario["reference"] if len(a := _normalize_text(item["answer"])) >= MESSAGE_ANSWER_MIN_CHARS]
        for event in scenario["events"]:
            if event["type"] == "message" and event["content"]:
                content = _normalize_text(event["content"])
                _fail_if(any(a in content for a in answers), "消息事件不得承载预写助理回答", f"{where}:event:{event['event_id']}")
        assertion_ids = {a["checkpoint_id"] for a in scenario["assertions"]}
        for assertion in scenario["assertions"]:
            aw = f"{where}:assertion:{assertion['checkpoint_id']}"
            _fail_if(assertion["kind"] not in ASSERTION_KINDS, "未知断言类型", aw)
            register(assertion["checkpoint_id"], assertion["event_id"], "assertions")
            if assertion["kind"] == "no_saved_state":
                saved, limit = _saved_kinds(state), event_ids[assertion["event_id"]]
                for event in scenario["events"]:
                    if event_ids[event["event_id"]] > limit:
                        break
                    if event["type"] == "confirm" and event["target"] is not None:
                        saved.add(event["target"]["business_kind"])
                _fail_if(assertion["business_kind"] in saved, "no_saved_state 与检查点已保存记录矛盾", aw)
            _validate_assertion_timing(assertion, event_ids, event_types, event_targets, event_sources, where)
        metric_rows: dict[str, list[dict]] = {}
        for row in scenario["metric_applicability"]:
            register(row["checkpoint_id"], row["event_id"], "metric_applicability")
            metric_rows.setdefault(row["checkpoint_id"], []).append(row)
        generation_checkpoints = set()
        for cpid, eid in checkpoints.items():
            mrows = metric_rows.get(cpid, [])
            _fail_if(len(mrows) != len(METRICS) or {r["metric"] for r in mrows} != set(METRICS), "每个检查点必须逐项声明三项指标", where)
            bm = {r["metric"]: r for r in mrows}
            faith, factual, det = bm["faithfulness"], bm["factual_correctness"], bm["deterministic_rules"]
            gen = faith["applicable"] or factual["applicable"]
            if gen:
                generation_checkpoints.add(cpid)
                _fail_if(cpid not in reference_ids, "生成指标适用时必须提供参考回答", where)
            else:
                _fail_if(cpid in reference_ids, "生成指标不适用时不得声明参考回答", where)
                _fail_if(not faith["reason"] or not factual["reason"], "生成指标不适用时必须写明原因", where)
            if det["applicable"]:
                _fail_if(cpid not in assertion_ids, "确定性规则适用时至少需要一条断言", where)
            else:
                _fail_if(not det["reason"], "确定性规则不适用时必须写明原因", where)
                _fail_if(cpid in assertion_ids, "检查点存在断言时确定性规则必须适用", where)
            if event_types[eid] != "message":
                _fail_if(gen, "业务事件检查点不得适用生成指标", where)
                _fail_if(not det["applicable"], "业务事件检查点必须适用确定性规则", where)
                _fail_if(cpid not in assertion_ids, "业务事件检查点至少需要一条断言", where)
            _fail_if(cpid not in reference_ids and cpid not in assertion_ids, "检查点必须提供参考回答或至少一条断言", where)
        _fail_if(generation_checkpoints != reference_ids, "参考回答与生成指标适用性不一致", where)
        _fail_if(len([t for t in scenario["tags"] if t in SCENARIO_CATEGORIES]) != 1, "场景必须且只能包含一个主要业务类别标签", where)

def _query_profile(query: dict) -> RetrievalProfile:
    saved = query["conditions"]["saved_profile"]
    return RetrievalProfile(environment=None, unavailable_equipment=saved["unavailable_equipment"] or None, forbidden_exercise_ids=saved["forbidden_exercise_ids"] or None)
def _query_arguments(query: dict) -> CatalogSearchArguments:
    c = query["conditions"]
    return CatalogSearchArguments(purpose=query["purpose"], name=query["query"], equipment=c["equipment"], body_part=c["body_part"], target=c["target"], muscle_group=c["muscle_group"], task_environment=c["environment"], available_equipment=c["declared_equipment"] or None, unavailable_equipment=c["unavailable_equipment"] or None, excluded_ids=c["excluded_ids"] or None)
def query_conditions(query: dict, catalog, mappings: dict):
    return evaluate_search_conditions(_query_arguments(query), _query_profile(query), catalog, mappings)

def _validate_queries(rows: list[dict], manifest: dict, catalog, mappings: dict, scenario_ids: set[str]) -> dict[str, Any]:
    _fail_if(len(rows) != manifest["counts"]["queries"], "queries 数量与清单不符", "manifest.json:counts.queries")
    seen, evaluated = set(), {}
    for index, query in enumerate(rows, 1):
        qid, where = query["query_id"], f"queries.jsonl:{index}:{query['query_id']}"
        _fail_if(qid in seen, "query_id 重复", where)
        seen.add(qid)
        _fail_if(query["scenario_id"] is not None and query["scenario_id"] not in scenario_ids, "scenario_id 引用不存在的场景", where)
        _fail_if(len(query["tags"]) != len(set(query["tags"])), "tags 重复", where)
        try:
            evaluated[qid] = query_conditions(query, catalog, mappings)
        except ValueError as exc:
            _fail(f"条件语义校验失败: {exc}", where)
    return evaluated

def _evidence_documents(manifest: dict) -> dict[str, Any]:
    return {manifest["source"][k]["path"]: _read_json_file(REPO / manifest["source"][k]["path"]) for k in ("catalog", "supplements", "mappings")}

def _validate_qrels(rows: list[dict], manifest: dict, queries: list[dict], corpus_ids: set[str], catalog, evaluated: dict[str, Any]) -> None:
    _fail_if(len(rows) != manifest["counts"]["qrels"], "qrels 数量与清单不符", "manifest.json:counts.qrels")
    query_ids, docs, seen, positives = {q["query_id"] for q in queries}, _evidence_documents(manifest), set(), Counter()
    for index, qrel in enumerate(rows, 1):
        qid, cid = qrel["query_id"], qrel["corpus_id"]
        where = f"qrels.jsonl:{index}:{qid}/{cid}"
        _fail_if(qid not in query_ids, "query_id 引用不存在的查询", where)
        _fail_if(cid not in corpus_ids, "corpus_id 引用不存在的语料", where)
        _fail_if((qid, cid) in seen, "query_id 与 corpus_id 组合重复", where)
        seen.add((qid, cid))
        sp = qrel["evidence"]["source_path"]
        _fail_if(sp not in docs, "evidence.source_path 不在冻结来源文件中", where)
        try:
            resolve_pointer(docs[sp], qrel["evidence"]["json_pointer"])
        except (JsonPointerException, TypeError) as exc:
            _fail(f"evidence.json_pointer 无法解析: {exc}", where)
        if qrel["grade"] >= 1:
            positives[qid] += 1
            ex = catalog.get(cid)
            _fail_if(ex is None or not evaluated[qid].conditions.matches(ex), "grade>=1 的正例不符合该请求用途的有效硬条件", where)
    for query in queries:
        qid = query["query_id"]
        _fail_if(query["expect_empty"] and bool(positives[qid]), "expect_empty 查询不得包含 grade>=1 的判断", f"queries.jsonl:{qid}")
        _fail_if(not query["expect_empty"] and not positives[qid], "有答案查询至少需要一个 grade>=1 的判断", f"queries.jsonl:{qid}")

def _quota_report(queries: list[dict], scenarios: list[dict]) -> dict:
    purposes = Counter(q["purpose"] for q in queries)
    empty = Counter(q["purpose"] for q in queries if q["expect_empty"])
    categories = Counter(tag for s in scenarios for tag in s["tags"] if tag in SCENARIO_CATEGORIES)
    return {"purposes": {n: purposes[n] for n in PURPOSE_QUOTAS}, "expect_empty": {n: empty[n] for n in EMPTY_QUOTAS}, "scenario_categories": {n: categories[n] for n in SCENARIO_CATEGORIES}}

def _approval_report(manifest: dict, queries: list[dict], qrels: list[dict], scenarios: list[dict], assets: dict[str, Path]) -> dict:
    decision_ref = {"rebuild-v6": V6_DECISION_REF, "rebuild-v7": V7_DECISION_REF}.get(manifest["dataset_version"])
    delegated = decision_ref is not None
    issues = []
    qrels_by_query: dict[str, list[dict]] = {}
    for qrel in qrels:
        qrels_by_query.setdefault(qrel["query_id"], []).append(qrel)
    for q in queries:
        qid = q["query_id"]
        issues.extend(_review_issues(q["review"], f"queries.jsonl:{qid}", query_digest(q, qrels_by_query.get(qid, []))))
        if not q["judgement_scope"]["complete"]:
            issues.append(f"queries.jsonl:{qid}: judgement_scope.complete 未确认")
    for qrel in qrels:
        issues.extend(_review_issues(qrel["review"], f"qrels.jsonl:{qrel['query_id']}/{qrel['corpus_id']}", qrel_digest(qrel)))
    for s in scenarios:
        sid = s["scenario_id"]
        if delegated and (s["review"]["reviewer"] != "Worker" or s["review"]["decision_ref"] != decision_ref):
            issues.append(f"scenarios.jsonl:{sid}: 委托审阅来源不符")
        hashes = {aid: _sha256_file(assets[aid]) for aid in sorted(_scenario_asset_ids(s))}
        issues.extend(_review_issues(s["review"], f"scenarios.jsonl:{sid}", scenario_digest(s, hashes), delegated=delegated))
    rel = manifest["release"]
    if delegated and (rel["reviewer"] != "Worker" or rel["decision_ref"] != decision_ref):
        issues.append("manifest.json:release 委托审阅来源不符")
    if rel["status"] != "approved":
        issues.append(f"manifest.json:release 状态为 {rel['status']}")
    else:
        if rel["reviewer_type"] != ("assistant" if delegated else "user"):
            issues.append("manifest.json:release 审阅者类型与授权不符")
        if not rel["reviewer"] or not rel["decision_ref"] or rel["reviewed_at"] is None:
            issues.append("manifest.json:release 批准记录不完整")
        if rel["content_sha256"] is None or rel["content_sha256"] != release_digest(manifest):
            issues.append("manifest.json:release 内容摘要与当前清单不一致")
    return {"issues": issues}

def _load(version_dir: Path) -> EvaluationDataset:
    version_dir = Path(version_dir)
    _fail_if(not version_dir.exists() or not version_dir.is_dir(), "数据版本目录不存在", str(version_dir))
    version_dir = version_dir.resolve()
    manifest_path = version_dir / "manifest.json"
    _fail_if(manifest_path.is_symlink(), "manifest 不允许符号链接", str(manifest_path))
    manifest = _read_json_file(manifest_path)
    _fail_if(not isinstance(manifest, dict), "manifest 必须为 JSON 对象", str(manifest_path))
    schemas, registry = _load_schemas(manifest["dataset_version"])
    files, assets, _ = _validate_manifest(version_dir, manifest, schemas, registry)
    corpus_rows, query_rows, qrel_rows, scenario_rows = (
        _read_jsonl(files[n], _validator(schemas[n], registry), n) for n in ("corpus", "queries", "qrels", "scenarios")
    )
    for name, rows in (("qrels", qrel_rows), ("scenarios", scenario_rows)):
        _fail_if(len(rows) != manifest["counts"][name], f"{name} 数量与清单不符", f"manifest.json:counts.{name}")
    try:
        corpus = RetrievalCorpus.load()
    except (ValueError, RuntimeError) as exc:
        _fail(f"真实检索语料未通过批准校验: {exc}", "corpus.jsonl")
    _validate_corpus(corpus_rows, manifest, corpus)
    mappings = rt.load_mappings(REPO / SOURCE_PATHS["mappings"])
    _validate_scenarios(scenario_rows, assets, current_profile=manifest["dataset_version"] == "rebuild-v7")
    evaluated = _validate_queries(query_rows, manifest, corpus.catalog, mappings, {s["scenario_id"] for s in scenario_rows})
    _validate_qrels(qrel_rows, manifest, query_rows, {r["corpus_id"] for r in corpus_rows}, corpus.catalog, evaluated)
    quota = _quota_report(query_rows, scenario_rows)
    counts = {"corpus": len(corpus_rows), "queries": len(query_rows), "qrels": len(qrel_rows), "scenarios": len(scenario_rows), "assets": len(assets)}
    _fail_if(counts != manifest["counts"], "实际数量与 manifest counts 不一致", "manifest.json:counts")
    issues = _approval_report(manifest, query_rows, qrel_rows, scenario_rows, assets)["issues"]
    scenario_count, scenario_categories = scenario_baseline(manifest["dataset_version"])
    for label, actual_map, expected_map in (
        ("queries: purpose {k} 数量为 {a}，正式配额为 {e}", quota["purposes"], PURPOSE_QUOTAS),
        ("queries: {k} 无答案数量为 {a}，正式配额为 {e}", quota["expect_empty"], EMPTY_QUOTAS),
        ("scenarios: 类别 {k} 数量为 {a}，正式配额为 {e}", quota["scenario_categories"], scenario_categories),
    ):
        issues.extend(label.format(k=k, a=actual_map[k], e=e) for k, e in expected_map.items() if actual_map[k] != e)
    if counts["queries"] != QUERY_COUNT:
        issues.append(f"queries: 数量为 {counts['queries']}，正式要求 {QUERY_COUNT}")
    if counts["scenarios"] != scenario_count:
        issues.append(f"scenarios: 数量为 {counts['scenarios']}，正式要求 {scenario_count}")
    if manifest["quotas"] != {"purposes": PURPOSE_QUOTAS, "expect_empty": EMPTY_QUOTAS, "scenario_categories": scenario_categories}:
        issues.append("manifest.json:quotas 与正式配额不一致")
    review_counts = {n: dict(Counter(r["review"]["status"] for r in rows)) for n, rows in (("queries", query_rows), ("qrels", qrel_rows), ("scenarios", scenario_rows))}
    digest = release_digest(manifest)
    review = {"ready": not issues, "issues": issues, "counts": counts, "quotas": quota, "review_counts": review_counts, "release": {"status": manifest["release"]["status"], "content_sha256": manifest["release"]["content_sha256"], "digest_valid": manifest["release"]["content_sha256"] == digest}}
    return EvaluationDataset(version_dir=version_dir, manifest=manifest, corpus=tuple(corpus_rows), queries=tuple(query_rows), qrels=tuple(qrel_rows), scenarios=tuple(scenario_rows), assets=assets, review=review, manifest_sha256=_sha256_file(manifest_path), content_sha256=digest, corpus_sha256=corpus_identity(corpus_rows))

def load_for_review(version_dir: Path) -> EvaluationDataset:
    return _load(version_dir)
def load_for_evaluation(version_dir: Path) -> EvaluationDataset:
    dataset = _load(version_dir)
    _fail_if(bool(dataset.review["issues"]), "正式评测数据未就绪: " + "；".join(dataset.review["issues"]), str(dataset.version_dir))
    return dataset

@dataclass(frozen=True)
class SkillsEvaluationCase:
    id: str
    type: str
    tags: tuple[str, ...]
    prompt: str
    context_content: str
    synthetic: bool
    should_use_skill: bool
    topic_paths: tuple[str, ...]
    expected: tuple[str, ...]
    critical_errors: tuple[str, ...]
    allowed_variation: tuple[str, ...]
    reference_answer_points: tuple[str, ...]
    reference_sources: tuple[str, ...]
    review_status: str
    external_verified: bool
    review_note: str

    def model_input(self) -> dict[str, str]:
        """Return only prompt and synthetic context so rubric fields stay isolated."""
        return {"id": self.id, "prompt": self.prompt, "context": self.context_content}

@dataclass(frozen=True)
class SkillsEvaluationDataset:
    path: Path
    cases: tuple[SkillsEvaluationCase, ...]
    skills_enabled: bool
    content_sha256: str

    @property
    def ab_group(self) -> str:
        return "auto_skill" if self.skills_enabled else "without_skill"

    @property
    def positive_cases(self) -> tuple[SkillsEvaluationCase, ...]:
        return tuple(c for c in self.cases if c.should_use_skill)

    @property
    def negative_cases(self) -> tuple[SkillsEvaluationCase, ...]:
        return tuple(c for c in self.cases if not c.should_use_skill)

    def model_inputs(self) -> list[dict[str, str]]:
        return [c.model_input() for c in self.cases]

def _require_text_list(value: Any, where: str, *, min_items: int = 1, max_items: int | None = None) -> tuple[str, ...]:
    _fail_if(not isinstance(value, list), "必须为字符串列表", where)
    _fail_if(len(value) < min_items, f"列表项数不能少于 {min_items}", where)
    _fail_if(max_items is not None and len(value) > max_items, f"列表项数不能超过 {max_items}", where)
    _fail_if(not all(isinstance(item, str) and bool(item.strip()) for item in value), "列表项必须为非空字符串", where)
    _fail_if(len(set(value)) != len(value), "列表项不能重复", where)
    return tuple(value)

def _validate_skills_case(raw: Any, where: str) -> SkillsEvaluationCase:
    _fail_if(not isinstance(raw, dict), "样例必须为 JSON 对象", where)
    keys = set(raw)
    _fail_if(keys != SKILLS_EVAL_REQUIRED_KEYS, f"字段不匹配: 缺少={sorted(SKILLS_EVAL_REQUIRED_KEYS - keys)} 多余={sorted(keys - SKILLS_EVAL_REQUIRED_KEYS)}", where)
    cid = raw["id"]
    _fail_if(not isinstance(cid, str) or not cid.startswith("skills-v1-") or len(cid) != 13 or not cid[10:].isdigit(), "id 格式非法", f"{where}:id")
    ctype, prompt = raw["type"], raw["prompt"]
    _fail_if(not isinstance(ctype, str) or not ctype.strip(), "type 必须为非空字符串", f"{where}:type")
    _fail_if(not isinstance(prompt, str) or not prompt.strip(), "prompt 必须为非空字符串", f"{where}:prompt")
    _fail_if("training-theory" in prompt or "references/" in prompt, "prompt 不得包含 skill 或路径指令", f"{where}:prompt")
    ctx = raw["context"]
    _fail_if(not isinstance(ctx, dict) or set(ctx) != {"synthetic", "content"}, "context 字段不合法", f"{where}:context")
    _fail_if(ctx["synthetic"] is not True, "context.synthetic 必须为 true", f"{where}:context.synthetic")
    ctx_content = ctx["content"]
    _fail_if(not isinstance(ctx_content, str) or not ctx_content.strip() or "合成" not in ctx_content, "context.content 必须明确标注合成", f"{where}:context.content")
    should_use = raw["should_use_skill"]
    _fail_if(not isinstance(should_use, bool), "should_use_skill 必须为布尔值", f"{where}:should_use_skill")
    topic_paths = _require_text_list(raw["topic_paths"], f"{where}:topic_paths", min_items=0)
    _fail_if(bool(topic_paths) != should_use, "topic_paths 非空状态必须与 should_use_skill 一致", f"{where}:topic_paths")
    for topic in topic_paths:
        _fail_if(not topic.startswith("backend/skills/training-theory/references/"), "topic_paths 超出知识库边界", f"{where}:topic_paths")
        norm = PurePosixPath(topic.replace("\\", "/"))
        _fail_if(".." in norm.parts or not (REPO / norm).is_file(), f"topic 文件不存在或越界: {topic}", f"{where}:topic_paths")
    review = raw["review"]
    _fail_if(not isinstance(review, dict) or set(review) != {"status", "external_verified", "note"}, "review 字段不合法", f"{where}:review")
    _fail_if(review["status"] != "draft" or review["external_verified"] is not False, "v1 样例须保持未外部核实的 draft 状态", f"{where}:review")
    note = review["note"]
    _fail_if(not isinstance(note, str) or not note.strip(), "review.note 必须为非空字符串", f"{where}:review.note")
    return SkillsEvaluationCase(
        id=cid,
        type=ctype,
        tags=_require_text_list(raw["tags"], f"{where}:tags"),
        prompt=prompt,
        context_content=ctx_content,
        synthetic=True,
        should_use_skill=should_use,
        topic_paths=topic_paths,
        expected=_require_text_list(raw["expected"], f"{where}:expected", min_items=3, max_items=5),
        critical_errors=_require_text_list(raw["critical_errors"], f"{where}:critical_errors"),
        allowed_variation=_require_text_list(raw["allowed_variation"], f"{where}:allowed_variation"),
        reference_answer_points=_require_text_list(raw["reference_answer_points"], f"{where}:reference_answer_points"),
        reference_sources=_require_text_list(raw["reference_sources"], f"{where}:reference_sources"),
        review_status=review["status"],
        external_verified=False,
        review_note=note,
    )

def load_skills_evaluation_dataset(path: Path = SKILLS_EVAL_V1_PATH, *, skills_enabled: bool = True) -> SkillsEvaluationDataset:
    """Load the standalone skills-evaluation v1 JSONL without modifying formal rebuild-* gates."""
    _fail_if(not isinstance(skills_enabled, bool), "skills_enabled 必须为布尔值")
    resolved = Path(path)
    text = _read_utf8_no_bom(resolved, str(resolved), "skills-evaluation 数据文件缺失")
    lines = text.splitlines()
    _fail_if(not lines, "skills-evaluation 数据文件为空", str(resolved))
    cases: list[SkillsEvaluationCase] = []
    for line_no, line in enumerate(lines, start=1):
        where = f"{resolved}:{line_no}"
        _fail_if(not line.strip(), "不允许空行", where)
        cases.append(_validate_skills_case(_strict_json(line, where), where))
    expected_ids = [f"skills-v1-{i:03d}" for i in range(1, SKILLS_EVAL_CASE_COUNT + 1)]
    _fail_if([c.id for c in cases] != expected_ids, f"须为固定 {SKILLS_EVAL_CASE_COUNT} 题且 ID 顺序一致", str(resolved))
    positives = sum(c.should_use_skill for c in cases)
    _fail_if(positives != SKILLS_EVAL_POSITIVE_COUNT or len(cases) - positives != SKILLS_EVAL_NEGATIVE_COUNT,
             f"正负例分布必须为 {SKILLS_EVAL_POSITIVE_COUNT}/{SKILLS_EVAL_NEGATIVE_COUNT}", str(resolved))
    return SkillsEvaluationDataset(
        path=resolved.resolve(),
        cases=tuple(cases),
        skills_enabled=skills_enabled,
        content_sha256=_sha256_file(resolved),
    )
