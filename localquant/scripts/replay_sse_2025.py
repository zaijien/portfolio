"""Offline acceptance replay of persisted predictions and the SSE 2025 candidate set."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from dataclasses import replace
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from quant import h3, market
from quant.calendar_source import load_calendar_source
from quant.windows import forward_window
from web import server


REFERENCE = "pred-2fcb0489b27b4ce3"
BAR_COLUMNS = ["date", "open", "high", "low", "close", "volume"]
HOLDINGS = (1, 3, 5)


@lru_cache(maxsize=None)
def local_bars(symbol: str) -> tuple[pd.DataFrame, set[str]]:
    frames = []
    tag = symbol.replace(".", "_")
    for path in sorted(market.CACHE_DIR.glob(f"{tag}_*_fqt0.parquet")):
        _, _, start, end, _ = path.stem.split("_")
        frame = pd.read_parquet(path)
        if not frame.empty and market._invalid_bars(frame, start, end) is None:
            frames.append(frame[BAR_COLUMNS])
    if not frames:
        return pd.DataFrame(columns=BAR_COLUMNS), set()
    # Equal copies are interchangeable. Dates with conflicting OHLCV are excluded.
    bars = pd.concat(frames, ignore_index=True).drop_duplicates()
    conflicts = set(bars.loc[bars["date"].duplicated(keep=False), "date"])
    return bars[~bars["date"].isin(conflicts)].sort_values("date"), conflicts


def main() -> None:
    with server.connect(server.DEFAULT_DB) as original, sqlite3.connect(":memory:") as copy:
        original.backup(copy)
        copy.row_factory = sqlite3.Row
        source = load_calendar_source("SSE")
        assert source.verified and source.calendar and source.coverage
        calendar = source.calendar
        predictions = [dict(row) for row in copy.execute("""
            SELECT p.*, e.stock_code, e.publish_date
            FROM prediction p JOIN event e USING(event_id)
            WHERE substr(e.stock_code, 1, 2) IN ('60','68')
              AND e.publish_date BETWEEN '2025-01-01' AND '2025-12-31'
            ORDER BY p.analysis_version, e.publish_date, p.prediction_id
        """)]
        reference = next(p for p in predictions if p["prediction_id"] == REFERENCE)
        official = [
            row["prediction_id"] for row in copy.execute(
                "SELECT prediction_id FROM prediction WHERE analysis_version='v1' AND window_status='valid'"
            )
        ]
        assert official == [REFERENCE], official
        cfg = replace(h3.H3Config(), market_data_revision="offline-acceptance-2025-v1")

        def read_local(conn, client, security, beg, end, adjust=0):
            assert adjust == 0
            bars, _ = local_bars(security.symbol("eastmoney"))
            return bars[bars["date"].between(market.to_iso(beg), market.to_iso(end))].copy()

        with patch.object(market, "cached_daily_security", side_effect=read_local):
            replay = h3.run_h3(copy, None, cfg=cfg, verbose=False, calendar_source=source)

        details = server.run_detail(original, reference["event_id"], f"news:{reference['run_id']}")
        historical = {row["holding_days"]: row for row in details["judgments"]}
        reproduced = [dict(row) for row in copy.execute("""
            SELECT holding_days, entry_date, exit_date, stock_return, benchmark_return,
                   excess_return, within_band
            FROM judgment WHERE experiment_id=? AND prediction_id=? ORDER BY holding_days
        """, (replay["experiment_id"], REFERENCE))]
        assert replay["judgment_rows_persisted"] == len(reproduced) == len(HOLDINGS)
        for row in reproduced:
            stored = historical[row["holding_days"]]
            for field in ("entry_date", "exit_date", "within_band"):
                assert row[field] == stored[field], field
            for field in ("stock_return", "benchmark_return", "excess_return"):
                assert math.isclose(row[field], stored[field], abs_tol=1e-12), field

        index_bars, index_conflicts = local_bars(market.INDEX_SECID)
        counts = Counter()
        candidates = []
        for pred in predictions:
            anchor = pred["publish_date"]
            version = pred["analysis_version"]
            window = forward_window(
                event_date=anchor, horizon=pred["horizon_days"], calendar=calendar.dates,
                calendar_version=source.version, coverage=source.coverage,
            )
            if pred is reference:
                assert (window.start, window.end) == (pred["window_start"], pred["window_end"])
            row = {
                "prediction_id": pred["prediction_id"], "event_id": pred["event_id"],
                "version": version, "stock": pred["stock_code"], "date": anchor,
                "stored_status": pred["window_status"], "window_status": window.status,
                "window_start": window.start, "window_end": window.end,
            }
            candidates.append(row)
            cutoff = pred["information_cutoff_at"]
            row["cutoff"] = cutoff
            row["cutoff_precedes_window"] = bool(
                cutoff and window.start and datetime.fromisoformat(cutoff).tzinfo
                and datetime.fromisoformat(cutoff).date() < date.fromisoformat(window.start)
            )

            if window.status != "valid":
                row["result"] = window.reason or window.status
            elif calendar.shift(anchor, 1) != window.start:
                row["result"] = "judgment_anchor_differs_from_prediction"
            else:
                last = calendar.shift(window.start, max(HOLDINGS))
                bars, conflicts = local_bars(market.secid(pred["stock_code"]))
                required = {window.start, *(calendar.shift(window.start, h) for h in HOLDINGS)}
                if last is None or source.coverage.verified_version(anchor, last, source.version) is None:
                    row["result"] = "judgment_window_unverified"
                elif required & (conflicts | index_conflicts):
                    row["result"] = "conflicting_local_bars"
                elif not required <= set(bars["date"]) or not required <= set(index_bars["date"]):
                    row["result"] = "missing_local_bars"
                else:
                    row["result"] = "reproduced"
                    row["judgments"] = [
                        h3.judgment_return(bars=bars, index_bars=index_bars, cal=calendar,
                                           publish_date=anchor, holding_days=holding)
                        for holding in HOLDINGS
                    ]
                    assert all(row["judgments"])
            counts[version, row["result"]] += 1

    print(json.dumps({
        "reference": {"id": REFERENCE, "event_id": reference["event_id"],
                      "run_id": reference["run_id"], "window": [reference["window_start"], reference["window_end"]],
                      "cutoff": reference["information_cutoff_at"], "signals": replay["n_signals"],
                      "execution_rows": replay["n_outcomes"], "judgments": reproduced},
        "counts": [{"version": v, "result": result, "n": n} for (v, result), n in sorted(counts.items())],
        "candidates": candidates,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
