"""研究工作台只读接口测试。

用临时数据库建最小 schema，验证查询口径：
分页/筛选、两套运行的合并与默认选择、缺失状态不被拼接。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from web import server

SCHEMA = """
CREATE TABLE event (
    event_id TEXT PRIMARY KEY, stock_code TEXT, event_type TEXT,
    publish_date TEXT, publish_time TEXT, publish_time_precision TEXT,
    ingest_time TEXT, source TEXT, source_url TEXT, raw_path TEXT,
    publish_time_precision_note TEXT, created_at TEXT
);
CREATE TABLE instrument (stock_code TEXT PRIMARY KEY, name TEXT);
CREATE TABLE run (
    run_id TEXT PRIMARY KEY, agent TEXT, status TEXT, started_at TEXT,
    model TEXT, cost_usd REAL, tokens_in INTEGER, tokens_out INTEGER
);
CREATE TABLE prediction (
    prediction_id TEXT PRIMARY KEY, run_id TEXT, event_id TEXT, as_of TEXT,
    direction TEXT, market_direction TEXT, trading_action TEXT, p_up REAL,
    confidence REAL, evidence_json TEXT, counter_evidence_json TEXT,
    uncertainty_json TEXT, invalidation_json TEXT, window_status TEXT,
    window_type TEXT, window_start TEXT, window_end TEXT, window_unit TEXT,
    window_length INTEGER, calendar_version TEXT, information_cutoff_at TEXT,
    analysis_version TEXT, created_at TEXT
);
CREATE TABLE outcome (
    outcome_id TEXT PRIMARY KEY, prediction_id TEXT, entry_window TEXT,
    holding_days INTEGER, status TEXT, status_reason TEXT, entry_date TEXT,
    exit_date TEXT, net_return REAL
);
CREATE TABLE judgment (
    judgment_id TEXT PRIMARY KEY, prediction_id TEXT, holding_days INTEGER,
    entry_date TEXT, exit_date TEXT, stock_return REAL, benchmark_return REAL,
    excess_return REAL, within_band INTEGER
);
CREATE TABLE combo_run (
    run_id TEXT PRIMARY KEY, logical_task_id TEXT, as_of TEXT, question TEXT,
    event_id TEXT, status TEXT, created_at TEXT, finished_at TEXT
);
CREATE TABLE combo_subtask (
    subtask_id TEXT PRIMARY KEY, run_id TEXT, agent_name TEXT, capability TEXT,
    status TEXT, outcome_kind TEXT, error_message TEXT, report_json TEXT
);
CREATE TABLE combo_relation (
    relation_id TEXT PRIMARY KEY, run_id TEXT, kind TEXT, detail_json TEXT
);
"""


@pytest.fixture()
def conn(tmp_path):
    path = tmp_path / "test.db"
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)

    c.execute("INSERT INTO instrument VALUES ('300035','中科电气')")
    c.execute("INSERT INTO event (event_id, stock_code, event_type, publish_date, publish_time,"
              " publish_time_precision, source, source_url, created_at) VALUES"
              " ('e1','300035','earnings_forecast','2025-06-11','2025-06-11T19:00:00+08:00',"
              " 'minute','cninfo','https://x/1','2025-06-11T20:00:00+08:00')")
    c.execute("INSERT INTO event (event_id, stock_code, event_type, publish_date,"
              " publish_time_precision, source, created_at) VALUES"
              " ('e2','600000','other','2025-06-12','day','cninfo','2025-06-12T20:00:00+08:00')")

    c.execute("INSERT INTO run VALUES ('r-news','news_agent','success',"
              "'2025-06-11T20:10:00+08:00','m',0.01,100,50)")
    c.execute("INSERT INTO prediction VALUES ('p1','r-news','e1','2025-06-11',"
              "'up','up','buy',0.6,0.7,'[{\"quote\":\"引文\"}]','[]','[\"不确定\"]','[]',"
              "'valid','forward','2025-06-12','2025-06-18','trading_day',5,"
              "'sse-test','2025-06-11T23:59:59+08:00','v2','2025-06-11T20:10:00+08:00')")
    c.execute("INSERT INTO outcome VALUES ('o1','p1','T1_open',1,'filled',NULL,"
              "'2025-06-12','2025-06-13',0.0123)")
    c.execute("INSERT INTO judgment VALUES ('j1','p1',1,'2025-06-12','2025-06-13',"
              "0.02,-0.01,0.03,0)")

    c.execute("INSERT INTO combo_run VALUES ('r-combo','lt-1','2025-06-11T21:00:00+08:00',"
              "'影响如何','e1','completed','2025-06-11T21:00:00+08:00',NULL)")
    c.execute("INSERT INTO combo_subtask VALUES ('s1','r-combo','market','market','completed',"
              "'ok',NULL,?)", (json.dumps({"findings": [{"summary": "risk_off"}],
                                           "evidence": [{"claim": "指数收盘", "value": 3584.0}],
                                           "conclusion": {"regime": "risk_off"}}, ensure_ascii=False),))
    c.commit()
    yield c
    c.close()


def test_list_events_pagination_and_flags(conn) -> None:
    params = {"stock": "", "event_type": "", "date_from": "", "date_to": "", "like": "%%"}
    page = server.list_events(conn, params, page=1, size=10)

    assert page["total"] == 2
    first = page["items"][0]
    assert first["event_id"] == "e2"                      # 按日期倒序
    assert first["has_analysis"] is False
    assert first["has_outcome"] is False
    assert first["has_judgment"] is False

    second = page["items"][1]
    assert second["event_id"] == "e1"
    assert second["has_analysis"] is True
    assert second["has_result"] is True
    assert second["has_outcome"] is True
    assert second["has_judgment"] is True
    assert second["window_status"] == "valid"

    conn.execute("DELETE FROM outcome WHERE prediction_id = 'p1'")
    judgment_only = server.list_events(conn, params, page=1, size=10)["items"][1]
    assert judgment_only["has_outcome"] is False
    assert judgment_only["has_judgment"] is True


def test_list_events_filters(conn) -> None:
    params = {"stock": "300035", "event_type": "", "date_from": "", "date_to": "",
              "like": "%300035%"}
    assert server.list_events(conn, params, 1, 10)["total"] == 1

    params = {"stock": "", "event_type": "other", "date_from": "", "date_to": "", "like": "%%"}
    assert server.list_events(conn, params, 1, 10)["total"] == 1

    params = {"stock": "", "event_type": "", "date_from": "2025-06-12", "date_to": "",
              "like": "%%"}
    assert server.list_events(conn, params, 1, 10)["total"] == 1


def test_event_detail_merges_two_run_systems(conn) -> None:
    detail = server.event_detail(conn, "e1")
    keys = [r["key"] for r in detail["runs"]]
    assert set(keys) == {"combo:r-combo", "news:r-news"}
    assert detail["default_run"].startswith("combo:")      # 21:00 晚于 20:10


def test_event_detail_missing_returns_none(conn) -> None:
    assert server.event_detail(conn, "nope") is None


def test_news_run_detail(conn) -> None:
    data = server.run_detail(conn, "e1", "news:r-news")
    assert data["kind"] == "news"
    assert data["window"]["status"] == "valid"
    assert data["prediction"]["evidence_json"][0]["quote"] == "引文"
    assert len(data["outcomes"]) == 1
    assert data["judgments"][0]["within_band"] == 0


def test_combo_run_detail(conn) -> None:
    data = server.run_detail(conn, "e1", "combo:r-combo")
    assert data["kind"] == "combo"
    assert data["subtasks"][0]["agent_name"] == "market"
    assert data["subtasks"][0]["findings"][0]["summary"] == "risk_off"
    assert data["relations"] == []


def test_unknown_run_kind_returns_none(conn) -> None:
    assert server.run_detail(conn, "e1", "weird:r-news") is None
    assert server.run_detail(conn, "e1", "news:r-combo") is None   # 跨体系不串


def test_connection_is_read_only(tmp_path) -> None:
    path = tmp_path / "ro.db"
    sqlite3.connect(path).close()
    conn = server.connect(path)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("CREATE TABLE x (a TEXT)")
    conn.close()


# ---------------------------------------------------------------------------
# HTTP 层：路径段必须解码（encodeURIComponent 后的 %3A 也要能用）
# ---------------------------------------------------------------------------


@pytest.fixture()
def live_server(tmp_path, monkeypatch):
    import threading
    from http.server import ThreadingHTTPServer

    from web import server as web_server

    db = tmp_path / "ro.db"
    archive = tmp_path / "announcements"
    archive.mkdir()
    archived = archive / "上市 公告.pdf"
    archived.write_bytes(b"%PDF-1.4\n")
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(web_server, "ANNOUNCEMENT_DIR", archive)
    # 复用上面的最小 schema
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    c.execute("INSERT INTO event (event_id, stock_code, event_type, publish_date,"
              " publish_time_precision, source, created_at) VALUES"
              " ('e1','300035','other','2025-06-11','day','cninfo','2025-06-11T20:00:00+08:00')")
    c.execute("INSERT INTO run VALUES ('r-news','news_agent','success',"
              "'2025-06-11T20:10:00+08:00','m',0.0,0,0)")
    c.execute("INSERT INTO prediction VALUES ('p1','r-news','e1','2025-06-11','up','up','buy',"
              "0.6,NULL,'[]','[]','[]','[]','unknown','forward',NULL,NULL,'trading_day',5,"
              "NULL,NULL,'v2','2025-06-11T20:10:00+08:00')")
    c.execute("UPDATE event SET raw_path=? WHERE event_id='e1'", (str(archived),))
    c.execute("INSERT INTO event (event_id, raw_path) VALUES ('outside', ?)", (str(outside),))
    c.execute("INSERT INTO event (event_id, raw_path) VALUES ('moved', ?)", (str(archive / "已迁移 公告.pdf"),))
    c.commit()
    c.close()

    handler = type("H", (web_server.Handler,), {"db_path": db})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def _get(url):
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def test_http_run_key_accepts_raw_and_encoded_colon(live_server) -> None:
    status, _ = _get(f"{live_server}/api/events/e1/runs/news:r-news")
    assert status == 200
    status, _ = _get(f"{live_server}/api/events/e1/runs/news%3Ar-news")
    assert status == 200, "前端用 encodeURIComponent 编码后必须仍能命中命名空间"


def test_http_unknown_and_traversal(live_server) -> None:
    assert _get(f"{live_server}/api/events/e1/runs/news%3Anope")[0] == 404
    assert _get(f"{live_server}/api/events/nope")[0] == 404
    assert _get(f"{live_server}/static/..%2Fserver.py")[0] == 404


def test_http_original_pdf_is_limited_to_registered_archive(live_server) -> None:
    import urllib.request

    with urllib.request.urlopen(f"{live_server}/api/events/e1/original.pdf", timeout=5) as response:
        assert response.headers.get_content_type() == "application/pdf"
        assert response.read() == b"%PDF-1.4\n"
    status, body = _get(f"{live_server}/api/events/e1/original")
    assert status == 200
    assert b'href="original.pdf" download' in body
    assert _get(f"{live_server}/api/events/outside/original.pdf")[0] == 404
    assert _get(f"{live_server}/api/events/moved/original.pdf")[0] == 404
    assert _get(f"{live_server}/api/events/nope/original.pdf")[0] == 404
