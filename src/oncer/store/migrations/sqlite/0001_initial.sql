-- Initial ledger schema. Timestamps are fixed-width ISO-8601 UTC text; JSON columns are text.

CREATE TABLE oncer_actions (
    action_id       TEXT PRIMARY KEY NOT NULL,
    action_type     TEXT NOT NULL,
    connector       TEXT NOT NULL,
    business_keys   TEXT NOT NULL,
    payload_hash    TEXT NOT NULL,
    payload         TEXT,
    mode            TEXT NOT NULL CHECK (mode IN ('enforce', 'shadow')),
    status          TEXT NOT NULL CHECK (status IN ('PENDING', 'IN_FLIGHT', 'COMMITTED', 'FAILED', 'UNKNOWN')),
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    external_ref    TEXT,
    evidence        TEXT,
    shadow_findings TEXT,
    last_error      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    resolved_by     TEXT
) STRICT;

CREATE INDEX oncer_actions_status_idx ON oncer_actions (status);
CREATE INDEX oncer_actions_connector_idx ON oncer_actions (connector);
CREATE INDEX oncer_actions_created_at_idx ON oncer_actions (created_at);

-- Event types are validated in Python, so adding one never needs a migration.
CREATE TABLE oncer_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id TEXT NOT NULL REFERENCES oncer_actions (action_id),
    at        TEXT NOT NULL,
    type      TEXT NOT NULL,
    data      TEXT
) STRICT;

CREATE INDEX oncer_events_action_id_idx ON oncer_events (action_id, id);

CREATE TRIGGER oncer_events_no_update BEFORE UPDATE ON oncer_events
BEGIN
    SELECT RAISE(ABORT, 'oncer_events is append-only');
END;

CREATE TRIGGER oncer_events_no_delete BEFORE DELETE ON oncer_events
BEGIN
    SELECT RAISE(ABORT, 'oncer_events is append-only');
END;

-- An action's own lease is keyed by its action_id; shared resources use keys like 'account:x'.
CREATE TABLE oncer_leases (
    key        TEXT PRIMARY KEY NOT NULL,
    owner      TEXT NOT NULL,
    expires_at TEXT NOT NULL
) STRICT;

CREATE INDEX oncer_leases_expires_at_idx ON oncer_leases (expires_at);
