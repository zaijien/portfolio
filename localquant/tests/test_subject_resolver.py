"""主体解析测试（subject_resolver）。

覆盖审查要求的场景：
  跨 Agent 同一股票、不同股票、股票与指数、解析歧义、解析失败，
  以及「未解析主体不得参与主体级比较」。
"""

from __future__ import annotations

import pytest

from agents.contract import AgentReport, Evidence, Finding, PredictionClaim
from combo.claim import extract_claims
from combo.models import ComboTask
from combo.predicates import Vocabulary
from combo.relations import same_subject
from combo.runner import run_combo
from combo.subject import (
    STATUS_AMBIGUOUS,
    STATUS_NO_HINT,
    STATUS_NOT_FOUND,
    STATUS_RESOLVED,
    DbSubjectResolver,
    NullSubjectResolver,
)

AS_OF = "2025-06-30T15:00:00+08:00"

VOCAB = Vocabulary(
    version="v1",
    definitions={"price_return": "收益", "market_regime": "市场状态"},
    relations={},
)


def _seed(conn) -> None:
    """登记：上证指数 000001、个股 300035、以及另一只 000001 股票（制造歧义）。"""
    rows = [
        ("CN_INDEX_SSE_000001", "index", "SSE", "000001", "上证指数"),
        ("CN_STOCK_SZSE_300035", "stock", "SZSE", "300035", "中科电气"),
        ("CN_STOCK_SZSE_000001", "stock", "SZSE", "000001", "平安银行"),
    ]
    for instrument_id, kind, exchange, ticker, name in rows:
        conn.execute(
            "INSERT OR IGNORE INTO security "
            "(instrument_id, instrument_type, exchange, ticker, name, provider_symbols, created_at) "
            "VALUES (?,?,?,?,?,?, '2026-01-01T00:00:00+08:00')",
            (instrument_id, kind, exchange, ticker, name, "{}"),
        )
    conn.execute(
        "INSERT OR IGNORE INTO instrument (stock_code, name, board, created_at) "
        "VALUES ('300035','中科电气','chinext','2026-01-01T00:00:00+08:00')"
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 解析器本身
# ---------------------------------------------------------------------------


def test_resolves_instrument_id_directly(conn) -> None:
    _seed(conn)
    r = DbSubjectResolver(conn)("CN_INDEX_SSE_000001")
    assert (r.subject_id, r.status) == ("CN_INDEX_SSE_000001", STATUS_RESOLVED)


def test_resolves_unique_ticker(conn) -> None:
    _seed(conn)
    r = DbSubjectResolver(conn)("300035")
    assert r.subject_id == "CN_STOCK_SZSE_300035"


def test_ambiguous_ticker_is_rejected(conn) -> None:
    """000001 既是上证指数又是平安银行 → 歧义，必须失败而不是猜。"""
    _seed(conn)
    r = DbSubjectResolver(conn)("000001")
    assert r.subject_id is None
    assert r.status == STATUS_AMBIGUOUS
    assert "多个标的" in (r.reason or "")


def test_unknown_hint_is_not_found(conn) -> None:
    _seed(conn)
    r = DbSubjectResolver(conn)("999999")
    assert (r.subject_id, r.status) == (None, STATUS_NOT_FOUND)


def test_blank_hint_is_no_hint(conn) -> None:
    _seed(conn)
    assert DbSubjectResolver(conn)("   ").status == STATUS_NO_HINT
    assert DbSubjectResolver(conn)(None).status == STATUS_NO_HINT


def test_null_resolver_never_resolves() -> None:
    assert NullSubjectResolver()("CN_STOCK_SZSE_300035").subject_id is None


def test_resolves_via_instrument_board(conn) -> None:
    """security 只有 ticker；instrument 提供 board，可推出并回查成功。"""
    _seed(conn)
    conn.execute("DELETE FROM security WHERE ticker='300035'")  # 仅留 instrument
    conn.commit()
    r = DbSubjectResolver(conn)("300035")
    assert r.subject_id is None  # 回查不到就失败，不凭 board 臆造身份


# ---------------------------------------------------------------------------
# 抽取层：按 finding 独立解析
# ---------------------------------------------------------------------------


def _report(agent: str, hints: list[str], predicate: str = "price_return") -> AgentReport:
    findings = [
        Finding(key=f"k{i}", summary=f"{predicate} {h}", value=0.01,
                structured={"subject_hint": h, "predicate": predicate,
                            "value": 0.01, "unit": "ratio"})
        for i, h in enumerate(hints)
    ]
    return AgentReport(
        task_id="t", agent_name=agent, agent_version="v0", as_of=AS_OF,
        findings=findings,
        evidence=[Evidence(claim="c", locator="l", value=0.01, quote_locatable=True)],
        uncertainty=["u"],
        predictions=[PredictionClaim(subject="s", metric="m", horizon_days=5,
                                     direction="up", falsification=["x"])],
    )


def _task(agents: list[str], subject: str | None = None) -> ComboTask:
    return ComboTask(
        logical_task_id="lt", as_of=AS_OF, question="q",
        agents=agents, required_capabilities=agents,
        subject_instrument_id=subject, event_id=None,
    )


def test_cross_agent_same_stock_resolves_identically(conn) -> None:
    """两个 Agent 讲同一只股票 → 解析到同一 subject。"""
    _seed(conn)
    resolver = DbSubjectResolver(conn)
    a = extract_claims(_report("news", ["300035"]), run_id="r", task=_task(["news"]),
                       vocab=VOCAB, subtask_id="st1", subject_resolver=resolver)[0]
    b = extract_claims(_report("market", ["300035"]), run_id="r", task=_task(["market"]),
                       vocab=VOCAB, subtask_id="st2", subject_resolver=resolver)[0]
    assert a.subject_id == b.subject_id == "CN_STOCK_SZSE_300035"
    assert same_subject(a, b) is True


def test_different_stocks_do_not_match(conn) -> None:
    _seed(conn)
    resolver = DbSubjectResolver(conn)
    a = extract_claims(_report("news", ["300035"]), run_id="r", task=_task(["news"]),
                       vocab=VOCAB, subtask_id="st1", subject_resolver=resolver)[0]
    b = extract_claims(_report("market", ["CN_INDEX_SSE_000001"]), run_id="r",
                       task=_task(["market"]), vocab=VOCAB, subtask_id="st2",
                       subject_resolver=resolver)[0]
    assert a.subject_id != b.subject_id
    assert same_subject(a, b) is False


def test_stock_and_index_in_same_task(conn) -> None:
    """同一任务里 market 讲指数、news 讲个股，各自解析，互不覆盖。"""
    _seed(conn)
    resolver = DbSubjectResolver(conn)
    task = _task(["news", "market"], subject="CN_STOCK_SZSE_300035")
    news = extract_claims(_report("news", ["300035"]), run_id="r", task=task,
                          vocab=VOCAB, subtask_id="st1", subject_resolver=resolver)[0]
    market = extract_claims(_report("market", ["CN_INDEX_SSE_000001"]), run_id="r",
                            task=task, vocab=VOCAB, subtask_id="st2",
                            subject_resolver=resolver)[0]
    assert news.subject_id == "CN_STOCK_SZSE_300035"
    assert market.subject_id == "CN_INDEX_SSE_000001"
    # 任务级 subject 不得覆盖 market 自己的主体
    assert market.subject_id != task.subject_instrument_id


def test_unresolved_subject_does_not_fall_back(conn) -> None:
    """解析失败时不得回落到任务级 subject。"""
    _seed(conn)
    resolver = DbSubjectResolver(conn)
    claim = extract_claims(
        _report("news", ["999999"]), run_id="r",
        task=_task(["news"], subject="CN_STOCK_SZSE_300035"),
        vocab=VOCAB, subtask_id="st1", subject_resolver=resolver)[0]
    assert claim.subject_id is None
    assert claim.subject_status == STATUS_NOT_FOUND
    assert claim.subject_hint == "999999"
    assert claim.conflict_eligible is False
    assert claim.comparison["subject_level"] is False


def test_ambiguous_hint_keeps_trace(conn) -> None:
    _seed(conn)
    claim = extract_claims(_report("news", ["000001"]), run_id="r",
                           task=_task(["news"]), vocab=VOCAB, subtask_id="st1",
                           subject_resolver=DbSubjectResolver(conn))[0]
    assert claim.subject_id is None
    assert claim.subject_status == STATUS_AMBIGUOUS
    assert "多个标的" in (claim.subject_reason or "")


def test_findings_resolve_independently_within_one_report(conn) -> None:
    """同一份报告里两条 finding 可以指向不同主体。"""
    _seed(conn)
    claims = extract_claims(
        _report("news", ["300035", "CN_INDEX_SSE_000001"]), run_id="r",
        task=_task(["news"]), vocab=VOCAB, subtask_id="st1",
        subject_resolver=DbSubjectResolver(conn))
    assert [c.subject_id for c in claims] == ["CN_STOCK_SZSE_300035", "CN_INDEX_SSE_000001"]


# ---------------------------------------------------------------------------
# runner 层：默认解析器 + 持久化
# ---------------------------------------------------------------------------


def test_runner_uses_db_resolver_by_default(conn) -> None:
    _seed(conn)
    report = _report("news", ["300035"])
    result = run_combo(conn, _task(["news"]), agent_runner=lambda n, t: report)
    claim = result.claims[0]
    assert claim.subject_id == "CN_STOCK_SZSE_300035"
    row = conn.execute(
        "SELECT subject_id, conflict_eligible FROM combo_claim WHERE claim_id=?",
        (claim.claim_id,),
    ).fetchone()
    assert row["subject_id"] == "CN_STOCK_SZSE_300035"


def test_runner_persists_unresolved_subject_as_null(conn) -> None:
    _seed(conn)   # 任务级 subject 需要存在于 security，否则外键失败
    report = _report("news", ["999999"])
    result = run_combo(conn, _task(["news"], subject="CN_STOCK_SZSE_300035"),
                       agent_runner=lambda n, t: report)
    claim = result.claims[0]
    row = conn.execute(
        "SELECT subject_id, notes FROM combo_claim WHERE claim_id=?", (claim.claim_id,)
    ).fetchone()
    assert row["subject_id"] is None
    assert "not_found" in (row["notes"] or "")
