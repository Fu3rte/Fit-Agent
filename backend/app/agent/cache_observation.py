import argparse
import json
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from time import time_ns
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from app.agent.telemetry import TraceSpan
from app.ai.messages import Model, Usage
from app.ai.types import ModelSpec

NORMAL_CALL, HISTORY_SUMMARY_CALL, TURN_PREFIX_SUMMARY_CALL = "normal", "history_summary", "turn_prefix_summary"
NORMAL_PURPOSE, SUMMARY_PURPOSE = "normal", "summary"
FIRST_CALL, APPEND_CALL, SUMMARY_CALL, RESET_CALL = "first", "append", "summary", "reset"
RESET_EVENTS = frozenset({"compaction", "model_switch", "edit", "branch", "overflow_recovery"})
_CACHE_STATUS_TO_SPAN: dict[str, tuple[str, str | None]] = {
    "stop": ("completed", "stop"), "length": ("completed", "length"), "toolUse": ("completed", "toolUse"),
    "error": ("failed", "error"), "aborted": ("cancelled", "aborted"), "failed": ("failed", None),
}

def observation_directory() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "cache-observation"

_SAFE_PATH_SEGMENTS = frozenset({
    "v1", "v1beta", "v2", "api", "openai", "anthropic",
    "chat", "completions", "messages", "responses", "models", "deployments", "engines",
})

def sanitize_endpoint(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    return urlunsplit((parts.scheme.lower(), f"{host}:{parts.port}" if parts.port is not None else host, parts.path.rstrip("/"), "", ""))

def redact_endpoint(endpoint: str) -> str:
    """Strip userinfo/query/fragment and mask non-standard path segments."""
    if not endpoint:
        return ""
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return "[redacted]"
    host = parts.hostname or ""
    if not host or not parts.scheme:
        return "[redacted]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    segments = [
        seg if seg.lower() in _SAFE_PATH_SEGMENTS else "[redacted]"
        for seg in parts.path.split("/")
        if seg
    ]
    path = "/" + "/".join(segments) if segments else ""
    return urlunsplit((parts.scheme.lower(), netloc, path, "", ""))

def _digest(value: object) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True).encode("utf-8")).hexdigest()

def extract_projection(request: dict, api: str) -> tuple[str, str, list[str]]:
    messages = list(request.get("messages") or [])
    system = request.get("system") if api == "anthropic-messages" else (messages.pop(0) if messages and messages[0].get("role") == "system" else None)
    tools = request.get("tools")
    return (_digest(system) if system is not None else ""), (_digest(tools) if tools else ""), [_digest(m) for m in messages]

def first_difference(previous: Sequence[str], current: Sequence[str]) -> int | None:
    for index, (left, right) in enumerate(zip(previous, current)):
        if left != right:
            return index
    return len(current) if len(current) < len(previous) else None

def _purpose(call_kind: str) -> str:
    return NORMAL_PURPOSE if call_kind == NORMAL_CALL else SUMMARY_PURPOSE

class ModelCallObservation(Model):
    observation_id: str
    recorded_at: int
    api: str
    provider: str
    model: str
    endpoint: str
    session_id: str
    run_id: str
    message_id: str | None
    compaction_id: str | None
    call_kind: str
    call_index: int
    category: str
    system_hash: str
    tools_hash: str
    message_fingerprints: list[str]
    first_difference_index: int | None
    known_events: list[str]
    status: str
    input_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None
    failure: dict | None = None
    attempt_index: int | None = None
    backoff_delay_ms: float | None = None

