"""Official current index membership workbooks."""

from datetime import datetime
from hashlib import sha256

from data_layer.http import PoliteClient
from store.timeutil import iso_ts, now

BASE = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile"


def fetch_members(client: PoliteClient, index_code: str, *, weights: bool = False) -> tuple[dict, bytes]:
    import xlrd

    kind = "closeweight" if weights else "cons"
    url = f"{BASE}/{kind}/{index_code}{kind}.xls"
    response = client.get(url)
    response.raise_for_status()
    raw = response.content
    sheet = xlrd.open_workbook(file_contents=raw).sheet_by_index(0)
    if sheet.ncols < 8 or not str(sheet.cell_value(0, 4)).startswith("成份券代码"):
        raise ValueError(f"{index_code} 成分文件格式未识别")
    rows = [sheet.row_values(i) for i in range(1, sheet.nrows) if sheet.cell_value(i, 0)]
    if not rows or any(str(row[1]) != index_code for row in rows) or len({row[0] for row in rows}) != 1:
        raise ValueError(f"{index_code} 成分文件日期或标识不一致")
    scope = sorted({str(row[4]) for row in rows if str(row[4]).startswith(("60", "68"))
                    and row[7] == "上海证券交易所"})
    if not scope:
        raise ValueError(f"{index_code} 没有可用沪市 A 股成分")
    return {
        "url": url, "retrieved_at": iso_ts(now()),
        "vendor_last_modified": response.headers.get("last-modified"),
        "snapshot_date": datetime.strptime(str(rows[0][0]), "%Y%m%d").date().isoformat(),
        "sha256": sha256(raw).hexdigest(), "constituent_rows": len(rows), "sse_a_codes": scope,
    }, raw
