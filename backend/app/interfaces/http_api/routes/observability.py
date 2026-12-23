import json
from collections.abc import Sequence
from typing import Annotated

from fastapi import APIRouter, Path, Request
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError

from app.agent.cache_observation import read_session_observations
from app.agent.compaction import EffectiveContext, estimate_context_breakdown
from app.agent.telemetry import (
    AgentRunAttributes,
    CompactionAttributes,
    ModelAttributes,
    ToolAttributes,
    TurnAttributes,
)
from app.agent.usage import summarize_usage
from app.ai.context import (
    get_current_system_message,
    get_current_system_prompt,
    get_current_tools,
)
from app.ai.messages import (
    AssistantMessage,
    ImageContent,
    Message,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
    text_projection,
)
from app.ai.model_capabilities import DEFAULT_CONTEXT_WINDOW, resolve_model_spec
from app.application.session.credentials import (
    CREDENTIAL_SAFE_MESSAGE,
    CredentialFilter,
)
from app.application.session.execution import compaction_settings
from app.domain.session.errors import SessionError
from app.domain.session.models import (
    CompactionEntry,
    CustomMessageEntry,
    SessionEntry,
    SessionMessageEntry,
)
from app.interfaces.http_api.contracts import (
    AssistantEntryDetailResponse,
    CacheObservationItemResponse,
    CacheObservationListResponse,
    CompactionEntryDetailResponse,
    CompactionSpanDetailResponse,
    CompactionSummaryMetaResponse,
    ContextStreamContentBlock,
    ContextStreamItemResponse,
    ContextStreamResponse,
    ContextStreamToolResponse,
    CustomMessageEntryDetailResponse,
    EntryDetailResponse,
    ModelSpanDetailResponse,
    PathUUID,
    PublicTextContent,
    PublicToolCallContent,
    RunCompactionItemResponse,
    RunTraceResponse,
    SessionContextResponse,
    SpanDetailResponse,
    SpanModelOutputResponse,
    SystemEntryDetailResponse,
    SystemPromptSnapshotResponse,
    ToolResultEntryDetailResponse,
    ToolSpanDetailResponse,
    TraceRunSummaryResponse,
    TraceSpanResponse,
    UsageSummaryResponse,
    UsageTokensResponse,
)
from app.interfaces.http_api.errors import (
    NO_STORE,
    check_workout_query,
    reject,
    reject_session_error,
)
from app.interfaces.http_api.projections import public_content
from app.model_config import ModelNotConfigured, load_model_config

router = APIRouter()

_NO_CREDENTIALS = CredentialFilter(())
_AGENT_SPAN_NAMES = ("agent_run", "turn", "model", "tool", "compaction")
_SPAN_SQL = (
    "SELECT trace_id, span_id, parent_span_id, session_id, run_id, operation_id, "
    "name, started_at, finished_at, duration_ms, status, error_code, attributes "
    "FROM spans WHERE session_id = ? AND run_id = ? "
    "AND name IN ('agent_run','turn','model','tool','compaction') "
    "ORDER BY started_at, span_id"
)
_COMPACTION_SPAN_SQL = (
    "SELECT attributes FROM spans WHERE session_id = ? AND name = 'compaction' "
    "ORDER BY started_at DESC, span_id DESC"
)
_SINGLE_SPAN_SQL = (
    "SELECT trace_id, span_id, parent_span_id, session_id, run_id, operation_id, "
    "name, started_at, finished_at, duration_ms, status, error_code, attributes "
    "FROM spans WHERE session_id = ? AND run_id = ? AND span_id = ? "
    "ORDER BY started_at DESC LIMIT 1"
)
_SPAN_ORDER_SQL = (
    "SELECT span_id, attributes FROM spans WHERE session_id = ? AND run_id = ? AND name = ? "
    "ORDER BY started_at, span_id"
)
_DETAIL_SPAN_NAMES = ("model", "tool", "compaction")
_ATTR_MODELS = {
    "agent_run": AgentRunAttributes,
    "turn": TurnAttributes,
    "model": ModelAttributes,
    "tool": ToolAttributes,
    "compaction": CompactionAttributes,
}
_SPAN_ADAPTER = TypeAdapter(TraceSpanResponse)


def _checked_json(payload: dict, secrets: Sequence[str], status_code: int = 200) -> JSONResponse:
    if CredentialFilter(secrets).contains(payload):
        reject(422, "credential_detected", CREDENTIAL_SAFE_MESSAGE)
    return JSONResponse(payload, status_code=status_code, headers=NO_STORE)


