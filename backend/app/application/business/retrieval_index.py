import asyncio
import hashlib
import json
import math
import os
import time
from dataclasses import asdict, make_dataclass
from pathlib import Path
from uuid import uuid4

import pymilvus
from jsonschema import Draft202012Validator
from pymilvus import DataType, Function, FunctionType, MilvusClient

from app.application.business import retrieval_text as rt
from app.application.business.catalog import DEFAULT_ACTIONS_PATH, Catalog
from app.application.business.retrieval_embedding import MAX_BATCH_SIZE, EmbeddingClient

PUBLISHED_ALIAS, BUILD_PREFIX = "fit_agent_actions_current", "fit_agent_actions_build_"
MANIFEST_VERSION, MANIFEST_METADATA_FORMAT = "action-index-1", "action-index-schema-metadata-1"
COLLECTION_DESCRIPTION_MAX_BYTES, MANIFEST_DESCRIPTION_MAX_BYTES = 1024, 4096
PUBLISHER, DIMENSIONS, ANALYZER = "fit-agent-t5-single-publisher", 1024, {"type": "chinese"}
CAPACITIES = {"id": 64, "text": 4096, **dict.fromkeys(rt.MAPPING_FIELDS, 128)}
INDEXES = {"sparse": {"index_type": "SPARSE_INVERTED_INDEX", "metric_type": "BM25", "params": {"inverted_index_algo": "DAAT_MAXSCORE", "bm25_k1": 1.2, "bm25_b": 0.75}}, "dense": {"index_type": "AUTOINDEX", "metric_type": "COSINE", "params": {}}}
DATASET = DEFAULT_ACTIONS_PATH.parent
SOURCE_PATHS = {"catalog": DEFAULT_ACTIONS_PATH, "published": rt.DEFAULT_SUPPLEMENTS_PATH, "mappings": rt.DEFAULT_MAPPINGS_PATH, "reviews": DATASET / "action-supplement-reviews.json", "candidates": rt.CANDIDATE_SUPPLEMENTS_PATH}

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
    for name, schema in (("published", "action-supplements.schema.json"), ("candidates", "action-supplements.schema.json"), ("mappings", "action-field-mappings.schema.json")):
        Draft202012Validator(_load_json(DATASET / schema)).validate(docs[name])
    pub, mappings, reviews = docs["published"], docs["mappings"], docs["reviews"]
    decisions = [d for d in reviews["decisions"] if d["scope"] == "backend/dataset/action-supplements.candidates.json"]
    entries, candidates = rt.supplement_index(pub), rt.supplement_index(docs["candidates"])
    require(reviews["status"] == pub["review_status"] == "approved" and bool(reviews["reviewer"]) and bool(reviews["reviewed_at"]) and reviews["published_sha256"] == hashes["published"], "发布语料审阅校验失败")
    require(len(decisions) == 1 and decisions[0]["conclusion"] == "approved" and decisions[0]["content_sha256"] == hashes["candidates"], "候选语料批准校验失败")
    require(all(d["catalog"]["sha256"] == hashes["catalog"] and d["catalog"]["count"] == len(ids) for d in (pub, mappings)), "语料目录哈希或数量不符")
    require(len(entries) == len(pub["entries"]) == len(ids) and len(candidates) == len(docs["candidates"]["entries"]) and set(entries) == set(candidates) == set(ids), "发布语料目录引用不符")
    require(all(set(mappings["fields"][f]) == {getattr(i, f) for i in exercises} for f in rt.MAPPING_FIELDS), "字段映射枚举不符")
    records = []
    for ex in exercises:
        e, c = entries[ex.id], candidates[ex.id]
        require(e["english_name"]["review_status"] == "approved" and all(a["review_status"] == "approved" for a in e["aliases"]) and e["english_name"]["text"] == c["english_name"]["text"] and [a["text"] for a in e["aliases"]] == [a["text"] for a in c["aliases"]], "发布语料内容或审阅不符")
        require(bool(text := rt.build_unified_text(ex, e, mappings)), "统一文本为空")
        records.append({"id": ex.id, "text": text, **{f: getattr(ex, f) for f in rt.MAPPING_FIELDS}})
    maxima = {f: max(len(r[f].encode("utf-8")) for r in records) for f in CAPACITIES}
    sources = {n: {"version": docs[n]["version"] if n != "catalog" else "sha256:" + hashes[n], "sha256": hashes[n]} for n in SOURCE_PATHS}
    require(all(maxima[f] <= CAPACITIES[f] for f in CAPACITIES) and all(sha256(p) == hashes[n] for n, p in SOURCE_PATHS.items()), "VARCHAR 容量不足或载入期间语料发生变化")
    return cls(catalog, tuple(records), sources, maxima)

