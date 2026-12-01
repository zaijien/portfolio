# -*- coding: utf-8 -*-
"""
感知层（2026-10-12 第 2 步）· 进程内常驻生产者 → 事实卡 → **冻结快照**。纯代码，0 LLM。

为什么要它（对应三个已知病灶）：
  1. **主链路被 I/O 绑死**：`get_normal_chat()` 是同步 HTTP（timeout 8s，实测会 Connection refused），
     却被热路径多处调用。感知层把它挪到常驻线程，热路径只读内存快照。
  2. **同一轮内两次读到不同的事实**（TOCTOU）：判断层选素材、生成层组装 prompt 之间事实会漂移。
     本层提供 `begin_turn()` + `snapshot()`：一轮之内**只冻结一次**，两处拿到的是**同一个对象**。
  3. **共享线程池会饿死新鲜弹幕线**：慢源（8082 HTTP）会占住池子里的 worker。
     所以是**每源一个专属线程**，不是共享池 —— 一个源卡住不影响另一个源的刷新节拍。

设计上刻意做的取舍（写清楚，免得后人改坏）：
  · **一个 RLock 保护所有源**：快照必须"多源一致"，per-source 锁会允许读到跨源撕裂的组合。
    源数量个位数、每次读取都是取引用，锁竞争可忽略。
  · **local 源 vs threaded 源**：零成本且必须新鲜的东西（时钟、内存 deque）在 `snapshot()` 里
    **同步算**，不起线程、永远不会 stale；只有 I/O 源才进线程。
  · **失败不清零**：源抛异常时**保留上一次成功值**并标 stale，绝不把空值写进槽位
    （否则一次网络抖动就会把"直播间有多少条弹幕"变成 0，触发错误的主动开口决策）。
  · **未启动 = 同步兜底**：`start()` 没被调用时，`snapshot()` 直接同步调一次生产者函数，
    行为等价于接入前的旧实现。这让本层**可选、可灰度、可回滚**，也让所有既有测试不受影响。
  · **只存参数，不存可复述的成句**（项目铁律：给事实不给措辞）：
    弹幕源在生产者里就**只留 条数/时间/说话人**，把 `content` 原文丢掉；
    所以"原始弹幕文本不出现在快照里"是**可断言的**，不是靠自觉。

对外 API：
  register(name, fn, interval, *, budget=None, local=False, default=None, sync_fallback=True)
  start() / stop() / running()
  begin_turn(turn_id=None) / snapshot(fresh=False) / facts(fresh=False)
  stats()
"""
import copy
import threading
import time

# ────────────────────────── 内部状态 ──────────────────────────
_lock = threading.RLock()          # 保护 _sources / _threads / _stats / _turn_snap
_sources = {}                      # name -> 状态 dict
_threads = {}                      # name -> threading.Thread
_stop_events = {}                  # name -> threading.Event
_running = False
_turn_snap = None                  # 本轮冻结的快照（同一轮复用）
_turn_id = None
_stats = {"snapshots": 0, "turn_frozen": 0, "snapshot_cache_hits": 0,
          "producer_ok": 0, "producer_err": 0, "sync_fallbacks": 0, "starts": 0, "stops": 0}

_TIME_KEY = "__now__"


def _now():
    return time.time()


def _mk_source(fn, interval, budget, local, default, sync_fallback):
    return {"fn": fn, "interval": float(interval), "budget": float(budget),
            "local": bool(local), "default": default, "sync_fallback": bool(sync_fallback),
            "value": None, "last_ok": None, "last_try": None, "err": None,
            "ok_count": 0, "err_count": 0, "consec_fail": 0}


def register(name, fn, interval=5.0, *, budget=None, local=False, default=None,
             sync_fallback=True):
    """注册一个感知源。interval=生产者刷新节拍(秒)；budget=超过多久算 stale(秒)。

    local=True 的源不起线程，在 snapshot() 里同步调用（用于零成本、要求永远新鲜的源）。
    """
    with _lock:
        _sources[name] = _mk_source(fn, interval,
                                    budget if budget is not None else float(interval) * 3 + 5.0,
                                    local, default, sync_fallback)
    return name


