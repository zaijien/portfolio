# -*- coding: utf-8 -*-
"""
netease_player.py — 网易云点歌工具（命令服务器内核 + 播放队列）
楷发命令 -> 搜索 -> 拿VIP播放URL -> 下载 -> MCI后台播放
多人点歌自动排队, 当前播完自动切下一首
纯命令、纯后台、零窗口、零第三方依赖（urllib + ctypes winmm + threading）

用法：
    python netease_player.py "点歌 晴天"        # 点歌(排队/立即播)
    python netease_player.py "下一首"           # 切歌
    python netease_player.py "暂停" / "继续"     # 暂停/恢复
    python netease_player.py "停止"             # 停止并清空队列
    python netease_player.py "队列"             # 查看排队
    python netease_player.py --login            # 登录（手机号+验证码）
    python netease_player.py --status           # 当前状态
    作为模块：from netease_player import handle; handle("点歌 晴天")
"""
import ctypes
import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

# ================= 配置区 =================
NETEASE_COOKIE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "netease_cookie.json")
QUALITY = "exhigh"          # exhigh=极高(默认) / lossless=无损(需VIP) / hires=Hi-Res(需VIP)
VOLUME = 500                # 播放音量 0-1000
CACHE_DIR = os.path.join(tempfile.gettempdir(), "netease_cache")
CACHE_KEEP = 5              # 缓存保留最近 N 首，超出自动删最旧的
TIMEOUT = 20
MONITOR_INTERVAL = 2        # 播完检测间隔(秒)
# =========================================

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
HEADERS = {
    "User-Agent": UA,
    "Referer": "https://music.163.com/",
    "Content-Type": "application/x-www-form-urlencoded",
}
# 疑似非原版词（跳过这些版本）
BAD_TAGS = re.compile(r"翻唱|Live|伴奏|Remix|DJ|纯音乐|吉他版|钢琴版|女声版|男声版|深情版|伤感版|国语版|现场|合唱|串烧|Cover|cover|KTV|消音|变调|加速|慢速|remix|DJ版")

_CMD_NEXT = ("下一首", "切歌", "下一位", "next", "换一首")
_CMD_PAUSE = ("暂停", "pause")
_CMD_RESUME = ("继续", "播放", "resume")
_CMD_STOP = ("停止", "stop", "不放了", "别放了")
_CMD_QUEUE = ("队列", "排队", "列表", "queue", "list")


def _load_cookie():
    try:
        with open(NETEASE_COOKIE_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get("cookie", "")
    except Exception:
        return ""


def _post(url, data):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), headers=HEADERS)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def _get(url, cookie=""):
    h = dict(HEADERS)
    if cookie:
        h["Cookie"] = cookie
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode())


# ================= 播放器 =================
class _MciPlayer:
    """Windows MCI 后台播放器：零依赖、无声窗口。先下载到本地再播。
    关键: MCI(mpegvideo) 是线程绑定的 —— 所有 MCI 调用必须在同一线程执行,
    否则跨线程 status 永远返回空。这里用专用线程 + 队列串行化所有调用。"""
    _mci = ctypes.windll.winmm.mciSendStringW
    _alias = "netease_song"

    def __init__(self):
        self._q = queue.Queue()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            fn = self._q.get()
            try:
                fn()
            except Exception:
                pass

    def _exec(self, fn):
        """把 fn 提交到 MCI 专用线程执行, 同步等待结果"""
        done = threading.Event()

        def task():
            try:
                fn()
            finally:
                done.set()

        self._q.put(task)
        done.wait()

    def _send(self, cmd):
        out = {}

        def run():
            buf = ctypes.create_unicode_buffer(256)
            out["r"] = self._mci(cmd, buf, 256, 0)
            out["v"] = buf.value

        self._exec(run)
        return out.get("r", -1), out.get("v", "")

    def _start(self, path):
        self.close()
        r, _ = self._send(f'open "{path}" type mpegvideo alias {self._alias}')
        if r != 0:
            return False, f"MCI打开失败({r})"
        self._send(f"setaudio {self._alias} volume to {VOLUME}")
        r, _ = self._send(f"play {self._alias}")
        if r != 0:
            return False, "MCI播放失败"
        return True, "ok"

    def play_file(self, path):
        return self._start(path)

    def pause(self):
        self._send(f"pause {self._alias}")

    def resume(self):
        self._send(f"play {self._alias}")

    def stop(self):
        self._send(f"stop {self._alias}")

    def close(self):
        self._send(f"stop {self._alias}")
        self._send(f"close {self._alias}")

    def status(self):
        _, v = self._send(f"status {self._alias} mode")
        return v or "stopped"


