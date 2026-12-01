"""Backtrader crossover signals with LocalQuant's daily A-share fills."""

from pydantic import BaseModel, ConfigDict, Field, model_validator

from strategies.daily_research import daily_execution, observe_signals, run_daily


class SMARules(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    fast: int = Field(default=10, ge=2, le=119)
    slow: int = Field(default=30, ge=3, le=120)
    cash_fraction: float = Field(default=0.95, gt=0, le=1)

    @model_validator(mode="after")
    def ordered_periods(self):
        if self.fast >= self.slow:
            raise ValueError("快线周期须小于慢线周期")
        return self


def sma_execution(code: str) -> dict:
    return daily_execution(code, "每个交易日收盘检查均线交叉")


def crossover_signals(days, bars, start, rules: SMARules):
    def configure(bt, close):
        fast = bt.ind.SMA(close, period=rules.fast)
        slow = bt.ind.SMA(close, period=rules.slow)
        cross = bt.ind.CrossOver(fast, slow)

        def read():
            if cross[0]:
                return {"signal": "up" if cross[0] > 0 else "down",
                        "fast_average": fast[0], "slow_average": slow[0]}
            return None

        return read

    return observe_signals(days, bars, start, rules.slow + 1, configure)


def run_sma(data, start: str, rules: SMARules, initial: float) -> tuple[dict, str]:
    code, = data.stocks
    signals, observed, version = crossover_signals(data.days, data.stocks[code], start, rules)
    return run_daily(data, start, rules.cash_fraction, initial, signals, observed, buy_signal="up",
                     warmup_reason="研究期没有完成均线预热的连续日线"), version
