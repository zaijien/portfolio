from types import SimpleNamespace

import pytest

from scripts import run_joint_batch as batch
from scripts.run_joint_batch import BatchDraft, arm_inputs, derived_direction, validate


def test_three_arms_keep_labels_and_other_inputs_out():
    row = {
        "announcement": [{"id": "p1-x1", "text": "公开信息"}],
        "market": [{"id": "m1", "value": 0.02}],
        "label": "down", "event_id": "sealed",
    }
    assert set(arm_inputs(row, "announcement")) == {"announcement"}
    assert set(arm_inputs(row, "market")) == {"market"}
    assert set(arm_inputs(row, "joint")) == {"market", "announcement"}
    probability = dict(market_before="试验", announcement_effect="试验", rationale="试验",
                       p_up=0.5, p_flat=0.25, p_down=0.25,
                       uncertainty=["未知"], invalidation_conditions=["走势翻转"])
    only_market = BatchDraft(**probability, parents=["m1"])
    assert validate(only_market, arm_inputs(row, "market")) == []
    assert validate(only_market, arm_inputs(row, "joint"))
    both = BatchDraft(**probability, parents=["m1", "p1-x1"])
    assert validate(both, arm_inputs(row, "joint")) == []
    paragraph = BatchDraft(**{**probability, "uncertainty": "没有形成明确预期"}, parents=["m1"])
    assert paragraph.uncertainty == ["没有形成明确预期"]


def test_batch_direction_is_derived_without_guessing_when_tied():
    assert derived_direction({"up": 0.5, "flat": 0.2, "down": 0.3}) == "up"
    assert derived_direction({"up": 0.4, "flat": 0.2, "down": 0.4}) == "unknown"
    malformed = SimpleNamespace(parents=["m1"], p_up=0.6, p_flat=0.5, p_down=0.1,
                                uncertainty=["不明"], invalidation_conditions=["变化"])
    assert validate(malformed, {"market": [{"id": "m1"}]})


@pytest.mark.parametrize(("changes", "message"), [
    ({"cutoff_policy": "verified_minute_only"}, "评分口径"),
    ({"label_policy": batch.LEGACY_LABEL_POLICY}, "评分口径"),
    ({"rows": [{"event_id": "test", "evaluation_exit": "2025-06-09"}]}, "离场日期"),
])
def test_batch_rejects_an_incompatible_label_bundle_before_model_call(tmp_path, monkeypatch, changes, message):
    prefix = tmp_path / "joint"
    monkeypatch.setattr(batch, "PREFIX", prefix)
    monkeypatch.setattr(batch, "build_adapter", lambda *args: pytest.fail("labels must be validated first"))
    rows = [{"event_id": "test", "end": "2025-06-10"}]
    metadata = {"input_sha256": batch.fingerprint(rows), "cutoff_policy": batch.DEVELOPMENT_CUTOFF_POLICY,
                "label_policy": batch.H3_LABEL_POLICY}
    batch.write_once(prefix.with_suffix(".inputs.json"), {**metadata, "split": "development", "rows": rows})
    batch.write_once(prefix.with_suffix(".labels.json"), {
        **metadata, "rows": [{"event_id": "test", "evaluation_exit": "2025-06-10"}], **changes,
    })
    with pytest.raises(ValueError, match=message):
        batch.run()
