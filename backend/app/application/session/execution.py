import asyncio
import os
from collections.abc import Callable
from time import time_ns
from typing import Protocol
from uuid import uuid4

from app.agent.agent_loop import run_agent_loop
from app.agent.budget import RequestBudget
from app.agent.cache_observation import CacheObserver
from app.agent.compaction import (
    KEEP_RECENT_TOKENS,
    RESERVE_TOKENS,
    CompactionSettings,
    build_effective_context,
    estimate_context_tokens,
    generate_compaction_summary,
    prepare_compaction,
    project_user_message,
)
from app.agent.config import AgentLoopConfig, CompactionHooks, LoopCompactionResult
from app.agent.governance import TOOL_EXECUTION_SECONDS
from app.agent.message_context import business_context_to_llm
from app.agent.permissions import (
    create_before_tool_call,
    has_nonempty_user_text,
    is_pure_attachment_message,
)
from app.agent.telemetry import TraceSpan
from app.agent.tool import CredentialDetectedError
from app.agent.tools.business import bind_business_tools
from app.ai.context import get_current_system_message
from app.ai.messages import (
    AssistantMessage,
    Message,
    TextContent,
    ToolResultMessage,
    UserMessage,
)
from app.ai.model_capabilities import resolve_model_spec
from app.ai.types import check_cancelled
from app.application.business.profile import BUSINESS_TIMEZONE, business_date
from app.application.business.service import BusinessService
from app.application.session.business_context import (
    BusinessBindings,
    collect_message_nodes,
    collect_pending_proposals,
    next_business_context_event,
)
from app.application.session.credentials import CredentialFilter
from app.application.session.entries import SessionEntries
from app.application.session.queries import SessionQueries
from app.application.session.runtime import RunState
from app.domain.business.models import BusinessContext
from app.domain.session.models import (
    BusinessContextData,
    BusinessContextEntry,
    BusinessContextSnapshot,
    CompactionDetails,
    CompactionEntry,
    RequestContext,
    SessionEntry,
    SessionMessageEntry,
    build_business_context_entry,
    build_business_context_message,
    business_baseline_entry_id,
)

PLAN_PREPARE_TOOLS = {"prepare_plan", "prepare_plan_import", "prepare_plan_adjustment"}
class RunEvents(Protocol):
    async def emit(self, event) -> None: ...
    def tool_update(self, tool_call_id: str, tool_name: str, result) -> None: ...
    def custom_message(self, entry) -> None: ...
def compaction_settings() -> CompactionSettings:
    r, k = os.environ.get("FIT_AGENT_COMPACTION_RESERVE_TOKENS"), os.environ.get("FIT_AGENT_COMPACTION_KEEP_RECENT_TOKENS")
    return CompactionSettings(reserve_tokens=int(r) if r is not None else RESERVE_TOKENS, keep_recent_tokens=int(k) if k is not None else KEEP_RECENT_TOKENS)
def model_visible_entries(path: list[SessionEntry], visible: set[str]) -> list[SessionMessageEntry]:
    return [e for e in path if isinstance(e, SessionMessageEntry) and e.id in visible]
