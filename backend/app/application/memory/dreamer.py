from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import CancelledError as FutureCancelledError
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from app.ai.messages import (
    Message,
    SystemMessage,
    TextContent,
    Tool,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from app.ai.model_capabilities import resolve_model_spec
from app.ai.stream import complete
from app.ai.types import (
    DEEP_DREAMER_REASONING_EFFORT,
    LIGHT_DREAMER_REASONING_EFFORT,
    ReasoningEffort,
    StreamOptions,
)
from app.application.memory.store import MemoryStore
from app.application.session.queries import SessionQueries
from app.domain.business.models import BusinessModel
from app.domain.memory.models import (
    CitationInput,
    DreamRun,
    DreamTier,
    IndexedRole,
    MemoryKind,
    MemoryLinkInput,
    MemoryNote,
    MemoryStatus,
    MemoryWikiEntry,
    SessionEntryView,
)
from app.model_config import load_model_config

logger = logging.getLogger(__name__)

LIGHT_TURN_THRESHOLD = 6
LIGHT_IDLE_MS = 15 * 60 * 1000
DEEP_INTERVAL_MS = 7 * 24 * 60 * 60 * 1000
DEEP_LIGHT_RUN_THRESHOLD = 10
DEEP_MUTATION_THRESHOLD = 25
DREAMER_MAX_TURNS = 24
DREAMER_SYSTEM_PROMPT = (
    "你是 Fit-Agent 的后台记忆整理 Agent（Dreaming Agent）。"
    "你的职责是从增量对话与 wake-time notes 中提炼长期有效、可引用的健身记忆（偏好/事实/约束/伤病/目标/习惯/摘要），"
    "严格过滤噪音：一次性临时事件（如临时出差/酒店训练、单次放纵餐、玩笑话）以及第三方提及（如朋友/家人/同事的伤病或习惯，例“我朋友腰疼”）绝不得写入记忆 Wiki，须按 skip_noise 跳过。"
    "避免覆盖历史：变化必须用 dream_supersede_memory 建立新节点；"
    "不再适用时 mark_stale 或 archive；纯粹垃圾、误收录的一次性或第三方噪音，或用户要求彻底清除时，使用 dream_delete_memory（尤其在 deep 整理时主动检查并清理）。"
    "每次变更都要基于真实引用并给出简短 reason；需要时更新 dream_set_index（不超过 4096 字节）。"
)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class EmptyArgs(BusinessModel):
    pass


class ReadNotesArgs(BusinessModel):
    unprocessed_only: bool = True
    limit: int = Field(default=100, ge=1, le=200)


class DreamSearchSessionsArgs(BusinessModel):
    query: str = Field(min_length=1, max_length=500)
    from_ts: int | None = None
    to_ts: int | None = None
    role: IndexedRole | None = None
    include_inactive: bool = False
    limit: int = Field(default=10, ge=1, le=50)


class DreamReadSessionEntriesArgs(BusinessModel):
    session_id: str = Field(min_length=1)
    entry_ids: list[str] | None = None
    around_entry_id: str | None = None
    window: int = Field(default=6, ge=0, le=30)
    max_chars: int = Field(default=16000, ge=100, le=64000)


class DreamSearchMemoryArgs(BusinessModel):
    query: str = Field(min_length=1, max_length=500)
    kinds: list[MemoryKind] | None = None
    include_history: bool = False
    limit: int = Field(default=10, ge=1, le=50)


class DreamReadMemoryArgs(BusinessModel):
    wiki_id: str | None = None
    topic_key: str | None = None
    include_history: bool = False


class DreamListTopicsArgs(BusinessModel):
    status: MemoryStatus | None = None
    kind: MemoryKind | None = None
    limit: int = Field(default=200, ge=1, le=500)


class DreamCreateMemoryArgs(BusinessModel):
    topic_key: str = Field(min_length=1, max_length=128)
    kind: MemoryKind
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=500)
    body: str = Field(min_length=1, max_length=8000)
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    is_pinned: bool = False
    citations: list[CitationInput] = Field(default_factory=list)
    links: list[MemoryLinkInput] = Field(default_factory=list)
    reason: str = Field(min_length=1, max_length=500)


