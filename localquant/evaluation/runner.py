"""评估执行与汇总。"""

from __future__ import annotations

import json
import uuid
from typing import Any

from evaluation.evaluators import evaluate_case
from store.timeutil import iso_ts, now


def run_suite(conn: Any, suite_id: str, *, level: int | None = None) -> dict[str, Any]:
    sql = "SELECT * FROM eval_case WHERE suite_id = ?"
    params: list[Any] = [suite_id]
    if level is not None:
        sql += " AND level = ?"
        params.append(level)
    cases = [dict(r) for r in conn.execute(sql + " ORDER BY level, capability", params)]

    results: list[dict[str, Any]] = []
    for case in cases:
        outcome = evaluate_case(conn, case)
        record = {
            "result_id": f"er-{uuid.uuid4().hex[:12]}",
            "case_id": case["case_id"],
            "agent_name": case["agent_name"] or "system",
            "agent_version": "v0",
            "contract_version": "v0",
            "passed": 1 if outcome["passed"] else 0,
            "metrics_json": json.dumps(outcome.get("metrics", {}), ensure_ascii=False),
            "detail_json": json.dumps(
                {"checks": outcome.get("checks", {}), "error": outcome.get("error")},
                ensure_ascii=False,
            ),
            "created_at": iso_ts(now()),
        }
        conn.execute(
            "INSERT INTO eval_result (result_id, case_id, agent_name, agent_version, "
            "contract_version, passed, metrics_json, detail_json, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                record["result_id"], record["case_id"], record["agent_name"],
                record["agent_version"], record["contract_version"], record["passed"],
                record["metrics_json"], record["detail_json"], record["created_at"],
            ),
        )
        expected = json.loads(case["expected_json"])
        record.update({"direction": expected.get("direction")})
        record.update({
            "correctness_layer": case.get("correctness_layer"),
            "is_gate": case.get("is_gate", 1),
        })
        record.update({"capability": case["capability"], "level": case["level"],
                       "split": case["split"], "category": case["category"],
                       "is_counterexample": case["is_counterexample"],
                       "checks": outcome.get("checks", {}),
                       "error": outcome.get("error")})
        results.append(record)
    conn.commit()
    return {"suite_id": suite_id, "results": results, "n": len(results)}


def _group(rows: list[dict[str, Any]], key) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        value = key(row)
        if value is None:
            continue
        out.setdefault(str(value), []).append(row)
    return out


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    def rate(rows: list[dict[str, Any]]) -> float | None:
        if not rows:
            return None
        return sum(r["passed"] for r in rows) / len(rows)

    by_capability: dict[str, dict[str, Any]] = {}
    for row in results:
        key = row["capability"]
        bucket = by_capability.setdefault(key, {"rows": [], "by_split": {}, "counter": []})
        bucket["rows"].append(row)
        bucket["by_split"].setdefault(row["split"], []).append(row)
        if row["is_counterexample"]:
            bucket["counter"].append(row)

    return {
        "n": len(results),
        "overall_rate": rate(results),
        "by_capability": {
            key: {
                "n": len(bucket["rows"]),
                "pass_rate": rate(bucket["rows"]),
                "split_rates": {s: rate(rows) for s, rows in bucket["by_split"].items()},
                "counterexample_n": len(bucket["counter"]),
                "counterexample_rate": rate(bucket["counter"]),
            }
            for key, bucket in by_capability.items()
        },
        "by_layer": {
            layer: {
                "n": len(rows),
                "pass_rate": rate(rows),
                "is_gate": bool(rows[0].get("is_gate", 1)),
            }
            for layer, rows in _group(results, lambda r: r.get("correctness_layer")).items()
        },
        "by_direction": {
            d: {
                "n": len(rows),
                "pass_rate": rate(rows),
            }
            for d, rows in _group(results, lambda r: r.get("direction")).items()
        },
        "failures": [r for r in results if not r["passed"]],
    }
