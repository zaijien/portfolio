"""A4：行情缓存不得写入空结果（缓存投毒）。

原实现把空 DataFrame 也 `to_parquet`，一次接口异常就会让该区间
被永久标记为"无数据"，后续调用全部读到空且不再重试。
"""

from __future__ import annotations

import threading

import pandas as pd
import pytest

from quant import market


class _Client:
    """假客户端：PoliteClient 只用 get()，这里不需要真的发请求。"""


def _frame(dates: list[str]) -> pd.DataFrame:
    return pd.DataFrame({
        "date": dates, "open": [10.0] * len(dates), "close": [10.1] * len(dates),
        "high": [10.2] * len(dates), "low": [9.9] * len(dates),
        "volume": [1e6] * len(dates),
    })


@pytest.fixture()
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(market, "CACHE_DIR", tmp_path)
    return tmp_path


def test_empty_result_is_not_cached(cache_dir, monkeypatch) -> None:
    monkeypatch.setattr(market, "fetch_daily", lambda *a, **k: pd.DataFrame(columns=market.COLUMNS))

    frame = market.cached_daily(_Client(), code="300035", beg="20250101", end="20250131")
    assert frame.empty
    assert list(cache_dir.glob("*.parquet")) == []


def test_failed_call_does_not_poison_cache(cache_dir, monkeypatch) -> None:
    """先失败（空），再成功：缓存里必须是成功的数据，不是空表。"""
    calls = {"n": 0}

    def _fetch(*args, **kwargs):
        calls["n"] += 1
        return pd.DataFrame(columns=market.COLUMNS) if calls["n"] == 1 else _frame(["2025-01-02"])

    monkeypatch.setattr(market, "fetch_daily", _fetch)

    first = market.cached_daily(_Client(), code="300035", beg="20250101", end="20250131")
    assert first.empty

    second = market.cached_daily(_Client(), code="300035", beg="20250101", end="20250131")
    assert len(second) == 1

    # 第三次应该命中缓存，不再调用接口
    third = market.cached_daily(_Client(), code="300035", beg="20250101", end="20250131")
    assert calls["n"] == 2
    assert len(third) == 1


def test_existing_empty_cache_file_is_ignored(cache_dir, monkeypatch) -> None:
    """历史遗留的空缓存文件不能当作有效缓存。"""
    path = cache_dir / "0_300035_20250101_20250131_fqt0.parquet"
    pd.DataFrame(columns=market.COLUMNS).to_parquet(path, index=False)

    called = {"n": 0}

    def _fetch(*args, **kwargs):
        called["n"] += 1
        return _frame(["2025-01-02"])

    monkeypatch.setattr(market, "fetch_daily", _fetch)
    frame = market.cached_daily(_Client(), code="300035", beg="20250101", end="20250131")

    assert called["n"] == 1        # 没有拿空文件当命中
    assert len(frame) == 1
    assert len(pd.read_parquet(path)) == 1   # 空文件已被真实数据替换


def test_corrupt_cache_file_is_ignored(cache_dir, monkeypatch) -> None:
    path = cache_dir / "0_300035_20250101_20250131_fqt0.parquet"
    path.write_bytes(b"not a parquet file")

    monkeypatch.setattr(market, "fetch_daily", lambda *a, **k: _frame(["2025-01-02"]))
    frame = market.cached_daily(_Client(), code="300035", beg="20250101", end="20250131")
    assert len(frame) == 1


def test_cache_write_is_atomic(cache_dir, monkeypatch) -> None:
    """写入过程中不得留下 .parquet 半成品；临时文件用完即删。"""
    monkeypatch.setattr(market, "fetch_daily", lambda *a, **k: _frame(["2025-01-02"]))
    market.cached_daily(_Client(), code="300035", beg="20250101", end="20250131")

    assert list(cache_dir.glob("*.tmp")) == []
    assert len(list(cache_dir.glob("*.parquet"))) == 1


# ---------------------------------------------------------------------------
# 并发写同一缓存键（Codex 复核意见）
# ---------------------------------------------------------------------------


