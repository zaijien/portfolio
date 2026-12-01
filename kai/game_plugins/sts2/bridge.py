# -*- coding: utf-8 -*-
"""
bridge.py — 杀戮尖塔2 插件（楷插件 #4：STS2）阶段1：**状态面板 + 人工手操**
==========================================================================
本文件只做两件事：
  ① 满足统筹页（hub）的插件契约：`/health` + `/status`，以及 manifest 里声明的 actions；
  ② 把面板/CLI 的动作转给 `upstream.py`（STS2-Agent MOD 的本机 HTTP API）。

【/health 与 /status 的分工（千万别弄混）】
  `/health` → **插件进程活着**就返回 200。游戏没开、MOD 没起，也必须是 200。
              否则统筹页会把插件判成"离线"、把整块操作面板禁掉
              （判据在 hub.py 的 probe()：/health 拿得到 = online）。
  `/status` → 才报"MOD 在不在 / 游戏在不在 / 什么阶段"。这些为假时它**照常 200**，
              只是 `waiting=true` 并把原因写在 `note`（决策者口径：**"等待中"**）。

【为什么 /status 不去拉 /state】
  MOD 自己的文档写明 `/state` 是**原始**载荷、"roughly 4,000-9,500 tokens"、且在游戏线程上
  重建。而统筹页每隔几秒就轮询一次 `/api/plugins`（进而调我们的 `/status`）——
  拿它当轮询源等于每隔几秒往游戏线程砸一份几万字的快照。
  所以：`/status` 只读**便宜的** `/health`；完整状态由面板的「读当前状态」按钮按需拉。

【阶段1 的边界】
  · 不接决策模型，不做自动打牌 —— 那是阶段2（而且 MOD **自带**模型配置与自动游玩，见 README）。
  · **不碰 kai.py**（决策者拍板："先只上统筹页"）：所以观众在弹幕里指挥出牌，
    楷现在完全不知道有这局游戏。直播联动是阶段3，要改 kai.py 三处。

形态：
  HTTP 服务（game_manager 走这条）：  python bridge.py --serve [--port 8091]
  CLI 自检（不连上游）：              python bridge.py --selftest

本插件独立于凯主程序（kai.py）运行。
"""
import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import upstream

# ==================== 配置区 ====================
SERVE_PORT = 8091          # HTTP 服务默认端口（与 manifest.json 的 control_port 一致）
# ==================== 配置区结束 ====================

# 只读观测痕迹（供 /status 展示"上一次动作干了什么"）；异常全吞，观测不许影响主链路
_OBS = {"calls": 0, "errors": 0, "last": None, "last_ts": None}
_OBS_LOCK = threading.Lock()


