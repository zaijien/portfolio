# -*- coding: utf-8 -*-
"""
netease_api.py — 网易云音乐插件 HTTP 层（楷插件 #3）
====================================================
把 `netease_player.py` 的**命令内核**包一层薄 HTTP 服务，**不改播放内核逻辑**：
所有操作都是把文本命令透传给 `netease_player.handle()`，队列/播放器仍由内核自己管。

设计要点：
- 独立进程、常驻；凯主程序与统筹页都通过本层调用（不 import 内核，走 HTTP）
- 统一形态：`/health` 探活、`/status` 状态、`/command?cmd=` 透传
- 内核是 Windows-only（ctypes.windll.winmm / MCI）；非 Windows 上导入会失败，
  这时本层**仍然起来**，只是 `/health` 报 `kernel_loaded=false` 并说明原因 —— 便于排查。

用法：
    python netease_api.py "点歌 晴天"           # CLI 单次调用（透传内核）
    python netease_api.py --status              # CLI 看状态
    python netease_api.py --serve --port 8084   # 常驻 HTTP 服务（game_manager 用这个）

HTTP API：
    GET /health                  探活（含内核是否加载）
    GET /command?cmd=点歌%20晴天  透传 handle()（点歌/下一首/暂停/继续/停止/队列 都走这里）
    GET /status                  当前状态 + 队列（正在播 / 观众插队队列 / 正常队列）
    GET /queue                   队列快照
    GET /next | /pause | /resume | /stop   文本命令的 REST 别名（同样透传内核）
    GET /volume?value=500        设播放音量 0-1000（**只给统筹页面板手动调用**：
                                 不接 LLM 判断层、不接弹幕/语音路由，防恶搞调爆音量）
    GET /volume                  读当前音量
"""
import argparse
import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------- 配置 ----------------
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORT = 8084
KERNEL_MODULE = "netease_player"

# ---------------- 内核（宽松导入） ----------------
# 内核在 import 期就会建 MCI 播放器 + 起播完监控线程（这正是"常驻"的来源）。
# 非 Windows 上 `ctypes.windll` 不存在 → 导入失败；这里兜住，让 HTTP 层仍可起来。
_kernel = None
_kernel_error = ""
try:
    if PLUGIN_DIR not in sys.path:
        sys.path.insert(0, PLUGIN_DIR)
    import netease_player as _kernel  # noqa: E402
except Exception as _e:  # pragma: no cover - 依赖宿主平台
    _kernel_error = f"{type(_e).__name__}: {_e}"


def _kernel_ok():
    return _kernel is not None


def _call(cmd, priority=True):
    """把文本命令透传给内核。内核没加载 → 返回结构化错误（不让 HTTP 炸）。"""
    if not _kernel_ok():
        return {"ok": False, "action": "none", "msg": "播放内核未加载",
                "kernel_error": _kernel_error}
    try:
        return _kernel.handle(cmd, priority=priority)
    except Exception as e:
        return {"ok": False, "action": "none", "msg": f"内核异常: {type(e).__name__}: {e}"}


def _volume_now():
    """当前音量（内核没加载 → 0）。"""
    try:
        return int(getattr(_kernel, "VOLUME", 0) or 0)
    except Exception:
        return 0


def _set_volume(value):
    """设播放音量（内核的 0-1000 口径）。

    **只给统筹页面板手动调用**：不接 LLM 判断层、不接弹幕/语音路由（防止有人喊一句就把音量调爆）。
    不改内核逻辑：只改它的模块常量 `VOLUME`（**之后每首新歌**都用新值），
    并对**当前正在播的那首**直接发一条 MCI setaudio（立刻生效）。
    """
    try:
        v = max(0, min(1000, int(str(value).strip())))
    except Exception:
        return {"ok": False, "error": "value 需要 0-1000 的整数"}
    if not _kernel_ok():
        return {"ok": False, "msg": "播放内核未加载", "kernel_error": _kernel_error}
    try:
        _kernel.VOLUME = v                       # 之后每首新歌生效
    except Exception as e:
        return {"ok": False, "error": "写内核音量失败: %s" % e}
    try:
        _kernel._PLAYER._send("setaudio %s volume to %d" % (_kernel._MciPlayer._alias, v))
        return {"ok": True, "volume": v, "applied_live": True}
    except Exception as e:
        # 当前没在播 / MCI 会话不存在都属正常：下首歌仍会用新音量
        return {"ok": True, "volume": v, "applied_live": False, "note": str(e)[:80]}


