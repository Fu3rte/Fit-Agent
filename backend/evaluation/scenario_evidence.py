import hashlib
import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.agent.cache_observation import CacheObserver, sanitize_endpoint
from app.ai.messages import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCall,
    ToolResultMessage,
    text_projection,
)
from app.ai.types import CallObservation, ModelSpec
from app.application.session.queries import SessionQueries
from app.domain.business.models import (
    PendingProposalCancellation,
    PlanPendingProposal,
    PlanSaveRecord,
    ProfilePendingProposal,
    ProfileSaveRecord,
    SaveConfirmationOperation,
    WorkoutListArguments,
    WorkoutPendingProposal,
    WorkoutRecord,
    WorkoutSaveRecord,
)
from app.domain.business.repository import BusinessRepository
from app.domain.session.models import (
    BusinessContextEntry,
    CompactionEntry,
    SessionMessageEntry,
)
from evaluation.contracts import (
    BusinessProjection,
    ContextItem,
    ContextSource,
    MessageNode,
    ModelVisibleSearch,
    NonEmptyText,
    ProposalBinding,
    SearchResponseEvidence,
    ToolNode,
    VisibleExercise,
)
from evaluation.deterministic_assertions import EventTarget

BUSINESS_CONTEXT_TAG = "<business_context>"

def _chk(bad: bool, message: str, exc: type[Exception] = ValueError) -> None:
    if bad:
        raise exc(message)

class ScenarioEvidenceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
class ContextMappingError(ValueError):
    pass
class ContextAmbiguousError(ContextMappingError):
    pass
class ContextGap(ScenarioEvidenceModel):
    reason: NonEmptyText
    role: str | None = None
    message_entry_id: NonEmptyText | None = None
    tool_call_id: NonEmptyText | None = None
    content_sha256: NonEmptyText | None = None
    ambiguous: bool = False
class ContextMapping(ScenarioEvidenceModel):
    items: list[ContextItem]
    gaps: list[ContextGap]
    tool_identity_map: dict[str, str]
    @property
    def ambiguous(self) -> bool:
        return any(gap.ambiguous for gap in self.gaps)
class CancelEvidence(ScenarioEvidenceModel):
    tool_call_id: NonEmptyText
    business_kind: str
    proposal_id: NonEmptyText
    result: dict[str, Any]
    session_id: NonEmptyText
    run_id: NonEmptyText
    request_entry_id: NonEmptyText
    source_entry_id: NonEmptyText
    result_entry_id: NonEmptyText
class EvaluationCallRecord(ScenarioEvidenceModel):
    sequence: int = Field(ge=0)
    call_kind: NonEmptyText
    message_id: NonEmptyText | None = None
    compaction_id: NonEmptyText | None = None
    api: NonEmptyText
    provider: NonEmptyText
    model: NonEmptyText
    request_sha256: NonEmptyText
    request_path: NonEmptyText
    status: NonEmptyText | None = None
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    usage: dict[str, Any] | None = None
    failure: dict[str, Any] | None = None

