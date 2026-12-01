"""H3 撮合与费用规则测试。

这些测试保护的是「不会静默算错」：
涨跌停价、T+1 约束、不顺延、未成交保留、费用分段。
任何一项悄悄错了，H3 的报告都会看起来很专业但完全不可信。
"""

from __future__ import annotations

import pandas as pd
import pytest

from quant import costs, rules_trading
from quant.h3 import H3Config, simulate_one
from quant.market import Calendar

COLUMNS = ["date", "open", "close", "high", "low", "volume", "amount", "amplitude", "pct_chg", "change"]


def bars_from(rows: list[tuple[str, float, float, float, float]]) -> pd.DataFrame:
    """(date, open, close, high, low) → DataFrame，volume 固定为正。"""
    return pd.DataFrame(
        [
            {"date": d, "open": o, "close": c, "high": h, "low": l,
             "volume": 1_000_000.0, "amount": 1e7, "amplitude": 1.0, "pct_chg": 0.0, "change": 0.0}
            for d, o, c, h, l in rows
        ],
        columns=COLUMNS,
    )


CAL_DATES = [
    "2024-07-15", "2024-07-16", "2024-07-17", "2024-07-18", "2024-07-19",
    "2024-07-22", "2024-07-23", "2024-07-24", "2024-07-25", "2024-07-26",
]
CAL = Calendar(dates=CAL_DATES)

BASE_BARS = bars_from([
    ("2024-07-16", 9.8, 9.9, 10.0, 9.7),
    ("2024-07-17", 9.9, 10.0, 10.1, 9.8),
])
INDEX_BARS = bars_from([(d, 3000.0, 3000.0, 3010.0, 2990.0) for d in CAL_DATES])

PRED = {"prediction_id": "pred-1", "direction": "up", "p_up": 0.6}
EVENT = {"stock_code": "600000", "stock_name": "测试", "publish_date": "2024-07-17"}


def run_sim(bars: pd.DataFrame, **kw):
    params = dict(
        pred=PRED, event=EVENT, bars=bars, index_bars=INDEX_BARS, cal=CAL,
        entry_window="T1_open", holding_days=1, slippage="base", deferral="none",
        cfg=H3Config(),
    )
    params.update(kw)
    return simulate_one(**params)


# ---------------------------------------------------------------------------
# 涨跌停规则
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "name", "expected"),
    [
        ("600000", "浦发银行", 0.10),
        ("000001", "平安银行", 0.10),
        ("300750", "宁德时代", 0.20),
        ("688111", "金山办公", 0.20),
        ("600000", "*ST浦发", 0.05),
        # 创业板 ST 仍是 20%，5% 只适用于主板
        ("300001", "ST特锐", 0.20),
    ],
)
def test_limit_pct_by_board_and_status(code: str, name: str, expected: float) -> None:
    assert rules_trading.limit_pct(code, name) == pytest.approx(expected)


def test_limit_prices_round_half_up_to_two_decimals() -> None:
    assert rules_trading.limit_up_price(10.0, 0.10) == pytest.approx(11.00)
    assert rules_trading.limit_up_price(10.05, 0.10) == pytest.approx(11.06)  # 11.055 → 11.06
    assert rules_trading.limit_down_price(10.0, 0.10) == pytest.approx(9.00)


# ---------------------------------------------------------------------------
# 费用
# ---------------------------------------------------------------------------


def test_stamp_duty_switches_at_2023_08_28() -> None:
    assert costs.stamp_duty_rate("2023-08-25") == pytest.approx(0.001)
    assert costs.stamp_duty_rate("2023-08-28") == pytest.approx(0.0005)
    assert costs.stamp_duty_rate("2024-01-02") == pytest.approx(0.0005)


def test_transfer_fee_switches_at_2022_04_29() -> None:
    assert costs.transfer_fee_rate("2022-04-28") == pytest.approx(0.00002)
    assert costs.transfer_fee_rate("2022-04-29") == pytest.approx(0.00001)


def test_commission_has_minimum() -> None:
    assert costs.commission(1000.0) == pytest.approx(5.0)      # 万2.5 只有 0.25 元，触发最低收费
    assert costs.commission(100_000.0) == pytest.approx(25.0)


def test_round_trip_cost_components() -> None:
    fee = costs.compute(entry_date="2024-01-02", exit_date="2024-01-03",
                        buy_amount=100_000.0, sell_amount=100_000.0)
    assert fee.buy_commission == pytest.approx(25.0)
    assert fee.sell_commission == pytest.approx(25.0)
    assert fee.stamp_duty == pytest.approx(50.0)
    assert fee.buy_transfer == pytest.approx(1.0)
    assert fee.total == pytest.approx(102.0)


# ---------------------------------------------------------------------------
# 交易日历
# ---------------------------------------------------------------------------


