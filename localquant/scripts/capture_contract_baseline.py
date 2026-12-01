"""采集契约 v0 的序列化与 Claim 提取基线（C3 / C4 的前提）。

必须在修改 agents/contract.py **之前**运行，产物提交到
tests/fixtures/contract_v0_baseline.json。

基线包含两部分：
  serialization：AgentReport.model_dump_json() 的原始字符串（逐字节比较用）
  claims：extract_claims 的结构化快照（去掉随机 claim_id）
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents.contract import AgentReport, Evidence, Finding, PredictionClaim  # noqa: E402
from combo.claim import extract_claims  # noqa: E402
from combo.models import ComboTask  # noqa: E402
from combo.predicates import Vocabulary  # noqa: E402

OUT = ROOT / "tests" / "fixtures" / "contract_v0_baseline.json"

AS_OF = "2025-06-30T15:00:00+08:00"

FIXED_VOCAB = Vocabulary(
    version="v1",
    definitions={
        "price_return": "区间价格收益",
        "volume_ratio": "成交量相对倍数",
        "contract_amount": "合同/订单金额",
        "revenue_impact": "对营业收入的实质影响",
        "market_regime": "市场状态",
        "expectation_gap": "预期差",
        "revenue_share": "占营业收入比例",
    },
    relations={
        ("contract_amount", "revenue_impact"): "layered",
        ("contract_amount", "revenue_share"): "layered",
        ("expectation_gap", "market_regime"): "layered",
        ("market_regime", "price_return"): "layered",
        ("price_return", "volume_ratio"): "unrelated",
    },
)

TASK = ComboTask(
    logical_task_id="lt-baseline",
    as_of=AS_OF,
    question="基线任务",
    agents=["news"],
    required_capabilities=["news"],
    event_id=None,
    subject_instrument_id="CN_STOCK_SZSE_300035",
)


def _prediction(direction: str = "up") -> PredictionClaim:
    return PredictionClaim(
        subject="CN_STOCK_SZSE_300035",
        metric="up_5d",
        horizon_days=5,
        direction=direction,
        calibration="uncalibrated",
        falsification=["若 5 日收益 <= 0 则错误"],
    )


def _reports() -> dict[str, AgentReport]:
    minimal = AgentReport(
        task_id="t-min",
        agent_name="market",
        agent_version="v0",
        agent_kind="analyst",
        as_of=AS_OF,
        findings=[Finding(key="price_return", summary="5 日收益 5%", value=0.05)],
        evidence=[Evidence(claim="收益", locator="k1", value=0.05)],
        uncertainty=["样本不足"],
        predictions=[_prediction()],
    )

    multi = AgentReport(
        task_id="t-multi",
        agent_name="news",
        agent_version="v0",
        agent_kind="analyst",
        as_of=AS_OF,
        data_versions=["dv-1"],
        skill_versions=["skill-1"],
        findings=[
            Finding(key="contract_amount", summary="合同金额 10 亿", value=1.0e9),
            Finding(key="unknown_key", summary="词表外字段", value=1.0),
            Finding(key="market_regime", summary="风险偏好下降", value="risk_off", tags=["negative"]),
        ],
        evidence=[
            Evidence(claim="公告", locator="第 1 页", quote="合同金额 10 亿元",
                     source_url="https://example.com/a", publish_date="2024-07-10",
                     quote_locatable=True),
            Evidence(claim="行情", locator="kline", value=0.32),
        ],
        uncertainty=["公告未披露对手方"],
        missing_information=["对手方信息"],
        conclusion={"event_type": "contract"},
        predictions=[_prediction()],
    )

    evaluator = AgentReport(
        task_id="t-eval",
        agent_name="quant",
        agent_version="v0",
        agent_kind="evaluator",
        as_of=AS_OF,
        findings=[Finding(key="volume_ratio", summary="量比 1.8", value=1.8)],
        evidence=[Evidence(claim="量比", locator="f1", value=1.8)],
        uncertainty=["未复权"],
        metrics={"sharpe": 0.4},
        predictions=[],
    )

    return {"minimal": minimal, "multi": multi, "evaluator": evaluator}


def _claims(report: AgentReport) -> list[dict]:
    claims = extract_claims(
        report, run_id="run-baseline", task=TASK, vocab=FIXED_VOCAB, subtask_id="st-baseline"
    )
    snapshot = []
    for claim in claims:
        data = asdict(claim)
        data.pop("claim_id", None)          # uuid 随机，不能进基线
        data["parents"] = list(data["parents"])
        data["evidence"] = [asdict(ref) for ref in claim.evidence]
        snapshot.append(data)
    return snapshot


def main() -> int:
    reports = _reports()

    # 真实报告（若数据库里有），一并纳入基线
    db_reports: dict[str, AgentReport] = {}
    db_path = ROOT / "database" / "research.db"
    if db_path.exists():
        import sqlite3

        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT run_id, agent_name, report_json FROM combo_subtask "
                "WHERE report_json IS NOT NULL ORDER BY run_id, agent_name LIMIT 5"
            ).fetchall()
        finally:
            conn.close()
        for run_id, agent_name, payload in rows:
            try:
                db_reports[f"db_{run_id}_{agent_name}"] = AgentReport.model_validate_json(payload)
            except Exception:
                continue

    all_reports = {**reports, **db_reports}
    baseline = {
        "contract_version": "v0",
        "serialization": {name: r.model_dump_json() for name, r in all_reports.items()},
        "claims": {name: _claims(r) for name, r in all_reports.items()},
    }

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(baseline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"基线已写入 {OUT}")
    print(f"  报告 {len(all_reports)} 份（含真实报告 {len(db_reports)} 份）")
    print(f"  claims 共 {sum(len(v) for v in baseline['claims'].values())} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