def _compatibility(self, embedding: EmbeddingClient, server_version: str) -> dict:
    require(server_version == "3.0.2" and pymilvus.__version__ == "3.0.2" and embedding.config.dimensions == DIMENSIONS, "Milvus/SDK 版本或 Embedding 维度不符")
    return {"manifest_version": MANIFEST_VERSION, "count": len(self.records), "sources": self.sources, "encoding_rule_version": rt.ENCODING_RULE_VERSION, "field_order": list(rt.FIELD_ORDER), "separator": rt.SEGMENT_SEPARATOR, "model": embedding.config.model, "dimensions": DIMENSIONS, "api_base_url": embedding.config.base_url, "analyzer": ANALYZER, "capacities": CAPACITIES, "indexes": INDEXES, "server_version": server_version, "sdk_version": pymilvus.__version__, "text_sha256": hashlib.sha256(json_text(self.records).encode("utf-8")).hexdigest()}

RetrievalCorpus = make_dataclass("RetrievalCorpus", [("catalog", Catalog), ("records", tuple[dict, ...]), ("sources", dict), ("maxima", dict[str, int])], frozen=True, namespace={"load": classmethod(_load_corpus_cls), "validate_sources": lambda self: require(all(sha256(p) == self.sources[n]["sha256"] for n, p in SOURCE_PATHS.items()), "检索语料快照已变化"), "compatibility": _compatibility})

class MilvusConnection:
    # Sync Milvus I/O runs on a worker thread; cancel waits for the thread call and serializes close with RPCs.
    def __init__(self, uri: str, token: str, timeout: float) -> None:
        require(isinstance(uri, str) and bool(uri.strip()) and not isinstance(timeout, bool) and isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout > 0, "Milvus URI 或 timeout 配置非法")
        self.uri, self._token, self.timeout, self._client, self._lock, self._loop = uri, token, timeout, None, asyncio.Lock(), None
    @classmethod
    def from_env(cls) -> "MilvusConnection":
        require(bool((raw := os.environ.get("FIT_AGENT_MILVUS_TIMEOUT", "")).strip()), "缺少 FIT_AGENT_MILVUS_TIMEOUT")
        return cls(os.environ.get("FIT_AGENT_MILVUS_URI", ""), os.environ.get("FIT_AGENT_MILVUS_TOKEN", ""), float(raw))
    async def _run(self, function, *args, **kwargs):
        task, cancelled = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs)), False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        result = task.result()
        if cancelled:
            raise asyncio.CancelledError
        return result
    async def __aenter__(self) -> "MilvusConnection":
        require(self._client is None, "MilvusConnection 已打开")
        self._loop = asyncio.get_running_loop()
        async with self._lock:
            def connect():
                self._client = MilvusClient(uri=self.uri, token=self._token, timeout=self.timeout)
            try:
                await self._run(connect)
            except asyncio.CancelledError:
                if self._client is not None:
                    await self._run(self._client.close)
                    self._client = None
                raise
        return self
    async def call(self, method: str, *args, **kwargs):
        require(asyncio.get_running_loop() is self._loop, "MilvusConnection 事件循环不符")
        async with self._lock:
            require(self._client is not None, "MilvusConnection 未打开")
            # Omit numeric timeout so retry_times=0 and retry_on_rate_limit=False fail fast on first RPC error.
            return await self._run(getattr(self._client, method), *args, retry_times=0, retry_on_rate_limit=False, **kwargs)
    async def __aexit__(self, exc_type, exc, traceback) -> None:
        require(asyncio.get_running_loop() is self._loop, "MilvusConnection 事件循环不符")
        async with self._lock:
            if self._client is not None:
                try:
                    await self._run(self._client.close)
                finally:
                    self._client = self._loop = None

