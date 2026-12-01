"""LocalQuant 研究工作台：公告查询与本地策略研究任务。

设计约束（来自 Codex 方案 + 本次数据口径核对）：

- **公告数据只读**：sqlite 以 `mode=ro` 打开；策略任务写入本机报告目录；
- **零新依赖**：只用标准库 `http.server`，环境里没有 flask/fastapi；
- **运行按"轮次"聚合**：存在两套互不相通的运行体系，
  news 流水线（`run` + `prediction`）与 combo 协作（`combo_run` + `combo_subtask`）。
  接口用 `combo:` / `news:` 前缀区分命名空间，不改数据库。
- **缺失即缺失**：事件没有 market/quant 输出、没有窗口、没有结果时，
  接口返回明确的缺失状态，由页面解释，不拼接不同轮次的数据。

启动：`python web/server.py --port 8000`
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from shutil import copyfileobj
from tempfile import SpooledTemporaryFile
from threading import Lock
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
DEFAULT_DB = ROOT / "database" / "research.db"
STATIC_DIR = Path(__file__).resolve().parent / "static"
ANNOUNCEMENT_DIR = ROOT / "data" / "raw" / "announcements"
_STRATEGY_LOCK = Lock()

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
}


def connect(db: Path) -> sqlite3.Connection:
    """只读连接：文件不存在时直接报错，不创建空库。"""
    if not db.exists():
        raise SystemExit(f"数据库不存在: {db}")
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _json_load(value: str | None, fallback):
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return fallback


def _announcement_pdf(raw_path: str | None) -> Path | None:
    if not raw_path:
        return None
    try:
        path = (ROOT / raw_path).resolve()
        if path.is_relative_to(ANNOUNCEMENT_DIR.resolve()) and path.suffix.lower() == ".pdf" and path.is_file():
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    return None


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

EVENT_FILTERS = """
    WHERE (:stock = '' OR e.stock_code LIKE :like OR IFNULL(i.name, '') LIKE :like)
      AND (:event_type = '' OR e.event_type = :event_type)
      AND (:date_from = '' OR e.publish_date >= :date_from)
      AND (:date_to = '' OR e.publish_date <= :date_to)
