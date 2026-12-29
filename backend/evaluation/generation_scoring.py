import asyncio
import hashlib
import json
import math
import numbers
import os
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from importlib.metadata import version
from typing import Annotated, Any, Literal, TypeAlias
from urllib.parse import urlsplit

import httpx
from langchain_core.callbacks import BaseCallbackHandler
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field, model_validator
from ragas import SingleTurnSample as _RagasSingleTurnSample
from ragas import __version__ as RAGAS_VERSION
from ragas import _analytics as ragas_analytics
from ragas.callbacks import ChainRun, RagasTracer
from ragas.llms.base import BaseRagasLLM, LangchainLLMWrapper
from ragas.metrics import FactualCorrectness, Faithfulness
from ragas.run_config import RunConfig

from app.agent.cache_observation import sanitize_endpoint
from app.ai.types import ReasoningEffort
from app.model_config import ModelConfig
from evaluation.contracts import (
    GENERATION_METRICS,
    CheckpointResult,
    ContextItem,
    EvaluationContract,
    EvidenceLink,
    GenerationCheckpoint,
    GenerationMetric,
    JudgeIdentity,
    MetricApplicability,
    MetricName,
    MetricOutcome,
    NonEmptyText,
    Sha256,
)


def _chk(bad: bool, message: str, exc: type[Exception] = ValueError) -> None:
    if bad:
        raise exc(message)

class GenerationScoringError(Exception):
    pass
class JudgeConfigError(GenerationScoringError, ValueError):
    pass
class InvalidJudgeConfig(JudgeConfigError):
    pass
class InvalidTimeout(GenerationScoringError, ValueError):
    pass
class InvalidGenerationScore(GenerationScoringError, ValueError):
    pass
class MissingScoringInput(GenerationScoringError, ValueError):
    pass
class RagasTelemetryError(GenerationScoringError):
    pass

RAGAS_TELEMETRY_VARIABLE = "RAGAS_DO_NOT_TRACK"

def ensure_ragas_tracking_disabled() -> None:
    # Ragas 会缓存 do_not_track 的首次读取结果；覆盖环境值后必须清除缓存再校验。
    os.environ[RAGAS_TELEMETRY_VARIABLE] = "true"
    ragas_analytics.do_not_track.cache_clear()
    _chk(ragas_analytics.do_not_track() is not True, "无法关闭 Ragas 使用统计上报，拒绝执行生成评分", RagasTelemetryError)

@dataclass(frozen=True)
class JudgeConfig:
    model: str
    base_url: str
    api_key: str = field(repr=False)
    api: str = "openai-completions"
    provider: str | None = None
    thinking: ReasoningEffort = "high"
    def __post_init__(self) -> None:
        _chk(self.api != "openai-completions", f"Ragas 裁判不支持协议: {self.api}", InvalidJudgeConfig)
        for value, label in ((self.model, "裁判模型"), (self.base_url, "裁判服务地址"), (self.api_key, "裁判 API Key")):
            _chk(not value or value != value.strip(), f"{label}必须为非空白内容", InvalidJudgeConfig)
        try:
            parts = urlsplit(self.base_url)
        except ValueError as error:
            raise InvalidJudgeConfig("裁判服务地址不是合法 URL") from error
        _chk(parts.username is not None or parts.password is not None, "裁判服务地址不得包含 userinfo 凭据", InvalidJudgeConfig)
        _chk(bool(parts.query or parts.fragment), "裁判服务地址不得包含 query 或 fragment", InvalidJudgeConfig)
        try:
            url = httpx.URL(self.base_url)
        except httpx.InvalidURL as error:
            raise InvalidJudgeConfig("裁判服务地址不是合法 URL") from error
        _chk(url.scheme not in ("http", "https") or not url.host, "裁判服务地址必须为 HTTP(S) URL", InvalidJudgeConfig)
    @classmethod
    def from_model_config(cls, config: ModelConfig) -> "JudgeConfig":
        return cls(model=config.model, base_url=config.base_url, api_key=config.api_key, api=config.api, provider=config.provider, thinking=config.thinking)

