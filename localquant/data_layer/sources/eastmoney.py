"""东方财富公告适配器（交叉校验源）。

接口：GET /api/security/ann，按个股分页返回公告列表。
关键字段：
  notice_date  — 仅日期（"YYYY-MM-DD 00:00:00"），**不可当时间用**
  display_time — 秒级（"YYYY-MM-DD HH:MM:SS:mmm"），但仍属 portal 收录时刻
  art_code     — PDF 文件名的一部分

刻意不入库的行为：
  当 notice_date 只有日期时，把 publish_time 置为 None、精度置为 day。
  **绝不用 00:00:00 填充**——那等于把「不知道」伪装成「知道」（ADR-001 决策 2）。
日期另存 extra["notice_date"] 供跨源比对使用。
"""

from __future__ import annotations

from typing import Any, Iterable

from data_layer.http import PoliteClient
from data_layer.sources.base import (
    AnnouncementRecord,
    SourceError,
    is_midnight,
    parse_cn_time,
)
from store.timeutil import iso_ts

API_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
PDF_URL = "https://pdf.dfcfw.com/pdf/H2_{art_code}_1.pdf"


def list_page(
    client: PoliteClient, *, stock_code: str, page_index: int = 1, page_size: int = 100
) -> dict[str, Any]:
    params = {
        "sr": -1,
        "page_size": page_size,
        "page_index": page_index,
        "ann_type": "A",
        "client_source": "web",
        "stock_list": stock_code,
        "f_node": 0,
        "s_node": 0,
    }
    response = client.get(API_URL, params=params)
    if response.status_code != 200:
        raise SourceError(f"eastmoney 查询失败: HTTP {response.status_code}")
    return response.json()


def _unused() -> None:  # pragma: no cover
    pass


def to_record(item: dict[str, Any], *, requested_code: str) -> AnnouncementRecord:
    codes = item.get("codes") or []
    code = requested_code
    name = None
    if codes and isinstance(codes[0], dict):
        code = codes[0].get("stock_code") or requested_code
        name = codes[0].get("short_name")

    art_code = str(item.get("art_code") or "").strip()
    if not art_code:
        raise SourceError(f"eastmoney 记录缺 art_code: {item!r}"[:300])

    display_raw = str(item.get("display_time") or "")
    notice_raw = str(item.get("notice_date") or "")

    display_dt = parse_cn_time(display_raw)
    notice_dt = parse_cn_time(notice_raw)

    # 东财的 notice_date 常常是「公告日期」（盘后公告会标为次日），
    # 而 display_time 才是真正发布时刻。因此优先用 display_time 的日期。
    if display_dt is not None and not is_midnight(display_dt):
        publish_date = display_dt.date().isoformat()
        publish_time = iso_ts(display_dt)
        precision, confidence = "minute", 0.85
    elif notice_dt is not None:
        publish_date = notice_dt.date().isoformat()
        publish_time = None
        precision, confidence = "day", 0.40
    else:
        raise SourceError(f"eastmoney 记录既无 display_time 也无 notice_date: {art_code}")

    return AnnouncementRecord(
        source="eastmoney",
        stock_code=str(code),
        stock_name=name,
        title=str(item.get("title") or "").strip(),
        source_ann_id=art_code,
        source_url=f"https://data.eastmoney.com/notices/detail/{code}/{art_code}.html",
        pdf_url=PDF_URL.format(art_code=art_code),
        publish_date=publish_date,
        publish_time_raw=display_raw or notice_raw,
        publish_time=publish_time,
        publish_time_precision=precision,
        timestamp_confidence=confidence,
        size_kb=None,
        extra={
            "notice_date": notice_raw,
            "display_time": display_raw,
            "sort_date": item.get("sort_date"),
            "columns": item.get("columns"),
        },
    )


def iter_records(
    client: PoliteClient, *, stock_code: str, pages: int = 5, page_size: int = 100
) -> Iterable[AnnouncementRecord]:
    for page in range(1, pages + 1):
        data = list_page(client, stock_code=stock_code, page_index=page, page_size=page_size)
        payload = data.get("data") or {}
        batch = payload.get("list") or []
        if not batch:
            return
        for item in batch:
            try:
                yield to_record(item, requested_code=stock_code)
            except SourceError:
                continue
        if page >= (payload.get("page_index") or 1) and not payload.get("total_hits"):
            return
