# -*- coding: utf-8 -*-
"""一体化平台 · 进程管理器：管理 kai / server / danmu 三个直播进程"""
import os
import sys
import re
import subprocess
import socket
import time
import signal

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLATFORM_DIR = os.path.join(BASE_DIR, "platform")
LOG_DIR = os.path.join(PLATFORM_DIR, "logs")
PYTHON = os.environ.get("KAI_PYTHON", sys.executable)

# 进程定义：脚本名 / 端口探测（None=不探测）
PROCESSES = {
    "server":  {"script": "server.py",                          "port": 8082, "desc": "记忆服务(8082, SQLite+API)"},
    "vector":  {"script": "vector_server.py",                   "port": 8083, "desc": "向量记忆服务(8083, Qdrant+bge)"},
    "kai":     {"script": "kai.py",                             "port": None, "desc": "主程序(EP1/EP2/主动模式/TTS)"},
    "danmu":   {"script": "danmu.py",                           "port": None, "desc": "弹幕流(blivedm)"},
    "live2d":  {"script": "live2d/avatar/data_bridge.py",       "port": 8095, "desc": "虚拟形象数据桥(8095, Live2D)"},
    "look":    {"script": "look.py",                            "port": None, "desc": "视觉模式(单独启动，不随全部启动)"},
}
# kai 额外探测 8080/8081 说明运行中
KAI_PORTS = (8080, 8081)

_handles = {}   # name -> Popen
_log_handles = {}


def _log_path(name):
    return os.path.join(LOG_DIR, f"{name}.log")


def _port_open(port, timeout=0.5):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def is_running(name):
    """进程是否存活：Popen 句柄优先，兜底端口探测"""
    p = _handles.get(name)
    if p is not None:
        if p.poll() is None:
            return True
        _handles.pop(name, None)
    cfg = PROCESSES[name]
    if cfg.get("port"):
        return _port_open(cfg["port"])
    if name == "kai":
        return any(_port_open(p) for p in KAI_PORTS)
    return False


def start(name):
    """启动一个进程，输出重定向到日志文件"""
    if is_running(name):
        return {"ok": True, "msg": f"{name} 已在运行"}
    cfg = PROCESSES[name]
    logf = open(_log_path(name), "a", encoding="utf-8", buffering=1)
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"          # 子进程print实时落盘，避免块缓冲卡日志
    env["PYTHONIOENCODING"] = "utf-8"      # 日志文件固定utf-8，杜绝GBK编码崩溃
    if name == "vector":
        env["HF_ENDPOINT"] = "https://hf-mirror.com"  # 国内镜像下载模型
        env["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    proc = subprocess.Popen(
        [PYTHON, cfg["script"]],
        cwd=BASE_DIR,
        stdout=logf,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        env=env,
    )
    _handles[name] = proc
    _log_handles[name] = logf
    # 等待端口/进程就绪（最多 8 秒）
    for _ in range(40):
        if proc.poll() is not None:
            break
        if name == "server" and _port_open(8082):
            break
        if name == "kai" and any(_port_open(p) for p in KAI_PORTS):
            break
        time.sleep(0.2)
    if proc.poll() is not None:
        return {"ok": False, "msg": f"{name} 启动后立即退出(exit={proc.returncode})，详见日志"}
    return {"ok": True, "msg": f"{name} 已启动"}


def stop(name):
    """停止一个进程：taskkill 树杀（Windows），兜底 terminate"""
    p = _handles.get(name)
    if p is not None and p.poll() is None:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                capture_output=True, timeout=8,
            )
        except Exception:
            try:
                p.terminate()
            except Exception:
                pass
        _handles.pop(name, None)
    else:
        # 无句柄但有端口占用：按端口找 PID 杀掉
        cfg = PROCESSES[name]
        ports = [cfg["port"]] if cfg.get("port") else list(KAI_PORTS) if name == "kai" else []
        for port in ports:
            if port and _port_open(port):
                try:
                    # 注意：不能用 text=True（Hidden进程下GBK输出会被utf-8解码抛异常）
                    raw = subprocess.run(["netstat", "-ano"], capture_output=True, timeout=8).stdout
                    text = raw.decode("gbk", errors="replace")
                    for line in text.splitlines():
                        if f":{port}" in line and ("LISTENING" in line or "监听" in line):
                            m = re.search(r"(\d+)\s*$", line)
                            if m:
                                subprocess.run(["taskkill", "/PID", m.group(1), "/T", "/F"],
                                               capture_output=True, timeout=8)
                except Exception:
                    pass
    # 关闭日志句柄
    lh = _log_handles.pop(name, None)
    if lh:
        try:
            lh.close()
        except Exception:
            pass
    time.sleep(0.5)
    return {"ok": True, "msg": f"{name} 已停止"}


def restart(name):
    stop(name)
    time.sleep(0.5)
    if name == "kai":
        _maybe_unload_ollama()
    return start(name)


def _maybe_unload_ollama():
    """重启 kai 后若 USE_LOCAL_BG=False，立刻卸载 Ollama 模型释放显存（打游戏场景）。
    若 USE_LOCAL_BG=True，不干预，交给 Ollama 默认 keep_alive 管理。"""
    try:
        kai_path = os.path.join(BASE_DIR, "kai.py")
        text = open(kai_path, encoding="utf-8").read()
        m = re.search(r'^USE_LOCAL_BG\s*=\s*(True|False)', text, re.MULTILINE)
        if m and m.group(1) == "True":
            return  # 开着本地模型，不主动卸
        mm = re.search(r'^LOCAL_MODEL_NAME\s*=\s*"([^"]+)"', text, re.MULTILINE)
        model = mm.group(1) if mm else "qwen3:8b"
        subprocess.run(["ollama", "stop", model], capture_output=True, timeout=8)
        print(f"[platform] 本地模型已关，主动卸载 Ollama 模型: {model}", flush=True)
    except Exception as e:
        print(f"[platform] 主动卸载 Ollama 失败(忽略): {e}", flush=True)


def start_all():
    """按依赖顺序启动：server → kai → danmu → live2d（look 不随全部启动）"""
    results = []
    for name in ("server", "vector", "kai", "danmu", "live2d"):
        results.append({name: start(name)})
    return results


def stop_all():
    results = []
    for name in ("kai", "danmu", "live2d", "vector", "server"):   # 先停依赖方，再停记忆服务
        results.append({name: stop(name)})
    return results


def status_all():
    out = {}
    for name, cfg in PROCESSES.items():
        running = is_running(name)
        out[name] = {
            "running": running,
            "desc": cfg["desc"],
            "script": cfg["script"],
            "port": cfg.get("port"),
        }
    return out


def tail_log(name, offset=0, max_bytes=20000):
    """返回日志增量：offset=已读字节数；返回 (text, new_offset, end)"""
    path = _log_path(name)
    if not os.path.exists(path):
        return "", 0, True
    size = os.path.getsize(path)
    if offset > size:
        offset = 0
    start_off = max(0, size - max_bytes)
    with open(path, "rb") as f:
        if offset < start_off:
            offset = start_off
        f.seek(offset)
        data = f.read()
    text = data.decode("utf-8", errors="replace")
    # 把 \r 回车符替换成 \n，避免 tqdm 进度条导致日志面板卡住
    text = text.replace("\r", "\n")
    return text, offset + len(data), offset + len(data) >= size


def clear_log(name):
    path = _log_path(name)
    if os.path.exists(path):
        open(path, "w", encoding="utf-8").close()
    return {"ok": True, "msg": f"{name} 日志已清空"}
