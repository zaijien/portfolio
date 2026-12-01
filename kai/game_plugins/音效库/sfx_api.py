# -*- coding: utf-8 -*-
"""
音效库插件（楷插件 #2）
====================
pygame.mixer 多通道播放内核 + HTTP API + CLI。

设计要点：
- 多通道叠加播放：BGM 循环不中断，掌声/笑声等音效可同时叠加（直播刚需）
- 双触发：凯主程序通过 HTTP API 主动调用；人手操面板由项目组另行制作（本插件不包含网页）
- 独立进程，不修改 kai.py 主程序
- 音效文件放 sounds/ 目录（支持 wav/mp3/ogg），文件名即音效名

用法：
    python sfx_api.py list                 # 列出可用音效
    python sfx_api.py play 鼓掌            # 播放音效（叠加）
    python sfx_api.py stop 鼓掌            # 停止指定音效
    python sfx_api.py stopall              # 停止全部音效
    python sfx_api.py bgm 背景音乐         # 循环播放 BGM
    python sfx_api.py bgmstop              # 停止 BGM
    python sfx_api.py --serve --port 8086  # 常驻 HTTP 服务

HTTP API（供凯/面板/统筹页调用）：
    GET /health                 探活
    GET /list                   音效列表
    GET /play?name=鼓掌         播放（叠加）
    GET /stop?name=鼓掌         停止指定
    GET /stopall                停止全部
    GET /bgm?name=背景音乐      播放BGM（循环）
    GET /bgm?action=stop        停止BGM
    GET /volume?value=80        设主音量（0-100）
    GET /status                 当前状态（在播音效/BGM/音量）
"""
import argparse
import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------- 配置 ----------------
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
SOUND_DIR = os.path.join(PLUGIN_DIR, "sounds")
SUPPORTED_EXT = (".wav", ".mp3", ".ogg", ".flac", ".m4a")
DEFAULT_PORT = 8086
MASTER_VOLUME = 80          # 默认主音量 0-100
MAX_CHANNELS = 32           # 并发音效通道数（叠加上限）


# ---------------- 播放内核（pygame.mixer 多通道） ----------------
class SoundBoard:
    def __init__(self, sound_dir=SOUND_DIR):
        self.sound_dir = sound_dir
        self.mixer_ready = False
        self.mixer_error = ""
        self.pygame = None
        self.sounds = {}          # name -> pygame Sound 对象
        self.play_slots = {}      # slot_id -> (name, channel)
        self._lock = threading.Lock()
        self.master_volume = MASTER_VOLUME
        self.bgm_channel = None
        self.bgm_name = None
        self.bgm_sound = None
        self._init_mixer()
        self._scan_sounds()

    # ---- 初始化 ----
    def _init_mixer(self):
        try:
            import pygame
            self.pygame = pygame
            # 直播场景：44100Hz 立体声 16bit，缓冲 512ms 抗卡顿
            pygame.mixer.pre_init(44100, -16, 2, 512)
            pygame.mixer.init()
            pygame.mixer.set_num_channels(MAX_CHANNELS)
            self.mixer_ready = True
        except Exception as e:
            self.mixer_ready = False
            self.mixer_error = f"pygame.mixer 初始化失败: {e}"

    def _scan_sounds(self):
        """扫描 sounds/ 目录，文件名（去扩展名）即音效名"""
        if not os.path.isdir(self.sound_dir):
            return
        for fn in sorted(os.listdir(self.sound_dir)):
            low = fn.lower()
            if not low.endswith(SUPPORTED_EXT):
                continue
            name = os.path.splitext(fn)[0]
            path = os.path.join(self.sound_dir, fn)
            if not self.mixer_ready:
                break
            try:
                snd = self.pygame.mixer.Sound(path)
                self.sounds[name] = snd
            except Exception as e:
                print(f"[warn] 音效加载失败 {fn}: {e}", file=sys.stderr)

    def _set_channel_volume(self, channel):
        channel.set_volume(self.master_volume / 100.0)

    # ---- 播放（叠加） ----
    def play(self, name, volume=None):
        """播放音效，叠加：每次调用占用一个空闲通道"""
        if not self.mixer_ready:
            return {"ok": False, "error": self.mixer_error}
        with self._lock:
            if name not in self.sounds:
                return {"ok": False, "error": f"音效不存在: {name}", "available": list(self.sounds)[:20]}
            ch = self.pygame.mixer.find_channel()
            if ch is None:
                return {"ok": False, "error": "通道已满（并发音效过多），先 stop 一些"}
            v = (volume if volume is not None else self.master_volume) / 100.0
            ch.set_volume(v)
            ch.play(self.sounds[name])
            self.play_slots[ch.get_busy() and id(ch) or id(ch)] = (name, ch)
            return {"ok": True, "name": name, "channel": id(ch)}

    def stop(self, name=None):
        """停止指定音效；name=None 时停止全部音效（不含 BGM）"""
        if not self.mixer_ready:
            return {"ok": False, "error": self.mixer_error}
        with self._lock:
            stopped = []
            for slot_id, (n, ch) in list(self.play_slots.items()):
                if name is None or n == name:
                    ch.stop()
                    stopped.append(n)
                    del self.play_slots[slot_id]
            return {"ok": True, "stopped": stopped}

    # ---- BGM（单独通道，循环） ----
    def play_bgm(self, name):
        if not self.mixer_ready:
            return {"ok": False, "error": self.mixer_error}
        with self._lock:
            if name not in self.sounds:
                return {"ok": False, "error": f"音效不存在: {name}", "available": list(self.sounds)[:20]}
            if self.bgm_channel is not None:
                self.bgm_channel.stop()
            ch = self.pygame.mixer.find_channel()
            if ch is None:
                return {"ok": False, "error": "通道已满"}
            ch.set_volume(self.master_volume / 100.0)
            ch.play(self.sounds[name], loops=-1)   # 循环
            self.bgm_channel = ch
            self.bgm_name = name
            self.bgm_sound = self.sounds[name]
            return {"ok": True, "bgm": name}

    def stop_bgm(self):
        if not self.mixer_ready:
            return {"ok": False, "error": self.mixer_error}
        with self._lock:
            if self.bgm_channel is not None:
                self.bgm_channel.stop()
                self.bgm_channel = None
                self.bgm_name = None
                self.bgm_sound = None
            return {"ok": True}

    # ---- 音量 ----
    def set_volume(self, value):
        try:
            v = max(0, min(100, int(value)))
        except (TypeError, ValueError):
            v = MASTER_VOLUME
        self.master_volume = v
        # 应用已播通道音量
        with self._lock:
            for _sid, (n, ch) in self.play_slots.items():
                self._set_channel_volume(ch)
            if self.bgm_channel is not None:
                self._set_channel_volume(self.bgm_channel)
        return {"ok": True, "volume": v}

    # ---- 状态 ----
    def status(self):
        with self._lock:
            playing = [n for _sid, (n, ch) in self.play_slots.items() if ch.get_busy()]
            return {
                "ok": True,
                "mixer_ready": self.mixer_ready,
                "mixer_error": self.mixer_error if not self.mixer_ready else "",
                "playing": playing,
                "bgm": self.bgm_name,
                "volume": self.master_volume,
                "sound_count": len(self.sounds),
            }

    def list_sounds(self):
        return {"ok": True, "sounds": sorted(self.sounds), "dir": self.sound_dir}


