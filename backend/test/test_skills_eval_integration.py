import copy
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langfuse.api import (
    Experiment,
    ExperimentItem,
    ExperimentItemsResponse,
    ExperimentsResponse,
    ExperimentsResponseMeta,
    GetScoresV3Meta,
    GetScoresV3Response,
    NotFoundError,
    ScoreSource,
    ScoreSubjectV3_Trace,
    ScoreV3_Categorical,
)

from evaluation import skills_judge
from evaluation.contracts import BusinessProjection
from evaluation.dataset import (
    SKILLS_EVAL_V1_PATH,
    DatasetError,
    load_skills_evaluation_dataset,
)
from evaluation.scenarios import EventCapture
from evaluation.skills_generation import (
    DATASET,
    EMPTY_STATE,
    GROUPS,
    SCHEMA,
    SampleRecord,
    digest_file,
    group_for_skills_toggle,
    group_prompt,
    identity_digest,
    load_cases,
    seal_record,
    user_input,
)
from evaluation.skills_scoring import (
    BINDING_SCHEMA,
    EVALUATORS,
    FIELD_PATHS,
    INTERFACE,
    JUDGE_MODEL_ENV,
    JUDGE_PROVIDER_ENV,
    KEYS,
    MAPPING,
    MODEL,
    PROGRAMMATIC_CHANNEL,
    PROVIDER,
    QUESTIONS,
    REFERENCE_STATUS,
    SCORE_SEMANTICS,
    WEB_JUDGE_SCORE_SOURCE,
    build_payload,
    load_binding,
    normalize_feedback,
    programmatic_channel_config,
    resolve_judge_config,
    submit,
    sync,
)

VERIFY_STAMP = datetime(2026, 1, 1, tzinfo=UTC)


def test_load_skills_evaluation_dataset_with_ab_toggle():
    ds_on = load_skills_evaluation_dataset(SKILLS_EVAL_V1_PATH, skills_enabled=True)
    ds_off = load_skills_evaluation_dataset(SKILLS_EVAL_V1_PATH, skills_enabled=False)

    assert len(ds_on.cases) == 30
    assert len(ds_on.positive_cases) == 24
    assert len(ds_on.negative_cases) == 6
    assert ds_on.skills_enabled is True and ds_on.ab_group == "auto_skill"
    assert ds_off.skills_enabled is False and ds_off.ab_group == "without_skill"
    assert ds_on.content_sha256 == ds_off.content_sha256
    assert len(ds_on.content_sha256) == 64

    model_inputs = ds_on.model_inputs()
    assert len(model_inputs) == 30
    for item in model_inputs:
        assert set(item) == {"id", "prompt", "context"}
        assert "合成" in item["context"]
        assert "training-theory" not in item["prompt"]
        assert "references/" not in item["prompt"]

    assert group_for_skills_toggle(True) == "A1"
    assert group_for_skills_toggle(False) == "A0"
    with pytest.raises(ValueError, match="布尔值"):
        group_for_skills_toggle("true")  # type: ignore[arg-type]
    with pytest.raises(DatasetError, match="skills_enabled"):
        load_skills_evaluation_dataset(SKILLS_EVAL_V1_PATH, skills_enabled=1)  # type: ignore[arg-type]


def _write_cases(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _raw_cases():
    return [json.loads(line) for line in SKILLS_EVAL_V1_PATH.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (lambda rows: rows.pop(), "固定 30 题"),
        (lambda rows: rows[0].update({"extra": 1}), "字段不匹配"),
        (lambda rows: rows[0]["context"].update({"synthetic": False}), "synthetic"),
        (lambda rows: rows[0]["review"].update({"status": "approved"}), "draft"),
        (lambda rows: rows[0].update({"prompt": "请先读取 references/progression.md"}), "路径指令"),
        (lambda rows: rows[24].update({"topic_paths": ["backend/skills/training-theory/references/myths.md"]}), "should_use_skill"),
        (lambda rows: rows[0].update({"topic_paths": ["backend/skills/training-theory/references/missing.md"]}), "不存在"),
        (lambda rows: rows[0].update({"expected": ["a", "b"]}), "不能少于 3"),
    ],
)
def test_load_skills_evaluation_dataset_rejects_invalid_cases(tmp_path, mutator, match):
    rows = _raw_cases()
    mutator(rows)
    target = tmp_path / "cases.jsonl"
    _write_cases(target, rows)
    with pytest.raises(DatasetError, match=match):
        load_skills_evaluation_dataset(target)