def test_calendar_shift_lands_on_next_trading_day() -> None:
    # 2024-07-19 是周五，+1 应落到 07-22 周一
    assert CAL.shift("2024-07-19", 1) == "2024-07-22"


def test_calendar_handles_non_trading_publish_date() -> None:
    """周六发布的公告，T+1 是随后的第一个交易日，不得假设开盘前可用。"""
    assert CAL.shift("2024-07-20", 1) == "2024-07-23"


# ---------------------------------------------------------------------------
# 撮合
# ---------------------------------------------------------------------------


def test_normal_fill_and_t_plus_one_exit() -> None:
    bars = pd.concat([BASE_BARS, bars_from([
        ("2024-07-18", 10.2, 10.5, 10.6, 10.1),
        ("2024-07-19", 10.6, 10.8, 10.9, 10.5),
    ])])
    out = run_sim(bars)
    assert out["status"] == "filled"
    assert out["entry_date"] == "2024-07-18"
    assert out["exit_date"] == "2024-07-19"
    # 退出日必须晚于成交日（T+1 规则）
    assert out["exit_date"] > out["entry_date"]
    assert out["net_return"] < out["gross_return"]  # 费用必须让净收益变低


def test_limit_up_open_means_cannot_buy() -> None:
    bars = pd.concat([BASE_BARS, bars_from([("2024-07-18", 11.0, 11.0, 11.0, 11.0)])])
    out = run_sim(bars)
    assert out["status"] == "not_filled"
    assert out["status_reason"] == "limit_up_at_open"
    assert out["entry_price"] is None


def test_no_deferral_keeps_unfilled_in_denominator() -> None:
    """基准实验：买不到就是买不到，不顺延，信号仍然算在分母里。"""
    bars = pd.concat([BASE_BARS, bars_from([
        ("2024-07-18", 11.0, 11.0, 11.0, 11.0),
        ("2024-07-19", 10.3, 10.4, 10.5, 10.2),
    ])])
    out = run_sim(bars, deferral="none")
    assert out["status"] == "not_filled"


def test_one_day_deferral_can_fill_next_day() -> None:
    bars = pd.concat([BASE_BARS, bars_from([
        ("2024-07-18", 11.0, 11.0, 11.0, 11.0),
        ("2024-07-19", 10.3, 10.4, 10.5, 10.2),
        # 顺延后成交在 07-19，持有 1 日的退出日必须存在
        ("2024-07-22", 10.4, 10.6, 10.7, 10.3),
    ])])
    out = run_sim(bars, deferral="one_day")
    assert out["status"] == "filled"
    assert out["entry_date"] == "2024-07-19"


def test_suspended_stock_is_not_filled() -> None:
    bars = BASE_BARS  # 缺少 07-18 的 bar，等同停牌
    out = run_sim(bars)
    assert out["status"] == "not_filled"
    assert out["status_reason"] == "suspended_or_no_bar"


def test_limit_down_blocks_exit() -> None:
    bars = pd.concat([BASE_BARS, bars_from([
        ("2024-07-18", 10.2, 11.0, 11.0, 10.1),
        # 次日跌停（相对 11.0 的 10% 跌停价 9.90）
        ("2024-07-19", 9.90, 9.90, 9.90, 9.90),
    ])])
    out = run_sim(bars)
    assert out["status"] == "exit_blocked"
    assert out["status_reason"].startswith("limit_down")


def test_slippage_reduces_net_return() -> None:
    bars = pd.concat([BASE_BARS, bars_from([
        ("2024-07-18", 10.2, 10.5, 10.6, 10.1),
        ("2024-07-19", 10.6, 10.8, 10.9, 10.5),
    ])])
    low = run_sim(bars, slippage="low")
    high = run_sim(bars, slippage="high")
    assert low["net_return"] > high["net_return"]


# ---------------------------------------------------------------------------
# 指数与个股代码撞车（ADR-007）
# ---------------------------------------------------------------------------


def test_index_secid_differs_from_same_code_stock() -> None:
    """000001 既是上证指数也是平安银行，必须靠 secid 区分，不能靠代码前缀。"""
    from quant import market

    assert market.INDEX_CODE == "000001"
    assert market.INDEX_SECID == "1.000001"
    assert market.secid("000001") == "0.000001"
    assert market.INDEX_SECID != market.secid("000001")


def test_index_close_is_in_plausible_range() -> None:
    """指数收盘价必须在上证指数量级；如果取成个股（约 12 元）说明又撞车了。"""
    from pathlib import Path

    from quant import market

    cache = Path("data/raw/market")
    if not any(cache.glob("1_000001_*")):
        pytest.skip("缺少指数行情缓存")
    frames = sorted(cache.glob("1_000001_*"))
    frame = pd.read_parquet(frames[0])
    latest = float(frame["close"].astype(float).iloc[-1])
    assert latest > 1000, f"指数收盘价 {latest} 明显是个股量级，secid 又取错了"
