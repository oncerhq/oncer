-- Shadow-mode problems that have no action ID (e.g. invalid business keys).
-- Holds no payload or message text: only the action type, issue and error class.
CREATE TABLE oncer_shadow_issues (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    action_type TEXT NOT NULL,
    connector   TEXT NOT NULL,
    issue       TEXT NOT NULL,
    error_type  TEXT
) STRICT;

CREATE INDEX oncer_shadow_issues_at_idx ON oncer_shadow_issues (at);
