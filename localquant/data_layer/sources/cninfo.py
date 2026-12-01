"""巨潮资讯网适配器（权威参照）。

接口：POST /new/hisAnnouncement/query，按日期区间返回公告列表。
关键字段：
  announcementTime — 毫秒时间戳（**portal 收录时刻，不是交易所官方披露时刻**）
  adjunctUrl       — PDF 相对路径，拼到 static.cninfo.com.cn
  adjunctSize      — KB

诚实说明：巨潮自己是信息披露平台的转载体，其 announcementTime 反映的是
「文件在巨潮可被看到的时间」，与交易所在交易时段内的正式披露时刻可能相差若干分钟。
这一点必须写进探针报告，不能被当成官方时间戳使用。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from data_layer.http import PoliteClient
from data_layer.sources.base import (
    AnnouncementRecord,
    SourceError,
    epoch_ms_to_shanghai,
    is_midnight,
)
from store.timeutil import iso_ts

QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
PDF_BASE = "http://static.cninfo.com.cn/"
DETAIL_URL = "https://www.cninfo.com.cn/new/disclosure/detail"

#: market -> (column, plate)
MARKETS: dict[str, tuple[str, str]] = {
    "sz": ("szse", "sz"),
    "sh": ("sse", "sh"),
}


def query_page(
    client: PoliteClient,
    *,
    market: str,
    start: str,
    end: str,
    page_num: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """查询一页公告。start/end 为 YYYY-MM-DD。"""
    column, plate = MARKETS[market]
    payload = {
        "pageNum": page_num,
        "pageSize": page_size,
        "column": column,
        "tabName": "fulltext",
        "plate": plate,
        "stock": "",
        "searchkey": "",
        "secid": "",
        "category": "",
        "trade": "",
        "seDate": f"{start}~{end}",
        "sortName": "",
        "sortType": "",
        "isHLtitle": "true",
    }
    response = client.post(QUERY_URL, data=payload)
    if response.status_code != 200:
        raise SourceError(f"cninfo 查询失败: HTTP {response.status_code}")
    return response.json()


def window(start: date, days: int = 3) -> tuple[str, str]:
    return start.isoformat(), (start + timedelta(days=days - 1)).isoformat()


def to_record(item: dict[str, Any]) -> AnnouncementRecord:
    code = (item.get("secCode") or "").strip()
    ann_id = str(item.get("announcementId") or "").strip()
    if not code or not ann_id:
        raise SourceError(f"cninfo 记录缺 secCode/announcementId: {item!r}"[:300])

    raw_time = item.get("announcementTime")
    if raw_time is None:
        raise SourceError(f"cninfo 记录缺 announcementTime: {ann_id}")

    moment = epoch_ms_to_shanghai(raw_time)
    publish_date = moment.date().isoformat()
    # 巨潮大量记录把「只有日期」存成 00:00:00。识别为无时刻，不补造。
    if is_midnight(moment):
        publish_time, precision, confidence = None, "day", 0.40
    else:
        publish_time, precision, confidence = iso_ts(moment), "minute", 0.90

    adjunct = item.get("adjunctUrl")
    pdf_url = f"{PDF_BASE}{adjunct}" if adjunct else None
    org_id = item.get("orgId") or ""

    return AnnouncementRecord(
        source="cninfo",
        stock_code=code,
        stock_name=item.get("secName"),
        title=(item.get("announcementTitle") or "").strip(),
        source_ann_id=ann_id,
        source_url=f"{DETAIL_URL}?stockCode={code}&announcementId={ann_id}&orgId={org_id}",
        pdf_url=pdf_url,
        publish_date=publish_date,
        publish_time_raw=str(raw_time),
        publish_time=publish_time,
        publish_time_precision=precision,
        timestamp_confidence=confidence,
        size_kb=float(item["adjunctSize"]) if item.get("adjunctSize") else None,
        extra={
            "announcementTime_ms": raw_time,
            "announcementType": item.get("announcementType"),
            "columnId": item.get("columnId"),
            "pageColumn": item.get("pageColumn"),
            "adjunctType": item.get("adjunctType"),
        },
    )


def collect(
    client: PoliteClient,
    *,
    start: str,
    end: str,
    page_size: int = 50,
    pages: int = 1,
) -> list[dict[str, Any]]:
    """取某日期区间内沪深两市的公告条目（原始 dict）。"""
    items: list[dict[str, Any]] = []
    for market in ("sz", "sh"):
        for page in range(1, pages + 1):
            data = query_page(
                client, market=market, start=start, end=end, page_num=page, page_size=page_size
            )
            batch = data.get("announcements") or []
            if not batch:
                break
            items.extend(batch)
    return items
