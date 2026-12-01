# -*- coding: utf-8 -*-
"""
jev_shim.py — 「假 Jev」垫片 / 双向观测器
========================================
目的：让 STS2 AI Agent 的 **双层决策** 能用你本地的 llama（或任何 OpenAI 兼容端点），
      **完全不动 mod 的 DLL**。

为什么是垫片而不是改 DLL：
  · mod 自己把 `jevBaseUrl` 开放成了可配置项 → 改地址即可，**零改动、可回退**；
  · mod 是 Steam 创意工坊的订阅内容，**更新会覆盖**你改过的 DLL；
  · mod 的 LICENSE 是 AGPLv3（允许修改），但改编译好的 .NET 程序集既脆又没必要。

它做什么：
  · 在本地监听一个端口，对 mod 冒充 Jev：`POST /v1/systemone`、`GET /v1/models`
    （这两个路径是从 mod 的 DLL 里挖出来的：`SystemOnePath` / `/v1/models`）
  · 把请求**转发**到你的 OpenAI 兼容端点（llama.cpp / Ollama / LM Studio 的 `/v1/chat/completions`），
    并把上游响应**原样**送回
  · **两个方向全部落盘成 JSONL**（请求体、上游状态、上游响应、实际回给 mod 的字节）

⚠️ 诚实说明（别把它当成已经跑通的成品）：
  · mod 的 Jev **请求**形状我大概率能透传（DLL 里那一带字段与通用 LLM 客户端混在一起，**未确认**）；
  · mod 的 Jev **响应**形状我**没有确认**（.NET 反序列化用元数据名，静态挖不到字符串）。
  · 所以第一次运行的产物是**证据**，不是"应该能跑"：
      - 通了 → 直接就能用；
      - 报错 → 日志里有 mod 的原始请求 + 我们回的东西，缺什么一眼可见，我再按它补映射。

用法：
  # 1) 纯观测（不转发，直接回 400 并把收到的请求记下来）
  python jev_shim.py --port 8770 --dry-run

  # 2) 真转发到本地 llama（把 model 改写成上游真实模型名，因为 mod 会发 jev-latest）
  python jev_shim.py --port 8770 --upstream http://127.0.0.1:11434/v1 --model qwen2.5:14b

  # 然后把 mod 的 F8 →「Jev 执行层」里的 Base URL 填 http://127.0.0.1:8770
  #   API Key 随便填一个非空值（mod 会检查"未配置 Key"），模型名保持 jev-latest 即可
  # 日志：同目录 jev_shim_log.jsonl

本文件是工具，不属于 hub 插件（没有 manifest.json，统筹页不会扫到它）。
"""
import argparse
import http.client
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "jev_shim_log.jsonl")
UPSTREAM_TIMEOUT = 120          # Jev 那侧默认 90 秒超时，我们给足
MAX_LOG_BYTES = 20000           # 单条日志里 body 的截断长度

CFG = {"port": 8770, "upstream": "", "model": "", "dry_run": False, "up_path": "",
       "compact": False, "enrich": False, "noquit": False}


