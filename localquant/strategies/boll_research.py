"""Daily Bollinger Bands signals using the QBot sample's entry and exit conditions."""

from pydantic import BaseModel, ConfigDict, Field

from strategies.daily_research import daily_execution, observe_signals, run_daily


class BollRules(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    period: int = Field(default=13, ge=3, le=120)
    deviations: float = Field(default=2.0, ge=0.5, le=5)
    cash_fraction: float = Field(default=0.95, gt=0, le=1)


def boll_execution(code: str) -> dict:
    return daily_execution(code, "每个交易日收盘检查股价与布林带上下轨")


def boll_signals(days, bars, start, rules: BollRules):
    def configure(bt, close):
        bands = bt.ind.BollingerBands(close, period=rules.period, devfactor=rules.deviations)

        def read():
            value, lower, upper = close[0], bands.bot[0], bands.top[0]
            if value < lower or value > upper:
                return {"signal": "below_lower" if value < lower else "above_upper",
                        "close": value, "lower": lower, "upper": upper}
            return None

        return read

    return observe_signals(days, bars, start, rules.period, configure)


def run_boll(data, start: str, rules: BollRules, initial: float) -> tuple[dict, str]:
    code, = data.stocks
    signals, observed, version = boll_signals(data.days, data.stocks[code], start, rules)
    return run_daily(data, start, rules.cash_fraction, initial, signals, observed, buy_signal="below_lower",
                     warmup_reason="研究期没有完成布林带预热的连续日线"), version