def execute(
    run, session_id: str, branch: list[Message], tools: dict, state: RunState,
    queries: SessionQueries, entries: SessionEntries, business: BusinessService,
    loop, model, secrets: tuple[str, ...], root: TraceSpan,
    *, create_events: Callable[[CredentialFilter, dict[str, str]], RunEvents],
    memory=None,
) -> str:
    guard = CredentialFilter(secrets)
    observer = state.observation_factory() if state.observation_factory is not None else CacheObserver(session_id=session_id, run_id=run.id, contains=guard.contains)
    if state.origin in {"edit", "regenerate"}:
        observer.note_event("edit" if state.origin == "edit" else "branch")
    position, request_entry, business_day, pure_attachment = {"id": run.request_entry_id}, {"id": run.request_entry_id}, {"value": ""}, {"value": False}
    parents, prepared, workout_prepared, plan_prepared = {}, {}, {}, {}
    events = create_events(guard, parents)
    def call(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result()
    def sync_request_entry(entry_id: str) -> None:
        # Derive business date and pure-attachment state from the unprojected entry.
        entry = call(queries.get_entry(session_id, entry_id))
        business_day["value"] = business_date(entry.created_at)
        pure_attachment["value"] = isinstance(entry, SessionMessageEntry) and bool(entry.messages) and is_pure_attachment_message(entry.messages[0], entry.attachments)
    async def read_bindings() -> BusinessBindings:
        return BusinessBindings(
            profile_confirmations=await business.profile.list_confirmation_bindings(session_id),
            workout_confirmations=await business.workouts.list_workout_confirmation_bindings(session_id),
            plan_confirmations=await business.plans.list_plan_confirmation_bindings(session_id),
            profile_displays=await business.profile.list_display_bindings(session_id),
            workout_displays=await business.workouts.list_workout_display_bindings(session_id),
            plan_displays=await business.plans.list_plan_display_bindings(session_id),
        )
    sync_request_entry(request_entry["id"])
    spec, settings, budget = resolve_model_spec(model), compaction_settings(), RequestBudget()
    root.set_attributes({
        "context_window": spec.context_window,
        **({"origin": state.origin} if isinstance(state.origin, str) and state.origin else {}),
    })
    def execution_registry(source_entry_id: str) -> dict:
        ctx = BusinessContext(timezone=BUSINESS_TIMEZONE, business_date=business_day["value"], session_id=session_id, run_id=run.id, request_entry_id=request_entry["id"], source_entry_id=source_entry_id)
        return {**tools, **bind_business_tools(business, ctx, call, prepared, workout_prepared, plan_prepared, memory=memory)}
    def with_memory_index(messages: list[Message]) -> list[Message]:
        if memory is None:
            return messages
        index_text = call(memory.get_index_prompt_text())
        if not index_text:
            return messages
        notice = f"长期记忆索引（只读背景，不构成保存授权）：\n<memory_index>\n{index_text}\n</memory_index>"
        return [*messages, UserMessage(role="user", content=[TextContent(type="text", text=notice)], timestamp=time_ns() // 1_000_000)]
    async def build_request_context(proposals: dict) -> RequestContext:
        has_profile = (await business.profile.get_profile()).version is not None
        has_active_plan = (await business.plans.get_current_plan()).id is not None
        return RequestContext(
            timezone=BUSINESS_TIMEZONE,
            business_date=business_day["value"],
            request_entry_id=request_entry["id"],
            is_pure_attachment=pure_attachment["value"],
            has_pending_proposal=bool(proposals),
            has_profile=has_profile,
            has_active_plan=has_active_plan,
        )
    async def read_request_state() -> tuple[list[Message], BusinessContextData | None]:
        proj = await queries.get_projection(session_id, position["id"])
        nodes = collect_message_nodes(model_visible_entries(proj.path, set(proj.context.source_entry_ids)), await read_bindings())
        proposals = collect_pending_proposals(await business.proposals.list_pending_references(session_id), {e.id for e in proj.path})
        req = await build_request_context(proposals)
        return proj.context.messages, await next_business_context_event(path=proj.path, request=req, nodes=nodes, proposals=proposals, removal_reason=business.proposals.removed_proposal_reason)
    async def append_business_context() -> BusinessContextEntry | None:
        _, details = await read_request_state()
        if details is None:
            return None
        node = build_business_context_entry(session_id=session_id, id=str(uuid4()), parent_id=position["id"], run_id=run.id, details=details, created_at=time_ns() // 1_000_000)
        outcome = await entries.append_business_context(node, credentials=secrets)
        if outcome.credential_detected:
            raise CredentialDetectedError()
        return outcome.entry
    async def transform_context(messages: list[Message], signal) -> list[Message]:
        if (committed := call(append_business_context())) is not None:
            events.custom_message(committed)
            position["id"] = committed.id
            observer.note_event("business_context")
        return with_memory_index(list(call(queries.get_projection(session_id, position["id"])).context.messages))
    async def save_message(node_id: str, message: Message) -> None:
        parent_id = position["id"]
        entry = SessionMessageEntry(session_id=session_id, id=node_id, parent_id=parent_id, run_id=run.id, type="message", messages=[message], created_at=time_ns() // 1_000_000, model_omitted=isinstance(message, AssistantMessage) and message.context_overflow)
        if call(entries.append_entry(entry, credentials=secrets)).credential_detected:
            raise CredentialDetectedError()
        parents[node_id] = position["id"] = node_id
        if isinstance(message, ToolResultMessage) and not message.is_error:
            bind_map = {"prepare_profile_update": (prepared, business.profile.bind_display_entry), "prepare_workout": (workout_prepared, business.workouts.bind_workout_display_entry), **{n: (plan_prepared, business.plans.bind_plan_display_entry) for n in PLAN_PREPARE_TOOLS}}
            if (target := bind_map.get(message.tool_name)) is not None:
                call(target[1](target[0].pop(message.tool_call_id), node_id))
    def request_messages() -> list[Message]:
        messages, details = call(read_request_state())
        projected = messages if details is None else [*messages, business_context_to_llm(build_business_context_message(details=details, created_at=time_ns() // 1_000_000))]
        return with_memory_index(projected)
    async def build_compaction_baseline(path: list[SessionEntry], entry: CompactionEntry) -> BusinessContextEntry:
        visible = set(build_effective_context([*path, entry]).source_entry_ids)
        nodes = collect_message_nodes(model_visible_entries([*path, entry], visible), await read_bindings())
        proposals = collect_pending_proposals(await business.proposals.list_pending_references(session_id), {i.id for i in path})
        snap = BusinessContextSnapshot(mode="snapshot", request=await build_request_context(proposals), message_nodes=list(nodes.values()), pending_proposals=list(proposals.values()))
        return build_business_context_entry(session_id=session_id, id=business_baseline_entry_id(entry.id), parent_id=entry.id, run_id=run.id, details=snap, created_at=time_ns() // 1_000_000)
    async def compact(compaction_id: str, signal, span) -> LoopCompactionResult:
        check_cancelled(signal)
        proj = call(queries.get_projection(session_id, position["id"]))
        prep = prepare_compaction(proj.path, spec.context_window, spec.max_tokens, settings)
        tokens_before = estimate_context_tokens(request_messages(), model=spec.id).tokens
        res = await generate_compaction_summary(prep, spec, api_key=secrets[0], settings=settings, signal=signal, deadline=state.control.deadline, run_control=state.control, budget=budget, observation=observer, compaction_id=compaction_id, parent=span)
        check_cancelled(signal)
        if (system_state := get_current_system_message(proj.context.messages)) is None:
            raise RuntimeError("压缩检查点缺少稳定系统状态")
        entry = CompactionEntry(session_id=session_id, id=compaction_id, parent_id=position["id"], run_id=run.id, type="compaction", summary=res.summary, first_kept_entry_id=prep.first_kept_entry_id, tokens_before=tokens_before, usage=res.usage, system_message=system_state, details=CompactionDetails(attachments=prep.attachments) if prep.attachments else None, created_at=time_ns() // 1_000_000)
        baseline = call(build_compaction_baseline(proj.path, entry))
        outcome = call(entries.commit_compaction(entry, baseline, prepared_position=entry.parent_id, credentials=secrets))
        if outcome.credential_detected:
            raise CredentialDetectedError()
        parents[outcome.entry.id], parents[outcome.baseline.id] = outcome.entry.parent_id, outcome.entry.id
        observer.note_event("compaction")
        position["id"] = outcome.baseline.id
        post_messages = call(queries.get_projection(session_id, outcome.baseline.id)).context.messages
        tokens_after = estimate_context_tokens(post_messages, model=spec.id).tokens
        span.set_attributes({
            "compaction_id": compaction_id,
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            "context_window": spec.context_window,
            "reserve_tokens": settings.reserve_tokens,
            "keep_recent_tokens": settings.keep_recent_tokens,
            "is_split_turn": prep.is_split_turn,
            "first_kept_entry_id": prep.first_kept_entry_id,
            "summarized_entry_count": prep.summarized_entry_count,
            **({"previous_compaction_id": prep.previous_compaction_id} if prep.previous_compaction_id is not None else {}),
        })
        return LoopCompactionResult(entry_id=outcome.entry.id, parent_id=outcome.entry.parent_id, messages=post_messages, baseline=outcome.baseline)
    async def get_steering() -> list[Message]:
        return call(state.coordinator.take(run.id))
    async def get_steering_or_close() -> list[Message]:
        return call(state.coordinator.take_or_close(run.id))
    async def estimate_request() -> int:
        return estimate_context_tokens(request_messages(), model=spec.id).tokens
    def project_steering(messages: list[Message]) -> list[Message]:
        return [project_user_message(m, g) for m, g in zip(messages, call(state.coordinator.attachments_for(run.id, messages)))]
    async def on_steering_consumed(messages: list[Message]) -> None:
        if (last_id := call(state.coordinator.consume(run.id, messages))) is not None:
            position["id"] = last_id
            if any(has_nonempty_user_text(m) for m in messages):
                request_entry["id"] = last_id
            sync_request_entry(last_id)
    loop_config = AgentLoopConfig(
        model=model, max_turns=64, model_spec=spec, request_budget=budget, deadline=state.control.deadline,
        run_control=state.control, tool_tracker=state.tool_tracker, tool_timeout_seconds=TOOL_EXECUTION_SECONDS,
        compaction=CompactionHooks(estimate_request=estimate_request, compact=compact, context_window=spec.context_window, reserve_tokens=settings.reserve_tokens),
        transform_context=transform_context, get_steering_messages=get_steering, get_steering_messages_or_close=get_steering_or_close,
        project_steering=project_steering, on_steering_consumed=on_steering_consumed, save_message=save_message,
        bind_tools=execution_registry, before_tool_call=create_before_tool_call(is_pure_attachment=lambda: pure_attachment["value"]), on_tool_update=events.tool_update,
        contains_credentials=guard.contains, observation=observer, trace_span=root,
    )
    messages = asyncio.run(run_agent_loop([branch[-1]], {"messages": branch[:-1], "tools": execution_registry(run.request_entry_id)}, loop_config, emit=events.emit, signal=state.cancel))
    check_cancelled(state.cancel)
    last_stop = next((m for m in reversed(messages) if isinstance(m, AssistantMessage) and m.stop_reason == "stop"), None)
    if last_stop is None:
        raise RuntimeError("Agent 循环结束但未返回 stop 状态的最终回复")
    return last_stop.stop_reason
