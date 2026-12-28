import json
import logging
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import make_dataclass
from hashlib import sha256
from queue import Full, Queue
from threading import Lock, Thread
from time import monotonic
from typing import Literal, Protocol

from langfuse import Langfuse
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter
from opentelemetry.sdk.trace.id_generator import IdGenerator, RandomIdGenerator

from app.agent.telemetry import SpanName, SpanRecord

logger = logging.getLogger(__name__)
FIT_AGENT_TRACER_NAME, FIT_AGENT_TRACER_VERSION = "fit-agent.business", "1"
FIT_TRACE_ENVIRONMENTS = frozenset({"production", "development"})
CLOUD_TRACE_QUEUE_SIZE, CLOUD_TRACE_CLOSE_TIMEOUT_SECONDS = 1024, 5.0
_MAX_ID_SALT, _TRACE_ID_LENGTH, _SPAN_ID_LENGTH, _CLOCK_SKEW_TOLERANCE_MS = 8, 32, 16, 1000
_ENABLED_VALUES = frozenset({"1", "true", "yes", "on"})
_DISABLED_VALUES = frozenset({"", "0", "false", "no", "off"})
_USAGE_KEYS = (("input_tokens", "input"), ("output_tokens", "output"), ("cache_read_tokens", "cache_read_input_tokens"), ("cache_write_tokens", "cache_creation_input_tokens"))
_SPAN_FIELD_MAP: dict[SpanName, tuple[str | None, tuple[tuple[str, str], ...]]] = {
    SpanName.model: ("generation", (("provider", "fit.provider"), ("call_kind", "fit.call_kind"), ("stop_reason", "fit.stop_reason"), ("first_text_ms", "fit.first_text_ms"))),
    SpanName.tool: ("tool", (("tool_call_id", "fit.tool_call_id"), ("tool_name", "fit.tool_name"), ("execution_ms", "fit.execution_ms"), ("postprocess_ms", "fit.postprocess_ms"))),
    SpanName.compaction: (None, (("reason", "fit.reason"),)),
    SpanName.confirmation: (None, (("business_kind", "fit.business_kind"),)),
}

CloudTraceConfig = make_dataclass("CloudTraceConfig", [("public_key", str), ("secret_key", str), ("base_url", str), ("environment", str), ("release", str | None), ("enabled", bool), ("queue_size", int, CLOUD_TRACE_QUEUE_SIZE), ("close_timeout_seconds", float, CLOUD_TRACE_CLOSE_TIMEOUT_SECONDS)], frozen=True)
ClientAttemptRecord = make_dataclass("ClientAttemptRecord", [("session_id", str), ("operation_id", str), ("run_id", str), ("client_attempt_id", str), ("attempt_kind", Literal["send"]), ("client_duration_ms", float | None), ("client_first_text_ms", float | None), ("client_terminal_kind", Literal["completed", "failed", "cancelled", "disconnected", "unknown"]), ("received_at_ms", int), ("processing_duration_ms", float)], frozen=True)
_SnapshotJob = make_dataclass("_SnapshotJob", [("records", tuple[SpanRecord, ...])], frozen=True)
_ClientAttemptJob = make_dataclass("_ClientAttemptJob", [("attempt", ClientAttemptRecord), ("trace_id", str), ("parent_span_id", int)], frozen=True)

class SpanExportSink(Protocol):
    def submit(self, records: Sequence[SpanRecord]) -> None: ...
    def submit_client_attempt(self, attempt: ClientAttemptRecord, *, trace_id: str, parent_span_id: int) -> None: ...
    def close(self, timeout_seconds: float = CLOUD_TRACE_CLOSE_TIMEOUT_SECONDS) -> None: ...

def _json_dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)

def _flag(source: Mapping[str, str]) -> bool:
    v = source.get("FIT_TRACE_CLOUD_ENABLED", "").strip().lower()
    if v in _ENABLED_VALUES:
        return True
    if v not in _DISABLED_VALUES:
        logger.error("Cloud Trace 配置错误（enabled_flag_invalid）")
    return False

