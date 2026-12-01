# -*- coding: utf-8 -*-
"""
hub.py — 插件统筹页服务（独立进程，**不做进 kai.py**）
=====================================================
一个网页把 game_plugins/ 下**所有**插件管起来：展示 / 启停 / 可操作。

【可扩展硬要求（本文件的设计核心）】
  · **不写死插件列表**：每次请求都扫描 `game_plugins/*/manifest.json`，扫到几个就渲染几张卡片。
    新增一个插件 = 新建目录 + 放 manifest.json，**本文件与 index.html 一行都不用改**。
  · 约定每个插件必须提供 `/health`（探活）与 `/status`（状态）—— 卡片上的在线状态与状态面板都靠它。
  · 操作面板**按插件能力动态渲染**：
      ① manifest.json 里声明了 `actions` → 按声明渲染（输入框类型/默认值/必填都由声明驱动）；
      ② 没声明 → 渲染**通用面板**（读取 /health /status + 一个"任意接口"直呼框），插件照样可操作。
    所以「能力」是**数据**不是代码：给插件加操作 = 改它自己的 manifest.json。

启停复用 `game_manager.py`（不重复实现一遍启停逻辑）：
    start → python game_manager.py start <id> --force      （人手点按钮 = 代码口径里的"人为显式开启"）
    stop  → python game_manager.py stop  <id>

用法：
    python hub.py                 # 默认 http://127.0.0.1:8087
    python hub.py --port 9000
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------- 配置 ----------------
HERE = os.path.dirname(os.path.abspath(__file__))
PLUGINS_DIR = os.path.dirname(HERE)                      # .../game_plugins
GAME_MANAGER = os.path.join(PLUGINS_DIR, "game_manager.py")
INDEX_HTML = os.path.join(HERE, "index.html")
DEFAULT_PORT = 8087
PROBE_TIMEOUT = 1.5      # 探活超时（秒）：插件没起时不能让统筹页卡住
MAX_LOG_LINES = 300


# ---------------- 插件发现（每次请求都重扫 → 新增插件免重启） ----------------
def _read_manifest(pdir):
    try:
        with open(os.path.join(pdir, "manifest.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def scan_plugins():
    """扫描 game_plugins/ 下**所有**带 manifest.json 的目录。不写死任何插件名。"""
    out = []
    try:
        names = sorted(os.listdir(PLUGINS_DIR))
    except Exception:
        return out
    for name in names:
        pdir = os.path.join(PLUGINS_DIR, name)
        if not os.path.isdir(pdir):
            continue
        m = _read_manifest(pdir)
        if not m:
            continue
        cfg = {}
        try:
            with open(os.path.join(pdir, "mc_config.json"), encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            pass
        out.append({
            "id": name,                                   # 目录名 = CLI 用的插件 ID
            "name": m.get("name") or name,
            "version": m.get("version") or "",
            "description": m.get("description") or "",
            "type": m.get("type") or "",
            "port": m.get("control_port"),
            "entry": m.get("entry") or "",
            "enabled": bool(cfg.get("enabled", m.get("default_enabled", False))),
            "actions": m.get("actions") or [],            # 能力声明（可为空 → 走通用面板）
            "dir": pdir,
        })
    return out


# ---------------- 与插件通信（统一 HTTP 形态） ----------------
def _http_get(url, timeout=PROBE_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": "kai-plugin-hub"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except Exception:
        return {"ok": True, "raw": raw[:2000]}


# ---------------- 能力发现（按**接口路径**，不按插件名） ----------------
# 为什么要有这张表：统筹页要"按插件能力动态渲染操作面板"，而插件必须**声明**能力才能渲染。
#   网易云用自己的 manifest.json 声明了 actions；另外两个插件是"已完成、不动"的，
#   所以这里按**接口路径的语义**去**探测**能力 —— 表是"已知工具接口"的字典，
#   不是插件白名单：**新插件只要暴露同名接口，就自动获得对应面板**，本文件不用改。
#
# ⚠️ 只探测**只读或空参无副作用**的接口：
#   `/stop` `/stopall` `/next` `/pause` `/resume` 这类有副作用的接口**一律不探测**
#   （探测本身就会真的执行）。它们要么由插件在 manifest 里声明，要么用通用面板直呼。
CAPABILITIES = [
    {"probe": "/search", "probe_qs": "q=", "id": "search", "label": "搜索", "path": "/search",
     "params": [{"name": "q", "label": "关键词", "type": "text", "required": True},
                {"name": "top", "label": "条数", "type": "number", "value": 5}]},
    {"probe": "/play", "probe_qs": "name=", "id": "play", "label": "播放音效", "path": "/play",
     "params": [{"name": "name", "label": "音效名", "type": "text", "required": True}]},
    {"probe": "/list", "probe_qs": "", "id": "list", "label": "列表", "path": "/list", "params": []},
    {"probe": "/command", "probe_qs": "cmd=", "id": "command", "label": "下命令", "path": "/command",
     "params": [{"name": "cmd", "label": "命令文本", "type": "text", "required": True}]},
    {"probe": "/queue", "probe_qs": "", "id": "queue", "label": "查看队列", "path": "/queue", "params": []},
    {"probe": "/volume", "probe_qs": "", "id": "volume", "label": "设音量", "path": "/volume",
     "params": [{"name": "value", "label": "音量0-100", "type": "number"}]},
    {"probe": "/bgm", "probe_qs": "name=", "id": "bgm", "label": "循环BGM", "path": "/bgm",
     "params": [{"name": "name", "label": "音效名", "type": "text", "required": True}]},
]
_DISCOVERY = {}      # (id, port) -> [action...]；在线状态不变时复用，免得每次刷新都探


def discover_actions(plugin):
    """按接口探测插件能力（只探无副作用的）。返回 actions 列表，可能为空。"""
    port = plugin.get("port")
    if not port:
        return []
    key = (plugin.get("id"), int(port))
    if key in _DISCOVERY:
        return _DISCOVERY[key]
    base = "http://127.0.0.1:%d" % int(port)
    found = []
    for cap in CAPABILITIES:
        try:
            _http_get(base + cap["probe"] + (("?" + cap["probe_qs"]) if cap["probe_qs"] else ""),
                      timeout=1.2)
            found.append({k: v for k, v in cap.items() if not k.startswith("probe")})
        except urllib.error.HTTPError as he:
            # 【关键】400 = 接口**在**、只是故意给的参数不合法（如 /search?q= 返回 missing_q）
            #   → 也算"探到了"。只有 **404** 才是"插件没这个接口"。
            #   实测：websearch 的空参探测就是 400，早先一律当"没有" → 面板空白。
            if he.code != 404:
                found.append({k: v for k, v in cap.items() if not k.startswith("probe")})
        except Exception:
            pass
    _DISCOVERY[key] = found
    return found


def probe(port):
    """探活：/health 与 /status 都必须按约定存在。返回 (online, health, status)。"""
    if not port:
        return False, None, None
    base = "http://127.0.0.1:%d" % int(port)
    health = None
    try:
        health = _http_get(base + "/health")
    except Exception as e:
        return False, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}, None
    status = None
    try:
        status = _http_get(base + "/status")
    except Exception as e:
        status = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    return True, health, status


def load_plugin(pid):
    """取**单个**插件，并补齐在线状态与能力（manifest 声明优先，否则按接口探测）。

    必须和 /api/plugins 用同一条补齐逻辑 —— 否则会出现"列表里看得见按钮、
    点下去却说没声明这个操作"（早先 /api/action 读的是未补齐的 scan 结果，踩过）。
    """
    p = next((x for x in scan_plugins() if x["id"] == pid), None)
    if not p:
        return None, False
    online, health, status = probe(p.get("port"))
    out = dict(p)
    out["online"] = online
    out["health"] = health
    out["status"] = status
    if not out["actions"]:
        out["actions_source"] = "probed" if online else "none"
        if online:
            out["actions"] = discover_actions(p)
    else:
        out["actions_source"] = "manifest"
    return out, online


def call_action(plugin, action_id, params):
    """把一次操作转发给插件：GET <path>?<params>（插件端就是普通 HTTP 接口）。"""
    acts = plugin.get("actions") or []
    act = next((a for a in acts if str(a.get("id")) == str(action_id)), None)
    if not act:
        return {"ok": False, "error": "插件没有声明这个操作: %s" % action_id}
    port = plugin.get("port")
    if not port:
        return {"ok": False, "error": "manifest 没写 control_port"}
    spec = act.get("params") or []
    q = {}
    for p in spec:
        nm = p.get("name")
        if nm is None:
            continue
        v = params.get(nm)
        if v is None or v == "":
            v = p.get("value")                      # 声明里的默认值
        if v is None or v == "":
            if p.get("required"):
                return {"ok": False, "error": "缺少必填参数: %s（%s）" % (nm, p.get("label") or nm)}
            continue
        q[nm] = v
    qs = urllib.parse.urlencode(q)
    # path 里可能自带查询串；统一处理
    path = str(act.get("path") or "/")
    url = "http://127.0.0.1:%d%s%s" % (int(port), path, ("&" if "?" in path else "?") + qs if qs else "")
    try:
        return _http_get(url, timeout=30)            # 点歌要搜+拿URL，给足时间
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def call_raw(plugin, path, query):
    """通用面板：直呼插件的任意接口（不依赖 actions 声明）。"""
    port = plugin.get("port")
    if not port:
        return {"ok": False, "error": "manifest 没写 control_port"}
    p = path if str(path).startswith("/") else "/" + str(path or "")
    url = "http://127.0.0.1:%d%s" % (int(port), p)
    if query:
        url += ("&" if "?" in p else "?") + str(query)
    try:
        return _http_get(url, timeout=30)
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def tail_log(plugin):
    try:
        fp = os.path.join(plugin["dir"], "control_api.log")
        if not os.path.exists(fp):
            return {"ok": True, "lines": [], "note": "还没有日志（插件没启动过）"}
        with open(fp, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-MAX_LOG_LINES:]
        return {"ok": True, "lines": [ln.rstrip("\n") for ln in lines]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def manager(action, plugin_id):
    """复用 game_manager.py 做启停（不重复实现）→ 返回它的输出文本。"""
    try:
        py = sys.executable or "python"
        cmd = [py, GAME_MANAGER, action, plugin_id]
        if action == "start":
            cmd.append("--force")     # 人手点按钮 = 显式开启（game_manager 的口径）
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        return {"ok": r.returncode == 0, "code": r.returncode,
                "output": ((r.stdout or "") + (r.stderr or "")).strip()}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


# ---------------- HTTP 服务 ----------------
class Handler(BaseHTTPRequestHandler):
    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                body = f.read().encode("utf-8")
        except Exception as e:
            self._send({"ok": False, "error": "读不到 index.html: %s" % e}, 500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _plugin(self, pid):
        return load_plugin(pid)[0]

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        path = parsed.path.rstrip("/") or "/"
        try:
            if path in ("/", "/index.html"):
                self._send_html(INDEX_HTML)
                return
            if path == "/api/plugins":
                rows = []
                for p in scan_plugins():
                    row, online = load_plugin(p["id"])
                    if row is None:
                        continue
                    row.pop("dir", None)
                    if not online:
                        _DISCOVERY.pop((p.get("id"), int(p.get("port") or 0)), None)
                    rows.append(row)
                self._send({"ok": True, "count": len(rows), "plugins": rows})
                return
            if path == "/api/start" or path == "/api/stop":
                pid = qs.get("id", [""])[0]
                if not self._plugin(pid):
                    self._send({"ok": False, "error": "没有这个插件: %s" % pid}, 404)
                    return
                _DISCOVERY.pop((pid, int((self._plugin(pid) or {}).get("port") or 0)), None)
                r = manager("start" if path == "/api/start" else "stop", pid)
                _, health, status = probe((self._plugin(pid) or {}).get("port"))
                r["health"] = health
                r["status"] = status
                self._send(r)
                return
            if path == "/api/action":
                pid = qs.get("id", [""])[0]
                p = self._plugin(pid)
                if not p:
                    self._send({"ok": False, "error": "没有这个插件: %s" % pid}, 404)
                    return
                aid = qs.get("action", [""])[0]
                params = {k: v[0] for k, v in qs.items() if k not in ("id", "action")}
                self._send(call_action(p, aid, params))
                return
            if path == "/api/raw":
                pid = qs.get("id", [""])[0]
                p = self._plugin(pid)
                if not p:
                    self._send({"ok": False, "error": "没有这个插件: %s" % pid}, 404)
                    return
                self._send(call_raw(p, qs.get("path", ["/"])[0], qs.get("query", [""])[0]))
                return
            if path == "/api/log":
                pid = qs.get("id", [""])[0]
                p = self._plugin(pid)
                if not p:
                    self._send({"ok": False, "error": "没有这个插件: %s" % pid}, 404)
                    return
                self._send(tail_log(p))
                return
            self._send({"ok": False, "error": "未知路径: %s" % path,
                        "hint": "/api/plugins /api/start /api/stop /api/action /api/raw /api/log"}, 404)
        except Exception as e:
            self._send({"ok": False, "error": "%s: %s" % (type(e).__name__, e)}, 500)

    def log_message(self, fmt, *args):
        pass


def serve(port=DEFAULT_PORT):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    n = len(scan_plugins())
    print("[hub] 插件统筹页已启动: http://127.0.0.1:%d   （扫到 %d 个插件）" % (port, n))
    for p in scan_plugins():
        print("      - %-16s %-16s port=%s" % (p["id"], p["name"], p["port"]))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="插件统筹页")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--list", action="store_true", help="打印扫到的插件后退出")
    a = ap.parse_args()
    if a.list:
        print(json.dumps(scan_plugins(), ensure_ascii=False, indent=2))
    else:
        serve(a.port)
