"""Append-only workbench trial history and exclusive holdout consumption records."""

from collections import Counter
from contextlib import closing
import json
from pathlib import Path
from sqlite3 import IntegrityError

from store.db import connect
from store.timeutil import iso_ts, now
from strategies.action_ledger import fingerprint


SCHEMA = """
CREATE TABLE IF NOT EXISTS trial_event (
    seq INTEGER PRIMARY KEY,
    experiment TEXT NOT NULL,
    run TEXT NOT NULL,
    digest TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trial_event_experiment ON trial_event(experiment, seq);
CREATE TABLE IF NOT EXISTS holdout_event (
    seq INTEGER PRIMARY KEY,
    tape TEXT NOT NULL,
    registration TEXT NOT NULL,
    event TEXT NOT NULL,
    material TEXT UNIQUE,
    at TEXT NOT NULL,
    UNIQUE(tape, event)
);
CREATE TRIGGER IF NOT EXISTS trial_event_no_update BEFORE UPDATE ON trial_event
BEGIN SELECT RAISE(ABORT, 'trial history is append only'); END;
CREATE TRIGGER IF NOT EXISTS trial_event_no_delete BEFORE DELETE ON trial_event
BEGIN SELECT RAISE(ABORT, 'trial history is append only'); END;
CREATE TRIGGER IF NOT EXISTS holdout_event_no_update BEFORE UPDATE ON holdout_event
BEGIN SELECT RAISE(ABORT, 'holdout history is append only'); END;
CREATE TRIGGER IF NOT EXISTS holdout_event_no_delete BEFORE DELETE ON holdout_event
BEGIN SELECT RAISE(ABORT, 'holdout history is append only'); END;
"""


class TrialLedger:
    def __init__(self, path: Path):
        self.path = path

    def _writer(self):
        conn = connect(self.path)
        conn.executescript(SCHEMA)
        return conn

    def record(self, job: dict) -> None:
        if "experiment_id" not in job:
            return
        request = job["request"]
        payload = {
            "experiment_id": job["experiment_id"], "run_id": job["id"],
            "parent_id": request.get("parent_id"), "status": job["status"],
            "submitted_at": job["created_at"], "strategy_id": job.get("strategy_id"),
            "data_sha256": job.get("inputs_file_sha256"), "approved_at": job.get("approved_at"),
            "scope": {key: value for key, value in request.items() if key not in ("goal", "parent_id")},
            "rules": job.get("approved_rules"), "outcomes": job.get("trial_outcomes", {}),
            "reason": job.get("error"),
        }
        with closing(self._writer()) as conn, conn:
            conn.execute("INSERT INTO trial_event(experiment, run, digest, payload) VALUES (?, ?, ?, ?) "
                         "ON CONFLICT(digest) DO NOTHING",
                         (payload["experiment_id"], payload["run_id"], fingerprint(payload), json.dumps(payload, ensure_ascii=False)))

    def history(self, experiment: str, through: int | None = None) -> dict:
        if not self.path.is_file():
            raise FileNotFoundError
        with closing(connect(self.path, readonly=True)) as conn:
            records = conn.execute("SELECT seq, payload FROM trial_event WHERE experiment=? AND (? IS NULL OR seq<=?) ORDER BY seq",
                                   (experiment, through, through)).fetchall()
        if not records:
            raise FileNotFoundError
        events = [json.loads(row["payload"]) for row in records]
        runs = {row["run_id"]: row for row in events}
        completed_candidates = [
            fingerprint({"strategy": row["strategy_id"], "data": row["data_sha256"],
                         "scope": row["scope"], "arm": arm})
            for row in runs.values() if row["strategy_id"] and row["data_sha256"] for arm in row["outcomes"]
        ]
        return {"experiment_id": experiment, "through": records[-1]["seq"], "run_count": len(runs),
                "status_counts": dict(Counter(row["status"] for row in runs.values())),
                "reported_candidates": len(completed_candidates), "distinct_reported_candidates": len(set(completed_candidates)),
                "available_results": sum(status == "available" for row in runs.values() for status in row["outcomes"].values()),
                "repeat_reports": len(completed_candidates) - len(set(completed_candidates)),
                "runs": list(runs.values()), "events": events}

    def mark_holdout(self, tape: str, registration: str, event: str, material: str | None = None) -> None:
        stages = {"opening": None, "read": "opening", "published": "read"}
        previous = stages[event]
        with closing(self._writer()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if previous and not conn.execute(
                "SELECT 1 FROM holdout_event WHERE tape=? AND registration=? AND event=?",
                (tape, registration, previous),
            ).fetchone():
                raise ValueError("留出阶段与原登记不一致")
            try:
                conn.execute("INSERT INTO holdout_event(tape, registration, event, material, at) VALUES (?, ?, ?, ?, ?)",
                             (tape, registration, event, material, iso_ts(now())))
            except IntegrityError as exc:
                raise ValueError("留出包或同一证据已登记使用。可用独立复核入口复算原报告") from exc
