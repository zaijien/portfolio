from datetime import date, timedelta

from strategies.boll_research import BollRules, boll_signals, run_boll
from strategies.weekly_research import Bar, ReplayData


def test_boll_uses_strict_band_thresholds_and_next_open():
    days = [(date(2025, 2, 3) + timedelta(days=i)).isoformat() for i in range(8)]
    bars = {day: Bar(price, price) for day, price in zip(days, [100, 100, 100, 94, 95, 101, 101, 101], strict=True)}
    data = ReplayData(days, {"603386": bars}, {}, [], [])
    rules = BollRules(period=3, deviations=1)
    signals, available, _ = boll_signals(days, bars, days[0], rules)
    assert available == 6
    assert days[2] not in signals
    assert signals[days[3]]["signal"] == "below_lower"
    assert signals[days[5]]["signal"] == "above_upper"
    result, _ = run_boll(data, days[0], rules, 100_000)
    assert [(order["date"], order["side"], order["status"]) for order in result["orders"]] == [
        (days[4], "buy", "simulated_fill"), (days[6], "sell", "simulated_fill"),
    ]
    assert result["equity"][-1]["shares"] == 0


def test_boll_resets_warmup_if_observed_session_is_missing():
    days = [(date(2025, 4, 7) + timedelta(days=i)).isoformat() for i in range(5)]
    bars = {day: Bar(10, 10) for day in days if day != days[2]}
    result, _ = run_boll(ReplayData(days, {"603386": bars}, {}, [], []), days[0],
                         BollRules(period=3), 100_000)
    assert result == {"status": "blocked", "reason": "研究期没有完成布林带预热的连续日线"}


def test_boll_future_bar_changes_do_not_change_prior_band_values():
    days = [(date(2025, 4, 7) + timedelta(days=i)).isoformat() for i in range(6)]
    bars = {day: Bar(price, price) for day, price in zip(days, [100, 100, 100, 94, 95, 101], strict=True)}
    rules = BollRules(period=3, deviations=1)
    past, _, _ = boll_signals(days, bars, days[0], rules)
    bars[days[-1]] = Bar(101, 103)
    changed, _, _ = boll_signals(days, bars, days[0], rules)
    assert past[days[3]] == changed[days[3]]
    assert {day: row for day, row in past.items() if day < days[-1]} == {
        day: row for day, row in changed.items() if day < days[-1]
    }
