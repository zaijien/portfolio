"""Score frozen H3-003 development probabilities against a walk-forward baseline."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from quant import h3, market
from quant.calendar_source import load_calendar_source
from scripts.prepare_h3_samples import DEVELOPMENT_CUTOFF_POLICY
from scripts.replay_sse_2025 import local_bars
from store.timeutil import parse_ts

DIRECTIONS = ("up", "flat", "down")
NEUTRAL_BAND = h3.H3Config().neutral_band
H3_LABEL_POLICY = "window_start_open_to_evaluation_exit_close"


def direction(return_: float) -> str:
    if return_ > NEUTRAL_BAND + 1e-12:
        return "up"
    if return_ < -NEUTRAL_BAND - 1e-12:
        return "down"
    return "flat"


def baseline_for(cutoff: str, labels: list[dict]) -> tuple[dict[str, float], int]:
    day = parse_ts(cutoff).date().isoformat()
    counts = Counter(row["label"] for row in labels if row["evaluation_exit"] < day)
    n = counts.total()
    return {key: (counts[key] + 1) / (n + len(DIRECTIONS)) for key in DIRECTIONS}, n


def brier(probabilities: dict[str, float], label: str) -> float:
    return sum((probabilities[key] - (key == label)) ** 2 for key in DIRECTIONS)


def load_labels(samples: list[dict]) -> tuple[list[dict], list[dict]]:
    source = load_calendar_source("SSE")
    if not source.verified:
        raise RuntimeError("上交所日历未通过核验")
    labels, excluded = [], []
    for sample in samples:
        entry, exit_ = sample["window_start"], sample["evaluation_exit"]
        metadata = {key: sample[key] for key in
                    ("event_id", "stock_code", "publish_date", "information_cutoff_at", "evaluation_exit")}
        if source.coverage.verified_version(sample["publish_date"], entry, source.version) != sample["calendar_version"]:
            excluded.append({**metadata, "reason": "calendar_version_changed"})
            continue
        if not source.coverage.verified_version(sample["publish_date"], exit_, source.version):
            excluded.append({**metadata, "reason": "evaluation_period_unverified"})
            continue
        bars, conflicts = local_bars(market.secid(sample["stock_code"]))
        prices = bars.set_index("date")
        if {entry, exit_} & conflicts:
            excluded.append({**metadata, "reason": "conflicting_bars"})
        elif entry not in prices.index or exit_ not in prices.index:
            excluded.append({**metadata, "reason": "missing_entry_or_exit_bar"})
        else:
            entry_open, exit_close = float(prices.at[entry, "open"]), float(prices.at[exit_, "close"])
            observed = exit_close / entry_open - 1
            labels.append({**metadata, "entry_date": entry, "entry_open": entry_open,
                           "exit_close": exit_close, "return": observed, "label": direction(observed)})
    return labels, excluded


def score(manifest_path: Path, report_path: Path) -> dict:
    manifest_bytes = manifest_path.read_bytes()
    model_bytes = report_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    model = json.loads(model_bytes)
    fingerprint = hashlib.sha256(manifest_bytes).hexdigest()
    if manifest.get("cutoff_policy", DEVELOPMENT_CUTOFF_POLICY) != DEVELOPMENT_CUTOFF_POLICY:
        raise ValueError("公告可用时间口径与 H3 开发集不匹配")
    if (model["manifest_sha256"] != fingerprint or model["split"] != "development"
            or model["schema"] != "ProbabilityDraftV4"):
        raise ValueError("模型结果与冻结开发集不匹配")
    samples = [sample for sample in manifest["model_inputs"] if sample["split"] == "development"]
    outputs = {row["event_id"]: row for row in model["rows"]}
    if len(outputs) != len(model["rows"]) or set(outputs) != {row["event_id"] for row in samples}:
        raise ValueError("模型结果必须覆盖且只覆盖冻结开发集")
    for sample in samples:
        output = outputs[sample["event_id"]]
        if (output["information_cutoff_at"] != sample["information_cutoff_at"]
                or output["text_sha256"] != sample["text_sha256"]):
            raise ValueError("模型输出与样本时间或正文不一致")

    labels, excluded = load_labels(samples)
    scored = []
    for row in labels:
        output = outputs[row["event_id"]]
        if output["status"] != "passed":
            excluded.append({"event_id": row["event_id"], "reason": "model_output_unusable"})
            continue
        raw = {key: output["output"][f"p_{key}"] for key in DIRECTIONS}
        total = sum(raw.values())
        probabilities = {key: value / total for key, value in raw.items()}
        baseline, count = baseline_for(row["information_cutoff_at"], labels)
        scored.append({
            **row, "original_probabilities": raw, "model_probabilities": probabilities,
            "baseline_probabilities": baseline, "baseline_observations": count,
            "model_brier": brier(probabilities, row["label"]), "baseline_brier": brier(baseline, row["label"]),
        })
    if not scored:
        raise RuntimeError("没有可用的开发集评分样本")
    model_score = sum(row["model_brier"] for row in scored) / len(scored)
    baseline_score = sum(row["baseline_brier"] for row in scored) / len(scored)
    return {
        "manifest_sha256": fingerprint, "model_results_sha256": hashlib.sha256(model_bytes).hexdigest(),
        "model_id": model["model_id"], "prompt_hash": model["prompt_hash"],
        "split": "development", "neutral_band": NEUTRAL_BAND, "planned": len(samples),
        "cutoff_policy": DEVELOPMENT_CUTOFF_POLICY, "label_policy": H3_LABEL_POLICY,
        "scored": len(scored), "model_brier": model_score, "baseline_brier": baseline_score,
        "model_minus_baseline": model_score - baseline_score,
        "development_gate": "passed" if model_score < baseline_score else "stopped",
        "labels": dict(Counter(row["label"] for row in scored)), "rows": scored, "excluded": excluded,
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("manifest", type=Path)
    cli.add_argument("model_results", type=Path)
    args = cli.parse_args()
    print(json.dumps(score(args.manifest, args.model_results), ensure_ascii=False, indent=2))
