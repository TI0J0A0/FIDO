-- M2: edit history for memories.
-- Revisions are tied to their memory with ON DELETE CASCADE: /forget removes the
-- memory AND its whole history, so a "forgotten" value cannot survive here (D25).

CREATE TABLE memory_revisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id   TEXT NOT NULL REFERENCES memories (id) ON DELETE CASCADE,
    change      TEXT NOT NULL CHECK (change IN ('created', 'edited', 'imported')),
    old_value   TEXT,
    new_value   TEXT NOT NULL,
    changed_at  TEXT NOT NULL
);

CREATE INDEX idx_memory_revisions_memory ON memory_revisions (memory_id, id);

-- Memories that existed before this migration get one 'imported' revision holding their
-- value at migration time (their earlier edits were never recorded).
INSERT INTO memory_revisions (memory_id, change, old_value, new_value, changed_at)
SELECT id, 'imported', NULL, value, updated_at FROM memories;