class DreamSupersedeMemoryArgs(BusinessModel):
    old_id: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=500)
    body: str = Field(min_length=1, max_length=8000)
    kind: MemoryKind | None = None
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    is_pinned: bool | None = None
    citations: list[CitationInput] = Field(default_factory=list)
    links: list[MemoryLinkInput] = Field(default_factory=list)
    reason: str = Field(min_length=1, max_length=500)


class DreamUpdateStatusArgs(BusinessModel):
    wiki_id: str = Field(min_length=1)
    status: Literal["stale", "archived"]
    merged_into_id: str | None = None
    reason: str = Field(min_length=1, max_length=500)


class DreamDeleteMemoryArgs(BusinessModel):
    wiki_id: str = Field(min_length=1)
    reason: str = Field(min_length=1, max_length=500)


class DreamConfirmMemoryArgs(BusinessModel):
    wiki_id: str = Field(min_length=1)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    reason: str = Field(min_length=1, max_length=500)


class DreamSetIndexArgs(BusinessModel):
    wiki_ids: list[str]
    reason: str = Field(min_length=1, max_length=500)


@dataclass(frozen=True, slots=True)
class DreamTool:
    name: str
    description: str
    schema: type[BaseModel]
    execute: Callable[[BaseModel], Awaitable[dict[str, Any]]]

    def definition(self) -> Tool:
        return Tool(
            name=self.name,
            description=self.description,
            parameters=self.schema.model_json_schema(),
        )


@dataclass(frozen=True)
class DreamContext:
    run_id: str
    tier: DreamTier
    trigger_reason: str
    session_id: str | None
    delta_entries: list[SessionEntryView] = field(default_factory=list)
    notes: list[MemoryNote] = field(default_factory=list)
    topics: list[MemoryWikiEntry] = field(default_factory=list)
    index_text: str = ""
    after_watermark: str | None = None


@dataclass(frozen=True)
class DreamRunnerResult:
    token_usage: dict[str, Any] | None = None
    processed_note_ids: list[str] | None = None


DreamRunner = Callable[[DreamContext, dict[str, DreamTool]], Awaitable[DreamRunnerResult]]