def _produce(name, st, *, count_fallback=False):
    """跑一次生产者。成功 → 写入 value 并清 stale；失败 → **保留旧值**，只记错误。"""
    try:
        v = st["fn"]()
        with _lock:
            st["value"] = v
            st["last_ok"] = _now()
            st["last_try"] = st["last_ok"]
            st["err"] = None
            st["ok_count"] += 1
            st["consec_fail"] = 0
            _stats["producer_ok"] += 1
        return True
    except Exception as e:
        with _lock:
            st["err"] = f"{type(e).__name__}: {e}"
            st["last_try"] = _now()
            st["err_count"] += 1
            st["consec_fail"] += 1
            _stats["producer_err"] += 1
        return False


def _loop(name, stop_ev):
    """每源专属线程：到点就刷一次。异常全部吞掉（绝不让感知层把主进程带崩）。"""
    while not stop_ev.is_set():
        with _lock:
            st = _sources.get(name)
        if st is None:
            return
        _produce(name, st)
        stop_ev.wait(st["interval"])


def start():
    """启动常驻生产者。幂等：重复调用不会起第二组线程。"""
    global _running
    with _lock:
        if _running:
            return False
        _stats["starts"] += 1
        for name, st in _sources.items():
            if st["local"]:
                continue
            ev = threading.Event()
            t = threading.Thread(target=_loop, args=(name, ev), name=f"perception-{name}",
                                 daemon=True)
            _stop_events[name] = ev
            _threads[name] = t
            t.start()
        _running = True
    # 起完线程立刻同步刷一次，避免第一轮拿到空值（线程首刷有调度延迟）
    for name in list(_sources.keys()):
        with _lock:
            st = _sources.get(name)
        if st is not None and not st["local"]:
            _produce(name, st)
    return True


def stop(timeout=2.0):
    """停止所有生产者线程。幂等；反复 start/stop 不泄漏线程。"""
    global _running, _turn_snap, _turn_id
    with _lock:
        if not _running:
            return False
        _stats["stops"] += 1
        evs, ths = dict(_stop_events), dict(_threads)
        _running = False
        _stop_events.clear()
        _threads.clear()
        _turn_snap = None
        _turn_id = None
    for ev in evs.values():
        ev.set()
    for t in ths.values():
        t.join(timeout=timeout)
    return True


def running():
    with _lock:
        return _running


def reset():
    """测试用：停掉并清空所有源。"""
    stop()
    with _lock:
        _sources.clear()
        _stats.update({"snapshots": 0, "turn_frozen": 0, "snapshot_cache_hits": 0,
                       "producer_ok": 0, "producer_err": 0, "sync_fallbacks": 0,
                       "starts": 0, "stops": 0})
        global _turn_snap, _turn_id
        _turn_snap = None
        _turn_id = None


def _read_local(name, st):
    """local 源：每次 snapshot 都现算（永远新鲜，不参与 stale 判定）。
    **不在持锁状态下调用**（用户函数可能很慢；持锁会阻塞所有 snapshot）。"""
    try:
        v = st["fn"]()
        with _lock:
            st["value"] = v
            st["last_ok"] = _now()
            st["err"] = None
            st["ok_count"] += 1
        return True
    except Exception as e:
        with _lock:
            st["err"] = f"{type(e).__name__}: {e}"
            st["err_count"] += 1
        return False


def _collect_refresh_targets():
    """第 1 阶段（**不持锁**）：挑出本轮需要刷新的源，返回 [(name, st, kind)]。
    kind: "local"=现算 / "fallback"=未启动时的同步兜底。"""
    now = _now()
    with _lock:
        running_ = _running
        picks = []
        for name, st in _sources.items():
            if st["local"]:
                picks.append((name, st, "local"))
            elif not running_ and st["sync_fallback"]:
                picks.append((name, st, "fallback"))
        return picks, running_, now


