-- Shadow-mode problems that have no action ID (e.g. invalid business keys).
-- Holds no payload or message text: only the action type, issue and error class.
CREATE TABLE oncer_shadow_issues (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at          timestamptz NOT NULL,
    action_type text NOT NULL,
    connector   text NOT NULL,
    issue       text NOT NULL,
    error_type  text
);

CREATE INDEX oncer_shadow_issues_at_idx ON oncer_shadow_issues (at);