def create_schema(manifest: dict):
    require(len(pb := (payload := json_text(manifest)).encode("utf-8")) <= MANIFEST_DESCRIPTION_MAX_BYTES, "索引构建清单超出元信息容量")
    require(len((header := json_text({"format": MANIFEST_METADATA_FORMAT, "field": "text", "bytes": len(pb), "sha256": hashlib.sha256(pb).hexdigest()})).encode("utf-8")) <= COLLECTION_DESCRIPTION_MAX_BYTES, "集合 description 超出容量")
    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False, description=header)
    for field, cap in CAPACITIES.items():
        schema.add_field(field_name=field, datatype=DataType.VARCHAR, max_length=cap, **({"is_primary": True} if field == "id" else {}), **({"enable_analyzer": True, "analyzer_params": ANALYZER, "description": payload} if field == "text" else {}))
    schema.add_field(field_name="dense", datatype=DataType.FLOAT_VECTOR, dim=DIMENSIONS)
    schema.add_field(field_name="sparse", datatype=DataType.SPARSE_FLOAT_VECTOR)
    schema.add_function(Function(name="text_bm25", input_field_names=["text"], output_field_names=["sparse"], function_type=FunctionType.BM25))
    return schema

def create_indexes():
    indexes = MilvusClient.prepare_index_params()
    for field, opts in INDEXES.items():
        indexes.add_index(field_name=field, index_name=field + "_index", **opts)
    return indexes

def decode_manifest(description: dict) -> dict:
    require(isinstance(ht := description.get("description"), str) and bool(ht) and len(ht.encode("utf-8")) <= COLLECTION_DESCRIPTION_MAX_BYTES, "索引构建清单摘要缺失或超容")
    require(isinstance(header := json.loads(ht), dict) and header.get("format") == MANIFEST_METADATA_FORMAT and header.get("field") == "text", "索引构建清单元信息格式不符")
    fields = [f for f in description["fields"] if f["name"] == "text"]
    require(len(fields) == 1 and isinstance(p := fields[0].get("description"), str) and bool(p) and len(pb := p.encode("utf-8")) <= MANIFEST_DESCRIPTION_MAX_BYTES, "索引构建清单缺失或超容")
    require(isinstance(d := header.get("bytes"), int) and not isinstance(d, bool) and d == len(pb) and header.get("sha256") == hashlib.sha256(pb).hexdigest() and isinstance(manifest := json.loads(p), dict), "索引构建清单校验失败")
    return manifest

async def read_manifest(db: MilvusConnection, collection: str) -> dict:
    return decode_manifest(await db.call("describe_collection", collection))

async def validated_manifest(db: MilvusConnection, collection: str, expected: dict) -> dict:
    manifest = await read_manifest(db, collection)
    require(manifest["compatibility"] == expected and manifest["collection"] == collection and manifest["publisher"] == PUBLISHER, "索引兼容或构建身份不符")
    return manifest

async def validate_index(db: MilvusConnection, collection: str, corpus: RetrievalCorpus, expected: dict) -> dict:
    manifest, desc = await validated_manifest(db, collection, expected), await db.call("describe_collection", collection)
    fields, fns = {f["name"]: f for f in desc["fields"]}, desc.get("functions", [])
    require(set(fields) == set(CAPACITIES) | {"dense", "sparse"} and fields["id"].get("is_primary") is True and not desc.get("auto_id") and all(fields[f]["type"] == DataType.VARCHAR and int(fields[f]["params"]["max_length"]) == c for f, c in CAPACITIES.items()), "索引物理字段或 VARCHAR 配置不符")
    tp = fields["text"]["params"]
    require(tp.get("enable_analyzer") in (True, "true", "True") and (json.loads(r) if isinstance(r := tp.get("analyzer_params"), str) else r) == ANALYZER and fields["dense"]["type"] == DataType.FLOAT_VECTOR and int(fields["dense"]["params"]["dim"]) == DIMENSIONS and fields["sparse"]["type"] == DataType.SPARSE_FLOAT_VECTOR, "索引 analyzer 或向量字段配置不符")
    require(len(fns) == 1 and fns[0]["name"] == "text_bm25" and fns[0]["type"] == FunctionType.BM25 and fns[0]["input_field_names"] == ["text"] and fns[0]["output_field_names"] == ["sparse"] and set(await db.call("list_indexes", collection)) == {"dense_index", "sparse_index"}, "BM25 Function 或检索索引缺失")
    for field, opts in INDEXES.items():
        a = await db.call("describe_index", collection, index_name=field + "_index")
        require(a["field_name"] == field and a["index_type"] == opts["index_type"] and a["metric_type"] == opts["metric_type"] and all(str(a[k]) == str(v) for k, v in opts["params"].items()), f"索引配置不符: {field}")
    await db.call("load_collection", collection)
    require((await db.call("query", collection, filter='id != ""', output_fields=["count(*)"], consistency_level="Strong"))[0]["count(*)"] == len(corpus.records), "索引数量不符")
    seen = set()
    for start in range(0, len(corpus.records), 100):
        exp = {r["id"]: r for r in corpus.records[start : start + 100]}
        rows = await db.call("get", collection, ids=list(exp), output_fields=[*CAPACITIES, "dense"], consistency_level="Strong")
        require(len(rows) == len(exp), "索引动作缺失或重复")
        for row in rows:
            require(row["id"] not in seen and row["id"] in exp and all(row[f] == exp[row["id"]][f] for f in CAPACITIES) and len(v := row["dense"]) == DIMENSIONS and all(math.isfinite(x) for x in v) and any(x != 0 for x in v), "索引动作字段、ID 或向量无效")
            seen.add(row["id"])
    require(seen == corpus.catalog.exercise_ids, "索引目录 ID 集合不符")
    return manifest