def _status():
    """当前状态 + 队列。只读：用内核的"队列"命令拿队列，用模块级标志拿播放态。"""
    if not _kernel_ok():
        # 【约定】/status 的 `ok` 表示"状态读到了"，不是"内核可用"。
        # 内核缺失是**降级运行**，如实另报 kernel_loaded/degraded ——
        # 否则统筹页会把"服务好好的、只是内核没加载"显示成大红灯（混淆两种故障）。
        return {"ok": True, "kernel_loaded": False, "kernel_error": _kernel_error,
                "degraded": True,
                "playing": False, "paused": False, "current": None,
                "vip_queue": [], "normal_queue": [], "queue": 0, "volume": 0}
    q = _call("队列", priority=True)
    vip = q.get("vip_queue") or []
    normal = q.get("normal_queue") or []
    mode = ""
    try:
        mode = _kernel._PLAYER.status()          # 内核对 MCI 的只读查询
    except Exception:
        pass
    return {
        "ok": True,
        "kernel_loaded": True,
        "kernel_error": "",
        "degraded": False,
        "playing": bool(getattr(_kernel, "_PLAYING", False)),
        "paused": bool(getattr(_kernel, "_IS_PAUSED", False)),
        "preparing": bool(getattr(_kernel, "_ACTIVE", False)),
        "current": q.get("current"),
        "vip_queue": vip,
        "normal_queue": normal,
        "queue": len(vip) + len(normal),
        "mci_mode": mode,
        "volume": _volume_now(),
        "msg": q.get("msg", ""),
    }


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

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        path = parsed.path.rstrip("/") or "/"
        try:
            if path == "/health":
                st = _status()
                self._send({"ok": True, "plugin": "netease_music",
                            "kernel_loaded": st["kernel_loaded"],
                            "kernel_error": st["kernel_error"],
                            "playing": st["playing"], "queue": st["queue"]})
            elif path == "/status":
                self._send(_status())
            elif path == "/volume":
                v = qs.get("value", [None])[0]
                if v is None:
                    self._send({"ok": True, "volume": _volume_now()})
                else:
                    self._send(_set_volume(v))
            elif path == "/command":
                cmd = qs.get("cmd", [""])[0]
                if not cmd.strip():
                    self._send({"ok": False, "msg": "缺少 cmd 参数（例：/command?cmd=点歌 晴天）"}, 400)
                else:
                    self._send(_call(cmd))
            elif path == "/queue":
                self._send(_call("队列"))
            elif path == "/next":
                self._send(_call("下一首"))
            elif path == "/pause":
                self._send(_call("暂停"))
            elif path == "/resume":
                self._send(_call("继续"))
            elif path == "/stop":
                self._send(_call("停止"))
            else:
                self._send({"ok": False, "error": f"未知路径: {path}",
                            "hint": "/health /status /command?cmd= /queue /next /pause /resume "
                                    "/stop /volume?value="}, 404)
        except Exception as e:
            self._send({"ok": False, "error": f"内部错误: {type(e).__name__}: {e}"}, 500)

    def log_message(self, fmt, *args):
        pass  # 静默日志，避免刷屏


def serve(port=DEFAULT_PORT):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"[netease_music] HTTP 服务已启动: http://127.0.0.1:{port}  "
          f"(内核 {'已加载' if _kernel_ok() else '未加载: ' + _kernel_error})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


# ---------------- CLI ----------------
def cli():
    ap = argparse.ArgumentParser(description="网易云音乐插件（HTTP 层）")
    ap.add_argument("cmd", nargs="*", help="透传给内核的文本命令，如：点歌 晴天")
    ap.add_argument("--serve", action="store_true", help="常驻 HTTP 服务")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--status", action="store_true", help="打印状态后退出")
    ap.add_argument("--normal", action="store_true", help="主程序自身播放（进正常队列，不插队）")
    args = ap.parse_args()

    if args.serve:
        serve(args.port)
        return
    if args.status:
        print(json.dumps(_status(), ensure_ascii=False))
        return
    text = " ".join(args.cmd).strip()
    if not text:
        print(json.dumps({"ok": False, "msg": "用法: python netease_api.py \"点歌 晴天\""},
                         ensure_ascii=False))
        return
    print(json.dumps(_call(text, priority=not args.normal), ensure_ascii=False))


if __name__ == "__main__":
    cli()
