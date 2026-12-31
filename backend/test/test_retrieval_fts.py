import json
from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event

import pytest
from pydantic import ValidationError

from app.agent.tools.exercises import exercise_tool_declarations
from app.application.business import retrieval_conditions as rc
from app.application.business import retrieval_frozen
from app.application.business import retrieval_fts as rf
from app.application.business import retrieval_index as ri
from app.application.business import retrieval_search as rs
from app.application.business import retrieval_text as rt
from app.application.business.catalog import Catalog
from app.domain.business import errors as be
from app.domain.business.models import CatalogSearchArguments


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


def test_search_exercises_schema_includes_excluded_equipment_canonically():
    decls_1 = {d.name: d for d in exercise_tool_declarations()}
    decls_2 = {d.name: d for d in exercise_tool_declarations()}
    assert decls_1["search_exercises"].parameters == decls_2["search_exercises"].parameters
    assert decls_1["search_exercises"].description == decls_2["search_exercises"].description

    props = decls_1["search_exercises"].parameters["properties"]
    assert "excluded_equipment" in props
    assert props["excluded_equipment"] == {
        **props["unavailable_equipment"],
        "title": "Excluded Equipment",
    }
    assert "excluded_equipment" in decls_1["search_exercises"].description

    args = CatalogSearchArguments(purpose="generation", name="卧推", excluded_equipment=["barbell", "哑铃"])
    assert args.excluded_equipment == ["barbell", "哑铃"]
    with pytest.raises(ValidationError):
        CatalogSearchArguments(purpose="generation", name="卧推", excluded_equipment=["barbell", "barbell"])
    with pytest.raises(ValidationError):
        CatalogSearchArguments(purpose="generation", name="卧推", excluded_equipment=["   "])


def test_evaluate_search_conditions_wires_excluded_equipment():
    catalog = Catalog.load()
    mappings = rt.load_mappings()
    profile = rc.RetrievalProfile(
        environment="健身房",
        unavailable_equipment=["kettlebell"],
        forbidden_exercise_ids=[],
    )

    gen = rc.evaluate_search_conditions(
        CatalogSearchArguments(purpose="generation", name="推胸", excluded_equipment=["杠铃", "smith machine"]),
        profile,
        catalog,
        mappings,
    )
    assert "barbell" not in gen.conditions.available_equipment
    assert "smith machine" not in gen.conditions.available_equipment
    assert "kettlebell" not in gen.conditions.available_equipment
    assert "dumbbell" in gen.conditions.available_equipment
    assert any("排除器械含barbell/smith machine" in note for note in gen.condition_notes)

    with pytest.raises(be.InvalidSearchCondition):
        rc.evaluate_search_conditions(
            CatalogSearchArguments(purpose="generation", name="推胸", excluded_equipment=["不存在器械"]),
            profile,
            catalog,
            mappings,
        )

    with pytest.raises(be.EquipmentRestrictionConflict):
        rc.evaluate_search_conditions(
            CatalogSearchArguments(
                purpose="replacement",
                name="推胸",
                available_equipment=["dumbbell"],
                excluded_equipment=["哑铃"],
            ),
            profile,
            catalog,
            mappings,
        )

    # lookup bypasses saved profile restrictions & NL fallback, while honoring explicit excluded_equipment.
    lookup = rc.evaluate_search_conditions(
        CatalogSearchArguments(purpose="lookup", name="不要哑铃的卧推", excluded_equipment=["barbell"]),
        profile,
        catalog,
        mappings,
    )
    assert "kettlebell" in lookup.conditions.available_equipment
    assert "dumbbell" in lookup.conditions.available_equipment
    assert "barbell" not in lookup.conditions.available_equipment
    assert any("本次排除器械含barbell" in note for note in lookup.condition_notes)


