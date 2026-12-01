# -*- coding: utf-8 -*-
"""世界/梗库维护操作 · 兜底审计日志（2026-10-10）

为什么需要：小世界设定与梗库是**长期维护的数据**（人工导入、按 key 覆盖、生命周期衰减），
出问题时必须能追溯"谁在什么时候把哪条改成了什么"。因此在 **server 侧写入点**统一记录。

设计要点：
  · **落盘位置**：`platform/logs/world_meme.log` —— 与既有平台日志同目录（manager.LOG_DIR），
    便于运维在一处查看；server 若不在同一目录树则回退到自身目录下的 `logs/`。
  · **单行 JSON**：便于 grep / jq / 追加入库，不写多行块。
  · **不看就不算**：全部写操作**先算 diff 再写**，"值没变"的操作不产生噪声日志。
  · **绝不影响主流程**：任何异常一律吞掉（审计失败绝不能导致接口 500）。
  · **可配置**：
      KAI_AUDIT_ENABLED      总开关（默认 True）
      KAI_AUDIT_HIT_ENABLED  高频命中日志（meme_hit；默认 True，量大可单独关）
      KAI_AUDIT_MAX_MB       单文件上限(MB，默认 8)，超过则轮转保留 1 份 .1
  · 纪律：`gloss` 属"只供代码判断"的内容，审计里**只记字符数不记正文**，
    避免把主观释义扩散到日志（与生成层隔离红线一致）。
"""
import json
import os
import time

KAI_AUDIT_ENABLED = True
KAI_AUDIT_HIT_ENABLED = True
KAI_AUDIT_MAX_MB = 8
KAI_AUDIT_VAL_MAX = 120          # 单字段值摘要上限（防超长设定撑爆日志）

_LOG_PATH_CACHE = {}


def audit_log_path():
    """解析日志路径：优先 `platform/logs/`（与平台日志同处），否则 `<server目录>/logs/`。"""
    try:
        base = os.path.dirname(os.path.abspath(__file__))
        cand = os.path.join(base, "platform", "logs")
        if not os.path.isdir(os.path.join(base, "platform")):
            cand = os.path.join(base, "logs")
        return os.path.join(cand, "world_meme.log")
    except Exception:
        return "world_meme.log"


def _rotate_if_needed(path):
    """超过上限则轮转（保留 1 份 .1）。任何异常静默。"""
    try:
        if os.path.exists(path) and os.path.getsize(path) > KAI_AUDIT_MAX_MB * 1024 * 1024:
            bak = path + ".1"
            if os.path.exists(bak):
                os.remove(bak)
            os.rename(path, bak)
    except Exception:
        pass


def _brief(v):
    """值摘要：None/空标注清楚；超长截断；非字符串走 repr 后截断。"""
    try:
        if v is None:
            return None
        s = v if isinstance(v, str) else repr(v)
        s = s.replace("\n", "\\n")
        return s if len(s) <= KAI_AUDIT_VAL_MAX else (s[:KAI_AUDIT_VAL_MAX] + "…(%d字)" % len(s))
    except Exception:
        return "<unrepr>"


def audit(op, obj="", before=None, after=None, source="api", extra=None):
    """记录一条审计。返回 True/False（是否真的写了），**绝不抛异常**。

    :param op:     操作类型，如 world_setting_set / world_state_set / meme_upsert /
                   meme_hit / meme_decay
    :param obj:    操作对象（key / activity / 梗文本）
    :param before: 变更前关键字段（dict 或标量）；None 表示"原本不存在"
    :param after:  变更后关键字段
    :param source: 来源：api（接口调用）/ auto（系统自动，如 EP2 衰减）/ manual（人工导入）
    :param extra:  其余要留痕的字段（dict）
    """
    try:
        if not KAI_AUDIT_ENABLED:
            return False
        if op == "meme_hit" and not KAI_AUDIT_HIT_ENABLED:
            return False

        def _norm(d):
            if d is None:
                return None
            if isinstance(d, dict):
                return {k: _brief(v) for k, v in d.items()}
            return {"value": _brief(d)}

        rec = {
            "ts": round(time.time(), 3),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "op": str(op),
            "obj": _brief(obj) or "",
            "source": str(source or "api"),
            "before": _norm(before),
            "after": _norm(after),
        }
        if extra:
            rec["extra"] = _norm(extra)
        # 值没变 → 不记（避免噪声；但"原本不存在"要记，即 before is None）
        if before is not None and after is not None and rec["before"] == rec["after"]:
            return False

        path = audit_log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _rotate_if_needed(path)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False
