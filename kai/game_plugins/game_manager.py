#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
game_manager.py — 游戏插件命令行热启停工具（与面板 /api/mc/* 等价）
用法:
  python game_manager.py list                # 列出插件 + 状态
  python game_manager.py start mc [--force]  # 启动 mc 控制接口（--force 覆盖 enabled=false）
  python game_manager.py stop mc             # 停止 mc 控制接口
  python game_manager.py config mc           # 查看插件配置（自动打码 secret）
"""
import argparse, json, os, shutil, socket, subprocess, sys, time

AICHAT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # E:\aichat
PLUGINS = os.path.join(AICHAT, "game_plugins")
SYS_NODE = r"C:\Program Files\nodejs\node.exe"
_SANDBOX_NODE = os.environ.get("KAI_NODE_BINARY", SYS_NODE)


def _find_node():
    """面板 app.py 同款兜底：环境变量 > 系统 node > PATH > 沙箱 node"""
    env = os.environ.get("MC_NODE")
    if env and os.path.exists(env):
        return env
    if os.path.exists(SYS_NODE):
        return SYS_NODE
    w = shutil.which("node")
    if w:
        return w
    return _SANDBOX_NODE


def _port_listening(port):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=1):
            return True
    except OSError:
        return False


def _load_manifest(pdir):
    try:
        with open(os.path.join(pdir, "manifest.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _load_cfg(pdir):
    try:
        with open(os.path.join(pdir, "mc_config.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def list_plugins():
    rows = []
    for name in sorted(os.listdir(PLUGINS)):
        pdir = os.path.join(PLUGINS, name)
        if not os.path.isdir(pdir):
            continue
        m = _load_manifest(pdir)
        if not m:
            continue
        port = m.get("control_port")
        online = _port_listening(port) if port else False
        cfg = _load_cfg(pdir)
        enabled = bool(cfg.get("enabled", m.get("default_enabled", False)))
        pid = ""
        pidfile = os.path.join(pdir, name + ".pid")
        if os.path.exists(pidfile):
            try:
                pid = open(pidfile).read().strip()
            except Exception:
                pass
        rows.append((name, m.get("name", name), port, "在线" if online else "离线",
                     "开" if enabled else "关", pid))
    if not rows:
        print("（没有发现插件）")
        return 0
    print(f"{'ID':<10}{'名称':<22}{'端口':<7}{'控制接口':<8}{'enabled':<8}{'PID'}")
    print("-" * 72)
    for r in rows:
        print(f"{r[0]:<10}{r[1]:<22}{str(r[2] or '-'):<7}{r[3]:<8}{r[4]:<8}{r[5]}")
    return 0


def start_plugin(pid_id, force=False):
    pdir = os.path.join(PLUGINS, pid_id)
    m = _load_manifest(pdir)
    if not m:
        print(f"[!!] 找不到插件 {pid_id}（{pdir}/manifest.json 不存在）")
        return 1
    entry = m.get("entry")
    port = m.get("control_port")
    cfg = _load_cfg(pdir)
    if not cfg.get("enabled") and not force:
        print(f"[!!] {pid_id} enabled=false，拒绝启动（面板按钮 / --force 为人为显式开启）")
        return 1
    if port and _port_listening(port):
        print(f"[OK] {pid_id} 控制接口已在线（127.0.0.1:{port}），无需重复启动")
        return 0
    node = _find_node()
    pidfile = os.path.join(pdir, pid_id + ".pid")
    log = open(os.path.join(pdir, "control_api.log"), "a", encoding="utf-8")
    proc = subprocess.Popen([node, os.path.join(pdir, entry)], cwd=pdir,
                            stdout=log, stderr=log,
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    with open(pidfile, "w") as f:
        f.write(str(proc.pid))
    time.sleep(2)
    if port and _port_listening(port):
        print(f"[OK] {pid_id} 已启动：控制接口 127.0.0.1:{port}（node PID {proc.pid}）")
        return 0
    print(f"[!!] {pid_id} 启动后接口未监听（node: {node}，请查看 control_api.log）")
    return 1


def stop_plugin(pid_id):
    pdir = os.path.join(PLUGINS, pid_id)
    m = _load_manifest(pdir)
    port = m.get("control_port") if m else None
    pidfile = os.path.join(pdir, pid_id + ".pid")
    killed = 0
    if os.path.exists(pidfile):
        try:
            pid = int(open(pidfile).read().strip())
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
            killed = 1
        except Exception:
            pass
        try:
            os.remove(pidfile)
        except Exception:
            pass
    if port and _port_listening(port):
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"Get-NetTCPConnection -LocalPort {port} -State Listen | Select-Object -ExpandProperty OwningProcess"],
                capture_output=True, text=True).stdout.strip()
            for line in out.splitlines():
                if line.strip().isdigit():
                    subprocess.run(["taskkill", "/PID", line.strip(), "/T", "/F"], capture_output=True)
                    killed = 1
        except Exception:
            pass
    print(f"[OK] {pid_id} 已停止" if killed else f"[?] {pid_id} 未发现运行中的进程（可能本来就停着）")
    return 0


def show_config(pid_id):
    pdir = os.path.join(PLUGINS, pid_id)
    cfg = _load_cfg(pdir)
    if not cfg:
        print(f"[!!] {pid_id} 配置读取失败/不存在")
        return 1
    for k, v in cfg.items():
        if k.startswith("_"):
            continue
        if any(s in k.lower() for s in ("key", "secret", "api_key", "password")) or k.lower().endswith("_token"):
            v = "***" if v else "(空)"
        print(f"{k} = {v}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="游戏插件命令行热启停")
    ap.add_argument("action", choices=["list", "start", "stop", "config"])
    ap.add_argument("plugin", nargs="?", default=None)
    ap.add_argument("--force", action="store_true", help="start 时覆盖 enabled=false")
    a = ap.parse_args()
    if a.action == "list":
        return list_plugins()
    if not a.plugin:
        print("[!!] 需要指定插件 ID（如 mc）")
        return 1
    if a.action == "start":
        return start_plugin(a.plugin, a.force)
    if a.action == "stop":
        return stop_plugin(a.plugin)
    if a.action == "config":
        return show_config(a.plugin)
    return 0


if __name__ == "__main__":
    sys.exit(main())