def _finite_real(value: object, exc_cls: type[Exception], non_real_msg: str, non_finite_msg: str) -> float:
    _chk(isinstance(value, bool) or not isinstance(value, numbers.Real), non_real_msg, exc_cls)
    try:
        number = float(value)
    except OverflowError as error:
        raise exc_cls(non_finite_msg) from error
    _chk(not math.isfinite(number), non_finite_msg, exc_cls)
    return number

def validate_timeout(value: object) -> float:
    number = _finite_real(value, InvalidTimeout, "timeout 必须是有限正数", "timeout 必须是有限正数")
    _chk(number <= 0, "timeout 必须是有限正数", InvalidTimeout)
    return number

def validate_score(value: object) -> float:
    number = _finite_real(value, InvalidGenerationScore, f"评分必须为实数，实际类型为 {type(value).__name__}", "评分必须为有限数值")
    _chk(not 0.0 <= number <= 1.0, f"评分必须在 0 到 1 之间，实际为 {number}", InvalidGenerationScore)
    return number

def failure_text(error: BaseException | str) -> str:
    text = (f"{type(error).__name__}: {error}" if str(error) else type(error).__name__) if isinstance(error, BaseException) else error.strip()
    _chk(not text, "失败依据不得为空")
    return text

def failed_outcome(metric: MetricName, error: BaseException | str) -> MetricOutcome:
    return MetricOutcome(metric=metric, status="failed", error=failure_text(error))

def _check_truncation(truncated: bool, omitted_chars: int | None, prefix: str) -> None:
    _chk(truncated and omitted_chars is None, f"{prefix}整体裁剪必须记录省略字符数")
    _chk(not truncated and omitted_chars is not None, f"{prefix}未整体裁剪时不得记录省略字符数")

class ScoringInput(EvaluationContract):
    response: NonEmptyText
    user_input: NonEmptyText | None = None
    retrieved_contexts: list[NonEmptyText] | None = None
    reference: NonEmptyText | None = None
    contexts_truncated: bool = False
    contexts_omitted_chars: int | None = Field(default=None, ge=0)
    @model_validator(mode="after")
    def validate_shape(self) -> "ScoringInput":
        if self.reference is not None:
            _chk(self.user_input is not None or self.retrieved_contexts is not None or self.contexts_truncated or self.contexts_omitted_chars is not None, "事实正确性输入不得携带上下文、用户输入或裁剪信息")
        else:
            _chk(self.user_input is None or self.retrieved_contexts is None, "忠实性输入必须携带用户输入与实际上下文")
            _check_truncation(self.contexts_truncated, self.contexts_omitted_chars, "上下文")
        return self

class FaithfulnessParameters(EvaluationContract):
    kind: Literal["faithfulness"] = "faithfulness"
    name: NonEmptyText
    max_retries: int = Field(ge=0)
class FactualCorrectnessParameters(EvaluationContract):
    kind: Literal["factual_correctness"] = "factual_correctness"
    name: NonEmptyText
    mode: Literal["precision", "recall", "f1"]
    beta: float
    atomicity: Literal["low", "high"]
    coverage: Literal["low", "high"]
    language: NonEmptyText
MetricParameters: TypeAlias = Annotated[FaithfulnessParameters | FactualCorrectnessParameters, Field(discriminator="kind")]

class PromptFingerprint(EvaluationContract):
    name: NonEmptyText
    sha256: Sha256
    instruction: NonEmptyText
    language: NonEmptyText
    input_model: NonEmptyText
    output_model: NonEmptyText
    example_count: int = Field(ge=0)
class RagasRunConfigEvidence(EvaluationContract):
    timeout_seconds: float = Field(gt=0)
    max_retries: int = Field(ge=0)
    max_wait_seconds: float = Field(ge=0)
    max_workers: int = Field(ge=1)
    exception_types: list[NonEmptyText] = Field(min_length=1)
class JudgeCallEvidence(EvaluationContract):
    sequence: int = Field(ge=0)
    parent_run_id: NonEmptyText | None = None
    prompt_name: NonEmptyText | None = None
    prompt: NonEmptyText
    prompt_sha256: Sha256
    output: NonEmptyText | None = None
    error: NonEmptyText | None = None