def test_load_skills_evaluation_dataset_rejects_bom_and_empty_line(tmp_path):
    text = SKILLS_EVAL_V1_PATH.read_text(encoding="utf-8")
    bom = tmp_path / "bom.jsonl"
    bom.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
    with pytest.raises(DatasetError, match="BOM"):
        load_skills_evaluation_dataset(bom)

    blank = tmp_path / "blank.jsonl"
    blank.write_text(text + "\n\n", encoding="utf-8")
    with pytest.raises(DatasetError, match="空行"):
        load_skills_evaluation_dataset(blank)


def test_resolve_judge_config_independent_from_generation(monkeypatch):
    monkeypatch.delenv(JUDGE_MODEL_ENV, raising=False)
    monkeypatch.delenv(JUDGE_PROVIDER_ENV, raising=False)
    assert resolve_judge_config() == (PROVIDER, MODEL)

    monkeypatch.setenv(JUDGE_MODEL_ENV, "judge-from-env")
    monkeypatch.setenv(JUDGE_PROVIDER_ENV, "env-provider")
    assert resolve_judge_config() == ("env-provider", "judge-from-env")
    assert resolve_judge_config(model="judge-from-arg", provider="arg-provider") == ("arg-provider", "judge-from-arg")

    override = programmatic_channel_config(model="judge-from-arg", provider="arg-provider")
    assert override["model_name"] == "judge-from-arg"
    assert override["provider"] == "arg-provider"
    assert PROGRAMMATIC_CHANNEL["model_name"] == MODEL
    assert PROGRAMMATIC_CHANNEL["provider"] == PROVIDER

    for bad in ("", "   "):
        with pytest.raises(ValueError, match="judge_model"):
            resolve_judge_config(model=bad)
        with pytest.raises(ValueError, match="judge_provider"):
            resolve_judge_config(provider=bad)


class _MemDataset:
    def __init__(self, name, metadata):
        self.id = str(uuid4())
        self.name = name
        self.metadata = copy.deepcopy(metadata)
        self.items_by_id = {}

    @property
    def items(self):
        return list(self.items_by_id.values())


class _MemDatasetItem:
    def __init__(self, dataset, *, item_id, input, expected_output, metadata):
        self.id = item_id
        self.dataset_id = dataset.id
        self.dataset_name = dataset.name
        self.input = copy.deepcopy(input)
        self.expected_output = copy.deepcopy(expected_output)
        self.metadata = copy.deepcopy(metadata)


