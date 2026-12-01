from public_config import config_value
import time
import base64
import threading
import requests
import uuid
import sounddevice as sd
import soundfile as sf
import numpy as np
import gc
from PIL import Image
from pynput import keyboard
from volcenginesdkarkruntime import Ark
import ctypes
import sys

# Windows DPI感知
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

# ===================== 配置区 =====================
HOT_KEY = keyboard.Key.f5
COOLDOWN_SEC = 3          # 两次新触发之间冷却，不限制单次录音
MAX_HOLD_RECORD_SEC = 60  # 按住F5最大录音时长60秒，超时自动提交
KAI_EVENT_URL = "http://127.0.0.1:8081/api/internal_event"
# 来自 kai.py
SPEECH_X_API_KEY = config_value('KAI_SPEECH_API_KEY', "")
SPEECH_RESOURCE_ID = "volc.seedasr.auc"
ARK_API_KEY = config_value('KAI_ARK_API_KEY', "")
ARK_MODEL_EP = config_value('KAI_ARK_MODEL_EP', "")
ARK_VLM_EP = config_value('KAI_ARK_VLM_EP', "")
CHUNK = 1024
SAMPLERATE = 16000
CHANNELS = 1
WAVE_TMP = "temp_record.wav"
SNAP_TMP = "snap_voice_share.jpg"
# OBS预览窗口在屏幕上的区域 (left, top, right, bottom)
# 留空则自动查找OBS窗口；找不到则抓全屏
OBS_REGION = None  # 例如: (100, 100, 1000, 600)，None=自动查找
OBS_WINDOW_TITLE = "OBS"  # OBS窗口标题关键词
# ==================================================

STATE_IDLE = "idle"
STATE_RECORDING = "recording"
current_state = STATE_IDLE
last_trigger = 0
is_processing = False
audio_frames = []
stream = None
record_start_ts = 0  # 录音开始时间戳
camera = None
obs_region = None  # OBS窗口区域 (left, top, right, bottom)

def find_obs_window():
    """自动查找OBS窗口位置"""
    global obs_region
    try:
        import win32gui
        def callback(hwnd, result):
            title = win32gui.GetWindowText(hwnd)
            if OBS_WINDOW_TITLE.lower() in title.lower() and win32gui.IsWindowVisible(hwnd):
                rect = win32gui.GetWindowRect(hwnd)
                result.append((hwnd, title, rect))
        windows = []
        win32gui.EnumWindows(callback, windows)
        if windows:
            hwnd, title, rect = windows[0]
            obs_region = rect
            print(f"✅ 找到OBS窗口: {title} 区域: {rect}")
            return
    except Exception as e:
        print(f"⚠️ 自动查找OBS窗口失败: {e}")
    obs_region = OBS_REGION  # 用配置项或None(全屏)
    if obs_region:
        print(f"✅ 使用配置的OBS区域: {obs_region}")
    else:
        print("⚠️ 未找到OBS窗口，将抓取全屏")

# dxcam 初始化，增加异常捕获
try:
    import dxcam
    camera = dxcam.create(backend="dxgi")
    print("✅ dxcam DXGI后端初始化成功")
    find_obs_window()
except Exception as e:
    print(f"⚠️ dxcam(DXGI)初始化失败: {e}")
    try:
        camera = dxcam.create(backend="winrt")
        print("✅ dxcam 切换winrt后端成功")
        find_obs_window()
    except Exception as e2:
        camera = None
        print(f"❌ dxcam全部后端初始化失败，截图功能将不可用！错误:{e2}")

ark_client = Ark(
    api_key=ARK_API_KEY,
    base_url="https://ark.cn-beijing.volces.com/api/v3"
)

def capture_screen() -> str:
    """使用dxcam捕获OBS窗口画面；失败返回空字符串"""
    if camera is None:
        print("⚠️ 截图模块未初始化，跳过截图")
        return ""
    try:
        if obs_region:
            frame = camera.grab(region=obs_region)
        else:
            frame = camera.grab()
        if frame is None:
            print("⚠️ dxcam.grab()未获取到画面，截图失败")
            return ""
        img = Image.fromarray(frame)
        img = img.resize((960, 540), Image.Resampling.LANCZOS)
        img.save(SNAP_TMP, quality=70)
        del img, frame
        gc.collect()
        return SNAP_TMP
    except Exception as e:
        print(f"❌截图捕获异常：{e}")
        return ""

