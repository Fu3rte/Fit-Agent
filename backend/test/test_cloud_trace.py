from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from hashlib import sha256
from pathlib import Path
from uuid import uuid1, uuid4

import httpx
import pytest
from langfuse import Langfuse
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import StatusCode

from app.agent import cloud_trace
from app.agent.cloud_trace import (
    ClientAttemptRecord,
    CloudTraceConfig,
    CloudTraceExporter,
    client_attempt_observation_id,
    cloud_trace_id_for_run,
    load_cloud_trace_config,
)
from app.agent.telemetry import RunTrace, SpanRecord, SpanStatus, open_trace_store
from app.ai.messages import SystemMessage
from app.application.session.positions import now_ms
from app.domain.session.models import EditCommand, EditRequest, SendCommand, SendRequest
from app.interfaces import http as http_module
from app.interfaces.http_api.client_attempts import (
    CACHE_CAPACITY,
    CACHE_TTL_SECONDS,
    MAX_CLIENT_DURATION_MS,
    RECEIPT_WINDOW_MS,
)
from test.regression_support import patch_default_database, patch_trace_database

START_MS = 1_760_000_000_000
FOREIGN_SCOPE = "other.instrumentation"


def make_config(**overrides: object) -> CloudTraceConfig:
    values: dict[str, object] = {
        "public_key": f"pk-lf-{uuid4().hex}", "secret_key": f"sk-lf-{uuid4().hex}",
        "base_url": "http://127.0.0.1:1", "environment": "development", "release": "fit-agent-test",
        "enabled": True, "queue_size": 1024, "close_timeout_seconds": 5.0,
    }
    values.update(overrides)
    return CloudTraceConfig(**values)  # type: ignore[arg-type]


class Digest:
    def __init__(self, value: str) -> None:
        self._value = value

    def hexdigest(self) -> str:
        return self._value


class CapturingExporter(SpanExporter):
    def __init__(self, *, gate: threading.Event | None = None, delay: float = 0.0, fail_times: int = 0) -> None:
        self.spans, self.shutdown_called, self.entered, self.attempts = [], False, threading.Event(), 0
        self._gate, self._delay, self._fail_times, self._lock = gate, delay, fail_times, threading.Lock()

    def export(self, spans) -> SpanExportResult:
        with self._lock:
            self.attempts += 1
        self.entered.set()
        if self._gate is not None:
            self._gate.wait(10)
        if self._delay:
            time.sleep(self._delay)
        if self._fail_times > 0:
            self._fail_times -= 1
            raise RuntimeError("模拟导出失败")
        with self._lock:
            self.spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self.shutdown_called = True


def build_exporter(capture: SpanExporter, **overrides: object) -> CloudTraceExporter:
    exporter = CloudTraceExporter.create(make_config(**overrides), span_exporter=capture)
    assert exporter is not None
    return exporter


def close_and_capture(exporter: CloudTraceExporter, capture: CapturingExporter) -> list:
    exporter.close(5.0)
    return list(capture.spans)


def _export_once(fn, **overrides: object) -> list:
    capture = CapturingExporter()
    exporter = build_exporter(capture, **overrides)
    try:
        fn(exporter)
        return close_and_capture(exporter, capture)
    finally:
        exporter.close(5.0)


def record(*, span_id: int, parent_span_id: int | None, name: str, trace_id: str, session_id: str, operation_id: str, run_id: str | None, started_at: int = START_MS, finished_at: int | None = None, duration_ms: float = 1000.0, status: str = "completed", error_code: str | None = None, attributes: dict | None = None) -> SpanRecord:
    return SpanRecord(
        trace_id=trace_id, span_id=span_id, parent_span_id=parent_span_id, session_id=session_id,
        run_id=run_id, operation_id=operation_id, name=name, started_at=started_at,
        finished_at=started_at + 1000 if finished_at is None else finished_at, duration_ms=duration_ms,
        status=status, error_code=error_code, attributes=attributes or {},
    )