class ChainStepEvidence(EvaluationContract):
    run_id: NonEmptyText
    parent_run_id: NonEmptyText | None = None
    name: NonEmptyText
    inputs_json: NonEmptyText
    outputs_json: NonEmptyText | None = None
    error: NonEmptyText | None = None

class _MetricEvidenceBase(EvaluationContract):
    checkpoint: EvidenceLink
    metric: GenerationMetric
    metric_class: NonEmptyText
    metric_parameters: MetricParameters
    metric_version: Sha256
    ragas_version: NonEmptyText
    dependency_versions: dict[str, NonEmptyText]
    judge_model: NonEmptyText
    judge_base_url: NonEmptyText
    judge_timeout_seconds: float = Field(gt=0)
    judge_sdk_max_retries: int = Field(ge=0)
    judge_temperature: float
    ragas_run_config: RagasRunConfigEvidence
    prompt_fingerprints: list[PromptFingerprint] = Field(min_length=1)
    prompt_digest: Sha256
    scoring_input: ScoringInput
    contexts: list[ContextItem] = Field(default_factory=list)
    model_input_truncated: bool = False
    model_input_omitted_chars: int | None = Field(default=None, ge=0)
    judge_calls: list[JudgeCallEvidence] = Field(default_factory=list)
    chain_steps: list[ChainStepEvidence] = Field(default_factory=list)
    score: float | None = Field(default=None, ge=0, le=1)
    error: NonEmptyText | None = None
    def _validate_metric_shape(self, noun: str) -> None:
        _chk(self.metric_parameters.kind != self.metric, "指标参数类型必须与指标名称一致")
        if self.metric == "faithfulness":
            _chk(self.scoring_input.reference is not None, f"忠实性{noun}不得把 reference 作为评分输入")
            _chk(not self.contexts, f"忠实性{noun}必须保留实际模型输入上下文")
        else:
            _chk(self.scoring_input.reference is None, f"事实正确性{noun}必须保留 reference 输入")
            _chk(bool(self.contexts), f"事实正确性{noun}不得携带实际模型输入上下文")
            _chk(self.model_input_truncated or self.model_input_omitted_chars is not None, f"事实正确性{noun}不得携带上下文裁剪信息")
        _check_truncation(self.model_input_truncated, self.model_input_omitted_chars, "模型输入")

class GenerationMetricEvidence(_MetricEvidenceBase):
    @model_validator(mode="after")
    def validate_evidence(self) -> "GenerationMetricEvidence":
        _chk((self.score is None) == (self.error is None), "指标证据必须且只能包含评分或错误依据")
        self._validate_metric_shape("证据")
        return self

class GenerationScoringResult(EvaluationContract):
    result: CheckpointResult
    evidence: list[GenerationMetricEvidence] = Field(default_factory=list)
    @model_validator(mode="after")
    def validate_correspondence(self) -> "GenerationScoringResult":
        metrics = [item.metric for item in self.evidence]
        _chk(len(set(metrics)) != len(metrics), "同一检查点的指标证据不得重复")
        succeeded = {o.metric: o.score for o in self.result.outcomes if o.status == "succeeded"}
        evidence_scores = {}
        for item in self.evidence:
            _chk(item.checkpoint != self.result.checkpoint, "证据检查点身份必须与结果一致")
            _chk(item.error is not None, "成功结果不得关联带 error 的证据")
            _chk(item.score is None, "成功结果必须关联包含评分的证据")
            evidence_scores[item.metric] = item.score
        _chk(set(evidence_scores) != set(succeeded), "证据必须与成功指标一一对应")
        for metric, score in succeeded.items():
            _chk(evidence_scores[metric] != score, f"{metric} 的结果分数与证据分数不一致")
        return self

class ScoringAttemptSnapshot(_MetricEvidenceBase):
    status: Literal["in_progress", "succeeded", "failed"]
    @model_validator(mode="after")
    def validate_attempt(self) -> "ScoringAttemptSnapshot":
        self._validate_metric_shape("尝试")
        _chk(self.status == "in_progress" and (self.score is not None or self.error is not None), "进行中的尝试不得包含评分或错误依据")
        _chk(self.status == "succeeded" and (self.score is None or self.error is not None), "成功尝试必须包含评分且不得包含错误依据")
        _chk(self.status == "failed" and self.error is None, "失败尝试必须包含错误依据")
        return self

