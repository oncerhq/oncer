-- Initial ledger schema, matching the SQLite one. JSON columns are jsonb.

CREATE TABLE oncer_actions (
    action_id       text PRIMARY KEY,
    action_type     text NOT NULL,
    connector       text NOT NULL,
    business_keys   jsonb NOT NULL,
    payload_hash    text NOT NULL,
    payload         jsonb,
    mode            text NOT NULL CHECK (mode IN ('enforce', 'shadow')),
    status          text NOT NULL CHECK (status IN ('PENDING', 'IN_FLIGHT', 'COMMITTED', 'FAILED', 'UNKNOWN')),
    attempts        integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    external_ref    text,
    evidence        jsonb,
    shadow_findings jsonb,
    last_error      text,
    created_at      timestamptz NOT NULL,
    updated_at      timestamptz NOT NULL,
    resolved_by     text
);

CREATE INDEX oncer_actions_status_idx ON oncer_actions (status);
CREATE INDEX oncer_actions_connector_idx ON oncer_actions (connector);
CREATE INDEX oncer_actions_created_at_idx ON oncer_actions (created_at);

-- Event types are validated in Python, so adding one never needs a migration.
CREATE TABLE oncer_events (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    action_id text NOT NULL REFERENCES oncer_actions (action_id),
    at        timestamptz NOT NULL,
    type      text NOT NULL,
    data      jsonb
);

CREATE INDEX oncer_events_action_id_idx ON oncer_events (action_id, id);

CREATE FUNCTION oncer_events_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'oncer_events is append-only';
END;
$$;

CREATE TRIGGER oncer_events_no_update_or_delete BEFORE UPDATE OR DELETE ON oncer_events
    FOR EACH ROW EXECUTE FUNCTION oncer_events_append_only();

CREATE TRIGGER oncer_events_no_truncate BEFORE TRUNCATE ON oncer_events
    FOR EACH STATEMENT EXECUTE FUNCTION oncer_events_append_only();

-- An action's own lease is keyed by its action_id; shared resources use 'res_' keys.
CREATE TABLE oncer_leases (
    key        text PRIMARY KEY,
    owner      text NOT NULL,
    expires_at timestamptz NOT NULL
);

CREATE INDEX oncer_leases_expires_at_idx ON oncer_leases (expires_at);