def load_cloud_trace_config(environ: Mapping[str, str] | None = None) -> CloudTraceConfig:
    src = os.environ if environ is None else environ
    return CloudTraceConfig(src.get("LANGFUSE_PUBLIC_KEY", "").strip(), src.get("LANGFUSE_SECRET_KEY", "").strip(), src.get("LANGFUSE_BASE_URL", "").strip(), src.get("FIT_TRACE_ENVIRONMENT", "").strip(), (src.get("FIT_TRACE_RELEASE") or "").strip() or None, _flag(src))

def _config_problem(c: CloudTraceConfig) -> str | None:
    return next((msg for bad, msg in ((not c.public_key, "missing_public_key"), (not c.secret_key, "missing_secret_key"), (not c.base_url, "missing_base_url"), (c.environment not in FIT_TRACE_ENVIRONMENTS, "invalid_environment"), (c.queue_size < 1, "invalid_queue_size"), (not c.close_timeout_seconds > 0, "invalid_close_timeout")) if bad), None)

def _is_trace_id(value: str) -> bool:
    return len(value) == _TRACE_ID_LENGTH and value == value.lower() and all(c in "0123456789abcdef" for c in value) and int(value, 16) != 0

def _salted_hex(seed: str, used: set[str], length: int) -> str | None:
    for salt in range(_MAX_ID_SALT):
        cand = sha256((seed if salt == 0 else f"{seed}:salt:{salt}").encode("utf-8")).hexdigest()[:length]
        if int(cand, 16) != 0 and cand not in used:
            return cand
    return None

def _cloud_trace_id(seed: str) -> str:
    for salt in range(_MAX_ID_SALT):
        cand = Langfuse.create_trace_id(seed=seed if salt == 0 else f"{seed}:salt:{salt}").lower()
        if _is_trace_id(cand):
            return cand
    raise ValueError("无法生成非零且格式合法的 Cloud Trace ID")

def cloud_trace_id_for_run(run_id: str) -> str:
    return _cloud_trace_id(f"fit-agent/business/run/{run_id}")

def client_attempt_observation_id(run_id: str, client_attempt_id: str) -> str:
    if (ident := _salted_hex(f"fit-agent/client-attempt/{run_id}/{client_attempt_id}", set(), _SPAN_ID_LENGTH)) is None:
        raise ValueError("无法生成 client_attempt 观测身份")
    return ident

def _plan_span_ids(identity: str, records: Sequence[SpanRecord]) -> dict[int, str]:
    planned, rejected, used = {}, set(), set()
    for r in sorted(records, key=lambda item: item.span_id):
        if r.parent_span_id in rejected or (resolved := _salted_hex(f"fit-agent/business/{identity}/{r.span_id}", used, _SPAN_ID_LENGTH)) is None:
            rejected.add(r.span_id)
            continue
        used.add(resolved)
        planned[r.span_id] = resolved
    return planned

def _usage_details(attributes: Mapping[str, object]) -> dict[str, int] | None:
    values: dict[str, int] = {}
    for src, bucket in _USAGE_KEYS:
        if (val := attributes.get(src)) is None:
            return None
        values[bucket] = int(val)
    return {**values, "total": sum(values.values())}

def _record_times(record: SpanRecord) -> tuple[int, int, dict[str, object]]:
    start_ns, wall_ms = record.started_at * 1_000_000, record.finished_at - record.started_at
    skew_ms = wall_ms - record.duration_ms
    return (start_ns, start_ns + round(record.duration_ms * 1_000_000), {"fit.clock_anomaly": True, "fit.clock_skew_ms": skew_ms}) if (wall_ms < 0 or abs(skew_ms) > _CLOCK_SKEW_TOLERANCE_MS) else (start_ns, record.finished_at * 1_000_000, {})

