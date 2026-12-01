# -*- coding: utf-8 -*-
"""
upstream.py — STS2 上游适配层（**唯一**该动的文件）
==================================================
上游 = `CharTyr/STS2-Agent` 的 MOD（Steam 创意工坊 2868840/3796486050，v0.16.2）。

本文件不是猜的：契约全部从 **MOD 自己的 DLL 里抠出来**（它的"接入"页文案与字段格式串）。
出处（可复核）：
  D:\\steam\\steamapps\\workshop\\content\\2868840\\3796486050\\STS2AIAgent.dll

--------------------------------------------------------------------
【MOD 自己的原话】

  中文：「本机 HTTP API 始终可用：GET /health /state ，POST /action。
         MCP 打开后才会在同一端口暴露 /mcp。**地址以本页复制为准，不要写死 8080 或 8765**。」
  英文："The local HTTP API is always available: GET /health and /state, POST /action.
         /mcp appears on the same port only after MCP is turned on. Copy the address from
         this page instead of hardcoding 8080 or 8765."

【三个接口】

  GET /health → 便宜、随时可调。字段（DLL 的格式串顺序）：
      service, mod_version, protocol_version, game_version, status, api_host, api_port,
      process_id, instance_role, mcp_enabled, mcp_url, play_running, play_phase,
      stop_kind, session_requests, companion_*
      —— 注意它自带 `api_host` / `api_port`，**会自己报告地址**。

  GET /state  → **原始**状态载荷。MOD 自己的文档写明它"roughly 4,000-9,500 tokens"，
                且是在游戏线程上重建的。**所以绝不能拿它当轮询源**（统筹页每几秒刷一次）。
                只按需拉（面板上的「读当前状态」按钮）。

  POST /action → JSON 体（DLL 格式串）：
      {{ action, card_index, target_index, option_index, x, y, tool, reason, raw_state }}
    响应：{{ action, status, stable, previous, state }} / 出错 {{ error }}，
          错误对象 {{ code, message, details, retryable, status_code }}，
          details {{ field, submitted, valid_field, valid_indices, locked, available_actions }}。

【动作名绝不硬编码】
  MOD 的 skill 原文：「Only invoke actions that are present in `available_actions`.」
  动作目录随屏幕变化（战斗/地图/商店/事件/选牌…），由 `/state` 动态给出。
  所以本层只做**透传**：调用方给动作名，我们只负责发出去、并把错误原样带回来。

【端口是运行时挑的（这是关键工程约束）】
  DLL 里："Unable to bind a loopback HTTP port **starting at** {0}, including dynamically
  selected ports." → 它从起始端口往上找第一个能用的。
  实测吻合：2026-10-16 那台机器上 kai(8080/8081)+插件(8082-8087) 全占着 → 它落到了 **8088**；
  而 MOD 的示例配置里写的是 8080。**所以端口逐次会话可能不同，写死必错。**
  做法：优先用 mc_config.json 的 `upstream_base`（人工指定）；没配就**按端口扫**，
  并用 /health 的 `api_host`/`api_port` 自证身份。
--------------------------------------------------------------------
"""
import json
import os
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "mc_config.json")

DEFAULT_TIMEOUT = 8.0          # 动作要等游戏动画，给足
PROBE_TIMEOUT = 1.0            # 探活要快（统筹页探测只等 1.5s）
PORT_SCAN_START = 8080         # 与 DLL 的"starting at"一致
PORT_SCAN_COUNT = 60           # 8080..8139
PORT_CACHE_TTL = 30.0          # 端口缓存：MOD 的端口会变，但不必每次请求都全扫

_UP = {"base": "", "ts": 0.0}


class UpstreamNotConfigured(RuntimeError):
    """配置问题（人工指定了地址但不对）。"""


class GameNotRunning(RuntimeError):
    """**正常状态**：没找到 MOD 服务（游戏没开 / 没带 Mod 启动 / 还在加载）。
    不是 bug、不该报错 —— 对外一律表述为"等待中"。"""


def load_config():
    """读同目录 mc_config.json。读不到/坏了 → 只警告，不抛（服务必须能起来看面板）。"""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except Exception as e:
        print(f"[sts2] mc_config.json 读取失败（按空配置继续）: {type(e).__name__}: {e}")
        return {}


def _own_port():
    """本插件自己监听的端口（读同目录 manifest.json 的 control_port）→ 扫描时跳过。

    为什么必须跳：本插件的端口（8091）**落在扫描区间里**。不跳的话桥接会自己探自己，
    除了白费一次请求，还会让 HTTP 服务端在客户端提前断开时吐 BrokenPipeError
    traceback —— 而 control_api.log 正是统筹页「日志」面板读的那个文件，不能被它刷。
    """
    try:
        with open(os.path.join(HERE, "manifest.json"), encoding="utf-8") as f:
            p = int((json.load(f) or {}).get("control_port") or 0)
        return p
    except Exception:
        return 0



def _explicit_base(cfg=None):
    cfg = cfg if isinstance(cfg, dict) else load_config()
    return str(cfg.get("upstream_base") or "").strip().rstrip("/")


def timeout(cfg=None):
    cfg = cfg if isinstance(cfg, dict) else load_config()
    try:
        return float(cfg.get("upstream_timeout") or DEFAULT_TIMEOUT)
    except Exception:
        return DEFAULT_TIMEOUT


