from typing import Literal, TypeAlias

from pydantic import Field

from app.ai.messages import JsonObject, Model

INDEX_MAX_BYTES = 4096

MemoryKind: TypeAlias = Literal[
    "preference", "fact", "constraint", "injury", "goal", "habit", "summary"
]
MemoryStatus: TypeAlias = Literal["active", "stale", "superseded", "archived"]
SupportKind: TypeAlias = Literal["supports", "contradicts", "mentions"]
MemoryRelation: TypeAlias = Literal["related", "causes", "mitigates", "constrains"]
NotePriority: TypeAlias = Literal["normal", "high"]
DreamTier: TypeAlias = Literal["light", "deep"]
DreamRunStatus: TypeAlias = Literal["pending", "running", "completed", "failed", "cancelled"]
DreamOpType: TypeAlias = Literal[
    "create",
    "supersede",
    "mark_stale",
    "archive",
    "delete",
    "merge",
    "confirm",
    "note_processed",
    "skip_noise",
    "refresh_index",
]
IndexedRole: TypeAlias = Literal["user", "assistant"]


class MemoryWikiEntry(Model):
    id: str
    topic_key: str
    kind: MemoryKind
    title: str
    summary: str
    body: str
    status: MemoryStatus
    confidence: float = Field(ge=0.0, le=1.0)
    supersedes_id: str | None = None
    merged_into_id: str | None = None
    is_pinned: bool = False
    valid_from: int
    valid_until: int | None = None
    last_confirmed_at: int
    created_by_run_id: str | None = None
    created_at: int
    updated_at: int


class CitationInput(Model):
    session_id: str
    entry_id: str
    quote: str
    role: IndexedRole
    entry_created_at: int
    support_kind: SupportKind = "supports"


class MemoryCitation(Model):
    id: str
    wiki_id: str
    session_id: str
    entry_id: str
    quote: str
    role: IndexedRole
    entry_created_at: int
    support_kind: SupportKind
    created_at: int


class MemoryLinkInput(Model):
    target_id: str
    relation: MemoryRelation = "related"


class MemoryLink(Model):
    source_id: str
    target_id: str
    relation: MemoryRelation


class MemoryWikiDetail(Model):
    entry: MemoryWikiEntry
    citations: list[MemoryCitation] = Field(default_factory=list)
    links: list[MemoryLink] = Field(default_factory=list)
    history: list[MemoryWikiEntry] = Field(default_factory=list)


class MemorySearchHit(Model):
    entry: MemoryWikiEntry
    score: float
    snippet: str


class SessionSearchHit(Model):
    session_id: str
    session_title: str
    entry_id: str
    role: IndexedRole
    is_active_branch: bool
    entry_created_at: int
    score: float
    snippet: str


class SessionEntryView(Model):
    session_id: str
    entry_id: str
    parent_id: str | None = None
    role: IndexedRole
    content: str
    created_at: int
    is_active_branch: bool = True


class MemoryNote(Model):
    id: str
    session_id: str
    entry_id: str
    hint: str = Field(min_length=1, max_length=1000)
    priority: NotePriority = "normal"
    processed_by_run_id: str | None = None
    created_at: int


class DreamRun(Model):
    id: str
    tier: DreamTier
    trigger_reason: str
    status: DreamRunStatus
    input_watermark: str | None = None
    output_watermark: str | None = None
    started_at: int
    finished_at: int | None = None
    error_summary: str | None = None
    token_usage: JsonObject | None = None


class DreamOperation(Model):
    id: str
    run_id: str
    op_type: DreamOpType
    target_wiki_id: str | None = None
    reason: str
    before_snapshot: JsonObject | None = None
    after_snapshot: JsonObject | None = None
    created_at: int