_PLAYER = _MciPlayer()
_PLAY_LOCK = threading.Lock()


def _download(url, path):
    """带防盗链头下载音频文件"""
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=TIMEOUT * 2) as resp:
        data = resp.read()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    _clean_cache()
    return len(data)


def _clean_cache():
    """缓存自动清理: 只保留最近 CACHE_KEEP 个文件"""
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        files = sorted(
            (os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR) if f.endswith(".mp3")),
            key=os.path.getmtime,
            reverse=True,
        )
        for old in files[CACHE_KEEP:]:
            try:
                os.remove(old)
            except Exception:
                pass
    except Exception:
        pass


# ================= 网易云 API =================
def search(keyword, limit=20):
    """搜索歌曲，返回 [{id, name, artist, album, duration, fee}]"""
    d = _post("https://music.163.com/api/cloudsearch/pc",
              {"s": keyword, "type": 1, "limit": limit, "offset": 0})
    songs = []
    for s in d.get("result", {}).get("songs", []):
        songs.append({
            "id": s["id"],
            "name": s.get("name", ""),
            "artist": "".join(a.get("name", "") for a in s.get("ar", [])),
            "album": s.get("al", {}).get("name", ""),
            "duration": s.get("dt", 0) // 1000,
            "fee": s.get("fee", 0),
        })
    return songs


def pick_original(songs):
    """在原版候选中挑最像原版的：过滤非原版词、正式版时长>150s"""
    best = None
    for s in songs:
        if BAD_TAGS.search(s["name"]):
            continue
        if s["duration"] < 150:
            continue
        if best is None:
            best = s
    return best


def pick_free(songs):
    """未登录时: 挑免费可播的原版 (fee=0)"""
    for s in songs:
        if s["fee"] != 0:
            continue
        if BAD_TAGS.search(s["name"]):
            continue
        if s["duration"] < 150:
            continue
        return s
    return None


def get_play_url(song_id, cookie=""):
    """拿播放URL。匿名拿不到VIP歌 -> 返回 None"""
    try:
        d = _get(f"https://music.163.com/api/song/enhance/player/url?id={song_id}&ids=[{song_id}]&br=320000", cookie)
    except Exception:
        d = _get(f"https://music.163.com/api/song/url/v1?id={song_id}&level={QUALITY}", cookie)
    data = d.get("data", [])
    if data:
        return data[0].get("url"), data[0].get("br", 0)
    return None, 0


# ================= 队列 =================
# 观众点歌 → _VIP_QUEUE（插队优先）; 正常播放 → _NORMAL_QUEUE
# 播放顺序: 先播完观众队列, 再按正常队列往下播
_VIP_QUEUE = []        # [{id,name,artist,duration,url}]
_NORMAL_QUEUE = []
_QUEUE_LOCK = threading.Lock()
_CURRENT = None        # 当前播放的 meta
_ACTIVE = False        # 是否有歌在播放/准备播放（下载中）→ 新点歌排队
_PLAYING = False       # MCI 实际在播（监控用它判定播完）
_IS_PAUSED = False     # 是否暂停中


def _next_meta():
    """取下一首: 观众队列优先, 空则正常队列。返回 meta 或 None"""
    with _QUEUE_LOCK:
        if _VIP_QUEUE:
            return _VIP_QUEUE.pop(0)
        if _NORMAL_QUEUE:
            return _NORMAL_QUEUE.pop(0)
        return None


def _queue_len():
    with _QUEUE_LOCK:
        return len(_VIP_QUEUE) + len(_NORMAL_QUEUE)


