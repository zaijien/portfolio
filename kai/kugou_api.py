# -*- coding: utf-8 -*-
"""
酷狗点歌工具层（供判断层/导演层调用）
职责：
    1. 解析歌名：从弹幕原文剥离"点歌/放/来一首"等触发词
    2. 返回歌手：谁唱的
    3. 播放管理：播放 / 切歌（新歌自动顶掉旧的）/ 关闭
    4. 降级：VIP付费自动换可播版本、无歌名/搜不到/下载播放失败都有明确返回

数据接口：search / get_play_url / get_lyric / point_song
工具入口：handle(text) -> {ok, action, song, url, lyric, degraded, msg}
播放器：Windows MCI（ctypes 调系统自带 winmm.dll），零第三方依赖，后台无声窗口；
        优先直接流播酷狗 mp3 直链（零延迟），流播失败才下载到 %TEMP%/kugou_cache/ 兜底。
"""
import base64
import ctypes
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
TIMEOUT = 10
VOLUME = 500          # 播放音量 0-1000，按需调整
_CACHE_DIR = os.path.join(tempfile.gettempdir(), "kugou_cache")

# 登录态（VIP 歌完整音质）：
# 部署 MakcRe/KuGouMusicApi 服务（npm install && node app.js，默认端口 3000）后
# 在此开启。登录一次后 cookie 存 kugou_cookie.json，之后自动带登录态取 URL。
KG_API_SERVER = "http://127.0.0.1:3000"
KG_API_ENABLED = True          # 服务在线且有 cookie 时走登录态；False 则永远免登录
KG_QUALITY = "320"             # 会员音质：128 / 320 / flac
_COOKIE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kugou_cookie.json")

# 触发词剥离："帮我点歌/放一首/来一首/想听/唱" 等常见说法；"关掉/停止" 归为关闭
_CMD_PREFIX = re.compile(
    r"^(?:帮我|请|麻烦|给我)?(?:点(?:歌|首|个|一首|一下)|放(?:首|个|一首|一下)?|"
    r"来(?:首|一个|一首)?|唱(?:首|个|一首)?|听(?:首|个|一首)?|想听(?:首|个|一首)?|"
    r"来点|点播)\s*"
)
_CMD_STOP = re.compile(r"^(?:关掉|关闭|停止|停|别放了|别唱了|切走|不听了)")


def _fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "http://www.kugou.com/"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def search(keyword, limit=5):
    """搜索歌曲，返回 [{songname, singername, hash, duration}]，失败返回 []"""
    q = urllib.parse.quote(keyword)
    url = (f"http://ioscdn.kugou.com/api/v3/search/song?keyword={q}"
           f"&page=1&pagesize={limit}&showtype=10&plat=2&version=7910"
           f"&tag=1&correct=1&privilege=1&sver=5")
    try:
        d = _fetch(url)
    except Exception:
        return []
    out = []
    for s in (d.get("data") or {}).get("info") or []:
        out.append({
            "songname": s.get("songname", ""),
            "singername": s.get("singername", ""),
            "hash": s.get("hash", ""),
            "duration": s.get("duration", 0),
        })
    return out


def _match(keyword, song):
    """命中校验：歌名/歌手必须包含关键词，防止搜索接口模糊匹配播错歌"""
    k = re.sub(r"\s+", "", (keyword or "").lower())
    if len(k) < 2:
        return True
    for t in (song["songname"], song["singername"]):
        if k in re.sub(r"\s+", "", (t or "").lower()):
            return True
    return False


def _load_cookie():
    """读本地保存的酷狗登录 cookie（字符串），无则 None"""
    try:
        with open(_COOKIE_FILE, encoding="utf-8") as f:
            c = json.load(f)
        return c.get("cookie") if isinstance(c, dict) else None
    except Exception:
        return None


def _save_cookie(cookie_str):
    with open(_COOKIE_FILE, "w", encoding="utf-8") as f:
        json.dump({"cookie": cookie_str}, f, ensure_ascii=False)


def _server_online():
    """检测本地 KuGouMusicApi 服务是否在跑（本地请求不走代理）"""
    if not KG_API_ENABLED:
        return False
    try:
        # 本地服务探测/调用一律绕过系统代理，避免被代理拐走
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open(KG_API_SERVER + "/", timeout=3)
        return True
    except Exception:
        return False


