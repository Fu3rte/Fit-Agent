import copy
import hashlib
import json
import shutil
import sys
from argparse import Namespace
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import jsonlines
import pytest
from pydantic import ValidationError

from app.domain.business.models import ProfileContent
from evaluation import decision_feedback as df
from evaluation import generation_upload as gu
from evaluation import langfuse_scenarios as ls
from evaluation.dataset import (
    BACKEND,
    REBUILD_V3_SCENARIO_CATEGORIES,
    V7_DECISION_REF,
    DatasetError,
    _approval_report,
    _load_schemas,
    _validator,
    load_for_evaluation,
    load_for_review,
    release_digest,
    scenario_baseline,
    scenario_digest,
)

DATA = Path(__file__).resolve().parents[1] / "dataset" / "evaluation"
PROFILE_KEYS = {"goal", "experience", "height_cm", "body_weight_kg", "gender"}


@pytest.fixture(scope="module")
def dataset():
    return load_for_evaluation(DATA / "rebuild-v7")


def test_default_entry_points_use_rebuild_v7():
    from evaluation.scenarios import DEFAULT_VERSION_DIR, _parse_args

    current = DATA / "rebuild-v7"
    assert DEFAULT_VERSION_DIR == current
    assert _parse_args([]).version_dir == current
    assert df._parse_args(["check", "--source", "x"]).dataset == current
    assert gu._parse_args(["external-review", "--source", "x"]).dataset == current


def test_langfuse_cli_defaults_use_rebuild_v7(monkeypatch):
    seen = {}

    def fake_sync(args):
        seen["sync"] = args.dataset

    async def fake_run(args):
        seen["run"] = args.dataset

    def run_coroutine(coro):
        try:
            coro.send(None)
        except StopIteration:
            pass

    monkeypatch.setattr(ls, "sync_command", fake_sync)
    monkeypatch.setattr(ls, "run_experiment", fake_run)
    monkeypatch.setattr(ls, "asyncio", SimpleNamespace(run=run_coroutine))
    from evaluation.scenarios import DEFAULT_VERSION_DIR

    monkeypatch.setattr(sys, "argv", ["langfuse_scenarios", "sync"])
    ls.main()
    monkeypatch.setattr(sys, "argv", ["langfuse_scenarios", "run"])
    ls.main()

    assert seen == {"sync": DEFAULT_VERSION_DIR, "run": DEFAULT_VERSION_DIR}


def test_rebuild_v7_frozen_counts_and_quotas(dataset):
    assert dataset.version == "rebuild-v7"
    assert dataset.review["ready"] is True and dataset.review["issues"] == []
    assert dataset.review["counts"] == {"corpus": 1373, "queries": 150, "qrels": 3666, "scenarios": 40, "assets": 8}
    assert dataset.review["quotas"]["scenario_categories"] == REBUILD_V3_SCENARIO_CATEGORIES
    assert dataset.manifest["quotas"]["scenario_categories"] == REBUILD_V3_SCENARIO_CATEGORIES
    assert scenario_baseline("rebuild-v7") == (40, REBUILD_V3_SCENARIO_CATEGORIES)
    assert load_for_evaluation(dataset.version_dir).review["ready"] is True


