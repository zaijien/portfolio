"""Independent, reproducible diagnostics for a predeclared return panel."""

from itertools import combinations
from math import e, isfinite, log, sqrt
from statistics import NormalDist, mean, stdev

import numpy as np
from pydantic import Field, model_validator

from store.timeutil import parse_ts
from strategies.all_a_evidence import Day, Record
from strategies.momentum_validation import Fold, Window


class TrialPlan(Record):
    hypothesis: str = Field(min_length=1, max_length=2000)
    failure_condition: str = Field(min_length=1, max_length=2000)
    comparison: str = Field(min_length=1, max_length=60)
    benchmark: str = Field(min_length=1, max_length=80)
    candidates: list[str] = Field(min_length=2, max_length=40)
    folds: list[Fold] = Field(min_length=1, max_length=12)
    holdout: Window | None = None
    embargo_sessions: int = Field(default=0, ge=0, le=60)
    block_sessions: int = Field(ge=2, le=60)
    min_blocks: int = Field(default=10, ge=5, le=100)
    bootstrap_draws: int = Field(default=2000, ge=199, le=10000)
    seed: int = Field(ge=0, le=2**32 - 1)
    alpha: float = Field(default=0.05, gt=0, le=0.2)
    selection_history_complete: bool = False
    neighbors: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def chronology(self):
        if len(set(self.candidates)) != len(self.candidates) or any(not value for value in self.candidates):
            raise ValueError("登记候选不能为空或重复")
        if any(key not in self.candidates or key in values or set(values) - set(self.candidates)
               for key, values in self.neighbors.items()):
            raise ValueError("邻域必须由已登记且不同的候选组成")
        windows = [fold.validation for fold in self.folds]
        if (any(left.end >= right.start for left, right in zip(windows, windows[1:]))
                or self.holdout and windows[-1].end >= self.holdout.start):
            raise ValueError("验证段和最终留出须按时间前移且互不重叠")
        return self


class Label(Record):
    id: str
    signal_day: Day
    observation_end: Day
    available_at: str

    @model_validator(mode="after")
    def chronology(self):
        if self.signal_day > self.observation_end or parse_ts(self.available_at).date().isoformat() < self.observation_end:
            raise ValueError("收益标签时点次序无效")
        return self


def split_labels(plan: TrialPlan, calendar: list[str], labels: list[Label]) -> list:
    if calendar != sorted(set(calendar)) or len({label.id for label in labels}) != len(labels):
        raise ValueError("交易日历或收益标签重复")
    if any(not calendar or fold.train.start < calendar[0] or fold.validation.end > calendar[-1] for fold in plan.folds):
        raise ValueError("登记窗口超出交易日历")
    embargoed = set()
    result = []
    for fold in plan.folds:
        retained, rejected = [], {}
        start = fold.validation.start
        for label in labels:
            if not fold.train.start <= label.signal_day <= fold.train.end:
                continue
            availability = parse_ts(label.available_at).date().isoformat()
            if label.observation_end >= start or availability >= start:
                rejected[label.id] = "label_crosses_validation_boundary"
            elif label.signal_day in embargoed:
                rejected[label.id] = "post_validation_embargo"
            else:
                retained.append(label.id)
        result.append({"validation_start": start, "retained": retained, "rejected": rejected})
        embargoed.update([day for day in calendar if day > fold.validation.end][:plan.embargo_sessions])
    return result


def _dsr(matrix, candidates):
    if matrix.shape[0] < 120 or len(candidates) < 3:
        return {"status": "insufficient_returns_or_trials"}
    centered = matrix - matrix.mean(axis=0)
    volatility = matrix.std(axis=0, ddof=1)
    if min(volatility) <= 1e-12:
        return {"status": "zero_variance_candidate"}
    draw = NormalDist()
    sharpe = matrix.mean(axis=0) / volatility
    n = len(candidates)
    gamma = 0.5772156649015329
    expected_best = stdev(sharpe) * ((1 - gamma) * draw.inv_cdf(1 - 1 / n) + gamma * draw.inv_cdf(1 - 1 / (n * e)))
    if expected_best <= 1e-12:
        return {"status": "insufficient_cross_trial_sharpe_dispersion"}
    result = {}
    for i, name in enumerate(candidates):
        centered_col = centered[:, i]
        left, right = centered_col[:-1], centered_col[1:]
        if (np.std(left) <= 1e-12 or np.std(right) <= 1e-12
                or abs(np.corrcoef(left, right)[0, 1]) > 0.2):
            result[name] = {"status": "serial_dependence_or_variance"}
            continue
        z = centered_col / np.sqrt(np.mean(centered_col**2))
        skew, kurtosis = np.mean(z**3), np.mean(z**4)
        observed = sharpe[i]
        correction = 1 - skew * observed + (kurtosis - 1) / 4 * observed**2
        result[name] = ({"status": "available", "daily_sharpe": float(observed),
                         "deflated_sharpe_probability": draw.cdf(float((observed - expected_best) *
                             sqrt((len(matrix) - 1) / correction)))}
                        if correction > 0 else {"status": "invalid_moment_correction"})
    return {"status": "diagnostic", "trial_count": n, "trial_count_basis": "declared_candidates_independent_trial_assumption",
            "null_max_daily_sharpe": expected_best, "candidates": result}


