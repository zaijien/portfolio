"""Configuration view for the local control console."""

import ast
from functools import lru_cache
import os
from pathlib import Path
import re
import shutil
import sys
import time

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))
from public_config import CONNECTION_FIELDS, read_values, save_value

PLACEHOLDER = re.compile(r"(?<!\{)\{([a-zA-Z_]\w*)(?:[!:][^{}]*)?\}(?!\})")


@lru_cache(maxsize=1)
def fields():
    result = {key: (group, label, kind, 0 if kind == "int" else "")
              for key, (group, label, kind) in CONNECTION_FIELDS.items()}
    for filename, group in (("kai.py", "主对话 · 人格与提示词"), ("conv_engine.py", "主播语音 · 提示词")):
        tree = ast.parse((BASE_DIR / filename).read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            call = node.value
            if not isinstance(call.func, ast.Name) or call.func.id != "config_value":
                continue
            key, default = map(ast.literal_eval, call.args)
            if key in CONNECTION_FIELDS:
                continue
            if isinstance(default, str):
                result[key] = (group, key.split(".", 1)[1], "text", default)
            else:
                kind = "bool" if isinstance(default, bool) else "int"
                result[key] = ("运行参数", key.split(".", 1)[1], kind, default)
    return result


def get_configs():
    values = read_values()
    result = {}
    for key, (group, label, kind, default) in fields().items():
        environment = key in CONNECTION_FIELDS and key in os.environ
        value = os.environ[key] if environment else values.get(key, default)
        result[key] = {
            "group": group, "desc": label, "type": kind,
            "value": None if kind == "secret" else value,
            "configured": bool(value), "environment": environment,
        }
    return result


def update_config(key, value, reset=False):
    if not isinstance(key, str) or key not in fields():
        return {"ok": False, "msg": "未知配置项"}
    if key in CONNECTION_FIELDS and key in os.environ:
        return {"ok": False, "msg": "此项由环境变量配置，请在启动环境中修改"}
    _, _, kind, default = fields()[key]
    if not reset:
        expected = {"bool": bool, "int": int, "secret": str, "str": str, "text": str}[kind]
        if type(value) is not expected or (kind == "int" and value < 0):
            return {"ok": False, "msg": "配置值类型不正确"}
        if kind == "secret" and (not value.strip() or len(value) > 16000):
            return {"ok": False, "msg": "请输入新的凭据，或使用清除按钮"}
        if kind == "text":
            required = set(PLACEHOLDER.findall(default))
            missing = required.difference(PLACEHOLDER.findall(value))
            if not value.strip() or len(value) > 60000 or missing:
                return {"ok": False, "msg": "请保留原模板变量并填写有效的提示词"}
    try:
        save_value(key, None if reset else value)
    except (OSError, ValueError):
        return {"ok": False, "msg": "无法保存配置，请检查本地配置文件"}
    return {"ok": True, "msg": "已保存，重启相关进程后生效"}


def backup_all():
    destination = BASE_DIR / "platform" / "backups" / time.strftime("%Y%m%d_%H%M%S")
    destination.mkdir(parents=True, exist_ok=True)
    copied = []
    for name in ("kai.py", "server.py", "danmu.py", "live_msg.db"):
        source = BASE_DIR / name
        if source.exists():
            shutil.copy2(source, destination / name)
            copied.append(name)
    return {"ok": True, "dst": str(destination), "files": copied}