@pytest.mark.parametrize(
    ("text", "expected_excl", "expected_no_eq"),
    [
        ("不要杠铃练胸", frozenset({"barbell"}), False),
        ("不用哑铃的肩部动作", frozenset({"dumbbell"}), False),
        ("别用绳索练背", frozenset({"cable"}), False),
        ("没有哑铃，练背", frozenset({"dumbbell"}), False),
        ("没带弹力带练臀", frozenset({"band"}), False),
        ("家里没哑铃了，换个练背的动作", frozenset({"dumbbell"}), False),
        ("无杠铃卧推", frozenset({"barbell"}), False),
        ("排除史密斯机和龙门架", frozenset({"smith machine", "cable"}), False),
        ("去掉壶铃", frozenset({"kettlebell"}), False),
        ("不带阻力带", frozenset({"resistance band"}), False),
        ("不需要哑铃、杠铃", frozenset({"dumbbell", "barbell"}), False),
        ("不借助壶铃或弹力带", frozenset({"kettlebell", "band"}), False),
        ("不要用哑铃", frozenset({"dumbbell"}), False),
        ("排除掉杠铃", frozenset({"barbell"}), False),
        ("户外没有器械，练核心", frozenset(), True),
        ("无器械俯卧撑", frozenset(), True),
        ("不用任何器械练腹", frozenset(), True),
        ("不要器材练腿", frozenset(), True),
        # Longer specific terms take priority over generic "器械".
        ("不要固定器械", frozenset({"leverage machine", "sled machine"}), False),
        ("不用辅助器械", frozenset({"assisted"}), False),
        ("不要绳索器械", frozenset({"cable"}), False),
        # Comma stops conjunction so subsequent positive equipment is preserved.
        ("不要杠铃，用哑铃练胸", frozenset({"barbell"}), False),
        # False-positive guards.
        ("有没有瑜伽下犬式", frozenset(), False),
        ("有没有杠铃卧推", frozenset(), False),
        ("有没有器械", frozenset(), False),
        ("无绳跳绳", frozenset(), False),
        ("无氧训练", frozenset(), False),
        ("不要深蹲，练腿", frozenset(), False),
    ],
)
def test_parse_negated_equipment_patterns(text: str, expected_excl: frozenset[str], expected_no_eq: bool):
    mappings = rt.load_mappings()
    parsed = rf.parse_negated_equipment(text, mappings)
    assert parsed.excluded_equipment == expected_excl
    assert parsed.no_equipment is expected_no_eq


def test_nl_negation_fallback_in_conditions_and_fts_tokens(tmp_path: Path):
    catalog = Catalog.load()
    mappings = rt.load_mappings()
    gym = rc.RetrievalProfile(environment="健身房", unavailable_equipment=[], forbidden_exercise_ids=[])

    # Specific NL negation excludes equipment in generation/replacement.
    cond = rc.evaluate_search_conditions(
        CatalogSearchArguments(purpose="generation", name="胸日不要杠铃"),
        gym,
        catalog,
        mappings,
    )
    assert "barbell" not in cond.conditions.available_equipment
    assert "dumbbell" in cond.conditions.available_equipment
    assert any("检索词排除器械含barbell" in note for note in cond.condition_notes)

    # Generic "没有器械" defaults to body weight without conflicting against explicit available_equipment.
    no_eq = rc.evaluate_search_conditions(
        CatalogSearchArguments(purpose="generation", name="没有器械练核心"),
        gym,
        catalog,
        mappings,
    )
    assert no_eq.conditions.available_equipment == ("body weight",)

    mixed = rc.evaluate_search_conditions(
        CatalogSearchArguments(purpose="generation", name="家里没有器械，只有哑铃", available_equipment=["dumbbell"]),
        gym,
        catalog,
        mappings,
    )
    assert mixed.conditions.available_equipment == ("body weight", "dumbbell")

    explicit = rc.evaluate_search_conditions(
        CatalogSearchArguments(
            purpose="replacement",
            name="不用哑铃单臂划船，哑铃背部还有哪些划船",
            equipment="dumbbell",
            body_part="back",
            excluded_ids=["0292"],
        ),
        gym,
        catalog,
        mappings,
    )
    assert explicit.conditions.equipment == "dumbbell"
    assert "dumbbell" in explicit.conditions.available_equipment
    assert not any("检索词排除器械含" in note and "dumbbell" in note for note in explicit.condition_notes)

    # Negated equipment terms must not survive into FTS relaxed/synonym expansion tokens.
    corpus = ri.RetrievalCorpus.load()
    db_path = tmp_path / "actions-fts-neg.db"
    engine_db = rf.ensure_fts_database(corpus, db_path)
    assert engine_db
    engine = rf.FtsIndexEngine(db_path, mappings)
    try:
        strict, relaxed, _ = engine._expand_query_tokens("胸日不要杠铃", ["胸日不要杠铃"])
        assert "杠铃" not in strict and "杠铃" not in relaxed
        assert "barbell" not in relaxed

        _, relaxed_db, _ = engine._expand_query_tokens("家里没哑铃了，换个练背的动作", ["家里没哑铃了", "换个练背的动作"])
        assert "哑铃" not in relaxed_db
        assert "dumbbell" not in relaxed_db

        hits = engine.search_sync("无器械俯卧撑", "", [], limit=5)
        assert hits and hits[0][0] == "0662" or any("俯卧撑" in engine._exact_meta[aid][0] for aid, _ in hits[:3])
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ("居家", True),
        ("家里", True),
        ("家中", True),
        ("在家", True),
        ("在家练", True),
        ("在家训练", True),
        ("在家锻炼", True),
        ("我在家", True),
        ("家庭", True),
        ("家庭训练", True),
        ("宅家", True),
        ("宿舍", True),
        ("卧室", True),
        ("客厅", True),
        ("公寓", True),
        ("home", True),
        ("at home", True),
        ("Home Workout", True),
        ("户外", True),
        ("室外", True),
        ("公园", True),
        ("操场", True),
        ("小区", True),
        ("露台", True),
        ("阳台", True),
        ("草地", True),
        ("outdoor", True),
        ("outdoors", True),
        ("park", True),
        # Non-home/outdoor and negated/word-boundary guards.
        ("健身房", False),
        ("商业健身房", False),
        ("gym", False),
        ("不在家", False),
        ("非居家", False),
        ("非户外", False),
        ("homepage", False),
        ("spark", False),
        (None, False),
        ("", False),
    ],
)
def test_environment_synonyms_default_to_bodyweight(env: str | None, expected: bool):
    catalog = Catalog.load()
    mappings = rt.load_mappings()
    evaluated = rc.evaluate_search_conditions(
        CatalogSearchArguments(purpose="generation", name="练核心", task_environment=env or None),
        None,
        catalog,
        mappings,
    )
    if expected:
        assert evaluated.conditions.available_equipment == ("body weight",)
    else:
        assert len(evaluated.conditions.available_equipment) > 1
        assert "barbell" in evaluated.conditions.available_equipment