def _usage_tokens(usage: Usage) -> UsageTokensResponse:
    return UsageTokensResponse(
        input=usage.input,
        output=usage.output,
        cache_read=usage.cache_read,
        cache_write=usage.cache_write,
        cache_write_1h=usage.cache_write_1h if "cache_write_1h" in usage.model_fields_set else None,
        reasoning=usage.reasoning if "reasoning" in usage.model_fields_set else None,
        total_tokens=usage.total_tokens,
    )


def _summarize_entries_usage(entries: Sequence[SessionEntry]) -> UsageSummaryResponse:
    messages: list[Message] = []
    compaction_usage: list[Usage] = []
    call_count = 0
    for entry in entries:
        if isinstance(entry, CompactionEntry):
            compaction_usage.append(entry.usage)
        elif isinstance(entry, SessionMessageEntry):
            msg = entry.messages[0]
            if isinstance(msg, AssistantMessage):
                if msg.stop_reason == "pending" or msg.usage is None:
                    continue
                call_count += 1
            elif isinstance(msg, ToolResultMessage) and msg.usage is not None:
                call_count += 1
            messages.append(msg)
    summary = summarize_usage(messages, compaction_usage=compaction_usage)
    tokens = _usage_tokens(summary)
    return UsageSummaryResponse(
        **tokens.model_dump(),
        call_count=call_count,
        compaction_call_count=len(compaction_usage),
    )


def _resolve_runtime_model() -> tuple[int, str | None]:
    try:
        spec = resolve_model_spec(load_model_config())
        return spec.context_window, spec.id
    except (ModelNotConfigured, Exception):
        return DEFAULT_CONTEXT_WINDOW, None


def _compaction_lineage(comp: CompactionEntry, by_id: dict[str, SessionEntry]) -> tuple[list[str], str | None]:
    chain: list[SessionEntry] = []
    seen: set[str] = {comp.id}
    cursor = comp.parent_id
    previous_compaction_id: str | None = None
    while cursor is not None and cursor not in seen:
        seen.add(cursor)
        node = by_id.get(cursor)
        if node is None:
            break
        if isinstance(node, CompactionEntry):
            previous_compaction_id = node.id
            break
        chain.append(node)
        cursor = node.parent_id
    chain.reverse()
    summarized_ids: list[str] = []
    found_kept = False
    for node in chain:
        if node.id == comp.first_kept_entry_id:
            found_kept = True
            break
        if isinstance(node, SessionMessageEntry) and node.messages[0].role != "system":
            summarized_ids.append(node.id)
    if not found_kept:
        return [], previous_compaction_id
    return summarized_ids, previous_compaction_id


async def _read_run_spans(
    trace_store, session_id: str, run_id: str, guard: CredentialFilter,
) -> list[dict]:
    if trace_store is None:
        return []
    conn = getattr(trace_store, "_connection", None)
    if conn is None:
        return []
    cur = await conn.execute(_SPAN_SQL, (session_id, run_id))
    rows = await cur.fetchall()
    await cur.close()
    spans: list[dict] = []
    for row in rows:
        item = dict(row)
        name = item["name"]
        if name not in _AGENT_SPAN_NAMES:
            continue
        raw_attrs = json.loads(item["attributes"])
        attr_model = _ATTR_MODELS[name]
        allowed_attrs = {k: v for k, v in raw_attrs.items() if k in attr_model.model_fields}
        try:
            validated = _SPAN_ADAPTER.validate_python({**item, "attributes": allowed_attrs})
        except ValidationError:
            continue
        dumped = validated.model_dump()
        if guard.contains(dumped):
            continue
        spans.append(dumped)
    return spans


async def _read_compaction_span_map(trace_store, session_id: str) -> dict[str, dict]:
    if trace_store is None:
        return {}
    conn = getattr(trace_store, "_connection", None)
    if conn is None:
        return {}
    cur = await conn.execute(_COMPACTION_SPAN_SQL, (session_id,))
    rows = await cur.fetchall()
    await cur.close()
    out: dict[str, dict] = {}
    for row in rows:
        attrs = json.loads(row["attributes"])
        comp_id = attrs.get("compaction_id")
        if isinstance(comp_id, str) and comp_id not in out:
            out[comp_id] = attrs
    return out


def _system_text(content) -> str:
    return text_projection(content)


