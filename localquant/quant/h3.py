"""H3：交易可行性基线。

首要问题不是「能不能赚钱」，而是：

    假设模型产生了一个买入信号，在真实 A 股规则下，这个信号有多大比例能变成可执行的买入？

三条不可违背的规则（H3 实验设计确认）：

1. **不顺延**。基准实验中目标时点买不到就记未成交，保留在分母里。
   允许无限顺延会把 T+1 的信号悄悄换成另一天的信号，等于换了策略。
2. **日线不等于成交**。只有日线时只能算「理论可执行率」；
   「实际成交可验证率」需要盘口或逐笔数据，本实验**不具备**，报告不得混称。
3. **不能做空的信号不进入买入分母**。A 股散户无法做空，
   direction=down 的信号没有对应可执行动作，单独统计而不是硬塞进买入侧。
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import statistics
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from data_layer.http import PoliteClient
from quant import costs, market, rules_trading, securities
from store import repo
from store.timeutil import iso_ts, now

NOTIONAL = 100_000.0
ENTRY_WINDOWS: tuple[str, ...] = ("T1_open", "T1_close", "T2_open", "T3_open")
HOLDING_DAYS: tuple[int, ...] = (1, 3, 5)
SLIPPAGE: tuple[str, ...] = ("low", "base", "high")
DEFERRAL: tuple[str, ...] = ("none", "one_day")
INDEX_CODE = market.INDEX_CODE


@dataclass(frozen=True)
class H3Config:
    entry_windows: tuple[str, ...] = ENTRY_WINDOWS
    holding_days: tuple[int, ...] = HOLDING_DAYS
    slippage: tuple[str, ...] = SLIPPAGE
    deferral: tuple[str, ...] = DEFERRAL
    notional: float = NOTIONAL
    commission_rate: float = costs.COMMISSION_RATE
    commission_min: float = costs.COMMISSION_MIN
    stamp_duty_after: float = costs.STAMP_DUTY_AFTER
    stamp_duty_before: float = costs.STAMP_DUTY_BEFORE
    stamp_duty_cut_date: str = costs.STAMP_DUTY_CUT_DATE
    transfer_fee_after: float = costs.TRANSFER_FEE_AFTER
    transfer_fee_before: float = costs.TRANSFER_FEE_BEFORE
    transfer_fee_unify_date: str = costs.TRANSFER_FEE_UNIFY_DATE
    slippage_low: float = costs.SLIPPAGE_SCENARIOS["low"]
    slippage_base: float = costs.SLIPPAGE_SCENARIOS["base"]
    slippage_high: float = costs.SLIPPAGE_SCENARIOS["high"]
    price_field_map: dict[str, str] = field(
        default_factory=lambda: {"T1_open": "open", "T1_close": "close",
                                 "T2_open": "open", "T3_open": "open"}
    )
    t1_rule: str = "买入当日不可卖出；退出日 = 成交日 + holding_days 个交易日"
    analysis_version: str = "v1"
    #: 弃权质量判定用：|超额收益| 不超过该阈值视为「确实没有方向性收益」。
    #: 必须在看结果之前定死（会进入 config_hash），不能事后调整。
    neutral_band: float = 0.01
    #: 行情口径版本。修复「指数被当成同名个股」之后必须提升此值，
    #: 否则旧实验的错误基准会被新结果覆盖，历史无法审计。
    market_data_revision: str = "index-000001-v1"

    def config_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    def config_hash(self) -> str:
        return hashlib.sha256(self.config_json().encode("utf-8")).hexdigest()[:16]


def _shift(cal: market.Calendar, day: str, offset: int) -> str | None:
    return cal.shift(day, offset)


def _bar(bars: pd.DataFrame, day: str) -> dict[str, float] | None:
    if bars.empty:
        return None
    hit = bars[bars["date"] == day]
    if hit.empty:
        return None
    row = hit.iloc[0]
    return {
        "open": float(row["open"]),
        "close": float(row["close"]),
        "high": float(row["high"]),
        "low": float(row["low"]),
        "volume": float(row["volume"]),
    }


def entry_bar_high(day: str, bars: pd.DataFrame) -> float:
    bar = _bar(bars, day)
    return bar["high"] if bar else float("nan")


def _prev_close(bars: pd.DataFrame, cal: market.Calendar, day: str) -> float | None:
    prev = cal.previous(day)
    while prev is not None:
        bar = _bar(bars, prev)
        if bar is not None:
            return bar["close"]
        prev = cal.previous(prev)
    return None


def simulate_one(
    *,
    pred: dict[str, Any],
    event: dict[str, Any],
    bars: pd.DataFrame,
    index_bars: pd.DataFrame,
    cal: market.Calendar,
    entry_window: str,
    holding_days: int,
    slippage: str,
    deferral: str,
    cfg: H3Config,
) -> dict[str, Any]:
    """模拟一条预测在一个窗口/持有期下的可执行性与收益。"""
    base = {
        "entry_window": entry_window,
        "holding_days": holding_days,
        "slippage_scenario": slippage,
        "deferral_policy": deferral,
        "status": "no_data",
        "status_reason": None,
        "entry_date": None,
        "entry_price": None,
        "exit_date": None,
        "exit_price": None,
        "gross_return": None,
        "net_return": None,
        "cost_total": None,
    }

    offset = {"T1_open": 1, "T1_close": 1, "T2_open": 2, "T3_open": 3}[entry_window]
    price_field = cfg.price_field_map[entry_window]

    # 统一入口：起点 = 事件日之后（严格晚于）的第一个交易日。
    # 不再用 cal.shift(publish, offset)——那会先跳到「当日或之后」再 +1，
    # 对周末/节假日锚点产生双重跳（见 WINDOW-AUDIT-001 C2）。
    from quant.windows import first_trading_day_after

    entry_base = first_trading_day_after(event["publish_date"], cal.dates)
    if entry_base is None:
        base["status_reason"] = "no_trading_day_after_publish"
        return base
    target = _shift(cal, entry_base, offset - 1)
    if target is None:
        base["status_reason"] = "no_trading_day_after_publish"
        return base

    pct = rules_trading.limit_pct(event["stock_code"], event.get("stock_name"))

    attempts = [target]
    if deferral == "one_day":
        nxt = _shift(cal, target, 1)
        if nxt is not None:
            attempts.append(nxt)

    entry_day = None
    entry_price = None
    reason = None
    for attempt_day in attempts:
        bar = _bar(bars, attempt_day)
        if bar is None or bar["volume"] <= 0:
            reason = "suspended_or_no_bar"
            continue
        prev = _prev_close(bars, cal, attempt_day)
        if prev is None:
            reason = "missing_prev_close"
            continue
        price = bar[price_field]
        blocked, why = rules_trading.cannot_buy_at(price, prev, pct)
        if blocked:
            reason = f"{why}_at_{price_field}"
            continue
        entry_day, entry_price, reason = attempt_day, price, None
        break

    if entry_day is None:
        base["status"] = "not_filled"
        base["status_reason"] = reason or "unknown"
        return base

    exit_day = _shift(cal, entry_day, holding_days)
    if exit_day is None:
        base["status"] = "not_filled"
        base["status_reason"] = "no_exit_day_available"
        base["entry_date"], base["entry_price"] = entry_day, entry_price
        base["status"] = "no_data"
        return base

    exit_bar = _bar(bars, exit_day)
    if exit_bar is None or exit_bar["volume"] <= 0:
        base.update({
            "status": "exit_blocked",
            "status_reason": "exit_suspended_or_no_bar",
            "entry_date": entry_day,
            "entry_price": entry_price,
            "exit_date": exit_day,
        })
        return base

    exit_prev = _prev_close(bars, cal, exit_day)
    exit_price = exit_bar["close"]
    if exit_prev is not None:
        blocked, why = rules_trading.cannot_sell_at(exit_price, exit_prev, pct)
        if blocked:
            base.update({
                "status": "exit_blocked",
                "status_reason": f"{why}_at_close",
                "entry_date": entry_day,
                "entry_price": entry_price,
                "exit_date": exit_day,
            })
            return base

    buy_price = costs.apply_slippage(entry_price, slippage, side="buy")
    sell_price = costs.apply_slippage(exit_price, slippage, side="sell")

    shares = int(cfg.notional // buy_price // 100 * 100)
    if shares <= 0:
        base.update({
            "status": "not_filled",
            "status_reason": "notional_too_small_for_one_lot",
            "entry_date": entry_day,
        })
        return base

    # 当日是否摸过涨停：若摸过但未封死（high == limit 而 close < limit），
    # 说明盘中开过板，成交是否成立无法用日线还原——这是「可验证性」的证据。
    entry_prev = _prev_close(bars, cal, entry_day)
    limit_touched = bool(
        entry_prev is not None
        and entry_bar_high(entry_day, bars) >= rules_trading.limit_up_price(entry_prev, pct) - 1e-9
    )

    buy_amount = shares * buy_price
    sell_amount = shares * sell_price
    fee = costs.compute(
        entry_date=entry_day, exit_date=exit_day,
        buy_amount=buy_amount, sell_amount=sell_amount,
    )
    net_pnl = sell_amount - fee.total - buy_amount
    net_return = net_pnl / buy_amount
    gross_return = (exit_price - entry_price) / entry_price

    benchmark = None
    idx_entry = _bar(index_bars, entry_day)
    idx_exit = _bar(index_bars, exit_day)
    if idx_entry and idx_exit and idx_entry["close"] > 0:
        benchmark = idx_exit["close"] / idx_entry["close"] - 1

    base.update({
        "status": "filled",
        "entry_date": entry_day,
        "entry_price": buy_price,
        "exit_date": exit_day,
        "exit_price": sell_price,
        "gross_return": gross_return,
        "net_return": net_return,
        "cost_total": fee.total,
        "benchmark_return": benchmark,
        "shares": shares,
        "limit_touched": limit_touched,
    })
    return base


def judgment_return(
    *, bars: pd.DataFrame, index_bars: pd.DataFrame, cal: market.Calendar,
    publish_date: str, holding_days: int,
) -> dict[str, Any] | None:
    """评价「判断」而非「执行」：忽略涨跌停与费用，只看事件后价格怎么走。

    flat/down 的事件也必须能评价——否则弃权质量与负向识别永远无法度量。
    """
    from quant.windows import first_trading_day_after

    entry_day = first_trading_day_after(publish_date, cal.dates)
    if entry_day is None:
        return None
    exit_day = _shift(cal, entry_day, holding_days)
    if exit_day is None:
        return None
    entry_bar = _bar(bars, entry_day)
    exit_bar = _bar(bars, exit_day)
    if not entry_bar or not exit_bar or entry_bar["open"] <= 0:
        return None
    stock_return = exit_bar["close"] / entry_bar["open"] - 1

    benchmark = None
    idx_entry = _bar(index_bars, entry_day)
    idx_exit = _bar(index_bars, exit_day)
    if idx_entry and idx_exit and idx_entry["close"] > 0:
        benchmark = idx_exit["close"] / idx_entry["close"] - 1

    return {
        "entry_date": entry_day,
        "exit_date": exit_day,
        "stock_return": stock_return,
        "benchmark_return": benchmark,
        "excess_return": (stock_return - benchmark) if benchmark is not None else None,
    }


def evaluate_judgments(
    predictions: list[dict[str, Any]],
    *,
    bars_by_code: dict[str, pd.DataFrame],
    index_bars: pd.DataFrame,
    cal: market.Calendar,
    neutral_band: float,
) -> dict[str, Any]:
    """按交易动作分组，评价方向判断的质量。

    三个维度与买入收益完全分开报告：
      1. 信号覆盖率：多少比例的事件给出了明确方向（非 unknown / 非 abstain）；
      2. 弃权质量：flat 的事件，事后是否真的缺乏方向性收益；
      3. 负向识别：down 的事件，事后是否真的跑输基准。
    """
    rows: list[dict[str, Any]] = []
    for pred in predictions:
        bars = bars_by_code.get(pred["stock_code"])
        if bars is None:
            continue
        for holding in (1, 3, 5):
            detail = judgment_return(
                bars=bars, index_bars=index_bars, cal=cal,
                publish_date=pred["publish_date"], holding_days=holding,
            )
            if detail is None:
                continue
            rows.append({
                "prediction_id": pred["prediction_id"],
                "event_id": pred["event_id"],
                "stock_code": pred["stock_code"],
                "action": pred["action"],
                "direction": pred["direction_effective"],
                "analysis_version": pred.get("analysis_version") or "v1",
                "holding_days": holding,
                **detail,
            })

    def band_stats(action: str, holding: int) -> dict[str, Any]:
        subset = [r for r in rows if r["action"] == action and r["holding_days"] == holding
                  and r["excess_return"] is not None]
        if not subset:
            return {"n": 0}
        excess = [r["excess_return"] for r in subset]
        inside = [e for e in excess if abs(e) <= neutral_band]
        return {
            "n": len(subset),
            "median_excess": statistics.median(excess),
            "mean_excess": statistics.mean(excess),
            "within_band": len(inside),
            "band_share": len(inside) / len(subset),
        }

    actions = sorted({r["action"] for r in rows})
    by_action = {
        f"{action}@{holding}": band_stats(action, holding)
        for action in actions for holding in (1, 3, 5)
    }

    coverage = {
        "n_total": len(predictions),
        "n_buy": sum(1 for p in predictions if p["action"] == "buy"),
        "n_watch": sum(1 for p in predictions if p["action"] == "watch"),
        "n_avoid": sum(1 for p in predictions if p["action"] == "avoid"),
        "n_abstain": sum(1 for p in predictions if p["action"] == "abstain"),
        "n_unknown_direction": sum(1 for p in predictions if p["direction_effective"] == "unknown"),
    }
    return {
        "rows": rows,
        "by_action": by_action,
        "coverage": coverage,
        "neutral_band": neutral_band,
    }


def persist_judgments(conn: sqlite3.Connection, experiment_id: str, judgments: dict[str, Any]) -> int:
    """把判断收益落库。

    这些行回答「判断事后对不对」，与 outcome（能不能执行、执行后赚多少）是两件事。
    必须分开存：否则「0 行 outcome」会被读成「没有收益记录」，
    而实际上收益算过，只是没有可执行的交易。
    """
    inserted = 0
    band = judgments.get("neutral_band", 0.01)
    for row in judgments.get("rows", []):
        judgment_id = f"jd-{row['prediction_id'][-8:]}-{experiment_id[-8:]}-{row['holding_days']}"
        excess = row.get("excess_return")
        within = None if excess is None else int(abs(excess) <= band)
        try:
            conn.execute(
                """
                INSERT INTO judgment (
                    judgment_id, experiment_id, prediction_id, event_id,
                    analysis_version, action, market_direction, holding_days,
                    entry_date, exit_date, stock_return, benchmark_return,
                    excess_return, neutral_band, within_band, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    judgment_id, experiment_id, row["prediction_id"], row["event_id"],
                    row.get("analysis_version", "v1"), row["action"], row["direction"],
                    row["holding_days"], row["entry_date"], row["exit_date"],
                    row["stock_return"], row.get("benchmark_return"), excess,
                    band, within, iso_ts(now()),
                ),
            )
            inserted += 1
        except sqlite3.IntegrityError:
            continue
    conn.commit()
    return inserted