class CallObservationHandle:
    def __init__(self, owner: "CacheObserver", *, call_kind: str, purpose: str, message_id: str | None, compaction_id: str | None, call_index: int, events: list[str], span: TraceSpan | None = None) -> None:
        self._owner, self._call_kind, self._purpose, self._message_id, self._compaction_id, self._call_index, self._events, self._span = owner, call_kind, purpose, message_id, compaction_id, call_index, events, span
        self._record, self._finished = None, False
        self._attempt_index: int | None = None
        self._backoff_delay_ms: float | None = None
    @property
    def finished(self) -> bool:
        return self._finished
    def record_first_text(self) -> None:
        if self._span is not None:
            self._span.record_first_text()
    def record_attempt(self, *, attempt_index: int, backoff_delay_ms: float | None = None) -> None:
        if type(attempt_index) is not int or attempt_index < 1:
            raise ValueError("attempt_index 必须为正整数")
        if backoff_delay_ms is not None and backoff_delay_ms < 0:
            raise ValueError("backoff_delay_ms 必须为非负数")
        self._attempt_index, self._backoff_delay_ms = attempt_index, backoff_delay_ms
        if self._span is not None:
            self._span.set_attributes({"attempt_count": attempt_index})
    def observe(self, request: dict, model: ModelSpec) -> None:
        if self._record is not None:
            raise ValueError("同一次真实调用不能重复观测请求")
        owner, (system_hash, tools_hash, fps) = self._owner, extract_projection(request, model.api)
        key = f"{owner.session_id}|{self._purpose}"
        prev, events, diff = owner.chains.get(key), list(self._events), None
        if self._call_kind != NORMAL_CALL:
            category = SUMMARY_CALL
        elif prev is None:
            category = FIRST_CALL
        else:
            diff = first_difference(prev["message_fingerprints"], fps)
            events.extend(tag for cond, tag in ((prev["system_hash"] != system_hash, "system_change"), (prev["tools_hash"] != tools_hash, "tools_change"), ((prev["provider"], prev["model"]) != (model.provider, model.id), "model_switch")) if cond)
            category = RESET_CALL if (diff == 0 or (RESET_EVENTS & set(events))) else APPEND_CALL
        obs_id = uuid4().hex
        self._record = ModelCallObservation(observation_id=obs_id, recorded_at=time_ns() // 1_000_000, api=model.api, provider=model.provider, model=model.id, endpoint=sanitize_endpoint(model.base_url), session_id=owner.session_id, run_id=owner.run_id, message_id=self._message_id, compaction_id=self._compaction_id, call_kind=self._call_kind, call_index=self._call_index, category=category, system_hash=system_hash, tools_hash=tools_hash, message_fingerprints=fps, first_difference_index=diff, known_events=list(dict.fromkeys(events)), status="pending", attempt_index=self._attempt_index, backoff_delay_ms=self._backoff_delay_ms)
        owner.record_chain(key, model, system_hash, tools_hash, fps, obs_id)
    def finish(self, usage: Usage | None, status: str) -> None:
        if not self._finished:
            self._finished = True
            self._write(usage, status)
    def fail(self, aborted: bool, error_info: dict | None = None) -> None:
        if not self._finished:
            self._finished = True
            self._write(None, "aborted" if aborted else "failed", error_info)
    def _write(self, usage: Usage | None, status: str, failure: dict | None = None) -> None:
        if (record := self._record) is None:
            return
        update: dict = {"status": status, **({"failure": failure} if failure is not None else {})}
        if self._attempt_index is not None:
            update["attempt_index"] = self._attempt_index
        if self._backoff_delay_ms is not None:
            update["backoff_delay_ms"] = self._backoff_delay_ms
        if usage is not None:
            update.update(input_tokens=int(usage.input), cache_read_tokens=int(usage.cache_read), cache_write_tokens=int(usage.cache_write), output_tokens=int(usage.output))
        self._record = record.model_copy(update=update)
        try:
            self._owner.persist(self._record)
        finally:
            if self._span is not None:
                span_status, stop_reason = _CACHE_STATUS_TO_SPAN.get(status, ("failed", None))
                attrs: dict[str, object] = {
                    "observation_id": self._record.observation_id,
                    "cache_category": self._record.category,
                    "cache_events": list(self._record.known_events),
                }
                if stop_reason is not None:
                    attrs["stop_reason"] = stop_reason
                if self._record.first_difference_index is not None:
                    attrs["first_difference_index"] = self._record.first_difference_index
                if self._attempt_index is not None:
                    attrs["attempt_count"] = self._attempt_index
                if usage is not None:
                    attrs.update(
                        input_tokens=int(usage.input),
                        output_tokens=int(usage.output),
                        cache_read_tokens=int(usage.cache_read),
                        cache_write_tokens=int(usage.cache_write),
                        total_tokens=int(usage.total_tokens),
                    )
                    if "reasoning" in usage.model_fields_set and usage.reasoning is not None:
                        attrs["reasoning_tokens"] = int(usage.reasoning)
                    if "cache_write_1h" in usage.model_fields_set and usage.cache_write_1h is not None:
                        attrs["cache_write_1h_tokens"] = int(usage.cache_write_1h)
                self._span.set_attributes(attrs)
                self._span.set_status(span_status)

class CacheObserver:
    def __init__(self, *, session_id: str, run_id: str, directory: Path | str | None = None, contains: Callable[[object], bool] | None = None) -> None:
        self.session_id, self.run_id = session_id, run_id
        self._directory = Path(directory) if directory is not None else observation_directory()
        self._contains, self._call_index, self._pending = contains, 0, []
        self.chains: dict[str, dict] = self._load_chains()
    def _path(self) -> Path:
        return self._directory / f"{self.session_id}.jsonl"
    def _load_chains(self) -> dict[str, dict]:
        chains: dict[str, dict] = {}
        with suppress(Exception):
            if (path := self._path()).exists():
                for rec in _read_records(path):
                    if rec.session_id == self.session_id:
                        self._call_index = max(self._call_index, rec.call_index)
                        chains[f"{rec.session_id}|{_purpose(rec.call_kind)}"] = {"system_hash": rec.system_hash, "tools_hash": rec.tools_hash, "provider": rec.provider, "model": rec.model, "message_fingerprints": rec.message_fingerprints, "observation_id": rec.observation_id}
        return chains
    def record_chain(self, key: str, model: ModelSpec, system_hash: str, tools_hash: str, fingerprints: list[str], observation_id: str) -> None:
        self.chains[key] = {"system_hash": system_hash, "tools_hash": tools_hash, "provider": model.provider, "model": model.id, "message_fingerprints": fingerprints, "observation_id": observation_id}
    def note_event(self, tag: str) -> None:
        self._pending.append(tag)
    def start_call(self, call_kind: str, *, message_id: str | None = None, compaction_id: str | None = None, span: TraceSpan | None = None) -> CallObservationHandle:
        if call_kind not in (NORMAL_CALL, HISTORY_SUMMARY_CALL, TURN_PREFIX_SUMMARY_CALL):
            raise ValueError(f"未知调用用途: {call_kind}")
        self._call_index += 1
        events, self._pending = self._pending, []
        return CallObservationHandle(self, call_kind=call_kind, purpose=_purpose(call_kind), message_id=message_id, compaction_id=compaction_id, call_index=self._call_index, events=events, span=span)
    def persist(self, observation: ModelCallObservation) -> None:
        with suppress(Exception):
            payload = observation.model_dump()
            if self._contains is not None and self._contains(payload):
                return
            path = self._path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n")

def _read_records(path: Path) -> list[ModelCallObservation]:
    return [ModelCallObservation.model_validate(json.loads(line)) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

def read_observations(directory: Path | str | None = None) -> list[ModelCallObservation]:
    root = Path(directory) if directory is not None else observation_directory()
    return [rec for path in sorted(root.glob("*.jsonl")) for rec in _read_records(path)] if root.exists() else []

def read_session_observations(
    session_id: str,
    *,
    run_id: str | None = None,
    directory: Path | str | None = None,
    contains: Callable[[object], bool] | None = None,
) -> list[ModelCallObservation]:
    """Read redacted observations for a session, backwards-compatible with older JSONL lines."""
    if not session_id or Path(session_id).name != session_id or session_id in {".", ".."}:
        raise ValueError("非法 session_id")
    root = Path(directory) if directory is not None else observation_directory()
    path = root / f"{session_id}.jsonl"
    if not path.exists():
        return []
    records: list[ModelCallObservation] = []
    for rec in _read_records(path):
        if rec.session_id != session_id:
            continue
        if run_id is not None and rec.run_id != run_id:
            continue
        redacted = rec.model_copy(update={"endpoint": redact_endpoint(rec.endpoint)})
        if contains is not None and contains(redacted.model_dump()):
            continue
        records.append(redacted)
    return sorted(records, key=lambda r: (r.call_index, r.recorded_at))

def _usage_totals(records: Sequence[ModelCallObservation]) -> dict:
    available = [r for r in records if r.input_tokens is not None]
    inp, read, write, out = (sum(getattr(r, f) or 0 for r in available) for f in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"))
    denom = inp + read + write
    return {"calls": len(records), "usage_available_calls": len(available), "usage_missing_calls": len(records) - len(available), "input_tokens": inp, "cache_read_tokens": read, "cache_write_tokens": write, "output_tokens": out, "hit_rate": (read / denom) if denom > 0 else None}

def _bucket(records: Sequence[ModelCallObservation]) -> dict:
    return {**_usage_totals(records), "categories": {n: _usage_totals([r for r in records if r.category == n]) for n in (FIRST_CALL, APPEND_CALL, SUMMARY_CALL, RESET_CALL)}}

def summarize_observations(records: Iterable[ModelCallObservation]) -> dict:
    ordered = sorted({r.observation_id: r for r in records}.values(), key=lambda i: (i.session_id, i.call_index))
    groups: dict[tuple[str, str], list[ModelCallObservation]] = {}
    for rec in ordered:
        groups.setdefault((rec.model, rec.endpoint), []).append(rec)
    return {"calls": len(ordered), "totals": _bucket(ordered), "groups": [{"model": k[0], "endpoint": k[1], **_bucket(v)} for k, v in sorted(groups.items())]}

def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="读取并汇总本地模型调用缓存观测记录。")
    parser.add_argument("--directory", default=None, help="观测目录，默认使用配置目录。")
    parser.add_argument("--session", default=None, help="只汇总指定会话。")
    args = parser.parse_args(argv)
    records = [r for r in read_observations(args.directory) if not args.session or r.session_id == args.session]
    print(json.dumps(summarize_observations(records), ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
