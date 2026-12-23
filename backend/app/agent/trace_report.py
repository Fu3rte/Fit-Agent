import argparse
import asyncio
import json
import statistics
import sys
from collections.abc import Sequence
from pathlib import Path
from time import time_ns
from uuid import UUID

import aiosqlite

from app.agent import telemetry
from app.agent.telemetry import SpanName, SpanRecord, SpanStatus

_RETENTION_MS = telemetry.RETENTION_DAYS * 86_400_000
_GROUP_ORDER = {name: i for i, name in enumerate(("agent_run", "model", "tool", "compaction", "confirmation"))}
_FIRST_TEXT_NAMES = (SpanName.agent_run, SpanName.model)
_USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "cache_write_1h_tokens", "total_tokens")
_CACHE_FIELDS = ("input_tokens", "cache_read_tokens", "cache_write_tokens")
_SELECT = "SELECT trace_id, span_id, parent_span_id, session_id, run_id, operation_id, name, started_at, finished_at, duration_ms, status, error_code, attributes FROM spans"

def _readonly_uri(path: Path) -> str:
    return f"file:///{Path(path).as_posix().lstrip('/')}?mode=ro"

def _uuid_argument(value: str) -> str:
    try:
        return str(UUID(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"非法 UUID: {value}") from error

def _resolve_window(from_ms: int | None, to_ms: int | None, now_ms: int) -> tuple[int, int]:
    lower = now_ms - _RETENTION_MS
    start, end = (lower if from_ms is None else from_ms), (now_ms if to_ms is None else to_ms)
    if not lower <= start <= now_ms:
        raise ValueError(f"--from 超出最近 {telemetry.RETENTION_DAYS} 天合法范围: {start}")
    if not lower <= end <= now_ms:
        raise ValueError(f"--to 超出最近 {telemetry.RETENTION_DAYS} 天合法范围: {end}")
    if start >= end:
        raise ValueError("时间窗口为空区间" if start == end else "时间窗口为反向区间")
    return start, end

async def _fetch(sql: str, parameters: tuple) -> list[SpanRecord]:
    conn = await aiosqlite.connect(_readonly_uri(telemetry.trace_database_path()), uri=True, isolation_level=None)
    conn.row_factory = aiosqlite.Row
    try:
        cur = await conn.execute(sql, parameters)
        try:
            rows = await cur.fetchall()
        finally:
            await cur.close()
    finally:
        await conn.close()
    return [SpanRecord.model_validate({**dict(row), "attributes": json.loads(row["attributes"])}) for row in rows]

def _distribution(values: Sequence[float]) -> dict:
    if not values:
        return {"samples": 0, "mean": None, "p50": None, "p95": None, "max": None}
    if len(values) == 1:
        v = float(values[0])
        return {"samples": 1, "mean": v, "p50": v, "p95": v, "max": v}
    o = sorted(values)
    return {"samples": len(o), "mean": statistics.fmean(o), "p50": statistics.median(o), "p95": statistics.quantiles(o, n=100, method="inclusive")[94], "max": max(o)}

def _usage(records: Sequence[SpanRecord]) -> dict:
    summary: dict = {f: {"total": sum(vs) if (vs := [r.attributes[f] for r in records if r.attributes.get(f) is not None]) else None, "samples": len(vs)} for f in _USAGE_FIELDS}
    common = [r for r in records if all(r.attributes.get(f) is not None for f in _CACHE_FIELDS)]
    reads, total = sum(r.attributes["cache_read_tokens"] for r in common), sum(sum(r.attributes[f] for f in _CACHE_FIELDS) for r in common)
    summary.update(cache_hit_rate=reads / total if total else None, cache_samples=len(common))
    return summary

def _group_key(r: SpanRecord) -> tuple:
    return (r.name.value, r.attributes.get("provider"), r.attributes.get("model"), r.attributes.get("call_kind"), None) if r.name == SpanName.model else (r.name.value, None, None, None, r.attributes.get("tool_name") if r.name == SpanName.tool else None)

def _summarize(key: tuple, records: Sequence[SpanRecord]) -> dict:
    name, provider, model, call_kind, tool_name = key
    statuses = {s.value: sum(1 for r in records if r.status == s) for s in SpanStatus}
    calls, completed = len(records), [r for r in records if r.status == SpanStatus.completed]
    slow = sorted(records, key=lambda r: (r.duration_ms, r.started_at, r.trace_id, r.span_id), reverse=True)[:20]
    return {
        "key": {"name": name, "provider": provider, "model": model, "call_kind": call_kind, "tool_name": tool_name},
        "calls": calls, "status_counts": statuses, "failure_rate": statuses["failed"] / calls, "cancellation_rate": statuses["cancelled"] / calls,
        "duration_ms": _distribution([r.duration_ms for r in completed]),
        "first_text_ms": _distribution([r.attributes["first_text_ms"] for r in completed if r.attributes.get("first_text_ms") is not None]) if name in _FIRST_TEXT_NAMES else None,
        "usage": _usage(records) if name == SpanName.model else None,
        "slow_calls": [{"trace_id": r.trace_id, "span_id": r.span_id, "started_at": r.started_at, "duration_ms": r.duration_ms, "status": r.status.value} for r in slow],
    }

async def collect_metrics(*, from_ms: int | None, to_ms: int | None, session_id: str | None) -> dict:
    start, end = _resolve_window(from_ms, to_ms, time_ns() // 1_000_000)
    clause = " AND session_id = ?" if session_id is not None else ""
    records = await _fetch(f"{_SELECT} WHERE trace_id IN (SELECT trace_id FROM spans WHERE parent_span_id IS NULL AND started_at >= ? AND started_at < ?{clause}) ORDER BY trace_id, span_id", tuple([start, end] + ([session_id] if session_id is not None else [])))
    buckets: dict[tuple, list[SpanRecord]] = {}
    for r in records:
        if r.name != SpanName.turn:
            buckets.setdefault(_group_key(r), []).append(r)
    return {"window": {"from": start, "to": end}, "groups": [_summarize(k, buckets[k]) for k in sorted(buckets, key=lambda k: (_GROUP_ORDER[k[0]], k[1] or "", k[2] or "", k[3] or "", k[4] or ""))]}

async def collect_show(*, run_id: str | None, operation_id: str | None, session_id: str | None) -> dict:
    id_clause, ident = ("name = 'agent_run' AND run_id = ?", run_id) if run_id is not None else ("name = 'confirmation' AND operation_id = ?", operation_id)
    clause = " AND session_id = ?" if session_id is not None else ""
    rows = await _fetch(f"{_SELECT} WHERE trace_id = (SELECT trace_id FROM spans WHERE parent_span_id IS NULL AND {id_clause} AND started_at >= ?{clause}) ORDER BY span_id", tuple([ident, time_ns() // 1_000_000 - _RETENTION_MS] + ([session_id] if session_id is not None else [])))
    return {"spans": [r.model_dump(mode="json") for r in rows]}

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.agent.trace_report", description="本地 Trace JSON 报告")
    subs = parser.add_subparsers(dest="command", required=True)
    m = subs.add_parser("metrics", help="统计时间窗口内的分组指标")
    m.add_argument("--from", dest="from_ms", type=int, default=None, help="UTC 毫秒下界")
    m.add_argument("--to", dest="to_ms", type=int, default=None, help="UTC 毫秒上界")
    m.add_argument("--session-id", dest="session_id", type=_uuid_argument, default=None)
    s = subs.add_parser("show", help="展示一次执行的完整链路")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--run-id", dest="run_id", type=_uuid_argument, default=None)
    g.add_argument("--operation-id", dest="operation_id", type=_uuid_argument, default=None)
    s.add_argument("--session-id", dest="session_id", type=_uuid_argument, default=None)
    args = parser.parse_args(argv)
    try:
        payload = asyncio.run(collect_metrics(from_ms=args.from_ms, to_ms=args.to_ms, session_id=args.session_id) if args.command == "metrics" else collect_show(run_id=args.run_id, operation_id=args.operation_id, session_id=args.session_id))
    except Exception as error:
        print(f"trace_report: {type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(2) from error
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
