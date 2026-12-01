"""Read date-scoped counts displayed by the BSE public daily statistics page."""

from hashlib import sha256
import json
import re

from store.timeutil import iso_ts, now

PAGE = "https://www.bse.cn/static/statisticdata.html"
API = "https://www.bse.cn/marketStatController/dailyReport.do"
CALLBACK = "localquant_report"


def parse_daily_count(content: bytes, date_key: str) -> int:
    source = content.decode("utf-8")
    wrapped = re.fullmatch(rf"\s*{CALLBACK}\((.*)\)\s*;?\s*", source, re.S)
    rows = json.loads(wrapped.group(1) if wrapped else source)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("北交所日报响应格式无效")
    # The public page uses type 2 as its BSE overview row.
    candidates = [row for row in rows if row.get("xxzrlx") == "2"]
    if len(candidates) != 1 or str(candidates[0].get("rq")) != date_key:
        raise ValueError("缺少唯一且日期匹配的北交所日报")
    amount = candidates[0].get("gpgsjs")
    if type(amount) is not int or amount <= 0:
        raise ValueError("北交所上市公司数量无效")
    return amount


def daily_count(client, session: str) -> tuple[dict, bytes]:
    date_key = session.replace("-", "")
    response = client.get(API, params={"HQJSRQ": date_key, "callback": CALLBACK})
    response.raise_for_status()
    raw = response.content
    return {"market": "BSE", "date": session, "count": parse_daily_count(raw, date_key),
            "source_url": str(response.url), "source_page": PAGE, "fetched_at": iso_ts(now()),
            "source_sha256": sha256(raw).hexdigest(), "kind": "count_only"}, raw
