CREATE TABLE dream_runs (
    id TEXT NOT NULL PRIMARY KEY,
    tier TEXT NOT NULL CHECK (tier IN ('light', 'deep')),
    trigger_reason TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'completed', 'failed', 'cancelled')),
    input_watermark TEXT,
    output_watermark TEXT,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    error_summary TEXT,
    token_usage TEXT CHECK (
        token_usage IS NULL OR (json_valid(token_usage) AND json_type(token_usage) = 'object')
    )
) STRICT;

CREATE INDEX idx_dream_runs_status ON dream_runs (status, started_at);
CREATE INDEX idx_dream_runs_tier ON dream_runs (tier, started_at DESC);

CREATE TABLE memory_wiki (
    id TEXT NOT NULL PRIMARY KEY,
    topic_key TEXT NOT NULL CHECK (length(trim(topic_key)) > 0),
    kind TEXT NOT NULL CHECK (kind IN ('preference', 'fact', 'constraint', 'injury', 'goal', 'habit', 'summary')),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    summary TEXT NOT NULL CHECK (length(trim(summary)) > 0),
    body TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'stale', 'superseded', 'archived')),
    confidence REAL NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
    supersedes_id TEXT REFERENCES memory_wiki(id) ON DELETE SET NULL,
    merged_into_id TEXT REFERENCES memory_wiki(id) ON DELETE SET NULL,
    is_pinned INTEGER NOT NULL DEFAULT 0 CHECK (is_pinned IN (0, 1)),
    valid_from INTEGER NOT NULL,
    valid_until INTEGER,
    last_confirmed_at INTEGER NOT NULL,
    created_by_run_id TEXT REFERENCES dream_runs(id) ON DELETE SET NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    CHECK (supersedes_id IS NULL OR supersedes_id <> id),
    CHECK (merged_into_id IS NULL OR merged_into_id <> id),
    CHECK (valid_until IS NULL OR valid_until >= valid_from)
) STRICT;

CREATE UNIQUE INDEX idx_memory_wiki_active_topic
ON memory_wiki (topic_key)
WHERE status = 'active' AND kind <> 'summary';

CREATE INDEX idx_memory_wiki_status_updated ON memory_wiki (status, is_pinned DESC, updated_at DESC);
CREATE INDEX idx_memory_wiki_topic ON memory_wiki (topic_key, created_at DESC);
CREATE INDEX idx_memory_wiki_supersedes ON memory_wiki (supersedes_id);

CREATE TRIGGER memory_wiki_status_transition
BEFORE UPDATE OF status ON memory_wiki
FOR EACH ROW
WHEN NEW.status <> OLD.status
BEGIN
    SELECT CASE
        WHEN OLD.status IN ('superseded', 'archived')
            THEN RAISE(ABORT, 'terminal memory_wiki status cannot transition')
        WHEN NEW.status = 'active' AND OLD.status <> 'active'
            THEN RAISE(ABORT, 'memory_wiki cannot reactivate; use supersede')
    END;
END;

-- Allows ON DELETE SET NULL on supersedes_id only after the referenced parent row is gone.
CREATE TRIGGER memory_wiki_content_immutable
BEFORE UPDATE OF topic_key, kind, title, summary, body, supersedes_id, valid_from, created_at ON memory_wiki
FOR EACH ROW
WHEN NEW.topic_key IS NOT OLD.topic_key
  OR NEW.kind IS NOT OLD.kind
  OR NEW.title IS NOT OLD.title
  OR NEW.summary IS NOT OLD.summary
  OR NEW.body IS NOT OLD.body
  OR (
      NEW.supersedes_id IS NOT OLD.supersedes_id
      AND NOT (
          NEW.supersedes_id IS NULL
          AND OLD.supersedes_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM memory_wiki WHERE id = OLD.supersedes_id)
      )
  )
  OR NEW.valid_from IS NOT OLD.valid_from
  OR NEW.created_at IS NOT OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'memory_wiki content and lineage fields are immutable');
END;