def build_dream_tools(store: MemoryStore, ctx: DreamContext) -> dict[str, DreamTool]:
    run_id = ctx.run_id

    async def list_delta(_: EmptyArgs) -> dict[str, Any]:
        return {"entries": [e.model_dump() for e in ctx.delta_entries]}

    async def read_notes(p: ReadNotesArgs) -> dict[str, Any]:
        notes = await store.list_notes(unprocessed_only=p.unprocessed_only, limit=p.limit)
        return {"notes": [n.model_dump() for n in notes]}

    async def search_sessions(p: DreamSearchSessionsArgs) -> dict[str, Any]:
        hits = await store.search_sessions(
            p.query,
            from_ts=p.from_ts,
            to_ts=p.to_ts,
            role=p.role,
            include_inactive=p.include_inactive,
            limit=p.limit,
        )
        return {"hits": [h.model_dump() for h in hits]}

    async def read_session_entries(p: DreamReadSessionEntriesArgs) -> dict[str, Any]:
        entries = await store.read_session_entries(
            p.session_id,
            entry_ids=p.entry_ids,
            around_entry_id=p.around_entry_id,
            window=p.window,
            max_chars=p.max_chars,
        )
        return {"entries": [e.model_dump() for e in entries]}

    async def search_memory(p: DreamSearchMemoryArgs) -> dict[str, Any]:
        hits = await store.search_memory(
            p.query,
            kinds=p.kinds,
            include_history=p.include_history,
            limit=p.limit,
        )
        return {"hits": [h.model_dump() for h in hits]}

    async def read_memory(p: DreamReadMemoryArgs) -> dict[str, Any]:
        if p.wiki_id is None and p.topic_key is None:
            return {"error": "wiki_id or topic_key required"}
        detail = await store.read_memory(
            p.wiki_id,
            topic_key=p.topic_key,
            include_history=p.include_history,
        )
        return {"memory": None if detail is None else detail.model_dump()}

    async def list_topics(p: DreamListTopicsArgs) -> dict[str, Any]:
        items = await store.list_topics(status=p.status, kind=p.kind, limit=p.limit)
        return {"topics": [i.model_dump() for i in items]}

    async def create_memory(p: DreamCreateMemoryArgs) -> dict[str, Any]:
        entry = await store.create_memory(
            topic_key=p.topic_key,
            kind=p.kind,
            title=p.title,
            summary=p.summary,
            body=p.body,
            confidence=p.confidence,
            is_pinned=p.is_pinned,
            created_by_run_id=run_id,
            citations=p.citations,
            links=p.links,
        )
        await store.log_dream_operation(
            run_id,
            "create",
            p.reason,
            target_wiki_id=entry.id,
            after_snapshot=entry.model_dump(),
        )
        return {"entry": entry.model_dump()}

    async def supersede_memory(p: DreamSupersedeMemoryArgs) -> dict[str, Any]:
        before = await store.read_memory(p.old_id)
        entry = await store.supersede_memory(
            p.old_id,
            title=p.title,
            summary=p.summary,
            body=p.body,
            kind=p.kind,
            confidence=p.confidence,
            is_pinned=p.is_pinned,
            created_by_run_id=run_id,
            citations=p.citations,
            links=p.links,
        )
        await store.log_dream_operation(
            run_id,
            "supersede",
            p.reason,
            target_wiki_id=entry.id,
            before_snapshot=None if before is None else before.entry.model_dump(),
            after_snapshot=entry.model_dump(),
        )
        return {"entry": entry.model_dump()}

    async def update_status(p: DreamUpdateStatusArgs) -> dict[str, Any]:
        before = await store.read_memory(p.wiki_id)
        entry = await store.update_status(
            p.wiki_id,
            p.status,
            merged_into_id=p.merged_into_id,
        )
        op_type = "merge" if p.merged_into_id is not None else ("mark_stale" if p.status == "stale" else "archive")
        await store.log_dream_operation(
            run_id,
            op_type,
            p.reason,
            target_wiki_id=entry.id,
            before_snapshot=None if before is None else before.entry.model_dump(),
            after_snapshot=entry.model_dump(),
        )
        return {"entry": entry.model_dump()}

    async def delete_memory(p: DreamDeleteMemoryArgs) -> dict[str, Any]:
        deleted = await store.delete_memory(p.wiki_id, run_id=run_id, reason=p.reason)
        return {"wiki_id": p.wiki_id, "deleted": deleted}

    async def confirm_memory(p: DreamConfirmMemoryArgs) -> dict[str, Any]:
        before = await store.read_memory(p.wiki_id)
        entry = await store.confirm_memory(p.wiki_id, confidence=p.confidence)
        await store.log_dream_operation(
            run_id,
            "confirm",
            p.reason,
            target_wiki_id=entry.id,
            before_snapshot=None if before is None else before.entry.model_dump(),
            after_snapshot=entry.model_dump(),
        )
        return {"entry": entry.model_dump()}

    async def set_index(p: DreamSetIndexArgs) -> dict[str, Any]:
        entries = await store.set_index(p.wiki_ids)
        await store.log_dream_operation(
            run_id,
            "refresh_index",
            p.reason,
            after_snapshot={"wiki_ids": [e.id for e in entries]},
        )
        return {"wiki_ids": [e.id for e in entries]}

    specs = (
        DreamTool("dream_list_delta", "列出本次梦境整理的增量会话节点。", EmptyArgs, list_delta),
        DreamTool("dream_read_notes", "读取 wake-time 标记的记忆线索。", ReadNotesArgs, read_notes),
        DreamTool("dream_search_sessions", "检索历史会话正文。", DreamSearchSessionsArgs, search_sessions),
        DreamTool("dream_read_session_entries", "读取指定会话原文节点。", DreamReadSessionEntriesArgs, read_session_entries),
        DreamTool("dream_search_memory", "检索已有长期记忆 Wiki。", DreamSearchMemoryArgs, search_memory),
        DreamTool("dream_read_memory", "读取单条记忆及引用/历史链。", DreamReadMemoryArgs, read_memory),
        DreamTool("dream_list_topics", "列出已有记忆主题。", DreamListTopicsArgs, list_topics),
        DreamTool("dream_create_memory", "创建新的长期记忆节点。", DreamCreateMemoryArgs, create_memory),
        DreamTool("dream_supersede_memory", "以新节点取代旧节点（不复活旧 ID）。", DreamSupersedeMemoryArgs, supersede_memory),
        DreamTool("dream_update_status", "将记忆标记为 stale 或 archived（可指定 merged_into_id）。", DreamUpdateStatusArgs, update_status),
        DreamTool("dream_delete_memory", "物理删除无效/错误记忆（审计保留在 dream_operations）。", DreamDeleteMemoryArgs, delete_memory),
        DreamTool("dream_confirm_memory", "确认既有记忆仍有效，刷新确认时间与置信度。", DreamConfirmMemoryArgs, confirm_memory),
        DreamTool("dream_set_index", "更新注入主 Agent 上下文的记忆索引（≤4096 字节）。", DreamSetIndexArgs, set_index),
    )
    return {t.name: t for t in specs}