def _log(rec):
    try:
        rec["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _clip(s):
    s = s if isinstance(s, str) else str(s)
    return s if len(s) <= MAX_LOG_BYTES else s[:MAX_LOG_BYTES] + "…[截断]"


def _upstream_url():
    """算出真正要请求的上游 URL。

    两种用法：
      · `--upstream http://127.0.0.1:8095/v1/systemone`（**完整端点 URL**）→ 原样使用。
        Laya 就属于这种：它自己实现了 /v1/systemone，你直接把完整端点给它。
      · `--upstream http://host:11434/v1 --up-path /v1/chat/completions`（base + 路径）
        → 拼接，并避免 `/v1/v1/...` 重复（llama.cpp / Ollama 的 base 习惯带 /v1，实测踩到过）。

    `--up-path` 默认为空 = 原样使用 upstream 的路径。
    """
    u = urlparse(CFG["upstream"])
    base_path = (u.path or "").rstrip("/")
    if not CFG["up_path"]:
        return u, (base_path or "/")
    up = CFG["up_path"] if CFG["up_path"].startswith("/") else "/" + CFG["up_path"]
    if base_path.endswith("/v1") and up.startswith("/v1/"):
        path = base_path + up[len("/v1"):]
    else:
        path = base_path + up
    return u, path


# ---------------------------------------------------------------- 压缩重写（--compact）
# 背景（2026-10-16 抓包实测）：mod 发给 Laya 的请求 13206 字节 = state 8010(61%) + questions 4236(32%)，
#   其中真正跟"这一帧出哪张牌"有关的 criteria 只有 567 字节；instructions 里 3410 字节绝大部分是
#   一整节泛泛的英文 COMBAT playbook。Laya 的回答因此是**近乎均匀**的概率分布、confidence 仅 0.039
#   （阈值 0.35 → 必回退），mod 只好让 LLM 用 8.5 万 token 的 prompt 重做一遍 → 一步 200 秒。
#   而 Laya 自己的文档示例写的是 `state: {"message": "世界状态/描述"}` —— 要的是一段**文字描述**，
#   不是 8KB 嵌套 JSON。所以这里把 state 压成文字、把 playbook 丢掉，criteria 原样保留。
# ⚠️ 只用**抓包核实过**的字段名。结构没核实的屏幕（非 COMBAT）原样放行 —— 不猜。
def _enemy_intent_text(e):
    out = []
    for it in (e.get("intents") or []):
        if not isinstance(it, dict):
            out.append(str(it)[:40])
            continue
        t = str(it.get("intent_type") or "")
        d, hh = it.get("damage"), it.get("hits")
        if d:
            out.append("%s%s%s" % (t, d, ("×%s" % hh) if hh and hh > 1 else ""))
        else:
            out.append(("%s %s" % (t, it.get("label") or "")).strip())
    return " / ".join(x for x in out if x.strip()) or str(e.get("intent") or "")


def _pile_text(pile, cap=6):
    names = []
    for x in (pile or [])[:cap]:
        if isinstance(x, dict):
            names.append(str(x.get("line") or ",".join(x.get("card_ids") or []) or "?"))
        else:
            names.append(str(x)[:30])
    more = "" if len(pile or []) <= cap else " …共%d组" % len(pile)
    return " | ".join(names) + more


def _state_to_text(st):
    """原始 state → 一段紧凑战况文字。**只处理抓包核实过结构的 COMBAT**，其余返回空串。"""
    if not isinstance(st, dict) or st.get("screen") != "COMBAT":
        return ""
    c = st.get("combat") or {}
    p = c.get("player") or {}
    run = st.get("run") or {}
    L = ["战斗 第%s回合 | HP %s 格挡%s 能量%s" % (
        st.get("turn"), p.get("hp"), p.get("block"), p.get("energy"))]
    if p.get("powers"):
        L.append("自身状态: " + ", ".join(str(x) for x in p["powers"]))
    L.append("手牌:")
    for h in (c.get("hand") or []):
        if not isinstance(h, dict):
            continue
        tail = ""
        if not h.get("playable", True):
            tail += "（不可出：%s）" % (h.get("unplayable_reason") or h.get("why") or "?")
        if h.get("targets"):
            tail += " → 可选目标%s" % h["targets"]
        L.append("  %s %s%s" % (h.get("i"), h.get("line"), tail))
    L.append("敌人:")
    for e in (c.get("enemies") or []):
        if not isinstance(e, dict) or not e.get("alive", True):
            continue
        L.append("  %s %s %s 格挡%s 意图 %s%s" % (
            e.get("i"), e.get("name"), e.get("hp"), e.get("block"), _enemy_intent_text(e),
            ("｜" + ", ".join(str(x) for x in e["powers"])) if e.get("powers") else ""))
    if c.get("draw") or c.get("discard") or c.get("exhaust"):
        L.append("牌堆: 抽%s张 / 弃[%s] / 消耗%s张" % (
            len(c.get("draw") or []), _pile_text(c.get("discard")), len(c.get("exhaust") or [])))
    if run.get("relics"):
        L.append("遗物: " + ", ".join(str(x) for x in run["relics"]))
    pot = [str(x.get("line")) for x in (run.get("potions") or []) if isinstance(x, dict)]
    if pot:
        L.append("药水: " + " | ".join(pot))
    L.append("进度: 第%s层 金币%s 进阶%s 牌组[%s]" % (
        run.get("floor"), run.get("gold"), run.get("ascension"), _pile_text(run.get("deck"), 8)))
    if st.get("available_actions"):
        L.append("可行动作: " + ", ".join(str(x) for x in st["available_actions"]))
    return "\n".join(L)


def _compact_request(body):
    """--compact：把请求改写成更贴近 Laya 文档的形状。返回 (新body, 说明)。"""
    if not isinstance(body, dict):
        return body, "非 dict，未改"
    out = dict(body)
    notes = []
    st = body.get("state")
    msg = _state_to_text(st)
    if msg:
        out["state"] = {"message": msg, "screen": st.get("screen")}
        notes.append("state→message(%d字)" % len(msg))
    elif isinstance(st, dict):
        notes.append("state 未压(screen=%s 结构未核实)" % st.get("screen"))
    q = body.get("questions")
    if isinstance(q, dict):
        nq = {}
        for name, spec in q.items():
            if not isinstance(spec, dict):
                nq[name] = spec
                continue
            ns = dict(spec)
            ins = spec.get("instructions")
            if isinstance(ins, dict):
                keep = {}
                if ins.get("goal"):
                    keep["goal"] = str(ins["goal"])[:300]
                if ins.get("screen"):
                    keep["screen"] = ins["screen"]
                ns["instructions"] = keep
                notes.append("%s.instructions %d→%d字节" % (
                    name, len(json.dumps(ins, ensure_ascii=False)),
                    len(json.dumps(keep, ensure_ascii=False))))
            elif isinstance(ins, str) and len(ins) > 300:
                ns["instructions"] = ins[:300]
                notes.append("%s.instructions 截到300" % name)
            nq[name] = ns
        out["questions"] = nq
    return out, "；".join(notes) or "无改动"


# ---------------------------------------------------------------- criteria 语义补全（--enrich）
# 实测（2026-10-16 抓包）：当 available_actions 只有 end_turn / save_and_quit 时，mod 的 criteria 里
#   这两项的值就是 **id 本身**（"end_turn" / "save_and_quit"），一点说明都没有；
#   而 play_card:* 都带中文说明（"Play 防御 [1费]：获得5点格挡。"）。
#   Laya 拿到两个无意义字符串 → 0.5098 / 0.4902 五五开 → 选了 save_and_quit（保存并退出）。
#   这里给**没带说明的已知动作**补上中文描述。不认识的一律不动（不编）。
_ACTION_DESC = {
    "end_turn": "结束本回合，把行动权交给敌人（本回合不再出牌）",
    "save_and_quit": "保存本局进度并退出到主菜单（存档不丢，但会立刻中断这一局）",
}


def _enrich_criteria(body):
    q = body.get("questions") if isinstance(body, dict) else None
    if not isinstance(q, dict):
        return body, "无 questions"
    hit, unknown = [], []
    for _name, spec in q.items():
        if not isinstance(spec, dict):
            continue
        cr = spec.get("criteria")
        if not isinstance(cr, dict):
            continue
        for k, v in list(cr.items()):
            if not isinstance(v, str) or v.strip() != str(k):
                continue                       # 已经有说明（或非字符串）→ 不动
            d = _ACTION_DESC.get(str(k))
            if d:
                cr[k] = "%s：%s" % (k, d)
                hit.append(str(k))
            else:
                unknown.append(str(k))
    note = "补全 %s" % (hit or "无")
    if unknown:
        note += "；未知未动 %s" % unknown
    return body, note


# ---------------------------------------------------------------- 剔除破坏性选项（--noquit）
# 实测（2026-10-16/17，10 个样本）：Laya 反复把 save_and_quit 推到第一（最高 0.4048 且被采纳，
#   直接把这一局退出）。对直播来说"保存并退出"**永远不是想要的决策** ——
#   按本项目一贯原则「底线由代码否决，不写成提示词」，这里直接把该选项从 criteria 里摘掉，
#   让 Laya 的概率只能落在"出牌 / 结束回合"上。
#   安全性：只删选项、不改响应形状；Laya 选出的必然是**mod 自己给的其余选项**之一，天然合法。
_DROP = {"save_and_quit", "abandon_run", "return_to_main_menu"}


def _drop_options(body):
    q = body.get("questions") if isinstance(body, dict) else None
    if not isinstance(q, dict):
        return body, "无 questions"
    dropped = []
    for _n, spec in q.items():
        if not isinstance(spec, dict):
            continue
        cr = spec.get("criteria")
        if isinstance(cr, dict):
            # 安全护栏：如果摘完一个都不剩，就**一个都不摘**（否则 Laya 拿到空选项集）
            remain = [k for k in cr if str(k) not in _DROP]
            if not remain:
                continue
            for k in list(cr):
                if str(k) in _DROP:
                    cr.pop(k); dropped.append(str(k))
    return body, ("摘掉 %s" % dropped) if dropped else "无可摘选项"


class H(BaseHTTPRequestHandler):
    # 故意用 HTTP/1.0：响应以"连接关闭"结束，SSE 流式转发不必再算 Content-Length
    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)
        return b

    def do_GET(self):
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            # 冒充 Jev 的模型列表：让 mod 看到"有模型"，且名字就是它配置的 jev-latest
            mid = CFG["model"] or "jev-latest"
            _log({"dir": "in", "method": "GET", "path": self.path})
            self._json({"object": "list", "data": [
                {"id": mid, "object": "model", "owned_by": "jev-shim"}]})
            return
        self._json({"ok": True, "service": "jev-shim",
                    "upstream": CFG["upstream"] or None, "dry_run": CFG["dry_run"]}, 200)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
        try:
            body = json.loads(raw) if raw else {}
        except Exception:
            body = {"__unparsed__": _clip(raw)}

        # mod 的 Jev 路径怎么拼**没确认**（DLL 有 SystemOnePath 像拼的；Laya 文档让你填完整路径）。
        # 所以垫片**在任何路径上都应答**，并把真实路径记下来 —— 一次运行问出真相。
        _log({"dir": "in", "method": "POST", "path": self.path,
              "headers": {k: v for k, v in self.headers.items()
                          if k.lower() in ("content-type", "authorization", "accept")},
              "body": body, "raw_len": n})

        if CFG["enrich"] and CFG["upstream"] and not CFG["dry_run"]:
            body, _en = _enrich_criteria(body)
            _log({"dir": "enrich", "note": _en})

        if CFG["noquit"] and CFG["upstream"] and not CFG["dry_run"]:
            body, _nq = _drop_options(body)
            _log({"dir": "noquit", "note": _nq})

        if CFG["compact"] and CFG["upstream"] and not CFG["dry_run"]:
            _new, _note = _compact_request(body)
            _old_n = len(json.dumps(body, ensure_ascii=False).encode())
            _new_n = len(json.dumps(_new, ensure_ascii=False).encode())
            _log({"dir": "compact", "note": _note, "old_len": _old_n, "new_len": _new_n,
                  "ratio": round(_new_n / max(1, _old_n), 3), "body": _new})
            body = _new

        if CFG["dry_run"] or not CFG["upstream"]:
            # 纯观测：故意回错，让 mod 的错误路径把它的期望暴露出来（我们自己记全了请求）
            self._json({"error": {"code": "jev_shim_dry_run",
                                  "message": "jev-shim 处于观测模式：已记录你的请求，未转发。"
                                             "看同目录 jev_shim_log.jsonl"}}, 400)
            return

        self._forward(body)

    def _forward(self, body):
        # 只有请求体里**本来就有** model 字段时才改写（llama 当 LLM 用时 mod 会发 jev-latest）。
        # Laya 的请求体是它自己的 {state, questions}，没有 model —— 那就一个字都不动。
        if CFG["model"] and isinstance(body, dict) and "model" in body:
            body = dict(body)
            body["model"] = CFG["model"]
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")

        u, path = _upstream_url()
        host = u.hostname or "127.0.0.1"
        port = u.port or (443 if u.scheme == "https" else 80)
        conn = None
        started = False
        try:
            conn = (http.client.HTTPSConnection(host, port, timeout=UPSTREAM_TIMEOUT)
                    if u.scheme == "https" else
                    http.client.HTTPConnection(host, port, timeout=UPSTREAM_TIMEOUT))
            conn.request("POST", path, body=data, headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": self.headers.get("Accept") or "application/json",
                "Content-Length": str(len(data)),
            })
            resp = conn.getresponse()
            ctype = resp.getheader("Content-Type") or "application/json; charset=utf-8"
            self.send_response(resp.status)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            started = True
            chunks, sent = [], 0
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                sent += len(chunk)
                if len(chunks) < 64:                      # 日志只留前面一段
                    chunks.append(chunk)
                self.wfile.write(chunk)
                self.wfile.flush()
            got = b"".join(chunks).decode("utf-8", "replace")
            _log({"dir": "up", "status": resp.status, "bytes": sent,
                  "content_type": ctype, "url": "%s://%s:%s%s" % (u.scheme, host, port, path),
                  "body_head": _clip(got)})
        except Exception as e:
            _log({"dir": "up", "error": "%s: %s" % (type(e).__name__, e)})
            if not started:          # 已经回过响应就别再插一个 JSON 进流里
                self._json({"error": {"code": "jev_shim_upstream_failed",
                                      "message": "%s: %s" % (type(e).__name__, e),
                                      "upstream": CFG["upstream"], "path": path}}, 502)
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass

    def log_message(self, *a):
        pass


