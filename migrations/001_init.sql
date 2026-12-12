-- Order intake agent: queue, attempts, results.
-- Written for PostgreSQL; app/store.py rewrites the few type names for SQLite.

CREATE TABLE IF NOT EXISTS jobs (
    id          BIGSERIAL PRIMARY KEY,
    message_id  TEXT NOT NULL UNIQUE,          -- idempotency key from the mail gateway
    payload     JSONB NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('queued','running','draft','escalated','dead_letter')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status_idx ON jobs (status, id);

-- One row per agent run, with the full trace (model calls, tool calls, tokens, cost).
CREATE TABLE IF NOT EXISTS attempts (
    id               BIGSERIAL PRIMARY KEY,
    job_id           BIGINT NOT NULL REFERENCES jobs(id),
    attempt          INTEGER NOT NULL,
    outcome          TEXT NOT NULL,
    reason_category  TEXT NOT NULL DEFAULT '',
    reason           TEXT NOT NULL DEFAULT '',
    model_calls      INTEGER NOT NULL,
    tool_calls       INTEGER NOT NULL,
    input_tokens     INTEGER NOT NULL,
    output_tokens    INTEGER NOT NULL,
    cost_usd         NUMERIC(12,6) NOT NULL,
    models_used      JSONB NOT NULL,
    latency_ms       INTEGER NOT NULL,
    trace            JSONB NOT NULL,
    created_at       TEXT NOT NULL
);

-- Draft sales orders waiting for a person to approve.
CREATE TABLE IF NOT EXISTS drafts (
    id               BIGSERIAL PRIMARY KEY,
    job_id           BIGINT NOT NULL REFERENCES jobs(id),
    customer_id      TEXT NOT NULL,
    customer_po_ref  TEXT NOT NULL,
    body             JSONB NOT NULL,
    warnings         JSONB NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('pending','approved','rejected')),
    erp_order_id     TEXT,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS drafts_po_idx ON drafts (customer_id, customer_po_ref);

-- Emails the agent (or the validator) decided a person must handle.
CREATE TABLE IF NOT EXISTS human_queue (
    id               BIGSERIAL PRIMARY KEY,
    job_id           BIGINT NOT NULL REFERENCES jobs(id),
    reason_category  TEXT NOT NULL,
    reason           TEXT NOT NULL,
    created_at       TEXT NOT NULL
);

-- Runs that failed for infrastructure reasons or hit a budget. Retry after a fix.
CREATE TABLE IF NOT EXISTS dead_letters (
    id          BIGSERIAL PRIMARY KEY,
    job_id      BIGINT NOT NULL REFERENCES jobs(id),
    reason      TEXT NOT NULL,
    trace       JSONB NOT NULL,
    created_at  TEXT NOT NULL,
    retried_at  TEXT
);