def _safe_content_text(content) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, TextContent):
            parts.append(block.text)
        elif isinstance(block, ImageContent):
            parts.append(f"[image: {block.mime_type}]")
    return "".join(parts)


def _assistant_non_thinking_blocks(message: AssistantMessage) -> tuple[list[ContextStreamContentBlock], str]:
    blocks: list[ContextStreamContentBlock] = []
    text_parts: list[str] = []
    for i, b in enumerate(message.content):
        if isinstance(b, TextContent):
            blocks.append(PublicTextContent(content_index=i, type="text", text=b.text))
            if b.text:
                text_parts.append(b.text)
        elif isinstance(b, ToolCall):
            blocks.append(PublicToolCallContent(content_index=i, type="tool_call", tool_call_id=b.id, name=b.name, arguments=b.arguments))
            text_parts.append(f"[tool_call {b.id}] {b.name}({json.dumps(b.arguments, ensure_ascii=False)})")
    return blocks, "\n\n".join(text_parts)


def _build_context_stream_items(
    path: Sequence[SessionEntry],
    effective_context: EffectiveContext,
) -> list[ContextStreamItemResponse]:
    by_id = {e.id: e for e in path}
    items: list[ContextStreamItemResponse] = []
    system_msg = get_current_system_message(effective_context.messages)
    if system_msg is not None:
        sys_entry_id: str | None = None
        sys_created_at: int | None = None
        for msg, eid in reversed(list(zip(effective_context.messages, effective_context.source_entry_ids, strict=True))):
            if isinstance(msg, SystemMessage):
                entry = by_id.get(eid)
                sys_entry_id = eid
                sys_created_at = entry.created_at if entry is not None else None
                break
        items.append(ContextStreamItemResponse(
            index=len(items) + 1,
            kind="system",
            role="system",
            title="system_prompt",
            entry_id=sys_entry_id,
            created_at=sys_created_at,
            content=get_current_system_prompt(effective_context.messages),
        ))
        tool_items = [
            ContextStreamToolResponse(name=t.name, description=t.description, parameters=t.parameters)
            for t in get_current_tools(effective_context.messages)
        ]
        items.append(ContextStreamItemResponse(
            index=len(items) + 1,
            kind="tools",
            role="system",
            title="tools",
            entry_id=None,
            created_at=None,
            content=json.dumps([t.model_dump() for t in tool_items], ensure_ascii=False),
            tools=tool_items,
        ))
    for msg, eid in zip(effective_context.messages, effective_context.source_entry_ids, strict=True):
        if isinstance(msg, SystemMessage):
            continue
        entry = by_id.get(eid)
        created_at = entry.created_at if entry is not None else None
        if isinstance(entry, CompactionEntry):
            items.append(ContextStreamItemResponse(
                index=len(items) + 1,
                kind="compaction",
                role="user",
                title="compaction",
                entry_id=entry.id,
                created_at=created_at,
                content=_safe_content_text(msg.content),
                tokens_before=entry.tokens_before,
                first_kept_entry_id=entry.first_kept_entry_id,
            ))
        elif isinstance(entry, CustomMessageEntry):
            items.append(ContextStreamItemResponse(
                index=len(items) + 1,
                kind="custom_message",
                role="user",
                title=entry.message.custom_type,
                entry_id=entry.id,
                created_at=created_at,
                content=_safe_content_text(msg.content),
                custom_type=entry.message.custom_type,
            ))
        elif isinstance(msg, UserMessage):
            items.append(ContextStreamItemResponse(
                index=len(items) + 1,
                kind="user",
                role="user",
                title="user",
                entry_id=eid,
                created_at=created_at,
                content=_safe_content_text(msg.content),
            ))
        elif isinstance(msg, AssistantMessage):
            blocks, formatted = _assistant_non_thinking_blocks(msg)
            items.append(ContextStreamItemResponse(
                index=len(items) + 1,
                kind="assistant",
                role="assistant",
                title="assistant",
                entry_id=eid,
                created_at=created_at,
                content=formatted,
                blocks=blocks,
            ))
        elif isinstance(msg, ToolResultMessage):
            items.append(ContextStreamItemResponse(
                index=len(items) + 1,
                kind="toolResult",
                role="toolResult",
                title=msg.tool_name,
                entry_id=eid,
                created_at=created_at,
                content=_safe_content_text(msg.content),
                tool_call_id=msg.tool_call_id,
                tool_name=msg.tool_name,
                is_error=msg.is_error,
            ))
    return items