def _build_initial_prompt(ctx: DreamContext) -> str:
    payload = {
        "tier": ctx.tier,
        "trigger_reason": ctx.trigger_reason,
        "session_id": ctx.session_id,
        "delta_count": len(ctx.delta_entries),
        "notes_count": len(ctx.notes),
        "existing_topics_count": len(ctx.topics),
        "current_index": ctx.index_text,
    }
    extra = (
        "若发现误收录的一次性临时事件或第三方提及噪音，请用 dream_delete_memory 清理。\n"
        if ctx.tier == "deep"
        else ""
    )
    return (
        f"请执行一次 {ctx.tier} 梦境整理。\n"
        f"{json.dumps(payload, ensure_ascii=False)}\n"
        f"{extra}"
        "请先调用 dream_list_delta / dream_read_notes / dream_list_topics 查看素材，再按规则维护记忆并结束。"
    )


async def run_dream_llm(ctx: DreamContext, tools: dict[str, DreamTool]) -> DreamRunnerResult:
    cfg = load_model_config()
    spec = resolve_model_spec(cfg)
    now = _now_ms()
    messages: list[Message] = [
        SystemMessage(
            role="system",
            content=DREAMER_SYSTEM_PROMPT,
            tools_added=[t.definition() for t in tools.values()],
            timestamp=now,
        ),
        UserMessage(role="user", content=_build_initial_prompt(ctx), timestamp=now),
    ]
    total_input = total_output = total_reasoning = total_tokens = 0
    efforts: tuple[ReasoningEffort | None, ...] = (
        (LIGHT_DREAMER_REASONING_EFFORT, None)
        if ctx.tier == "light"
        else (DEEP_DREAMER_REASONING_EFFORT, "low", None)
    )
    effort_idx = 0
    for _ in range(DREAMER_MAX_TURNS):
        while True:
            effort = efforts[effort_idx]
            options: StreamOptions = {"api_key": cfg.api_key, "max_tokens": spec.max_tokens}
            if effort is not None:
                options["reasoning_effort"] = effort
            try:
                reply = await complete(spec, {"messages": messages}, options)
                break
            except FutureCancelledError:
                raise
            except Exception as exc:
                if effort_idx + 1 >= len(efforts):
                    raise
                logger.warning("Dreamer LLM failed with thinking=%r (%s); falling back to %r", effort, type(exc).__name__, efforts[effort_idx + 1])
                effort_idx += 1
        messages.append(reply)
        if reply.usage is not None:
            total_input += int(reply.usage.input)
            total_output += int(reply.usage.output)
            total_reasoning += int(reply.usage.reasoning or 0)
            total_tokens += int(reply.usage.total_tokens)
        calls = [b for b in reply.content if isinstance(b, ToolCall)]
        if not calls or reply.stop_reason != "toolUse":
            break
        for tc in calls:
            tool = tools.get(tc.name)
            is_error = False
            if tool is None:
                result_obj: dict[str, Any] = {"error": f"unknown tool: {tc.name}"}
                is_error = True
            else:
                try:
                    parsed = tool.schema.model_validate(tc.arguments)
                    result_obj = await tool.execute(parsed)
                except (ValidationError, ValueError) as exc:
                    result_obj = {"error": str(exc)}
                    is_error = True
                except Exception as exc:
                    result_obj = {"error": f"{type(exc).__name__}: {exc}"}
                    is_error = True
            messages.append(
                ToolResultMessage(
                    role="toolResult",
                    tool_call_id=tc.id,
                    tool_name=tc.name,
                    content=[TextContent(type="text", text=json.dumps(result_obj, ensure_ascii=False, allow_nan=False))],
                    is_error=is_error,
                    timestamp=_now_ms(),
                )
            )
    return DreamRunnerResult(
        token_usage={
            "input": total_input,
            "output": total_output,
            "reasoning": total_reasoning,
            "total_tokens": total_tokens,
        },
        processed_note_ids=[n.id for n in ctx.notes],
    )