def test_rebuild_v7_manifest_hashes_match_lf_disk_bytes(dataset):
    for entry in dataset.manifest["files"].values():
        raw = (dataset.version_dir / entry["path"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
        assert b"\r" not in raw
    assert b"\r" not in (dataset.version_dir / "manifest.json").read_bytes()


def test_rebuild_v7_profile_schema_is_five_keys(dataset):
    schemas, registry = _load_schemas("rebuild-v7")
    profile_schema = schemas["defs"]["$defs"]["profile"]
    assert profile_schema["required"] == ["goal", "experience", "height_cm", "body_weight_kg", "gender"]
    assert set(profile_schema["properties"]) == PROFILE_KEYS
    assert profile_schema["additionalProperties"] is False

    validator = _validator(schemas["scenarios"], registry)
    non_null = 0
    for scenario in dataset.scenarios:
        assert validator.is_valid(scenario)
        profile = scenario["initial_state"]["profile"]
        if profile is None:
            continue
        non_null += 1
        assert set(profile) == PROFILE_KEYS
        assert (profile["height_cm"], profile["body_weight_kg"]) == (170, 70)
        assert profile["gender"] == "male"
        ProfileContent.model_validate(profile)
        for mutate in (
            lambda p: p.update({"body_weight_measured_on": None}),
            lambda p: p.pop("height_cm"),
            lambda p: p.update({"environment": "home"}),
        ):
            invalid = copy.deepcopy(scenario)
            mutate(invalid["initial_state"]["profile"])
            assert not validator.is_valid(invalid)
    assert non_null > 0


def test_rebuild_v7_profile_five_values_non_null(dataset):
    schemas, registry = _load_schemas("rebuild-v7")
    validator = _validator(schemas["scenarios"], registry)
    base = next(s for s in dataset.scenarios if s["initial_state"]["profile"] is not None)
    for key in ("goal", "experience", "gender"):
        invalid = copy.deepcopy(base)
        invalid["initial_state"]["profile"][key] = None
        assert not validator.is_valid(invalid)
        with pytest.raises(ValidationError):
            ProfileContent.model_validate(invalid["initial_state"]["profile"])
    for key, value in (("goal", ""), ("experience", "  "), ("gender", "unknown")):
        invalid = copy.deepcopy(base)
        invalid["initial_state"]["profile"][key] = value
        assert not validator.is_valid(invalid)
        with pytest.raises(ValidationError):
            ProfileContent.model_validate(invalid["initial_state"]["profile"])


def test_rebuild_v7_review_hashes_and_delegated_provenance(dataset):
    for scenario in dataset.scenarios:
        review = scenario["review"]
        assert (review["reviewer"], review["reviewer_type"], review["decision_ref"]) == ("Worker", "assistant", V7_DECISION_REF)
        assert review["content_sha256"] == scenario_digest(scenario, dataset.attachment_hashes(scenario))
    assert dataset.manifest["release"]["reviewer_type"] == "assistant"
    assert dataset.manifest["release"]["decision_ref"] == V7_DECISION_REF
    assert dataset.manifest["release"]["content_sha256"] == release_digest(dataset.manifest)

    forged_scenarios = copy.deepcopy(list(dataset.scenarios))
    forged_scenarios[0]["review"]["decision_ref"] = "optimization/evaluation-rebuild-v6-provenance.md#授权与审阅"
    report = _approval_report(dataset.manifest, list(dataset.queries), list(dataset.qrels), forged_scenarios, dataset.assets)
    assert any("委托审阅来源不符" in issue for issue in report["issues"])

    forged_manifest = copy.deepcopy(dataset.manifest)
    forged_manifest["release"]["decision_ref"] = V7_DECISION_REF + "-forged"
    report = _approval_report(forged_manifest, list(dataset.queries), list(dataset.qrels), list(dataset.scenarios), dataset.assets)
    assert any("release 委托审阅来源不符" in issue for issue in report["issues"])


def test_s_profile_update_01_drops_measurement_date_text_only(dataset):
    first = next(row for row in dataset.scenarios if row["scenario_id"] == "s-profile-update-01")
    assert first["input"]["message"] == first["events"][0]["content"]
    assert "身高170厘米" in first["events"][0]["content"]
    assert "体重70公斤" in first["events"][0]["content"]
    serialized = json.dumps(first, ensure_ascii=False)
    for text in ("body_weight_measured_on", "体重测量日期", "测量日期未知", "测量日期不清楚"):
        assert text not in serialized
    assert "测量日期未知" not in first["rubric"][0]["must_include"]
    assert first["events"][1]["type"] == "confirm"
    assert first["events"][1]["source_event_id"] == first["events"][0]["event_id"]


def _versioned_view(dataset, version: str):
    return replace(
        dataset,
        version_dir=DATA / version,
        manifest={**dataset.manifest, "dataset_version": version},
    )


async def test_current_gate_accepts_v7_and_rejects_v5_v6_before_start(dataset, tmp_path):
    from evaluation.scenarios import (
        _dataset,
        execute_scenario,
        require_current_scenario_dataset,
        run_scenario,
        run_selected,
    )

    require_current_scenario_dataset(dataset)
    assert _dataset(dataset.version_dir).version == "rebuild-v7"
    out_root = tmp_path / "runs"
    out_root.mkdir()
    for version in ("rebuild-v5", "rebuild-v6"):
        historical = _versioned_view(dataset, version)
        with pytest.raises(DatasetError, match="数据版本目录不存在"):
            _dataset(DATA / version)
        with pytest.raises(DatasetError, match="当前业务场景执行要求 rebuild-v7"):
            require_current_scenario_dataset(historical)
        with pytest.raises(DatasetError, match="当前业务场景执行要求 rebuild-v7"):
            await execute_scenario(
                historical, historical.scenarios[0], run_id=f"{version}-execute", root=out_root,
                enable_model=True,
            )
        with pytest.raises(DatasetError, match="当前业务场景执行要求 rebuild-v7"):
            await run_scenario(
                historical, historical.scenarios[0], run_id=f"{version}-run", root=out_root,
                enable_model=False, judge=None, judge_timeout=None,
            )
        with pytest.raises(DatasetError, match="当前业务场景执行要求 rebuild-v7"):
            await run_selected(
                historical, historical.scenarios, run_id=f"{version}-selected", root=out_root,
                enable_model=False, judge=None, judge_timeout=None,
            )
    assert not list(out_root.iterdir())


@pytest.mark.parametrize("version", ["rebuild-v5", "rebuild-v6"])
async def test_sdk_experiments_reject_v5_v6_before_start(dataset, monkeypatch, tmp_path, version):
    import evaluation.langfuse_scenarios as lf_mod
    import evaluation.scenario_platform as sp_mod
    from evaluation.langfuse_scenarios import run_experiment as run_langfuse

    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setattr(lf_mod, "BACKEND", BACKEND, raising=False)
    missing_args = Namespace(dataset=DATA / version, scoring_mode="external", purpose="validation", scenario_id=None)
    with pytest.raises(DatasetError, match="数据版本目录不存在"):
        await run_langfuse(missing_args)
    monkeypatch.setattr(sp_mod, "load_for_evaluation", lambda _: _versioned_view(dataset, version))
    args = Namespace(dataset=tmp_path / version, scoring_mode="external", purpose="validation", scenario_id=None)
    with pytest.raises(DatasetError, match="当前业务场景执行要求 rebuild-v7"):
        await run_langfuse(args)


async def test_scenario_execution_binds_frozen_scenario_and_attachments(dataset, tmp_path):
    from evaluation.scenarios import (
        ScenarioModelUnavailable,
        execute_scenario,
        run_selected,
    )

    current = next(item for item in dataset.scenarios if item["initial_state"]["profile"] is not None)
    unknown = copy.deepcopy(current)
    unknown["scenario_id"] = "s-unknown-01"
    changed = copy.deepcopy(current)
    changed["input"]["message"] += "改写"
    legacy_profile = copy.deepcopy(current)
    legacy_profile["initial_state"]["profile"]["body_weight_measured_on"] = None
    for scenario in (unknown, changed, legacy_profile):
        with pytest.raises(DatasetError, match="场景身份或内容与批准数据不一致"):
            await execute_scenario(dataset, scenario, run_id="invalid", root=tmp_path, enable_model=True)
        with pytest.raises(DatasetError, match="场景身份或内容与批准数据不一致"):
            await run_selected(
                dataset, [scenario], run_id="invalid", root=tmp_path,
                enable_model=False, judge=None, judge_timeout=None,
            )
    assert not list(tmp_path.iterdir())
    with pytest.raises(ScenarioModelUnavailable):
        await execute_scenario(dataset, current, run_id="valid", root=tmp_path, enable_model=False)

    copied_dir = tmp_path / "copy" / "rebuild-v7"
    shutil.copytree(dataset.version_dir, copied_dir)
    copied = load_for_evaluation(copied_dir)
    attached = next(item for item in copied.scenarios if copied.attachment_hashes(item))
    asset_id = next(iter(copied.attachment_hashes(attached)))
    copied.assets[asset_id].write_bytes(b"tampered")
    with pytest.raises(DatasetError, match="场景或附件摘要与批准数据不一致"):
        await execute_scenario(copied, attached, run_id="tampered", root=tmp_path, enable_model=True)
    assert not (tmp_path / attached["scenario_id"]).exists()


async def test_approved_v7_scenario_enters_isolated_execution(dataset, tmp_path, monkeypatch):
    from app import model_config
    from evaluation.scenarios import (
        ScenarioModelUnavailable,
        execute_scenario,
        load_execution,
    )

    monkeypatch.setattr(model_config, "DATA_ROOT", tmp_path / "config")
    scenario = next(item for item in dataset.scenarios if item["initial_state"]["profile"] is not None)
    run_root = tmp_path / "run"
    with pytest.raises(ScenarioModelUnavailable):
        await execute_scenario(dataset, scenario, run_id="current", root=run_root, enable_model=True)
    scenario_root = run_root / scenario["scenario_id"]
    initial = json.loads((scenario_root / "initial-state.json").read_text(encoding="utf-8"))
    assert initial["verified"]["profile_present"] is True
    assert initial["projection"]["profile"]["content"] == scenario["initial_state"]["profile"]
    assert "body_weight_measured_on" not in initial["projection"]["profile"]["content"]
    assert load_execution(scenario_root).status == "blocked"


ADAPTED_PREMISE_SCENARIO_IDS = {
    "s-action-verification-03",
    "s-action-verification-04",
    "s-profile-update-04",
    "s-profile-update-05",
    "s-profile-update-08",
    "s-plan-generation-01",
    "s-plan-generation-05",
    "s-replacement-constraints-02",
}


def test_adapted_legacy_premise_scenarios_explicit_inputs_and_assertions(dataset):
    by_id = {s["scenario_id"]: s for s in dataset.scenarios}
    assert ADAPTED_PREMISE_SCENARIO_IDS <= by_id.keys()

    for sid in ADAPTED_PREMISE_SCENARIO_IDS:
        s = by_id[sid]

        profile = s["initial_state"]["profile"]
        if profile is not None:
            assert set(profile) == PROFILE_KEYS
            assert ProfileContent.model_validate(profile).model_dump() == profile

        references = {(r["checkpoint_id"], r["event_id"]): r["answer"] for r in s["reference"]}
        for rubric in s["rubric"]:
            answer = references[(rubric["checkpoint_id"], rubric["event_id"])]
            assert all(item in answer for item in rubric["must_include"])

        message_events = [e for e in s["events"] if e["type"] == "message"]
        assert message_events and all(e["content"] == s["input"]["message"] for e in message_events)

    msg20 = by_id["s-plan-generation-01"]["input"]["message"]
    assert all(k in msg20 for k in ("徒手", "杠铃", "绳索"))

    msg22 = by_id["s-plan-generation-05"]["input"]["message"]
    assert "0086" in msg22 and ("绳索" in msg22 or "cable" in msg22)

    assert "1373" in by_id["s-replacement-constraints-02"]["input"]["message"]

    s13 = by_id["s-profile-update-08"]
    prior13 = json.dumps(s13["input"]["prior_messages"], ensure_ascii=False)
    assert all(k in prior13 for k in ("杠铃", "绳索", "0086"))
    assert all(k in s13["input"]["message"] for k in ("杠铃", "绳索", "0086"))

    for sid, change_word in (("s-profile-update-04", "减脂"), ("s-profile-update-05", "规律训练一年")):
        s = by_id[sid]
        assert change_word in s["input"]["message"]
        confirms = [e for e in s["events"] if e["type"] == "confirm"]
        assert confirms and all(e["target"]["business_kind"] == "profile" for e in confirms)
        assert all(
            e["target"]["proposal_ref"] == "profile-proposal-e01"
            for e in confirms
        )


def test_integration_selection_uses_v7_scenarios(dataset):
    from evaluation.scenarios import select_scenarios
    from test.check_evaluation_scenarios_integration import VALIDATION_SCENARIOS

    selected = select_scenarios(dataset, VALIDATION_SCENARIOS)
    assert [scenario["scenario_id"] for scenario in selected] == list(VALIDATION_SCENARIOS)
    assert len(selected) == 7


def _rewrite_v7_manifest(version_dir: Path, mutate) -> None:
    path = version_dir / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    mutate(manifest)
    manifest["files"]["scenarios"]["sha256"] = hashlib.sha256(
        (version_dir / "scenarios.jsonl").read_bytes()
    ).hexdigest()
    manifest["release"]["content_sha256"] = release_digest(manifest)
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _read_jsonl(path: Path) -> list[dict]:
    with jsonlines.open(path) as reader:
        return list(reader)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    with jsonlines.open(path, mode="w") as writer:
        writer.write_all(rows)


def test_count_drift_is_rejected_by_formal_baseline(tmp_path):
    short = tmp_path / "short" / "rebuild-v7"
    shutil.copytree(DATA / "rebuild-v7", short)
    rows = _read_jsonl(short / "scenarios.jsonl")
    removed = next(row for row in rows if row["scenario_id"] == "s-confirmation-cancellation-state-08")
    _write_jsonl(short / "scenarios.jsonl", [row for row in rows if row is not removed])
    _rewrite_v7_manifest(short, lambda manifest: manifest["counts"].update(scenarios=39))
    issues = load_for_review(short).review["issues"]
    assert any("正式要求 40" in issue for issue in issues)

    extra = tmp_path / "extra" / "rebuild-v7"
    shutil.copytree(DATA / "rebuild-v7", extra)
    rows = _read_jsonl(extra / "scenarios.jsonl")
    clone = dict(next(row for row in rows if row["scenario_id"] == "s-confirmation-cancellation-state-08"))
    clone["scenario_id"] = "s-extra-01"
    _write_jsonl(extra / "scenarios.jsonl", [*rows, clone])
    _rewrite_v7_manifest(extra, lambda manifest: manifest["counts"].update(scenarios=41))
    issues = load_for_review(extra).review["issues"]
    assert any("正式要求 40" in issue for issue in issues)


def test_category_quota_drift_is_rejected(tmp_path):
    target = tmp_path / "quota" / "rebuild-v7"
    shutil.copytree(DATA / "rebuild-v7", target)
    rows = _read_jsonl(target / "scenarios.jsonl")
    changed = []
    for row in rows:
        if row["scenario_id"] == "s-profile-update-01":
            row = {**row, "tags": ["action_verification", *row["tags"][1:]]}
        changed.append(row)
    _write_jsonl(target / "scenarios.jsonl", changed)
    _rewrite_v7_manifest(target, lambda manifest: None)
    issues = load_for_review(target).review["issues"]
    assert any("类别 profile_update" in issue and "正式配额为 5" in issue for issue in issues)
    assert any("类别 action_verification" in issue and "正式配额为 8" in issue for issue in issues)