def _replay(logfile, index, do_compact, do_enrich):
    """回放：把日志里某一条**真实**请求重发一次，用来做确定性 A/B（同一输入，只改喂料形态）。

    为什么需要它：Laya 对相同输入是**确定性**的（实测 0.5098/0.4902 那条重复出现两次），
    所以不必靠"打几局碰运气"，直接拿同一条失败用例回放即可对比。
    """
    try:
        rows = [json.loads(l) for l in open(logfile, encoding="utf-8")]
    except Exception as e:
        print("[replay] 读日志失败: %s: %s" % (type(e).__name__, e))
        return 1
    posts = [r for r in rows if r.get("dir") == "in" and r.get("method") == "POST"]
    if not posts:
        print("[replay] 该日志里没有 POST 请求（只有 /v1/models 那种？）")
        return 1
    idx = index if index >= 0 else len(posts) + index
    if not (0 <= idx < len(posts)):
        print("[replay] index 越界：共 %d 条 POST，可用 0..%d 或 -1..-%d"
              % (len(posts), len(posts) - 1, len(posts)))
        return 1
    base = posts[idx]["body"]
    body = json.loads(json.dumps(base))          # 深拷贝：别改到日志里的对象
    print("[replay] %s  第 %d/%d 条 POST   raw_len=%s"
          % (logfile, idx + 1, len(posts), posts[idx].get("raw_len")))
    if do_compact:
        body, n = _compact_request(body)
        print("        compact: %s" % n)
    if do_enrich:
        body, n = _enrich_criteria(body)
        print("        enrich : %s" % n)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    print("        发出体: %d 字节" % len(data))

    u, path = _upstream_url()
    host = u.hostname or "127.0.0.1"
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        conn = (http.client.HTTPSConnection(host, port, timeout=UPSTREAM_TIMEOUT)
                if u.scheme == "https" else
                http.client.HTTPConnection(host, port, timeout=UPSTREAM_TIMEOUT))
        conn.request("POST", path, body=data,
                     headers={"Content-Type": "application/json; charset=utf-8",
                              "Content-Length": str(len(data))})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        conn.close()
    except Exception as e:
        print("[replay] 请求失败: %s: %s" % (type(e).__name__, e))
        return 1

    print("        上游: HTTP %s  %d 字节" % (resp.status, len(raw.encode())))
    try:
        j = json.loads(raw)
    except Exception:
        print("        （响应不是 JSON）%s" % raw[:300])
        return 1
    a = ((j.get("answers") or {}).get("action") or {})
    pr = a.get("probabilities") or {}
    s = sorted(pr.items(), key=lambda kv: -kv[1])
    t1 = s[0][1] if s else 0
    t2 = s[1][1] if len(s) > 1 else 0
    print()
    print("        ┌─ Laya 的回答 ─────────────────────────────")
    print("        │ 选择        : %s" % a.get("choice"))
    print("        │ confidence  : %.4f      （阈值 0.35 → %s）"
          % (a.get("confidence") or 0,
             "**会被采纳**" if (a.get("confidence") or 0) >= 0.35 else "回退 LLM"))
    print("        │ Top1 / Top2 : %.3f / %.3f   峰度 %+.3f" % (t1, t2, t1 - t2))
    print("        │ 输入 token  : %s" % (j.get("usage") or {}).get("input_tokens"))
    print("        └───────────────────────────────────────────")
    _log({"dir": "replay", "file": logfile, "index": idx, "compact": do_compact,
          "enrich": do_enrich, "sent_len": len(data),
          "choice": a.get("choice"), "confidence": a.get("confidence"),
          "top1": t1, "top2": t2, "usage": j.get("usage")})
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="假 Jev 垫片 / 双向观测器 / 回放器（不动 mod 的 DLL）")
    ap.add_argument("--port", type=int, default=8770, help="本垫片监听端口（填进 mod 的 Jev Base URL）")
    ap.add_argument("--upstream", default="",
                    help="上游**完整 URL**，如 http://127.0.0.1:8095/v1/systemone（Laya）"
                         "或 http://127.0.0.1:11434/v1/chat/completions")
    ap.add_argument("--model", default="",
                    help="仅在请求体本来就带 model 字段时才改写它（Laya 的体没有 model，不受影响）")
    ap.add_argument("--up-path", default="",
                    help="留空=原样用 upstream 的路径；填了=拼在 upstream 的 base 后面（自动避免 /v1 重复）")
    ap.add_argument("--dry-run", action="store_true", help="只记录不转发（纯观测）")
    ap.add_argument("--compact", action="store_true",
                    help="转发前重写请求：state 压成 {message:文字}、丢掉 playbook、保留 criteria")
    ap.add_argument("--noquit", action="store_true",
                    help="从 criteria 里摘掉 save_and_quit（破坏性动作由代码否决，不交给模型）")
    ap.add_argument("--enrich", action="store_true",
                    help="给没带说明的 criteria（如 end_turn/save_and_quit 只有 id）补中文描述")
    ap.add_argument("--replay", default="",
                    help="回放模式：从该日志文件取一条真实请求重发一次，不做服务器")
    ap.add_argument("--replay-index", type=int, default=-1,
                    help="回放第几条 POST（0 起；负数=从后数，默认 -1 最后一条）")
    a = ap.parse_args()

    CFG.update(port=a.port, upstream=a.upstream.rstrip("/"), model=a.model,
               dry_run=a.dry_run, up_path=a.up_path, compact=a.compact, enrich=a.enrich,
               noquit=a.noquit)
    if a.replay:
        # 回放模式**不清空日志**：A/B 要跑好几次，得让结果累积在一起
        raise SystemExit(_replay(a.replay, a.replay_index, a.compact, a.enrich))
    open(LOG_PATH, "w").close()
    if a.dry_run or not a.upstream:
        _target = "【观测模式】不转发（只记录）"
    else:
        _u, _p = _upstream_url()
        _target = "转发 → %s://%s:%s%s" % (_u.scheme, _u.hostname or "127.0.0.1",
                                          _u.port or (443 if _u.scheme == "https" else 80), _p)
    print(f"[jev-shim] 监听 http://127.0.0.1:{a.port}  {_target}"
          f"{'  模型改写=' + a.model if a.model else ''}")
    print(f"[jev-shim] 压缩重写: {'**开**' if a.compact else '关（原样转发）'}"
          f"   criteria 语义补全: {'**开**' if a.enrich else '关'}"
          f"   摘掉 save_and_quit: {'**开**' if a.noquit else '关'}")
    print(f"[jev-shim] 日志 → {LOG_PATH}")
    print(f"[jev-shim] mod 侧：F8 →「Jev 执行层」Base URL 填 http://127.0.0.1:{a.port}"
          f"；API Key 填任意非空值（mod 会查『未配置 Key』）")
    ThreadingHTTPServer(("127.0.0.1", a.port), H).serve_forever()
