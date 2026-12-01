"""数据探针 DATA-PROBE-001。

目的：验证「我们能不能拿到可信的 A 股公告数据」，不是验证策略。
产出：reports/DATA-PROBE-001.md + 本地原始文件 + event 表记录。

边界（用户明确定义，代码里逐条落实）：
  - 20 条样本，覆盖多种公告类型、股票与日期
  - 巨潮为权威参照，东财为交叉校验
  - 单域名 1 req/s、不并发、重试 ≤3 次指数退避
  - 遇 429/403/验证码立即停止该来源，不规避
  - 不补造发布时间：只有日期就记 day，不知道就记 unknown
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pdfplumber

from agents.taxonomy import EventType
from data_layer.http import AccessBlocked, PoliteClient
from data_layer.sources import cninfo, eastmoney
from data_layer.sources.base import (
    MATCH_THRESHOLD,
    AnnouncementRecord,
    SourceError,
    title_similarity,
)
from store import rules
from store.db import connect
from store.timeutil import iso_ts, now

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw" / "announcements"
SNAP_DIR = ROOT / "data" / "snapshots" / "probe-001"
REPORT_PATH = ROOT / "reports" / "DATA-PROBE-001.md"
DB_PATH = ROOT / "database" / "research.db"

PROBE_ID = "probe-001"
SAMPLE_SIZE = 20

#: 8 个取样窗口，跨越不同年份与市场环境（每窗取 3 天，避免集中在同一日）
WINDOWS: tuple[str, ...] = (
    "2024-07-15", "2024-09-02", "2024-10-28", "2025-01-20",
    "2025-04-21", "2025-06-09", "2025-08-18", "2025-10-20",
)

BOARD_PREFIX: dict[str, str] = {
    "60": "sse_main",
    "00": "szse_main",
    "30": "chinext",
    "68": "star",
}

BOARD_LABEL: dict[str, str] = {
    "sse_main": "沪市主板",
    "szse_main": "深市主板",
    "chinext": "创业板",
    "star": "科创板",
}

#: 有序规则：先匹配更具体的类型
TYPE_RULES: tuple[tuple[tuple[str, ...], EventType], ...] = (
    (("业绩预告",), EventType.EARNINGS_FORECAST),
    (("业绩快报",), EventType.EARNINGS_FLASH),
    (("年度报告", "半年度报告", "季度报告", "年报", "季报"), EventType.PERIODIC_REPORT),
    (("重大合同", "中标", "框架协议"), EventType.MAJOR_CONTRACT),
    (("减持", "增持"), EventType.SHAREHOLDER_CHANGE),
    (("退市风险", "风险提示"), EventType.RISK_WARNING),
    (("股权激励", "限制性股票"), EventType.EQUITY_INCENTIVE),
    (("回购",), EventType.SHARE_BUYBACK),
    (("诉讼", "仲裁"), EventType.LITIGATION),
    (("非公开发行", "向特定对象发行", "可转换公司债券"), EventType.REFINANCING),
)

#: 目标类型配额：10 类 × 2 条 = 20
TARGET_TYPES: tuple[EventType, ...] = (
    EventType.EARNINGS_FORECAST,
    EventType.EARNINGS_FLASH,
    EventType.PERIODIC_REPORT,
    EventType.MAJOR_CONTRACT,
    EventType.SHAREHOLDER_CHANGE,
    EventType.RISK_WARNING,
    EventType.EQUITY_INCENTIVE,
    EventType.SHARE_BUYBACK,
    EventType.LITIGATION,
    EventType.REFINANCING,
)


# ---------------------------------------------------------------------------
# 分类与板块
# ---------------------------------------------------------------------------


def classify(title: str) -> EventType:
    for keywords, event_type in TYPE_RULES:
        if any(k in title for k in keywords):
            return event_type
    return EventType.OTHER


def board_of(code: str) -> str | None:
    return BOARD_PREFIX.get(code[:2])


# ---------------------------------------------------------------------------
# 样本选择
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    item: dict[str, Any]
    record: AnnouncementRecord
    board: str
    event_type: str
    window: str


def collect_candidates(client: PoliteClient, notes: list[str]) -> list[Candidate]:
    seen: set[str] = set()
    out: list[Candidate] = []
    for w in WINDOWS:
        start, end = cninfo.window(date.fromisoformat(w), 3)
        try:
            items = cninfo.collect(client, start=start, end=end, page_size=50, pages=1)
        except AccessBlocked:
            notes.append(f"巨潮在窗口 {w} 触发访问限制，停止采集")
            break
        for item in items:
            code = (item.get("secCode") or "").strip()
            board = board_of(code)
            if not board:
                continue
            try:
                record = cninfo.to_record(item)
            except SourceError:
                continue
            if not record.pdf_url or record.source_ann_id in seen:
                continue
            # 排除法律意见书、审计报告等附件：它们是主公告的附属材料，
            # 作为样本会削弱「事件类型」的代表性。
            if any(tag in record.title for tag in ("律师事务所", "会计师事务所", "独立财务顾问")):
                continue
            seen.add(record.source_ann_id)
            out.append(
                Candidate(item, record, board, classify(record.title).value, w)
            )
    notes.append(f"候选池：{len(out)} 条（{len(WINDOWS)} 个窗口，沪深两市各取首页 50 条）")
    return out


def select_sample(candidates: list[Candidate], notes: list[str]) -> list[Candidate]:
    chosen: list[Candidate] = []
    used_ids: set[str] = set()
    board_count: Counter[str] = Counter()
    window_count: Counter[str] = Counter()
    stock_count: Counter[str] = Counter()

    def take(pool: list[Candidate], n: int) -> None:
        pool = [c for c in pool if c.record.source_ann_id not in used_ids]
        # 排序优先级：同一只股票只用一次 > 窗口均匀 > 板块均匀 > 时间
        pool.sort(
            key=lambda c: (
                stock_count[c.record.stock_code],
                window_count[c.window],
                board_count[c.board],
                c.record.publish_date,
                c.record.publish_time or "",
            )
        )
        for cand in pool[:n]:
            chosen.append(cand)
            used_ids.add(cand.record.source_ann_id)
            board_count[cand.board] += 1
            window_count[cand.window] += 1
            stock_count[cand.record.stock_code] += 1

    shortfall: list[str] = []
    for event_type in TARGET_TYPES:
        pool = [c for c in candidates if c.event_type == event_type.value]
        if not pool:
            shortfall.append(event_type.value)
            continue
        want = 2
        if len(pool) < want:
            shortfall.append(f"{event_type.value}(仅 {len(pool)} 条)")
        take(pool, min(want, len(pool)))

    if len(chosen) < SAMPLE_SIZE:
        leftovers = [c for c in candidates if c.event_type != EventType.OTHER.value]
        take(leftovers, SAMPLE_SIZE - len(chosen))

    if shortfall:
        notes.append("类型配额不足：" + "，".join(shortfall))
    if len(chosen) < SAMPLE_SIZE:
        notes.append(f"样本未凑满：仅 {len(chosen)} 条（目标 {SAMPLE_SIZE}）")
    return chosen[:SAMPLE_SIZE]


def load_frozen() -> tuple[list[Candidate], str] | None:
    """读取已冻结样本。

    探针一旦跑过，样本就必须固定：否则每次重跑都会因为数据源首页返回变化而换样本，
    实验之间不可比。只有显式 --reselect 或格式不兼容时才重新选择。
    """
    path = SNAP_DIR / "sample.json"
    if not path.exists():
        return None
    # 按字节做行尾归一化：Windows 写出 CRLF、Git 检出 LF，
    # 若按字节直接哈希，同一个 data_version 在 clone 之后会变，可复现性就断了。
    raw_bytes = path.read_bytes()
    lf_bytes = raw_bytes.replace(b"\r\n", b"\n")
    if lf_bytes != raw_bytes:
        path.write_bytes(lf_bytes)
    text = lf_bytes.decode("utf-8")
    digest = hashlib.sha256(lf_bytes).hexdigest()
    payload = json.loads(text)

    chosen: list[Candidate] = []
    for item in payload.get("items", []):
        if "publish_date" not in item:
            # 旧格式（003 之前冻结的样本没有 publish_date），必须重选
            return None
        precision = item["publish_time_precision"]
        record = AnnouncementRecord(
            source="cninfo",
            stock_code=item["stock_code"],
            stock_name=item.get("stock_name"),
            title=item["title"],
            source_ann_id=item["announcement_id"],
            source_url=item["source_url"],
            pdf_url=item.get("pdf_url"),
            publish_date=item["publish_date"],
            publish_time_raw=item.get("publish_time_raw", ""),
            publish_time=item.get("publish_time"),
            publish_time_precision=precision,
            timestamp_confidence=0.90 if precision == "minute" else 0.40,
            size_kb=item.get("size_kb"),
        )
        chosen.append(Candidate({}, record, item["board"], item["event_type"], item["window"]))
    return chosen, digest


def freeze_sample(chosen: list[Candidate]) -> tuple[Path, str]:
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "probe_id": PROBE_ID,
        "frozen_at": iso_ts(now()),
        "sample_size": len(chosen),
        "windows": list(WINDOWS),
        "items": [
            {
                "announcement_id": c.record.source_ann_id,
                "stock_code": c.record.stock_code,
                "stock_name": c.record.stock_name,
                "title": c.record.title,
                "board": c.board,
                "event_type": c.event_type,
                "window": c.window,
                "publish_time_raw": c.record.publish_time_raw,
                "publish_date": c.record.publish_date,
                "publish_time": c.record.publish_time,
                "publish_time_precision": c.record.publish_time_precision,
                "source_url": c.record.source_url,
                "pdf_url": c.record.pdf_url,
                "size_kb": c.record.size_kb,
            }
            for c in chosen
        ],
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    path = SNAP_DIR / "sample.json"
    payload_bytes = text.replace("\r\n", "\n").encode("utf-8")
    path.write_bytes(payload_bytes)
    digest = hashlib.sha256(payload_bytes).hexdigest()
    return path, digest


# ---------------------------------------------------------------------------
# 文件抓取与质量检查
# ---------------------------------------------------------------------------


def download_pdf(client: PoliteClient, url: str, dest: Path) -> dict[str, Any]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        response = client.get(url)
    except AccessBlocked:
        raise
    except Exception as exc:
        return {"ok": False, "status": None, "bytes": 0, "sha256": None,
                "error": f"{type(exc).__name__}: {exc}"[:160]}

    data = response.content
    dest.write_bytes(data)
    return {
        "ok": response.status_code == 200 and data[:5] == b"%PDF-",
        "status": response.status_code,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "error": None if data[:5] == b"%PDF-" else "非 PDF 文件头",
    }


def inspect_pdf(path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False, "pages": None, "text_chars": 0, "garbled": 0,
        "tables": 0, "has_text": False, "error": None,
    }
    try:
        with pdfplumber.open(path) as pdf:
            out["pages"] = len(pdf.pages)
            texts: list[str] = []
            for index, page in enumerate(pdf.pages[:3]):
                texts.append(page.extract_text() or "")
                if index == 0:
                    try:
                        out["tables"] = len(page.extract_tables() or [])
                    except Exception:
                        out["tables"] = 0
            joined = "\n".join(texts)
            out["text_chars"] = len(joined)
            out["has_text"] = out["text_chars"] > 100
            out["garbled"] = sum(
                1 for ch in joined if ch == "\ufffd" or (ord(ch) < 32 and ch not in "\n\r\t")
            )
            out["ok"] = True
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"[:160]
    return out


# ---------------------------------------------------------------------------
# 东财交叉校验
# ---------------------------------------------------------------------------


def find_in_eastmoney(
    client: PoliteClient,
    *,
    stock_code: str,
    target_date: str,
    title: str,
    pages: int = 4,
) -> tuple[AnnouncementRecord | None, float, str]:
    """在某只股票的公告列表里找到同一条公告。

    **日期门控是硬条件**：首次运行只用标题相似度匹配，把不同年份的同名公告
    配成了同一条（时间差中位数 251511 分钟），这是必须避免的假阳性。
    现在只在 ±1 天的候选里比标题；日期不符的一律不算命中。

    返回 (匹配记录 | None, 相似度, 说明)。
    """
    best: AnnouncementRecord | None = None
    best_score = 0.0
    scanned = 0
    same_day_hits = 0
    try:
        for record in eastmoney.iter_records(client, stock_code=stock_code, pages=pages):
            scanned += 1
            try:
                delta_days = abs(
                    (date.fromisoformat(record.publish_date) - date.fromisoformat(target_date)).days
                )
            except ValueError:
                continue
            if delta_days > 1:
                continue
            same_day_hits += 1
            score = title_similarity(title, record.title)
            if score > best_score:
                best, best_score = record, score
            if best_score >= MATCH_THRESHOLD:
                break
    except AccessBlocked:
        raise
    except Exception as exc:
        return None, 0.0, f"查询失败: {type(exc).__name__}"

    if best is not None and best_score >= MATCH_THRESHOLD:
        return best, best_score, f"扫描 {scanned} 条，日期命中 {same_day_hits} 条，标题相似度 {best_score:.2f}"
    return None, best_score, (
        f"扫描 {scanned} 条，日期命中 {same_day_hits} 条，无标题相似度达阈值（最高 {best_score:.2f}）"
    )


# ---------------------------------------------------------------------------
# 入库
# ---------------------------------------------------------------------------


def persist(conn: Any, rows: list[dict[str, Any]]) -> int:
    inserted = 0
    for row in rows:
        conn.execute(
            "INSERT OR IGNORE INTO instrument (stock_code, name, board, created_at) "
            "VALUES (?, ?, ?, ?)",
            (row["stock_code"], row["stock_name"], row["board"], iso_ts(now())),
        )
        try:
            conn.execute(
                """
                INSERT INTO event (
                    event_id, stock_code, event_type, event_time,
                    publish_date, publish_time,
                    publish_time_precision, timestamp_confidence, ingest_time,
                    source, source_url, raw_path, raw_sha256, content_hash,
                    revision_no, supersedes_event_id, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,NULL,?)
                """,
                (
                    row["event_id"], row["stock_code"], row["event_type"], None,
                    row["publish_date"], row["publish_time"],
                    row["publish_time_precision"], row["timestamp_confidence"],
                    row["ingest_time"], "cninfo", row["source_url"], row["raw_path"],
                    row["raw_sha256"], row["content_hash"], iso_ts(now()),
                ),
            )
            inserted += 1
        except Exception as exc:
            row["db_error"] = str(exc)[:200]
    conn.commit()
    return inserted


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def run(*, select_only: bool = False, reselect: bool = False) -> int:
    notes: list[str] = []
    started = now()
    client = PoliteClient(min_interval=1.0, max_retries=3)

    try:
        frozen = None if reselect else load_frozen()
        if frozen is not None:
            chosen, sample_hash = frozen
            sample_path = SNAP_DIR / "sample.json"
            candidates = chosen
            data_version = f"{PROBE_ID}:{sample_hash[:12]}"
            notes.append(f"复用已冻结样本（{len(chosen)} 条）")
            print(f"复用已冻结样本: {sample_path} ({len(chosen)} 条)")
        else:
            candidates = collect_candidates(client, notes)
            if not candidates:
                print("候选池为空，探针中止")
                return 2
            chosen = select_sample(candidates, notes)
            sample_path, sample_hash = freeze_sample(chosen)
            data_version = f"{PROBE_ID}:{sample_hash[:12]}"
            print(f"样本已冻结: {sample_path} ({len(chosen)} 条)")

        print(f"data_version = {data_version}")
        months = Counter(c.record.publish_date[:7] for c in chosen)
        stocks = Counter(c.record.stock_code for c in chosen)
        print(f"月份分布: {dict(sorted(months.items()))}")
        print(f"重复股票: {[k for k, v in stocks.items() if v > 1] or '无'}")
        for c in chosen:
            print(f"  {c.record.stock_code} {c.board:<9} {c.event_type:<18} {c.record.title[:40]}")

        if select_only:
            client.close()
            print("\n--select-only：未抓取文件，未入库")
            return 0

        # -- 逐条抓取 ----------------------------------------------------
        rows: list[dict[str, Any]] = []
        cninfo_blocked = False
        eastmoney_blocked = False
        comparisons: list[dict[str, Any]] = []

        for index, cand in enumerate(chosen, start=1):
            rec = cand.record
            print(f"[{index}/{len(chosen)}] {rec.stock_code} {rec.title[:36]}")
            entry: dict[str, Any] = {
                "index": index,
                "stock_code": rec.stock_code,
                "stock_name": rec.stock_name,
                "board": cand.board,
                "event_type": cand.event_type,
                "title": rec.title,
                "window": cand.window,
                "cninfo": {
                    "found": True,
                    "publish_date": rec.publish_date,
                    "publish_time": rec.publish_time,
                    "precision": rec.publish_time_precision,
                    "size_kb": rec.size_kb,
                    "pdf": None,
                    "quality": None,
                },
                "eastmoney": {"found": False, "publish_date": None, "publish_time": None,
                              "precision": None, "similarity": 0.0, "note": ""},
                "consistency": {"same_date": None, "day_gap": None, "delta_minutes": None},
            }

            # 巨潮 PDF
            if not cninfo_blocked and rec.pdf_url:
                dest = RAW_DIR / "cninfo" / f"{rec.source_ann_id}.pdf"
                try:
                    pdf = download_pdf(client, rec.pdf_url, dest)
                except AccessBlocked:
                    cninfo_blocked = True
                    pdf = {"ok": False, "error": "访问限制，停止巨潮抓取"}
                    notes.append("巨潮触发访问限制，已停止后续抓取")
                entry["cninfo"]["pdf"] = pdf
                if pdf.get("ok"):
                    quality = inspect_pdf(dest)
                    entry["cninfo"]["quality"] = quality
                    rows.append({
                        "event_id": f"cninfo-{rec.source_ann_id}",
                        "stock_code": rec.stock_code,
                        "stock_name": rec.stock_name,
                        "board": cand.board,
                        "event_type": cand.event_type,
                        "publish_date": rec.publish_date,
                        "publish_time": rec.publish_time,
                        "publish_time_precision": rec.publish_time_precision,
                        "timestamp_confidence": rec.timestamp_confidence,
                        "ingest_time": iso_ts(now()),
                        "source_url": rec.source_url,
                        "raw_path": str(dest.relative_to(ROOT)).replace("\\", "/"),
                        "raw_sha256": pdf["sha256"],
                        "content_hash": pdf["sha256"],
                    })

            # 东财交叉校验
            if not eastmoney_blocked:
                try:
                    found, score, note = find_in_eastmoney(
                        client,
                        stock_code=rec.stock_code,
                        target_date=rec.publish_date,
                        title=rec.title,
                    )
                except AccessBlocked:
                    eastmoney_blocked = True
                    found, score, note = None, 0.0, "访问限制，停止东财抓取"
                    notes.append("东财触发访问限制，已停止后续抓取")
                entry["eastmoney"].update({
                    "found": found is not None,
                    "similarity": round(score, 3),
                    "note": note,
                })
                if found is not None:
                    entry["eastmoney"].update({
                        "publish_date": found.publish_date,
                        "publish_time": found.publish_time,
                        "precision": found.publish_time_precision,
                        "notice_date": found.extra.get("notice_date"),
                        "display_time": found.extra.get("display_time"),
                        "pdf_url": found.pdf_url,
                    })
                    entry["consistency"]["same_date"] = found.publish_date == rec.publish_date
                    entry["consistency"]["day_gap"] = (
                        date.fromisoformat(found.publish_date)
                        - date.fromisoformat(rec.publish_date)
                    ).days
                    # 只有两源都有「时刻」时，时间差才有意义
                    if found.publish_time and rec.publish_time:
                        d1 = datetime.fromisoformat(rec.publish_time)
                        d2 = datetime.fromisoformat(found.publish_time)
                        entry["consistency"]["delta_minutes"] = round(
                            (d2 - d1).total_seconds() / 60.0, 1
                        )
            comparisons.append(entry)

        # -- 稳定性复检（同一窗口再查一次）--------------------------------
        stability = {"checked": 0, "identical": 0, "detail": []}
        if not cninfo_blocked:
            for w in WINDOWS[:3]:
                start, end = cninfo.window(date.fromisoformat(w), 3)
                try:
                    again = cninfo.collect(client, start=start, end=end, page_size=50, pages=1)
                except AccessBlocked:
                    notes.append("稳定性复检期间触发访问限制，复检中止")
                    break
                original_ids = {
                    c.record.source_ann_id for c in candidates if c.window == w
                }
                again_ids = {str(i.get("announcementId")) for i in again if i.get("announcementId")}
                stability["checked"] += 1
                same = bool(original_ids) and original_ids.issubset(again_ids)
                stability["identical"] += int(same)
                stability["detail"].append(
                    {"window": w, "first": len(original_ids), "second": len(again_ids), "consistent": same}
                )

        # -- 入库 --------------------------------------------------------
        conn = connect(DB_PATH)
        inserted = persist(conn, rows)
        conn.close()

        # -- 报告 --------------------------------------------------------
        report = build_report(
            chosen=chosen,
            entries=comparisons,
            stability=stability,
            notes=notes,
            data_version=data_version,
            sample_hash=sample_hash,
            inserted=inserted,
            started=started,
            request_log=client.log,
        )
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(report, encoding="utf-8")
        print(f"\n报告: {REPORT_PATH}")
        print(f"入库 event: {inserted} 条；请求总数: {len(client.log)}")
        return 0
    finally:
        client.close()


def build_report(**kw: Any) -> str:
    from data_layer.probe_report import render

    return render(**kw)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="probe", description="数据探针 DATA-PROBE-001")
    parser.add_argument("--select-only", action="store_true", help="只做样本选择并冻结，不抓取")
    parser.add_argument("--reselect", action="store_true", help="强制重新选择样本（默认复用已冻结样本）")
    args = parser.parse_args(argv)
    return run(select_only=args.select_only, reselect=args.reselect)


if __name__ == "__main__":
    raise SystemExit(main())
