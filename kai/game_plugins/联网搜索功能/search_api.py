# -*- coding: utf-8 -*-
"""
search_api.py — 联网搜索插件（楷插件 #1：WebSearch）v0.3
========================================================
调研结论（2026-10-16 实测）：
  - 开源库 webscout（Apache-2.0）Bing 引擎在连续调用下不稳定
    （第 3 次开始返回 0 条，受控实验证实）；DDG 国内直连超时。
  - 自写 urllib Bing 解析连续 3 次全命中，稳定。
  => 主链路用自写稳定版；webscout 仅作多引擎扩展（brave/yahoo 等）。
     开源库不迷信，实测说话（对齐经验教训 #4「测量会骗人」）。

形态：
  CLI 单次调用：  python search_api.py "关键词" [--top N] [--json]
  HTTP 服务：     python search_api.py --serve [--port 8085]
                   GET /search?q=关键词&top=5 → JSON
                   GET /health → {"ok":true}
  引擎切换：      --engine bing(默认,自写稳定) | brave | yahoo | ddg

本插件独立于凯主程序（kai.py）运行；安装/接入由用户统一处理。
"""
import argparse
import html
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ==================== 配置区 ====================
DEFAULT_TOP = 5            # 默认返回条数
MAX_TOP = 10               # 上限，防止一次塞爆上下文
SUMMARY_LEN = 150          # 摘要截断字数
SERVE_PORT = 8085          # HTTP 服务默认端口
TIMEOUT = 8                # 自写版单源超时（秒）
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
# ==================== 配置区结束 ====================