def _fetch_meta(keyword):
    """搜索+选歌+拿URL -> (meta, err)。有cookie优先原版VIP, 无cookie降级免费版"""
    songs = search(keyword)
    if not songs:
        return None, f"没搜到《{keyword}》"
    cookie = _load_cookie()
    if cookie:
        # 已登录: 原版优先（VIP 歌拿完整音质）
        target = pick_original(songs)
        if not target:
            return None, f"没搜到《{keyword}》的正式版"
    else:
        # 未登录: 只挑免费可播的
        target = pick_free(songs)
        if not target:
            return None, f"《{keyword}》需要登录（--login）才能放（都是VIP歌）"
    url, br = get_play_url(target["id"], cookie)
    if not url:
        if cookie:
            return None, f"《{target['name']}》- {target['artist']} 播放受限（VIP/版权）"
        return None, f"《{target['name']}》是VIP歌，需要先登录（--login）才能放原版"
    return {
        "id": target["id"],
        "name": target["name"],
        "artist": target["artist"],
        "duration": target["duration"],
        "url": url,
        "br": br,
    }, None


def _play_meta(meta):
    """下载(若未缓存)+播放"""
    with _PLAY_LOCK:
        path = os.path.join(CACHE_DIR, f"{meta['id']}.mp3")
        if not os.path.exists(path):
            try:
                _download(meta["url"], path)
            except Exception as e:
                return False, f"下载失败: {e}"
        return _PLAYER.play_file(path)


def _start_next():
    """取下一首播放（观众队列优先）；失败自动跳下一首。返回 (meta, msg)"""
    global _CURRENT, _ACTIVE, _PLAYING, _IS_PAUSED
    while True:
        meta = _next_meta()
        if meta is None:
            with _QUEUE_LOCK:
                if not _VIP_QUEUE and not _NORMAL_QUEUE:
                    _CURRENT = None
                    _ACTIVE = False
                    _PLAYING = False
                    _IS_PAUSED = False
                    return None, "队列已空"
            continue
        _CURRENT = meta
        _ACTIVE = True   # 进入"准备播放"(下载中), 新点歌开始排队
        _IS_PAUSED = False
        ok, msg = _play_meta(_CURRENT)
        if ok:
            _PLAYING = True   # 只有 MCI 真正开播才标记 playing
            return _CURRENT, "ok"
        # 播放失败: 跳过这首


def _monitor():
    """后台监控：当前歌播完(或播放中断)自动切下一首"""
    global _ACTIVE, _PLAYING
    while True:
        time.sleep(MONITOR_INTERVAL)
        if not _PLAYING or _IS_PAUSED:
            continue
        try:
            mode = _PLAYER.status()
        except Exception:
            continue
        if mode != "playing":
            # 播完/失败 -> 切下一首
            with _PLAY_LOCK:
                _PLAYER.close()
            _PLAYING = False
            _ACTIVE = False
            _start_next()


threading.Thread(target=_monitor, daemon=True).start()


# ================= 命令解析 =================
def _parse_command(text):
    """去掉点歌前缀, 返回歌名关键词"""
    t = text.strip()
    t = re.sub(r"^(点歌|点一首|来一首|放一首|播一首|帮我放|我想听|唱一首|放个|放|播|点)\s*", "", t)
    t = re.sub(r"[，。！？,.!?、\s]+$", "", t)
    return t