def _status_attributes(record: SpanRecord) -> tuple[dict[str, object], otel_trace.Status | None]:
    if record.status.value == "failed":
        return ({"langfuse.observation.level": "ERROR", **({"langfuse.observation.status_message": record.error_code} if record.error_code is not None else {})}, otel_trace.Status(otel_trace.StatusCode.ERROR, record.error_code or ""))
    if record.status.value == "cancelled":
        return ({"langfuse.observation.level": "WARNING", "langfuse.observation.status_message": "cancelled"}, otel_trace.Status(otel_trace.StatusCode.ERROR, "cancelled"))
    return ({"langfuse.observation.level": "DEFAULT"}, None)

def _server_attributes(record: SpanRecord, *, environment: str, release: str | None, metadata: dict[str, object]) -> dict[str, object]:
    attrs: dict[str, object] = {"fit.observation_origin": "server", "fit.session_id": record.session_id, "fit.operation_id": record.operation_id}
    if record.run_id is not None:
        attrs["fit.run_id"] = record.run_id
    src = record.attributes
    if (spec := _SPAN_FIELD_MAP.get(record.name)) is not None:
        obs_type, field_map = spec
        if obs_type is not None:
            attrs["langfuse.observation.type"] = obs_type
        if record.name is SpanName.model:
            attrs["langfuse.observation.model.name"] = src["model"]
            if (usage := _usage_details(src)) is not None:
                attrs["langfuse.observation.usage_details"] = _json_dumps(usage)
        attrs.update({dst: src[key] for key, dst in field_map if key in src})
    if record.parent_span_id is None:
        attrs.update({"langfuse.trace.name": record.name.value, "session.id": record.session_id, "langfuse.environment": environment, "langfuse.trace.metadata": _json_dumps(metadata)})
        if release is not None:
            attrs["langfuse.release"] = release
        if record.name is SpanName.agent_run:
            attrs["fit.source"] = "chat"
            if "first_text_ms" in src:
                attrs["fit.first_text_ms"] = src["first_text_ms"]
            if "first_tool_name" in src:
                attrs["fit.first_tool_name"] = src["first_tool_name"]
            if "tool_error_count" in src:
                attrs["fit.tool_error_count"] = src["tool_error_count"]
            if "skills_read" in src:
                attrs["fit.skills_read"] = _json_dumps(src["skills_read"])
    attrs.update(_status_attributes(record)[0])
    return attrs

def _attempt_attributes(a: ClientAttemptRecord) -> dict[str, object]:
    attrs: dict[str, object] = {"fit.observation_origin": "client", "fit.session_id": a.session_id, "fit.run_id": a.run_id, "fit.operation_id": a.operation_id, "fit.client_attempt_id": a.client_attempt_id, "fit.attempt_kind": a.attempt_kind, "fit.client_terminal_kind": a.client_terminal_kind, "langfuse.observation.level": "DEFAULT"}
    attrs.update({f"fit.{k}": v for k in ("client_duration_ms", "client_first_text_ms") if (v := getattr(a, k)) is not None})
    return attrs

def _should_export_span(span: ReadableSpan) -> bool:
    return span.instrumentation_scope is not None and span.instrumentation_scope.name == FIT_AGENT_TRACER_NAME

class _StableIdGenerator(IdGenerator):
    def __init__(self) -> None:
        self._trace_id: int | None = None
        self._span_ids: list[int] = []
        self._planning = False
    @contextmanager
    def plan(self, trace_id: str, span_ids: Sequence[str]) -> Iterator[None]:
        prev = (self._trace_id, self._span_ids, self._planning)
        self._trace_id, self._span_ids, self._planning = int(trace_id, 16), [int(s, 16) for s in span_ids], True
        try:
            yield
        finally:
            self._trace_id, self._span_ids, self._planning = prev
    def generate_trace_id(self) -> int:
        if not self._planning:
            return RandomIdGenerator().generate_trace_id()
        if (planned := self._trace_id) is None:
            raise RuntimeError("Cloud Trace ID 计划耗尽")
        self._trace_id = None
        return planned
    def generate_span_id(self) -> int:
        if not self._planning:
            return RandomIdGenerator().generate_span_id()
        if not self._span_ids:
            raise RuntimeError("Cloud Span ID 计划耗尽")
        return self._span_ids.pop(0)

