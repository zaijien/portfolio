import json

import pytest

from web import exp001_preflight
from web.strategy_jobs import JobConflict, ResearchJobs


def test_preflight_is_visible_and_preserves_a_blocked_receipt(tmp_path, monkeypatch):
    receipt = {"status": "data_blocked", "strategy_runs_started": 0, "missing_warmup_quotes": ["2025-03-21"]}
    monkeypatch.setattr(exp001_preflight, "inspect", lambda: receipt)
    jobs = ResearchJobs(tmp_path / "jobs", tmp_path / "unused.db")
    created = jobs.create_exp001_preflight()
    jobs.workers.shutdown(wait=True)
    job, = jobs.list()
    assert job["id"] == created["id"]
    assert job["status"] == "data_blocked"
    assert job["request"]["initial_cash"] is None
    assert jobs.exp001_preflight(job["id"]) == receipt
    assert jobs.trials.history(job["experiment_id"])["reported_candidates"] == 0
    archive = jobs.root / job["id"] / "exp001-preflight.json"
    archive.write_text(json.dumps({**receipt, "strategy_runs_started": 7}), encoding="utf-8")
    with pytest.raises(JobConflict, match="指纹"):
        jobs.exp001_preflight(job["id"])
