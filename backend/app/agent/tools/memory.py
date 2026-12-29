from pydantic import Field

from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools import common as C
from app.application.memory.store import MemoryStore
from app.domain.business.models import BusinessContext, BusinessModel
from app.domain.memory.models import IndexedRole, MemoryKind, NotePriority

SEARCH_SESSIONS_DESCRIPTION = "检索历史会话正文（默认仅活动分支）。支持时间范围 from_ts/to_ts（毫秒）、role 与 limit。"
READ_SESSION_ENTRIES_DESCRIPTION = "按 session_id 读取会话原文节点，可传 entry_ids 或 around_entry_id + window。"
SEARCH_MEMORY_DESCRIPTION = "检索长期记忆 Wiki（默认 active/stale）。支持 kinds 过滤和 include_history。"
READ_MEMORY_DESCRIPTION = "按 wiki_id 或 topic_key 读取单条长期记忆详情（含引用、链接与可选历史链）。"
FLAG_MEMORY_NOTE_DESCRIPTION = "为后台梦境整理标记一条当前对话中的潜在长期记忆线索（不直接写入 Wiki）。"


class SearchSessionsArguments(BusinessModel):
    query: str = Field(min_length=1, max_length=500)
    from_ts: int | None = None
    to_ts: int | None = None
    role: IndexedRole | None = None
    include_inactive: bool = False
    limit: int = Field(default=10, ge=1, le=50)


class ReadSessionEntriesArguments(BusinessModel):
    session_id: str = Field(min_length=1)
    entry_ids: list[str] | None = None
    around_entry_id: str | None = None
    window: int = Field(default=6, ge=0, le=30)
    max_chars: int = Field(default=16000, ge=100, le=64000)


class SearchMemoryArguments(BusinessModel):
    query: str = Field(min_length=1, max_length=500)
    kinds: list[MemoryKind] | None = None
    include_history: bool = False
    limit: int = Field(default=10, ge=1, le=50)


class ReadMemoryArguments(BusinessModel):
    wiki_id: str | None = None
    topic_key: str | None = None
    include_history: bool = False


class FlagMemoryNoteArguments(BusinessModel):
    hint: str = Field(min_length=1, max_length=1000)
    priority: NotePriority = "normal"


_SPECS = (
    C.ToolSpec("search_sessions", SEARCH_SESSIONS_DESCRIPTION, SearchSessionsArguments),
    C.ToolSpec("read_session_entries", READ_SESSION_ENTRIES_DESCRIPTION, ReadSessionEntriesArguments),
    C.ToolSpec("search_memory", SEARCH_MEMORY_DESCRIPTION, SearchMemoryArguments),
    C.ToolSpec("read_memory", READ_MEMORY_DESCRIPTION, ReadMemoryArguments),
    C.ToolSpec("flag_memory_note", FLAG_MEMORY_NOTE_DESCRIPTION, FlagMemoryNoteArguments),
)


def memory_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)


def bind_memory_tools(
    store: MemoryStore,
    context: BusinessContext,
    call: C.MainLoopCall,
) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)

    def _search_sessions(_i, p: SearchSessionsArguments, _s, _u):
        hits = call(
            store.search_sessions(
                p.query,
                from_ts=p.from_ts,
                to_ts=p.to_ts,
                role=p.role,
                include_inactive=p.include_inactive,
                limit=p.limit,
            )
        )
        return C.envelope({"hits": [h.model_dump() for h in hits]})

    def _read_session_entries(_i, p: ReadSessionEntriesArguments, _s, _u):
        entries = call(
            store.read_session_entries(
                p.session_id,
                entry_ids=p.entry_ids,
                around_entry_id=p.around_entry_id,
                window=p.window,
                max_chars=p.max_chars,
            )
        )
        return C.envelope({"entries": [e.model_dump() for e in entries]})

    def _search_memory(_i, p: SearchMemoryArguments, _s, _u):
        hits = call(
            store.search_memory(
                p.query,
                kinds=p.kinds,
                include_history=p.include_history,
                limit=p.limit,
            )
        )
        return C.envelope({"hits": [h.model_dump() for h in hits]})

    def _read_memory(_i, p: ReadMemoryArguments, _s, _u):
        if p.wiki_id is None and p.topic_key is None:
            return C.envelope({"code": "invalid_request", "message": "wiki_id 或 topic_key 至少提供一项。"}, True)
        detail = call(
            store.read_memory(
                p.wiki_id,
                topic_key=p.topic_key,
                include_history=p.include_history,
            )
        )
        return C.envelope({"memory": None if detail is None else detail.model_dump()})

    def _flag_memory_note(_i, p: FlagMemoryNoteArguments, _s, _u):
        note = call(
            store.create_note(
                frozen.session_id,
                frozen.request_entry_id,
                p.hint,
                priority=p.priority,
            )
        )
        return C.envelope({"note": note.model_dump()})

    return C.make_tools(
        _SPECS,
        {
            "search_sessions": _search_sessions,
            "read_session_entries": _read_session_entries,
            "search_memory": _search_memory,
            "read_memory": _read_memory,
            "flag_memory_note": _flag_memory_note,
        },
        trusted_context=frozen,
    )