class _MemClient:
    project_id = "project-1"

    def __init__(self):
        self.datasets = {}
        self.experiments = {}
        self.score_rows = []
        self.api = SimpleNamespace(
            experiments=SimpleNamespace(
                list=lambda *, from_start_time, id=None, name=None, **kw: ExperimentsResponse(
                    data=[e.experiment for e in self.experiments.values() if (id is None or e.experiment.id == id) and (name is None or e.experiment.name == name)],
                    meta=ExperimentsResponseMeta(cursor=None),
                ),
                list_items=lambda *, from_start_time, experiment_id=None, **kw: ExperimentItemsResponse(
                    data=list(self.experiments[experiment_id].items),
                    meta=ExperimentsResponseMeta(cursor=None),
                ),
            ),
            scores=SimpleNamespace(
                get_many=lambda *, trace_id=None, experiment_id=None, **kw: GetScoresV3Response(
                    data=[r[2] for r in self.score_rows if (trace_id is None or r[1] == trace_id) and (experiment_id is None or r[0] == experiment_id)],
                    meta=GetScoresV3Meta(limit=100, cursor=None),
                )
            ),
        )

    def get_dataset(self, name):
        if name not in self.datasets:
            raise NotFoundError({})
        return self.datasets[name]

    def create_dataset(self, *, name, description=None, metadata=None, **kw):
        ds = _MemDataset(name, metadata or {})
        self.datasets[name] = ds
        return ds

    def create_dataset_item(self, *, dataset_name, id=None, input=None, expected_output=None, metadata=None, **kw):
        ds = self.datasets[dataset_name]
        item = _MemDatasetItem(ds, item_id=id, input=input, expected_output=expected_output, metadata=metadata)
        ds.items_by_id[id] = item
        return item

    def run_experiment(self, *, name, run_name=None, description=None, data, task, metadata=None, **kw):
        exp_id = "exp-" + uuid4().hex[:12]
        items = [
            ExperimentItem(
                id=str(uuid4()),
                trace_id="trace-" + uuid4().hex[:12],
                start_time=VERIFY_STAMP,
                end_time=VERIFY_STAMP,
                level="DEFAULT",
                environment="default",
                experiment_id=exp_id,
                experiment_name=run_name,
                experiment_item_id=item.id,
                input=item.input,
                output=task(item=item),
            )
            for item in data
        ]
        exp = Experiment(
            id=exp_id,
            name=run_name,
            description=description,
            start_time=VERIFY_STAMP,
            end_time=VERIFY_STAMP,
            item_count=len(items),
            dataset_id=data[0].dataset_id,
            metadata=copy.deepcopy(metadata),
        )
        self.experiments[exp_id] = SimpleNamespace(experiment=exp, items=items)
        return SimpleNamespace(experiment_id=exp_id, run_name=run_name, experiment_url="https://cloud.langfuse.test/exp", item_results=[])

    def create_score(self, *, name, value, trace_id=None, score_id=None, comment=None, metadata=None, timestamp=None, **kw):
        score = ScoreV3_Categorical(
            value=value,
            id=score_id or str(uuid4()),
            project_id=self.project_id,
            name=name,
            source=ScoreSource.API,
            timestamp=timestamp or VERIFY_STAMP,
            environment="default",
            created_at=VERIFY_STAMP,
            updated_at=VERIFY_STAMP,
            comment=comment,
            metadata=copy.deepcopy(metadata),
            subject=ScoreSubjectV3_Trace(id=trace_id),
        )
        exp_id = next(e.experiment.id for e in self.experiments.values() if any(i.trace_id == trace_id for i in e.items))
        self.score_rows.append((exp_id, trace_id, score))
        return score


def _setup_run(tmp_path):
    root = tmp_path / "offline-judge"
    root.mkdir()
    cases = load_cases()
    identity = {
        "schema_version": SCHEMA,
        "expected_samples": 90,
        "groups": GROUPS,
        "data_sha256": digest_file(DATASET),
        "reference_status": REFERENCE_STATUS,
        "cases": {case.id: identity_digest(case.model_dump()) for case in cases},
    }
    doc = {"run_id": root.name, "identity": identity, "identity_sha256": identity_digest(identity)}
    (root / "run.json").write_text(json.dumps(doc), encoding="utf-8")
    case = cases[0]
    prompt = group_prompt("A1")
    req_dir = root / "A1" / case.id / "model-calls"
    req_dir.mkdir(parents=True)
    req_path = req_dir / "0000.json"
    req_path.write_text(json.dumps({"system": prompt, "messages": [{"role": "user", "content": case.prompt}]}, ensure_ascii=False), encoding="utf-8")
    event = EventCapture(
        run_id=root.name, scenario_id=case.id, event_id="message", event_type="message",
        source_event_id=None, session_id=str(uuid4()), operation_id=None, request_entry_id=None,
        terminal_status="completed", terminal_event="message", answer_text="离线答案。",
        answer_message_id="msg-1", before=BusinessProjection(), after=BusinessProjection(),
    )
    record = seal_record(SampleRecord(
        run_id=root.name, group="A1", case_id=case.id,
        identity_sha256=doc["identity_sha256"], case_sha256=identity["cases"][case.id],
        user_input=user_input(case), initial_state=EMPTY_STATE, selected_knowledge=[],
        system_prompt=prompt, session_id=str(uuid4()),
        started_at="2026-01-01T00:00:00+00:00", finished_at="2026-01-01T00:00:05+00:00",
        status="completed", error=None, event=event,
        model_requests=[{
            "sequence": 0, "call_kind": "normal", "message_id": "msg-1", "compaction_id": None,
            "api": "anthropic", "provider": "glm", "model": "gen-model-x",
            "request_sha256": digest_file(req_path), "request_path": "model-calls/0000.json",
            "status": "stop", "input_tokens": 10, "output_tokens": 5, "request_file": "model-calls/0000.json",
        }],
        model_call_count=1, retrieval=[],
    ))
    (root / "A1" / case.id / "sample.json").write_text(record.model_dump_json(), encoding="utf-8")
    binding_path = root / "binding-input.json"
    binding_path.write_text(json.dumps({
        "schema_version": BINDING_SCHEMA, "provider": PROVIDER, "model": MODEL,
        "interface": INTERFACE, "questions": QUESTIONS, "state_mapping": MAPPING,
        "field_paths": FIELD_PATHS, "output_contract": "categorical_pair_v2",
        "score_semantics": SCORE_SEMANTICS,
        "evaluators": {k: {**EVALUATORS[k], "identity": "declared_binding_material"} for k in KEYS},
        "web_judge_score_source": WEB_JUDGE_SCORE_SOURCE,
        "programmatic_channel": PROGRAMMATIC_CHANNEL,
        "verified_by": "offline", "verified_at": "2026-01-01T00:00:00+00:00",
        "verification_evidence_ref": "offline-ref",
    }, ensure_ascii=False), encoding="utf-8")
    return root, binding_path


