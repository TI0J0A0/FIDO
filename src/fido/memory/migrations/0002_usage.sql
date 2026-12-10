-- M1: usage accounting for (potentially) paid provider calls.
-- Money is stored as INTEGER micro-USD (1 USD = 1_000_000) to avoid float drift.
-- A row is written as 'reserved' BEFORE the provider call and committed, so a crash
-- mid-call still counts against the budget (fail closed).

CREATE TABLE usage_records (
    id                  TEXT PRIMARY KEY,
    request_id          TEXT NOT NULL,
    session_id          TEXT,
    provider            TEXT NOT NULL,
    model               TEXT NOT NULL,
    billable            INTEGER NOT NULL CHECK (billable IN (0, 1)),
    status              TEXT NOT NULL CHECK (status IN ('reserved', 'completed', 'failed')),
    created_at          TEXT NOT NULL,
    completed_at        TEXT,
    est_input_tokens    INTEGER NOT NULL CHECK (est_input_tokens >= 0),
    reserved_output_tokens INTEGER NOT NULL CHECK (reserved_output_tokens >= 0),
    reserved_micro_usd  INTEGER NOT NULL CHECK (reserved_micro_usd >= 0),
    input_tokens        INTEGER CHECK (input_tokens >= 0),
    output_tokens       INTEGER CHECK (output_tokens >= 0),
    cost_micro_usd      INTEGER CHECK (cost_micro_usd >= 0),
    cost_basis          TEXT CHECK (cost_basis IN ('reported_usage', 'reservation')),
    pricing_ref         TEXT
);

CREATE INDEX idx_usage_created_at ON usage_records (created_at);