def _pbo(matrix):
    block_size = len(matrix) // 8
    if block_size < 20 or len(matrix.T) < 3:
        return {"status": "insufficient_returns_or_trials"}
    blocks = np.array_split(matrix, 8)
    below, logits = 0, []
    for train_ids in combinations(range(8), 4):
        train = np.concatenate([blocks[i] for i in train_ids])
        test = np.concatenate([blocks[i] for i in range(8) if i not in train_ids])
        train_std, test_std = train.std(axis=0, ddof=1), test.std(axis=0, ddof=1)
        if min(train_std) <= 1e-12 or min(test_std) <= 1e-12:
            return {"status": "zero_variance_candidate"}
        scores = train.mean(axis=0) / train_std
        selected = int(np.argmax(scores))
        test_scores = test.mean(axis=0) / test_std
        chosen = test_scores[selected]
        rank = float(sum(test_scores < chosen) + (sum(test_scores == chosen) + 1) / 2)
        relative = rank / (len(test_scores) + 1)
        logits.append(log(relative / (1 - relative)))
        below += relative <= 0.5
    return {"status": "diagnostic", "blocks": 8, "splits": len(logits), "probability": below / len(logits),
            "test_rank_log_odds": logits}


def audit_returns(plan: TrialPlan, series: dict, calendar: list[str]) -> dict:
    if calendar != sorted(set(calendar)):
        raise ValueError("交易日历须排序且无重复")
    if set(series) != set(plan.candidates):
        return {"status": "candidate_set_mismatch", "missing": sorted(set(plan.candidates) - series.keys()),
                "unexpected": sorted(series.keys() - set(plan.candidates))}
    dates = [[day for day in calendar if fold.validation.start <= day <= fold.validation.end] for fold in plan.folds]
    if any(not window or window[0] != fold.validation.start or window[-1] != fold.validation.end
           for window, fold in zip(dates, plan.folds, strict=True)):
        return {"status": "calendar_window_uncovered"}
    missing = {name: [day for window in dates for day in window
                      if day not in series[name] or not isinstance(series[name][day], (float, int))
                      or not isfinite(series[name][day])] for name in plan.candidates}
    if any(missing.values()):
        return {"status": "unqualified_returns", "missing": {name: values for name, values in missing.items() if values}}
    block_count = sum(len(window) // plan.block_sessions for window in dates)
    if block_count < plan.min_blocks or any(len(window) < 2 * plan.block_sessions for window in dates):
        return {"status": "insufficient_blocks", "non_overlapping_blocks": block_count}
    groups = [np.asarray([[series[name][day] for name in plan.candidates] for day in window], dtype=float)
              for window in dates]
    matrix = np.concatenate(groups)
    observed = matrix.mean(axis=0)
    rng = np.random.default_rng(plan.seed)
    offsets = np.arange(plan.block_sessions)
    total = np.zeros((plan.bootstrap_draws, len(plan.candidates)))
    for group in groups:
        size = len(group)
        required = (size + plan.block_sessions - 1) // plan.block_sessions
        # Batched indexing bounds memory for long, wide panels.
        for start in range(0, plan.bootstrap_draws, 64):
            stop = min(plan.bootstrap_draws, start + 64)
            starts = rng.integers(0, size - plan.block_sessions + 1, size=(stop - start, required, 1))
            indexes = (starts + offsets).reshape(stop - start, -1)[:, :size]
            total[start:stop] += group[indexes].sum(axis=1)
    means = total / len(matrix)
    null_max = (means - observed).max(axis=1)
    quantiles = np.quantile(means, [plan.alpha / 2, 1 - plan.alpha / 2], axis=0)
    per_candidate = {}
    for i, name in enumerate(plan.candidates):
        p = (1 + int(np.count_nonzero(null_max >= observed[i]))) / (1 + len(null_max))
        per_candidate[name] = {"daily_mean_excess": float(observed[i]), "pointwise_ci": quantiles[:, i].tolist(),
                               "family_adjusted_p": p, "passed": bool(observed[i] > 0 and p <= plan.alpha),
                               "window_means": [float(rows[:, i].mean()) for rows in groups]}
    neighbors = {name: {"tested": near, "positive": [other for other in near if per_candidate[other]["daily_mean_excess"] > 0]}
                 for name, near in plan.neighbors.items()}
    status = "unqualified_search_history"
    dsr = pbo = {"status": status}
    if plan.selection_history_complete:
        status = "passed" if any(row["passed"] for row in per_candidate.values()) else "failed"
        dsr = _dsr(matrix, plan.candidates) if len(groups) == 1 else {"status": "discontinuous_windows"}
        pbo = _pbo(matrix) if len(groups) == 1 else {"status": "discontinuous_windows"}
    return {"status": status, "observations": len(matrix), "non_overlapping_blocks": block_count,
            "candidates": per_candidate, "neighbors": neighbors, "dsr": dsr, "pbo": pbo}
