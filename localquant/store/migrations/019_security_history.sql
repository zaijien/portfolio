CREATE TABLE security_history_evidence (
    sha256 TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('daily_roster', 'security_basic', 'daily_quotes', 'lifecycle')),
    subject TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX security_history_lookup ON security_history_evidence(kind, subject, captured_at);
CREATE TRIGGER security_history_no_update BEFORE UPDATE ON security_history_evidence
BEGIN SELECT RAISE(ABORT, 'security history is append-only'); END;
CREATE TRIGGER security_history_no_delete BEFORE DELETE ON security_history_evidence
BEGIN SELECT RAISE(ABORT, 'security history is append-only'); END;
