"""Retrieve date-scoped security rosters and security identity evidence."""

from contextlib import contextmanager
from time import monotonic, sleep

from data_layer.sources.baostock_daily import daily_session
from data_layer.sources.baostock_results import read_complete_rows


@contextmanager
def history_session():
    import baostock

    with daily_session():
        last = None

        def read(query, **kwargs):
            nonlocal last
            if last is not None:
                sleep(max(0, 1 - (monotonic() - last)))
            last = monotonic()
            result = query(**kwargs)
            rows = read_complete_rows(result, "历史资料读取")
            if "day" in kwargs and result.day != kwargs["day"]:
                raise RuntimeError("BaoStock 历史名单响应日期与请求不一致")
            return rows

        yield (lambda day: read(baostock.query_all_stock, day=day),
               lambda code: read(baostock.query_stock_basic, code=code))
