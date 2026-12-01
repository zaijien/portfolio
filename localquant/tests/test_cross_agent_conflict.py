"""跨 Agent 冲突识别测试。

审查要求验证的四类情况：
  1. 同主体 + 同指标 + 判断相反  → 识别为冲突
  2. 同主体 + 不同指标          → 不判冲突
  3. 不同主体 + 同指标          → 不判冲突
  4. 证据不足                   → 不强行给结论

前三条走提取 + 关系检测的完整链路（含 subject_resolver），
第四条验证 quant 在行情不足时不产出方向 claim。
"""

from __future__ import annotations

import pandas as pd
import pytest

from agents.contract import AgentReport, Evidence, Finding, PredictionClaim
from agents.quant_agent import build_report, direction_from_bars
from combo.claim import extract_claims
from combo.models import ComboTask
from combo.predicates import Vocabulary
from combo.relations import detect_conflicts
from combo.runner import run_combo
from combo.subject import DbSubjectResolver

AS_OF = "2025-06-30T15:00:00+08:00"

CAL = [
    "2025-06-16", "2025-06-17", "2025-06-18", "2025-06-19", "2025-06-20",
    "2025-06-23", "2025-06-24", "2025-06-25", "2025-06-26", "2025-06-27",
    "2025-06-30",
]

VOCAB = Vocabulary(
    version="v3",
    definitions={
        "market_direction": "事件后市场方向判断",
        "price_return": "区间价格收益",
        "event_type": "公告事件类型",
    },
    relations={},
)


def _seed(conn) -> None:
    for instrument_id, kind, exchange, ticker, name in [
        ("CN_STOCK_SZSE_300035", "stock", "SZSE", "300035", "中科电气"),
        ("CN_STOCK_SZSE_300071", "stock", "SZSE", "300071", "福石控股"),
        ("CN_INDEX_SSE_000001", "index", "SSE", "000001", "上证指数"),
    ]:
        conn.execute(
            "INSERT OR IGNORE INTO security "
            "(instrument_id, instrument_type, exchange, ticker, name, provider_symbols, created_at) "
            "VALUES (?,?,?,?,?,?, '2026-01-01T00:00:00+08:00')",
            (instrument_id, kind, exchange, ticker, name, "{}"),
        )
    conn.commit()


def _report(agent: str, *, hint: str, direction: str, predicate: str = "market_direction",
            window: str = "5d") -> AgentReport:
    tags = ["positive"] if direction == "up" else ["negative"] if direction == "down" else []
    return AgentReport(
        task_id=f"t-{agent}", agent_name=agent, agent_version="v0", as_of=AS_OF,
        findings=[Finding(
            key="direction", summary=f"{agent} 判断 {direction}", value=direction, tags=tags,
            structured={"subject_hint": hint, "predicate": predicate, "unit": "none",
                        "time_window": window, "measurement_basis": "test"},
        )],
        evidence=[Evidence(claim="依据", locator="l1", value=0.01, quote_locatable=True)],
        uncertainty=["u"],
        predictions=[PredictionClaim(subject="s", metric="m", horizon_days=5,
                                     direction="up", falsification=["x"])],
    )


def _extract(conn, reports: list[AgentReport], *, task_subject: str | None = None):
    resolver = DbSubjectResolver(conn)
    task = ComboTask(
        logical_task_id="lt", as_of=AS_OF, question="q",
        agents=[r.agent_name for r in reports], required_capabilities=[],
        subject_instrument_id=task_subject, event_id=None,
    )
    claims = []
    for index, report in enumerate(reports):
        claims.extend(extract_claims(
            report, run_id="r", task=task, vocab=VOCAB, subtask_id=f"st{index}",
            calendar=CAL, calendar_version="test", subject_resolver=resolver,
        ))
    return claims


# ---------------------------------------------------------------------------
# 1. 同主体 + 同指标 + 相反 → 冲突
# ---------------------------------------------------------------------------


def test_same_subject_same_metric_opposite_is_conflict(conn) -> None:
    _seed(conn)
    claims = _extract(conn, [
        _report("news", hint="300035", direction="down"),
        _report("quant", hint="CN_STOCK_SZSE_300035", direction="up"),
    ])
    assert {c.subject_id for c in claims} == {"CN_STOCK_SZSE_300035"}
    assert {c.predicate for c in claims} == {"market_direction"}
    assert claims[0].resolved_window == claims[1].resolved_window

    relations = detect_conflicts(claims, vocab=VOCAB)
    assert [r.kind for r in relations] == ["analysis_conflict"]
    assert relations[0].detail["polarity_a"] != relations[0].detail["polarity_b"]


def test_same_direction_is_not_conflict(conn) -> None:
    _seed(conn)
    claims = _extract(conn, [
        _report("news", hint="300035", direction="down"),
        _report("quant", hint="CN_STOCK_SZSE_300035", direction="down"),
    ])
    assert detect_conflicts(claims, vocab=VOCAB) == []