# ------------------------------------------------------------------ HTTP 小工具
def _http_json(url, timeout, payload=None):
    """GET（payload=None）或 POST JSON。返回 (ok, data)。异常**不吞成假成功**，如实上报。"""
    try:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        try:
            return True, json.loads(raw)
        except Exception:
            return False, {"error": "返回不是 JSON", "raw": raw[:400]}
    except urllib.error.HTTPError as he:
        body = ""
        try:
            body = he.read().decode("utf-8", "replace")[:600]
        except Exception:
            pass
        try:
            return False, json.loads(body)
        except Exception:
            return False, {"error": "HTTP %s" % he.code, "raw": body}
    except Exception as e:
        return False, {"error": "%s: %s" % (type(e).__name__, e)}


def _looks_like_sts2(h):
    """指纹：是不是 STS2 AI Agent 的 /health（不依赖 service 的具体取值）。"""
    if not isinstance(h, dict):
        return False
    return ("api_port" in h) or ("play_running" in h and "service" in h)


def _probe_base(base, cfg=None):
    """探一个 base。是 STS2 就返回 (health)；否则 None。"""
    ok, h = _http_json(base + "/health", PROBE_TIMEOUT)
    return h if (ok and _looks_like_sts2(h)) else None


def discover_base(cfg=None, force=False):
    """找出 MOD 的 base url。返回 (base, health, note)。

    顺序：① mc_config 的 upstream_base（人工指定，最高优先）
          ② 缓存（TTL 内）
          ③ 从 PORT_SCAN_START 往上扫，用 /health 指纹自证
    """
    cfg = cfg if isinstance(cfg, dict) else load_config()
    now = time.time()

    exp = _explicit_base(cfg)
    if exp:
        h = _probe_base(exp, cfg)
        if h:
            _UP.update(base=exp, ts=now)
            return exp, h, "人工指定"
        return "", None, "配置的 upstream_base 无响应或不是 STS2：%s" % exp

    if not force and _UP["base"] and (now - _UP["ts"]) < PORT_CACHE_TTL:
        h = _probe_base(_UP["base"], cfg)
        if h:
            _UP["ts"] = now
            return _UP["base"], h, "缓存"
        _UP["base"] = ""

    for i in range(PORT_SCAN_COUNT):
        port = PORT_SCAN_START + i
        if port == _own_port():
            continue                      # 别探自己（见 _own_port 的 why）
        base = "http://127.0.0.1:%d" % port
        h = _probe_base(base, cfg)
        if h:
            _UP.update(base=base, ts=now)
            return base, h, "端口扫描命中"
    return "", None, "扫了 %d..%d 都没找到 MOD 服务" % (
        PORT_SCAN_START, PORT_SCAN_START + PORT_SCAN_COUNT - 1)


# ------------------------------------------------------------------ 上游能力
def online(cfg=None):
    """上游在不在？返回 (bool, note)。**找不到就是"等待中"，不抛异常**（决策者要求）。"""
    base, h, note = discover_base(cfg)
    if base:
        st = str((h or {}).get("status") or "")
        run = (h or {}).get("play_running")
        return True, "在线 %s（status=%s play_running=%s）" % (base, st, run)
    return False, "等待中：" + note + "（游戏未开或未带 Mod 启动）"


def health(cfg=None):
    """原始 /health。找不到 → 抛 GameNotRunning。"""
    base, h, note = discover_base(cfg)
    if not base:
        raise GameNotRunning("等待中：" + note)
    return h


def game_state(cfg=None):
    """读**原始**状态（MOD 文档：约 4,000-9,500 tokens，游戏线程上重建 → 只按需调）。"""
    base, _h, note = discover_base(cfg)
    if not base:
        raise GameNotRunning("等待中：" + note)
    ok, d = _http_json(base + "/state", timeout(cfg))
    if not ok:
        raise RuntimeError("读 /state 失败：%s" % json.dumps(d, ensure_ascii=False)[:300])
    return d


def act(cfg, action, card_index=None, target_index=None, option_index=None,
        x=None, y=None, tool=None, reason=None, raw_state=False):
    """**唯一的动作出口**：POST /action。

    动作名由调用方给（**必须来自状态里的 available_actions**，本层不校验、不猜、不硬编码目录）。
    未给的索引字段一律**不发**（MOD 的请求体是"给哪个发哪个"）。
    """
    base, _h, note = discover_base(cfg)
    if not base:
        raise GameNotRunning("等待中：" + note)
    body = {"action": str(action)}
    for k, v in (("card_index", card_index), ("target_index", target_index),
                 ("option_index", option_index), ("x", x), ("y", y),
                 ("tool", tool), ("reason", reason)):
        if v is not None and v != "":
            body[k] = v
    if raw_state:
        body["raw_state"] = True
    ok, d = _http_json(base + "/action", timeout(cfg), payload=body)
    if not ok and isinstance(d, dict) and d.get("error"):
        return {"ok": False, "error": d.get("error"), "sent": body}
    return {"ok": True, "sent": body, "result": d}


def play_card(cfg, idx, target=None):
    """出牌（MOD 的 play_card 动作，索引字段名来自 DLL：card_index / target_index）。"""
    return act(cfg, "play_card", card_index=idx, target_index=target)


def end_turn(cfg):
    """结束回合（MOD 的 end_turn 动作，无索引参数）。"""
    return act(cfg, "end_turn")


def raw_command(cfg, cmd):
    """把一条**动作名**原样当 action 发出去（面板上的"任意动作"入口）。

    ⚠️ 这里只做透传：cmd 必须是 MOD 当前 `available_actions` 里的名字。
    本层**不会**替你把"下一首/暂停"这种中文映射成动作 —— 那种映射表就是"猜契约"。
    """
    return act(cfg, str(cmd).strip())
