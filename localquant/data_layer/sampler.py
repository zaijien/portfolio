"""H3-002 分层样本采集。

三条纪律：

1. **只用公告元数据分层**（标题关键词 + 板块 + 日期），
   不使用任何价格、收益或模型输出信息。否则等于用「后来涨了」来选样。
2. 与已有样本（probe-001）**不重叠**，避免同一事件被算两次。
3. 每个样本记录选取依据（命中哪个分层、哪条关键词、哪个时间窗），
   清单在分析之前冻结，之后不得增删。

关于「涨停/停牌」这一层：不能按「事件后是否涨停」来选（那是未来信息），
只能按**公告标题本身就属于异常波动/停牌/核查/风险警示类**来选——
这类公告才可能伴随涨跌停与停牌，是否真的发生由后续实验测出来。
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from data_layer.http import AccessBlocked, PoliteClient
from data_layer.probe import download_pdf, inspect_pdf
from data_layer.sources import cninfo
from data_layer.sources.base import AnnouncementRecord, SourceError
from store.timeutil import iso_ts, now

ROOT = Path(__file__).resolve().parent.parent
SNAP_DIR = ROOT / "data" / "snapshots" / "h3-002"
RAW_DIR = ROOT / "data" / "raw" / "announcements" / "cninfo"
SAMPLE_TAG = "h3-002"

#: 20 个取样窗口（每窗 3 天），跨 2024-2025 的不同市场环境
WINDOWS: tuple[str, ...] = (
    "2024-07-15", "2024-08-12", "2024-09-02", "2024-10-14", "2024-10-28",
    "2024-11-11", "2024-12-16", "2025-01-20", "2025-02-17", "2025-03-17",
    "2025-04-21", "2025-05-19", "2025-06-09", "2025-07-14", "2025-08-18",
    "2025-09-15", "2025-10-20", "2025-11-17", "2025-12-15", "2026-01-19",
)

BOARD_PREFIX = {"60": "sse_main", "00": "szse_main", "30": "chinext", "68": "star"}


@dataclass(frozen=True)
class Stratum:
    key: str
    label: str
    quota: int
    keywords: tuple[str, ...]
    event_type: str


STRATA: tuple[Stratum, ...] = (
    Stratum("s1_earnings", "业绩预告/财报", 20,
            ("业绩预告", "业绩快报", "年度报告", "半年度报告", "季度报告", "业绩预增", "业绩预减"),
            "earnings_forecast"),
    Stratum("s2_contract", "重大合同/订单", 15,
            ("重大合同", "中标", "框架协议", "采购合同", "销售合同"), "major_contract"),
    Stratum("s3_shareholder", "股东增减持/回购", 15,
            ("减持", "增持", "回购"), "shareholder_change"),
    Stratum("s4_risk", "风险提示/监管问询", 15,
            ("风险提示", "问询函", "监管", "处罚", "立案", "关注函"), "risk_warning"),
    Stratum("s5_manda_incentive", "并购重组/股权激励", 15,
            ("重组", "收购", "股权激励", "限制性股票", "重大资产"), "m_and_a"),
    Stratum("s6_special", "涨停/停牌/特殊交易情形", 20,
            ("异常波动", "停牌", "核查", "风险警示", "退市风险"), "trading_halt"),
)

TOTAL_QUOTA = sum(s.quota for s in STRATA)

#: 附件类公告不作为样本（它们不是独立事件）
EXCLUDE_KEYWORDS = ("律师事务所", "会计师事务所", "独立财务顾问", "保荐")


@dataclass
class Candidate:
    record: AnnouncementRecord
    board: str
    stratum: str
    matched_keyword: str
    window: str
    window_index: int


def classify(title: str) -> tuple[str, str] | None:
    """返回 (stratum_key, 命中的关键词)。按 STRATA 顺序匹配，先命中者优先。"""
    for stratum in STRATA:
        for keyword in stratum.keywords:
            if keyword in title:
                return stratum.key, keyword
    return None


def collect(
    client: PoliteClient,
    existing_ids: set[str],
    notes: list[str],
    *,
    pages: int = 1,
) -> list[Candidate]:
    seen: set[str] = set()
    out: list[Candidate] = []
    for index, window in enumerate(WINDOWS):
        start, end = cninfo.window(date.fromisoformat(window), 3)
        try:
            items = cninfo.collect(client, start=start, end=end, page_size=50, pages=pages)
        except AccessBlocked:
            notes.append(f"窗口 {window} 触发访问限制，停止采集")
            break
        except Exception as exc:
            notes.append(f"窗口 {window} 采集失败：{type(exc).__name__}")
            continue
        for item in items:
            code = (item.get("secCode") or "").strip()
            board = BOARD_PREFIX.get(code[:2])
            if not board:
                continue
            ann_id = str(item.get("announcementId") or "")
            if not ann_id or ann_id in seen or f"cninfo-{ann_id}" in existing_ids:
                continue
            try:
                record = cninfo.to_record(item)
            except SourceError:
                continue
            if not record.pdf_url:
                continue
            if any(tag in record.title for tag in EXCLUDE_KEYWORDS):
                continue
            hit = classify(record.title)
            if hit is None:
                continue
            seen.add(ann_id)
            out.append(Candidate(record, board, hit[0], hit[1], window, index))
    notes.append(f"候选池 {len(out)} 条（{len(WINDOWS)} 个窗口，已排除现有样本）")
    return out


def select(candidates: list[Candidate], notes: list[str]) -> list[Candidate]:
    chosen: list[Candidate] = []
    used_stocks: Counter[str] = Counter()
    used_windows: Counter[int] = Counter()

    for stratum in STRATA:
        pool = [c for c in candidates if c.stratum == stratum.key]
        if not pool:
            notes.append(f"{stratum.key} 无候选")
            continue
        pool.sort(key=lambda c: (
            used_stocks[c.record.stock_code],
            used_windows[c.window_index],
            c.record.publish_date,
        ))
        picked = pool[: stratum.quota]
        if len(picked) < stratum.quota:
            notes.append(f"{stratum.key} 仅 {len(picked)}/{stratum.quota} 条")
        for cand in picked:
            chosen.append(cand)
            used_stocks[cand.record.stock_code] += 1
            used_windows[cand.window_index] += 1
    return chosen


def freeze(chosen: list[Candidate]) -> tuple[Path, str]:
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "sample_tag": SAMPLE_TAG,
        "frozen_at": iso_ts(now()),
        "selection_rule": "仅用公告标题关键词分层，未使用任何价格或模型输出信息",
        "strata": [
            {"key": s.key, "label": s.label, "quota": s.quota, "keywords": list(s.keywords)}
            for s in STRATA
        ],
        "items": [
            {
                "announcement_id": c.record.source_ann_id,
                "stock_code": c.record.stock_code,
                "stock_name": c.record.stock_name,
                "title": c.record.title,
                "board": c.board,
                "stratum": c.stratum,
                "matched_keyword": c.matched_keyword,
                "window": c.window,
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
    text = json.dumps(payload, ensure_ascii=False, indent=2).replace("\r\n", "\n")
    data = text.encode("utf-8")
    path = SNAP_DIR / "sample.json"
    path.write_bytes(data)
    return path, hashlib.sha256(data).hexdigest()


def ingest(conn: Any, client: PoliteClient, chosen: list[Candidate], notes: list[str]) -> tuple[int, int]:
    """下载 PDF 并写入 event 表。返回 (成功, 失败)。"""
    ok = 0
    failed = 0
    for index, cand in enumerate(chosen, start=1):
        record = cand.record
        dest = RAW_DIR / f"{record.source_ann_id}.pdf"
        if dest.exists() and dest.stat().st_size > 0:
            data = dest.read_bytes()
            pdf = {"ok": data[:5] == b"%PDF-", "sha256": hashlib.sha256(data).hexdigest()}
        else:
            try:
                pdf = download_pdf(client, record.pdf_url or "", dest)
            except AccessBlocked:
                notes.append("下载 PDF 时触发访问限制，停止")
                failed += len(chosen) - index + 1
                break
        if not pdf.get("ok"):
            failed += 1
            continue

        quality = inspect_pdf(dest)
        if not quality.get("ok") or not quality.get("has_text"):
            notes.append(f"{record.source_ann_id} PDF 无可提取文本，跳过")
            failed += 1
            continue

        event_type = next(
            (s.event_type for s in STRATA if s.key == cand.stratum), "other"
        )
        try:
            conn.execute(
                """
                INSERT INTO event (
                    event_id, stock_code, event_type, event_time,
                    publish_date, publish_time, publish_time_precision,
                    timestamp_confidence, ingest_time, source, source_url,
                    raw_path, raw_sha256, content_hash, revision_no,
                    supersedes_event_id, created_at, sample_tag
                ) VALUES (?,?,?,NULL,?,?,?,?,?,?,?,?,?,?,0,NULL,?,?)
                """,
                (
                    f"cninfo-{record.source_ann_id}", record.stock_code, event_type,
                    record.publish_date, record.publish_time,
                    record.publish_time_precision, record.timestamp_confidence,
                    iso_ts(now()), "cninfo", record.source_url,
                    str(dest.relative_to(ROOT)).replace("\\", "/"),
                    pdf["sha256"], pdf["sha256"], iso_ts(now()),
                    f"{SAMPLE_TAG}/{cand.stratum}",
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO instrument (stock_code, name, board, created_at) "
                "VALUES (?,?,?,?)",
                (record.stock_code, record.stock_name, cand.board, iso_ts(now())),
            )
            conn.commit()
            ok += 1
        except Exception as exc:
            failed += 1
            notes.append(f"{record.source_ann_id} 入库失败: {str(exc)[:120]}")
        if index % 20 == 0:
            print(f"  已处理 {index}/{len(chosen)}（成功 {ok}，失败 {failed}）")
    return ok, failed


def load_manifest() -> dict[str, Any]:
    path = SNAP_DIR / "sample.json"
    if not path.exists():
        raise RuntimeError("尚无冻结样本，请先运行 sample")
    return json.loads(path.read_text(encoding="utf-8"))


def _write_manifest(payload: dict[str, Any]) -> tuple[Path, str]:
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2).replace("\r\n", "\n")
    data = text.encode("utf-8")
    path = SNAP_DIR / "sample.json"
    path.write_bytes(data)
    return path, hashlib.sha256(data).hexdigest()


def supplement(conn: Any, client: PoliteClient, targets: dict[str, int]) -> dict[str, Any]:
    """补采某几个分层的缺口。

    允许在**分析开始之前**扩充样本清单，因为此时没有任何模型输出或价格信息参与选择。
    分析一旦开始，清单即冻结，不再增删。
    """
    notes: list[str] = []
    existing_ids = {row[0] for row in conn.execute("SELECT event_id FROM event")}
    candidates = collect(client, existing_ids, notes, pages=3)
    by_stratum: dict[str, list[Candidate]] = {}
    for cand in candidates:
        by_stratum.setdefault(cand.stratum, []).append(cand)

    picked: list[Candidate] = []
    used_stocks: Counter[str] = Counter()
    for stratum_key, need in targets.items():
        pool = by_stratum.get(stratum_key, [])
        pool.sort(key=lambda c: (used_stocks[c.record.stock_code], c.record.publish_date))
        take = pool[:need]
        notes.append(f"{stratum_key}: 需要 {need}，候选 {len(pool)}，实际取 {len(take)}")
        for cand in take:
            picked.append(cand)
            used_stocks[cand.record.stock_code] += 1
    if not picked:
        return {"added": 0, "inserted": 0, "failed": 0, "notes": notes}

    ok, failed = ingest(conn, client, picked, notes)

    manifest = load_manifest()
    existing_ann = {item["announcement_id"] for item in manifest["items"]}
    for cand in picked:
        if cand.record.source_ann_id in existing_ann:
            continue
        manifest["items"].append({
            "announcement_id": cand.record.source_ann_id,
            "stock_code": cand.record.stock_code,
            "stock_name": cand.record.stock_name,
            "title": cand.record.title,
            "board": cand.board,
            "stratum": cand.stratum,
            "matched_keyword": cand.matched_keyword,
            "window": cand.window,
            "publish_date": cand.record.publish_date,
            "publish_time": cand.record.publish_time,
            "publish_time_precision": cand.record.publish_time_precision,
            "source_url": cand.record.source_url,
            "pdf_url": cand.record.pdf_url,
            "size_kb": cand.record.size_kb,
            "supplemented": True,
        })
        existing_ann.add(cand.record.source_ann_id)
    manifest["supplemented_at"] = iso_ts(now())
    path, digest = _write_manifest(manifest)
    return {
        "added": len(picked),
        "inserted": ok,
        "failed": failed,
        "total": len(manifest["items"]),
        "digest": digest,
        "path": str(path),
        "notes": notes,
    }


def run(conn: Any, client: PoliteClient, *, quota_scale: float = 1.0) -> dict[str, Any]:
    notes: list[str] = []
    existing_ids = {
        row[0] for row in conn.execute("SELECT event_id FROM event")
    }
    candidates = collect(client, existing_ids, notes)
    chosen = select(candidates, notes)
    if not chosen:
        raise RuntimeError("候选池为空")

    path, digest = freeze(chosen)
    print(f"样本已冻结: {path}（{len(chosen)} 条，指纹 {digest[:12]}）")
    stratum_counts = Counter(c.stratum for c in chosen)
    for s in STRATA:
        print(f"  {s.label:<18} {stratum_counts.get(s.key, 0):>3}/{s.quota}")

    ok, failed = ingest(conn, client, chosen, notes)
    return {
        "chosen": len(chosen),
        "inserted": ok,
        "failed": failed,
        "digest": digest,
        "path": str(path),
        "stratum_counts": dict(stratum_counts),
        "notes": notes,
    }