def _vip_play_url(hash):
    """登录态优先：调本地服务 /song/url 拿会员完整音质 URL
    返回 (url, None) 成功；(None, 原因) 失败（无服务/无cookie/接口失败）
    """
    cookie = _load_cookie()
    if not cookie:
        return None, "未登录（无 cookie），用 kugou_api.py --login 登录一次"
    q = urllib.parse.urlencode({"hash": hash, "quality": KG_QUALITY, "cookie": cookie})
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"{KG_API_SERVER}/song/url?{q}",
                                     headers={"User-Agent": UA})
        with opener.open(req, timeout=TIMEOUT) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:
        return None, f"服务请求失败: {e}"
    url = d.get("url") or ""
    if isinstance(url, list):
        url = url[0] if url else ""
    if url:
        return url, None
    if d.get("errcode") == 20028:
        return None, ("酷狗账号风控中(20028)：需要在酷狗手机App完成一次验证"
                      "（发私信给非好友/参与活动弹出滑块就滑一下），验证后约两天内API正常")
    return None, f"服务未返回 URL（登录态失效？status={d.get('status')}）"


def get_play_url(hash):
    """拿播放地址。免费歌返回 (url, None)；VIP/无版权返回 (None, 原因)
    有登录态时走 /song/url 拿会员完整音质，失败自动退回免登录试听接口
    """
    if _server_online():
        url, err = _vip_play_url(hash)
        if url:
            return url, None
        # 登录态失败不立即报错，退回免登录接口
    key = hashlib.md5((hash + "kgcloudv2").encode()).hexdigest()
    url = (f"http://trackercdn.kugou.com/i/v2/?appid=1005&pid=2&cmd=25"
           f"&behavior=play&hash={hash}&key={key}")
    try:
        d = _fetch(url)
    except Exception as e:
        return None, f"接口异常: {e}"
    u = d.get("url") or ""
    if isinstance(u, list):  # 可能返回多个 CDN 地址，取第一个
        u = u[0] if u else ""
    if u:
        return u, None
    if d.get("status") == 2:
        return None, "VIP/付费歌曲，酷狗不提供试听地址"
    return None, f"无播放地址 status={d.get('status')}"


def _lyric_search(hash, keyword, duration_ms):
    """歌词候选检索，返回 {id, accesskey} 或 None"""
    params = {
        "ver": 1, "man": "no", "client": "pc",
        "keyword": keyword, "duration": duration_ms,
        "hash": hash, "album_audio_id": "", "lrctxt": 1,
    }
    url = "http://krcs.kugou.com/search?" + urllib.parse.urlencode(params)
    try:
        d = _fetch(url)
        cand = (d.get("candidates") or [{}])[0]
        if cand.get("id") and cand.get("accesskey"):
            return {"id": cand["id"], "accesskey": cand["accesskey"]}
    except Exception:
        pass
    return None


def get_lyric(hash, keyword="", duration_ms=0):
    """获取 LRC 歌词；失败返回 (None, 原因)，不阻塞播放"""
    hit = _lyric_search(hash, keyword, duration_ms)
    if not hit:
        return None, "未找到歌词"
    params = {
        "accesskey": hit["accesskey"], "charset": "utf8", "client": "pc",
        "fmt": "lrc", "id": hit["id"], "ver": 1,
    }
    url = "http://lyrics2.kugou.com/download?" + urllib.parse.urlencode(params)
    try:
        d = _fetch(url)
        content = d.get("content") or ""
        if content:
            return base64.b64decode(content).decode("utf-8", "ignore"), None
    except Exception as e:
        return None, f"歌词接口异常: {e}"
    return None, "歌词内容为空"


def point_song(keyword):
    """点歌核心：搜索（带命中校验）→ 依次试播放地址 → 返回第一个可播的
    返回 {song, url, vip(付费未播列表), lyric, err}；找不到可播歌时 song=None
    """
    songs = [s for s in search(keyword) if _match(keyword, s)]
    if not songs:
        return {"song": None, "url": None, "vip": [], "lyric": None,
                "err": "没搜到这首歌，换个名字试试"}
    vip = []
    for s in songs:
        url, err = get_play_url(s["hash"])
        if url:
            lrc, _ = get_lyric(s["hash"], s["songname"], s["duration"])
            return {"song": s, "url": url, "vip": vip, "lyric": lrc, "err": None}
        vip.append(f"{s['songname']}-{s['singername']}({err})")
    return {"song": None, "url": None, "vip": vip, "lyric": None,
            "err": "搜索到的都是付费歌曲，试试别的版本（DJ版/翻唱通常可播）"}


