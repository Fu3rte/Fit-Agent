-- 版本 18：附件导入扩展至 .md、.txt、.html、.json（保留原文件名；storage_ref 仍映射为 .md 或 .txt）。
-- 由 database.py 在外键关闭、legacy_alter_table 开启状态下重建 session_attachments，保留子表外键与行。

ALTER TABLE session_attachments RENAME TO session_attachments_old;

CREATE TABLE session_attachments (
    attachment_id TEXT NOT NULL PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    file_name TEXT NOT NULL CHECK (length(file_name) > 0),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0 AND size_bytes <= 100000),
    storage_ref TEXT NOT NULL CHECK (
        storage_ref = 'tmp/sessions/' || session_id || '/attachments/' || attachment_id ||
            CASE WHEN lower(substr(file_name, -4)) = '.txt' THEN '.txt' ELSE '.md' END
        AND (
            (length(file_name) > 3 AND lower(substr(file_name, -3)) = '.md')
            OR (length(file_name) > 4 AND lower(substr(file_name, -4)) = '.txt')
            OR (length(file_name) > 5 AND lower(substr(file_name, -5)) = '.html')
            OR (length(file_name) > 5 AND lower(substr(file_name, -5)) = '.json')
        )
    ),
    created_at INTEGER NOT NULL CHECK (created_at >= 0),
    UNIQUE (session_id, attachment_id)
) STRICT;

INSERT INTO session_attachments (
    attachment_id, session_id, file_name, size_bytes, storage_ref, created_at
)
SELECT
    attachment_id, session_id, file_name, size_bytes, storage_ref, created_at
FROM session_attachments_old;

DROP TABLE session_attachments_old;

CREATE INDEX idx_session_attachments_session ON session_attachments(session_id);

CREATE TRIGGER session_attachments_immutable_update
BEFORE UPDATE ON session_attachments
BEGIN
    SELECT RAISE(ABORT, 'session_attachments 原文元数据不可修改');
END;