@dataclass
class MetricPlan:
    metric: GenerationMetric
    applicability: MetricApplicability
    sample: _RagasSingleTurnSample | None
    scoring_input: ScoringInput | None

@dataclass
class JudgeCall:
    run_id: str
    parent_run_id: str | None
    prompt: str
    output: str | None = None
    error: str | None = None
    prompt_name: str | None = None

class JudgeCallRecorder(BaseCallbackHandler):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[JudgeCall] = []
        self._by_run: dict[str, JudgeCall] = {}
    def _start(self, run_id: uuid.UUID, parent_run_id: uuid.UUID | None, prompt: str) -> None:
        call = JudgeCall(run_id=str(run_id), parent_run_id=None if parent_run_id is None else str(parent_run_id), prompt=prompt)
        self.calls.append(call)
        self._by_run[call.run_id] = call
    def _end(self, run_id: uuid.UUID, response: Any) -> None:
        if (call := self._by_run.get(str(run_id))) is not None:
            texts = [text for batch in response.generations for g in batch if (text := getattr(g, "text", None)) is not None]
            call.output = "\n".join(texts) if texts else None
    def _fail(self, run_id: uuid.UUID, error: BaseException) -> None:
        if (call := self._by_run.get(str(run_id))) is not None:
            call.error = failure_text(error)
    def on_llm_start(self, serialized: dict[str, Any], prompts: list[str], *, run_id: uuid.UUID, parent_run_id: uuid.UUID | None = None, **kwargs: Any) -> None:
        self._start(run_id, parent_run_id, "\n".join(prompts))
    def on_chat_model_start(self, serialized: dict[str, Any], messages: list[list[Any]], *, run_id: uuid.UUID, parent_run_id: uuid.UUID | None = None, **kwargs: Any) -> None:
        self._start(run_id, parent_run_id, "\n".join(m.text for batch in messages for m in batch))
    def on_llm_end(self, response: Any, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        self._end(run_id, response)
    def on_chat_model_end(self, response: Any, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        self._end(run_id, response)
    def on_llm_error(self, error: BaseException, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        self._fail(run_id, error)
    def on_chat_model_error(self, error: BaseException, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        self._fail(run_id, error)

def _evidence_kwargs(checkpoint: GenerationCheckpoint, plan: MetricPlan, metric: Faithfulness | FactualCorrectness, judge: JudgeConfig, run_config: RunConfig, *, timeout: float, score: float | None, error: str | None, judge_calls: Sequence[JudgeCall], trace: Mapping[str, ChainRun] | None) -> dict[str, Any]:
    parameters, fingerprints, is_faith = metric_parameters(metric), prompt_fingerprints(metric), plan.metric == "faithfulness"
    return {
        "checkpoint": checkpoint.checkpoint, "metric": plan.metric, "metric_class": type(metric).__name__,
        "metric_parameters": parameters, "metric_version": metric_version(metric, parameters),
        "ragas_version": RAGAS_VERSION, "dependency_versions": dependency_versions(),
        "judge_model": judge.model, "judge_base_url": sanitize_endpoint(judge.base_url),
        "judge_timeout_seconds": timeout, "judge_sdk_max_retries": 0, "judge_temperature": 1e-8,
        "ragas_run_config": ragas_run_config_evidence(run_config),
        "prompt_fingerprints": fingerprints, "prompt_digest": prompt_digest(fingerprints),
        "scoring_input": plan.scoring_input, "contexts": list(checkpoint.model_input.items) if is_faith else [],
        "model_input_truncated": checkpoint.model_input.truncated if is_faith else False,
        "model_input_omitted_chars": checkpoint.model_input.omitted_chars if is_faith else None,
        "judge_calls": _judge_call_evidence(judge_calls), "chain_steps": _chain_steps(trace), "score": score, "error": error,
    }

@dataclass
class ScoringAttempt:
    checkpoint: GenerationCheckpoint
    plan: MetricPlan
    metric: Faithfulness | FactualCorrectness
    judge: JudgeConfig
    run_config: RunConfig
    timeout: float
    recorder: JudgeCallRecorder
    tracer: RagasTracer
    status: Literal["in_progress", "succeeded", "failed"] = "in_progress"
    score: float | None = None
    error: str | None = None
    def _sync_prompt_names(self) -> None:
        for call in self.recorder.calls:
            if call.parent_run_id is not None and (chain := self.tracer.traces.get(call.parent_run_id)) is not None:
                call.prompt_name = chain.name
    @property
    def judge_calls(self) -> list[JudgeCallEvidence]:
        self._sync_prompt_names()
        return _judge_call_evidence(self.recorder.calls)
    @property
    def chain_steps(self) -> list[ChainStepEvidence]:
        return _chain_steps(self.tracer.traces)
    def succeed(self, score: float) -> None:
        _chk(self.status != "in_progress", "评分尝试已结束", RuntimeError)
        self.score, self.error, self.status = validate_score(score), None, "succeeded"
    def fail(self, error: BaseException | str, *, preserve_score: bool = False) -> None:
        self.error = failure_text(error)
        if not preserve_score:
            self.score = None
        self.status = "failed"
    def snapshot(self) -> ScoringAttemptSnapshot:
        _chk(self.plan.scoring_input is None, f"指标未准备评分输入: {self.plan.metric}", MissingScoringInput)
        self._sync_prompt_names()
        return ScoringAttemptSnapshot(status=self.status, **_evidence_kwargs(self.checkpoint, self.plan, self.metric, self.judge, self.run_config, timeout=validate_timeout(self.timeout), score=self.score, error=self.error, judge_calls=self.recorder.calls, trace=self.tracer.traces))
    def to_evidence(self) -> GenerationMetricEvidence:
        _chk(self.status == "in_progress", "评分尝试尚未结束", RuntimeError)
        self._sync_prompt_names()
        return build_metric_evidence(self.checkpoint, self.plan, self.metric, self.judge, self.run_config, timeout=self.timeout, score=self.score if self.status == "succeeded" else None, error=self.error if self.status == "failed" else None, judge_calls=self.recorder.calls, trace=self.tracer.traces)

def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

def _json_safe(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _json_safe(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, Enum):
        return _json_safe(value.value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, (float, numbers.Real)):
        number = float(value)
        _chk(not math.isfinite(number), "证据不允许非有限数值")
        return number
    if hasattr(value, "item"):
        return _json_safe(value.item())
    raise TypeError(f"无法序列化证据类型: {type(value).__name__}")

def dependency_versions() -> dict[str, str]:
    return {name: version(name) for name in ("ragas", "langchain-core", "langchain-openai", "openai")}

def prompt_fingerprints(metric: Faithfulness | FactualCorrectness) -> list[PromptFingerprint]:
    prompts, result = metric.get_prompts(), []
    for name in sorted(prompts):
        p = prompts[name]
        payload = {"name": p.name, "language": p.language, "instruction": p.instruction, "input_model": p.input_model.__name__, "output_model": p.output_model.__name__, "input_schema": p.input_model.model_json_schema(), "output_schema": p.output_model.model_json_schema(), "examples": [{"input": i.model_dump(mode="json"), "output": o.model_dump(mode="json")} for i, o in p.examples]}
        result.append(PromptFingerprint(name=p.name, sha256=_sha256_text(_canonical_json(payload)), instruction=p.instruction, language=p.language, input_model=p.input_model.__name__, output_model=p.output_model.__name__, example_count=len(p.examples)))
    return result

def prompt_digest(fingerprints: Sequence[PromptFingerprint]) -> str:
    return _sha256_text(_canonical_json([{"name": i.name, "sha256": i.sha256} for i in sorted(fingerprints, key=lambda i: i.name)]))

def metric_parameters(metric: Faithfulness | FactualCorrectness) -> FaithfulnessParameters | FactualCorrectnessParameters:
    if isinstance(metric, Faithfulness):
        return FaithfulnessParameters(name=metric.name, max_retries=metric.max_retries)
    if isinstance(metric, FactualCorrectness):
        return FactualCorrectnessParameters(name=metric.name, mode=metric.mode, beta=metric.beta, atomicity=metric.atomicity, coverage=metric.coverage, language=metric.language)
    raise TypeError(f"不支持的 Ragas 指标类型: {type(metric).__name__}")

def metric_version(metric: Faithfulness | FactualCorrectness, parameters: FaithfulnessParameters | FactualCorrectnessParameters) -> str:
    return _sha256_text(_canonical_json({"metric": parameters.kind, "metric_class": type(metric).__name__, "parameters": parameters.model_dump(mode="json"), "ragas_version": dependency_versions()["ragas"]}))

def ragas_run_config_evidence(run_config: RunConfig) -> RagasRunConfigEvidence:
    items = run_config.exception_types if isinstance(run_config.exception_types, tuple) else (run_config.exception_types,)
    return RagasRunConfigEvidence(timeout_seconds=float(run_config.timeout), max_retries=run_config.max_retries, max_wait_seconds=float(run_config.max_wait), max_workers=run_config.max_workers, exception_types=[i.__name__ if isinstance(i, type) else type(i).__name__ for i in items])

def build_metric_plan(checkpoint: GenerationCheckpoint) -> tuple[MetricPlan, ...]:
    applicability = {row.metric: row for row in checkpoint.applicability}
    _chk(set(applicability) != set(GENERATION_METRICS), "生成检查点必须逐项声明 Faithfulness 与 FactualCorrectness", MissingScoringInput)
    ragas_input = checkpoint.ragas_input() if any(r.applicable for r in applicability.values()) else None
    plans = []
    for metric in GENERATION_METRICS:
        row = applicability[metric]
        if not row.applicable:
            plans.append(MetricPlan(metric, row, None, None))
            continue
        _chk(ragas_input is None, f"适用指标缺少 Ragas 输入: {metric}", MissingScoringInput)
        if metric == "faithfulness":
            contexts = list(ragas_input.contexts)
            sample = _RagasSingleTurnSample(user_input=checkpoint.user_input.message, response=ragas_input.answer, retrieved_contexts=contexts)
            scoring_input = ScoringInput(response=ragas_input.answer, user_input=checkpoint.user_input.message, retrieved_contexts=contexts, contexts_truncated=checkpoint.model_input.truncated, contexts_omitted_chars=checkpoint.model_input.omitted_chars)
        elif metric == "factual_correctness":
            sample = _RagasSingleTurnSample(response=ragas_input.answer, reference=ragas_input.reference)
            scoring_input = ScoringInput(response=ragas_input.answer, reference=ragas_input.reference)
        else:
            raise ValueError(f"未知生成指标: {metric}")
        plans.append(MetricPlan(metric, row, sample, scoring_input))
    return tuple(plans)

def _build_metric(metric: GenerationMetric) -> Faithfulness | FactualCorrectness:
    if metric == "faithfulness":
        return Faithfulness()
    if metric == "factual_correctness":
        return FactualCorrectness()
    raise ValueError(f"未知生成指标: {metric}")

def _chain_steps(trace: Mapping[str, ChainRun] | None) -> list[ChainStepEvidence]:
    steps = []
    for chain in (trace or {}).values():
        _chk(not isinstance(chain, ChainRun), "trace 必须由 Ragas ChainRun 组成", TypeError)
        steps.append(ChainStepEvidence(run_id=chain.run_id, parent_run_id=chain.parent_run_id, name=chain.name, inputs_json=_canonical_json(_json_safe(chain.inputs)), outputs_json=_canonical_json(_json_safe(chain.outputs)) if chain.outputs else None))
    return steps

def _judge_call_evidence(calls: Sequence[JudgeCall]) -> list[JudgeCallEvidence]:
    return [JudgeCallEvidence(sequence=i, parent_run_id=c.parent_run_id, prompt_name=c.prompt_name, prompt=c.prompt, prompt_sha256=_sha256_text(c.prompt), output=c.output, error=c.error) for i, c in enumerate(calls)]

def build_metric_evidence(checkpoint: GenerationCheckpoint, plan: MetricPlan, metric: Faithfulness | FactualCorrectness, judge: JudgeConfig, run_config: RunConfig, *, timeout: float, score: float | None = None, error: str | None = None, judge_calls: Sequence[JudgeCall] = (), trace: Mapping[str, ChainRun] | None = None) -> GenerationMetricEvidence:
    _chk(plan.sample is None or plan.scoring_input is None, f"指标未准备评分输入: {plan.metric}", MissingScoringInput)
    effective_timeout = validate_timeout(timeout)
    _chk((score is None) == (error is None), "指标证据必须包含评分或错误依据" if score is None else "指标证据不得同时包含评分与错误依据")
    return GenerationMetricEvidence(**_evidence_kwargs(checkpoint, plan, metric, judge, run_config, timeout=effective_timeout, score=None if score is None else validate_score(score), error=None if error is None else failure_text(error), judge_calls=judge_calls, trace=trace))

def run_judge_identity(evidence: Sequence[GenerationMetricEvidence]) -> JudgeIdentity:
    items = list(evidence)
    _chk(not items, "生成评分身份至少需要一个指标证据")
    models = {i.judge_model for i in items}
    _chk(len(models) != 1, f"同一运行存在多个裁判模型身份: {sorted(models)}")
    by_metric: dict[GenerationMetric, dict[str, set[str]]] = {}
    for item in items:
        v = by_metric.setdefault(item.metric, {"metric": set(), "prompt": set()})
        v["metric"].add(item.metric_version)
        v["prompt"].add(item.prompt_digest)
    pairs = []
    for metric in sorted(by_metric):
        v = by_metric[metric]
        _chk(len(v["metric"]) != 1, f"同一指标的配置版本冲突: {metric}")
        _chk(len(v["prompt"]) != 1, f"同一指标的 prompt 版本冲突: {metric}")
        pairs.append([metric, next(iter(v["metric"]))])
    return JudgeIdentity(model=next(iter(models)), prompt_version=_sha256_text(_canonical_json(sorted({i.prompt_digest for i in items}))), metric_version=_sha256_text(_canonical_json(pairs)))

class GenerationScoringSession:
    def __init__(self, judge: JudgeConfig | None = None, *, timeout: float | None = None, on_outcome: Callable[[MetricOutcome], None] | None = None) -> None:
        self._judge, self._timeout, self._on_outcome = judge, timeout, on_outcome
        self._http: httpx.AsyncClient | None = None
        self._chat: ChatOpenAI | None = None
        self._llm: BaseRagasLLM | None = None
        self._run_config: RunConfig | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False
        self._outcomes: list[MetricOutcome] = []
        self._evidence: list[GenerationMetricEvidence] = []
        self._attempts: list[ScoringAttempt] = []
        self._current_attempt: ScoringAttempt | None = None
    @property
    def outcomes(self) -> tuple[MetricOutcome, ...]:
        return tuple(self._outcomes)
    @property
    def evidence(self) -> tuple[GenerationMetricEvidence, ...]:
        return tuple(self._evidence)
    @property
    def attempts(self) -> tuple[ScoringAttempt, ...]:
        return tuple(self._attempts)
    @property
    def current_attempt(self) -> ScoringAttempt | None:
        return self._current_attempt
    @property
    def closed(self) -> bool:
        return self._closed
    async def __aenter__(self) -> "GenerationScoringSession":
        _chk(self._closed, "生成评分会话已关闭", RuntimeError)
        return self
    async def __aexit__(self, exc_type, exc, exc_tb) -> None:
        await self.aclose()
    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        chat, http = self._chat, self._http
        self._chat = self._llm = self._run_config = self._http = self._loop = None
        if chat is not None and (root := getattr(chat, "root_async_client", None)) is not None:
            await root.close()
        if http is not None:
            await http.aclose()
    async def _ensure_llm(self) -> BaseRagasLLM:
        _chk(self._closed, "生成评分会话已关闭", RuntimeError)
        _chk(self._judge is None, "适用生成指标时必须提供裁判配置", JudgeConfigError)
        _chk(self._timeout is None, "适用生成指标时必须显式提供有限正数 timeout", InvalidTimeout)
        timeout, loop = validate_timeout(self._timeout), asyncio.get_running_loop()
        _chk(self._loop is not None and self._loop is not loop, "生成评分会话必须在创建客户端的事件循环中使用", RuntimeError)
        if self._llm is not None:
            return self._llm
        ensure_ragas_tracking_disabled()
        self._loop = loop
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(timeout))
        self._chat = ChatOpenAI(model=self._judge.model, api_key=self._judge.api_key, base_url=self._judge.base_url, timeout=timeout, max_retries=0, temperature=0.0, reasoning_effort=self._judge.thinking, http_async_client=self._http)
        self._run_config = RunConfig(timeout=timeout)
        self._llm = LangchainLLMWrapper(self._chat, run_config=self._run_config)
        return self._llm
    async def _score_item(self, checkpoint: GenerationCheckpoint, plan: MetricPlan) -> tuple[MetricOutcome, GenerationMetricEvidence]:
        _chk(plan.sample is None or plan.scoring_input is None, f"指标未准备评分输入: {plan.metric}", MissingScoringInput)
        llm = await self._ensure_llm()
        _chk(self._judge is None, "适用生成指标时必须提供裁判配置", JudgeConfigError)
        _chk(self._run_config is None, "评分会话缺少 RunConfig", RuntimeError)
        metric = _build_metric(plan.metric)
        metric.llm = llm
        metric.init(self._run_config)
        tracer, recorder, timeout = RagasTracer(), JudgeCallRecorder(), validate_timeout(self._timeout)
        attempt = ScoringAttempt(checkpoint=checkpoint, plan=plan, metric=metric, judge=self._judge, run_config=self._run_config, timeout=timeout, recorder=recorder, tracer=tracer)
        self._current_attempt = attempt
        self._attempts.append(attempt)
        try:
            score = validate_score(await metric.single_turn_ascore(plan.sample, callbacks=[tracer, recorder], timeout=timeout))
        except BaseException as error:
            attempt.fail(error)
            raise
        attempt.succeed(score)
        try:
            evidence = attempt.to_evidence()
        except BaseException as error:
            attempt.fail(error, preserve_score=True)
            raise
        return MetricOutcome(metric=plan.metric, status="succeeded", score=score), evidence
    async def score(self, checkpoint: GenerationCheckpoint) -> CheckpointResult:
        _chk(self._closed, "生成评分会话已关闭", RuntimeError)
        outcomes = []
        for plan in build_metric_plan(checkpoint):
            if not plan.applicability.applicable:
                outcome = MetricOutcome(metric=plan.metric, status="not_applicable", reason=plan.applicability.reason)
                outcomes.append(outcome)
                self._outcomes.append(outcome)
                continue
            outcome, evidence = await self._score_item(checkpoint, plan)
            outcomes.append(outcome)
            self._outcomes.append(outcome)
            self._evidence.append(evidence)
            if self._on_outcome is not None:
                self._on_outcome(outcome)
        return CheckpointResult(checkpoint=checkpoint.checkpoint, outcomes=outcomes)

async def _score_impl(checkpoint: GenerationCheckpoint, judge: JudgeConfig | None, timeout: float | None) -> tuple[CheckpointResult, list[GenerationMetricEvidence]]:
    plans = build_metric_plan(checkpoint)
    if not any(p.applicability.applicable for p in plans):
        return CheckpointResult(checkpoint=checkpoint.checkpoint, outcomes=[MetricOutcome(metric=p.metric, status="not_applicable", reason=p.applicability.reason) for p in plans]), []
    async with GenerationScoringSession(judge, timeout=timeout) as session:
        return await session.score(checkpoint), list(session.evidence)
async def score_checkpoint(checkpoint: GenerationCheckpoint, judge: JudgeConfig | None = None, *, timeout: float | None = None) -> CheckpointResult:
    return (await _score_impl(checkpoint, judge, timeout))[0]
async def score_checkpoint_with_evidence(checkpoint: GenerationCheckpoint, judge: JudgeConfig | None = None, *, timeout: float | None = None) -> GenerationScoringResult:
    result, evidence = await _score_impl(checkpoint, judge, timeout)
    return GenerationScoringResult(result=result, evidence=evidence)