def _freeze():
    """把所有源收进一个**不可再变、且多源一致**的快照。

    分两阶段，顺序很重要：
      阶段1（不持锁）先跑生产者 —— 避免用户代码（可能是 8s 的 HTTP）占着锁，
             也避免生产者函数自己回调 snapshot() 时死锁；
      阶段2（持锁）一次性读所有槽位 + 深拷贝 —— 保证快照里各源是**同一个瞬间**的组合
             （per-source 锁会允许跨源撕裂，所以这里刻意只用一把锁）。
    """
    picks, running_, _ = _collect_refresh_targets()
    for name, st, kind in picks:
        if kind == "local":
            _read_local(name, st)
        else:
            with _lock:
                _stats["sync_fallbacks"] += 1
            _produce(name, st, count_fallback=True)

    now = _now()
    facts, src_meta, degraded, stale = {}, {}, [], []
    with _lock:
        for name, st in _sources.items():
            local = st["local"]
            val = st["value"]
            age = None if st["last_ok"] is None else max(0.0, now - st["last_ok"])
            is_stale = (not local) and (age is None or age > st["budget"])
            is_degraded = st["last_ok"] is None and val is None
            if is_degraded:
                val = st["default"]
                degraded.append(name)
            if is_stale:
                stale.append(name)
            src_meta[name] = {"ok": st["err"] is None and st["last_ok"] is not None,
                              "age_sec": None if age is None else round(age, 3),
                              "stale": bool(is_stale), "degraded": bool(is_degraded),
                              "local": bool(local), "err": st["err"],
                              "ok_count": st["ok_count"], "err_count": st["err_count"],
                              "consec_fail": st["consec_fail"], "interval": st["interval"],
                              "budget": st["budget"]}
            facts[name] = copy.deepcopy(val)
        facts[_TIME_KEY] = now
        _stats["snapshots"] += 1
        snap_id = _stats["snapshots"]
    return {"snap_id": snap_id, "ts": now, "frozen_at": now, "facts": facts,
            "sources": src_meta, "degraded": degraded, "stale": stale,
            "running": running_, "turn_id": None}


def begin_turn(turn_id=None):
    """开始新的一轮：丢弃上一轮的冻结快照，本轮之后所有 snapshot() 复用新的一份。"""
    global _turn_snap, _turn_id
    with _lock:
        _turn_id = turn_id
        _stats["turn_frozen"] += 1
    snap = _freeze()
    with _lock:
        snap["turn_id"] = _turn_id
        _turn_snap = snap
    return snap


def snapshot(fresh=False):
    """返回本轮冻结的快照。

    · 一轮之内反复调用 → 返回**同一个对象**（判断层与生成层因此不可能看到不同事实）
    · 想强制取新的 → fresh=True（或先 begin_turn()）
    · 从未 begin_turn() 过 → 第一次调用顺手冻结一份（兼容只调用一次的场景）
    """
    global _turn_snap
    with _lock:
        if _turn_snap is not None and not fresh:
            _stats["snapshot_cache_hits"] += 1
            return _turn_snap
    if fresh:
        return _freeze()
    return begin_turn()


def facts(fresh=False):
    """只要合并后的扁平事实 dict（给注入层/决策层用）。"""
    return snapshot(fresh=fresh)["facts"]


def peek():
    """**零副作用**读取：只拿各源最后一次成功的值 + 已有冻结快照，绝不触发任何刷新。

    为什么需要它（第4步踩到的坑）：后台轮询线程用 `snapshot()` 取事实时，会因为
    "未启动→同步兜底"的语义**顺手把一个 8 秒的 HTTP 做掉**，于是后台线程卡住、停止也变慢。
    后台轮询的正确语义是"拿到旧数据也比在这里做 I/O 好"，所以给它一个只读入口。
    """
    with _lock:
        if _turn_snap is not None:
            return dict(_turn_snap["facts"])
        out = {}
        for name, st in _sources.items():
            out[name] = copy.deepcopy(st["value"])
        out[_TIME_KEY] = _now()
        return out