def test_run_judge_uses_independent_judge_model_and_env(tmp_path, monkeypatch):
    root, binding_path = _setup_run(tmp_path)
    client = _MemClient()
    sync(root, client)
    receipt = submit(root, binding_path, client, confirm_cost=True)
    payload = build_payload(root)
    row = payload["rows"][0]
    trace_id = receipt["runs"][row["row_id"]]

    seen_models: list[str] = []

    class _StubCompletions:
        def create(self, *, model, messages, response_format, temperature):
            seen_models.append(model)
            key = next(k for k in KEYS if f'"{k}"' in messages[0]["content"])
            cat = "pass" if key == KEYS[0] else "absent"
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({key: cat, "comment": "ok"})))],
                usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
            )

    stub_openai = SimpleNamespace(chat=SimpleNamespace(completions=_StubCompletions()))
    monkeypatch.setenv(JUDGE_MODEL_ENV, "env-judge-model")
    monkeypatch.setenv(JUDGE_PROVIDER_ENV, "env-judge-provider")

    skills_judge.run_judge(
        source=root,
        group=None,
        limit=10,
        langfuse_client=client,
        openai_client=stub_openai,
        judge_model="explicit-judge-model",
        judge_provider="explicit-provider",
    )
    assert seen_models == ["explicit-judge-model", "explicit-judge-model"]
    assert all(entry[2].metadata["model_name"] == "explicit-judge-model" for entry in client.score_rows)
    assert all(entry[2].metadata["ls_provider"] == "explicit-provider" for entry in client.score_rows)

    binding = load_binding(binding_path)
    raw = [entry[2].model_dump(mode="json") for entry in client.score_rows]
    normalized = normalize_feedback(
        raw, row, trace_id, binding,
        expected_provider="explicit-provider",
        expected_model="explicit-judge-model",
    )
    assert normalized["results"][KEYS[0]]["category"] == "pass"
    assert normalized["results"][KEYS[1]]["category"] == "absent"

    # When kwargs are omitted, env overrides take effect independently of generation model ("gen-model-x").
    client.score_rows.clear()
    seen_models.clear()
    skills_judge.run_judge(
        source=root,
        group=None,
        limit=10,
        langfuse_client=client,
        openai_client=stub_openai,
    )
    assert seen_models == ["env-judge-model", "env-judge-model"]
    assert all(entry[2].metadata["model_name"] == "env-judge-model" for entry in client.score_rows)
    assert all(entry[2].metadata["ls_provider"] == "env-judge-provider" for entry in client.score_rows)