CREATE TABLE memory_citations (
    id TEXT NOT NULL PRIMARY KEY,
    wiki_id TEXT NOT NULL REFERENCES memory_wiki(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    entry_id TEXT NOT NULL,
    quote TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    entry_created_at INTEGER NOT NULL,
    support_kind TEXT NOT NULL CHECK (support_kind IN ('supports', 'contradicts', 'mentions')),
    created_at INTEGER NOT NULL,
    UNIQUE (wiki_id, session_id, entry_id, support_kind)
) STRICT;

CREATE INDEX idx_memory_citations_session ON memory_citations (session_id, entry_id);
CREATE INDEX idx_memory_citations_wiki ON memory_citations (wiki_id);

CREATE TABLE memory_links (
    source_id TEXT NOT NULL REFERENCES memory_wiki(id) ON DELETE CASCADE,
    target_id TEXT NOT NULL REFERENCES memory_wiki(id) ON DELETE CASCADE,
    relation TEXT NOT NULL CHECK (relation IN ('related', 'causes', 'mitigates', 'constrains')),
    PRIMARY KEY (source_id, target_id, relation),
    CHECK (source_id <> target_id)
) STRICT;

CREATE TABLE memory_notes (
    id TEXT NOT NULL PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    entry_id TEXT NOT NULL,
    hint TEXT NOT NULL CHECK (length(trim(hint)) > 0 AND length(hint) <= 1000),
    priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('normal', 'high')),
    processed_by_run_id TEXT REFERENCES dream_runs(id) ON DELETE SET NULL,
    created_at INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_memory_notes_unprocessed ON memory_notes (processed_by_run_id, priority, created_at);
CREATE INDEX idx_memory_notes_session ON memory_notes (session_id, entry_id);

-- target_wiki_id intentionally has no FK so physical delete of memory_wiki preserves audit logs.
CREATE TABLE dream_operations (
    id TEXT NOT NULL PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES dream_runs(id) ON DELETE CASCADE,
    op_type TEXT NOT NULL CHECK (op_type IN (
        'create', 'supersede', 'mark_stale', 'archive', 'delete',
        'merge', 'confirm', 'note_processed', 'skip_noise', 'refresh_index'
    )),
    target_wiki_id TEXT,
    reason TEXT NOT NULL,
    before_snapshot TEXT CHECK (before_snapshot IS NULL OR json_valid(before_snapshot)),
    after_snapshot TEXT CHECK (after_snapshot IS NULL OR json_valid(after_snapshot)),
    created_at INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_dream_operations_run ON dream_operations (run_id, created_at);
CREATE INDEX idx_dream_operations_target ON dream_operations (target_wiki_id);

CREATE TABLE memory_watermarks (
    scope_key TEXT NOT NULL PRIMARY KEY,
    cursor_value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
) STRICT;

CREATE TABLE memory_index (
    position INTEGER NOT NULL PRIMARY KEY CHECK (position >= 0),
    wiki_id TEXT NOT NULL UNIQUE REFERENCES memory_wiki(id) ON DELETE CASCADE
) STRICT;

CREATE TABLE sessions_fts_map (
    fts_rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    entry_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    is_active_branch INTEGER NOT NULL DEFAULT 1 CHECK (is_active_branch IN (0, 1)),
    entry_created_at INTEGER NOT NULL,
    content_raw TEXT NOT NULL,
    UNIQUE (session_id, entry_id)
) STRICT;

CREATE INDEX idx_sessions_fts_map_session_branch
ON sessions_fts_map (session_id, is_active_branch, entry_created_at);

CREATE VIRTUAL TABLE sessions_fts_tok USING fts5(
    content,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE VIRTUAL TABLE sessions_fts_tri USING fts5(
    content,
    tokenize='trigram case_sensitive 0'
);

CREATE TABLE wiki_fts_map (
    fts_rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    wiki_id TEXT NOT NULL UNIQUE REFERENCES memory_wiki(id) ON DELETE CASCADE
) STRICT;

CREATE VIRTUAL TABLE wiki_fts_tok USING fts5(
    title,
    summary,
    body,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE VIRTUAL TABLE wiki_fts_tri USING fts5(
    title,
    summary,
    body,
    tokenize='trigram case_sensitive 0'
);
