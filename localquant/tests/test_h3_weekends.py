import pandas as pd

from quant.h3 import judgment_return
from quant.market import Calendar


def test_weekend_announcement_enters_on_first_following_session():
    calendar = Calendar(["2025-06-06", "2025-06-09", "2025-06-10", "2025-06-11"])
    bars = pd.DataFrame([{"date": day, "open": 10.0, "close": 10.0, "high": 10.0,
                          "low": 10.0, "volume": 100} for day in calendar.dates])
    for published in ("2025-06-06", "2025-06-07"):
        result = judgment_return(bars=bars, index_bars=bars, cal=calendar, publish_date=published, holding_days=1)
        assert (result["entry_date"], result["exit_date"]) == ("2025-06-09", "2025-06-10")
