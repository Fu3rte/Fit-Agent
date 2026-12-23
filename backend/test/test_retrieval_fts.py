import json
from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event

import pytest

from app.application.business import retrieval_frozen
from app.application.business import retrieval_fts as rf
from app.application.business import retrieval_index as ri
from app.application.business import retrieval_search as rs


async def test_fts_retriever_builds_and_reuses_manifest(tmp_path: Path):
    corpus = ri.RetrievalCorpus.load()
    db_path = tmp_path / "actions-fts.db"
    retriever = await rs.FtsRetriever.open(corpus, db_path)
    try:
        collection, manifest_json = retriever.validation_identity()
        assert collection == rf.FTS_COLLECTION
        manifest = json.loads(manifest_json)
        assert manifest["count"] == len(corpus.records)
        assert manifest["schema_version"] == rf.FTS_SCHEMA_VERSION
        assert db_path.exists()
    finally:
        await retriever.close()

    # Re-opening with identical corpus reuses the existing database without error.
    retriever2 = await rs.FtsRetriever.open(corpus, db_path)
    try:
        assert retriever2.validation_identity() == (collection, manifest_json)
    finally:
        await retriever2.close()


async def test_fts_retriever_core_queries_and_bugfix_regressions(tmp_path: Path):
    corpus = ri.RetrievalCorpus.load()
    db_path = tmp_path / "actions-fts.db"
    retriever = await rs.FtsRetriever.open(corpus, db_path)
    try:
        # Exact alias & English
        bench = await retriever.search("卧推", limit=5)
        assert bench.candidates[0].id == "0025"

        en_bench = await retriever.search("bench press", limit=5)
        assert en_bench.candidates[0].id == "0025"

        # Bugfix 1: single-char core body-part/pattern tokens in compound CJK ("胸日" + "推类")
        chest_push = await retriever.search(
            "健身房胸日只用杠铃的推类动作",
            conditions=rs.SearchConditions(equipment="barbell", body_part="chest"),
            limit=20,
        )
        assert any(c.id == "0025" for c in chest_push.candidates[:5])

        # Bugfix 2: English abbrev normalization ("EZ bar 弯举" -> ez barbell curl 0447)
        ez_curl = await retriever.search("EZ bar 弯举", limit=10)
        assert any(c.id == "0447" for c in ez_curl.candidates[:5])

        # Bugfix 3: Negated equipment ("户外没有器械") should not break bodyweight core search
        core = await retriever.search(
            "户外没有器械，练核心",
            conditions=rs.SearchConditions(available_equipment=("body weight",)),
            limit=20,
        )
        assert core.candidates
        assert all(c.equipment == "body weight" for c in core.candidates)

        # Hard constraints: excluded_ids & equipment
        filtered = await retriever.search(
            "卧推",
            conditions=rs.SearchConditions(body_part="chest", excluded_ids=("0025",)),
            limit=10,
        )
        assert filtered.candidates
        assert all(c.id != "0025" and c.body_part == "chest" for c in filtered.candidates)

        # Empty eligible set short-circuits cleanly
        empty = await retriever.search(
            "卧推",
            conditions=rs.SearchConditions(available_equipment=()),
            limit=5,
        )
        assert empty.candidates == []
    finally:
        await retriever.close()


async def test_fts_retriever_respects_cancellation_signal(tmp_path: Path):
    corpus = ri.RetrievalCorpus.load()
    db_path = tmp_path / "actions-fts.db"
    retriever = await rs.FtsRetriever.open(corpus, db_path)
    try:
        signal = Event()
        signal.set()
        with pytest.raises(CancelledError):
            await retriever.search("卧推", limit=5, signal=signal)
    finally:
        await retriever.close()


def test_retrieval_frozen_values_reflect_fts5():
    values = retrieval_frozen.frozen_values()
    assert values["retriever"] == "fts5_dual"
    assert values["recall_limit"] == 20
    assert values["final_input_limit"] == 5
