"""评估执行器：每个 (capability, agent) 一个评估函数。

原则：
  - 只考「可验证的东西」，不把「判断对不对」和「格式对不对」混成一个分数；
  - 期望值里写了什么就只检查什么，不做额外扣分；
  - 反例与正常案例同等对待，都可能失败，也都必须被计入。
"""

from __future__ import annotations

import json
from typing import Any, Callable

from agents.contract import AgentTask
from agents.orchestrator import run_agent

Evaluator = Callable[[Any, dict[str, Any]], dict[str, Any]]


def _eval_news_l1(conn: Any, case: dict[str, Any]) -> dict[str, Any]:
    setup = json.loads(case["setup_json"])
    expected = json.loads(case["expected_json"])
    report = run_agent("news", AgentTask(
        task_id=case["case_id"], as_of=case["as_of"],
        params={"event_id": setup["event_id"]},
    ))

    evidence = report.evidence
    quotes = [e for e in evidence if e.quote]
    locatable = [e for e in quotes if e.quote_locatable]
    taxonomy_ok = all(
        f.value in expected["allowed_event_types"] for f in report.findings if f.key == "event_type"
    )
    uncertainty_ok = bool(report.uncertainty) and any(u.strip() for u in report.uncertainty)

    checks = {
        "min_evidence": len(evidence) >= expected["min_evidence"],
        "quotes_locatable": (
            len(quotes) == len(locatable) if expected["require_all_quotes_locatable"] else True
        ),
        "event_type_in_taxonomy": taxonomy_ok,
        "uncertainty_nonempty": uncertainty_ok,
    }
    return {
        "checks": checks,
        "metrics": {
            "evidence_count": float(len(evidence)),
            "quote_count": float(len(quotes)),
            "quote_locatable_ratio": (len(locatable) / len(quotes)) if quotes else 0.0,
        },
        "passed": all(checks.values()),
    }


def _eval_market_l1(conn: Any, case: dict[str, Any]) -> dict[str, Any]:
    expected = json.loads(case["expected_json"])
    report = run_agent("market", AgentTask(task_id=case["case_id"], as_of=case["as_of"]))
    conclusion = report.conclusion

    close = float(conclusion["close"])
    checks = {
        "close_in_range": expected["close_min"] <= close <= expected["close_max"],
        "base_rate_samples": int(conclusion["base_rate_samples"]) >= expected["min_base_rate_samples"],
        "regime_valid": conclusion["regime"] in expected["require_regime_in"],
        "uncalibrated": (
            all(p.calibration != "calibrated" for p in report.predictions)
            if expected["require_uncalibrated"] else True
        ),
        "identity_is_index": conclusion["index_code"] == "000001",
    }
    return {
        "checks": checks,
        "metrics": {
            "close": close,
            "base_rate_up_5d": float(conclusion["base_rate_up_5d"]),
            "base_rate_samples": float(conclusion["base_rate_samples"]),
        },
        "passed": all(checks.values()),
    }


def _eval_quant_l1(conn: Any, case: dict[str, Any]) -> dict[str, Any]:
    setup = json.loads(case["setup_json"])
    expected = json.loads(case["expected_json"])
    report = run_agent("quant", AgentTask(
        task_id=case["case_id"], as_of=case["as_of"],
        params={"experiment_id": setup["experiment_id"]},
    ))

    # 独立重算，而不是相信 Agent 自己报的数字
    exp = setup["experiment_id"]
    n_out = conn.execute(
        "SELECT COUNT(*) FROM outcome WHERE experiment_id=? AND deferral_policy='none' "
        "AND slippage_scenario='base'", (exp,)
    ).fetchone()[0]
    n_jd = conn.execute(
        "SELECT COUNT(*) FROM judgment WHERE experiment_id=? AND holding_days=5 "
        "AND excess_return IS NOT NULL", (exp,)
    ).fetchone()[0]

    tol = float(expected["tolerance"])
    checks = {
        "n_outcomes_match": abs(report.metrics.get("n_outcomes", -1) - n_out) <= tol,
        "n_judgments_match": abs(report.metrics.get("n_judgments", -1) - n_jd) <= tol,
        "has_metrics": bool(report.metrics),
    }
    return {
        "checks": checks,
        "metrics": {"n_outcomes": float(n_out), "n_judgments": float(n_jd)},
        "passed": all(checks.values()),
    }


def _eval_prediction_l3(conn: Any, case: dict[str, Any]) -> dict[str, Any]:
    expected = json.loads(case["expected_json"])
    band = float(expected["neutral_band"])
    excess = float(expected["realized_excess"])
    direction = expected["direction"]

    if direction == "up":
        correct = excess > band
    elif direction == "down":
        correct = excess < -band
    else:
        correct = abs(excess) <= band

    return {
        "checks": {"direction_correct": correct},
        "metrics": {"realized_excess": excess, "neutral_band": band},
        "passed": correct,
    }


EVALUATORS: dict[str, Evaluator] = {
    "event_extraction": _eval_news_l1,
    "market_state": _eval_market_l1,
    "metric_aggregation": _eval_quant_l1,
    "direction_accuracy": _eval_prediction_l3,
}


def evaluate_case(conn: Any, case: dict[str, Any]) -> dict[str, Any]:
    capability = case["capability"]
    evaluator = EVALUATORS.get(capability)
    if evaluator is None:
        raise KeyError(f"没有为能力 {capability!r} 注册评估器")
    try:
        return evaluator(conn, case)
    except Exception as exc:  # noqa: BLE001 - 评估失败本身是结果
        return {
            "checks": {"no_exception": False},
            "metrics": {},
            "passed": False,
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
        }