def test_alias_expansion_monotonic_prior_and_no_dilution_property(tmp_path: Path):
    corpus = ri.RetrievalCorpus.load()
    db_path = tmp_path / "actions-fts-prop.db"
    rf.ensure_fts_database(corpus, db_path)
    mappings = rt.load_mappings()
    engine = rf.FtsIndexEngine(db_path, mappings)
    try:
        # Property 1: canonicality prior is strictly monotonically increasing with alias_count (no cap cliff at 5).
        counts = [0, 1, 2, 3, 5, 8, 12, 20]
        priors = []
        for n in counts:
            engine._exact_meta["__probe__"] = ("标准动作", "canonical", tuple(f"a{i}" for i in range(n)), n)
            priors.append(engine._boost_for_id("__probe__", "完全无关查询"))
        assert all(priors[i] < priors[i + 1] for i in range(len(priors) - 1))

        # Property 2: adding valid aliases to canonical 0025 must not demote it below shorter-aliased barbell press variants.
        hits = engine.search_sync(
            "健身房胸日只用杠铃的推类动作",
            " AND a.equipment = ? AND a.body_part = ?",
            ["barbell", "chest"],
            limit=10,
        )
        assert hits and hits[0][0] == "0025"
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("query", "forbidden_tokens"),
    [
        ("健身房胸日只用杠铃的推类动作", {"只用", "用杠", "铃的", "的推", "推类", "类动"}),
        ("仅用哑铃练肩的推举动作", {"仅用", "用哑", "肩的", "的推"}),
        ("用壶铃做下肢动作", {"用壶"}),
        ("跪姿用绳索把把手从肩后向下拉的三头动作", {"姿用", "用绳", "拉的", "的三"}),
    ],
)
def test_cjk_boundary_particles_do_not_emit_spurious_bigrams_property(
    tmp_path: Path, query: str, forbidden_tokens: set[str]
):
    corpus = ri.RetrievalCorpus.load()
    db_path = tmp_path / "actions-fts-boundary.db"
    rf.ensure_fts_database(corpus, db_path)
    engine = rf.FtsIndexEngine(db_path, rt.load_mappings())
    try:
        _, relaxed, _ = engine._expand_query_tokens(rt.normalize(query), rf._split_segments(query))
        assert forbidden_tokens.isdisjoint(set(relaxed))
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("query", "equipment", "body_part", "distractor_id", "expected_top_id"),
    [
        ("健身房胸日只用杠铃的推类动作", "barbell", "chest", "0458", "0025"),
        ("用杠铃做推胸", "barbell", "chest", "0458", "0025"),
    ],
)
def test_parenthetical_equipment_tag_cannot_hijack_top_rank_property(
    tmp_path: Path,
    query: str,
    equipment: str,
    body_part: str,
    distractor_id: str,
    expected_top_id: str,
):
    corpus = ri.RetrievalCorpus.load()
    db_path = tmp_path / "actions-fts-hijack.db"
    rf.ensure_fts_database(corpus, db_path)
    engine = rf.FtsIndexEngine(db_path, rt.load_mappings())
    try:
        hits = engine.search_sync(
            query,
            " AND a.equipment = ? AND a.body_part = ?",
            [equipment, body_part],
            limit=10,
        )
        ids = [aid for aid, _ in hits]
        assert expected_top_id in ids[:3]
        if distractor_id in ids:
            assert ids.index(expected_top_id) < ids.index(distractor_id)
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("term", "expected_part"),
    [
        ("壶铃双只抓举", "壶铃双只抓举"),
        ("杠铃早安式", "杠铃早安式"),
        ("被动悬垂", "被动悬垂"),
        ("双把手平行握", "双把手平行握"),
        ("退让卷腹", "退让卷腹"),
    ],
)
def test_cjk_boundary_regex_preserves_catalog_morphemes(term: str, expected_part: str):
    parts = [p for p in rf._RE_CJK_BOUNDARY.split(term) if p]
    assert parts == [expected_part]
