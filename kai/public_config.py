"""Local configuration shared by the console and the runtime processes."""

import json
import os
from pathlib import Path
from threading import RLock

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config" / "local.json"
LOCK = RLock()

CONNECTION_FIELDS = {
    "KAI_ARK_API_KEY": ("模型服务", "火山方舟 API Key", "secret"),
    "KAI_ARK_MODEL_EP": ("模型服务", "主对话模型端点", "str"),
    "KAI_EP2_MODEL": ("模型服务", "后台任务模型端点", "str"),
    "KAI_EP3_MODEL_EP": ("模型服务", "摘要压缩模型端点", "str"),
    "KAI_SUBJECT_JUDGE_MODEL": ("模型服务", "对话判断模型端点", "str"),
    "KAI_ARK_VLM_EP": ("模型服务", "视觉模型端点", "str"),
    "KAI_SPEECH_API_KEY": ("语音与 OBS", "火山语音 API Key", "secret"),
    "KAI_TTS_SPEAKER_ID": ("语音与 OBS", "TTS 音色 ID", "str"),
    "KAI_OBS_PASSWORD": ("语音与 OBS", "OBS WebSocket 密码", "secret"),
    "KAI_BILI_COOKIE": ("B 站直播", "直播账号 Cookie", "secret"),
    "KAI_BILI_ROOM_ID": ("B 站直播", "直播间房间号", "int"),
    "KAI_BILI_SELF_UID": ("B 站直播", "直播账号 UID，用于过滤自身弹幕", "int"),
}


def read_values():
    try:
        values = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(values, dict):
        raise ValueError("配置文件必须包含一个 JSON 对象")
    return values


def config_value(key, default=""):
    if key in CONNECTION_FIELDS and key in os.environ:
        raw = os.environ[key]
        return int(raw) if isinstance(default, int) and raw else default if isinstance(default, int) else raw
    return read_values().get(key, default)


def save_value(key, value):
    with LOCK:
        values = read_values()
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = CONFIG_PATH.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(values, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temporary.replace(CONFIG_PATH)
        finally:
            temporary.unlink(missing_ok=True)
