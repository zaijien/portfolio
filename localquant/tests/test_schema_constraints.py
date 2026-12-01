"""阶段二验收：四张核心表的约束是否真的拦得住错误写入。

这些测试不是在测 SQLite，而是在测**研究纪律是否被强制**：
只追加、预注册锁定、时间精度不可虚报、as_of 必填。
约束一旦被绕过，后续所有回测结论都不可信，所以这里宁严勿宽。
"""

from __future__ import annotations

import sqlite3

import pytest

from store import rules
from store.db import apply_migrations, table_names, trigger_names
from store.timeutil import iso_ts, now, parse_ts

from conftest import (  # noqa: E402  (pytest 会把 tests/ 加入 sys.path)
    insert_event,
    insert_hypothesis,
    insert_run,
    make_event,
)

# ---------------------------------------------------------------------------
# 迁移
# ---------------------------------------------------------------------------


def test_migration_creates_four_core_tables(conn: sqlite3.Connection) -> None:
    names = set(table_names(conn))
    assert {"event", "hypothesis", "run", "prediction"} <= names
    assert "schema_migrations" in names


def test_migration_records_itself(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT migration_id FROM schema_migrations ORDER BY 1").fetchall()
    assert [r["migration_id"] for r in rows] == [
        "001_core_tables",
        "002_hardening",
        "003_publish_date",
        "004_h3_experiment",
        "005_signal_semantics",
        "006_judgment",
        "007_v3_probabilities",
        "008_security_and_eval",
        "009_correctness_layers",
        "010_combo",
        "011_combo_notes",
        "012_relation_claim_nullable",
        "013_predicate_vocab_market",
        "014_predicate_vocab_event",
        "015_claim_subject_nullable",
        "016_fix_child_fks",
        "017_prediction_window",
        "018_prediction_window_status",
        "019_security_history",
    ]


def test_migration_is_idempotent(conn: sqlite3.Connection) -> None:
    assert apply_migrations(conn) == []
    triggers = set(trigger_names(conn))
    # event / run / prediction / outcome / experiment / judgment 各 2 个（UPDATE + DELETE）
    # + hypothesis 2 个 + prediction 6 个（data_version / 信号取值 / buy 需 up / v3 概率 / v3 无动作 / v3 推翻条件）
    # hypothesis 故意没有 UPDATE 拦截：状态流转（registered -> testing -> rejected）是允许的。
    assert len(triggers) == 47, sorted(triggers)


# ---------------------------------------------------------------------------
# 只追加：event
# ---------------------------------------------------------------------------


def test_event_update_is_rejected(conn: sqlite3.Connection) -> None:
    insert_event(conn)
    with pytest.raises(sqlite3.IntegrityError, match="只追加"):
        conn.execute("UPDATE event SET stock_code = '000001' WHERE event_id = 'E0001'")


def test_event_delete_is_rejected(conn: sqlite3.Connection) -> None:
    insert_event(conn)
    with pytest.raises(sqlite3.IntegrityError, match="只追加"):
        conn.execute("DELETE FROM event WHERE event_id = 'E0001'")


def test_event_correction_uses_new_row(conn: sqlite3.Connection) -> None:
    """更正公告表达为新增一行并指向原记录，而不是改原行。"""
    insert_event(conn)
    insert_event(
        conn,
        event_id="E0002",
        revision_no=1,
        supersedes_event_id="E0001",
        content_hash="1" * 64,
        raw_sha256="1" * 64,
        source_url="https://example.com/a_v2.pdf",
    )
    rows = conn.execute("SELECT event_id, revision_no FROM event ORDER BY event_id").fetchall()
    assert [(r["event_id"], r["revision_no"]) for r in rows] == [("E0001", 0), ("E0002", 1)]


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"revision_no": 1}, "修订版必须指向前身"),
        ({"supersedes_event_id": "E0001"}, "首版不得声称有前身"),
    ],
)
def test_event_revision_invariants(
    conn: sqlite3.Connection, overrides: dict[str, object], reason: str
) -> None:
    insert_event(conn)  # 供 supersedes 外键引用
    with pytest.raises(sqlite3.IntegrityError):
        insert_event(
            conn,
            event_id="E0002",
            raw_sha256="2" * 64,
            source_url="https://example.com/b.pdf",
            **overrides,
        )


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"publish_time": "2024-04-28T18:09:00+08:00"}, "ingest 早于 publish"),
        ({"event_type": ""}, "event_type 不得为空串"),
    ],
)
def test_event_rejects_impossible_times(
    conn: sqlite3.Connection, overrides: dict[str, object], reason: str
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        insert_event(conn, **overrides)


# ---------------------------------------------------------------------------
# 只追加：run / prediction
# ---------------------------------------------------------------------------


def test_run_update_is_rejected(conn: sqlite3.Connection) -> None:
    insert_run(conn)
    with pytest.raises(sqlite3.IntegrityError, match="只追加"):
        conn.execute("UPDATE run SET cost_usd = 0.0 WHERE run_id = 'R0001'")


def test_cache_hit_cannot_have_token_cost(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        insert_run(conn, cache_hit=1)


def test_cache_hit_without_cost_is_allowed(conn: sqlite3.Connection) -> None:
    insert_run(conn, cache_hit=1, tokens_in=None, tokens_out=None, cost_usd=None)
    row = conn.execute("SELECT cache_hit FROM run").fetchone()
    assert row["cache_hit"] == 1


def _insert_prediction(conn: sqlite3.Connection, **overrides: object) -> None:
    row: dict[str, object] = {
        "prediction_id": "P0001",
        "run_id": "R0001",
        "event_id": "E0001",
        "hypothesis_id": None,
        "as_of": "2024-04-28T19:00:00+08:00",
        "direction": "up",
        "horizon_days": 5,
        "p_up": 0.6,
        "confidence": 0.5,
        "evidence_json": "[]",
        "counter_evidence_json": None,
        "uncertainty_json": "[]",
        "data_version": "dv-2024-04-28",
        "created_at": "2024-04-28T19:00:00+08:00",
    }
    row.update(overrides)
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO prediction ({columns}) VALUES ({placeholders})", tuple(row.values())
    )
    conn.commit()


def test_prediction_rejects_unknown_run(conn: sqlite3.Connection) -> None:
    insert_event(conn)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        _insert_prediction(conn)


def test_prediction_update_is_rejected(conn: sqlite3.Connection) -> None:
    insert_event(conn)
    insert_run(conn)
    _insert_prediction(conn)
    with pytest.raises(sqlite3.IntegrityError, match="只追加"):
        conn.execute("UPDATE prediction SET direction = 'down' WHERE prediction_id = 'P0001'")


# ---------------------------------------------------------------------------
# 预注册锁定：hypothesis
# ---------------------------------------------------------------------------


def test_hypothesis_core_fields_are_locked(conn: sqlite3.Connection) -> None:
    insert_hypothesis(conn)
    with pytest.raises(sqlite3.IntegrityError, match="预注册"):
        conn.execute(
            "UPDATE hypothesis SET statement = '改一个更好看的说法' WHERE hypothesis_id = 'H-2026-001'"
        )


def test_hypothesis_status_transition_is_allowed(conn: sqlite3.Connection) -> None:
    insert_hypothesis(conn)
    conn.execute(
        "UPDATE hypothesis SET status = 'testing' WHERE hypothesis_id = 'H-2026-001'"
    )
    conn.execute(
        "UPDATE hypothesis SET status = 'rejected', closed_at = '2026-12-01T00:00:00+08:00' "
        "WHERE hypothesis_id = 'H-2026-001'"
    )
    row = conn.execute("SELECT status FROM hypothesis").fetchone()
    assert row["status"] == "rejected"


def test_hypothesis_cannot_be_deleted(conn: sqlite3.Connection) -> None:
    insert_hypothesis(conn)
    with pytest.raises(sqlite3.IntegrityError, match="不可删除"):
        conn.execute("DELETE FROM hypothesis WHERE hypothesis_id = 'H-2026-001'")


def test_hypothesis_revision_must_point_to_original(conn: sqlite3.Connection) -> None:
    insert_hypothesis(conn)
    insert_hypothesis(
        conn,
        hypothesis_id="H-2026-001b",
        revision_of="H-2026-001",
        statement="用 5 日窗口改 10 日窗口（看过数据后的修订，必须留痕）",
    )
    rows = conn.execute("SELECT hypothesis_id, revision_of FROM hypothesis ORDER BY 1").fetchall()
    assert [(r["hypothesis_id"], r["revision_of"]) for r in rows] == [
        ("H-2026-001", None),
        ("H-2026-001b", "H-2026-001"),
    ]


# ---------------------------------------------------------------------------
# 核心：SQL CHECK 与 Python 规则必须完全一致
# ---------------------------------------------------------------------------

PARITY_CASES = [
    # (precision, confidence, publish_time, 期望是否合法)
    ("minute", 0.95, "2024-04-28T18:05:00+08:00", True),
    ("minute", 0.96, "2024-04-28T18:05:00+08:00", False),
    ("minute", 0.90, None, False),
    ("minute", -0.01, "2024-04-28T18:05:00+08:00", False),
    ("minute", 1.01, "2024-04-28T18:05:00+08:00", False),
    ("day", 0.50, None, True),
    # day 精度不得携带时刻：能给出时刻就应标 minute（migration 003）
    ("day", 0.50, "2024-04-28T00:00:00+08:00", False),
    ("day", 0.51, None, False),
    ("unknown", 0.0, None, True),
    ("unknown", 0.10, None, False),
    ("unknown", 0.0, "2024-04-28T00:00:00+08:00", False),
]


@pytest.mark.parametrize(("precision", "confidence", "publish_time", "should_pass"), PARITY_CASES)
def test_python_rules_match_sql_check(
    conn: sqlite3.Connection,
    precision: str,
    confidence: float,
    publish_time: str | None,
    should_pass: bool,
) -> None:
    """两侧规则必须在每一个边界上给出相同结论。

    SQL 与 Python 各写一份是刻意的（数据库要能自我保护，应用要能在写入前给出可读错误），
    代价是可能漂移——这个测试就是漂移检测器。
    """
    python_ok = True
    try:
        rules.check(precision, confidence, publish_time)
    except rules.PrecisionRuleError:
        python_ok = False

    sql_ok = True
    try:
        insert_event(
            conn,
            # 本测试只考察「精度 / 置信度 / 发布时间」三者关系，
            # 故把 event_time 留空，避免被 event_time <= publish_time 这条无关约束干扰。
            event_time=None,
            publish_time_precision=precision,
            timestamp_confidence=confidence,
            publish_time=publish_time,
        )
    except sqlite3.IntegrityError:
        sql_ok = False

    assert python_ok == should_pass, f"Python 规则判断错误: {precision}/{confidence}/{publish_time}"
    assert sql_ok == should_pass, f"SQL 约束判断错误: {precision}/{confidence}/{publish_time}"
    assert python_ok == sql_ok, "SQL 与 Python 规则已漂移，必须同步修改两侧"


def test_day_precision_may_leave_publish_time_empty(conn: sqlite3.Connection) -> None:
    """ADR-001 决策 2：只有日期就不许补 09:00 / 15:00，宁可留空。"""
    insert_event(
        conn,
        publish_time_precision="day",
        timestamp_confidence=0.5,
        publish_time=None,
    )
    row = conn.execute("SELECT publish_time, publish_time_precision FROM event").fetchone()
    assert row["publish_time"] is None
    assert row["publish_time_precision"] == "day"


def test_unknown_precision_is_not_backtestable(conn: sqlite3.Connection) -> None:
    insert_event(
        conn,
        publish_time_precision="unknown",
        timestamp_confidence=0.0,
        publish_time=None,
    )
    assert rules.is_backtestable("unknown") is False
    assert rules.is_backtestable("minute") is True
    assert rules.is_same_statistical_stratum("minute", "day") is False


# ---------------------------------------------------------------------------
# 时间工具
# ---------------------------------------------------------------------------


def test_iso_ts_rejects_naive_datetime() -> None:
    from datetime import datetime

    with pytest.raises(ValueError, match="时区"):
        iso_ts(datetime(2024, 4, 28, 18, 0))


def test_iso_ts_normalises_to_shanghai_offset() -> None:
    from datetime import timedelta, timezone

    utc = iso_ts(now().astimezone(timezone.utc))
    assert utc.endswith("+08:00")
    parsed = parse_ts(utc)
    assert parsed.tzinfo is not None
    # 往返不丢秒
    assert (parsed - parse_ts(iso_ts(parsed))).total_seconds() == 0


def test_iso_strings_sort_chronologically() -> None:
    """数据库里时间以字符串比较，必须保证字典序即时间序。"""
    from datetime import datetime, timedelta

    base = now()
    earlier = iso_ts(base)
    later = iso_ts(base + timedelta(minutes=1))
    assert earlier < later


# ---------------------------------------------------------------------------
# 002 收紧：F1 时间格式 / F4 去重 / F5 股票代码 / F7 event_time 可空
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "2024/4/28 18:05:00",
        "2024-04-28 18:05:00+08:00",
        "2024-04-28T18:05:00",          # 缺时区偏移
        "2024-04-28T18:05:00+00:00",    # 非 Asia/Shanghai 偏移
        "2024-04-28T18:05+08:00",       # 缺秒
        "",
    ],
)
def test_event_publish_time_format_is_enforced(conn: sqlite3.Connection, bad: str) -> None:
    """F1：格式一旦放松，字典序比较与 as_of 判断全部失真，所以必须在写入层拦住。"""
    with pytest.raises(sqlite3.IntegrityError):
        insert_event(conn, publish_time=bad)


