-- M2: slow-changing interest weights (separate from transient mood/energy).
-- `weight` is the value at `updated_at`; the current weight is computed lazily with
-- exponential decay, so restarts and long absences never double-count.

CREATE TABLE interests (
    topic                 TEXT PRIMARY KEY,
    weight                REAL NOT NULL CHECK (weight >= 0),
    updated_at            TEXT NOT NULL,
    first_seen_at         TEXT NOT NULL,
    conversation_sessions INTEGER NOT NULL DEFAULT 0 CHECK (conversation_sessions >= 0),
    discoveries           INTEGER NOT NULL DEFAULT 0 CHECK (discoveries >= 0),
    last_session_id       TEXT,
    provenance            TEXT NOT NULL
);