def agent_snapshot(run_id: str, *, usage: dict | None = None, session_id: str | None = None) -> list[SpanRecord]:
    model_usage = {"provider": "openai-compatible", "model": "chat-model-real-id", "call_kind": "normal", "stop_reason": "stop", "first_text_ms": 12.5, "input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 0, "cache_write_tokens": 2}
    if usage is not None:
        model_usage.update(usage)
    common = {"trace_id": uuid4().hex, "session_id": session_id or str(uuid4()), "operation_id": str(uuid4()), "run_id": run_id}
    return [
        record(span_id=1, parent_span_id=None, name="agent_run", **common, attributes={"first_text_ms": 20.0}),
        record(span_id=2, parent_span_id=1, name="turn", **common),
        record(span_id=3, parent_span_id=2, name="model", **common, attributes=model_usage),
        record(span_id=4, parent_span_id=2, name="tool", **common, attributes={"tool_call_id": "call-1", "tool_name": "read_file", "execution_ms": 3.5, "postprocess_ms": 1.5}),
        record(span_id=5, parent_span_id=1, name="compaction", **common, attributes={"reason": "threshold"}),
    ]


def expected_span_id(identity: str, span_id: int) -> str:
    return sha256(f"fit-agent/business/{identity}/{span_id}".encode("utf-8")).hexdigest()[:16]


def by_name(spans: list) -> dict:
    return {span.name: span for span in spans}


def metadata_of(span) -> dict:
    return json.loads(dict(span.attributes)["langfuse.trace.metadata"])


def trace_ids(spans: list) -> set[str]:
    return {format(span.context.trace_id, "032x") for span in spans}


def wait_for_attempts(capture: CapturingExporter, count: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while capture.attempts < count:
        assert time.monotonic() < deadline, "导出调用未发生"
        time.sleep(0.01)


def test_disabled_switch_creates_no_client(monkeypatch, caplog):
    constructed: list = []

    def forbidden(*args, **kwargs):
        constructed.append((args, kwargs))
        raise AssertionError("关闭状态不得创建 Cloud 客户端")

    monkeypatch.setattr(cloud_trace, "Langfuse", forbidden)
    with caplog.at_level(logging.DEBUG, logger="app.agent.cloud_trace"):
        config = load_cloud_trace_config({"FIT_TRACE_CLOUD_ENABLED": "false", "LANGFUSE_PUBLIC_KEY": "", "LANGFUSE_SECRET_KEY": "", "LANGFUSE_BASE_URL": "", "FIT_TRACE_ENVIRONMENT": ""})
        assert config.enabled is False and CloudTraceExporter.create(config) is None
        assert load_cloud_trace_config({}).enabled is False
    assert constructed == []


def test_invalid_switch_value_and_missing_credentials_are_diagnosed(monkeypatch, caplog):
    constructed: list = []

    def forbidden(*args, **kwargs):
        constructed.append(args)
        raise AssertionError("配置不完整不得创建客户端")

    monkeypatch.setattr(cloud_trace, "Langfuse", forbidden)
    with caplog.at_level(logging.INFO, logger="app.agent.cloud_trace"):
        assert load_cloud_trace_config({"FIT_TRACE_CLOUD_ENABLED": "maybe"}).enabled is False
        missing = load_cloud_trace_config({"FIT_TRACE_CLOUD_ENABLED": "true", "FIT_TRACE_ENVIRONMENT": "development"})
        assert missing.enabled is True and CloudTraceExporter.create(missing) is None
        assert CloudTraceExporter.create(make_config(environment="staging")) is None
        assert constructed == []
        assert CloudTraceExporter.create(make_config()) is None
    assert len(constructed) == 1
    messages = [item.getMessage() for item in caplog.records]
    for needle in ("enabled_flag_invalid", "missing_public_key", "invalid_environment", "AssertionError"):
        assert any(needle in m for m in messages)


def test_unique_client_and_same_key_reuse():
    public_key, capture_a, capture_b = f"pk-lf-{uuid4().hex}", CapturingExporter(), CapturingExporter()
    exporter_a, exporter_b = build_exporter(capture_a, public_key=public_key), build_exporter(capture_b, public_key=public_key)
    try:
        assert exporter_a._client._resources is exporter_b._client._resources
        exporter_a.submit(agent_snapshot(str(uuid4())))
        exporter_b.submit(agent_snapshot(str(uuid4())))
        spans_a = close_and_capture(exporter_a, capture_a)
        close_and_capture(exporter_b, capture_b)
        assert spans_a and capture_b.spans == []
    finally:
        exporter_a.close(5.0)
        exporter_b.close(5.0)


def test_foreign_scope_is_filtered():
    def run(exporter):
        foreign = exporter._provider.get_tracer(FOREIGN_SCOPE).start_span("foreign", start_time=START_MS * 1_000_000)
        foreign.end(end_time=START_MS * 1_000_000 + 1_000_000)
        exporter.submit(agent_snapshot(str(uuid4())))

    spans = _export_once(run)
    assert spans and {s.instrumentation_scope.name for s in spans} == {"fit-agent.business"} and "foreign" not in {s.name for s in spans}


def test_snapshot_identity_times_types_and_attributes():
    run_id = str(uuid4())
    records = agent_snapshot(run_id)
    spans = _export_once(lambda e: e.submit(records))
    assert {s.name for s in spans} == {"agent_run", "turn", "model", "tool", "compaction"}
    grouped = by_name(spans)
    assert {format(s.context.trace_id, "032x") for s in spans} == {cloud_trace_id_for_run(run_id)}
    assert format(grouped["agent_run"].context.span_id, "016x") == expected_span_id(run_id, 1)
    assert format(grouped["model"].context.span_id, "016x") == expected_span_id(run_id, 3)
    assert grouped["agent_run"].parent is None
    for child, parent_num in (("turn", 1), ("model", 2), ("tool", 2), ("compaction", 1)):
        assert format(grouped[child].parent.span_id, "016x") == expected_span_id(run_id, parent_num)
    assert grouped["agent_run"].start_time == START_MS * 1_000_000 and grouped["agent_run"].end_time == (START_MS + 1000) * 1_000_000

    root_attr = dict(grouped["agent_run"].attributes)
    assert root_attr["langfuse.trace.name"] == "agent_run" and root_attr["session.id"] == records[0].session_id
    assert root_attr["langfuse.environment"] == "development" and root_attr["langfuse.release"] == "fit-agent-test"
    assert root_attr["fit.source"] == "chat" and root_attr["fit.first_text_ms"] == 20.0 and root_attr["fit.observation_origin"] == "server"
    assert root_attr["fit.run_id"] == run_id and root_attr["fit.operation_id"] == records[0].operation_id

    model_attr = dict(grouped["model"].attributes)
    assert model_attr["langfuse.observation.type"] == "generation" and model_attr["langfuse.observation.model.name"] == "chat-model-real-id"
    assert json.loads(model_attr["langfuse.observation.usage_details"]) == {"input": 10, "output": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 2, "total": 17}
    assert model_attr["fit.provider"] == "openai-compatible" and model_attr["fit.call_kind"] == "normal" and model_attr["fit.stop_reason"] == "stop" and model_attr["fit.first_text_ms"] == 12.5

    tool_attr = dict(grouped["tool"].attributes)
    assert tool_attr["langfuse.observation.type"] == "tool" and tool_attr["fit.tool_call_id"] == "call-1" and tool_attr["fit.tool_name"] == "read_file"
    assert tool_attr["fit.execution_ms"] == 3.5 and tool_attr["fit.postprocess_ms"] == 1.5
    assert dict(grouped["compaction"].attributes)["fit.reason"] == "threshold"
    assert "langfuse.observation.type" not in dict(grouped["turn"].attributes)
    assert all(list(s.events) == [] and s.status.status_code == StatusCode.UNSET for s in spans)
    assert metadata_of(grouped["agent_run"]) == {"fit.source": "chat", "fit.usage.coverage": "full", "fit.usage.model_calls": 1}


def test_partial_and_unknown_usage_coverage():
    partial_run = str(uuid4())
    partial = agent_snapshot(partial_run)
    partial.append(record(span_id=6, parent_span_id=2, name="model", trace_id=partial[0].trace_id, session_id=partial[0].session_id, operation_id=partial[0].operation_id, run_id=partial_run, attributes={"provider": "openai-compatible", "model": "summary-model-real-id", "call_kind": "history_summary", "input_tokens": 3, "output_tokens": 1}))
    spans = _export_once(lambda e: e.submit(partial))
    grouped, models = by_name(spans), [s for s in spans if s.name == "model"]
    assert len(models) == 2
    summaries = [s for s in models if dict(s.attributes)["fit.call_kind"] == "history_summary"]
    assert "langfuse.observation.usage_details" not in dict(summaries[0].attributes)
    assert metadata_of(grouped["agent_run"])["fit.usage.coverage"] == "partial" and metadata_of(grouped["agent_run"])["fit.usage.model_calls"] == 2

    operation_id = str(uuid4())
    confirmation = record(trace_id=uuid4().hex, span_id=1, parent_span_id=None, name="confirmation", session_id=str(uuid4()), operation_id=operation_id, run_id=None, attributes={"business_kind": "plan"})
    root = by_name(_export_once(lambda e: e.submit([confirmation])))["confirmation"]
    assert format(root.context.trace_id, "032x") == Langfuse.create_trace_id(seed=f"fit-agent/business/confirmation/{operation_id}")
    assert format(root.context.span_id, "016x") == expected_span_id(operation_id, 1)
    metadata = metadata_of(root)
    assert metadata == {"fit.usage.coverage": "unknown", "fit.usage.model_calls": 0} and "fit.usage.priced_calls" not in metadata
    assert dict(root.attributes)["fit.business_kind"] == "plan" and "fit.first_text_ms" not in dict(root.attributes)


def test_failed_and_cancelled_statuses_are_controlled():
    records = agent_snapshot(str(uuid4()))
    records[2] = records[2].model_copy(update={"status": SpanStatus.failed, "error_code": "execution_failed"})
    records[3] = records[3].model_copy(update={"status": SpanStatus.cancelled})
    spans = _export_once(lambda e: e.submit(records))
    grouped = by_name(spans)
    model, tool = grouped["model"], grouped["tool"]
    assert model.status.status_code == StatusCode.ERROR and model.status.description == "execution_failed"
    assert dict(model.attributes)["langfuse.observation.level"] == "ERROR" and dict(model.attributes)["langfuse.observation.status_message"] == "execution_failed"
    assert tool.status.status_code == StatusCode.ERROR and tool.status.description == "cancelled"
    assert dict(tool.attributes)["langfuse.observation.level"] == "WARNING" and dict(tool.attributes)["langfuse.observation.status_message"] == "cancelled"
    assert all(list(s.events) == [] for s in spans)


def test_clock_anomaly_uses_monotonic_duration():
    records = agent_snapshot(str(uuid4()))
    records[2] = records[2].model_copy(update={"started_at": START_MS, "finished_at": START_MS - 5_000, "duration_ms": 250.0})
    records[3] = records[3].model_copy(update={"started_at": START_MS, "finished_at": START_MS + 90_000, "duration_ms": 40.0})
    grouped = by_name(_export_once(lambda e: e.submit(records)))
    model, tool = grouped["model"], grouped["tool"]
    assert model.start_time == START_MS * 1_000_000 and model.end_time == START_MS * 1_000_000 + 250_000_000
    assert dict(model.attributes)["fit.clock_anomaly"] is True and dict(model.attributes)["fit.clock_skew_ms"] == -5250.0
    assert tool.end_time == START_MS * 1_000_000 + 40_000_000 and dict(tool.attributes)["fit.clock_anomaly"] is True and dict(tool.attributes)["fit.clock_skew_ms"] > 1000


def test_span_id_collision_resolution_and_subtree_cull(monkeypatch):
    real, run_id = cloud_trace.sha256, str(uuid4())
    monkeypatch.setattr(cloud_trace, "sha256", lambda material: Digest("ab" * 32))
    assert [s.name for s in _export_once(lambda e: e.submit(agent_snapshot(run_id)))] == ["agent_run"]
    monkeypatch.setattr(cloud_trace, "sha256", lambda material: real(material) if ":salt:" in material.decode("utf-8") else Digest("cd" * 32))
    spans = _export_once(lambda e: e.submit(agent_snapshot(run_id)))
    assert {s.name for s in spans} == {"agent_run", "turn", "model", "tool", "compaction"}
    grouped = by_name(spans)
    assert format(grouped["agent_run"].context.span_id, "016x") == "cd" * 8
    assert format(grouped["turn"].context.span_id, "016x") == sha256(f"fit-agent/business/{run_id}/2:salt:1".encode("utf-8")).hexdigest()[:16]


def test_id_plan_exhaustion_fails_instead_of_random_ids():
    from app.agent.cloud_trace import _StableIdGenerator

    generator, trace_id, span_id = _StableIdGenerator(), cloud_trace_id_for_run(str(uuid4())), expected_span_id("probe", 1)
    with generator.plan(trace_id, [span_id]):
        assert generator.generate_trace_id() == int(trace_id, 16) and generator.generate_span_id() == int(span_id, 16)
        with pytest.raises(RuntimeError):
            generator.generate_span_id()


def test_unplannable_root_aborts_snapshot_and_worker_continues(monkeypatch):
    original, broken_run, healthy_run = cloud_trace._plan_span_ids, str(uuid4()), str(uuid4())
    capture = CapturingExporter()
    exporter = build_exporter(capture)
    try:
        monkeypatch.setattr(cloud_trace, "_plan_span_ids", lambda identity, records: {} if identity == broken_run else original(identity, records))
        exporter.submit(agent_snapshot(broken_run))
        exporter.submit(agent_snapshot(healthy_run))
        spans = close_and_capture(exporter, capture)
    finally:
        monkeypatch.setattr(cloud_trace, "_plan_span_ids", original)
        exporter.close(5.0)
    assert {s.name for s in spans} == {"agent_run", "turn", "model", "tool", "compaction"}
    assert trace_ids(spans) == {cloud_trace_id_for_run(healthy_run)}


def test_parallel_tools_and_concurrent_runs_cross_thread():
    capture = CapturingExporter()
    exporter = build_exporter(capture)
    traces = [agent_snapshot(str(uuid4())) for _ in range(6)]
    parallel = agent_snapshot(str(uuid4()))
    common = {"trace_id": parallel[0].trace_id, "session_id": parallel[0].session_id, "operation_id": parallel[0].operation_id, "run_id": parallel[0].run_id}
    parallel.extend([
        record(span_id=6, parent_span_id=2, name="tool", **common, attributes={"tool_call_id": "call-2", "tool_name": "read_file", "execution_ms": 2.0}),
        record(span_id=7, parent_span_id=6, name="model", **common, attributes={"provider": "openai-compatible", "model": "nested-model-real-id", "call_kind": "turn_prefix_summary", "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0}),
    ])
    traces.append(parallel)
    threads = [threading.Thread(target=exporter.submit, args=(batch,)) for batch in traces]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    spans = close_and_capture(exporter, capture)
    exporter.close(5.0)
    assert trace_ids(spans) == {cloud_trace_id_for_run(b[0].run_id) for b in traces}
    p_spans = [s for s in spans if format(s.context.trace_id, "032x") == cloud_trace_id_for_run(parallel[0].run_id)]
    assert len(p_spans) == 7
    assert {format(s.parent.span_id, "016x") for s in p_spans if s.name == "tool"} == {expected_span_id(parallel[0].run_id, 2)}
    nested = next(s for s in p_spans if s.name == "model" and format(s.context.span_id, "016x") == expected_span_id(parallel[0].run_id, 7))
    assert format(nested.parent.span_id, "016x") == expected_span_id(parallel[0].run_id, 6)


async def test_run_trace_finish_writes_local_and_cloud_together(tmp_path: Path):
    store, capture = await open_trace_store(tmp_path / "trace.db"), CapturingExporter()
    exporter = build_exporter(capture)
    try:
        trace = RunTrace(session_id=str(uuid4()), operation_id=str(uuid4()), run_id=str(uuid4()), accepted_at=time.time_ns() // 1_000_000, accepted_perf=time.perf_counter())
        model_attrs = {"provider": "openai-compatible", "model": "chat-model-real-id", "call_kind": "normal", "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0}
        assert trace.start_span("agent_run", {}, lambda root: root.start_span("turn", {}, lambda turn: turn.start_span("model", model_attrs, lambda _m: "ok"))) == "ok"
        await trace.finish(store, exporter)
        spans = close_and_capture(exporter, capture)
        rows = await store.read_trace(trace.trace_id)
        assert trace.released is True and len(rows) == 3 and {s.name for s in spans} == {"agent_run", "turn", "model"}
        assert "client_attempt" not in {r.name.value for r in rows}
    finally:
        exporter.close(5.0)
        await store.close()


async def test_local_store_failure_still_exports_and_cloud_failure_is_isolated(tmp_path: Path):
    class BrokenStore:
        async def save(self, records):
            raise RuntimeError("本地观测写入失败")

    class ExplodingSink:
        def submit(self, records):
            raise RuntimeError("Cloud 入队失败")

        def close(self, timeout_seconds=5.0):
            return None

    capture = CapturingExporter()
    exporter = build_exporter(capture)
    try:
        trace = RunTrace(session_id=str(uuid4()), operation_id=str(uuid4()), run_id=str(uuid4()))
        trace.start_span("agent_run", {}, lambda root: None)
        await trace.finish(BrokenStore(), exporter)
        assert [s.name for s in close_and_capture(exporter, capture)] == ["agent_run"]
    finally:
        exporter.close(5.0)

    store, capture = await open_trace_store(tmp_path / "trace2.db"), CapturingExporter()
    exporter = build_exporter(capture)
    try:
        trace = RunTrace(session_id=str(uuid4()), operation_id=str(uuid4()), run_id=str(uuid4()))
        trace.start_span("agent_run", {}, lambda root: None)
        await trace.finish(store, exporter)
        assert len(await store.read_trace(trace.trace_id)) == 1 and [s.name for s in close_and_capture(exporter, capture)] == ["agent_run"]
    finally:
        exporter.close(5.0)
        await store.close()

    store = await open_trace_store(tmp_path / "trace3.db")
    try:
        trace = RunTrace(session_id=str(uuid4()), operation_id=str(uuid4()), run_id=str(uuid4()))
        trace.start_span("agent_run", {}, lambda root: None)
        await trace.finish(store, ExplodingSink())
        assert trace.released is True and len(await store.read_trace(trace.trace_id)) == 1
    finally:
        await store.close()


def test_cloud_export_failure_does_not_stop_later_batches(monkeypatch):
    monkeypatch.setenv("LANGFUSE_FLUSH_INTERVAL", "0.05")
    capture, healthy = CapturingExporter(fail_times=2), str(uuid4())
    exporter = build_exporter(capture)
    try:
        exporter.submit(agent_snapshot(str(uuid4())))
        wait_for_attempts(capture, 1)
        exporter.submit(agent_snapshot(str(uuid4())))
        wait_for_attempts(capture, 2)
        exporter.submit(agent_snapshot(healthy))
        wait_for_attempts(capture, 3)
        spans = close_and_capture(exporter, capture)
    finally:
        exporter.close(5.0)
    assert trace_ids(spans) == {cloud_trace_id_for_run(healthy)} and capture.shutdown_called is True


def test_queue_full_drops_whole_trace():
    gate = threading.Event()
    capture = CapturingExporter(gate=gate)
    exporter = build_exporter(capture, queue_size=1)
    first, second, third = (agent_snapshot(str(uuid4())) for _ in range(3))
    try:
        exporter.submit(first)
        assert capture.entered.wait(5)
        exporter.submit(second)
        exporter.submit(third)
        assert exporter.dropped_cloud_queue_full == 1
        gate.set()
        spans = close_and_capture(exporter, capture)
    finally:
        gate.set()
        exporter.close(5.0)
    exported = trace_ids(spans)
    assert cloud_trace_id_for_run(first[0].run_id) in exported and cloud_trace_id_for_run(second[0].run_id) in exported
    assert cloud_trace_id_for_run(third[0].run_id) not in exported and len([s for s in spans if s.name == "model"]) == 2


def test_bounded_close_counts_timeout_and_releases_resources():
    capture = CapturingExporter(delay=0.8)
    exporter = build_exporter(capture)
    exporter.submit(agent_snapshot(str(uuid4())))
    started = time.monotonic()
    exporter.close(0.1)
    assert time.monotonic() - started < 0.7 and exporter.dropped_cloud_close_timeout == 1
    exporter._thread.join(10)
    assert not exporter._thread.is_alive() and capture.shutdown_called is True

    capture, run_id = CapturingExporter(), str(uuid4())
    exporter = build_exporter(capture)
    exporter.submit(agent_snapshot(run_id))
    exporter.close(5.0)
    assert trace_ids(capture.spans) == {cloud_trace_id_for_run(run_id)} and capture.shutdown_called is True and exporter.dropped_cloud_close_timeout == 0
    exporter.submit(agent_snapshot(str(uuid4())))
    assert exporter.dropped_cloud_queue_full == 0


def test_close_race_with_submitters():
    exporter, stop = build_exporter(CapturingExporter()), threading.Event()
    thread = threading.Thread(target=lambda: [exporter.submit(agent_snapshot(str(uuid4()))) for _ in iter(stop.is_set, True)])
    thread.start()
    try:
        exporter.close(5.0)
    finally:
        stop.set()
        thread.join(10)
    assert not thread.is_alive() and not exporter._thread.is_alive()


def test_privacy_surface_and_credentials(caplog):
    config, capture = make_config(), CapturingExporter()
    with caplog.at_level(logging.DEBUG):
        exporter = CloudTraceExporter.create(config, span_exporter=capture)
        assert exporter is not None
        try:
            exporter.submit(agent_snapshot(str(uuid4())))
            spans = close_and_capture(exporter, capture)
        finally:
            exporter.close(5.0)
    assert config.secret_key not in caplog.text
    for span in spans:
        attrs = dict(span.attributes)
        assert list(span.events) == []
        for key, value in attrs.items():
            assert key.startswith(("langfuse.", "session.id", "fit.")), key
            text = value if isinstance(value, str) else str(value)
            assert config.secret_key not in text and config.public_key not in text
    assert set(dict(by_name(spans)["model"].attributes)) == {
        "fit.observation_origin", "fit.session_id", "fit.operation_id", "fit.run_id",
        "langfuse.observation.type", "langfuse.observation.model.name", "langfuse.observation.usage_details",
        "fit.provider", "fit.call_kind", "fit.stop_reason", "fit.first_text_ms", "langfuse.observation.level",
    }


def _client_attempt(session_id: str, operation_id: str, run_id: str, **kw) -> ClientAttemptRecord:
    defaults = dict(client_attempt_id=str(uuid4()), attempt_kind="send", client_duration_ms=1234.5, client_first_text_ms=456.75, client_terminal_kind="completed", received_at_ms=START_MS, processing_duration_ms=0.5)
    return ClientAttemptRecord(session_id=session_id, operation_id=operation_id, run_id=run_id, **{**defaults, **kw})


def test_client_attempt_node_joins_business_trace():
    run_id, session_id, operation_id = str(uuid4()), str(uuid4()), str(uuid4())
    attempt = _client_attempt(session_id, operation_id, run_id, received_at_ms=START_MS + 5000, processing_duration_ms=2.5)
    spans = _export_once(lambda e: e.submit_client_attempt(attempt, trace_id=cloud_trace_id_for_run(run_id), parent_span_id=1))
    assert len(spans) == 1
    node = spans[0]
    assert node.name == "client_attempt" and format(node.context.trace_id, "032x") == cloud_trace_id_for_run(run_id)
    assert format(node.parent.span_id, "016x") == expected_span_id(run_id, 1)
    assert format(node.context.span_id, "016x") == sha256(f"fit-agent/client-attempt/{run_id}/{attempt.client_attempt_id}".encode("utf-8")).hexdigest()[:16]
    assert node.start_time == (START_MS + 5000) * 1_000_000 and node.end_time == (START_MS + 5000) * 1_000_000 + 2_500_000
    attrs = dict(node.attributes)
    assert attrs["fit.observation_origin"] == "client" and attrs["fit.client_attempt_id"] == attempt.client_attempt_id and attrs["fit.attempt_kind"] == "send"
    assert attrs["fit.client_duration_ms"] == 1234.5 and attrs["fit.client_first_text_ms"] == 456.75 and attrs["fit.client_terminal_kind"] == "completed"
    assert attrs["fit.run_id"] == run_id and attrs["fit.operation_id"] == operation_id and attrs["fit.session_id"] == session_id
    assert attrs["langfuse.observation.level"] == "DEFAULT" and node.status.status_code == StatusCode.UNSET and list(node.events) == []
    assert "langfuse.observation.type" not in attrs

    missing = _client_attempt(session_id, operation_id, run_id, client_duration_ms=10.0, client_first_text_ms=None, client_terminal_kind="disconnected")
    m_attrs = dict(_export_once(lambda e: e.submit_client_attempt(missing, trace_id=cloud_trace_id_for_run(run_id), parent_span_id=1))[0].attributes)
    assert m_attrs["fit.client_duration_ms"] == 10.0 and "fit.client_first_text_ms" not in m_attrs

    partial = _client_attempt(session_id, operation_id, run_id, client_duration_ms=None, client_first_text_ms=0.0, client_terminal_kind="unknown")
    p_attrs = dict(_export_once(lambda e: e.submit_client_attempt(partial, trace_id=cloud_trace_id_for_run(run_id), parent_span_id=1))[0].attributes)
    assert "fit.client_duration_ms" not in p_attrs and p_attrs["fit.client_first_text_ms"] == 0.0


def test_submit_detaches_snapshot_from_caller():
    batch = agent_snapshot(str(uuid4()))
    assert SpanRecord.model_config.get("frozen") is True
    assert len(_export_once(lambda e: (e.submit(batch), batch.clear()))) == 5


async def test_confirmation_service_exports_independent_trace(tmp_path: Path):
    from test.check_trace_confirmation import PROFILE, Fixture

    fixture, capture = await Fixture(tmp_path, "cloud-confirmation").open(), CapturingExporter()
    exporter = build_exporter(capture)
    try:
        session = await fixture.session()
        ids = await fixture.stage(session, "profile", {"profile_id": 1, "base_profile_version": None, "payload": PROFILE}, "prepare_profile_update")
        request = fixture.request(session, "profile", ids)
        operation = await fixture.confirmations.confirm(session, request, trace_store=fixture.store, sink=exporter)
        assert operation.status == "saved"
        replay = await fixture.confirmations.confirm(session, request, trace_store=fixture.store, sink=exporter)
        assert replay.operation_id == operation.operation_id and await fixture.store.trace_count() == 1
        spans = close_and_capture(exporter, capture)
    finally:
        exporter.close(5.0)
        await fixture.close()
    assert len(spans) == 1
    root = spans[0]
    assert root.name == "confirmation" and format(root.context.trace_id, "032x") == Langfuse.create_trace_id(seed=f"fit-agent/business/confirmation/{operation.operation_id}")
    attrs = dict(root.attributes)
    assert attrs["fit.business_kind"] == "profile" and attrs["langfuse.trace.name"] == "confirmation" and attrs["session.id"] == session
    assert attrs["fit.operation_id"] == operation.operation_id and "fit.run_id" not in attrs and root.status.status_code == StatusCode.UNSET


def test_client_attempt_rejects_invalid_trace_id():
    exporter = build_exporter(CapturingExporter())
    attempt = _client_attempt(str(uuid4()), str(uuid4()), str(uuid4()), client_duration_ms=1.0, client_first_text_ms=None, client_terminal_kind="unknown")
    try:
        with pytest.raises(ValueError):
            exporter.submit_client_attempt(attempt, trace_id="0" * 32, parent_span_id=1)
        with pytest.raises(ValueError):
            exporter.submit_client_attempt(attempt, trace_id=cloud_trace_id_for_run(attempt.run_id), parent_span_id=0)
    finally:
        exporter.close(5.0)


def _set_cloud_env(monkeypatch, *, env="development", release=None, pk=None, sk=None):
    monkeypatch.setenv("FIT_TRACE_CLOUD_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", pk or f"pk-lf-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", sk or f"sk-lf-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("FIT_TRACE_ENVIRONMENT", env)
    if release is not None:
        monkeypatch.setenv("FIT_TRACE_RELEASE", release)


def test_lifespan_initializes_and_closes_real_exporter(monkeypatch):
    patch_default_database("cloud-trace-real-lifespan")
    patch_trace_database("cloud-trace-real-lifespan")
    _set_cloud_env(monkeypatch, release="lifespan-probe")

    async def scenario():
        async with http_module.lifespan(http_module.app):
            exporter = http_module.app.state.cloud_trace
            assert isinstance(exporter, CloudTraceExporter) and exporter._config.enabled is True and exporter._config.environment == "development"
            return exporter

    assert not asyncio.run(scenario())._thread.is_alive()


def test_lifespan_disabled_and_enabled_wiring(monkeypatch):
    from app.application.session.runtime import accepting_runs

    patch_default_database("cloud-trace-lifespan")
    patch_trace_database("cloud-trace-lifespan")
    for name in ("FIT_TRACE_CLOUD_ENABLED", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL", "FIT_TRACE_ENVIRONMENT", "FIT_TRACE_RELEASE"):
        monkeypatch.delenv(name, raising=False)

    async def disabled_lifespan():
        async with http_module.lifespan(http_module.app):
            assert http_module.app.state.cloud_trace is None

    asyncio.run(disabled_lifespan())
    events: list[str] = []

    class FakeSink:
        close_timeout_seconds, dropped_cloud_queue_full, dropped_cloud_close_timeout = 0.5, 0, 0
        submit = lambda self, _r: events.append("submit")  # noqa: E731
        submit_client_attempt = lambda self, _a, *, trace_id, parent_span_id: events.append("client_attempt")  # noqa: E731
        close = lambda self, timeout_seconds=5.0: events.append("close")  # noqa: E731

    class FakeExporter:
        @classmethod
        def create(cls, config, *, span_exporter=None):
            assert accepting_runs.is_set() is False and config.enabled is True and config.environment == "production"
            events.append("create")
            return FakeSink()

    _set_cloud_env(monkeypatch, env="production", pk="pk-lf-lifespan", sk="sk-lf-lifespan")
    monkeypatch.setattr(http_module, "CloudTraceExporter", FakeExporter)

    async def enabled_lifespan():
        async with http_module.lifespan(http_module.app):
            assert isinstance(http_module.app.state.cloud_trace, FakeSink)

    asyncio.run(enabled_lifespan())
    assert events == ["create", "close"]


SYSTEM = SystemMessage(role="system", content="客户端观测专项", timestamp=1)
ATTEMPTS_PATH = "/api/agent/client-attempts"


def disable_cloud(monkeypatch) -> None:
    monkeypatch.setenv("FIT_TRACE_CLOUD_ENABLED", "false")


def attempts_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=http_module.app), base_url="http://127.0.0.1:8000", headers={"Origin": "http://localhost:5173"}, timeout=10)


async def accept_send(service, session: str, text: str = "开始"):
    await service.create_session(session, "客户端观测")
    return await service.accept_send(SendCommand(operation_id=str(uuid4()), session_id=session, request=SendRequest(text=text)), system_message=SYSTEM)


def attempt_payload(session: str, operation: str, run_id: str | None, attempt_id: str | None = None, *, duration: float | None = 1234.5, first_text: float | None = 456.75, terminal: str = "completed", kind: str = "send", extra: dict | None = None) -> dict:
    body = {"session_id": session, "operation_id": operation, "run_id": run_id, "client_attempt_id": attempt_id or str(uuid4()), "attempt_kind": kind, "client_terminal_kind": terminal}
    if duration is not None:
        body["client_duration_ms"] = duration
    if first_text is not None:
        body["client_first_text_ms"] = first_text
    if extra is not None:
        body.update(extra)
    return body


def assert_detail(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store" and response.json()["detail"]["code"] == code


async def raw_attempt_post(chunks: list[bytes], content_length: int | None) -> list[dict]:
    pending, messages = list(chunks), []

    async def receive():
        return {"type": "http.request", "body": pending.pop(0), "more_body": bool(pending)} if pending else {"type": "http.request", "body": b"", "more_body": False}

    headers = [(b"host", b"127.0.0.1:8000"), (b"origin", b"http://localhost:5173"), (b"content-type", b"application/json")]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "server": ("127.0.0.1", 8000), "client": ("127.0.0.1", 12345), "scheme": "http", "method": "POST", "root_path": "", "path": ATTEMPTS_PATH, "raw_path": ATTEMPTS_PATH.encode(), "query_string": b"", "headers": headers}
    await http_module.app(scope, receive, lambda m: (messages.append(m), asyncio.sleep(0))[1])
    return messages


def test_client_attempt_endpoint_contract(monkeypatch):
    disable_cloud(monkeypatch)
    patch_default_database("client-attempt-contract")
    patch_trace_database("client-attempt-contract")

    async def scenario():
        async with http_module.lifespan(http_module.app):
            service = http_module.app.state.session_service
            repository = service._repository
            async with attempts_client() as client:
                session = str(uuid4())
                accepted = await accept_send(service, session)
                run = accepted.run
                op_id = accepted.operation.operation_id
                assert_detail(await client.post(ATTEMPTS_PATH, json=attempt_payload(session, op_id, run.id)), 409, "run_not_terminal")
                assert_detail(await client.post(ATTEMPTS_PATH, json=attempt_payload(session, str(uuid4()), None)), 409, "attempt_unassociated")
                assert_detail(await client.post(ATTEMPTS_PATH, json=attempt_payload(session, op_id, str(uuid4()))), 409, "attempt_unassociated")
                finished = await service.runs.finish_run(session, run.id, "completed")
                assert finished.run.finished_at is not None

                other = str(uuid4())
                other_send = await accept_send(service, other, "另一会话")
                await service.runs.finish_run(other, other_send.run.id, "completed")
                assert_detail(await client.post(ATTEMPTS_PATH, json=attempt_payload(session, other_send.operation.operation_id, other_send.run.id)), 409, "attempt_unassociated")

                edit_session = str(uuid4())
                edit_send = await accept_send(service, edit_session)
                await service.runs.finish_run(edit_session, edit_send.run.id, "completed")
                edit = await service.accept_edit(EditCommand(operation_id=str(uuid4()), session_id=edit_session, request=EditRequest(target_entry_id=edit_send.run.request_entry_id, text="编辑后内容")))
                await service.runs.finish_run(edit_session, edit.run.id, "completed")
                assert_detail(await client.post(ATTEMPTS_PATH, json=attempt_payload(edit_session, edit.operation.operation_id, edit.run.id)), 409, "attempt_unassociated")

                attempt_id = str(uuid4())
                accepted_body = attempt_payload(session, op_id, run.id, attempt_id)
                first = await client.post(ATTEMPTS_PATH, json=accepted_body)
                assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
                assert first.json() == {"status": "skipped", "reason": "cloud_unavailable", "observation_id": client_attempt_observation_id(run.id, attempt_id)}
                duplicate = await client.post(ATTEMPTS_PATH, json=accepted_body)
                assert duplicate.status_code == 200 and duplicate.json()["status"] == "duplicate" and duplicate.json()["observation_id"] == first.json()["observation_id"]
                assert_detail(await client.post(ATTEMPTS_PATH, json=attempt_payload(session, op_id, run.id, attempt_id, terminal="failed")), 409, "attempt_conflict")
                null_duplicate = await client.post(ATTEMPTS_PATH, json=attempt_payload(session, op_id, None, attempt_id))
                assert null_duplicate.status_code == 200 and null_duplicate.json()["status"] == "duplicate"
                partial_response = await client.post(ATTEMPTS_PATH, json=attempt_payload(session, op_id, run.id, duration=None, first_text=0.0, terminal="unknown"))
                assert partial_response.status_code == 200 and partial_response.json()["status"] == "skipped"

                invalid = [
                    attempt_payload(session, op_id, run.id, kind="edit"),
                    attempt_payload(session, op_id, run.id, terminal="running"),
                    attempt_payload(session, op_id, run.id, extra={"conversation": "正文"}),
                    attempt_payload(session, op_id, run.id, duration=True),
                    attempt_payload(session, op_id, run.id, duration=-1),
                    attempt_payload(session, op_id, run.id, duration=MAX_CLIENT_DURATION_MS + 1),
                    attempt_payload(session, op_id, run.id, duration=10, first_text=11),
                    attempt_payload(session, op_id, run.id, attempt_id=str(uuid1())),
                    attempt_payload(session, op_id, run.id, duration="10"),
                ]
                for payload in invalid:
                    assert_detail(await client.post(ATTEMPTS_PATH, json=payload), 422, "invalid_request")
                zero_response = await client.post(ATTEMPTS_PATH, json=attempt_payload(session, op_id, run.id, duration=0.0, first_text=0.0))
                assert zero_response.status_code == 200 and zero_response.json()["status"] == "skipped"

                async def _mutated_run_case(update: dict, status: int, code: str):
                    sid = str(uuid4())
                    acc = await accept_send(service, sid)
                    await service.runs.finish_run(sid, acc.run.id, "completed")
                    stored = await service.queries.require_run(sid, acc.run.id)
                    async with repository.transaction():
                        await repository.update_run(stored.model_copy(update=update))
                    assert_detail(await client.post(ATTEMPTS_PATH, json=attempt_payload(sid, acc.operation.operation_id, acc.run.id)), status, code)
                    return sid, acc, stored

                await _mutated_run_case({"status": "interrupted"}, 410, "attempt_unreportable")
                await _mutated_run_case({"finished_at": None}, 410, "attempt_unreportable")
                exp_sid, exp_acc, exp_stored = await _mutated_run_case({"finished_at": now_ms() - RECEIPT_WINDOW_MS - 1000}, 410, "attempt_expired")
                async with repository.transaction():
                    await repository.update_run(exp_stored.model_copy(update={"finished_at": now_ms() + 5000}))
                assert_detail(await client.post(ATTEMPTS_PATH, json=attempt_payload(exp_sid, exp_acc.operation.operation_id, exp_acc.run.id)), 410, "attempt_expired")

                stored = await service.queries.require_run(session, run.id)
                assert stored.status == "completed" and stored.finished_at == finished.run.finished_at

                material = json.dumps(attempt_payload(session, op_id, run.id)).encode("utf-8")
                exact = material + b" " * (4096 - len(material))
                assert len(exact) == 4096
                exact_response = await client.post(ATTEMPTS_PATH, content=exact, headers={"Content-Type": "application/json"})
                assert exact_response.status_code == 200, exact_response.text
                assert_detail(await client.post(ATTEMPTS_PATH, content=material + b" " * (4097 - len(material)), headers={"Content-Type": "application/json"}), 413, "request_size_exceeded")
                chunk = b" " * 3000
                assert (await raw_attempt_post([chunk, chunk], None))[0]["status"] == 413
                assert (await raw_attempt_post([chunk, chunk], 10))[0]["status"] == 413

    asyncio.run(scenario())


def test_client_attempt_endpoint_records_once_and_real_zero(monkeypatch):
    disable_cloud(monkeypatch)
    patch_default_database("client-attempt-recorded")
    patch_trace_database("client-attempt-recorded")

    async def scenario():
        capture = CapturingExporter()
        exporter = build_exporter(capture)
        async with http_module.lifespan(http_module.app):
            http_module.app.state.cloud_trace = exporter
            service, session = http_module.app.state.session_service, str(uuid4())
            accepted = await accept_send(service, session)
            finished = await service.runs.finish_run(session, accepted.run.id, "completed")
            attempt_id, partial_id = str(uuid4()), str(uuid4())
            body = attempt_payload(session, accepted.operation.operation_id, accepted.run.id, attempt_id, duration=1234.5, first_text=456.75, terminal="completed")
            async with attempts_client() as client:
                responses = await asyncio.gather(*(client.post(ATTEMPTS_PATH, json=body) for _ in range(6)))
                assert sorted(r.status_code for r in responses) == [200] * 5 + [202], [r.text for r in responses]
                recorded = next(r for r in responses if r.status_code == 202)
                observation_id = client_attempt_observation_id(accepted.run.id, attempt_id)
                assert recorded.json() == {"status": "recorded", "observation_id": observation_id}
                assert {r.json()["observation_id"] for r in responses} == {observation_id}
                partial = attempt_payload(session, accepted.operation.operation_id, accepted.run.id, partial_id, duration=None, first_text=0.0, terminal="unknown")
                assert (await client.post(ATTEMPTS_PATH, json=partial)).status_code == 202
                stored = await service.queries.require_run(session, accepted.run.id)
                assert stored.status == "completed" and stored.finished_at == finished.run.finished_at
        exporter.close(5.0)
        spans = list(capture.spans)
        assert {s.name for s in spans} == {"client_attempt"} and len(spans) == 2
        by_attempt = {dict(s.attributes)["fit.client_attempt_id"]: s for s in spans}
        first, second = by_attempt[attempt_id], by_attempt[partial_id]
        f_attrs, s_attrs = dict(first.attributes), dict(second.attributes)
        assert f_attrs["fit.client_duration_ms"] == 1234.5 and f_attrs["fit.client_first_text_ms"] == 456.75 and f_attrs["fit.client_terminal_kind"] == "completed"
        assert format(first.context.trace_id, "032x") == cloud_trace_id_for_run(accepted.run.id) and format(first.parent.span_id, "016x") == expected_span_id(accepted.run.id, 1) and format(first.context.span_id, "016x") == observation_id
        assert format(second.context.span_id, "016x") == client_attempt_observation_id(accepted.run.id, partial_id)
        assert "fit.client_duration_ms" not in s_attrs and s_attrs["fit.client_first_text_ms"] == 0.0 and s_attrs["fit.client_terminal_kind"] == "unknown"
        assert format(second.context.trace_id, "032x") == cloud_trace_id_for_run(accepted.run.id) and format(second.parent.span_id, "016x") == expected_span_id(accepted.run.id, 1)

    asyncio.run(scenario())


def test_client_attempt_endpoint_isolates_submit_failure(monkeypatch):
    disable_cloud(monkeypatch)
    patch_default_database("client-attempt-failure")
    patch_trace_database("client-attempt-failure")

    class FailingSink:
        def submit_client_attempt(self, attempt, *, trace_id, parent_span_id):
            raise RuntimeError("模拟观测提交故障")

    async def scenario():
        capture = CapturingExporter()
        exporter = build_exporter(capture)
        async with http_module.lifespan(http_module.app):
            service, session = http_module.app.state.session_service, str(uuid4())
            accepted = await accept_send(service, session)
            finished = await service.runs.finish_run(session, accepted.run.id, "completed")
            body = attempt_payload(session, accepted.operation.operation_id, accepted.run.id)
            http_module.app.state.cloud_trace = FailingSink()
            async with attempts_client() as client:
                assert_detail(await client.post(ATTEMPTS_PATH, json=body), 503, "observation_unavailable")
                stored = await service.queries.require_run(session, accepted.run.id)
                assert stored.status == "completed" and stored.finished_at == finished.run.finished_at
                http_module.app.state.cloud_trace = exporter
                retried = await client.post(ATTEMPTS_PATH, json=body)
                assert retried.status_code == 202 and retried.json()["status"] == "recorded"
        exporter.close(5.0)
        assert len(capture.spans) == 1 and capture.spans[0].name == "client_attempt"

    asyncio.run(scenario())


def test_client_attempt_cache_bounds_and_expiry():
    from app.interfaces.http_api.client_attempts import ClientAttemptCache

    assert CACHE_CAPACITY == 4096 and CACHE_TTL_SECONDS == 600.0
    cache = ClientAttemptCache(capacity=2, ttl_seconds=0.01)
    cache.put(("run", "a"), "one")
    cache.put(("run", "b"), "two")
    assert cache.classify(("run", "a"), "one") == "duplicate" and cache.classify(("run", "a"), "other") == "conflict"
    cache.put(("run", "c"), "three")
    assert cache.classify(("run", "a"), "one") == "new"
    time.sleep(0.02)
    assert cache.classify(("run", "b"), "two") == "new"