class CloudTraceExporter:
    def __init__(self, *, config: CloudTraceConfig, provider: TracerProvider, client: Langfuse, generator: _StableIdGenerator, tracer: otel_trace.Tracer) -> None:
        self._config, self._provider, self._client, self._generator, self._tracer = config, provider, client, generator, tracer
        self._queue: Queue[object] = Queue(maxsize=config.queue_size)
        self._lock, self._closed, self._queue_full, self._close_timeout = Lock(), False, 0, 0
        self._thread = Thread(target=self._consume, name="fit-agent-cloud-trace", daemon=True)
        self._thread.start()
    @classmethod
    def create(cls, config: CloudTraceConfig, *, span_exporter: SpanExporter | None = None) -> "CloudTraceExporter | None":
        if not config.enabled:
            return None
        if (problem := _config_problem(config)) is not None:
            logger.error("Cloud Trace 配置错误（%s）", problem)
            return None
        provider = client = None
        try:
            res = {"service.name": "fit-agent", "langfuse.environment": config.environment, **({"langfuse.release": config.release} if config.release is not None else {})}
            generator = _StableIdGenerator()
            provider = TracerProvider(resource=Resource.create(res), id_generator=generator)
            client = Langfuse(public_key=config.public_key, secret_key=config.secret_key, base_url=config.base_url, tracer_provider=provider, span_exporter=span_exporter, should_export_span=_should_export_span, environment=config.environment, release=config.release)
            return cls(config=config, provider=provider, client=client, generator=generator, tracer=provider.get_tracer(FIT_AGENT_TRACER_NAME, FIT_AGENT_TRACER_VERSION))
        except Exception as error:
            logger.error("Cloud Trace 初始化失败（%s）", type(error).__name__)
            for obj in (client, provider):
                if obj is not None:
                    with suppress(Exception):
                        obj.shutdown()
            return None
    @property
    def close_timeout_seconds(self) -> float:
        return self._config.close_timeout_seconds
    @property
    def dropped_cloud_queue_full(self) -> int:
        with self._lock:
            return self._queue_full
    @property
    def dropped_cloud_close_timeout(self) -> int:
        with self._lock:
            return self._close_timeout
    def submit(self, records: Sequence[SpanRecord]) -> None:
        if records:
            self._enqueue(_SnapshotJob(tuple(records)))
    def submit_client_attempt(self, attempt: ClientAttemptRecord, *, trace_id: str, parent_span_id: int) -> None:
        if not _is_trace_id(trace_id):
            raise ValueError("trace_id 必须是 32 位非零小写 hex")
        if parent_span_id < 1:
            raise ValueError("parent_span_id 必须是正整数")
        self._enqueue(_ClientAttemptJob(attempt, trace_id, parent_span_id))
    def close(self, timeout_seconds: float = CLOUD_TRACE_CLOSE_TIMEOUT_SECONDS) -> None:
        deadline = monotonic() + max(0.0, timeout_seconds)
        with self._lock:
            if self._closed:
                return
            self._closed = True
        queued = False
        try:
            self._queue.put(None, timeout=max(0.0, deadline - monotonic()))
            queued = True
        except Full:
            pass
        self._thread.join(max(0.0, deadline - monotonic()))
        if not queued or self._thread.is_alive():
            with self._lock:
                self._close_timeout += 1
            logger.error("Cloud Trace 关闭超时（dropped_cloud_close_timeout）")
    def _enqueue(self, job: object) -> None:
        with self._lock:
            if self._closed:
                return
        try:
            self._queue.put_nowait(job)
        except Full:
            with self._lock:
                self._queue_full += 1
                total = self._queue_full
            logger.warning("Cloud Trace 队列已满（dropped_cloud_queue_full/%s）", total)
    def _consume(self) -> None:
        while (job := self._queue.get()) is not None:
            try:
                self._export_snapshot(job.records) if isinstance(job, _SnapshotJob) else self._export_client_attempt(job)
            except Exception as error:
                logger.error("Cloud Trace 导出失败（%s）", type(error).__name__)
        for release in (self._client.shutdown, self._provider.shutdown):
            try:
                release()
            except Exception as error:
                logger.error("Cloud Trace 资源释放失败（%s）", type(error).__name__)
    def _export_snapshot(self, records: Sequence[SpanRecord]) -> None:
        if (root := next((r for r in records if r.parent_span_id is None), None)) is None:
            raise ValueError("快照缺少根 Span")
        identity = root.run_id if root.run_id is not None else root.operation_id
        trace_id = _cloud_trace_id(f"fit-agent/business/{'run' if root.run_id is not None else 'confirmation'}/{identity}")
        planned = _plan_span_ids(identity, records)
        if root.span_id not in planned:
            raise ValueError("根 Span 无法保持稳定身份")
        ordered = [r for r in sorted(records, key=lambda item: item.span_id) if r.span_id in planned]
        models = [r for r in records if r.name is SpanName.model]
        complete = sum(1 for r in models if _usage_details(r.attributes) is not None)
        meta: dict[str, object] = {"fit.usage.coverage": "unknown" if (not models or complete == 0) else ("full" if complete == len(models) else "partial"), "fit.usage.model_calls": len(models), **({"fit.source": "chat"} if root.name is SpanName.agent_run else {})}
        spans: dict[int, otel_trace.Span] = {}
        end_times: dict[int, int] = {}
        statuses: dict[int, otel_trace.Status | None] = {}
        with self._generator.plan(trace_id, [planned[r.span_id] for r in ordered]):
            for r in ordered:
                parent = None if r.parent_span_id is None else spans[r.parent_span_id]
                start_ns, end_ns, anomaly = _record_times(r)
                attrs = {**_server_attributes(r, environment=self._config.environment, release=self._config.release, metadata=meta), **anomaly}
                spans[r.span_id] = self._tracer.start_span(r.name.value, context=None if parent is None else otel_trace.set_span_in_context(parent), start_time=start_ns, attributes=attrs, record_exception=False, set_status_on_exception=False)
                end_times[r.span_id], statuses[r.span_id] = end_ns, _status_attributes(r)[1]
            for r in reversed(ordered):
                if statuses[r.span_id] is not None:
                    spans[r.span_id].set_status(statuses[r.span_id])
                spans[r.span_id].end(end_time=end_times[r.span_id])
    def _export_client_attempt(self, job: _ClientAttemptJob) -> None:
        a = job.attempt
        if (parent_id := _salted_hex(f"fit-agent/business/{a.run_id}/{job.parent_span_id}", set(), _SPAN_ID_LENGTH)) is None:
            raise ValueError("client_attempt 无法生成稳定 Span ID")
        node_id, start_ns = client_attempt_observation_id(a.run_id, a.client_attempt_id), a.received_at_ms * 1_000_000
        # Parent must be marked sampled so parentbased samplers keep the post-hoc client node.
        parent = otel_trace.NonRecordingSpan(otel_trace.SpanContext(trace_id=int(job.trace_id, 16), span_id=int(parent_id, 16), is_remote=False, trace_flags=otel_trace.TraceFlags(otel_trace.TraceFlags.SAMPLED)))
        with self._generator.plan(job.trace_id, [node_id]):
            span = self._tracer.start_span("client_attempt", context=otel_trace.set_span_in_context(parent), start_time=start_ns, attributes=_attempt_attributes(a), record_exception=False, set_status_on_exception=False)
            span.end(end_time=start_ns + round(a.processing_duration_ms * 1_000_000))
