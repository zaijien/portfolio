from __future__ import annotations

from types import SimpleNamespace

import pytest

from scripts import prepare_h3_samples as samples


def test_cutoff_preserves_precision_and_validates_local_date():
    event = {"publish_date": "2025-06-11", "publish_time": "2025-06-11T10:12:00+00:00"}
    assert samples.cutoff_for_event({**event, "publish_time_precision": "minute"}) == (
        "2025-06-11T18:12:00+08:00"
    )
    assert samples.cutoff_for_event({**event, "publish_time_precision": "day"}) == (
        "2025-06-11T23:59:59+08:00"
    )
    assert samples.cutoff_for_event({**event, "publish_time_precision": "unknown"}) is None
    assert samples.cutoff_for_event({
        **event, "publish_time_precision": "minute", "publish_time": "2025-06-11T20:00:00+00:00",
    }) is None


def test_split_uses_both_purge_sides_and_outcome_end():
    days = [
        "2025-06-23", "2025-06-24", "2025-06-25", "2025-06-26", "2025-06-27", "2025-06-30",
        "2025-07-01", "2025-07-02", "2025-07-03", "2025-07-04", "2025-07-07", "2025-07-08",
    ]
    assert samples.sample_split("2025-06-23", "2025-06-30", days) == "development"
    assert samples.sample_split("2025-06-23", "2025-07-01", days) == "quarantine"
    assert samples.sample_split("2025-07-07", "2025-07-15", days) == "quarantine"
    assert samples.sample_split("2025-07-08", "2025-07-16", days) == "holdout"


def test_model_input_contains_only_text_and_refuses_changed_original(tmp_path, monkeypatch):
    monkeypatch.setattr(samples, "ANNOUNCEMENT_DIR", tmp_path)
    path = tmp_path / "original.pdf"
    path.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(samples, "extract", lambda path: SimpleNamespace(text="公告正文"))
    sample = {"raw_path": str(path), "pdf_sha256": samples._sha(path.read_bytes()),
              "text_sha256": samples._sha("公告正文".encode()), "evaluation_exit": "2025-07-01"}
    assert samples.load_announcement_input(sample) == "公告正文"
    path.write_bytes(b"%PDF-1.7")
    with pytest.raises(ValueError, match="指纹不符"):
        samples.load_announcement_input(sample)