async def _read_single_span(trace_store, session_id: str, run_id: str, span_id: int) -> dict | None:
    if trace_store is None:
        return None
    conn = getattr(trace_store, "_connection", None)
    if conn is None:
        return None
    cur = await conn.execute(_SINGLE_SPAN_SQL, (session_id, run_id, span_id))
    row = await cur.fetchone()
    await cur.close()
    if row is None:
        return None
    return dict(row)


async def _read_span_ids_by_name(trace_store, session_id: str, run_id: str, name: str) -> list[tuple[int, dict]]:
    conn = getattr(trace_store, "_connection", None)
    if conn is None:
        return []
    cur = await conn.execute(_SPAN_ORDER_SQL, (session_id, run_id, name))
    rows = await cur.fetchall()
    await cur.close()
    return [(int(r["span_id"]), json.loads(r["attributes"])) for r in rows]


def _match_model_entry(
    all_entries: Sequence[SessionEntry],
    run_id: str,
    span_id: int,
    attrs: dict,
    run_model_spans: Sequence[tuple[int, dict]],
) -> tuple[SessionMessageEntry | None, str]:
    msg_id = attrs.get("message_id")
    resp_id = attrs.get("response_id")
    call_kind = attrs.get("call_kind")
    if isinstance(msg_id, str):
        for entry in all_entries:
            if isinstance(entry, SessionMessageEntry) and isinstance(entry.messages[0], AssistantMessage) and entry.id == msg_id:
                return entry, "entry_id"
        for entry in all_entries:
            if isinstance(entry, SessionMessageEntry) and isinstance(entry.messages[0], AssistantMessage):
                if getattr(entry.messages[0], "id", None) == msg_id:
                    return entry, "message_id"
    if isinstance(resp_id, str):
        for entry in all_entries:
            if (
                entry.run_id == run_id
                and isinstance(entry, SessionMessageEntry)
                and isinstance(entry.messages[0], AssistantMessage)
                and entry.messages[0].response_id == resp_id
            ):
                return entry, "response_id"
    if call_kind in (None, "normal"):
        normal_span_ids = [sid for sid, sattrs in run_model_spans if sattrs.get("call_kind") in (None, "normal")]
        if span_id in normal_span_ids:
            idx = normal_span_ids.index(span_id)
            run_assistants = sorted(
                (
                    e for e in all_entries
                    if e.run_id == run_id and isinstance(e, SessionMessageEntry) and isinstance(e.messages[0], AssistantMessage)
                ),
                key=lambda e: (e.created_at, e.id),
            )
            if idx < len(run_assistants):
                return run_assistants[idx], "run_order"
    return None, "none"


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _float_or_none(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _compaction_span_meta(attrs: dict | None) -> tuple[int | None, str | None, int | None]:
    if not attrs:
        return None, None, None
    tokens_after = attrs.get("tokens_after")
    reason = attrs.get("reason")
    summarized_count = attrs.get("summarized_entry_count")
    return (
        tokens_after if isinstance(tokens_after, int) and not isinstance(tokens_after, bool) else None,
        reason if reason in ("threshold", "overflow") else None,
        summarized_count if isinstance(summarized_count, int) and not isinstance(summarized_count, bool) else None,
    )


@router.get("/api/sessions/{session_id}/context", response_model=SessionContextResponse)
async def get_session_context(session_id: PathUUID, request: Request):
    check_workout_query(request, set())
    st = request.app.state
    creds = st.active_secrets(session_id)
    trace_store = getattr(st, "trace_store", None)
    try:
        async with st.database.transaction_scope():
            session = await st.session_queries.get_session(session_id)
            projection = await st.session_queries.get_projection(session_id, session.active_leaf_id)
            all_entries = await st.session_queries.list_entries(session_id)
            all_runs = await st.session_queries.list_runs(session_id)
    except SessionError as exc:
        reject_session_error(exc)

    context_window, model_id = _resolve_runtime_model()
    settings = compaction_settings()
    breakdown = estimate_context_breakdown(
        projection.context.messages,
        context_window=context_window,
        reserve_tokens=settings.reserve_tokens,
        keep_recent_tokens=settings.keep_recent_tokens,
        model=model_id,
    )
    usage = _summarize_entries_usage(projection.path)

    sys_snapshot: SystemPromptSnapshotResponse | None = None
    for entry in reversed(projection.path):
        if isinstance(entry, SessionMessageEntry) and isinstance(entry.messages[0], SystemMessage):
            msg = entry.messages[0]
            sys_snapshot = SystemPromptSnapshotResponse(
                entry_id=entry.id,
                content=_system_text(msg.content),
                sections=dict(msg.sections) if msg.sections is not None else None,
                created_at=entry.created_at,
            )
            break

    by_id = {e.id: e for e in all_entries}
    latest_comp_meta: CompactionSummaryMetaResponse | None = None
    latest_comp = next((e for e in reversed(projection.path) if isinstance(e, CompactionEntry)), None)
    if latest_comp is not None:
        span_map = await _read_compaction_span_map(trace_store, session_id)
        tokens_after, reason, span_count = _compaction_span_meta(span_map.get(latest_comp.id))
        summarized_ids, _ = _compaction_lineage(latest_comp, by_id)
        latest_comp_meta = CompactionSummaryMetaResponse(
            entry_id=latest_comp.id,
            run_id=latest_comp.run_id,
            created_at=latest_comp.created_at,
            first_kept_entry_id=latest_comp.first_kept_entry_id,
            tokens_before=latest_comp.tokens_before,
            tokens_after=tokens_after,
            reason=reason,
            summarized_entry_count=span_count if span_count is not None else len(summarized_ids),
        )

    resp = SessionContextResponse(
        session_id=session_id,
        system_prompt=sys_snapshot,
        breakdown=breakdown,
        usage=usage,
        run_count=len(all_runs),
        entry_count=len(all_entries),
        trace_available=trace_store is not None,
        latest_compaction=latest_comp_meta,
    )
    return _checked_json(resp.model_dump(), creds)


@router.get("/api/sessions/{session_id}/cache-observations", response_model=CacheObservationListResponse)
async def get_cache_observations(session_id: PathUUID, request: Request, run_id: PathUUID | None = None):
    check_workout_query(request, {"run_id"})
    st = request.app.state
    creds = st.active_secrets(session_id)
    guard = CredentialFilter(creds)
    try:
        await st.session_queries.get_session(session_id)
        if run_id is not None:
            await st.session_queries.get_run(session_id, run_id)
    except SessionError as exc:
        reject_session_error(exc)

    records = read_session_observations(session_id, run_id=run_id, contains=guard.contains)
    items = [
        CacheObservationItemResponse(
            observation_id=r.observation_id,
            recorded_at=r.recorded_at,
            api=r.api,
            provider=r.provider,
            model=r.model,
            endpoint=r.endpoint,
            session_id=r.session_id,
            run_id=r.run_id,
            message_id=r.message_id,
            compaction_id=r.compaction_id,
            call_kind=r.call_kind,
            call_index=r.call_index,
            category=r.category,
            system_hash=r.system_hash,
            tools_hash=r.tools_hash,
            message_count=len(r.message_fingerprints),
            first_difference_index=r.first_difference_index,
            known_events=list(r.known_events),
            status=r.status,
            input_tokens=r.input_tokens,
            cache_read_tokens=r.cache_read_tokens,
            cache_write_tokens=r.cache_write_tokens,
            output_tokens=r.output_tokens,
            failure=r.failure,
            attempt_index=r.attempt_index,
            backoff_delay_ms=r.backoff_delay_ms,
        )
        for r in records
    ]
    resp = CacheObservationListResponse(session_id=session_id, run_id=run_id, observations=items)
    return _checked_json(resp.model_dump(), creds)


@router.get("/api/sessions/{session_id}/runs/{run_id}/trace", response_model=RunTraceResponse)
async def get_run_trace(session_id: PathUUID, run_id: PathUUID, request: Request):
    check_workout_query(request, set())
    st = request.app.state
    creds = st.active_secrets(session_id)
    guard = CredentialFilter(creds)
    trace_store = getattr(st, "trace_store", None)
    try:
        await st.session_queries.get_session(session_id)
        run = await st.session_queries.get_run(session_id, run_id)
        all_entries = await st.session_queries.list_entries(session_id)
    except SessionError as exc:
        reject_session_error(exc)

    run_entries = [e for e in all_entries if e.run_id == run_id]
    usage = _summarize_entries_usage(run_entries)
    spans = await _read_run_spans(trace_store, session_id, run_id, guard)

    compaction_attrs_by_id: dict[str, dict] = {}
    for sp in spans:
        if sp["name"] == "compaction":
            comp_id = sp["attributes"].get("compaction_id")
            if isinstance(comp_id, str):
                compaction_attrs_by_id[comp_id] = sp["attributes"]

    by_id = {e.id: e for e in all_entries}
    compactions: list[RunCompactionItemResponse] = []
    for entry in run_entries:
        if isinstance(entry, CompactionEntry):
            tokens_after, reason, span_count = _compaction_span_meta(compaction_attrs_by_id.get(entry.id))
            summarized_ids, _ = _compaction_lineage(entry, by_id)
            compactions.append(RunCompactionItemResponse(
                entry_id=entry.id,
                tokens_before=entry.tokens_before,
                tokens_after=tokens_after,
                reason=reason,
                first_kept_entry_id=entry.first_kept_entry_id,
                summarized_entry_count=span_count if span_count is not None else len(summarized_ids),
                summary=entry.summary,
            ))

    resp = RunTraceResponse(
        run=TraceRunSummaryResponse(
            run_id=run.id,
            session_id=run.session_id,
            status=run.status,
            stop_reason=run.stop_reason,
            stop_diagnostic=run.stop_diagnostic,
            error_code=run.error_code,
            error_message=run.error_message,
            started_at=run.started_at,
            finished_at=run.finished_at,
        ),
        trace_available=bool(spans),
        spans=spans,
        usage=usage,
        compactions=compactions,
    )
    return _checked_json(resp.model_dump(), creds)


@router.get("/api/sessions/{session_id}/entries/{entry_id}/detail", response_model=EntryDetailResponse)
async def get_entry_detail(session_id: PathUUID, entry_id: PathUUID, request: Request):
    check_workout_query(request, set())
    st = request.app.state
    creds = st.active_secrets(session_id)
    trace_store = getattr(st, "trace_store", None)
    try:
        await st.session_queries.get_session(session_id)
        entry = await st.session_queries.get_entry(session_id, entry_id)
        all_entries = await st.session_queries.list_entries(session_id) if isinstance(entry, CompactionEntry) else []
    except SessionError as exc:
        reject_session_error(exc)

    base = {
        "entry_id": entry.id,
        "parent_id": entry.parent_id,
        "run_id": entry.run_id,
        "created_at": entry.created_at,
    }
    detail: EntryDetailResponse
    if isinstance(entry, CompactionEntry):
        span_map = await _read_compaction_span_map(trace_store, session_id)
        tokens_after, reason, span_count = _compaction_span_meta(span_map.get(entry.id))
        summarized_ids, prev_comp_id = _compaction_lineage(entry, {e.id: e for e in all_entries})
        detail = CompactionEntryDetailResponse(
            **base,
            detail_type="compaction",
            summary=entry.summary,
            first_kept_entry_id=entry.first_kept_entry_id,
            tokens_before=entry.tokens_before,
            tokens_after=tokens_after,
            reason=reason,
            summarized_entry_count=span_count if span_count is not None else len(summarized_ids),
            summarized_entry_ids=summarized_ids,
            previous_compaction_id=prev_comp_id,
            usage=_usage_tokens(entry.usage),
            system_prompt=_system_text(entry.system_message.content) if entry.system_message is not None else None,
        )
    elif isinstance(entry, CustomMessageEntry):
        detail = CustomMessageEntryDetailResponse(
            **base,
            detail_type="custom_message",
            custom_type=entry.message.custom_type,
            display=entry.message.display,
        )
    elif isinstance(entry, SessionMessageEntry):
        msg = entry.messages[0]
        if isinstance(msg, AssistantMessage):
            if msg.stop_reason == "pending":
                reject(409, "invalid_target_entry", "目标节点不支持该操作。")
            detail = AssistantEntryDetailResponse(
                **base,
                detail_type="assistant",
                role="assistant",
                stop_reason=msg.stop_reason,
                raw_stop_reason=msg.raw_stop_reason,
                response_id=msg.response_id,
                response_model=msg.response_model,
                provider=msg.provider,
                model=msg.model,
                api=msg.api,
                context_overflow=msg.context_overflow,
                error_message=msg.error_message,
                usage=_usage_tokens(msg.usage) if msg.usage is not None else None,
                content=public_content(msg, _NO_CREDENTIALS, False),
            )
        elif isinstance(msg, ToolResultMessage):
            detail = ToolResultEntryDetailResponse(
                **base,
                detail_type="toolResult",
                role="toolResult",
                tool_call_id=msg.tool_call_id,
                tool_name=msg.tool_name,
                is_error=msg.is_error,
                content=text_projection(msg.content),
            )
        elif isinstance(msg, SystemMessage):
            detail = SystemEntryDetailResponse(
                **base,
                detail_type="system",
                role="system",
                content=_system_text(msg.content),
                sections=dict(msg.sections) if msg.sections is not None else None,
            )
        else:
            reject(409, "invalid_target_entry", "目标节点不支持该操作。")
    else:
        reject(409, "invalid_target_entry", "目标节点不支持该操作。")

    return _checked_json(detail.model_dump(), creds)


@router.get("/api/sessions/{session_id}/context-stream", response_model=ContextStreamResponse)
async def get_context_stream(session_id: PathUUID, request: Request):
    check_workout_query(request, set())
    st = request.app.state
    creds = st.active_secrets(session_id)
    try:
        async with st.database.transaction_scope():
            session = await st.session_queries.get_session(session_id)
            projection = await st.session_queries.get_projection(session_id, session.active_leaf_id)
    except SessionError as exc:
        reject_session_error(exc)

    items = _build_context_stream_items(projection.path, projection.context)
    resp = ContextStreamResponse(
        session_id=session_id,
        active_leaf_id=session.active_leaf_id,
        item_count=len(items),
        items=items,
    )
    return _checked_json(resp.model_dump(), creds)


@router.get(
    "/api/sessions/{session_id}/runs/{run_id}/spans/{span_id}/detail",
    response_model=SpanDetailResponse,
)
async def get_span_detail(
    session_id: PathUUID,
    run_id: PathUUID,
    span_id: Annotated[int, Path(ge=1)],
    request: Request,
):
    check_workout_query(request, set())
    st = request.app.state
    creds = st.active_secrets(session_id)
    trace_store = getattr(st, "trace_store", None)
    try:
        await st.session_queries.get_session(session_id)
        await st.session_queries.get_run(session_id, run_id)
    except SessionError as exc:
        reject_session_error(exc)

    raw_span = await _read_single_span(trace_store, session_id, run_id, span_id)
    if raw_span is None:
        reject(404, "span_not_found", "目标 Span 不存在。")

    span_name = raw_span["name"]
    if span_name not in _DETAIL_SPAN_NAMES:
        reject(409, "invalid_target_span", "目标 Span 不支持输入输出详情。")

    raw_attrs = json.loads(raw_span["attributes"])
    attr_model = _ATTR_MODELS[span_name]
    attrs = attr_model.model_validate({k: v for k, v in raw_attrs.items() if k in attr_model.model_fields}).model_dump()

    base = {
        "session_id": session_id,
        "run_id": run_id,
        "trace_id": raw_span["trace_id"],
        "span_id": int(raw_span["span_id"]),
        "parent_span_id": raw_span["parent_span_id"],
        "started_at": int(raw_span["started_at"]),
        "finished_at": int(raw_span["finished_at"]),
        "duration_ms": float(raw_span["duration_ms"]),
        "status": raw_span["status"],
    }

    detail: SpanDetailResponse
    if span_name == "model":
        run_model_spans = await _read_span_ids_by_name(trace_store, session_id, run_id, "model")
        try:
            async with st.database.transaction_scope():
                all_entries = await st.session_queries.list_entries(session_id)
                target, matched_by = _match_model_entry(all_entries, run_id, span_id, attrs, run_model_spans)
                input_messages: list[ContextStreamItemResponse] = []
                output_message: SpanModelOutputResponse | None = None
                if target is not None:
                    if target.parent_id is not None:
                        prior = await st.session_queries.get_projection(session_id, target.parent_id)
                        input_messages = _build_context_stream_items(prior.path, prior.context)
                    asst_msg = target.messages[0]
                    assert isinstance(asst_msg, AssistantMessage)
                    blocks, _ = _assistant_non_thinking_blocks(asst_msg)
                    out_text = "".join(b.text for b in asst_msg.content if isinstance(b, TextContent))
                    output_message = SpanModelOutputResponse(
                        entry_id=target.id,
                        text=out_text,
                        content=blocks,
                    )
        except SessionError as exc:
            reject_session_error(exc)

        detail = ModelSpanDetailResponse(
            **base,
            span_name="model",
            call_kind=attrs.get("call_kind"),
            message_id=target.id if target is not None else attrs.get("message_id"),
            compaction_id=attrs.get("compaction_id"),
            entry_id=target.id if target is not None else None,
            matched_by=matched_by,
            model=attrs.get("model"),
            response_model=attrs.get("response_model"),
            stop_reason=attrs.get("stop_reason"),
            raw_stop_reason=attrs.get("raw_stop_reason"),
            first_text_ms=_float_or_none(attrs.get("first_text_ms")),
            input_tokens=_int_or_none(attrs.get("input_tokens")),
            output_tokens=_int_or_none(attrs.get("output_tokens")),
            total_tokens=_int_or_none(attrs.get("total_tokens")),
            input_messages=input_messages,
            output_message=output_message,
        )
    elif span_name == "tool":
        try:
            all_entries = await st.session_queries.list_entries(session_id)
        except SessionError as exc:
            reject_session_error(exc)

        tool_call_id = attrs.get("tool_call_id")
        matched_call: ToolCall | None = None
        matched_result: ToolResultMessage | None = None
        assistant_entry_id: str | None = None
        tool_result_entry_id: str | None = None
        ordered_entries = sorted(
            all_entries,
            key=lambda e: (0 if e.run_id == run_id else 1, e.created_at, e.id),
        )
        if isinstance(tool_call_id, str):
            for entry in ordered_entries:
                if not isinstance(entry, SessionMessageEntry):
                    continue
                msg = entry.messages[0]
                if matched_call is None and isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        if isinstance(block, ToolCall) and block.id == tool_call_id:
                            matched_call = block
                            assistant_entry_id = entry.id
                            break
                elif matched_result is None and isinstance(msg, ToolResultMessage) and msg.tool_call_id == tool_call_id:
                    matched_result = msg
                    tool_result_entry_id = entry.id
                if matched_call is not None and matched_result is not None:
                    break

        is_error_attr = attrs.get("is_error")
        detail = ToolSpanDetailResponse(
            **base,
            span_name="tool",
            tool_name=attrs.get("tool_name") or (matched_call.name if matched_call is not None else None) or (matched_result.tool_name if matched_result is not None else None),
            tool_call_id=tool_call_id,
            execution_ms=_float_or_none(attrs.get("execution_ms")),
            postprocess_ms=_float_or_none(attrs.get("postprocess_ms")),
            is_error=is_error_attr if isinstance(is_error_attr, bool) else (matched_result.is_error if matched_result is not None else None),
            error_code=attrs.get("error_code") or raw_span["error_code"],
            arguments=matched_call.arguments if matched_call is not None else None,
            output=_safe_content_text(matched_result.content) if matched_result is not None else None,
            assistant_entry_id=assistant_entry_id,
            tool_result_entry_id=tool_result_entry_id,
        )
    else:
        try:
            all_entries = await st.session_queries.list_entries(session_id)
        except SessionError as exc:
            reject_session_error(exc)

        by_id = {e.id: e for e in all_entries}
        comp_id = attrs.get("compaction_id")
        comp_entry: CompactionEntry | None = None
        if isinstance(comp_id, str):
            candidate = by_id.get(comp_id)
            if isinstance(candidate, CompactionEntry):
                comp_entry = candidate
        if comp_entry is None:
            run_comps = sorted(
                (e for e in all_entries if e.run_id == run_id and isinstance(e, CompactionEntry)),
                key=lambda e: (e.created_at, e.id),
            )
            if len(run_comps) == 1:
                comp_entry = run_comps[0]
            elif run_comps:
                run_comp_spans = await _read_span_ids_by_name(trace_store, session_id, run_id, "compaction")
                span_ids = [sid for sid, _ in run_comp_spans]
                if span_id in span_ids:
                    idx = span_ids.index(span_id)
                    if idx < len(run_comps):
                        comp_entry = run_comps[idx]

        tokens_after, reason, span_count = _compaction_span_meta(attrs)
        summarized_count = span_count
        if summarized_count is None and comp_entry is not None:
            summarized_ids, _ = _compaction_lineage(comp_entry, by_id)
            summarized_count = len(summarized_ids)
        detail = CompactionSpanDetailResponse(
            **base,
            span_name="compaction",
            compaction_id=comp_entry.id if comp_entry is not None else comp_id,
            reason=reason,
            tokens_before=_int_or_none(attrs.get("tokens_before")) if attrs.get("tokens_before") is not None else (comp_entry.tokens_before if comp_entry is not None else None),
            tokens_after=tokens_after,
            summarized_entry_count=summarized_count,
            first_kept_entry_id=attrs.get("first_kept_entry_id") or (comp_entry.first_kept_entry_id if comp_entry is not None else None),
            summary=comp_entry.summary if comp_entry is not None else None,
        )

    return _checked_json(detail.model_dump(), creds)