@pytest.mark.parametrize("bad", ["600000.SH", "sh600000", "60000", "6000007", "", "60000a"])
def test_stock_code_format_is_enforced(conn: sqlite3.Connection, bad: str) -> None:
    """F5：三种写法混存会让同一只股票被当成三只。"""
    with pytest.raises(sqlite3.IntegrityError):
        insert_event(conn, stock_code=bad)


def test_duplicate_raw_file_is_rejected(conn: sqlite3.Connection) -> None:
    """F4：重复抓取是探针阶段的常态，必须靠唯一索引兜住，否则样本会悄悄膨胀。"""
    insert_event(conn)
    with pytest.raises(sqlite3.IntegrityError):
        insert_event(conn, event_id="E0002")  # 同 source + url + sha256


def test_event_time_may_be_null(conn: sqlite3.Connection) -> None:
    """F7：不知道事件发生时刻就留空，不得用 publish_time 顶替。"""
    insert_event(conn, event_time=None)
    row = conn.execute("SELECT event_time FROM event").fetchone()
    assert row["event_time"] is None


def test_event_time_must_not_be_after_publish_time(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        insert_event(conn, event_time="2024-04-28T19:00:00+08:00")


def test_instrument_board_is_constrained(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO instrument (stock_code, name, board, created_at) VALUES (?,?,?,?)",
        ("600000", "浦发银行", "sse_main", "2024-04-28T18:00:00+08:00"),
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO instrument (stock_code, name, board, created_at) VALUES (?,?,?,?)",
            ("000001", "平安银行", "main-board-ish", "2024-04-28T18:00:00+08:00"),
        )


def test_prediction_data_version_must_match_run(conn: sqlite3.Connection) -> None:
    """F2：预测挂在数据版本 A 的 run 上、却标着版本 B，会让实验归因整体错位。"""
    insert_event(conn)
    insert_run(conn)
    with pytest.raises(sqlite3.IntegrityError, match="data_version"):
        _insert_prediction(conn, data_version="dv-other-snapshot")


def test_format_validators_are_stricter_than_sql() -> None:
    """Python 侧必须是 SQL 的超集（更严），否则写入口有洞。"""
    assert rules.is_valid_iso_ts("2024-04-28T18:05:00+08:00") is True
    assert rules.is_valid_iso_ts("2024-04-28T18:05:00") is False
    # SQL 形状合法，Python 因无法解析日期而拒绝——这是允许且期望的不对称
    assert rules.is_valid_iso_ts("2024-13-45T18:05:00+08:00") is False
    assert rules.is_valid_date("2024-04-28") is True
    assert rules.is_valid_date("2024-4-28") is False
    assert rules.is_valid_stock_code("600000") is True
    assert rules.is_valid_stock_code("600000.SH") is False


def test_check_record_fields_rejects_bad_input() -> None:
    good = dict(
        stock_code="600000",
        event_time="2024-04-28T18:00:00+08:00",
        publish_time="2024-04-28T18:05:00+08:00",
        ingest_time="2024-04-28T18:07:30+08:00",
        raw_sha256="0" * 64,
    )
    rules.check_record_fields(**good)

    with pytest.raises(ValueError, match="stock_code"):
        rules.check_record_fields(**{**good, "stock_code": "sh600000"})
    with pytest.raises(ValueError, match="event_time"):
        rules.check_record_fields(**{**good, "event_time": "2024/4/28"})
    with pytest.raises(ValueError, match="raw_sha256"):
        rules.check_record_fields(**{**good, "raw_sha256": "abc"})


# ---------------------------------------------------------------------------
# 003：publish_date 与 publish_time 分离（DATA-PROBE-001 发现）
# ---------------------------------------------------------------------------


def test_publish_date_is_required(conn: sqlite3.Connection) -> None:
    row = make_event()
    row.pop("publish_date")
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(f"INSERT INTO event ({columns}) VALUES ({placeholders})", tuple(row.values()))


def test_publish_date_must_be_iso_date(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        insert_event(conn, publish_date="2024/04/28")


def test_publish_time_must_fall_on_publish_date(conn: sqlite3.Connection) -> None:
    """日期与时刻来自不同记录，是跨源拼接时的典型串行错误。"""
    with pytest.raises(sqlite3.IntegrityError):
        insert_event(conn, publish_date="2024-04-27")


def test_day_precision_keeps_date_but_drops_time(conn: sqlite3.Connection) -> None:
    """day 精度必须保留日期、丢弃时刻——否则日期也丢了，事件无法关联行情。"""
    insert_event(
        conn,
        publish_date="2024-04-28",
        publish_time=None,
        publish_time_precision="day",
        timestamp_confidence=0.4,
    )
    row = conn.execute("SELECT publish_date, publish_time FROM event").fetchone()
    assert row["publish_date"] == "2024-04-28"
    assert row["publish_time"] is None


def test_day_precision_must_not_carry_time(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        insert_event(conn, publish_time_precision="day", timestamp_confidence=0.4)


def _cninfo_item(announcement_time_ms: int) -> dict:
    return {
        "secCode": "600000",
        "secName": "测试",
        "announcementId": "1210000000",
        "announcementTitle": "关于回购股份的公告",
        "announcementTime": announcement_time_ms,
        "adjunctUrl": "finalpage/2024-04-30/1210000000.PDF",
        "adjunctSize": 128,
        "orgId": "gfbj0000000",
    }


def test_cninfo_midnight_is_downgraded_to_day() -> None:
    """巨潮用 00:00:00 表示「只有日期」。必须降级为 day，不得当成凌晨发布。"""
    from datetime import datetime

    from data_layer.sources import cninfo
    from store.timeutil import TZ

    midnight = datetime(2024, 4, 30, 0, 0, 0, tzinfo=TZ)
    record = cninfo.to_record(_cninfo_item(int(midnight.timestamp() * 1000)))
    assert record.publish_date == "2024-04-30"
    assert record.publish_time is None
    assert record.publish_time_precision == "day"
    assert record.timestamp_confidence <= 0.5


def test_cninfo_evening_time_is_kept() -> None:
    from datetime import datetime

    from data_layer.sources import cninfo
    from store.timeutil import TZ

    evening = datetime(2024, 4, 30, 20, 14, 0, tzinfo=TZ)
    record = cninfo.to_record(_cninfo_item(int(evening.timestamp() * 1000)))
    assert record.publish_date == "2024-04-30"
    assert record.publish_time is not None
    assert record.publish_time[11:16] == "20:14"
    assert record.publish_time_precision == "minute"


def test_eastmoney_prefers_display_time_date() -> None:
    """东财 notice_date 是「公告日期」，可能是次日；posted 日期以 display_time 为准。"""
    from data_layer.sources import eastmoney

    item = {
        "art_code": "AN123",
        "codes": [{"stock_code": "600000", "short_name": "测试"}],
        "title": "关于回购股份的公告",
        "display_time": "2024-04-29 17:55:37:209",
        "notice_date": "2024-04-30 00:00:00",
    }
    record = eastmoney.to_record(item, requested_code="600000")
    assert record.publish_date == "2024-04-29"
    assert record.publish_time_precision == "minute"