def image_to_base64(img_path: str) -> str:
    with open(img_path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")

def audio_callback(indata, frames, time, status):
    global audio_frames
    if status:
        print(f"[audio warning] {status}")
    audio_frames.append(indata.copy())

def start_recording():
    global stream, audio_frames, record_start_ts
    audio_frames = []
    record_start_ts = time.time()
    try:
        stream = sd.InputStream(
            samplerate=SAMPLERATE,
            channels=CHANNELS,
            callback=audio_callback,
            dtype="float32"
        )
        stream.start()
        print(f"🎙️ 已开始录音，按住F5说话，松开F5提交；最长{MAX_HOLD_RECORD_SEC}秒自动提交")
    except Exception as e:
        stream = None
        print(f"❌麦克风打开失败：{e}")
        raise RuntimeError("麦克风初始化失败")

def stop_recording_and_save() -> str:
    global stream, audio_frames
    if stream is None:
        raise RuntimeError("音频流未初始化")
    stream.stop()
    stream.close()
    all_audio = np.concatenate(audio_frames, axis=0)
    sf.write(WAVE_TMP, all_audio, SAMPLERATE, subtype="PCM_16")
    print("🛑 录音停止")
    del audio_frames, all_audio, stream
    stream = None
    gc.collect()
    return WAVE_TMP

def asr_wav_to_text(wav_file):
    """复用kai火山ASR"""
    with open(wav_file, "rb") as f:
        audio_data = f.read()
    b64_audio = base64.b64encode(audio_data).decode("utf-8")
    req_id = str(uuid.uuid4())
    headers = {
        "x-api-key": SPEECH_X_API_KEY,
        "X-Api-Resource-Id": SPEECH_RESOURCE_ID,
        "X-Api-Request-Id": req_id,
        "X-Api-Sequence": "-1",
        "Content-Type": "application/json"
    }
    payload = {
        "audio": {
            "data": b64_audio,
            "format": "wav",
            "rate": 16000,
            "bits": 16,
            "channel": 1
        }
    }
    submit_url = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit"
    resp = requests.post(submit_url, headers=headers, json=payload, timeout=10)
    print("ASR submit返回：", resp.text)
    query_url = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/query"
    for _ in range(10):
        time.sleep(1.2)
        rq = requests.post(query_url, headers=headers, json={}, timeout=10)
        jq = rq.json()
        if "result" in jq:
            return jq["result"]["text"].strip()
        if jq.get("status") == 3:
            print("ASR任务失败")
            return ""
    print("ASR识别超时")
    return ""

def call_ark_vlm(img_path: str, user_spoken_text: str):
    # 如果截图失败，只处理语音文本，不调用图片多模态
    if not img_path:
        print("📷无截图，仅使用语音文本")
        return user_spoken_text
    img_b64 = image_to_base64(img_path)
    # 忽略UI元素的通用指令
    ignore_ui = """注意：这是直播OBS预览画面，其中包含Live2D角色、弹幕、聊天面板、文字叠加层等直播UI元素。请忽略这些UI元素，只关注中间的游戏画面内容。"""
    if not user_spoken_text:
        prompt = f"""
{ignore_ui}
仔细观察截图中的游戏画面，严禁编造画面不存在的物体、文字。只描述游戏画面真实存在的内容。
输出简洁自然中文，整理为用户发给AI助手的消息，不要json，不要多余解释。
"""
    else:
        prompt = f"""
{ignore_ui}
用户截取一张直播画面，同时口述这句话：【{user_spoken_text}】
结合图片中真实的游戏画面内容和用户口述，禁止脑补不存在信息，合并成一段自然用户消息。只输出整理后的文本。
"""
    resp = ark_client.chat.completions.create(
        model=ARK_VLM_EP,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type":"image_url","image_url":{"url":f"data:image/jpeg;base64,{img_b64}"}},
                    {"type":"text","text": prompt}
                ]
            }
        ]
    )
    return resp.choices[0].message.content.strip()

def submit_workflow():
    global is_processing, current_state
    if current_state != STATE_RECORDING:
        return
    is_processing = True
    current_state = STATE_IDLE
    try:
        wav_path = stop_recording_and_save()
        spoken = asr_wav_to_text(wav_path)
        if spoken:
            print(f"🎤识别语音：{spoken}")
        else:
            print("🎤未识别到语音")
        # 【改动】截图放到这里（后台线程，不在键盘回调）
        snap_path = capture_screen()
        merged_msg = call_ark_vlm(snap_path, spoken)
        print(f"📝VLM输出消息：{merged_msg}")
        payload = {
            "type": "image_event",
            "content": merged_msg,
            "uid": "host_001"
        }
        r = requests.post(KAI_EVENT_URL, json=payload, timeout=30)
        print(f"✅推送KAI完成，status={r.status_code}")
    except Exception as e:
        print(f"❌处理异常 {e}")
    finally:
        is_processing = False
        print("\n👉空闲状态，按住F5开始截图+录音\n")

def record_timeout_watcher():
    """后台线程监控录音最大时长，超时自动提交"""
    global current_state
    while True:
        time.sleep(0.2)
        if current_state == STATE_RECORDING:
            elapsed = time.time() - record_start_ts
            if elapsed >= MAX_HOLD_RECORD_SEC:
                print(f"\n⏱已达到最大录音{MAX_HOLD_RECORD_SEC}秒，自动提交任务")
                threading.Thread(target=submit_workflow, daemon=True).start()

def on_key_press(key):
    """按下F5：仅启动录音，不再当场截图"""
    global current_state, last_trigger
    if key != HOT_KEY:
        return
    # 已经录音/处理中，静默忽略系统重复长按的on_press，不打印日志刷屏
    if current_state != STATE_IDLE or is_processing:
        return
    now = time.time()
    if now - last_trigger < COOLDOWN_SEC:
        print("[F5]冷却忽略")
        return
    last_trigger = now
    print("\n📸 F5按下，准备开始任务")
    try:
        start_recording()
        current_state = STATE_RECORDING
    except Exception as e:
        print(f"❌启动任务失败：{e}")

def on_key_release(key):
    """松开F5：停止录音，后台提交"""
    global current_state
    if key != HOT_KEY:
        return
    if current_state == STATE_RECORDING:
        print("📤 F5松开，提交任务……")
        threading.Thread(target=submit_workflow, daemon=True).start()

if __name__ == "__main__":
    # 启动录音超时监控线程
    threading.Thread(target=record_timeout_watcher, daemon=True).start()
    print("===== 截图语音分享工具｜F5按住录音，松开提交 =====")
    print(f"👉 按住F5：开启麦克风录音，最长{MAX_HOLD_RECORD_SEC}秒自动提交")
    print("👉 松开F5：执行截图+AI识别，发给楷；截图失败则只发送语音内容")
    print("👉 Ctrl+C退出程序\n")
    with keyboard.Listener(on_press=on_key_press, on_release=on_key_release) as listener:
        listener.join()
