-- Time-window event queries (shadow-report) without a full scan.
CREATE INDEX oncer_events_at_idx ON oncer_events (at);
