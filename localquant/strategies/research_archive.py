"""Task-local announcement originals and their research provenance."""

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import re

from agents.news_replay import ARCHIVE, ROOT
from agents.strategy_research import save_report
from data_layer.sources import eastmoney
from store.db import connect
from store.timeutil import iso_ts, now


def discover_announcements(client, codes: list[str], start: str, end: str) -> tuple[list[dict], dict]:
    events = {}
    checks = {}
    for code in codes:
        count = 0
        status = "search_finished_or_page_limit"
        try:
            for item in eastmoney.iter_records(client, stock_code=code, pages=10):
                if item.publish_date < start:
                    status = "reached_start_of_range"
                    break
                if item.stock_code != code or item.publish_date > end or not re.fullmatch(r"[A-Za-z0-9]+", item.source_ann_id):
                    continue
                event_id = f"eastmoney-{item.source_ann_id}"
                events[event_id] = {
                    "event_id": event_id, "stock_code": code, "title": item.title,
                    "publish_date": item.publish_date, "publish_time": item.publish_time,
                    "publish_time_precision": item.publish_time_precision, "ingest_time": iso_ts(now()),
                    "timestamp_confidence": item.timestamp_confidence, "source": item.source,
                    "source_url": item.source_url, "pdf_url": item.pdf_url,
                    "revision_no": int(any(word in item.title for word in ("更正", "修订", "更新后"))),
                }
                count += 1
        except (OSError, RuntimeError, ValueError) as exc:
            checks[code] = {"status": "search_failed", "candidates": count, "reason": str(exc)}
        else:
            checks[code] = {"status": status, "candidates": count, "max_pages": 10}
    return list(events.values()), checks


def download_original(client, directory: Path, event: dict) -> tuple[dict, Path]:
    response = client.get(event["pdf_url"])
    content = response.content
    if response.status_code != 200 or not content.startswith(b"%PDF-"):
        raise ValueError("公告原文无法下载或返回的文件不是 PDF")
    checksum = sha256(content).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{checksum}.pdf"
    if not path.is_file():
        path.write_bytes(content)
    return {**event, "raw_path": str(path.resolve()), "raw_sha256": checksum}, directory


def archive_announcements(db: Path, directory: Path, signals, coverage: dict) -> None:
    mode = coverage.get("announcement_mode", "recorded_in_time")
    audit = coverage["announcements"].get("audit", [])
    external = {row["event_id"]: row for row in audit
                if row["event_id"].startswith("eastmoney-") and (directory / f'{row["pdf_sha256"]}.pdf').is_file()}
    keys = [signal.id.removeprefix("replay:") for signal in signals if signal.id.removeprefix("replay:") not in external]
    events = {}
    if keys:
        marks = ",".join("?" for _ in keys)
        conditions = (f"e.event_id IN ({marks})" if mode == "historically_reconstructed"
                      else f"p.prediction_id IN ({marks})")
        join = "" if mode == "historically_reconstructed" else "JOIN prediction p USING (event_id)"
        signal_column = "e.event_id" if mode == "historically_reconstructed" else "p.prediction_id"
        with closing(connect(db, readonly=True)) as handle:
            events = {row["signal_key"]: dict(row) for row in handle.execute(f"""
                SELECT {signal_column} AS signal_key, e.event_id, e.source_url, e.publish_date,
                       e.publish_time, e.publish_time_precision, e.raw_path, e.raw_sha256
                FROM event e {join} WHERE {conditions}
            """, keys)}
    entries = []
    for signal in signals:
        key = signal.id.removeprefix("replay:")
        record = external.get(key) or events.get(key, {})
        checksum = record.get("pdf_sha256") or record.get("raw_sha256")
        destination = directory / f"{checksum}.pdf" if checksum and re.fullmatch(r"[a-f0-9]{64}", checksum) else None
        status = "original_unavailable"
        if destination and not destination.is_file() and key not in external and record.get("raw_path"):
            source = (ROOT / record["raw_path"]).resolve()
            if source.is_relative_to(ARCHIVE.resolve()) and source.is_file():
                content = source.read_bytes()
                if content.startswith(b"%PDF-") and sha256(content).hexdigest() == checksum:
                    directory.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(content)
        if destination and destination.is_file() and sha256(destination.read_bytes()).hexdigest() == checksum:
            status = "archived"
        entries.append({"signal": signal.as_record(), "event_id": record.get("event_id"),
                        "source_url": record.get("source_url"), "publish_date": record.get("publish_date"),
                        "published_at": record.get("published_at", record.get("publish_time")),
                        "pdf_sha256": checksum, "file": destination.name if status == "archived" else None,
                        "status": status})
    save_report(directory / "index.json", {"announcement_mode": mode, "sources": coverage["announcements"],
                                           "signals": entries})