# ---------------------------------------------------------------------------
# 2. 同主体 + 不同指标 → 不冲突
# ---------------------------------------------------------------------------


def test_same_subject_different_metric_is_not_conflict(conn) -> None:
    _seed(conn)
    claims = _extract(conn, [
        _report("news", hint="300035", direction="down", predicate="market_direction"),
        _report("quant", hint="CN_STOCK_SZSE_300035", direction="up", predicate="event_type"),
    ])
    assert len({c.subject_id for c in claims}) == 1
    assert detect_conflicts(claims, vocab=VOCAB) == []


# ---------------------------------------------------------------------------
# 3. 不同主体 + 同指标 → 不冲突
# ---------------------------------------------------------------------------


def test_different_subject_same_metric_is_not_conflict(conn) -> None:
    _seed(conn)
    claims = _extract(conn, [
        _report("news", hint="300035", direction="down"),
        _report("quant", hint="CN_STOCK_SZSE_300071", direction="up"),
    ])
    assert len({c.subject_id for c in claims}) == 2
    assert detect_conflicts(claims, vocab=VOCAB) == []


def test_stock_vs_index_same_metric_is_not_conflict(conn) -> None:
    """个股与指数即使方向相反，也不是同一标的的分歧。"""
    _seed(conn)
    claims = _extract(conn, [
        _report("news", hint="300035", direction="down"),
        _report("market", hint="CN_INDEX_SSE_000001", direction="up"),
    ])
    assert detect_conflicts(claims, vocab=VOCAB) == []


# ---------------------------------------------------------------------------
# 4. 证据不足 → 不强行给结论
# ---------------------------------------------------------------------------


def test_quant_without_bars_emits_no_direction_claim(conn) -> None:
    _seed(conn)
    # 用普通 INSERT：OR IGNORE 会把 CHECK 违规静默吞掉，测试就变成假绿
    conn.execute(
        "INSERT INTO experiment "
        "(experiment_id, experiment_type, data_version, config_json, config_hash, "
        " sample_def_json, created_at) "
        "VALUES ('exp1', 'other', 'dv', '{}', 'h', '{}', '2026-01-01T00:00:00+08:00')"
    )
    conn.commit()

    report = build_report(conn, experiment_id="exp1", as_of=AS_OF,
                          subject_instrument_id="CN_STOCK_SZSE_300035", bars=None)
    keys = {f.key for f in report.findings}
    assert "quant_direction" not in keys
    assert any("无法判断方向" in m for m in report.missing_information)

    claims = extract_claims(report, run_id="r", task=ComboTask(
        logical_task_id="lt", as_of=AS_OF, question="q", agents=["quant"],
        required_capabilities=["quant"], subject_instrument_id="CN_STOCK_SZSE_300035"),
        vocab=VOCAB, subtask_id="st", calendar=CAL, calendar_version="test",
        subject_resolver=DbSubjectResolver(conn))
    assert all(c.predicate != "market_direction" for c in claims)


def test_direction_from_bars_requires_enough_history() -> None:
    short = pd.DataFrame({"close": [10.0, 10.5], "date": ["2025-06-27", "2025-06-30"]})
    assert direction_from_bars(short, 5) is None


def test_direction_from_bars_neutral_band() -> None:
    bars = pd.DataFrame({"close": [10.0, 10.0, 10.0, 10.0, 10.0, 10.05]})
    judged = direction_from_bars(bars, 5)
    assert judged is not None and judged["direction"] == "flat"


# ---------------------------------------------------------------------------
# 端到端：runner 产出冲突并落库
# ---------------------------------------------------------------------------


def test_runner_records_conflict_in_database(conn) -> None:
    from combo.calendar import load_calendar_from_cache
    from quant.calendar_source import DEFAULT_CACHE_DIR

    _seed(conn)
    calendar, calendar_version = load_calendar_from_cache(DEFAULT_CACHE_DIR)
    reports = {
        "news": _report("news", hint="CN_INDEX_SSE_000001", direction="down"),
        "quant": _report("quant", hint="CN_INDEX_SSE_000001", direction="up"),
    }
    result = run_combo(
        conn,
        ComboTask(logical_task_id="lt", as_of=AS_OF, question="q",
                  agents=["news", "quant"], required_capabilities=["news", "quant"]),
        agent_runner=lambda name, task: reports[name],
        calendar=calendar, calendar_version=calendar_version,
    )
    kinds = [r.kind for r in result.relations]
    assert kinds == ["analysis_conflict"]
    row = conn.execute(
        "SELECT COUNT(*) FROM combo_relation WHERE run_id=? AND kind='analysis_conflict'",
        (result.run_id,),
    ).fetchone()
    assert row[0] == 1
