-- 0001_initial: FIDO v0.0.1 (Birth) schema.
-- All timestamps are ISO-8601 UTC strings. IDs are opaque text.

CREATE TABLE sessions (
    id          TEXT PRIMARY KEY,
    provider    TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    ended_at    TEXT
);

-- Working-context transcript. Bounded by FIDO_MAX_STORED_MESSAGES (oldest pruned).
CREATE TABLE messages (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    id          TEXT NOT NULL UNIQUE,
    session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role        TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content     TEXT NOT NULL,
    simulated   INTEGER NOT NULL CHECK (simulated IN (0, 1)),
    created_at  TEXT NOT NULL
);
CREATE INDEX idx_messages_session_seq ON messages(session_id, seq);

-- Semantic memory. In M0 only the owner writes here ('owner_explicit').
-- 'model_suggestion' is reserved for M2 and is never returned by active retrieval.
CREATE TABLE memories (
    id          TEXT PRIMARY KEY,
    key         TEXT NOT NULL UNIQUE,
    value       TEXT NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('owner_explicit', 'model_suggestion')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Single-row current personality + operational state (JSON of CoreState).
CREATE TABLE personality_state (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    state_json    TEXT NOT NULL,
    rule_version  TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

-- Append-only audit log of applied events. PRIMARY KEY on event_id = idempotency.
CREATE TABLE events (
    event_id      TEXT PRIMARY KEY,
    type          TEXT NOT NULL,
    source        TEXT NOT NULL,
    occurred_at   TEXT NOT NULL,
    processed_at  TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    reason        TEXT NOT NULL,
    rule_version  TEXT NOT NULL,
    before_json   TEXT,
    after_json    TEXT NOT NULL
);