async def published_collection(db: MilvusConnection) -> str:
    require(PUBLISHED_ALIAS in (await db.call("list_aliases"))["aliases"], "正式动作索引尚未发布")
    return (await db.call("describe_alias", PUBLISHED_ALIAS))["collection_name"]

async def build_index(db: MilvusConnection, corpus: RetrievalCorpus, embedding: EmbeddingClient) -> dict:
    expected, collection = corpus.compatibility(embedding, await db.call("get_server_version")), BUILD_PREFIX + uuid4().hex
    require(not await db.call("has_collection", collection), "构建候选集合已存在")
    manifest = {"collection": collection, "publisher": PUBLISHER, "build_id": collection[len(BUILD_PREFIX):], "created_at": time.time(), "compatibility": expected, "utf8_maxima": corpus.maxima}
    await db.call("create_collection", collection, schema=create_schema(manifest), index_params=create_indexes(), consistency_level="Strong")
    require(await read_manifest(db, collection) == manifest, "构建清单写入校验失败")
    started, before, enc_s = time.monotonic(), embedding.usage, 0.0
    for start in range(0, len(corpus.records), MAX_BATCH_SIZE):
        batch, t0 = corpus.records[start : start + MAX_BATCH_SIZE], time.monotonic()
        vectors = await embedding.encode_batch([r["text"] for r in batch])
        enc_s += time.monotonic() - t0
        rows = [{**r, "dense": v} for r, v in zip(batch, vectors, strict=True)]
        require((await db.call("insert", collection, data=rows))["insert_count"] == len(rows), "索引写入数量不符")
    await db.call("flush", collection)
    await publish_index(db, collection, corpus, embedding)
    return {"manifest": manifest, "encoding_usage": {k: v - asdict(before)[k] for k, v in asdict(embedding.usage).items()}, "encoding_seconds": enc_s, "build_seconds": time.monotonic() - started}

async def publish_index(db: MilvusConnection, collection: str, corpus: RetrievalCorpus, embedding: EmbeddingClient) -> dict:
    require(collection.startswith(BUILD_PREFIX) and len(suffix := collection[len(BUILD_PREFIX):]) == 32 and all(c in "0123456789abcdef" for c in suffix), "正式发布对象不是构建候选")
    expected = corpus.compatibility(embedding, server := await db.call("get_server_version"))
    require((manifest := await validate_index(db, collection, corpus, expected))["build_id"] == suffix, "构建发布身份不符")
    probe = corpus.records[0]
    vector = (await db.call("get", collection, ids=[probe["id"]], output_fields=["dense"], consistency_level="Strong"))[0]["dense"]
    from app.application.business.retrieval_search import search_vectors
    for mode in ("bm25", "dense", "hybrid"):
        require(bool(await search_vectors(db, collection, corpus.catalog, probe["text"], vector, mode=mode, limit=1)), f"发布前真实查询无结果: {mode}")
    require(RetrievalCorpus.load().compatibility(embedding, server) == expected, "构建期间输入版本发生变化")
    await db.call("alter_alias" if PUBLISHED_ALIAS in (await db.call("list_aliases"))["aliases"] else "create_alias", collection, alias=PUBLISHED_ALIAS)
    require(await published_collection(db) == collection, "正式 alias 发布校验失败")
    return manifest