class DreamService:
    """Runs lock-free Light and Deep Dreaming passes with 3-phase short SQLite TXs."""

    def __init__(
        self,
        store: MemoryStore,
        queries: SessionQueries | None = None,
        *,
        runner: DreamRunner | None = None,
    ) -> None:
        self._store = store
        self._queries = queries
        self._runner = runner or run_dream_llm

    async def count_delta_user_turns(self, session_id: str) -> tuple[int, list[SessionEntryView]]:
        watermark = await self._store.get_watermark(f"session:{session_id}")
        delta = await self._store.get_active_branch_entries(session_id, after_entry_id=watermark)
        turns = sum(1 for e in delta if e.role == "user")
        return turns, delta

    async def run_light(self, session_id: str, *, trigger_reason: str = "threshold") -> DreamRun | None:
        # Phase 1: short snapshot TX
        scope_key = f"session:{session_id}"
        watermark = await self._store.get_watermark(scope_key)
        delta = await self._store.get_active_branch_entries(session_id, after_entry_id=watermark)
        notes = [n for n in await self._store.list_notes(unprocessed_only=True, limit=100) if n.session_id == session_id]
        if not delta and not notes:
            return None
        after_wm = delta[-1].entry_id if delta else watermark
        topics = await self._store.list_topics(status="active", limit=200)
        index_text = await self._store.get_index_prompt_text()
        run = await self._store.start_dream_run("light", trigger_reason, input_watermark=watermark)
        ctx = DreamContext(
            run_id=run.id,
            tier="light",
            trigger_reason=trigger_reason,
            session_id=session_id,
            delta_entries=delta,
            notes=notes,
            topics=topics,
            index_text=index_text,
            after_watermark=after_wm,
        )
        # Phase 2: lock-free LLM execution
        tools = build_dream_tools(self._store, ctx)
        try:
            result = await self._runner(ctx, tools)
        except Exception as exc:
            logger.exception("Light Dreaming failed for session %s", session_id)
            return await self._store.finish_dream_run(
                run.id,
                "failed",
                error_summary=f"{type(exc).__name__}: {exc}"[:500],
            )
        # Phase 3: short commit TX
        note_ids = result.processed_note_ids if result.processed_note_ids is not None else [n.id for n in notes]
        if note_ids:
            await self._store.mark_notes_processed(note_ids, run.id)
        if after_wm is not None:
            await self._store.set_watermark(scope_key, after_wm)
        return await self._store.finish_dream_run(
            run.id,
            "completed",
            output_watermark=after_wm,
            token_usage=result.token_usage,
        )

    async def run_deep(self, *, trigger_reason: str = "threshold") -> DreamRun:
        # Phase 1: short snapshot TX
        prev_wm = await self._store.get_watermark("deep:last_completed_at")
        notes = await self._store.list_notes(unprocessed_only=True, limit=200)
        topics = await self._store.list_topics(limit=500)
        index_text = await self._store.get_index_prompt_text()
        run = await self._store.start_dream_run("deep", trigger_reason, input_watermark=prev_wm)
        ctx = DreamContext(
            run_id=run.id,
            tier="deep",
            trigger_reason=trigger_reason,
            session_id=None,
            delta_entries=[],
            notes=notes,
            topics=topics,
            index_text=index_text,
            after_watermark=str(_now_ms()),
        )
        # Phase 2: lock-free LLM execution
        tools = build_dream_tools(self._store, ctx)
        try:
            result = await self._runner(ctx, tools)
        except Exception as exc:
            logger.exception("Deep Dreaming failed")
            return await self._store.finish_dream_run(
                run.id,
                "failed",
                error_summary=f"{type(exc).__name__}: {exc}"[:500],
            )
        # Phase 3: short commit TX
        done_ms = str(_now_ms())
        note_ids = result.processed_note_ids if result.processed_note_ids is not None else [n.id for n in notes]
        if note_ids:
            await self._store.mark_notes_processed(note_ids, run.id)
        await self._store.set_watermark("deep:last_completed_at", done_ms)
        return await self._store.finish_dream_run(
            run.id,
            "completed",
            output_watermark=done_ms,
            token_usage=result.token_usage,
        )
