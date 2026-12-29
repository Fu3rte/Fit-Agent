import json
from argparse import Namespace
from pathlib import Path

import pytest

from evaluation.dataset import (
    BACKEND,
    V6_DECISION_REF,
    DatasetError,
    _load_schemas,
    _validator,
    load_for_evaluation,
    release_digest,
    scenario_digest,
)

DATA = Path(__file__).resolve().parents[1] / "dataset" / "evaluation"


@pytest.fixture(scope="module")
def dataset():
    return load_for_evaluation(DATA / "rebuild-v6")


def test_integration_selection_uses_v6_historical_scenarios(dataset):
    from evaluation.scenarios import select_scenarios
    from test.check_evaluation_scenarios_integration import VALIDATION_SCENARIOS

    selected = select_scenarios(dataset, VALIDATION_SCENARIOS)
    assert [scenario["scenario_id"] for scenario in selected] == list(VALIDATION_SCENARIOS)
    assert len(selected) == 7


def test_rebuild_v6_inherits_v5_retrieval_and_release_digest(dataset):
    parent = DATA / "rebuild-v5"
    for name in ("corpus.jsonl", "queries.jsonl", "qrels.jsonl"):
        assert (dataset.version_dir / name).read_bytes() == (parent / name).read_bytes()
    for asset in dataset.manifest["assets"]:
        assert (dataset.version_dir / asset["path"]).read_bytes() == (parent / asset["path"]).read_bytes()
    assert dataset.review["ready"]
    assert dataset.review["counts"] == {"corpus": 1321, "queries": 150, "qrels": 3679, "scenarios": 40, "assets": 8}
    assert dataset.manifest["release"]["content_sha256"] == release_digest(dataset.manifest)


def test_rebuild_v6_keeps_frozen_legacy_profile_and_worker_provenance(dataset):
    manifest_defs = dataset.manifest["schemas"]["defs"]["path"]
    assert manifest_defs == "backend/dataset/evaluation/schemas/rebuild-v6/defs.schema.json"
    frozen_defs = json.loads((DATA / "schemas/rebuild-v6/defs.schema.json").read_text(encoding="utf-8"))
    assert "body_weight_measured_on" in frozen_defs["$defs"]["profile"]["required"]
    assert "body_weight_measured_on" in frozen_defs["$defs"]["profile"]["properties"]

    schemas, registry = _load_schemas("rebuild-v6")
    validator = _validator(schemas["scenarios"], registry)
    for scenario in dataset.scenarios:
        assert validator.is_valid(scenario)
        profile = scenario["initial_state"]["profile"]
        if profile is not None:
            assert (profile["height_cm"], profile["body_weight_kg"], profile["body_weight_measured_on"]) == (170, 70, None)
            assert "gender" not in profile
        review = scenario["review"]
        assert (review["reviewer"], review["reviewer_type"], review["decision_ref"]) == ("Worker", "assistant", V6_DECISION_REF)
        assert review["content_sha256"] == scenario_digest(scenario, dataset.attachment_hashes(scenario))
    assert dataset.manifest["release"]["reviewer"] == "Worker"
    assert dataset.manifest["release"]["reviewer_type"] == "assistant"
    assert dataset.manifest["release"]["decision_ref"] == V6_DECISION_REF


def test_historical_v5_and_v6_load_offline_with_frozen_schemas():
    for version, expected_defs in (
        ("rebuild-v5", "backend/dataset/evaluation/schemas/defs.schema.json"),
        ("rebuild-v6", "backend/dataset/evaluation/schemas/rebuild-v6/defs.schema.json"),
    ):
        historical = load_for_evaluation(DATA / version)
        assert historical.review["ready"] is True
        assert historical.manifest["schemas"]["defs"]["path"] == expected_defs


async def test_rebuild_v6_rejected_by_current_scenario_gate(dataset, tmp_path):
    from evaluation.scenarios import (
        _dataset,
        execute_scenario,
        run_scenario,
        run_selected,
    )

    with pytest.raises(DatasetError, match="当前业务场景执行要求 rebuild-v7"):
        _dataset(dataset.version_dir)
    for run_call in (
        lambda: execute_scenario(dataset, dataset.scenarios[0], run_id="v6", root=tmp_path, enable_model=True),
        lambda: run_scenario(dataset, dataset.scenarios[0], run_id="v6", root=tmp_path, enable_model=False, judge=None, judge_timeout=None),
        lambda: run_selected(dataset, dataset.scenarios, run_id="v6", root=tmp_path, enable_model=False, judge=None, judge_timeout=None),
    ):
        with pytest.raises(DatasetError, match="当前业务场景执行要求 rebuild-v7"):
            await run_call()
    assert not list(tmp_path.iterdir())


async def test_v6_sdk_experiments_reject_before_start(monkeypatch):
    import evaluation.langfuse_scenarios as lf_mod
    import evaluation.langsmith_scenarios as lsmith_mod
    from evaluation.langfuse_scenarios import run_experiment as run_langfuse
    from evaluation.langsmith_scenarios import run_experiment as run_langsmith

    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    for mod in (lf_mod, lsmith_mod):
        monkeypatch.setattr(mod, "BACKEND", BACKEND, raising=False)
    args = Namespace(dataset=DATA / "rebuild-v6", scoring_mode="external")
    for run_experiment in (run_langfuse, run_langsmith):
        with pytest.raises(DatasetError, match="当前业务场景执行要求 rebuild-v7"):
            await run_experiment(args)