def _date_range(publish_dates: list[str]) -> tuple[str, str]:
    earliest = min(publish_dates)
    latest = max(publish_dates)
    start = (date.fromisoformat(earliest) - timedelta(days=30)).isoformat()
    end = (date.fromisoformat(latest) + timedelta(days=45)).isoformat()
    return start, end


def run_h3(
    conn: sqlite3.Connection,
    client: PoliteClient,
    *,
    cfg: H3Config | None = None,
    analysis_version: str = "v1",
    verbose: bool = True,
    calendar_source=None,
) -> dict[str, Any]:
    cfg = replace(cfg or H3Config(), analysis_version=analysis_version)

    rows = conn.execute(
        """
        SELECT p.*, e.publish_date, e.stock_code, e.event_type
        FROM prediction p JOIN event e ON e.event_id = p.event_id
        WHERE p.analysis_version = ?
        ORDER BY e.publish_date
        """, (analysis_version,))
    all_predictions = [dict(r) for r in rows]
    if not all_predictions:
        raise RuntimeError(f"没有 analysis_version={analysis_version} 的预测记录")

    from quant.windows import is_formally_evaluable

    predictions = [p for p in all_predictions if is_formally_evaluable(p.get("window_status"))]
    excluded = [p for p in all_predictions if not is_formally_evaluable(p.get("window_status"))]
    if not predictions:
        reasons: dict[str, int] = {}
        for row in excluded:
            key = row.get("window_status") or "unknown"
            reasons[key] = reasons.get(key, 0) + 1
        raise RuntimeError(
            f"没有可正式评估的预测：窗口状态不满足 valid（分布 {reasons}）。"
            "历史记录为 unknown 时不会自动补成 valid。"
        )
    excluded_reasons: dict[str, int] = {}
    for row in excluded:
        key = row.get("window_status") or "unknown"
        excluded_reasons[key] = excluded_reasons.get(key, 0) + 1
    if excluded and verbose:
        print(f"    排除 {len(excluded)} 条窗口状态非 valid 的预测：{excluded_reasons}")

    # v2 用显式的 trading_action；v1 没有这个字段，按方向派生动作。
    # 这种派生必须显式写出来——否则 v1 与 v2 的动作口径不同却会被合并统计。
    def action_of(pred: dict[str, Any]) -> str:
        if pred.get("trading_action"):
            return pred["trading_action"]
        return {"up": "buy", "flat": "watch", "down": "avoid"}.get(pred["direction"], "abstain")

    for pred in predictions:
        pred["action"] = action_of(pred)
        pred["direction_effective"] = pred.get("market_direction") or pred["direction"]

    stock_names = {
        r["stock_code"]: r["name"]
        for r in conn.execute("SELECT stock_code, name FROM instrument")
    }

    start, end = _date_range([p["publish_date"] for p in predictions])
    index_security = securities.index_security(conn)

    # 统一日历来源（P1）：读本地缓存 + coverage manifest，不再自行向外部拉取。
    # fail closed：任何一项未验证都拒绝进入正式评估。
    if calendar_source is None:
        from quant.calendar_source import load_sources_for

        codes = sorted({p["stock_code"] for p in predictions})
        sources = load_sources_for(codes)
        unverified = {k: v for k, v in sources.items() if not v.verified}
        if unverified:
            detail = {
                name: (src.status, src.reason)
                for name, src in unverified.items()
            }
            raise RuntimeError(
                "交易日历未通过覆盖验证，拒绝生成正式评估结果（fail closed）："
                f"{detail}"
            )
        # 多市场时要求各市场日历一致，否则无法给出单一窗口口径
        calendars = {name: src.calendar for name, src in sources.items()}
        distinct = {tuple(cal.dates) for cal in calendars.values()}
        if len(distinct) > 1:
            raise RuntimeError(
                f"涉及的多个市场日历不一致，无法统一窗口口径：{sorted(calendars)}"
            )
        calendar_source = next(iter(sources.values()))
    if not calendar_source.verified:
        raise RuntimeError(
            f"交易日历未通过覆盖验证（{calendar_source.status}）：{calendar_source.reason}"
        )
    cal = calendar_source.calendar
    coverage = calendar_source.coverage
    if coverage is not None and coverage.manifest_version >= 4:
        from quant.windows import first_trading_day_after

        offsets = {"T1_open": 1, "T1_close": 1, "T2_open": 2, "T3_open": 3}
        execution_days = (
            max(offsets[window] for window in cfg.entry_windows)
            + int("one_day" in cfg.deferral) + max(cfg.holding_days)
        )
        for pred in predictions:
            anchor = pred["publish_date"]
            first = first_trading_day_after(anchor, cal.dates)
            previous = cal.previous(first) if first and pred["action"] == "buy" else None
            check_start = min(anchor, previous or anchor)
            horizon = max(6, execution_days if pred["action"] == "buy" else 0)
            check_end = cal.shift(first, horizon - 1) if first else None
            if check_end is None or coverage.verified_version(check_start, check_end, calendar_source.version) is None:
                raise RuntimeError(f"H3 评估跨出已核验的交易日范围: {pred['prediction_id']}")
    index_bars = market.cached_daily_security(
        conn, client, index_security, market.to_compact(start), market.to_compact(end)
    )
    if verbose:
        print(f"交易日历 {len(cal)} 天（{cal.dates[0]} ~ {cal.dates[-1]}）")

    bars_by_code: dict[str, pd.DataFrame] = {}
    for code in sorted({p["stock_code"] for p in predictions}):
        try:
            stock_security = securities.by_ticker(conn, code, instrument_type="stock")
        except KeyError:
            # 未登记身份时按板块补登记，仍走显式身份，不回退到「猜交易所」
            board = rules_trading.board_of(code)
            stock_security = securities.Security(
                instrument_id=securities.stock_instrument_id(board, code),
                instrument_type="stock",
                exchange="SSE" if board in ("sse_main", "star") else "SZSE",
                ticker=code,
                name=stock_names.get(code),
                provider_symbols={"eastmoney": market.secid(code)},
            )
            securities.log_instrument(conn, stock_security)
            conn.commit()
        bars_by_code[code] = market.cached_daily_security(
            conn, client, stock_security, market.to_compact(start), market.to_compact(end)
        )
        if verbose:
            print(f"  行情 {code}: {len(bars_by_code[code])} 根日线")

    signals = [p for p in predictions if p["action"] == "buy"]
    non_buy = [p for p in predictions if p["action"] != "buy"]

    experiment_id = f"h3-{cfg.config_hash()}"
    existing = conn.execute(
        "SELECT experiment_id FROM experiment WHERE experiment_id = ?", (experiment_id,)
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO experiment (
                experiment_id, experiment_type, data_version, model_version, prompt_hash,
                config_json, config_hash, sample_def_json, n_samples, n_effective, notes, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                experiment_id, "h3_executability", repo.snapshot_version(), None, None,
                cfg.config_json(), cfg.config_hash(),
                json.dumps({
                    "source": "prediction 表中 window_status='valid' 的预测",
                    "excluded": (
                        "window_status 非 valid（unknown/partial/unavailable）"
                        "不得进入正式评估；direction in (flat, down) 无可执行买入动作"
                    ),
                    "n_predictions": len(predictions),
                    "n_up": len(signals), "n_non_buy": len(non_buy),
                    "n_excluded_by_window": len(excluded),
                    "excluded_reasons": excluded_reasons,
                }, ensure_ascii=False),
                len(signals), None,
                "H3 交易可行性基线；不顺延为基准，单日顺延为敏感性",
                iso_ts(now()),
            ),
        )
        conn.commit()

    outcomes: list[dict[str, Any]] = []
    for pred in signals:
        event = {
            "event_id": pred["event_id"],
            "stock_code": pred["stock_code"],
            "stock_name": stock_names.get(pred["stock_code"]),
            "publish_date": pred["publish_date"],
        }
        bars = bars_by_code[pred["stock_code"]]
        for window in cfg.entry_windows:
            for holding in cfg.holding_days:
                for slip in cfg.slippage:
                    for defer in cfg.deferral:
                        result = simulate_one(
                            pred=pred, event=event, bars=bars, index_bars=index_bars,
                            cal=cal, entry_window=window, holding_days=holding,
                            slippage=slip, deferral=defer, cfg=cfg,
                        )
                        result["prediction_id"] = pred["prediction_id"]
                        outcomes.append(result)

    inserted = 0
    for item in outcomes:
        outcome_id = (
            f"oc-{item['prediction_id'][-8:]}-{item['entry_window']}-"
            f"{item['holding_days']}-{item['slippage_scenario']}-{item['deferral_policy']}"
        )
        try:
            conn.execute(
                """
                INSERT INTO outcome (
                    outcome_id, prediction_id, experiment_id, entry_window, holding_days,
                    slippage_scenario, deferral_policy, status, status_reason,
                    entry_date, entry_price, exit_date, exit_price, shares,
                    gross_return, net_return, cost_total, benchmark_return, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    outcome_id, item["prediction_id"], experiment_id,
                    item["entry_window"], item["holding_days"],
                    item["slippage_scenario"], item["deferral_policy"],
                    item["status"], item["status_reason"],
                    item.get("entry_date"), item.get("entry_price"),
                    item.get("exit_date"), item.get("exit_price"), item.get("shares"),
                    item.get("gross_return"), item.get("net_return"),
                    item.get("cost_total"), item.get("benchmark_return"),
                    iso_ts(now()),
                ),
            )
            inserted += 1
        except sqlite3.IntegrityError:
            continue
    conn.commit()

    judgments = evaluate_judgments(
        predictions,
        bars_by_code=bars_by_code,
        index_bars=index_bars,
        cal=cal,
        neutral_band=cfg.neutral_band,
    )
    persisted = persist_judgments(conn, experiment_id, judgments)

    return {
        "experiment_id": experiment_id,
        "config_hash": cfg.config_hash(),
        "n_predictions": len(predictions),
        "n_signals": len(signals),
        "n_non_buy": len(non_buy),
        "n_outcomes": len(outcomes),
        "n_inserted": inserted,
        "calendar": (cal.dates[0], cal.dates[-1], len(cal)),
        "calendar_source": {
            "market": calendar_source.market,
            "status": calendar_source.status,
            "version": calendar_source.version,
        },
        "outcomes": outcomes,
        "signals": signals,
        "non_buy": non_buy,
        "stock_names": stock_names,
        "judgments": judgments,
        "judgment_rows_persisted": persisted,
        "analysis_version": analysis_version,
    }