def test_concurrent_writes_same_key_do_not_collide(cache_dir, monkeypatch) -> None:
    """两个线程同时写同一缓存键：不得互相覆盖失败，不得残留 .tmp。"""
    frames = [_frame(["2025-01-02"]), _frame(["2025-01-02", "2025-01-03"])]
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _write(index: int) -> None:
        try:
            barrier.wait(timeout=5)
            market._write_cached(frames[index], cache_dir / "0_300035_20250101_20250131_fqt0.parquet")
        except BaseException as exc:  # noqa: BLE001 - 记录后断言
            errors.append(exc)

    threads = [threading.Thread(target=_write, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    saved = pd.read_parquet(cache_dir / "0_300035_20250101_20250131_fqt0.parquet")
    assert len(saved) in (1, 2)          # 是两次写入之一的完整结果，不是拼接/半写
    assert list(cache_dir.glob("*.tmp")) == []


def test_failed_write_keeps_existing_cache_readable(cache_dir, monkeypatch) -> None:
    """写入失败时只清理本次临时文件，已有缓存不受影响。"""
    path = cache_dir / "0_300035_20250101_20250131_fqt0.parquet"
    market._write_cached(_frame(["2025-01-02"]), path)

    def _boom(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(pd.DataFrame, "to_parquet", _boom, raising=True)
    with pytest.raises(OSError):
        market._write_cached(_frame(["2025-01-03"]), path)

    monkeypatch.undo()
    assert list(cache_dir.glob("*.tmp")) == []      # 临时文件已清理
    saved = pd.read_parquet(path)
    assert saved["date"].tolist() == ["2025-01-02"]  # 旧缓存仍可读


def test_concurrent_cached_daily_calls(cache_dir, monkeypatch) -> None:
    """并发调用 cached_daily：都未命中时各自取数，最终缓存可用。"""
    calls = {"n": 0}
    lock = threading.Lock()

    def _fetch(*args, **kwargs):
        with lock:
            calls["n"] += 1
        return _frame(["2025-01-02"])

    monkeypatch.setattr(market, "fetch_daily", _fetch)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            barrier.wait(timeout=5)
            market.cached_daily(_Client(), code="300035", beg="20250101", end="20250131")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    assert len(pd.read_parquet(cache_dir / "0_300035_20250101_20250131_fqt0.parquet")) == 1
    assert list(cache_dir.glob("*.tmp")) == []


def _daily():
    return market.cached_daily(_Client(), code="300035", beg="20250101", end="20250131")


def test_provenance_round_trip_and_revision(cache_dir, monkeypatch):
    bars = _frame(["2025-01-02"])
    monkeypatch.setattr(market, "fetch_daily", lambda *a, **k: bars.copy())
    first = _daily().attrs[market.MARKET_PROVENANCE]
    assert first["status"] == "recorded"
    assert first["secid"] == "0.300035"
    assert first["requested_start"] == "20250101"
    assert first["fetched_at"].endswith("+00:00")
    assert _daily().attrs[market.MARKET_PROVENANCE] == first

    path = next(cache_dir.glob("*.parquet"))
    path.unlink()
    assert _daily().attrs[market.MARKET_PROVENANCE]["data_version"] == first["data_version"]
    path.unlink()
    bars.loc[0, "close"] = 10.15
    assert _daily().attrs[market.MARKET_PROVENANCE]["data_version"] != first["data_version"]


def test_legacy_provenance_and_invalid_cache_refresh(cache_dir, monkeypatch):
    path = cache_dir / "0_300035_20250101_20250131_fqt0.parquet"
    _frame(["2025-01-02"]).to_parquet(path, index=False)
    assert _daily().attrs[market.MARKET_PROVENANCE] == {"status": "unknown"}

    _frame(["2025-01-02", "2025-01-02"]).to_parquet(path, index=False)
    monkeypatch.setattr(market, "fetch_daily", lambda *a, **k: _frame(["2025-01-03"]))
    assert _daily()["date"].tolist() == ["2025-01-03"]
    assert _daily().attrs[market.MARKET_PROVENANCE]["status"] == "recorded"


@pytest.mark.parametrize(("dates", "close", "reason"), [
    (["2025-01-03", "2025-01-02"], 10.1, "unordered_or_duplicate_dates"),
    (["2025-02-01"], 10.1, "date_outside_request"),
    (["2025-01-02"], 11, "inconsistent_ohlc"),
])
def test_invalid_feed_is_not_cached(cache_dir, monkeypatch, dates, close, reason):
    bars = _frame(dates)
    bars["close"] = close
    monkeypatch.setattr(market, "fetch_daily", lambda *a, **k: bars)
    with pytest.raises(market.MarketDataError, match=reason):
        _daily()
    assert list(cache_dir.glob("*.parquet")) == []


def test_integrity_reports_gap_against_matching_calendar(cache_dir, monkeypatch):
    from quant.coverage import CoverageManifest, CoverageSpan, VERIFIED

    days = ["2025-01-02", "2025-01-03"]
    manifest = CoverageManifest("SSE", "sse-test", (
        CoverageSpan("2025-01-01", "2025-01-03", VERIFIED),
    ))
    monkeypatch.setattr(market, "find_manifest", lambda _: manifest)
    monkeypatch.setattr(market, "load_calendar_from_cache", lambda _: (days, "sse-test"))
    monkeypatch.setattr(market, "fetch_daily", lambda *a, **k: _frame(days[:1]))
    result = market.cached_daily(_Client(), code="600000", beg="20250101", end="20250103")
    integrity = result.attrs[market.MARKET_INTEGRITY]
    assert integrity["status"] == "partial"
    assert integrity["missing_dates"] == ["2025-01-03"]
    monkeypatch.setattr(market, "load_calendar_from_cache", lambda _: (days, "changed"))
    result = market.cached_daily(_Client(), code="600000", beg="20250101", end="20250103")
    assert result.attrs[market.MARKET_INTEGRITY]["status"] == "unverified"


def test_archive_legacy_preserves_ambiguous_identity(cache_dir):
    legacy = "000001_20250101_20250131_fqt0.parquet"
    canonical = "1_" + legacy
    (cache_dir / legacy).write_bytes(b"unknown identity")
    (cache_dir / canonical).write_bytes(b"index")
    assert market.archive_legacy_cache(cache_dir) == [legacy]
    assert (cache_dir / "legacy" / legacy).read_bytes() == b"unknown identity"
    assert (cache_dir / canonical).read_bytes() == b"index"
    assert market.archive_legacy_cache(cache_dir) == []


@pytest.fixture
def verified_days(monkeypatch):
    days = ["2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07"]

    def coverage(sid, beg, end):
        if sid.startswith("1."):
            return [day for day in days if beg <= market.to_compact(day) <= end], "sse-test"
        return None

    monkeypatch.setattr(market, "_verified_dates", coverage)
    return days


def test_reuse_superset_and_fetch_only_trading_day_gap(cache_dir, monkeypatch, verified_days):
    calls = []

    def fetch(client, *, beg, end, **kwargs):
        calls.append((beg, end))
        return _frame([day for day in verified_days if beg <= market.to_compact(day) <= end])

    monkeypatch.setattr(market, "fetch_daily", fetch)
    market.cached_daily(_Client(), code="600000", beg="20250102", end="20250103")
    sliced = market.cached_daily(_Client(), code="600000", beg="20250103", end="20250103")
    assert sliced["date"].tolist() == ["2025-01-03"]
    assert calls == [("20250102", "20250103")]

    # An exact legacy file for the gap must not supply untraceable rows.
    _frame(verified_days[2:]).to_parquet(cache_dir / "1_600000_20250106_20250107_fqt0.parquet")
    combined = market.cached_daily(_Client(), code="600000", beg="20250102", end="20250107")
    assert combined["date"].tolist() == verified_days
    assert calls == [("20250102", "20250103"), ("20250106", "20250107")]
    assert combined.attrs[market.MARKET_INTEGRITY]["status"] == "complete"
    assert combined.attrs[market.MARKET_PROVENANCE]["status"] == "composed"
    assert len(combined.attrs[market.MARKET_PROVENANCE]["sources"]) == 2
    assert len(list(cache_dir.glob("*.parquet"))) == 2


def test_reuse_skips_unknown_source_and_unverified_exchange(cache_dir, monkeypatch, verified_days):
    _frame(verified_days).to_parquet(cache_dir / "1_600000_20250102_20250107_fqt0.parquet")
    calls = []

    def fetch(client, *, code, beg, end, **kwargs):
        calls.append((code, beg, end))
        return _frame([day for day in verified_days if beg <= market.to_compact(day) <= end])

    monkeypatch.setattr(market, "fetch_daily", fetch)
    market.cached_daily(_Client(), code="600000", beg="20250103", end="20250103")
    market.cached_daily(_Client(), code="300035", beg="20250102", end="20250107")
    market.cached_daily(_Client(), code="300035", beg="20250103", end="20250103")
    assert calls == [
        ("600000", "20250103", "20250103"),
        ("300035", "20250102", "20250107"),
        ("300035", "20250103", "20250103"),
    ]


def test_empty_gap_stays_partial_and_is_retried(cache_dir, monkeypatch, verified_days):
    calls = []

    def fetch(client, *, beg, end, **kwargs):
        calls.append((beg, end))
        return _frame(verified_days[:2] if beg == "20250102" else [])

    monkeypatch.setattr(market, "fetch_daily", fetch)
    market.cached_daily(_Client(), code="600000", beg="20250102", end="20250103")
    for _ in range(2):
        result = market.cached_daily(_Client(), code="600000", beg="20250102", end="20250107")
        assert result["date"].tolist() == verified_days[:2]
        assert result.attrs[market.MARKET_INTEGRITY]["status"] == "partial"
    assert calls == [("20250102", "20250103"), ("20250106", "20250107"), ("20250106", "20250107")]
    assert len(list(cache_dir.glob("*.parquet"))) == 1


def test_run_scope_shares_parallel_market_requests(cache_dir, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import time

    scope = market.MarketRequestScope()
    fetching = threading.Event()
    release = threading.Event()
    calls = []

    def fetch(*args, **kwargs):
        calls.append(kwargs)
        fetching.set()
        assert release.wait(5)
        return _frame(["2025-01-02"])

    def request():
        with scope.activate("2025-02-01T16:00:00+08:00"):
            return _daily()

    monkeypatch.setattr(market, "fetch_daily", fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(request)
        try:
            assert fetching.wait(5)
            second = pool.submit(request)
            deadline = time.monotonic() + 5
            while not scope.shared_requests and time.monotonic() < deadline:
                time.sleep(0.01)
            assert scope.shared_requests == 1
        finally:
            release.set()
        left, right = first.result(), second.result()
    assert len(calls) == 1
    left.loc[0, "close"] = 0
    left.attrs[market.MARKET_PROVENANCE]["secid"] = "changed"
    assert right.loc[0, "close"] == 10.1
    assert right.attrs[market.MARKET_PROVENANCE]["secid"] == "0.300035"


def test_scope_enforces_cutoff_and_allows_error_retry(cache_dir, monkeypatch):
    scope = market.MarketRequestScope()
    calls = []

    def fetch(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise market.MarketDataError("temporary error")
        return _frame(["2025-01-02"])

    monkeypatch.setattr(market, "fetch_daily", fetch)
    with scope.activate("2025-01-31T06:59:00+00:00"):
        with pytest.raises(market.MarketDataError, match="截止时间"):
            _daily()
    assert calls == []
    with scope.activate("2025-01-31T07:00:00+00:00"):
        with pytest.raises(market.MarketDataError, match="temporary error"):
            _daily()
        assert _daily()["date"].tolist() == ["2025-01-02"]
    assert len(calls) == 2