def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
def _existing_sequence(path: Path) -> int:
    if not path.exists():
        return 0
    seqs = [int(json.loads(line)["sequence"]) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return 0 if not seqs else max(seqs) + 1

class EvaluationCallRecorder:
    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._directory.mkdir(parents=True, exist_ok=True)
        self._lock, self._index_path = Lock(), directory / "calls.jsonl"
        self._sequence = _existing_sequence(self._index_path)
        self._records: list[EvaluationCallRecord] = []
        self._requests: dict[int, dict] = {}
    @property
    def records(self) -> list[EvaluationCallRecord]:
        with self._lock:
            return list(self._records)
    @property
    def requests(self) -> dict[int, dict]:
        with self._lock:
            return dict(self._requests)
    def record_request(self, request: dict, model: ModelSpec, call_kind: str, message_id: str | None, compaction_id: str | None, *, contains: Callable[[object], bool] | None = None) -> int:
        payload = canonical_json(request)
        _chk(contains is not None and contains(request), "模型请求包含受保护凭据，拒绝写入评测全文证据")
        digest = sha256_text(payload)
        with self._lock:
            sequence = self._sequence
            self._sequence += 1
            relative = PurePosixPath("requests") / f"{sequence:06d}-{digest[:12]}.json"
            _atomic_write_text(self._directory / relative, payload)
            record = EvaluationCallRecord(sequence=sequence, call_kind=call_kind, message_id=message_id, compaction_id=compaction_id, api=model.api, provider=model.provider, model=model.id, request_sha256=digest, request_path=str(relative))
            self._records.append(record)
            self._requests[sequence] = request
            with self._index_path.open("a", encoding="utf-8") as handle:
                handle.write(record.model_dump_json() + "\n")
            return sequence
    def record_outcome(self, sequence: int, status: str, usage, failure: dict | None = None) -> None:
        with self._lock:
            record = next(i for i in self._records if i.sequence == sequence)
            updated = record.model_copy(update={"status": status, "input_tokens": None if usage is None else int(usage.input), "output_tokens": None if usage is None else int(usage.output), "usage": None if usage is None else usage.model_dump(mode="json"), "failure": failure})
            self._records[self._records.index(record)] = updated
            with self._index_path.open("a", encoding="utf-8") as handle:
                handle.write(updated.model_dump_json() + "\n")

class _EvaluationCallHandle(CallObservation):
    def __init__(self, inner: CallObservation, recorder: EvaluationCallRecorder, call_kind: str, message_id: str | None, compaction_id: str | None, contains: Callable[[object], bool] | None) -> None:
        self._inner, self._recorder, self._call_kind = inner, recorder, call_kind
        self._message_id, self._compaction_id, self._contains, self._sequence = message_id, compaction_id, contains, None
    @property
    def sequence(self) -> int | None:
        return self._sequence
    @property
    def finished(self) -> bool:
        return self._inner.finished
    def record_first_text(self) -> None:
        self._inner.record_first_text()
    def observe(self, request: dict, model: ModelSpec) -> None:
        self._inner.observe(request, model)
        self._sequence = self._recorder.record_request(request, model, self._call_kind, self._message_id, self._compaction_id, contains=self._contains)
    def finish(self, usage, status: str) -> None:
        if self._sequence is not None:
            self._recorder.record_outcome(self._sequence, status, usage)
        self._inner.finish(usage, status)
    def fail(self, aborted: bool, error_info: dict | None = None) -> None:
        if self._sequence is not None:
            self._recorder.record_outcome(self._sequence, "aborted" if aborted else "failed", None, error_info)
        self._inner.fail(aborted, error_info)

class EvaluationObserver(CacheObserver):
    def __init__(self, *, session_id: str, run_id: str, directory: Path, contains: Callable[[object], bool] | None, recorder: EvaluationCallRecorder) -> None:
        super().__init__(session_id=session_id, run_id=run_id, directory=directory, contains=contains)
        self._recorder = recorder
    def start_call(self, call_kind: str, *, message_id: str | None = None, compaction_id: str | None = None, span=None) -> CallObservation:
        return _EvaluationCallHandle(super().start_call(call_kind, message_id=message_id, compaction_id=compaction_id, span=span), self._recorder, call_kind, message_id, compaction_id, self._contains)

def _pending_from_snapshot(snapshot, model_cls, kind: str, extra_fields: Sequence[str]):
    if snapshot.display_entry_id is None:
        return None
    return model_cls(business_kind=kind, **{k: getattr(snapshot, k) for k in ("proposal_id", "status", "payload", "request_entry_id", "source_entry_id", "display_entry_id", "confirmation_entry_id", *extra_fields)})
def _profile_pending(snapshot):
    return _pending_from_snapshot(snapshot, ProfilePendingProposal, "profile", ("profile_id", "base_profile_version"))
def _plan_pending(snapshot):
    return _pending_from_snapshot(snapshot, PlanPendingProposal, "plan", ("preparation_kind", "base_profile_version", "base_plan_id"))
def _workout_pending(snapshot):
    return _pending_from_snapshot(snapshot, WorkoutPendingProposal, "workout", ("performed_on", "base_workout_id", "base_workout_version"))

async def _all_workouts(repository: BusinessRepository) -> list[WorkoutRecord]:
    page, collected = 1, []
    while True:
        result = await repository.list_workouts(WorkoutListArguments(page=page, page_size=100))
        collected.extend(result.items)
        if len(collected) >= result.total:
            break
        _chk(not result.items, "训练记录分页未覆盖全部记录", RuntimeError)
        page += 1
    _chk(len(collected) != result.total, "训练记录分页数量与 total 不一致", RuntimeError)
    return collected

async def read_business_projection(repository: BusinessRepository, session_ids: Sequence[str]) -> BusinessProjection:
    async with repository.transaction():
        profile, plans, workouts = await repository.get_profile(), await repository.list_plans(), await _all_workouts(repository)
        save_records: list[ProfileSaveRecord | PlanSaveRecord | WorkoutSaveRecord] = []
        proposals: list[ProfilePendingProposal | PlanPendingProposal | WorkoutPendingProposal] = []
        operations: list[SaveConfirmationOperation] = []
        for sid in session_ids:
            for getter in (repository.list_save_records, repository.list_plan_save_records, repository.list_workout_save_records):
                save_records.extend(await getter(sid))
            for getter, builder in ((repository.list_snapshots, _profile_pending), (repository.list_plan_snapshots, _plan_pending), (repository.list_workout_snapshots, _workout_pending)):
                proposals.extend(p for s in await getter(sid) if (p := builder(s)) is not None)
            operations.extend(await repository.list_confirmation_operations(sid))
    return BusinessProjection(profile=profile, plans=plans, workouts=workouts, save_records=save_records, proposals=proposals, confirmation_operations=operations, cancellations=[])

async def read_business_projection_with_cancellations(repository: BusinessRepository, queries: SessionQueries, session_ids: Sequence[str]) -> BusinessProjection:
    projection, evidence = await read_business_projection(repository, session_ids), await read_cancel_evidence(queries, session_ids)
    return projection.model_copy(update={"cancellations": [PendingProposalCancellation(business_kind=i.business_kind, proposal_id=i.proposal_id) for i in evidence]})

def proposal_payload(proposal, business_kind: str):
    _chk(proposal.business_kind != business_kind, "提案业务类型与目标不一致")
    return proposal.payload

def build_proposal_bindings(projection: BusinessProjection, entry_to_event: dict[str, str], confirmation_operations: dict[str, str] | None = None) -> dict[str, ProposalBinding]:
    result, operations = {}, confirmation_operations or {}
    for proposal in projection.proposals:
        if (event_id := entry_to_event.get(proposal.request_entry_id)) is None:
            continue
        reference = f"{proposal.business_kind}-proposal-{event_id}"
        _chk(reference in result, f"proposal_ref 存在多个真实提案: {reference}")
        result[reference] = ProposalBinding(proposal_ref=reference, business_kind=proposal.business_kind, proposal_id=proposal.proposal_id, display_entry_id=proposal.display_entry_id, confirmation_entry_id=proposal.confirmation_entry_id, confirmation_operation_id=operations.get(reference))
    return result

def display_content_for(entry, business_kind: str) -> tuple[dict[str, Any], str | None, str | None]:
    _chk(not isinstance(entry, SessionMessageEntry), "展示节点不是消息节点")
    message = entry.messages[0]
    _chk(not isinstance(message, ToolResultMessage), "展示节点不是工具结果")
    try:
        payload = json.loads(text_projection(message.content))
    except ValueError as error:
        raise ValueError("展示节点正文不是合法 JSON") from error
    _chk(not isinstance(payload, dict), "展示节点正文必须为 JSON 对象")
    return payload, message.tool_call_id, message.tool_name

def content_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") if isinstance(b, dict) and b.get("type") == "text" else (b.text if isinstance(b, TextContent) else "") for b in content)
def extract_anthropic_blocks(message: dict) -> list[dict]:
    return content if isinstance((content := message.get("content")), list) else []

def _tool_call_names(messages: Sequence[dict]) -> dict[str, str]:
    names: dict[str, str] = {}
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            if call.get("id") and (name := (call.get("function") or {}).get("name")):
                names[call["id"]] = name
        for block in extract_anthropic_blocks(message):
            if block.get("type") == "tool_use" and block.get("id"):
                names[block["id"]] = block.get("name", "")
    return names

@dataclass(frozen=True)
class RequestContextEntry:
    kind: str
    content: str
    tool_call_id: str | None = None
    tool_name: str | None = None
@dataclass(frozen=True)
class RequestProjection:
    events: list[RequestContextEntry | ContextGap]

def request_context_projection(request: dict) -> RequestProjection:
    raw_messages = list(request.get("messages") or [])
    names, events, system = _tool_call_names(raw_messages), [], request.get("system")
    if isinstance(system, str) and system.strip():
        events.append(RequestContextEntry(kind="system", content=system))
    elif raw_messages and raw_messages[0].get("role") == "system" and (text := content_text(raw_messages[0].get("content", ""))).strip():
        events.append(RequestContextEntry(kind="system", content=text))
    for message in raw_messages:
        role = message.get("role")
        if role == "system":
            continue
        if role == "tool":
            if tid := message.get("tool_call_id") or "":
                events.append(RequestContextEntry(kind="tool", content=content_text(message.get("content", "")), tool_call_id=tid, tool_name=names.get(tid)))
            continue
        blocks = extract_anthropic_blocks(message)
        if role == "user":
            if tool_blocks := [b for b in blocks if b.get("type") == "tool_result"]:
                for b in tool_blocks:
                    if tid := b.get("tool_use_id") or "":
                        events.append(RequestContextEntry(kind="tool", content=content_text(b.get("content", "")), tool_call_id=tid, tool_name=names.get(tid)))
                events.extend(RequestContextEntry(kind="user", content=b["text"]) for b in blocks if b.get("type") == "text" and b.get("text", "").strip())
            elif (text := content_text(message.get("content", ""))).strip():
                events.append(RequestContextEntry(kind="user", content=text))
        elif role == "assistant":
            text = content_text(message.get("content", ""))
            tool_calls = message.get("tool_calls") or [b for b in blocks if b.get("type") == "tool_use"]
            if text.strip():
                events.append(RequestContextEntry(kind="assistant", content=text))
            elif tool_calls:
                events.append(RequestContextEntry(kind="assistant_tool_only", content=text))
        else:
            events.append(ContextGap(reason=f"未知协议角色: {role}", role=str(role), content_sha256=sha256_text(content_text(message.get("content", ""))), ambiguous=True))
    return RequestProjection(events=events)

def normalize_tool_id(identifier: str, api: str) -> str:
    pattern, prefix = (r"[A-Za-z0-9_-]{1,64}", "toolu_") if api == "anthropic-messages" else (r"[A-Za-z0-9_-]{1,40}", "call_")
    return identifier if re.fullmatch(pattern, identifier) else prefix + hashlib.sha256(identifier.encode()).hexdigest()[:32]
def _node_kind(entry: object) -> str:
    return "business_context" if isinstance(entry, BusinessContextEntry) else ("compaction" if isinstance(entry, CompactionEntry) else "message")

@dataclass(frozen=True)
class RequestNodes:
    nodes: list[MessageNode]
    tool_nodes: list[ToolNode]

async def read_request_nodes(queries: SessionQueries, session_id: str, leaf_id: str) -> RequestNodes:
    projection = await queries.get_projection(session_id, leaf_id)
    entries = {e.id: e for e in projection.path}
    nodes, tool_nodes = [], []
    for message, entry_id in zip(projection.context.messages, projection.context.source_entry_ids):
        entry = entries[entry_id]
        if isinstance(message, ToolResultMessage):
            tool_nodes.append(ToolNode(tool_call_id=message.tool_call_id, tool_name=message.tool_name, content=text_projection(message.content), entry_id=entry.id, session_id=session_id, run_id=entry.run_id, is_error=message.is_error))
        else:
            nodes.append(MessageNode(entry_id=entry.id, session_id=session_id, role=message.role, content=message_visible_text(message), kind=_node_kind(entry), has_attachments=isinstance(entry, SessionMessageEntry) and bool(entry.attachments), run_id=entry.run_id))
    return RequestNodes(nodes=nodes, tool_nodes=tool_nodes)

def tool_nodes_by_visible(tool_nodes: Sequence[ToolNode], api: str) -> dict[str, ToolNode]:
    nodes, owners = {}, {}
    for node in tool_nodes:
        visible = normalize_tool_id(node.tool_call_id, api)
        owner = owners.get(visible)
        _chk(owner is not None and owner != node.entry_id, f"同一工具调用 ID 存在多份持久化结果: {visible}", ContextMappingError)
        nodes[visible], owners[visible] = node, node.entry_id
    return nodes

def _cancel_source_call(result: SessionMessageEntry, message_entries: dict[str, SessionMessageEntry], tool_call_id: str) -> tuple[SessionMessageEntry, ToolCall] | None:
    parent_id, visited = result.parent_id, set()
    while parent_id is not None and parent_id not in visited:
        visited.add(parent_id)
        if (parent := message_entries.get(parent_id)) is None:
            return None
        for block in (parent.messages[0].content if isinstance(parent.messages[0], AssistantMessage) else ()):
            if isinstance(block, ToolCall) and block.id == tool_call_id and block.name == "cancel_pending_proposal":
                return parent, block
        parent_id = parent.parent_id
    return None

async def read_cancel_evidence(queries: SessionQueries, session_ids: Sequence[str]) -> list[CancelEvidence]:
    # 取消身份由（会话, 来源助手节点, 调用 ID）复合键保留每份独立结果。
    evidence: dict[tuple[str, str, str], CancelEvidence] = {}
    for session_id in session_ids:
        entries, runs = await queries.list_entries(session_id), {r.id: r for r in await queries.list_runs(session_id)}
        message_entries = {e.id: e for e in entries if isinstance(e, SessionMessageEntry)}
        for entry in entries:
            if not isinstance(entry, SessionMessageEntry) or entry.run_id is None:
                continue
            message = entry.messages[0]
            if not isinstance(message, ToolResultMessage) or message.tool_name != "cancel_pending_proposal" or message.is_error:
                continue
            try:
                c = PendingProposalCancellation.model_validate(json.loads(text_projection(message.content)))
            except (ValueError, TypeError):
                continue
            if (match := _cancel_source_call(entry, message_entries, message.tool_call_id)) is None:
                continue
            source, call = match
            if source.run_id != entry.run_id or call.arguments.get("business_kind") != c.business_kind or call.arguments.get("proposal_id") != c.proposal_id or (run := runs.get(entry.run_id)) is None:
                continue
            evidence[(session_id, source.id, message.tool_call_id)] = CancelEvidence(tool_call_id=message.tool_call_id, business_kind=c.business_kind, proposal_id=c.proposal_id, result=c.model_dump(mode="json"), session_id=session_id, run_id=entry.run_id, request_entry_id=run.request_entry_id, source_entry_id=source.id, result_entry_id=entry.id)
    return list(evidence.values())

def _is_user_projectable(node: MessageNode) -> bool:
    return node.role == "user"

class _NodeSequence:
    def __init__(self, nodes: Sequence[MessageNode]) -> None:
        self._user = [n for n in nodes if _is_user_projectable(n)]
        self._assistant = [n for n in nodes if n.kind == "message" and n.role == "assistant" and n.content.strip()]
        self._tool_only_assistants = [n for n in nodes if n.kind == "message" and n.role == "assistant" and not n.content.strip()]
    def _take(self, bucket: list[MessageNode], text: str) -> MessageNode | None:
        for i, node in enumerate(bucket):
            if node.content == text:
                return bucket.pop(i)
        return None
    def take_user(self, text: str) -> MessageNode | None:
        return self._take(self._user, text)
    def take_assistant(self, text: str) -> MessageNode | None:
        return self._take(self._assistant, text)
    def take_tool_only_assistant(self) -> MessageNode | None:
        return self._tool_only_assistants.pop(0) if self._tool_only_assistants else None

def current_input_entry_ids(nodes: Sequence[MessageNode], run_id: str, request_entry_id: str | None) -> set[str]:
    ids = {n.entry_id for n in nodes if n.run_id == run_id and n.role == "user"}
    if request_entry_id is not None:
        ids.add(request_entry_id)
    return ids

def context_items_from_request(request: dict, *, api: str, session_id: NonEmptyText, current_entry_ids: set[str], nodes: Sequence[MessageNode], tool_nodes: Sequence[ToolNode]) -> ContextMapping:
    projection, pool = request_context_projection(request), _NodeSequence([n for n in nodes if n.session_id == session_id])
    tools_by_id: dict[str, list[ToolNode]] = {}
    tool_identity_map: dict[str, str] = {}
    for node in tool_nodes:
        if node.session_id != session_id:
            continue
        visible = normalize_tool_id(node.tool_call_id, api)
        tools_by_id.setdefault(visible, []).append(node)
        if node.tool_call_id != visible:
            tools_by_id.setdefault(node.tool_call_id, []).append(node)
        tool_identity_map[node.tool_call_id] = visible
    items: list[ContextItem] = []
    gaps: list[ContextGap] = []
    for event in projection.events:
        if isinstance(event, ContextGap):
            gaps.append(event)
        elif event.kind == "system":
            items.append(ContextItem(source="system_prompt", content=event.content, fact_origin="system", message_role="system"))
        elif event.kind == "tool":
            if (item := _tool_item_for(event.tool_call_id or "", event.content, event.tool_name, tools_by_id, gaps)) is not None:
                items.append(item)
        elif event.kind == "user":
            _append_user_item(items, gaps, event.content, current_entry_ids, pool)
        elif event.kind == "assistant":
            _append_assistant_item(items, gaps, event.content, pool)
        elif event.kind == "assistant_tool_only":
            node = pool.take_tool_only_assistant()
            gaps.append(ContextGap(reason="助手工具调用消息没有可表达的文本内容", role="assistant", message_entry_id=None if node is None else node.entry_id, content_sha256=sha256_text(event.content)))
    return ContextMapping(items=items, gaps=gaps, tool_identity_map=tool_identity_map)

def _append_assistant_item(items: list[ContextItem], gaps: list[ContextGap], text: str, pool: _NodeSequence) -> None:
    if (node := pool.take_assistant(text)) is None:
        gaps.append(ContextGap(reason="助手正文未匹配到真实消息节点身份", role="assistant", content_sha256=sha256_text(text), ambiguous=True))
    else:
        items.append(ContextItem(source="assistant_message", content=text, fact_origin="assistant", message_entry_id=node.entry_id, message_role="assistant"))

def _append_user_item(items: list[ContextItem], gaps: list[ContextGap], text: str, current_entry_ids: set[str], pool: _NodeSequence) -> None:
    if (node := pool.take_user(text)) is None:
        gaps.append(ContextGap(reason="用户正文未匹配到真实消息节点身份", role="user", content_sha256=sha256_text(text), ambiguous=True))
        return
    if node.kind == "business_context":
        items.append(ContextItem(source="business_projection", content=text, fact_origin="system", message_entry_id=node.entry_id, message_role="user"))
        return
    if node.kind == "compaction":
        gaps.append(ContextGap(reason="压缩摘要以用户角色进入投影，按系统事实计分", role="compaction", message_entry_id=node.entry_id, content_sha256=sha256_text(text)))
        items.append(ContextItem(source="prior_message", content=text, fact_origin="system", message_entry_id=node.entry_id, message_role="user"))
        return
    if BUSINESS_CONTEXT_TAG in text:
        gaps.append(ContextGap(reason="用户正文包含 business_context 标签但未对应真实业务投影节点", role="user", message_entry_id=node.entry_id, content_sha256=sha256_text(text)))
    source: ContextSource = "attachment" if node.has_attachments else ("user_message" if node.entry_id in current_entry_ids else "prior_message")
    items.append(ContextItem(source=source, content=text, fact_origin="user", message_entry_id=node.entry_id, message_role="user"))

def _tool_item_for(tool_call_id: str, text: str, request_tool_name: str | None, tools_by_id: dict[str, list[ToolNode]], gaps: list[ContextGap]) -> ContextItem | None:
    if not tool_call_id:
        return None
    nodes = tools_by_id.get(tool_call_id, [])
    _chk(not nodes, f"工具结果缺少持久化原文: {tool_call_id}", ContextMappingError)
    distinct = sorted({n.entry_id for n in nodes})
    if len(distinct) > 1:
        gaps.append(ContextGap(reason="同一工具调用 ID 存在多份持久化结果，无法绑定唯一身份: " + ",".join(distinct), role="tool", tool_call_id=tool_call_id, content_sha256=sha256_text(text), ambiguous=True))
        return None
    node, tool_name = nodes[0], request_tool_name or nodes[0].tool_name
    _chk(not text.strip(), f"工具结果可见正文为空: {tool_call_id}", ContextMappingError)
    if text == node.content:
        return ContextItem(source="tool_result", content=text, fact_origin="tool", tool_call_id=tool_call_id, tool_name=tool_name)
    if node.content.startswith(text):
        return ContextItem(source="tool_result", content=text, fact_origin="tool", tool_call_id=tool_call_id, tool_name=tool_name, truncated=True, omitted_chars=len(node.content) - len(text), original_chars=len(node.content))
    raise ContextMappingError(f"模型可见工具正文与持久化原文冲突: {tool_call_id}")

def search_evidence_from_tool(text: str, tool_call_id: str) -> SearchResponseEvidence:
    payload = json.loads(text)
    _chk(set(payload) != {"items", "has_more"}, "搜索工具响应必须仅包含 items 与 has_more")
    items = [VisibleExercise(exercise_id=i["id"], name=i["name"], equipment=i["equipment"], target=i["target"], matches=list(i.get("matches") or [])) for i in payload["items"]]
    return SearchResponseEvidence(query_id=f"tool-call:{tool_call_id}", response_json=payload, model_visible=ModelVisibleSearch(items=items, has_more=payload["has_more"]))
def parse_timestamp(value: str) -> int:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _chk(parsed.tzinfo is None, "initial_state.now 必须携带时区")
    return int(parsed.timestamp() * 1000)
def event_target_for(event: dict) -> EventTarget | None:
    return None if (t := event.get("target")) is None else EventTarget(business_kind=t["business_kind"], proposal_ref=t["proposal_ref"], display_ref=t["display_ref"], confirmation_ref=t["confirmation_ref"])
def model_identity_summary(model) -> dict:
    return {
        "api": model.api,
        "provider": model.provider,
        "model": model.model,
        "base_url": sanitize_endpoint(model.base_url),
        "thinking": model.thinking,
        "max_tokens": model.max_tokens,
        "context_window": model.context_window,
    }
def sanitize_error_text(value: str) -> str:
    return re.sub(r"https?://[^\s\"'<>]+", lambda m: sanitize_endpoint(m.group(0)), value)
def message_visible_text(message: Message) -> str:
    return "".join(b.text for b in message.content if isinstance(b, TextContent)) if isinstance(message, AssistantMessage) else text_projection(message.content)
def structured_answer(message: AssistantMessage) -> dict:
    return {"stop_reason": message.stop_reason, "content": [b.model_dump(mode="json") for b in message.content], "usage": None if message.usage is None else message.usage.model_dump(mode="json")}
