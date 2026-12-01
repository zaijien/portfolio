import json

import pytest

from scripts.import_research_sentiment import main
from strategies.research_sentiment import SentimentDataset, dataset_path, list_datasets, select_sentiment


def row(**overrides):
    return {"id": "a", "stock_code": "603386", "session": "2025-02-07",
            "available_at": "2025-02-07T15:30:00+08:00", "score": 0.5,
            "sector": "验证用板块", "source": "test://archive", **overrides}


def test_sentiment_dataset_checks_causality_and_provenance(tmp_path):
    with pytest.raises(ValueError, match="晚于对应交易日收盘"):
        SentimentDataset(name="fixture", mode="recorded_in_time",
                         rows=[row(available_at="2025-02-07T15:00:00+08:00")])
    with pytest.raises(ValueError, match="同一股票同一交易日"):
        SentimentDataset(name="fixture", mode="recorded_in_time", rows=[row(), row(id="duplicate")])
    with pytest.raises(ValueError, match="编号无效"):
        dataset_path(tmp_path, "../escape")


def test_sentiment_dataset_leaves_an_audit_trail_for_exclusions(tmp_path):
    rows = [row(), row(id="other", stock_code="600001"),
            row(id="outside", session="2025-02-09", available_at="2025-02-10T16:30:00+08:00"),
            row(id="late", session="2025-02-10", available_at="2025-02-11T16:30:00+08:00")]
    dataset_path(tmp_path, "fixture").write_text(
        json.dumps({"name": "fixture", "mode": "historically_reconstructed", "rows": rows}), encoding="utf-8",
    )
    signals, audit = select_sentiment(tmp_path, "fixture", ["603386", "600002"], ["2025-02-07", "2025-02-10"])
    assert [signal.id for signal in signals] == ["a"]
    assert audit["rows_by_stock"] == {"603386": 1, "600002": 0}
    assert audit["other_stocks"] == audit["outside_verified_sessions"] == audit["after_period"] == 1
    assert audit["mode"] == "historically_reconstructed" and len(audit["sha256"]) == 64


def test_import_fixes_dataset_version_and_lists_only_valid_entries(tmp_path):
    source = tmp_path / "source.json"
    source.write_text(json.dumps({"name": "验证样本", "mode": "recorded_in_time", "rows": [row()]}), encoding="utf-8")
    library = tmp_path / "library"
    args = ["first", str(source), "--directory", str(library)]
    assert main(args) == 0
    earlier = (library / "first.json").read_bytes()
    (library / "broken.json").write_text("{}", encoding="utf-8")
    assert list_datasets(library) == [{"id": "first", "name": "验证样本", "mode": "recorded_in_time"}]
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2
    assert (library / "first.json").read_bytes() == earlier