"""


def list_events(conn, params: dict, page: int, size: int) -> dict:
    where = EVENT_FILTERS
    total = conn.execute(
        f"""SELECT COUNT(*) FROM event e
            LEFT JOIN instrument i ON i.stock_code = e.stock_code {where}""",
        params,
    ).fetchone()[0]

    rows = conn.execute(
        f"""
        SELECT e.event_id, e.stock_code, IFNULL(i.name, '') AS stock_name,
               e.event_type, e.publish_date, e.publish_time, e.publish_time_precision,
               (SELECT COUNT(*) FROM prediction p WHERE p.event_id = e.event_id) AS predictions,
               (SELECT COUNT(*) FROM combo_run r WHERE r.event_id = e.event_id) AS combo_runs,
               (SELECT p2.window_status FROM prediction p2 WHERE p2.event_id = e.event_id
                 ORDER BY p2.created_at DESC LIMIT 1) AS window_status,
               (SELECT COUNT(*) FROM outcome o JOIN prediction p3 ON p3.prediction_id = o.prediction_id
                 WHERE p3.event_id = e.event_id) AS outcomes,
               (SELECT COUNT(*) FROM judgment j JOIN prediction p4 ON p4.prediction_id = j.prediction_id
                 WHERE p4.event_id = e.event_id) AS judgments
        FROM event e
        LEFT JOIN instrument i ON i.stock_code = e.stock_code
        {where}
        ORDER BY e.publish_date DESC, IFNULL(e.publish_time, '') DESC, e.event_id DESC
        LIMIT :limit OFFSET :offset
        """,
        {**params, "limit": size, "offset": (page - 1) * size},
    ).fetchall()

    items = []
    for row in rows:
        item = dict(row)
        predictions = item.pop("predictions")
        combo_runs = item.pop("combo_runs")
        item["has_analysis"] = bool(predictions or combo_runs)
        item["has_outcome"] = bool(item.pop("outcomes"))
        item["has_judgment"] = bool(item.pop("judgments"))
        item["has_result"] = item["has_outcome"] or item["has_judgment"]
        items.append(item)
    return {"total": total, "page": page, "size": size, "items": items}


def event_detail(conn, event_id: str) -> dict | None:
    event = conn.execute(
        """
        SELECT e.*, IFNULL(i.name, '') AS stock_name
        FROM event e LEFT JOIN instrument i ON i.stock_code = e.stock_code
        WHERE e.event_id = ?
        """, (event_id,),
    ).fetchone()
    if event is None:
        return None

    combo = conn.execute(
        """
        SELECT run_id, logical_task_id, as_of, question, status, created_at, finished_at
        FROM combo_run WHERE event_id = ? ORDER BY created_at DESC
        """, (event_id,),
    ).fetchall()

    news = conn.execute(
        """
        SELECT r.run_id, r.status, r.started_at,
               p.prediction_id, p.direction, p.market_direction, p.window_status,
               p.analysis_version, p.created_at
        FROM run r JOIN prediction p ON p.run_id = r.run_id
        WHERE p.event_id = ? ORDER BY p.created_at DESC
        """, (event_id,),
    ).fetchall()

    runs = []
    for row in combo:
        runs.append({
            "key": f"combo:{row['run_id']}",
            "kind": "combo",
            "run_id": row["run_id"],
            "label": f"组合协作（{row['question'] or '未记录问题'}）",
            "as_of": row["as_of"],
            "status": row["status"],
            "created_at": row["created_at"] or row["as_of"],
        })
    for row in news:
        runs.append({
            "key": f"news:{row['run_id']}",
            "kind": "news",
            "run_id": row["run_id"],
            "prediction_id": row["prediction_id"],
            "label": f"新闻分析（{row['analysis_version'] or 'v1'}，窗口 {row['window_status']}）",
            "as_of": row["started_at"],
            "status": row["status"],
            "created_at": row["created_at"] or row["started_at"],
        })
    runs.sort(key=lambda item: item["created_at"] or "", reverse=True)

    return {
        "event": {
            **dict(event),
            "has_archived_pdf": _announcement_pdf(event["raw_path"]) is not None,
        },
        "runs": runs,
        "default_run": runs[0]["key"] if runs else None,
    }


def _news_run(conn, event_id: str, run_id: str) -> dict | None:
    row = conn.execute(
        """
        SELECT p.*, r.status AS run_status, r.model, r.cost_usd, r.tokens_in, r.tokens_out
        FROM prediction p JOIN run r ON r.run_id = p.run_id
        WHERE p.event_id = ? AND p.run_id = ?
        """, (event_id, run_id),
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    for key in ("evidence_json", "counter_evidence_json", "uncertainty_json", "invalidation_json"):
        data[key] = _json_load(data.get(key), [])

    prediction_id = data["prediction_id"]
    outcomes = conn.execute(
        "SELECT * FROM outcome WHERE prediction_id = ? ORDER BY holding_days, entry_window",
        (prediction_id,),
    ).fetchall()
    judgments = conn.execute(
        "SELECT * FROM judgment WHERE prediction_id = ? ORDER BY holding_days",
        (prediction_id,),
    ).fetchall()

    return {
        "kind": "news",
        "prediction": data,
        "window": {
            "type": data.get("window_type"), "start": data.get("window_start"),
            "end": data.get("window_end"), "unit": data.get("window_unit"),
            "length": data.get("window_length"), "status": data.get("window_status"),
            "calendar_version": data.get("calendar_version"),
            "information_cutoff_at": data.get("information_cutoff_at"),
        },
        "outcomes": [dict(r) for r in outcomes],
        "judgments": [dict(r) for r in judgments],
    }


def _combo_run(conn, event_id: str, run_id: str) -> dict | None:
    run = conn.execute(
        "SELECT * FROM combo_run WHERE event_id = ? AND run_id = ?", (event_id, run_id)
    ).fetchone()
    if run is None:
        return None

    subtasks = []
    for row in conn.execute(
        "SELECT * FROM combo_subtask WHERE run_id = ? ORDER BY agent_name", (run_id,)
    ):
        report = _json_load(row["report_json"], {})
        subtasks.append({
            "agent_name": row["agent_name"],
            "capability": row["capability"],
            "status": row["status"],
            "outcome_kind": row["outcome_kind"],
            "error_message": row["error_message"],
            "findings": report.get("findings", []),
            "evidence": report.get("evidence", []),
            "uncertainty": report.get("uncertainty", []),
            "missing_information": report.get("missing_information", []),
            "conclusion": report.get("conclusion", {}),
            "predictions": report.get("predictions", []),
        })

    relations = []
    for row in conn.execute("SELECT * FROM combo_relation WHERE run_id = ?", (run_id,)):
        relations.append({
            "kind": row["kind"],
            "detail": _json_load(row["detail_json"], {}),
        })

    return {"kind": "combo", "run": dict(run), "subtasks": subtasks, "relations": relations}


def run_detail(conn, event_id: str, key: str) -> dict | None:
    kind, _, run_id = key.partition(":")
    if kind == "news":
        return _news_run(conn, event_id, run_id)
    if kind == "combo":
        return _combo_run(conn, event_id, run_id)
    return None


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "LocalQuantWorkbench/1.0"
    db_path: Path = DEFAULT_DB

    def log_message(self, fmt: str, *args) -> None:  # 安静一点，只留错误
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _static(self, name: str) -> None:
        target = (STATIC_DIR / name).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            self._json(404, {"error": "not found"})
            return
        self._send(200, target.read_bytes(), MIME.get(target.suffix, "application/octet-stream"))

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path in ("/", "/index.html"):
            self._static("index.html")
            return
        if path == "/strategy":
            self._static("strategy.html")
            return
        if path == "/sentiment":
            self._static("sentiment.html")
            return
        if path == "/technical":
            self._static("technical.html")
            return
        if path.startswith("/static/"):
            self._static(unquote(path[len("/static/"):]))
            return
        if path.startswith("/api/strategy/"):
            self._strategy(path)
            return
        if path == "/api/market/daily-technical":
            self._daily_technical(parsed.query)
            return
        if path.startswith("/api/sentiment/sealed/"):
            if not self._local_strategy_request():
                self._json(403, {"error": "封存证据只在本机开放"})
                return
            from strategies.sentiment_forward_review import read_sealed

            try:
                evidence = read_sealed(ROOT / "data" / "processed" / "sentiment", path.rsplit("/", 1)[-1])
                self._json(200, evidence)
            except (KeyError, OSError, ValueError) as exc:
                self._json(409, {"error": str(exc)})
            return
        if path == "/api/sentiment/latest":
            if not self._local_strategy_request():
                self._json(403, {"error": "板块情绪只在本机开放"})
                return
            from strategies.sentiment_forward_review import read_review, read_sealed

            root = ROOT / "data" / "processed" / "sentiment"
            snapshot = {}
            for mode in ("prospective", "preview"):
                latest = max((root / mode).glob("*.json"), default=None)
                if latest is not None:
                    report = json.loads(latest.read_bytes())
                    snapshot[mode] = {key: report[key] for key in (
                        "trade_date", "captured_at", "status", "groups", "arms", "planned_execution", "data_kind", "quote_source",
                    ) if key in report}
            evaluations = {}
            for mode in ("prospective", "preview"):
                reports = (root / "evaluations").glob(f"*-{mode}-*.json")
                latest = max((path for path in reports if not path.name.endswith(".decision.json")), default=None)
                if latest is None:
                    continue
                report = json.loads(latest.read_bytes())
                evaluations[mode] = {key: report[key] for key in (
                    "trade_date", "first_fill_date", "valuation_date", "status", "reason",
                    "baseline_parameters",
                ) if key in report}
                evaluations[mode]["arms"] = {name: {
                    "metrics": arm["metrics"], "selected": arm["decisions"][0]["selected"],
                } for name, arm in report["arms"].items()}
            snapshot["evaluations"] = evaluations
            studies = []
            for path in sorted((root / "forward").glob("*/plan.json")):
                study = json.loads(path.read_bytes())
                ledger = max((path.parent / "ledger").glob("*.json"), default=None)
                result = json.loads(ledger.read_bytes()) if ledger else None
                study["review_status"] = "locked" if study["config"].get("end_on") else "needs_end_date"
                aborted = path.parent / "aborted.json"
                if aborted.exists():
                    info = json.loads(aborted.read_bytes())
                    study.update(review_status="aborted", abort_reason=info["reason"])
                    result = info["ledger"]
                elif (path.parent / "sealed.json").exists():
                    try:
                        sealed = read_sealed(root, study["id"])
                        study.update(review_status="sealed", sealed_at=sealed["sealed_at"],
                                     coverage_status=sealed["coverage_status"])
                        result = sealed["ledger"]
                        review = path.parent / "review.json"
                        if review.exists():
                            study["review"] = read_review(review, sealed)["report"]
                    except (KeyError, OSError, ValueError):
                        study["review_status"] = "integrity_error"
                decision = max((path.parent / "decisions").glob("*.json"), default=None)
                if decision:
                    info = json.loads(decision.read_bytes())
                    study["last_decision"] = {key: info.get(key) for key in ("date", "status", "reason")}
                    current = snapshot.get("prospective")
                    if info["status"] == "ready" and (current is None or info["date"] > current["trade_date"]):
                        frozen = info["snapshot"]
                        snapshot["prospective"] = {key: frozen[key] for key in (
                            "trade_date", "captured_at", "status", "groups", "arms", "planned_execution",
                        )}
                if result is not None:
                    study["ledger"] = {key: value for key, value in result.items() if key != "arms"}
                    study["ledger"]["arms"] = {arm: {"metrics": outcome["metrics"], "last": outcome["equity"][-1],
                                                     "equity": [{"date": row["date"], "value": row["value"]}
                                                                for row in outcome["equity"]]}
                                               for arm, outcome in result["arms"].items() if outcome["equity"]}
                studies.append(study)
            snapshot["forward"] = {
                "studies": studies,
                "archived_sessions": len(list((root / "daily").glob("????-??-??.json"))),
                "operations": [json.loads(item.read_bytes()) for item in
                               sorted((root / "operations").glob("*.json"), reverse=True)[:6]],
            }
            roster = max((root / "preview").glob("*-real-*.json"), default=None)
            if roster:
                snapshot["forward"]["rosters"] = {key: report["latest"]["sse_a_codes"]
                                                   for key, report in json.loads(roster.read_bytes())["memberships"].items()}
            self._json(200, snapshot)
            return
        if not path.startswith("/api/"):
            self._json(404, {"error": "not found"})
            return

        try:
            conn = connect(self.db_path)
        except SystemExit as exc:
            self._json(500, {"error": str(exc)})
            return
        try:
            self._route(conn, path, parse_qs(parsed.query))
        finally:
            conn.close()

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/")
        if not path.startswith("/api/strategy/") and path != "/api/sentiment/register":
            self._json(404, {"error": "not found"})
            return
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if not self._local_strategy_request() or (origin and origin != f"http://{host}"):
            self._json(403, {"error": "策略任务只能由本机工作台提交"})
            return
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "请提交 JSON 请求"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 16_384:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            self._json(400, {"error": "请求数据无效"})
            return
        if path == "/api/sentiment/register":
            from pydantic import ValidationError
            from store.timeutil import now
            from strategies.sentiment_forward import ForwardPlan, register_forward

            try:
                plan = ForwardPlan.model_validate(body)
                self._json(201, register_forward(ROOT / "data" / "processed" / "sentiment", plan, now()))
            except ValidationError as exc:
                self._json(400, {"error": exc.errors()[0]["msg"]})
            except (OSError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
            return
        self._strategy(path, body)

    def _daily_technical(self, query: str) -> None:
        if not self._local_strategy_request():
            self._json(403, {"error": "技术快照只在本机开放"})
            return
        from quant.daily_snapshot import capture

        fields = ("stock", "start", "as_of")
        try:
            params = parse_qs(query, keep_blank_values=True, max_num_fields=len(fields))
            if set(params) != set(fields) or any(len(params[key]) != 1 or not params[key][0] for key in fields):
                raise ValueError("须提供 stock、start 和带时区的 as_of")
            snapshot = capture(*(params[key][0] for key in fields))
        except ValueError as exc:
            self._json(422, {"error": str(exc)})
            return
        self._json(200, snapshot)

    def _local_strategy_request(self) -> bool:
        try:
            host = urlparse(f'//{self.headers.get("Host", "")}').hostname
        except ValueError:
            return False
        return (
            ip_address(self.client_address[0]).is_loopback
            and host in {"127.0.0.1", "localhost", "::1"}
            and self.headers.get("Sec-Fetch-Site") != "cross-site"
        )

    def _strategy(self, path: str, body: dict | None = None) -> None:
        if not self._local_strategy_request():
            self._json(403, {"error": "策略任务只在本机开放"})
            return
        from pydantic import ValidationError
        from web.strategy_jobs import (
            JobConflict, ResearchJobs, ResearchRequest, ResearchScope, check_quote_coverage, public_job, research_dates,
        )

        parts = path.removeprefix("/api/strategy/").split("/")
        try:
            if parts == ["quote-coverage"] and body is not None:
                self._json(200, check_quote_coverage(ResearchScope.model_validate(body), self.db_path))
                return
            with _STRATEGY_LOCK:
                jobs = getattr(self.server, "strategy_jobs", None)
                if jobs is None:
                    jobs = self.server.strategy_jobs = ResearchJobs(
                        ROOT / "data" / "processed" / "strategy_jobs", self.db_path,
                    )
            if parts == ["engine-check"] and body is None:
                evidence = ROOT / "reports" / "QBOT-ENGINE-CHECK-2026-11-23.json"
                self._send(200, evidence.read_bytes(), "application/json; charset=utf-8")
                return
            if parts == ["sentiment-datasets"] and body is None:
                self._json(200, jobs.sentiment_datasets())
                return
            if parts == ["action-datasets"] and body is None:
                self._json(200, jobs.action_datasets())
                return
            if parts == ["all-a-datasets"] and body is None:
                self._json(200, jobs.all_a_datasets())
                return
            if parts == ["all-a-coverage"] and body is not None:
                self._json(200, jobs.all_a_coverage(ResearchRequest.model_validate(body)))
                return
            if parts == ["exp001-preflight"] and body is not None:
                if body:
                    raise ValueError("EXP-001 预检采用工程诊断窗口，无需提交参数")
                self._json(202, jobs.create_exp001_preflight())
                return
            if parts == ["jobs"]:
                if body is None:
                    history = [{key: row[key] for key in ("id", "status", "stage", "request", "created_at")}
                               for row in jobs.list()[:100]]
                    self._json(200, {"jobs": history, "defaults": research_dates()})
                else:
                    self._json(202, jobs.create(ResearchRequest.model_validate(body)))
                return
            if len(parts) == 2 and parts[0] == "jobs" and body is None:
                self._json(200, public_job(jobs.get(parts[1])))
                return
            if len(parts) == 4 and parts[0] == "jobs" and parts[2] == "announcements" and body is None:
                content = jobs.announcement_file(parts[1], parts[3])
                mime = "application/json; charset=utf-8" if parts[3] == "index.json" else "application/pdf"
                self._send(200, content, mime)
                return
            if len(parts) == 3 and parts[0] == "jobs":
                if parts[2] == "exp001-preflight" and body is None:
                    self._json(200, jobs.exp001_preflight(parts[1]))
                    return
                if parts[2] == "archive.zip" and body is None:
                    with SpooledTemporaryFile(max_size=8 * 1024 * 1024) as bundle:
                        jobs.export_archive(parts[1], bundle)
                        length = bundle.tell()
                        bundle.seek(0)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/zip")
                        self.send_header("Content-Length", str(length))
                        self.send_header("Content-Disposition", f'attachment; filename="strategy-{parts[1]}.zip"')
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        copyfileobj(bundle, self.wfile)
                    return
                if parts[2] == "integrity" and body is None:
                    self._json(200, jobs.verify_archive(parts[1]))
                    return
                if parts[2] == "trial-history" and body is None:
                    self._json(200, jobs.trial_history(parts[1]))
                    return
                if parts[2] == "sentiment" and body is None:
                    self._send(200, jobs.sentiment_file(parts[1]), "application/json; charset=utf-8")
                    return
                if parts[2] == "report" and body is None:
                    self._json(200, jobs.report(parts[1], include_portfolio=True))
                    return
                if parts[2] == "run" and body is not None:
                    self._json(202, public_job(jobs.approve(parts[1], body)))
                    return
            self._json(404, {"error": "未找到策略任务接口"})
        except FileNotFoundError:
            self._json(404, {"error": "未找到任务或报告"})
        except JobConflict as exc:
            self._json(409, {"error": str(exc)})
        except ValidationError as exc:
            field = "、".join(".".join(map(str, item["loc"])) or item["msg"].removeprefix("Value error, ")
                             for item in exc.errors())
            self._json(400, {"error": f"参数无效：{field}"})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})

    def _route(self, conn, path: str, query: dict) -> None:
        # 路径段必须解码：前端对运行编号里的冒号做 encodeURIComponent 后是 %3A，
        # 不解码就匹配不到 news:/combo: 命名空间，会返回 404。
        parts = [unquote(part) for part in path[len("/api/"):].split("/")]

        if parts == ["events"]:
            params = {
                "stock": (query.get("stock", [""])[0] or "").strip(),
                "event_type": (query.get("event_type", [""])[0] or "").strip(),
                "date_from": (query.get("date_from", [""])[0] or "").strip(),
                "date_to": (query.get("date_to", [""])[0] or "").strip(),
            }
            params["like"] = f"%{params['stock']}%"
            page = max(1, int(query.get("page", ["1"])[0] or 1))
            size = min(100, max(1, int(query.get("size", ["20"])[0] or 20)))
            self._json(200, list_events(conn, params, page, size))
            return

        if len(parts) == 2 and parts[0] == "events":
            detail = event_detail(conn, parts[1])
            self._json(200 if detail else 404, detail or {"error": "event not found"})
            return

        if len(parts) == 3 and parts[0] == "events" and parts[2] in {"original", "original.pdf"}:
            row = conn.execute("SELECT raw_path FROM event WHERE event_id=?", (parts[1],)).fetchone()
            path = _announcement_pdf(row["raw_path"]) if row else None
            if path is not None:
                try:
                    pdf = path.read_bytes()
                except OSError:
                    pdf = b""
                if pdf.startswith(b"%PDF-"):
                    if parts[2] == "original.pdf":
                        self._send(200, pdf, "application/pdf")
                    else:
                        self._show_announcement(pdf)
                    return
            self._json(404, {"error": "announcement PDF not found"})
            return

        if len(parts) == 5 and parts[0] == "events" and parts[2] == "runs" and parts[4] == "market":
            self._market(conn, parts[1], parts[3])
            return

        if len(parts) == 4 and parts[0] == "events" and parts[2] == "runs":
            detail = run_detail(conn, parts[1], parts[3])
            self._json(200 if detail else 404, detail or {"error": "run not found"})
            return

        self._json(404, {"error": "not found"})

    def _market(self, conn, event_id: str, run_key: str) -> None:
        detail = run_detail(conn, event_id, run_key)
        if not detail or detail["kind"] != "news":
            self._json(404, {"error": "prediction not found"})
            return
        from quant.market_snapshot import read_snapshot, replay_window

        snapshot = read_snapshot(event_id, run_key)
        event = conn.execute("SELECT stock_code FROM event WHERE event_id=?", (event_id,)).fetchone()
        reason = None
        if snapshot is None:
            run = conn.execute("SELECT params_json FROM run WHERE run_id=?", (run_key.split(":", 1)[1],)).fetchone()
            snapshot_note = _json_load(run["params_json"], {}).get("market_snapshot", {})
            reason = snapshot_note.get("reason")
            if snapshot_note.get("status") == "prepared":
                reason = "分析时已准备行情，但未找到已保存的快照"
        self._json(200, {"snapshot": snapshot, "snapshot_missing_reason": reason,
                         "replay": replay_window(event["stock_code"], detail["window"])})

    def _show_announcement(self, pdf: bytes) -> None:
        from io import BytesIO

        preview = "<p>文字预览不可用，可以打开或下载原始 PDF。</p>"
        try:
            import pdfplumber

            with pdfplumber.open(BytesIO(pdf)) as document:
                pages = document.pages
                sections = []
                for index, page in enumerate(pages[:20], 1):
                    text = (page.extract_text() or "").strip()
                    sections.append(f'<section id="page-{index}"><h2>第 {index} 页</h2>'
                                    f'<pre>{escape(text or "本页没有可提取的文字")}</pre></section>')
                preview = f"<p>文字预览 · {min(20, len(pages))}/{len(pages)} 页</p>" + "".join(sections)
        except Exception:  # PDF 解析失败时仍保留原件入口
            pass
        html = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>公告原文 · LocalQuant</title>
        <style>
        body {{max-width: 860px; margin: 24px auto; padding: 0 20px; font: 16px system-ui; color-scheme: light dark}}
        nav {{display: flex; flex-wrap: wrap; gap: 16px}}
        pre {{white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; line-height: 1.65}}
        section {{padding-bottom: 12px; border-bottom: 1px solid GrayText}}
        </style>
        <h1>公告原文</h1>
        <nav><a href="original.pdf">查看 PDF</a>
        <a href="original.pdf" download>下载原始 PDF</a></nav>
        {preview}</html>"""
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="LocalQuant 研究工作台")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    args = parser.parse_args()

    Handler.db_path = Path(args.db)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"研究工作台: http://{args.host}:{args.port}  (db={Handler.db_path})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