def _download(url, dest):
    """带 UA 下载 mp3 到本地，返回 True/False"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
            f.write(r.read())
        return os.path.getsize(dest) > 1000
    except Exception:
        return False


class _MciPlayer:
    """Windows MCI 后台播放器：ctypes 调 winmm.dll，零依赖、无声窗口
    直接播放网络 URL（mp3 直链），流播失败时由调用方降级下载本地播
    """
    _mci = ctypes.windll.winmm.mciSendStringW
    _buf = ctypes.create_unicode_buffer(256)
    _alias = "kugou_song"

    def _send(self, cmd):
        return self._mci(cmd, self._buf, 256, 0)

    def _start(self, target):
        self.close()
        r = self._send(f'open "{target}" type mpegvideo alias {self._alias}')
        if r != 0:
            return False
        self._send(f"setaudio {self._alias} volume to {VOLUME}")
        return self._send(f"play {self._alias}") == 0

    def play_url(self, url):
        return self._start(url)

    def play_file(self, path):
        return self._start(path)

    def stop(self):
        self._send(f"stop {self._alias}")

    def close(self):
        self._send(f"stop {self._alias}")
        self._send(f"close {self._alias}")

    def status(self):
        self._send(f"status {self._alias} mode")
        return self._buf.value or "stopped"


_PLAYER = _MciPlayer()
_CURRENT = None  # 当前播放的 {songname, singername, url, local_path}


def _parse_command(text):
    """从弹幕原文解析动作与歌名。返回 (action, keyword)
    action: 'stop' | 'play'；剥离触发词后的剩余即歌名
    """
    t = (text or "").strip()
    if _CMD_STOP.match(t):
        return "stop", ""
    t = _CMD_PREFIX.sub("", t).strip(" 　,，。!！？?")
    return "play", t


def handle(text):
    """工具层统一入口。输入弹幕原文或判断层清洗后的文本，输出结构化结果"""
    global _CURRENT
    action, keyword = _parse_command(text)
    if action == "stop":
        _PLAYER.stop()
        _CURRENT = None
        return {"ok": True, "action": "stop", "song": None, "url": None,
                "lyric": None, "degraded": None, "msg": "已停止播放"}

    if not keyword:
        return {"ok": False, "action": "play", "song": None, "url": None,
                "lyric": None, "degraded": None, "msg": "想听什么歌？把歌名告诉我"}

    r = point_song(keyword)
    if r["err"]:
        return {"ok": False, "action": "play", "song": None, "url": None,
                "lyric": None, "degraded": None, "msg": r["err"]}

    song, url = r["song"], r["url"]
    degraded = None
    if r["vip"]:
        degraded = "原版需要会员，已自动换可播版本：" + "、".join(
            v.split("(")[0] for v in r["vip"])

    # 优先直接流播 URL（零延迟）；失败才下载本地播；都不行降级只返回 URL
    played = False
    local = None
    if _PLAYER.play_url(url):
        played = True
    else:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        for old in os.listdir(_CACHE_DIR):  # 只留当前要播的，避免缓存堆积
            try:
                os.remove(os.path.join(_CACHE_DIR, old))
            except OSError:
                pass
        local = os.path.join(_CACHE_DIR, f"{song['hash']}.mp3")
        if _download(url, local) and _PLAYER.play_file(local):
            played = True
        else:
            degraded = (degraded + "；" if degraded else "") + "播放失败，仅返回播放地址"

    _CURRENT = {"songname": song["songname"], "singername": song["singername"],
                "url": url, "local_path": local if played else None}
    msg = f"已开始播放 {song['songname']} - {song['singername']}"
    return {"ok": True, "action": "play", "song": song, "url": url,
            "lyric": r["lyric"], "degraded": degraded, "msg": msg}


def status():
    """查询当前播放状态（供上层确认/调试）"""
    return {"current": _CURRENT, "player": _PLAYER.status()}


def login():
    """交互式登录：手机号 + 短信验证码（经本地 KuGouMusicApi 服务），cookie 存本地
    返回 (ok, msg)
    """
    if not _server_online():
        return False, "本地 KuGouMusicApi 服务未启动：先部署（npm install && node app.js）"
    mobile = input("酷狗账号手机号: ").strip()
    try:
        _fetch(f"{KG_API_SERVER}/captcha/sent?mobile={mobile}")
    except Exception as e:
        return False, f"发送验证码失败: {e}"
    code = input(f"短信已发送到 {mobile}，输入验证码: ").strip()
    url = f"{KG_API_SERVER}/login/cellphone?mobile={mobile}&code={code}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        resp = urllib.request.urlopen(req, timeout=TIMEOUT)
        body = json.loads(resp.read().decode("utf-8", "ignore"))
        # 登录 cookie 通过多个 Set-Cookie 响应头返回（token/userid/vip_type 等）
        setc = resp.headers.get_all("Set-Cookie", []) or []
        token_cookies = [c for c in setc if "token=" in c]
        if not token_cookies:
            return False, f"登录未成功（无 token，验证码过期或错误？）: {json.dumps(body, ensure_ascii=False)[:200]}"
        # 保留全部 cookie 键值（去掉 PATH/domain 等属性），存完整登录态
        cookie_str = "; ".join(c.split(";")[0] for c in setc if "=" in c.split(";")[0])
        _save_cookie(cookie_str)
        return True, "登录成功，cookie 已保存，VIP 歌可直接播放"
    except Exception as e:
        return False, f"登录请求失败: {e}"


def login_pwd(username, password):
    """账号密码登录（/login, v9/login_by_pwd）——社区验证此方式登录后可过风控拿VIP直链
    账号被强风控(20028)时可能仍被拦，冷却几小时后再试
    """
    if not _server_online():
        return False, "本地 KuGouMusicApi 服务未启动"
    cookie = _load_cookie() or ""
    q = urllib.parse.urlencode({"username": username, "password": password, "cookie": cookie})
    try:
        req = urllib.request.Request(f"{KG_API_SERVER}/login?{q}", headers={"User-Agent": UA})
        resp = urllib.request.urlopen(req, timeout=TIMEOUT)
        d = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception as e:
        return False, f"登录请求失败: {e}"
    data = (d.get("body") or {}).get("data") or d.get("data") or {}
    if d.get("status") == 1 and data.get("token"):
        setc = resp.headers.get_all("Set-Cookie", []) or []
        cookie_str = "; ".join(c.split(";")[0] for c in setc if "=" in c.split(";")[0]) if setc else ""
        if cookie_str:
            _save_cookie(cookie_str)
        else:
            merged = cookie
            for k, v in [("token", data.get("token")), ("userid", data.get("userid")),
                         ("vip_type", data.get("vip_type")), ("vip_token", data.get("vip_token"))]:
                if v is not None:
                    merged = "; ".join(p for p in merged.split(";") if p.strip().split("=")[0] != k) + f"; {k}={v}"
            _save_cookie(merged)
        return True, f"账号密码登录成功 userid={data.get('userid')} vip_type={data.get('vip_type')}"
    if d.get("error_code") == 20028:
        return False, "账号密码登录也被风控拦截(20028)：账号处于强风控期，冷却几小时后重试；或先在酷狗App完成一次验证"
    return False, f"登录未成功: {json.dumps(d, ensure_ascii=False)[:300]}"


if __name__ == "__main__":
    import sys
    if "--login" in sys.argv:
        ok, msg = login()
        print(msg)
    elif "--login-pwd" in sys.argv:
        i = sys.argv.index("--login-pwd")
        if len(sys.argv) < i + 3:
            print("用法: kugou_api.py --login-pwd <账号> <密码>")
        else:
            ok, msg = login_pwd(sys.argv[i + 1], sys.argv[i + 2])
            print(msg)
    else:
        for arg in sys.argv[1:]:
            res = handle(arg)
            print(f"输入[{arg}] -> {json.dumps(res, ensure_ascii=False, indent=1)[:400]}")