# ---------------- HTTP 服务 ----------------
class Handler(BaseHTTPRequestHandler):
    board = None  # 类级共享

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
        b = self.board

        try:
            if path == "/health":
                st = b.status()
                self._send({"ok": True, "plugin": "soundboard",
                            "mixer_ready": st["mixer_ready"],
                            "sound_count": st["sound_count"]})
            elif path == "/list":
                self._send(b.list_sounds())
            elif path == "/play":
                name = qs.get("name", [""])[0]
                vol = qs.get("volume", [None])[0]
                vol = int(vol) if vol is not None and vol.isdigit() else None
                self._send(b.play(name, vol))
            elif path == "/stop":
                name = qs.get("name", [None])[0]
                self._send(b.stop(name))
            elif path == "/stopall":
                self._send(b.stop())
            elif path == "/bgm":
                name = qs.get("name", [""])[0]
                action = qs.get("action", ["play"])[0]
                if action == "stop":
                    self._send(b.stop_bgm())
                else:
                    self._send(b.play_bgm(name))
            elif path == "/volume":
                v = qs.get("value", [None])[0]
                if v is None:
                    self._send({"ok": True, "volume": b.master_volume})
                else:
                    self._send(b.set_volume(v))
            elif path == "/status":
                self._send(b.status())
            else:
                self._send({"ok": False, "error": f"未知路径: {path}",
                            "hint": "/health /list /play /stop /stopall /bgm /volume /status"}, 404)
        except Exception as e:
            self._send({"ok": False, "error": f"内部错误: {e}"}, 500)

    def log_message(self, fmt, *args):
        pass  # 静默日志，避免刷屏


def serve(port=DEFAULT_PORT):
    board = SoundBoard()
    Handler.board = board
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"[soundboard] 音效库 HTTP 服务已启动: http://127.0.0.1:{port}  (音效 {len(board.sounds)} 个)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


# ---------------- CLI ----------------
def cli():
    ap = argparse.ArgumentParser(description="音效库插件")
    ap.add_argument("cmd", nargs="?", default="list",
                    help="list / play <name> / stop <name> / stopall / bgm <name> / bgmstop / status")
    ap.add_argument("arg", nargs="?", default=None)
    ap.add_argument("--serve", action="store_true", help="常驻 HTTP 服务")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args()

    if args.serve:
        serve(args.port)
        return

    board = SoundBoard()
    if args.cmd == "list":
        r = board.list_sounds()
        print("可用音效:", ", ".join(r["sounds"]) if r["sounds"] else "(sounds/ 目录为空，放入 wav/mp3/ogg 文件即可)")
    elif args.cmd == "play":
        r = board.play(args.arg)
        print(json.dumps(r, ensure_ascii=False))
        if r.get("ok"):
            # 阻塞等待该音效播完（一次性音效，播完自动退出）
            while True:
                with board._lock:
                    busy = any(ch.get_busy() for _s, (_n, ch) in board.play_slots.items())
                if not busy:
                    break
                time.sleep(0.05)
    elif args.cmd == "stop":
        print(json.dumps(board.stop(args.arg), ensure_ascii=False))
    elif args.cmd == "stopall":
        print(json.dumps(board.stop(), ensure_ascii=False))
    elif args.cmd == "bgm":
        r = board.play_bgm(args.arg)
        print(json.dumps(r, ensure_ascii=False))
        if r.get("ok"):
            # BGM 循环播放：保持进程常驻，Ctrl+C 退出
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                board.stop_bgm()
    elif args.cmd == "bgmstop":
        print(json.dumps(board.stop_bgm(), ensure_ascii=False))
    elif args.cmd == "status":
        print(json.dumps(board.status(), ensure_ascii=False))
    else:
        print(f"未知命令: {args.cmd}")
        ap.print_help()


if __name__ == "__main__":
    cli()
