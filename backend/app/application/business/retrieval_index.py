import hashlib
import json
from dataclasses import make_dataclass
from pathlib import Path

from jsonschema import Draft202012Validator

from app.application.business import retrieval_text as rt
from app.application.business.catalog import DEFAULT_ACTIONS_PATH, Catalog

MANIFEST_VERSION = "action-fts-index-1"
CAPACITIES = {"id": 64, "text": 4096, **dict.fromkeys(rt.MAPPING_FIELDS, 128)}
DATASET = DEFAULT_ACTIONS_PATH.parent
SOURCE_PATHS = {
    "catalog": DEFAULT_ACTIONS_PATH,
    "published": rt.DEFAULT_SUPPLEMENTS_PATH,
    "mappings": rt.DEFAULT_MAPPINGS_PATH,
    "reviews": DATASET / "action-supplement-reviews.json",
    "candidates": rt.CANDIDATE_SUPPLEMENTS_PATH,
}


class IndexCompatibilityError(ValueError):
    pass


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise IndexCompatibilityError(message)


def _load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _load_corpus_cls(cls):
    catalog, hashes = Catalog.load(), {n: sha256(p) for n, p in SOURCE_PATHS.items()}
    exercises = catalog.all()
    ids = [i.id for i in exercises]
    require(bool(ids) and len(ids) == len(set(ids)) and all(isinstance(i, str) and i for i in ids), "目录 ID 数量或唯一性错误")
    docs = {n: _load_json(p) for n, p in SOURCE_PATHS.items() if n != "catalog"}
    for name, schema in (
        ("published", "action-supplements.schema.json"),
        ("candidates", "action-supplements.schema.json"),
        ("mappings", "action-field-mappings.schema.json"),
    ):
        Draft202012Validator(_load_json(DATASET / schema)).validate(docs[name])
    pub, mappings, reviews = docs["published"], docs["mappings"], docs["reviews"]
    decisions = [d for d in reviews["decisions"] if d["scope"] == "backend/dataset/action-supplements.candidates.json"]
    entries, candidates = rt.supplement_index(pub), rt.supplement_index(docs["candidates"])
    require(
        reviews["status"] == pub["review_status"] == "approved"
        and bool(reviews["reviewer"])
        and bool(reviews["reviewed_at"])
        and reviews["published_sha256"] == hashes["published"],
        "发布语料审阅校验失败",
    )
    require(len(decisions) == 1 and decisions[0]["conclusion"] == "approved" and decisions[0]["content_sha256"] == hashes["candidates"], "候选语料批准校验失败")
    require(all(d["catalog"]["sha256"] == hashes["catalog"] and d["catalog"]["count"] == len(ids) for d in (pub, mappings)), "语料目录哈希或数量不符")
    require(len(entries) == len(pub["entries"]) == len(ids) and len(candidates) == len(docs["candidates"]["entries"]) and set(entries) == set(candidates) == set(ids), "发布语料目录引用不符")
    require(all(set(mappings["fields"][f]) == {getattr(i, f) for i in exercises} for f in rt.MAPPING_FIELDS), "字段映射枚举不符")
    records = []
    for ex in exercises:
        e, c = entries[ex.id], candidates[ex.id]
        require(
            e["english_name"]["review_status"] == "approved"
            and all(a["review_status"] == "approved" for a in e["aliases"])
            and e["english_name"]["text"] == c["english_name"]["text"]
            and [a["text"] for a in e["aliases"]] == [a["text"] for a in c["aliases"]],
            "发布语料内容或审阅不符",
        )
        require(bool(text := rt.build_unified_text(ex, e, mappings)), "统一文本为空")
        records.append({"id": ex.id, "text": text, **{f: getattr(ex, f) for f in rt.MAPPING_FIELDS}})
    maxima = {f: max(len(r[f].encode("utf-8")) for r in records) for f in CAPACITIES}
    sources = {n: {"version": docs[n]["version"] if n != "catalog" else "sha256:" + hashes[n], "sha256": hashes[n]} for n in SOURCE_PATHS}
    require(all(maxima[f] <= CAPACITIES[f] for f in CAPACITIES) and all(sha256(p) == hashes[n] for n, p in SOURCE_PATHS.items()), "字段容量不足或载入期间语料发生变化")
    return cls(catalog, tuple(records), sources, maxima)


def _fts_manifest(self, schema_version: str, sqlite_version: str) -> dict:
    return {
        "manifest_version": MANIFEST_VERSION,
        "schema_version": schema_version,
        "sqlite_version": sqlite_version,
        "count": len(self.records),
        "sources": self.sources,
        "encoding_rule_version": rt.ENCODING_RULE_VERSION,
        "field_order": list(rt.FIELD_ORDER),
        "separator": rt.SEGMENT_SEPARATOR,
        "text_sha256": hashlib.sha256(json_text(self.records).encode("utf-8")).hexdigest(),
    }


RetrievalCorpus = make_dataclass(
    "RetrievalCorpus",
    [("catalog", Catalog), ("records", tuple[dict, ...]), ("sources", dict), ("maxima", dict[str, int])],
    frozen=True,
    namespace={
        "load": classmethod(_load_corpus_cls),
        "validate_sources": lambda self: require(
            all(sha256(p) == self.sources[n]["sha256"] for n, p in SOURCE_PATHS.items()),
            "检索语料快照已变化",
        ),
        "fts_manifest": _fts_manifest,
    },
)