def _fetch(url, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _clean(s):
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


# ---------- 主链路：自写 Bing（稳定，实测连续 3 次全命中） ----------
def _bing_html(query, top):
    url = "https://www.bing.com/search?q=" + urllib.parse.quote(query)
    doc = _fetch(url)
    items = []
    for m in re.finditer(r'<li class="b_algo"[^>]*>(.*?)</li>', doc, re.S):
        block = m.group(1)
        am = re.search(r'<h2[^>]*>.*?<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not am:
            continue
        u = am.group(1)
        t = _clean(am.group(2))
        pm = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
        s = _clean(pm.group(1)) if pm else ""
        if u.startswith("http"):
            items.append({"title": t[:200], "url": u, "summary": s[:SUMMARY_LEN]})
        if len(items) >= top:
            break
    return items


# ---------- 扩展引擎：webscout（可选，连续调用有降级风险） ----------
def _webscout_engine(engine, query, top):
    from webscout import BraveSearch, YahooSearch, DuckDuckGoSearch
    cls = {"brave": BraveSearch, "yahoo": YahooSearch, "ddg": DuckDuckGoSearch}[engine]
    s = cls()
    results = s.text(query, max_results=top)
    items = []
    for r in results:
        items.append({
            "title": (getattr(r, "title", "") or "")[:200],
            "url": getattr(r, "href", "") or "",
            "summary": (getattr(r, "body", "") or "")[:SUMMARY_LEN],
        })
    return items


def search(query, top=DEFAULT_TOP, engine="bing"):
    """按引擎搜索；bing=自写稳定主链路，其余走 webscout 扩展"""
    top = max(1, min(top, MAX_TOP))
    if engine == "bing":
        try:
            items = _bing_html(query, top)
            if items:
                return {"query": query, "engine": "bing", "ts": int(time.time()),
                        "total": len(items), "results": items, "source": "bing_stable"}
        except Exception as e:
            return {"query": query, "engine": "bing", "ts": int(time.time()),
                    "total": 0, "results": [], "source": "none",
                    "errors": [f"bing: {type(e).__name__} {str(e)[:120]}"]}
    try:
        items = _webscout_engine(engine, query, top)
        return {"query": query, "engine": engine, "ts": int(time.time()),
                "total": len(items), "results": items, "source": engine}
    except Exception as e:
        return {"query": query, "engine": engine, "ts": int(time.time()),
                "total": 0, "results": [], "source": "none",
                "errors": [f"{engine}: {type(e).__name__} {str(e)[:120]}"]}


# 【2026-10-16】/status 用：最近一次查询的只读痕迹（不参与任何逻辑）
_LAST = {"q": "", "total": 0, "engine": "", "ts": 0, "calls": 0, "errors": 0}
_LAST_LOCK = threading.Lock()


def _note_call(q, res):
    """记一次查询的痕迹（供 /status 展示）。异常全吞 —— 观测不许影响主链路。"""
    try:
        with _LAST_LOCK:
            _LAST["q"] = str(q)[:80]
            _LAST["total"] = int(res.get("total") or 0)
            _LAST["engine"] = str(res.get("source") or res.get("engine") or "")
            _LAST["ts"] = int(time.time())
            _LAST["calls"] = int(_LAST.get("calls") or 0) + 1
            if res.get("errors"):
                _LAST["errors"] = int(_LAST.get("errors") or 0) + 1
    except Exception:
        pass


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._json({"ok": True, "plugin": "websearch", "engine": "bing"})
            return
        if parsed.path == "/status":
            # 统筹页约定：每个插件都必须提供 /status。这里报服务与引擎状态 + 最近一次查询痕迹。
            with _LAST_LOCK:
                last = dict(_LAST)
            self._json({
                "ok": True,
                "plugin": "websearch",
                "engine": "bing",
                "port": SERVE_PORT,
                "engines": ["bing", "brave", "yahoo", "ddg"],
                "default_top": DEFAULT_TOP,
                "max_top": MAX_TOP,
                "last_query": last.get("q") or None,
                "last_total": last.get("total") or 0,
                "last_engine": last.get("engine") or None,
                "last_ts": last.get("ts") or None,
                "calls": last.get("calls") or 0,
                "error_calls": last.get("errors") or 0,
            })
            return
        if parsed.path == "/search":
            qs = parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0]
            top = int((qs.get("top") or [str(DEFAULT_TOP)])[0])
            eng = (qs.get("engine") or ["bing"])[0]
            if not q:
                self._json({"ok": False, "error": "missing_q"}, code=400)
                return
            _res = search(q, top, eng)
            _note_call(q, _res)
            self._json(_res)
            return
        self._json({"ok": False, "error": "not_found"}, code=404)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def main():
    ap = argparse.ArgumentParser(description="联网搜索插件（主链路自写 Bing，扩展 webscout）")
    ap.add_argument("query", nargs="?", default="", help="搜索关键词（CLI 模式）")
    ap.add_argument("--top", type=int, default=DEFAULT_TOP)
    ap.add_argument("--engine", default="bing", choices=["bing", "brave", "yahoo", "ddg"],
                    help="搜索引擎（bing=自写稳定版）")
    ap.add_argument("--json", action="store_true", help="CLI 输出原始 JSON")
    ap.add_argument("--serve", action="store_true", help="启动 HTTP 服务")
    ap.add_argument("--port", type=int, default=SERVE_PORT)
    args = ap.parse_args()

    if args.serve:
        srv = ThreadingHTTPServer(("127.0.0.1", args.port), _Handler)
        print(f"[websearch] HTTP 服务已启动: http://127.0.0.1:{args.port}"
              f"  /health  /status  /search?q=关键词&top=5")
        srv.serve_forever()
        return

    if not args.query:
        ap.print_help()
        return

    res = search(args.query, args.top, args.engine)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    print(f"引擎: {res.get('source')} | 命中: {res.get('total')} 条")
    for i, r in enumerate(res.get("results", []), 1):
        print(f"\n[{i}] {r['title']}\n    {r['url']}")
        if r.get("summary"):
            print(f"    {r['summary']}")
    if res.get("errors"):
        print(f"\n[警告] {res['errors']}")


if __name__ == "__main__":
    main()
