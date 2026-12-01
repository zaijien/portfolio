from datetime import date, timedelta

import pytest

from strategies import sma_research
from strategies.sma_research import SMARules, crossover_signals, run_sma
from strategies.weekly_research import Bar, ReplayData


def test_backtrader_crosses_and_resets_at_missing_session():
    days = [(date(2025, 2, 3) + timedelta(days=i)).isoformat() for i in range(9)]
    bars = {day: Bar(price, price) for day, price in zip(
        days, [100, 99, 98, 100, 102, 100, 98, 97, 96], strict=True,
    )}
    rules = SMARules(fast=2, slow=3)
    signals, sessions, _ = crossover_signals(days, bars, days[0], rules)
    assert [row["signal"] for row in signals.values()] == ["up", "down"]
    assert sessions == 6
    result, _ = run_sma(ReplayData(days, {"603386": bars}, {}, [], []), days[0], rules, 100_000)
    completed = [order for order in result["orders"] if order["status"] == "simulated_fill"]
    assert [order["side"] for order in completed] == ["buy", "sell"]
    assert [order["date"] for order in completed] == [days[days.index(day) + 1] for day in signals]
    assert result["equity"][-1]["shares"] == 0
    del bars[days[4]]
    partial, sessions, _ = crossover_signals(days, bars, days[0], rules)
    assert days[4] not in partial and days[5] not in partial
    assert sessions == 2
    with pytest.raises(ValueError, match="快线周期"):
        SMARules(fast=10, slow=10)


def test_sma_future_close_does_not_change_earlier_signals_or_fills():
    days = [(date(2025, 2, 3) + timedelta(days=i)).isoformat() for i in range(9)]
    bars = {day: Bar(price, price) for day, price in zip(
        days, [100, 99, 98, 100, 102, 100, 98, 97, 96], strict=True,
    )}
    modified = {**bars, days[-2]: Bar(97, 110), days[-1]: Bar(110, 112)}

    def run(rows):
        return run_sma(ReplayData(days, {"603386": rows}, {}, [], []), days[0],
                       SMARules(fast=2, slow=3), 100_000)[0]

    before, after = run(bars), run(modified)
    boundary = days[-2]
    for key, stamp in (("decisions", "as_of"), ("orders", "date"), ("equity", "date")):
        prefix = [row for row in before[key] if row[stamp][:10] < boundary]
        assert prefix
        assert prefix == [row for row in after[key] if row[stamp][:10] < boundary]


def test_next_verified_open_blocks_instead_of_sliding_and_keeps_last_signal(monkeypatch):
    days = ["2025-02-06", "2025-02-07", "2025-02-10", "2025-02-11", "2025-02-12", "2025-02-13"]
    bar = Bar(10, 10)
    tape = ReplayData(days, {"603386": {
        days[0]: bar, days[1]: Bar(11, 11), days[2]: bar, days[3]: bar, days[5]: bar,
    }}, {}, [], [])
    monkeypatch.setattr(sma_research, "crossover_signals", lambda *args: (
        {day: {"signal": "up", "fast_average": 10, "slow_average": 10}
         for day in (days[0], days[3], days[-1])}, 3, "test",
    ))
    result, _ = run_sma(tape, days[0], SMARules(), 100_000)
    assert [(row["date"], row["reason"]) for row in result["orders"]] == [
        (days[1], "limit_up"), (days[4], "missing_open_or_previous_close"),
    ]
    assert result["decisions"][-1]["action"] == "end_of_period"
    assert result["metrics"]["simulated_fills"] == 0