def handle(text, priority=True):
    """工具入口：handle("点歌 晴天") -> {ok, action, song, msg, queue, ...}
    priority=True  → 观众点歌, 插队到最前(_VIP_QUEUE)
    priority=False → 正常播放, 加入正常队列(_NORMAL_QUEUE)"""
    global _ACTIVE, _PLAYING, _IS_PAUSED
    t = text.strip()

    # ---- 控制命令 ----
    if t in _CMD_NEXT:
        with _PLAY_LOCK:
            _PLAYER.close()
        _PLAYING = False
        _ACTIVE = False
        nxt, _ = _start_next()
        return {"ok": True, "action": "next",
                "song": f"{nxt['name']} - {nxt['artist']}" if nxt else None,
                "queue": _queue_len(), "msg": "已切下一首" if nxt else "队列已空"}
    if t in _CMD_PAUSE:
        if _PLAYING and not _IS_PAUSED:
            with _PLAY_LOCK:
                _PLAYER.pause()
            _IS_PAUSED = True
            return {"ok": True, "action": "paused", "song": _CURRENT["name"] if _CURRENT else None,
                    "msg": "已暂停"}
        return {"ok": False, "action": "none", "msg": "当前没有在播的歌"}
    if t in _CMD_RESUME:
        if _PLAYING and _IS_PAUSED:
            with _PLAY_LOCK:
                _PLAYER.resume()
            _IS_PAUSED = False
            return {"ok": True, "action": "resumed", "song": _CURRENT["name"] if _CURRENT else None,
                    "msg": "已继续"}
        return {"ok": False, "action": "none", "msg": "当前没有暂停的歌"}
    if t in _CMD_STOP:
        with _PLAY_LOCK:
            _PLAYER.close()
        with _QUEUE_LOCK:
            _VIP_QUEUE.clear()
            _NORMAL_QUEUE.clear()
        _PLAYING = False
        _ACTIVE = False
        _IS_PAUSED = False
        return {"ok": True, "action": "stopped", "queue": 0, "msg": "已停止并清空队列"}
    if t in _CMD_QUEUE:
        with _QUEUE_LOCK:
            vip = [f"{m['name']} - {m['artist']}" for m in _VIP_QUEUE]
            normal = [f"{m['name']} - {m['artist']}" for m in _NORMAL_QUEUE]
        cur = f"{_CURRENT['name']} - {_CURRENT['artist']}" if _CURRENT else None
        msg = f"正在播: {_CURRENT['name']}；观众点歌排队 {len(vip)} 首，正常队列 {len(normal)} 首" if _CURRENT else "没有在播"
        return {"ok": True, "action": "queue", "current": cur,
                "vip_queue": vip, "normal_queue": normal, "msg": msg}

    # ---- 点歌 ----
    keyword = _parse_command(t)
    if not keyword:
        return {"ok": False, "action": "none", "song": "", "msg": "没听清要点什么歌"}

    meta, err = _fetch_meta(keyword)
    if err:
        return {"ok": False, "action": "not_found", "song": keyword, "msg": err}

    if priority:
        with _QUEUE_LOCK:
            position = len(_VIP_QUEUE) + 1   # 观众队内位置
            _VIP_QUEUE.append(meta)
    else:
        with _QUEUE_LOCK:
            position = len(_NORMAL_QUEUE) + 1
            _NORMAL_QUEUE.append(meta)

    if _ACTIVE:
        return {"ok": True, "action": "queued", "song": f"{meta['name']} - {meta['artist']}",
                "position": position, "priority": priority, "queue": _queue_len(),
                "msg": f"《{meta['name']}》已加入{'观众插队队列' if priority else '正常队列'}，前面还有 {position - 1} 首"}
    nxt, _ = _start_next()
    return {"ok": True, "action": "playing", "song": f"{nxt['name']} - {nxt['artist']}" if nxt else None,
            "queue": _queue_len(), "msg": f"正在播放《{nxt['name']}》- {nxt['artist']}"}


# ================= 登录 =================
def _login(phone, password=None, captcha=None):
    if captcha:
        d = _post("https://music.163.com/api/login/cellphone",
                  {"phone": phone, "captcha": captcha})
    else:
        d = _post("https://music.163.com/api/login/cellphone",
                  {"phone": phone, "password": password})
    if d.get("code") == 200:
        return d.get("cookie", "")
    raise RuntimeError(f"登录失败: {d.get('message', d.get('code'))}")


def cmd_login():
    phone = input("网易云手机号: ").strip()
    mode = input("登录方式 (1=密码 2=验证码): ").strip()
    if mode == "1":
        import getpass
        pwd = getpass.getpass("密码: ")
        cookie = _login(phone, password=pwd)
    else:
        r = _post("https://music.163.com/api/captcha/sent", {"cellphone": phone})
        print("验证码已发送:", r.get("message", "ok"))
        code = input("验证码: ").strip()
        cookie = _login(phone, captcha=code)
    with open(NETEASE_COOKIE_FILE, "w", encoding="utf-8") as f:
        json.dump({"phone": phone, "cookie": cookie}, f, ensure_ascii=False)
    print("登录成功，cookie 已保存 →", NETEASE_COOKIE_FILE)


# ================= CLI =================
if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--login":
        cmd_login()
    elif args and args[0] == "--status":
        print(json.dumps({
            "active": _ACTIVE, "playing": _PLAYING, "paused": _IS_PAUSED,
            "current": f"{_CURRENT['name']} - {_CURRENT['artist']}" if _CURRENT else None,
            "mode": _PLAYER.status(), "vip_queue": len(_VIP_QUEUE), "normal_queue": len(_NORMAL_QUEUE),
        }, ensure_ascii=False))
    else:
        q = " ".join(args) if args else input("点歌: ")
        r = handle(q, priority=("--normal" not in args))
        print(json.dumps(r, ensure_ascii=False))
