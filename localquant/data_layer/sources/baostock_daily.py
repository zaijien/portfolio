"""Read BaoStock daily bars over its public client protocol."""

from contextlib import contextmanager
from datetime import date
import socket
import time
from threading import Lock

from data_layer.sources.baostock_results import read_complete_rows


_SESSION_LOCK = Lock()


@contextmanager
def daily_session():
    import baostock

    _SESSION_LOCK.acquire()
    original = socket.getdefaulttimeout()
    socket.setdefaulttimeout(12)
    logged_in = False
    last = 0.0
    try:
        login = baostock.login()
        if login.error_code != "0":
            raise RuntimeError(f"BaoStock 登录失败：{login.error_code} {login.error_msg}")
        logged_in = True

        def fetch(code: str, start: date, end: date) -> list[dict]:
            nonlocal last
            symbol = code if "." in code else f"sh.{code}"
            time.sleep(max(0, 1 - (time.monotonic() - last)))
            last = time.monotonic()
            fields = "date,code,open,high,low,close,preclose,volume,amount,tradestatus,pctChg"
            if symbol != "sh.000001":
                fields += ",isST"
            result = baostock.query_history_k_data_plus(
                symbol, fields, start_date=start.isoformat(), end_date=end.isoformat(),
                frequency="d", adjustflag="3",
            )
            return read_complete_rows(result, f"{code} 日线读取")

        yield fetch
    finally:
        try:
            if logged_in:
                baostock.logout()
        finally:
            socket.setdefaulttimeout(original)
            _SESSION_LOCK.release()
