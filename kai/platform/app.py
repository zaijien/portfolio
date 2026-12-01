# -*- coding: utf-8 -*-
"""一体化平台 · Flask 主入口（端口 8090）
用法: python app.py   → 浏览器打开 http://127.0.0.1:8090
"""
import os
import sys
import time
import json
import shutil
import subprocess
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flask import Flask, jsonify, request, send_from_directory
import manager
import config_store

app = Flask(__name__, static_folder="static", static_url_path="")
PORT = 8090


@app.route("/")
def index():
    return send_from_directory("static", "index.html")


# ---------------- 进程管理 ----------------
@app.route("/api/status")
def api_status():
    return jsonify({"ok": True, "processes": manager.status_all()})


@app.route("/api/start/<name>", methods=["POST"])
def api_start(name):
    if name not in manager.PROCESSES:
        return jsonify({"ok": False, "msg": f"未知进程: {name}"})
    return jsonify(manager.start(name))


@app.route("/api/stop/<name>", methods=["POST"])
def api_stop(name):
    if name not in manager.PROCESSES:
        return jsonify({"ok": False, "msg": f"未知进程: {name}"})
    return jsonify(manager.stop(name))


@app.route("/api/restart/<name>", methods=["POST"])
def api_restart(name):
    if name not in manager.PROCESSES:
        return jsonify({"ok": False, "msg": f"未知进程: {name}"})
    return jsonify(manager.restart(name))


@app.route("/api/start_all", methods=["POST"])
def api_start_all():
    return jsonify({"ok": True, "results": manager.start_all()})


@app.route("/api/stop_all", methods=["POST"])
def api_stop_all():
    return jsonify({"ok": True, "results": manager.stop_all()})


# ---------------- 日志 ----------------
@app.route("/api/logs/<name>")
def api_logs(name):
    if name not in manager.PROCESSES:
        return jsonify({"ok": False, "msg": f"未知进程: {name}"})
    offset = int(request.args.get("offset", 0))
    text, new_offset, end = manager.tail_log(name, offset)
    return jsonify({"ok": True, "text": text, "offset": new_offset, "end": end})


@app.route("/api/logs/<name>/clear", methods=["POST"])
def api_logs_clear(name):
    if name not in manager.PROCESSES:
        return jsonify({"ok": False, "msg": f"未知进程: {name}"})
    return jsonify(manager.clear_log(name))


# ---------------- 运行状态监控（供前端指示灯） ----------------
@app.route("/api/monitor")
def api_monitor():
    """实时读取 kai 的运行状态：主动模式开关 + 本地分流开关"""
    try:
        import requests as _req
        r = _req.get("http://127.0.0.1:8081/api/kai_status", timeout=2)
        return jsonify(r.json())
    except Exception:
        return jsonify({"ok": False, "msg": "kai 未运行"})


# ---------------- 调试观测（代理到 kai:8081，只读，不含密钥） ----------------
@app.route("/api/debug")
def api_debug():
    """代理 kai 的 /api/kai_debug：EP1思考/要点、记忆召回、情绪轨迹、内心写照token、EP2负载"""
    try:
        import requests as _req
        r = _req.get("http://127.0.0.1:8081/api/kai_debug", timeout=2)
        return jsonify(r.json())
    except Exception as e:
        return jsonify({"ok": False, "msg": f"kai 未运行: {e}"})


# ---------------- 采集模式开关（代理到 kai:8081） ----------------
@app.route("/api/collect_mode", methods=["GET", "POST"])
def api_collect_mode_proxy():
    try:
        import requests as _req
        if request.method == "POST":
            data = request.get_json(force=True, silent=True) or {}
            r = _req.post("http://127.0.0.1:8081/api/collect_mode", json=data, timeout=3)
        else:
            r = _req.get("http://127.0.0.1:8081/api/collect_mode", timeout=3)
        return jsonify(r.json())
    except Exception as e:
        return jsonify({"ok": False, "msg": f"kai 未运行: {e}"})


# ---------------- SOLO 双模式（代理到 kai:8081） ----------------
@app.route("/api/solo_mode", methods=["GET", "POST"])
def api_solo_mode_proxy():
    try:
        import requests as _req
        if request.method == "POST":
            data = request.get_json(force=True, silent=True) or {}
            r = _req.post("http://127.0.0.1:8081/api/solo_mode", json=data, timeout=3)
        else:
            r = _req.get("http://127.0.0.1:8081/api/solo_mode", timeout=3)
        return jsonify(r.json())
    except Exception as e:
        return jsonify({"ok": False, "msg": f"kai 未运行: {e}"})


# ---------------- ASR纠错开关（代理到 kai:8081） ----------------
@app.route("/api/asr_correct", methods=["GET", "POST"])
def api_asr_correct_proxy():
    try:
        import requests as _req
        if request.method == "POST":
            data = request.get_json(force=True, silent=True) or {}
            r = _req.post("http://127.0.0.1:8081/api/asr_correct", json=data, timeout=3)
        else:
            r = _req.get("http://127.0.0.1:8081/api/asr_correct", timeout=3)
        return jsonify(r.json())
    except Exception as e:
        return jsonify({"ok": False, "msg": f"kai 未运行: {e}"})


# ---------------- 配置 ----------------
@app.route("/api/config")
def api_config_get():
    if request.host.split(":", 1)[0] not in {"127.0.0.1", "localhost"}:
        return jsonify({"ok": False, "msg": "配置仅限本机访问"}), 403
    response = jsonify({"ok": True, "configs": config_store.get_configs()})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/config", methods=["POST"])
def api_config_set():
    if request.host.split(":", 1)[0] not in {"127.0.0.1", "localhost"}:
        return jsonify({"ok": False, "msg": "配置仅限本机访问"}), 403
    origin = request.headers.get("Origin")
    if origin and origin != request.host_url.rstrip("/"):
        return jsonify({"ok": False, "msg": "配置仅接受控制台同源请求"}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "msg": "需要 JSON 配置请求"}), 400
    return jsonify(config_store.update_config(data.get("key"), data.get("value"), data.get("reset") is True))


# ---------------- 备份 ----------------
@app.route("/api/backup", methods=["POST"])
def api_backup():
    return jsonify(config_store.backup_all())


if __name__ == "__main__":
    print(f"楷·一体化平台 已启动 → http://127.0.0.1:{PORT}")
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