def _note(ok, label, detail=""):
    try:
        with _OBS_LOCK:
            _OBS["calls"] += 1
            if not ok:
                _OBS["errors"] += 1
            _OBS["last"] = ("%s %s" % (label, detail)).strip()
            _OBS["last_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass


def _int_or_none(v):
    v = str(v or "").strip()
    if v == "":
        return None
    return int(v)


def _dispatch(label, fn, *a, **kw):
    """统一动作入口：把上游异常翻成**给人看的话**，绝不 500、绝不假装成功。"""
    cfg = upstream.load_config()
    try:
        res = fn(cfg, *a, **kw)
        ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
        _note(ok, label, "" if ok else str(res.get("error"))[:80])
        return res
    except upstream.GameNotRunning as e:
        # 正常状态（游戏没开）：如实说"等待中"，不是错误
        _note(False, label, "等待中")
        return {"ok": False, "waiting": True, "error": str(e),
                "hint": "游戏没开 / 没带 Mod 启动。开了之后面板会自动认出它"}
    except Exception as e:
        _note(False, label, type(e).__name__)
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _state_call(cfg):
    """读状态 → 统一信封 {"ok": True, "state": <MOD 原始载荷>}。

    为什么要包一层：MOD 的 `/state` 返回的是**裸载荷**（没有 ok 字段），而本插件失败时
    返回的是 `{"ok": false, ...}`。两种形状混着发，面板判成败时 `r.get("ok")` 会拿到 None
    （实测踩到过）。包一层之后成功/失败同形。
    """
    return {"ok": True, "state": upstream.game_state(cfg)}


def _status_obj():
    """`/status` 内容：只读便宜的 /health。**任何情况下都返回可 JSON 化的 dict**。"""
    cfg = upstream.load_config()
    out = {
        "ok": True,
        "plugin": "sts2_agent",
        "phase": "1 骨架（状态面板 + 人工手操）",
        "port": SERVE_PORT,
        "waiting": True,
        "note": "",
        "upstream_base": None,
        "upstream_health": None,
        "state_hint": "完整状态在「读当前状态」按钮里按需拉（MOD 文档：原始 /state 约 4k-9.5k tokens，不轮询）",
    }
    try:
        base, h, note = upstream.discover_base(cfg)
        out["note"] = note
        if base:
            out["waiting"] = False
            out["upstream_base"] = base
            out["upstream_health"] = h
            out["note"] = "%s · status=%s · play_running=%s · mod=%s · game=%s" % (
                note, (h or {}).get("status"), (h or {}).get("play_running"),
                (h or {}).get("mod_version"), (h or {}).get("game_version"))
        else:
            out["note"] = "等待中：" + note + "（游戏未开或未带 Mod 启动）"
    except Exception as e:
        out["note"] = "探活异常：%s: %s" % (type(e).__name__, e)
    with _OBS_LOCK:
        out["calls"] = _OBS["calls"]
        out["error_calls"] = _OBS["errors"]
        out["last_action"] = _OBS["last"]
        out["last_ts"] = _OBS["last_ts"]
    return out


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        path = parsed.path.rstrip("/") or "/"
        g = lambda k: (qs.get(k) or [""])[0]          # noqa: E731

        # ---- 契约①：探活。进程活着就 200，与游戏/上游无关 ----
        if path == "/health":
            self._json({"ok": True, "plugin": "sts2_agent", "port": SERVE_PORT})
            return

        # ---- 契约②：状态。上游不通也 200 + waiting=true ----
        if path == "/status":
            self._json(_status_obj())
            return

        # ---- 读原始状态（按需，别轮询）----
        if path == "/state":
            self._json(_dispatch("读状态", _state_call))
            return

        # ---- 唯一动作出口：动作名**从状态里的 available_actions 来**，本层只透传 ----
        if path == "/act":
            action = g("action").strip()
            if not action:
                self._json({"ok": False, "error": "missing_action",
                            "hint": "action 必须来自 /state 的 available_actions"}, code=400)
                return
            try:
                ci, ti, oi = _int_or_none(g("card_index")), _int_or_none(g("target_index")), \
                    _int_or_none(g("option_index"))
            except ValueError:
                self._json({"ok": False, "error": "索引必须是整数"}, code=400)
                return
            self._json(_dispatch("act %s" % action, upstream.act, action,
                                 card_index=ci, target_index=ti, option_index=oi,
                                 reason=(g("reason") or None)))
            return

        # ---- 两个最常用动作的快捷方式（都只是 act 的别名）----
        if path == "/play":
            raw = g("card_index") or g("idx")
            if str(raw).strip() == "":
                self._json({"ok": False, "error": "missing_card_index",
                            "hint": "card_index 来自 /state 的 combat.hand 序号"}, code=400)
                return
            try:
                ci, ti = int(raw), _int_or_none(g("target_index") or g("target"))
            except ValueError:
                self._json({"ok": False, "error": "card_index/target_index 必须是整数"}, code=400)
                return
            self._json(_dispatch("play_card %s->%s" % (ci, ti),
                                 upstream.play_card, ci, ti))
            return
        if path == "/end_turn":
            self._json(_dispatch("end_turn", upstream.end_turn))
            return

        self._json({"ok": False, "error": "not_found",
                    "hint": "/health /status /state /act /play /end_turn"}, code=404)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _selftest():
    """不连上游，只验本文件：/status 形状 + 没动作名时必须报 400/等待中（不许假装成功）。"""
    fails = []
    st = _status_obj()
    for k in ("ok", "plugin", "waiting", "note", "upstream_base", "upstream_health"):
        if k not in st:
            fails.append("/status 缺字段 %s" % k)
    if not isinstance(st.get("waiting"), bool):
        fails.append("waiting 不是 bool")
    # 没游戏时：动作必须"等待中"，不能 ok=true
    if st.get("waiting"):
        for label, fn, a in (("state", upstream.game_state, ()),
                             ("end_turn", upstream.end_turn, ()),
                             ("act", upstream.act, ("end_turn",))):
            r = _dispatch(label, fn, *a)
            if r.get("waiting") is not True:
                fails.append("没游戏时 %s 没报等待中：%r" % (label, r))
    # 上游指纹判据本身
    if upstream._looks_like_sts2({"foo": 1}):
        fails.append("指纹太松：随便一个 dict 都认成 STS2")
    if not upstream._looks_like_sts2({"service": "x", "play_running": False}):
        fails.append("指纹太紧：标准 /health 认不出来")
    print("[sts2] selftest: %s" % ("FAIL " + "; ".join(fails) if fails else "PASS"))
    return 1 if fails else 0


def main():
    ap = argparse.ArgumentParser(description="杀戮尖塔2 插件（阶段1：状态面板 + 人工手操）")
    ap.add_argument("--serve", action="store_true", help="启动 HTTP 服务（game_manager 走这条）")
    ap.add_argument("--port", type=int, default=SERVE_PORT)
    ap.add_argument("--selftest", action="store_true", help="离线自检，不连上游")
    args = ap.parse_args()

    if args.selftest:
        return _selftest()

    if args.serve:
        srv = ThreadingHTTPServer(("127.0.0.1", args.port), _Handler)
        print(f"[sts2] HTTP 服务已启动: http://127.0.0.1:{args.port}"
              f"  /health  /status  /state  /act  /play  /end_turn")
        cfg = upstream.load_config()
        exp = upstream._explicit_base(cfg)
        print(f"[sts2] 上游 upstream_base = {exp or '(未配置 → 自动扫端口 %d..%d)' % (upstream.PORT_SCAN_START, upstream.PORT_SCAN_START + upstream.PORT_SCAN_COUNT - 1)}")
        try:
            base, _h, note = upstream.discover_base(cfg)
            print(f"[sts2] 上游探测：{'命中 ' + base if base else '等待中：' + note}")
        except Exception as e:
            print(f"[sts2] 上游探测异常：{type(e).__name__}: {e}")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            srv.shutdown()
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