def stats():
    """可观测：每源的年龄/stale/错误/连续失败 + 全局计数。"""
    now = _now()
    with _lock:
        rows = {}
        for name, st in _sources.items():
            age = None if st["last_ok"] is None else max(0.0, now - st["last_ok"])
            rows[name] = {"local": st["local"], "interval": st["interval"],
                          "budget": st["budget"], "age_sec": None if age is None else round(age, 3),
                          "stale": (not st["local"]) and (age is None or age > st["budget"]),
                          "err": st["err"], "ok_count": st["ok_count"],
                          "err_count": st["err_count"], "consec_fail": st["consec_fail"],
                          "has_value": st["value"] is not None}
        return {"running": _running, "sources": rows, "counters": dict(_stats),
                "turn_id": _turn_id, "has_turn_snap": _turn_snap is not None}


# ══════════════════════════════════════════════════════════════════════
# 事实卡辅助（铁律：给事实不给措辞）
# ══════════════════════════════════════════════════════════════════════
def topic_terms(items, top_n=5, min_n=2, max_n=4):
    """从弹幕原文里抽出**高频词条**（纯代码，无 LLM），供"最近在聊什么"用。

    为什么要它：第4步的在线探针发现导演-B 的 prompt 里 `{最近出现过的主题}` 一直是
    「（暂无）」→ 它看不到直播间在聊什么，只能凭空想，于是 6 次里 3 次都给出"零食"这类
    与直播内容无关的泛话题。**没有输入的建议等于噪声。**

    为什么放在感知层而不是让调用方传原文：本层对外只给**参数与聚合量**，
    原始 `content` 一律在生产者里丢掉（铁律）。词条是**聚合结果**（2~4 字短语 + 出现次数），
    不是可直接复述的成句，所以可以安全地进快照。
    """
    import re as _re
    stop = set("的了是在有和与我你他她它们这那就不都很也还要会能可以吗呢吧啊哦嗯"
               "什么怎么为什么一个没有不是就是然后但是所以如果因为")
    cnt = {}
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        txt = str(it.get("content") or "")
        txt = _re.sub(r"[^\u4e00-\u9fff]+", " ", txt)
        for seg in txt.split():
            L = len(seg)
            for n in range(min_n, max_n + 1):
                for i in range(0, max(0, L - n + 1)):
                    g = seg[i:i + n]
                    if any(ch in stop for ch in g):
                        continue
                    if len(set(g)) == 1:        # 过滤「哈哈」「呵呵」这类纯重复笑声
                        continue
                    cnt[g] = cnt.get(g, 0) + 1
    # 长词优先：一个 3-gram 命中时，把它包含的 2-gram 计数让掉，避免"加/加班"同时上榜
    ranked = sorted(cnt.items(), key=lambda x: (-x[1], -len(x[0]), x[0]))
    out = []
    for term, c in ranked:
        if c < 2:
            continue
        if any(term in t for t in out):
            continue
        out.append(term)
        if len(out) >= top_n:
            break
    if not out:                                   # 弹幕太少（每条只出现一次）→ 取最长的一条
        for term, c in ranked[:top_n]:
            if not any(term in t for t in out):
                out.append(term)
    return out[:top_n]


def danmu_params(items, now=None):
    """把原始弹幕列表**降维成参数**：只留 条数 / 最后一条时间 / 说话人分布。

    刻意**丢掉 content 原文**——原文是"可直接复述的成句"，
    一旦进了快照就可能被生成层照抄（R1 已实测：事实块带原话 → 复读 12/12）。
    丢掉之后，"原始弹幕文本不出现在快照里"成为可断言的性质。
    """
    now = float(now or _now())
    items = [it for it in (items or []) if isinstance(it, dict)]
    n = len(items)
    last_ts = None
    for it in reversed(items):
        try:
            if it.get("ts"):
                last_ts = float(it["ts"])
                break
        except Exception:
            continue
    gap_min = None
    if last_ts is not None:
        gap_min = int(max(0.0, now - last_ts) // 60)
    owners = {}
    for it in items:
        u = it.get("username") or it.get("uid")
        if u:
            owners[str(u)] = owners.get(str(u), 0) + 1
    return {"n": n, "last_ts": last_ts, "gap_min": gap_min, "owners": owners}
