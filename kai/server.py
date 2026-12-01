# ═══════════════════════════════════════════════════════════════════════
# 【模块】文件头总览
# 说明：记忆服务(8082)：SQLite(live_msg.db)存储 + HTTP API，三进程唯一数据存取中心；含看板/OBS字幕/内存缓冲
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

from public_config import config_value
from flask import Flask, request, jsonify
import sqlite3
import time
import audit_log
import os
import traceback
from threading import Thread, Lock
from collections import defaultdict, deque
from datetime import datetime
app = Flask(__name__)
# ========== 配置区 ==========
# ⚙️【OBS实时字幕推送总开关】1=开启  0=关闭（默认0：OBS密码未配置前请保持关闭，避免连接失败刷屏）
# ═══════════════════════════════════════════════════════════════════════
# 【模块】配置区
# 说明：OBS推送开关/数据库路径/缓冲上限/内存缓冲初始化
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

OBS_SUBTITLE_ENABLED = 0
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DB_FILE = os.path.join(BASE_DIR, "live_msg.db")
OBS_HOST = "127.0.0.1"
OBS_PORT = 4455
OBS_PASSWORD = config_value('KAI_OBS_PASSWORD', "")
MAX_SHOW_MSG = 100
# ⚙️【看板配色·2026-10-12】/viewer 看板三类消息颜色区分开关：
#   True  = 礼物/上舰=红、凯说话(被动回复/独白/主动)=蓝、观众说话(弹幕/SC)=黄（朴素左框+文字同色）
#   False = 回退旧配色（逐类型散色、无图例）。回退只翻这一行。
VIEWER_MSG_COLOR_ENABLED = True
msg_list = []
GLOBAL_CHAT_BUFFER_MAX = 5              # 被动感知缓冲上限：global_chat_buffer 最多5对(关键词对话，回原版水准，控制token)
NORMAL_DANMU_BUFFER_MAX = 15            # 普通弹幕缓冲上限：normal_danmu_buffer 最多15条(主动/独白感知氛围用)
global_chat_buffer = []
normal_danmu_buffer = []    # 普通弹幕缓冲区（纯内存，程序重启即清空，不持久化不入库）
uid_task_lock = Lock()
uid_task_queue = defaultdict(deque)
uid_task_running = defaultdict(bool)
# ═══════════════════════════════════════════════════════════════════════
# 【模块】摘要写入队列
# 说明：per-uid串行化摘要写库：任务队列+worker线程，防sqlite并发锁
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

def _summary_worker(uid):
    while True:
        with uid_task_lock:
            q = uid_task_queue[uid]
            if len(q) == 0:
                uid_task_running[uid] = False
                return
            task_args = q.popleft()
        _do_set_user_summary(**task_args)
def _db_execute_with_retry(cursor_func, max_retry=3):
    """sqlite数据库锁自动重试工具，捕获database is locked"""
    for attempt in range(max_retry):
        try:
            return cursor_func()
        except sqlite3.OperationalError as e:
            if "database is locked" in str(e) and attempt + 1 < max_retry:
                time.sleep(0.08)
                continue
            raise
def _do_set_user_summary(uid, username, summary_content, token_est):
    now_ts = int(time.time())
    try:
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute('''
            INSERT OR REPLACE INTO user_summary (uid, user_name, summary_content, update_time, token_est, last_active_ts)
            VALUES (?, COALESCE(NULLIF(?, ''), (SELECT user_name FROM user_summary WHERE uid=?), ''), ?, ?, ?,
                    COALESCE((SELECT last_active_ts FROM user_summary WHERE uid=?), 0))
            ''', (uid, username, uid, summary_content, now_ts, token_est, uid))
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
    except Exception as e:
        print(f"[_do_set_user_summary数据库写入异常] uid={uid}, err={e}")
        traceback.print_exc()
        raise  # 抛异常让上层知道失败了
# =========【新增】更新用户最后活跃时间戳 =========
def update_user_last_active(uid: str):
    now = time.time()
    def op():
        conn = sqlite3.connect(DB_FILE, timeout=2.0)
        cur = conn.cursor()
        # uid为name_xxx，自动剥离name_前缀存入user_name
        display_name = uid.replace("name_", "")
        cur.execute('''
        INSERT OR REPLACE INTO user_summary
        (uid, user_name, last_active_ts, summary_content, update_time, token_est)
        VALUES (?, ?, ?,
            COALESCE((SELECT summary_content FROM user_summary WHERE uid=?), ''),
            COALESCE((SELECT update_time FROM user_summary WHERE uid=?), 0),
            COALESCE((SELECT token_est FROM user_summary WHERE uid=?), 0)
        )
        ''', (uid, display_name, now, uid, uid, uid))
        conn.commit()
        conn.close()
    _db_execute_with_retry(op)
def enqueue_set_summary(uid, username, summary_content, token_est):
    task_item = {
        "uid": uid,
        "username": username,
        "summary_content": summary_content,
        "token_est": token_est
    }
    with uid_task_lock:
        q = uid_task_queue[uid]
        if len(q) > 0:
            last = q[-1]
            if last["uid"] == uid:
                return
        q.append(task_item)
        if not uid_task_running[uid]:
            uid_task_running[uid] = True
            Thread(target=_summary_worker, args=(uid,), daemon=True).start()
# ═══════════════════════════════════════════════════════════════════════
# 【模块】数据库初始化
# 说明：建表：messages / user_chat_history / user_summary / user_affection / global_mood
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

def init_db():
    try:
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=3.0)
            cur = conn.cursor()
            cur.execute('''
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT,
                username TEXT,
                content TEXT,
                gift_name TEXT,
                gift_num INTEGER,
                price INTEGER,
                mode TEXT DEFAULT 'online',
                create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                flags TEXT DEFAULT '',
                review INTEGER DEFAULT 0
            )
            ''')
            # ---- 迁移：旧库补齐训练标记列（幂等，列已存在则跳过）----
            _cols = [r[1] for r in cur.execute("PRAGMA table_info(messages)").fetchall()]
            if "flags" not in _cols:
                cur.execute("ALTER TABLE messages ADD COLUMN flags TEXT DEFAULT ''")
            if "review" not in _cols:
                cur.execute("ALTER TABLE messages ADD COLUMN review INTEGER DEFAULT 0")
            cur.execute('''
            CREATE TABLE IF NOT EXISTS user_chat_history(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uid TEXT,
                username TEXT,
                role TEXT,
                content TEXT,
                kind TEXT DEFAULT 'chat',
                create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')
            # ---- 迁移：旧库补齐 kind 列（2026-10-10，幂等）----
            # 用途：源头标记场景（chat/welcome/join），供注入侧与摘要侧**按 kind 精确过滤**
            #       欢迎噪音（替代"进场占位+短句"的模式匹配，更稳）。
            _hcols = [r[1] for r in cur.execute("PRAGMA table_info(user_chat_history)").fetchall()]
            if "kind" not in _hcols:
                cur.execute("ALTER TABLE user_chat_history ADD COLUMN kind TEXT DEFAULT 'chat'")
            cur.execute('''
            CREATE TABLE IF NOT EXISTS user_summary (
                uid TEXT PRIMARY KEY,
                user_name TEXT,
                summary_content TEXT,
                update_time INTEGER,
                token_est INTEGER DEFAULT 0,
                last_active_ts REAL DEFAULT 0
            )
            ''')
            cur.execute('''
            CREATE TABLE IF NOT EXISTS user_affection (
                uid TEXT PRIMARY KEY,
                affection_score INTEGER NOT NULL DEFAULT 500,
                update_ts REAL NOT NULL
            )
            ''')
            cur.execute('''
            CREATE TABLE IF NOT EXISTS global_mood (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                x REAL NOT NULL DEFAULT 0.0,
                y REAL NOT NULL DEFAULT 0.0,
                update_ts REAL NOT NULL
            )
            ''')
            # ===== 【ADV主动会话】私聊对话表（楷与主播专属会话，独立于公共messages）=====
            cur.execute('''
            CREATE TABLE IF NOT EXISTS chat_conv (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT,                -- kai / host
                content TEXT,
                create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')
            # ===== 【ADV主动会话】私聊长摘要（每满CONV_SUMMARY_TRIGGER条增量重生成，独立存储）=====
            cur.execute('''
            CREATE TABLE IF NOT EXISTS conv_summary (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                summary_content TEXT,
                update_time INTEGER
            )
            ''')
            # ===== 【目标2·主动跟进】待跟进事件表（2026-10-09 方案A 重建）=====
            # 背景：该机制此前是死代码 —— 表未建、三端点 404，kai.py 侧约150行从不生效。
            # 字段契约与 kai.py 的 _extract_followups/_followup_resolve_and_pick/_followup_mark_asked 对齐：
            #   event_text(事件简述) / due_ts(到点秒) / weight(权重) /
            #   status: pending(未到点) -> trying(已回访待结算) -> done(已回应) | expired(过期)
            # UNIQUE(uid,event_text) 即服务端去重依据。
            cur.execute('''
            CREATE TABLE IF NOT EXISTS pending_followups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uid TEXT NOT NULL,
                event_text TEXT NOT NULL,
                due_ts REAL NOT NULL,
                weight REAL DEFAULT 1.0,
                status TEXT DEFAULT 'pending',
                try_count INTEGER DEFAULT 0,
                last_try_ts REAL DEFAULT 0,
                create_ts REAL NOT NULL,
                UNIQUE(uid, event_text)
            )
            ''')
            cur.execute("CREATE INDEX IF NOT EXISTS idx_followups_uid ON pending_followups(uid)")
            # ===== 【路线C·第3步·只追加窗口】直播间窗口条目表（2026-10-13）=====
            # 用途：kai.py 进程内 ring 的**持久化镜像**（重启可续）。窗口本身只进不退（append-only），
            #      压缩/裁剪只在 kai.py 侧做；本表只负责"别丢"。
            # 字段：role=user/assistant/note，kind=chat/welcome/join/proactive/director/solo/fact。
            cur.execute('''
            CREATE TABLE IF NOT EXISTS window_turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                role TEXT NOT NULL,
                uid TEXT DEFAULT '',
                username TEXT DEFAULT '',
                kind TEXT DEFAULT 'chat',
                content TEXT NOT NULL,
                create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            ''')
            cur.execute("CREATE INDEX IF NOT EXISTS idx_window_id ON window_turns(id)")
            # ===== 【第3步·打招呼内容层】今日欢迎记录表（2026-10-09）=====
            # 用途：持久化"同 uid 今日已欢迎过" + 每日欢迎总数（防聒噪总闸）。
            # kai.py 侧 _welcome_today_state/_welcome_mark 对接；uid+day 唯一 → 当日只记一次。
            cur.execute('''
            CREATE TABLE IF NOT EXISTS welcome_log (
                uid TEXT NOT NULL,
                day TEXT NOT NULL,
                ts REAL NOT NULL,
                PRIMARY KEY (uid, day)
            )
            ''')
            # ===== 【批C·小世界】凯的持续日常状态 + 设定库（2026-10-10）=====
            # 用途：独播 = "参观楷的一天"。日常状态由**代码**维护（不是模型自己编），
            #      可注入开播词/冷场填充/状态事实。
            # 分层（纪律：素材外置化，只喂信息不写要求）：
            #   · setting 设定库全量存储；查询时按 kind 分流：
            #       kind='llm'    → 只喂影响输出的（性格底色/防御机制/说话习惯/零食话题）
            #       kind='action' → 纯动作（耳朵/尾巴/瘫着/开冰箱门），**本批只存不用**（留给 Live2D）
            cur.execute("""
            CREATE TABLE IF NOT EXISTS kai_world_setting (
                key TEXT PRIMARY KEY,
                content TEXT DEFAULT '',
                kind TEXT DEFAULT 'llm',
                need_doc INTEGER DEFAULT 0,
                updated_at REAL DEFAULT 0
            )
            """)
            # 日常状态表：只保留"当前状态"（单行，id=1），历史不存（避免无限增长）
            cur.execute("""
            CREATE TABLE IF NOT EXISTS kai_world_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                activity TEXT DEFAULT '瘫着',
                detail TEXT DEFAULT '',
                energy REAL DEFAULT 1.0,
                updated_at REAL DEFAULT 0
            )
            """)
            cur.execute("INSERT OR IGNORE INTO kai_world_state (id, activity, detail, energy, updated_at)"
                        " VALUES (1, '瘫着', '', 1.0, 0)")
            # ===== 【批C·梗库一期】网络热梗/原创梗/自挖掘梗（2026-10-10）=====
            # 一期纪律：**只识别与记录，零 prompt 注入**（gloss 绝不进生成 prompt）。
            # 生命周期：last_seen 更新 + 连续 N 天未出现 → status='retired'（不删除，查询排除）。
            cur.execute("""
            CREATE TABLE IF NOT EXISTS kai_meme (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL UNIQUE,
                aliases TEXT DEFAULT '',
                gloss TEXT DEFAULT '',
                source_type TEXT DEFAULT 'observed',
                trend_score REAL DEFAULT 0,
                first_seen REAL DEFAULT 0,
                last_seen REAL DEFAULT 0,
                status TEXT DEFAULT 'active',
                usage_count INTEGER DEFAULT 0,
                last_used REAL DEFAULT 0
            )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_meme_status ON kai_meme(status)")
            # 命中记录表（一期核心产出：用真实数据决定要不要做二、三期）
            cur.execute("""
            CREATE TABLE IF NOT EXISTS kai_meme_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                meme_text TEXT DEFAULT '',
                matched_alias TEXT DEFAULT '',
                hit_type TEXT DEFAULT 'known',
                uid TEXT DEFAULT '',
                username TEXT DEFAULT '',
                danmu TEXT DEFAULT '',
                context TEXT DEFAULT '',
                ts REAL DEFAULT 0
            )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_memelog_ts ON kai_meme_log(ts)")
            # ===== 【批A·看法层】凯对每个用户的主观印象（2026-10-10）=====
            # 用途：社交舒适圈分档 + 欢迎内容分档（"提不提旧事/提哪件"）。
            # 纪律：① 覆盖写（看法随关系翻新，不追加）；② 只能由摘要派生（防编造）；
            #       ③ **不进 /api/kai_debug、不进日志正文、不进 messages/global_chat**（对真人的主观评价）。
            cur.execute('''
            CREATE TABLE IF NOT EXISTS kai_user_opinion (
                uid TEXT PRIMARY KEY,
                opinion TEXT DEFAULT '',
                updated_at REAL DEFAULT 0
            )
            ''')
            # 幂等迁移：老库缺列则逐列补齐（表由上面的 CREATE IF NOT EXISTS 保证存在）
            _ocols = [r[1] for r in cur.execute("PRAGMA table_info(kai_user_opinion)").fetchall()]
            if "opinion" not in _ocols:
                cur.execute("ALTER TABLE kai_user_opinion ADD COLUMN opinion TEXT DEFAULT ''")
            if "updated_at" not in _ocols:
                cur.execute("ALTER TABLE kai_user_opinion ADD COLUMN updated_at REAL DEFAULT 0")
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
        print("数据库初始化完成")
    except Exception as e:
        print(f"[init_db数据库初始化失败] {e}")
        traceback.print_exc()
# ═══════════════════════════════════════════════════════════════════════
# 【模块】原始消息入库
# 说明：弹幕/礼物/SC/上舰/AI回复 → messages 表（含keyword标记）
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

def insert_msg(msg_type, username, content, gift_name=None, gift_num=None, price=None, mode='online', flags='', review=0):
    try:
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("INSERT INTO messages(type,username,content,gift_name,gift_num,price,mode,flags,review) VALUES (?,?,?,?,?,?,?,?,?)",
                        (msg_type, username, content, gift_name, gift_num, price, mode, flags, review))
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
    except Exception as e:
        print(f"[insert_msg写入消息异常] {e}")
        traceback.print_exc()
# OBS推送熔断状态：连续失败达到阈值后自动禁用，防止反复连接刷屏
_obs_fail_count = 0
_obs_disabled = False
OBS_FAIL_LIMIT = 3   # 连续失败次数达到该值后，本轮运行内不再尝试OBS推送

# ═══════════════════════════════════════════════════════════════════════
# 【模块】OBS字幕推送
# 说明：按OBS_SUBTITLE_ENABLED开关推送字幕到OBS(4455)，失败连续N次自动禁用
# 归属：输出层
# ═══════════════════════════════════════════════════════════════════════

def send_obs_subtitle(text):
    """OBS实时字幕推送：默认关闭；开启后带占位密码检测与失败熔断，防止连接失败刷屏阻塞"""
    global _obs_fail_count, _obs_disabled
    if not OBS_SUBTITLE_ENABLED:
        return
    if _obs_disabled:
        return
    if OBS_PASSWORD in ("", "[REDACTED]"):
        print("[OBS推送] 密码未配置，已自动跳过（配置OBS_PASSWORD并开启开关后生效）")
        _obs_disabled = True
        return
    try:
        from pyobswebsocket import OBSWebSocket
        obs = OBSWebSocket()
        obs.connect(OBS_HOST, OBS_PORT, OBS_PASSWORD)
        obs.set_input_settings("弹幕字幕", {"text": text}, overlay=True)
        obs.disconnect()
        _obs_fail_count = 0
    except Exception as e:
        _obs_fail_count += 1
        if _obs_fail_count >= OBS_FAIL_LIMIT:
            _obs_disabled = True
            print(f"[OBS推送] 连续失败{OBS_FAIL_LIMIT}次，本轮自动禁用（避免刷屏）；重启程序或修复OBS后恢复")
        else:
            print(f"[OBS推送失败] {e}")
# ═══════════════════════════════════════════════════════════════════════
# 【模块】看板页面
# 说明：8082 网页监控页：滚动消息列表(弹幕/礼物/SC/AI回复)
# 归属：输出层
# ═══════════════════════════════════════════════════════════════════════

# 【看板配色·2026-10-12】三色分组（朴素区分：文字色 + 左侧色框，不做背景块/不改布局）：
#   红 = 付费事件（礼物 / 上舰）；蓝 = 凯说话（被动回复 ai_reply / 独白 soliloquy / 主动 active_reply）；
#   黄 = 观众说话（弹幕 danmu / 超级留言 superchat）。
# 每类只改一行即可调整；无匹配规则的类型回落 body 默认色 #eee（与改动前一致）。
_VIEWER_CSS_LEGACY = """.danmu{color:#fff;}
.gift{color:#ffbb44;}
.superchat{color:#ff6688;}
.guard{color:#88ccff;}
.ai_reply{color:#88ee88;}
.active_reply{color:#88ddff;}"""

_VIEWER_CSS_COLOR = """.item{border-left:4px solid transparent;padding-left:8px;}
.danmu{color:#ffe066;border-left-color:#ffe066;}
.superchat{color:#ffe066;border-left-color:#ffe066;}
.ai_reply{color:#63b3ff;border-left-color:#63b3ff;}
.soliloquy{color:#63b3ff;border-left-color:#63b3ff;}
.active_reply{color:#63b3ff;border-left-color:#63b3ff;}
.gift{color:#ff5555;border-left-color:#ff5555;}
.guard{color:#ff5555;border-left-color:#ff5555;}"""

_VIEWER_LEGEND = """<div id="colorLegend" style="margin:0 0 8px 0;font-size:13px;color:#888;">
    图例：<span style="color:#ff5555;">■ 礼物/上舰</span>&nbsp;&nbsp;<span style="color:#63b3ff;">■ 凯说话</span>&nbsp;&nbsp;<span style="color:#ffe066;">■ 观众说话</span>
</div>"""

@app.route("/viewer")
def viewer_page():
    # 【看板配色·2026-10-12】CSS 片段与图例按开关二选一后注入 HTML 占位符（HTML 里带大量花括号，
    # 故不走 f-string/format，用 replace 注入，避免转义地狱）
    css = _VIEWER_CSS_COLOR if VIEWER_MSG_COLOR_ENABLED else _VIEWER_CSS_LEGACY
    legend = _VIEWER_LEGEND if VIEWER_MSG_COLOR_ENABLED else ""
    html = '''
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>弹幕消息接收看板</title>
<style>
html,body{height:100%;margin:0;padding:0;}
body{font-family:Consolas,Microsoft YaHei;background:#111;color:#eee;padding:16px;box-sizing:border-box;display:flex;flex-direction:column;}
h2{color:#7cf;margin:0 0 10px 0;flex-shrink:0;}
#msgBox{
    border:1px solid #333;
    padding:12px;
    flex:1;
    min-height:0;
    overflow-y:auto;
    background:#191919;
    border-radius:6px;
    box-sizing:border-box;
}
.item{padding:6px 4px 12px 4px;border-bottom:1px solid #222;white-space:pre-wrap;margin-bottom:4px;}
__VIEWER_COLOR_CSS__
.time{color:#777;margin-right:8px;}
</style>
</head>
<body>
<h2>📥 实时消息接收看板</h2>
__VIEWER_LEGEND__
<div id="statusBar" style="margin:0 0 8px 0;padding:8px 12px;background:#222;border-radius:6px;font-size:14px;display:flex;gap:18px;flex-wrap:wrap;">
    <span>主动模式(F9): <b id="st_active" style="color:#999">···</b></span>
    <span>ADV对话(F10): <b id="st_conv" style="color:#999">···</b></span>
    <span>ADV静音: <b id="st_muted" style="color:#999">···</b></span>
    <span>ADV临时监听(F11): <b id="st_ptt" style="color:#999">···</b></span>
    <span>采集模式: <b id="st_collect" style="color:#999">···</b></span>
</div>
<div id="msgBox"></div>
<script>
const baseUrl = "";
function setLamp(id, on, txt){
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = txt || (on ? "开" : "关");
    el.style.color = on ? "#7cf" : "#666";
}
async function pollStatus(){
    try{
        const resp = await fetch("http://127.0.0.1:8081/api/kai_status");
        const d = await resp.json();
        setLamp("st_active", !!d.active_mode);
        const cv = d.conv || {};
        setLamp("st_conv", !!cv.enabled);
        setLamp("st_muted", !!cv.muted, cv.muted ? "静音中" : "正常");
        setLamp("st_ptt", !!cv.ptt, cv.ptt ? "监听中" : "未按");
        setLamp("st_collect", !!d.collect_mode);
    }catch(e){
        const el = document.getElementById("st_conv");
        if (el) el.textContent = "连接失败";
    }
}
pollStatus();
setInterval(pollStatus, 5000);
function renderList(list){
    const box = document.getElementById("msgBox");
    box.innerHTML = "";
    list.forEach(it=>{
        const div = document.createElement("div");
        div.className = "item "+it.type;
        div.innerHTML = `<span class="time">${it.time}</span>[${it.type}] ${it.user}: ${it.msg}`;
        box.appendChild(div);
    })
    requestAnimationFrame(() => { box.scrollTop = box.scrollHeight; });
}
async function poll(){
    const resp = await fetch(baseUrl+"/get_msg_list");
    const data = await resp.json();
    renderList(data.list);
}
let pollTimer = setInterval(poll, 5000);
// 页面切到后台时暂停轮询，切回前台立即恢复，减少无效HTTP请求
document.addEventListener("visibilitychange", function(){
    if (document.hidden) {
        clearInterval(pollTimer);
    } else {
        poll();
        pollTimer = setInterval(poll, 5000);
    }
});
poll();
</script>
</body>
</html>
'''
    return html.replace("__VIEWER_COLOR_CSS__", css).replace("__VIEWER_LEGEND__", legend)
@app.route("/get_msg_list")
def get_msg_list():
    return jsonify({"list": msg_list})
# ═══════════════════════════════════════════════════════════════════════
# 【模块】事件接收 · 弹幕
# 说明：danmu.py推送：关键词弹幕入库(messages)+看板+OBS字幕+活跃更新；普通弹幕只进内存缓冲
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

@app.route("/danmu", methods=["POST"])
def recv_danmu():
    try:
        data = request.get_json()
        username = data.get("username", "")
        content = data.get("content", "")
        keyword = data.get("keyword", False)   # danmu.py标记：关键词触发弹幕才入库归档
        print(f"[弹幕] {username}: {content} (keyword={keyword})")
        if keyword:
            insert_msg("danmu", username, content)   # 关键词弹幕入库（进记忆归档链路）
        msg_list.append({"type": "danmu", "user": username, "msg": content, "time": time.strftime("%H:%M:%S")})
        if len(msg_list) > MAX_SHOW_MSG:
            msg_list.pop(0)
        send_obs_subtitle(f"{username}: {content}")
        # 拼接uid name_xxx
        user_uid = f"name_{username}"
        update_user_last_active(user_uid)
        # 普通弹幕（未触发关键词）写入独立内存缓冲区：仅供楷感知氛围，不入库、不归档、重启即弃
        if not keyword:
            try:
                global normal_danmu_buffer
                normal_danmu_buffer.append({"username": username, "content": content, "ts": time.time()})
                while len(normal_danmu_buffer) > NORMAL_DANMU_BUFFER_MAX:
                    normal_danmu_buffer.pop(0)
            except Exception as e:
                print(f"[recv_danmu写入普通弹幕缓冲异常]{e}")
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[recv_danmu异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "处理异常"}), 500
# ═══════════════════════════════════════════════════════════════════════
# 【模块】事件接收 · 礼物/SC/上舰/AI回复
# 说明：全部入库messages+看板+OBS字幕+活跃更新
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

@app.route("/gift", methods=["POST"])
def recv_gift():
    try:
        data = request.get_json()
        username = data.get("username", "")
        gift_name = data.get("gift_name", "")
        num = data.get("num", 0)
        text = f"{username} 赠送 {gift_name} ×{num}"
        print(f"[礼物] {text}")
        insert_msg("gift", username, None, gift_name, num, None)
        msg_list.append({"type": "gift", "user": username, "msg": text, "time": time.strftime("%H:%M:%S")})
        if len(msg_list) > MAX_SHOW_MSG:
            msg_list.pop(0)
        send_obs_subtitle(text)
        user_uid = f"name_{username}"
        update_user_last_active(user_uid)
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[recv_gift异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "处理异常"}), 500
@app.route("/superchat", methods=["POST"])
def recv_sc():
    try:
        data = request.get_json()
        username = data.get("username", "")
        content = data.get("msg", "")
        price = data.get("price", 0)
        text = f"【SC {price}元】{username}: {content}"
        print(f"[SC] {text}")
        insert_msg("superchat", username, content, None, None, price)
        msg_list.append({"type": "superchat", "user": username, "msg": text, "time": time.strftime("%H:%M:%S")})
        if len(msg_list) > MAX_SHOW_MSG:
            msg_list.pop(0)
        send_obs_subtitle(text)
        user_uid = f"name_{username}"
        update_user_last_active(user_uid)
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[recv_sc异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "处理异常"}), 500
@app.route("/guard", methods=["POST"])
def recv_guard():
    try:
        data = request.get_json()
        username = data.get("username", "")
        guard_name = data.get("guard_name", "")
        text = f"{username} 开通 {guard_name}"
        print(f"【大航海】{text}")
        insert_msg("guard", username, None, guard_name, None, None)
        msg_list.append({"type": "guard", "user": username, "msg": text, "time": time.strftime("%H:%M:%S")})
        if len(msg_list) > MAX_SHOW_MSG:
            msg_list.pop(0)
        send_obs_subtitle(text)
        user_uid = f"name_{username}"
        update_user_last_active(user_uid)
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[recv_guard异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "处理异常"}), 500
@app.route("/ai_msg", methods=["POST"])
def recv_ai_msg():
    try:
        data = request.get_json()
        ai_text = data.get("content", "")
        # msg_type: 普通回复=ai_reply(默认)，内心独白=soliloquy（训练数据提取用，可 SELECT type='soliloquy' 筛出）
        msg_type = data.get("msg_type", "ai_reply")
        # flags: 训练筛选标签（逗号分隔，如 deep/imagine/event/nonevent）；review: 人工标记1=入选训练集
        flags = data.get("flags", "") or ""
        review = int(data.get("review", 0) or 0)
        tag = "楷·独白" if msg_type == "soliloquy" else "AI回复"
        print(f"[{tag}] {ai_text}")
        insert_msg(msg_type, "楷", ai_text, mode=data.get("mode","online"), flags=flags, review=review)
        msg_list.append({"type": msg_type, "user": "楷", "msg": ai_text, "time": time.strftime("%H:%M:%S")})
        if len(msg_list) > MAX_SHOW_MSG:
            msg_list.pop(0)
        # 独白已有独立字幕通道(8080 latest_subtitle)，不再重复推OBS；普通AI回复保留推送
        if msg_type != "soliloquy":
            send_obs_subtitle(f"楷：{ai_text}")
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[recv_ai_msg异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "处理异常"}), 500
# ═══════════════════════════════════════════════════════════════════════
# 【模块】对话读写API
# 说明：user_chat_history 表：读最近对话/写入一轮对话/清空用户历史
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

@app.route("/get_chat", methods=["GET"])
def get_chat():
    try:
        uid = request.args.get("uid")
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid"})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            # 【修复20261009】ORDER BY id → rowid：线上表 id 主键于 9-20 丢失（新数据 id=NULL），
            # 而 SQLite 中 NULL 排在最前，DESC 下所有 NULL 行被推到末尾 → 最新对话反而读不到
            # （实测 host_001 取到的是 9-20 的行，实际最新在 10-09）。rowid 为隐藏自增列未受影响，
            # 与 get_all_context 的既有修法一致。
            rows = cur.execute("SELECT role, content, username, COALESCE(kind,'chat') FROM user_chat_history WHERE uid=? ORDER BY rowid DESC", (uid,)).fetchall()
            conn.close()
            if uid == "host_001":
                max_rows = 12
            else:
                max_rows = 6
            rows = rows[:max_rows]
            rows.reverse()
            history = [{"role": r[0], "content": r[1], "username": r[2], "kind": (r[3] if len(r) > 3 else "chat")} for r in rows]
            return history
        history = _db_execute_with_retry(op)
        return jsonify({"code": 0, "history": history})
    except Exception as e:
        print(f"[get_chat异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "数据库读取失败"}), 500
@app.route("/add_chat", methods=["POST"])
def add_chat():
    try:
        data = request.get_json()
        uid = data.get("uid")
        username = data.get("username")
        user_msg = data.get("user_msg")
        ai_msg = data.get("ai_msg")
        summary = data.get("summary", "")
        kind = str(data.get("kind", "chat") or "chat")
        if not all([uid, username, user_msg, ai_msg]):
            return jsonify({"code": -1, "msg": "参数不全"})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("INSERT INTO user_chat_history(uid,username,role,content,kind) VALUES (?,?,?,?,?)",
                        (uid, username, "user", user_msg, kind))
            cur.execute("INSERT INTO user_chat_history(uid,username,role,content,kind) VALUES (?,?,?,?,?)",
                        (uid, username, "assistant", ai_msg, kind))
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
        # add_chat自带uid(name_xxx)，直接传入
        # 【修复20261009·0'】touch_active：主动轮（欢迎/接话）写历史，但**不得**刷新观众侧"最后活跃时间"。
        # 依据：凯自己开口若刷新 last_active_ts，会让 §4「回归触发（间隔≥阈值）」与 days_gap 好感话术
        #      被凯自己的招呼清零（第 3 步打招呼漏斗的硬前置）。默认 True = 与改造前逐字节一致。
        if bool(data.get("touch_active", True)):
            update_user_last_active(uid)
        return jsonify({"code": 0, "msg": "对话保存成功"})
    except Exception as e:
        print(f"[add_chat异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "写入失败"}), 500
@app.route("/clear_user_history", methods=["POST"])
def clear_user_history():
    try:
        data = request.get_json()
        uid = data.get("uid")
        if not uid:
            return jsonify({"code": -1})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("DELETE FROM user_chat_history WHERE uid=?", (uid,))
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[clear_user_history异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "操作失败"}), 500
# ═══════════════════════════════════════════════════════════════════════
# 【模块】摘要与好感API
# 说明：user_summary / user_affection 表读写：kai EP2归档与好感评估的落库点
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

@app.route("/get_user_summary", methods=["GET"])
def get_user_summary():
    try:
        uid = request.args.get("uid")
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid"})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("SELECT user_name, summary_content, update_time, token_est FROM user_summary WHERE uid=?", (uid,))
            row = cur.fetchone()
            conn.close()
            if row is None:
                return ("", 0)
            return (row[1], row[3])
        sum_cont, tok = _db_execute_with_retry(op)
        return jsonify({
            "code": 0,
            "summary_content": sum_cont,
            "token_est": tok
        })
    except Exception as e:
        print(f"[get_user_summary异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500
@app.route("/set_user_summary", methods=["POST"])
def set_user_summary():
    try:
        data = request.get_json()
        uid = data.get("uid")
        username = data.get("username", "")
        summary_content = data.get("summary_content", "")
        token_est = data.get("token_est", 0)
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid"})
        # 同步写入数据库（避免异步入队后写入失败导致kai误判归档成功）
        _do_set_user_summary(uid, username, summary_content, token_est)
        return jsonify({"code": 0, "msg": "摘要写入成功"})
    except Exception as e:
        print(f"[set_user_summary异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "写入失败"}), 500
# ===== 【第3步·打招呼内容层】今日欢迎记录（welcome_log 表）=====
@app.route("/welcome_today", methods=["GET"])
def welcome_today():
    """查该 uid 今日欢迎状态 + 今日欢迎总数。日口径=本地日期(YYYY-MM-DD)。
    kai.py _welcome_today_state 对接：返回 welcomed/today_count。"""
    try:
        uid = request.args.get("uid")
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid"})
        day = datetime.now().strftime("%Y-%m-%d")
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("SELECT ts FROM welcome_log WHERE uid=? AND day=?", (uid, day))
            welcomed_row = cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM welcome_log WHERE day=?", (day,))
            cnt = cur.fetchone()[0]
            conn.close()
            return welcomed_row is not None, cnt
        welcomed, cnt = _db_execute_with_retry(op)
        return jsonify({"code": 0, "welcomed": welcomed, "today_count": cnt})
    except Exception as e:
        print(f"[welcome_today异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500
@app.route("/welcome_mark", methods=["POST"])
def welcome_mark():
    """标记该 uid 今日已欢迎（当日唯一；重复标记幂等覆盖）。kai.py _welcome_mark 对接。"""
    try:
        data = request.get_json(silent=True) or {}
        uid = data.get("uid")
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid"})
        day = datetime.now().strftime("%Y-%m-%d")
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("INSERT OR REPLACE INTO welcome_log (uid, day, ts) VALUES (?,?,?)",
                        (uid, day, time.time()))
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
        return jsonify({"code": 0, "msg": "已标记"})
    except Exception as e:
        print(f"[welcome_mark异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "写入失败"}), 500
# ===== 【批C·小世界】设定库 + 日常状态（2026-10-10）=====
@app.route("/world_setting", methods=["GET"])
def world_setting():
    """读设定库。kind 可选：llm（默认，只喂影响输出的）/ action（纯动作，本批只存不用）/ all。"""
    try:
        kind = str(request.args.get("kind") or "llm")
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            if kind == "all":
                rows = cur.execute("SELECT key, content, kind, need_doc FROM kai_world_setting").fetchall()
            else:
                rows = cur.execute("SELECT key, content, kind, need_doc FROM kai_world_setting WHERE kind=?",
                                   (kind,)).fetchall()
            conn.close()
            return [{"key": r[0], "content": r[1], "kind": r[2], "need_doc": bool(r[3])} for r in rows]
        return jsonify({"code": 0, "items": _db_execute_with_retry(op)})
    except Exception as e:
        print(f"[world_setting异常]{e}")
        return jsonify({"code": -1, "msg": "读取失败"}), 500


@app.route("/world_setting_set", methods=["POST"])
def world_setting_set():
    """写设定条目（覆盖写）。data: {key, content, kind, need_doc}"""
    try:
        d = request.get_json() or {}
        key = str(d.get("key") or "").strip()
        if not key:
            return jsonify({"code": -1, "msg": "缺少key"})
        kind = str(d.get("kind") or "llm")
        content = str(d.get("content") or "")
        need_doc = 1 if d.get("need_doc") else 0
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            # 先取旧值（审计 before；不存在则为 None）
            cur.execute("SELECT content, kind, need_doc FROM kai_world_setting WHERE key=?", (key,))
            _old = cur.fetchone()
            conn.execute("INSERT OR REPLACE INTO kai_world_setting (key, content, kind, need_doc, updated_at)"
                         " VALUES (?,?,?,?,?)",
                         (key, content, kind, need_doc, time.time()))
            conn.commit()
            conn.close()
            return _old
        _old = _db_execute_with_retry(op)
        # 【审计】兜底日志：谁在何时把哪条设定改成了什么（值没变则不记）
        audit_log.audit(
            "world_setting_set", key,
            before=({"content": _old[0], "kind": _old[1], "need_doc": bool(_old[2])} if _old else None),
            after={"content": content, "kind": kind, "need_doc": bool(need_doc)},
            source=str(d.get("source") or "api"))
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[world_setting_set异常]{e}")
        return jsonify({"code": -1, "msg": "写入失败"}), 500


@app.route("/world_seed", methods=["POST"])
def world_seed():
    """写入小世界设定的**内置骨架**（首次初始化 / 补齐缺失 key）。
    说明：内容由请求体传入（平台侧带骨架），server 只负责落库，避免两处维护同一份文案。"""
    try:
        d = request.get_json() or {}
        items = d.get("items") or []
        if not isinstance(items, list):
            return jsonify({"code": -1, "msg": "items 必须是数组"})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            n = 0
            for it in items:
                k = str((it or {}).get("key") or "").strip()
                if not k:
                    continue
                # 只补**不存在**的 key：不覆盖已灌入的正式内容
                cur.execute("SELECT 1 FROM kai_world_setting WHERE key=?", (k,))
                if cur.fetchone():
                    continue
                cur.execute("INSERT OR REPLACE INTO kai_world_setting (key, content, kind, need_doc, updated_at)"
                            " VALUES (?,?,?,?,?)",
                            (k, str(it.get("content") or ""), str(it.get("kind") or "llm"),
                             1 if it.get("need_doc") else 0, time.time()))
                n += 1
            conn.commit()
            conn.close()
            return n
        n = _db_execute_with_retry(op)
        return jsonify({"code": 0, "inserted": n})
    except Exception as e:
        print(f"[world_seed异常]{e}")
        return jsonify({"code": -1, "msg": "写入失败"}), 500


@app.route("/world_state", methods=["GET", "POST"])
def world_state():
    """读/写"楷此刻在干嘛"（单行）。GET 返回当前；POST {activity, detail, energy} 覆盖写。"""
    try:
        if request.method == "POST":
            d = request.get_json() or {}
            _act = str(d.get("activity") or "瘫着")
            _det = str(d.get("detail") or "")
            _en = float(d.get("energy", 1.0))
            def op():
                conn = sqlite3.connect(DB_FILE, timeout=2.0)
                cur = conn.cursor()
                cur.execute("SELECT activity, detail, energy FROM kai_world_state WHERE id=1")
                _old = cur.fetchone()
                conn.execute("INSERT OR REPLACE INTO kai_world_state (id, activity, detail, energy, updated_at)"
                             " VALUES (1,?,?,?,?)",
                             (_act, _det, _en, time.time()))
                conn.commit()
                conn.close()
                return _old
            _old = _db_execute_with_retry(op)
            # 【审计】状态变更（值没变不记）
            audit_log.audit("world_state_set", _act,
                            before=({"activity": _old[0], "detail": _old[1], "energy": _old[2]} if _old else None),
                            after={"activity": _act, "detail": _det, "energy": _en},
                            source=str(d.get("source") or "api"))
            return jsonify({"code": 0})
        def op2():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            row = conn.execute("SELECT activity, detail, energy, updated_at FROM kai_world_state WHERE id=1").fetchone()
            conn.close()
            return row or ("瘫着", "", 1.0, 0.0)
        r = _db_execute_with_retry(op2)
        return jsonify({"code": 0, "activity": r[0], "detail": r[1],
                        "energy": float(r[2] or 1.0), "updated_at": float(r[3] or 0.0)})
    except Exception as e:
        print(f"[world_state异常]{e}")
        return jsonify({"code": -1, "msg": "失败"}), 500


# ===== 【批C·梗库一期】识别与记录（2026-10-10）=====
@app.route("/meme_list", methods=["GET"])
def meme_list():
    """读梗库（默认只返回 active）。include_retired=1 可含已退休（追溯用）。"""
    try:
        inc = str(request.args.get("include_retired") or "0") == "1"
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            q = ("SELECT id, text, aliases, gloss, source_type, trend_score, first_seen, last_seen,"
                 " status, usage_count, last_used FROM kai_meme")
            if not inc:
                q += " WHERE status='active'"
            rows = cur.execute(q).fetchall()
            conn.close()
            return [{"id": r[0], "text": r[1], "aliases": r[2], "gloss": r[3],
                     "source_type": r[4], "trend_score": r[5], "first_seen": r[6],
                     "last_seen": r[7], "status": r[8], "usage_count": r[9], "last_used": r[10]}
                    for r in rows]
        return jsonify({"code": 0, "items": _db_execute_with_retry(op)})
    except Exception as e:
        print(f"[meme_list异常]{e}")
        return jsonify({"code": -1, "msg": "读取失败"}), 500


@app.route("/meme_upsert", methods=["POST"])
def meme_upsert():
    """新增/更新一条梗（按 text 去重）。data: {text, aliases, gloss, source_type, trend_score}"""
    try:
        d = request.get_json() or {}
        text = str(d.get("text") or "").strip()
        if not text:
            return jsonify({"code": -1, "msg": "缺少text"})
        now = time.time()
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("SELECT id, aliases, gloss, source_type, trend_score, status FROM kai_meme WHERE text=?", (text,))
            row = cur.fetchone()
            if row:
                cur.execute("UPDATE kai_meme SET aliases=COALESCE(NULLIF(?,''),aliases),"
                            " gloss=COALESCE(NULLIF(?,''),gloss), source_type=?,"
                            " trend_score=?, last_seen=?, status='active' WHERE id=?",
                            (str(d.get("aliases") or ""), str(d.get("gloss") or ""),
                             str(d.get("source_type") or "observed"), float(d.get("trend_score", 0) or 0),
                             now, row[0]))
            else:
                cur.execute("INSERT INTO kai_meme (text, aliases, gloss, source_type, trend_score,"
                            " first_seen, last_seen, status) VALUES (?,?,?,?,?,?,?, 'active')",
                            (text, str(d.get("aliases") or ""), str(d.get("gloss") or ""),
                             str(d.get("source_type") or "observed"), float(d.get("trend_score", 0) or 0),
                             now, now))
            conn.commit()
            conn.close()
            return row
        _old = _db_execute_with_retry(op)
        # 【审计】导入/更新梗；gloss 只记字数（隔离红线：主观释义不扩散到日志）
        def _mv(r):
            return {"aliases": r[1], "gloss_chars": len(str(r[2] or "")),
                    "source_type": r[3], "trend_score": r[4], "status": r[5]}
        audit_log.audit("meme_upsert", text,
                        before=(_mv(_old) if _old else None),
                        after={"aliases": str(d.get("aliases") or ""),
                               "gloss_chars": len(str(d.get("gloss") or "")),
                               "source_type": str(d.get("source_type") or "observed"),
                               "trend_score": float(d.get("trend_score", 0) or 0),
                               "status": "active"},
                        source=str(d.get("source") or "api"))
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[meme_upsert异常]{e}")
        return jsonify({"code": -1, "msg": "写入失败"}), 500


@app.route("/meme_hit", methods=["POST"])
def meme_hit():
    """记录一次命中（**一期核心产出**：只记录，不注入）。
    data: {meme_text, matched_alias, hit_type(known|observed), uid, username, danmu, context}
    说明：这是最高频写入（每条含梗弹幕一次）。命中同时刷新 last_seen（生命周期数据来源）。
    """
    try:
        d = request.get_json() or {}
        mt = str(d.get("meme_text") or "").strip()
        now = time.time()
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("INSERT INTO kai_meme_log (meme_text, matched_alias, hit_type, uid, username,"
                        " danmu, context, ts) VALUES (?,?,?,?,?,?,?,?)",
                        (mt, str(d.get("matched_alias") or ""), str(d.get("hit_type") or "known"),
                         str(d.get("uid") or ""), str(d.get("username") or ""),
                         str(d.get("danmu") or "")[:200], str(d.get("context") or "")[:300], now))
            if mt:
                cur.execute("UPDATE kai_meme SET last_seen=?, trend_score=trend_score+1"
                            " WHERE text=? AND status='active'", (now, mt))
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
        # 【审计】命中（高频：可用 KAI_AUDIT_HIT_ENABLED 单独关闭；值没变判定不适用）
        try:
            audit_log.audit("meme_hit", mt,
                            after={"matched_alias": str(d.get("matched_alias") or ""),
                                   "hit_type": str(d.get("hit_type") or "known"),
                                   "uid": str(d.get("uid") or ""),
                                   "username": str(d.get("username") or "")},
                            source="auto")
        except Exception:
            pass
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[meme_hit异常]{e}")
        return jsonify({"code": -1, "msg": "写入失败"}), 500


@app.route("/meme_decay", methods=["POST"])
def meme_decay():
    """生命周期衰减：连续 N 天未出现 → 标记 retired（**不删除**，查询排除）。
    data: {days: 30}  返回 {retired: n}
    """
    try:
        d = request.get_json() or {}
        days = float(d.get("days", 30) or 30)
        cutoff = time.time() - days * 86400
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("UPDATE kai_meme SET status='retired'"
                        " WHERE status='active' AND last_seen > 0 AND last_seen < ?", (cutoff,))
            n = cur.rowcount
            conn.commit()
            conn.close()
            return n
        n = _db_execute_with_retry(op)
        # 【审计】生命周期衰减（来源=auto：由 EP2 或人工触发）
        audit_log.audit("meme_decay", "days=%s" % days, before=None,
                        after={"retired": n, "days": days}, source="auto")
        return jsonify({"code": 0, "retired": n})
    except Exception as e:
        print(f"[meme_decay异常]{e}")
        return jsonify({"code": -1, "msg": "失败"}), 500


@app.route("/meme_stats", methods=["GET"])
def meme_stats():
    """一期观测：命中统计（供决定是否做二、三期）。"""
    try:
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            total = cur.execute("SELECT COUNT(*) FROM kai_meme_log").fetchone()[0]
            known = cur.execute("SELECT COUNT(*) FROM kai_meme WHERE status='active'").fetchone()[0]
            top = cur.execute("SELECT meme_text, COUNT(*) c FROM kai_meme_log"
                              " GROUP BY meme_text ORDER BY c DESC LIMIT 20").fetchall()
            conn.close()
            return total, known, top
        total, known, top = _db_execute_with_retry(op)
        return jsonify({"code": 0, "hit_total": total, "active_memes": known,
                        "top": [{"meme": t[0], "hits": t[1]} for t in top]})
    except Exception as e:
        print(f"[meme_stats异常]{e}")
        return jsonify({"code": -1, "msg": "失败"}), 500


# ===== 【批A·看法层】kai_user_opinion 读写（2026-10-10）=====
# 边界：看法是"对真人的主观评价"——本接口只服务 kai.py 的欢迎路径内部分档，
#       **不对外开放、不并入 /api/kai_debug、不写日志正文**。
@app.route("/get_user_opinion", methods=["GET"])
def get_user_opinion():
    """读该 uid 的看法（覆盖写语义，最多一行）。无记录返回 opinion="" 。"""
    try:
        uid = request.args.get("uid")
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid"})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            row = cur.execute(
                "SELECT opinion, updated_at FROM kai_user_opinion WHERE uid=?", (uid,)).fetchone()
            conn.close()
            if not row:
                return "", 0.0
            return (row[0] or ""), float(row[1] or 0.0)
        opinion, ts = _db_execute_with_retry(op)
        return jsonify({"code": 0, "opinion": opinion, "updated_at": ts})
    except Exception as e:
        print(f"[get_user_opinion异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500


@app.route("/set_user_opinion", methods=["POST"])
def set_user_opinion():
    """覆盖写该 uid 的看法（不追加）。空文本视为清空。"""
    try:
        data = request.get_json() or {}
        uid = data.get("uid")
        opinion = str(data.get("opinion", "") or "").strip()
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid"})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("INSERT OR REPLACE INTO kai_user_opinion (uid, opinion, updated_at) VALUES (?,?,?)",
                        (uid, opinion, time.time()))
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
        return jsonify({"code": 0, "msg": "看法已更新", "chars": len(opinion)})
    except Exception as e:
        print(f"[set_user_opinion异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "写入失败"}), 500


@app.route("/delete_user_opinion", methods=["POST"])
def delete_user_opinion():
    """删除该 uid 的看法（可选用途：撤回/纠错）。"""
    try:
        data = request.get_json() or {}
        uid = data.get("uid")
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid"})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("DELETE FROM kai_user_opinion WHERE uid=?", (uid,))
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
        return jsonify({"code": 0, "msg": "已删除"})
    except Exception as e:
        print(f"[delete_user_opinion异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "删除失败"}), 500
@app.route("/get_affection", methods=["GET"])
def get_affection():
    try:
        uid = request.args.get("uid")
        if not uid:
            return jsonify({"code": -1})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("SELECT affection_score FROM user_affection WHERE uid=?", (uid,))
            row = cur.fetchone()
            conn.close()
            if row is None:
                return 500
            return row[0]
        score = _db_execute_with_retry(op)
        return jsonify({"code": 0, "score": score})
    except Exception as e:
        print(f"[get_affection异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500
@app.route("/set_affection", methods=["POST"])
def set_affection():
    try:
        data = request.get_json()
        uid = data.get("uid")
        delta = int(data.get("delta", 0))
        if not uid:
            return jsonify({"code": -1})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("SELECT affection_score FROM user_affection WHERE uid=?", (uid,))
            row = cur.fetchone()
            if row is None:
                old = 500
            else:
                old = row[0]
            new_score = max(0, min(1000, old + delta))
            now_ts = time.time()
            cur.execute('''
            INSERT OR REPLACE INTO user_affection (uid, affection_score, update_ts)
            VALUES (?,?,?)
            ''', (uid, new_score, now_ts))
            conn.commit()
            conn.close()
            return new_score
        new_sc = _db_execute_with_retry(op)
        real = round(new_sc / 10, 1)
        return jsonify({"code": 0, "new_score": new_sc, "real_score": real})
    except Exception as e:
        print(f"[set_affection异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "更新失败"}), 500
# ═══════════════════════════════════════════════════════════════════════
# 【模块】缓冲与上下文API
# 说明：全局对话缓冲(关键词对话)/普通弹幕缓冲/合并上下文(get_all_context: 摘要+好感+活跃+全局缓冲)
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

@app.route("/append_global_chat", methods=["POST"])
def append_global_chat():
    try:
        data = request.get_json()
        # 【修复20261009】说话人键名**双收**：本端点的公开契约是 `username`（被动链路 save_one_round 就这么发），
        # 但 process_soliloquy 历史上发的是 `role_user` → 取不到 → 独白在共享上下文里**说话人为空**。
        # 新调用方用 username；老调用方（含未重启的 kai）仍传 role_user 也能取到，避免"改名即断"。
        username = data.get("username") or data.get("role_user") or ""
        user_msg = data.get("user_msg", "")
        ai_msg = data.get("ai_msg", "")
        item = {
            "role_user": username,
            "user_msg": user_msg,
            "ai_msg": ai_msg
        }
        global global_chat_buffer
        global_chat_buffer.append(item)
        while len(global_chat_buffer) > GLOBAL_CHAT_BUFFER_MAX:
            global_chat_buffer.pop(0)
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[append_global_chat异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "处理异常"}), 500
@app.route("/get_normal_chat", methods=["GET"])
def get_normal_chat():
    """读取普通弹幕缓冲区（纯内存，重启即清；仅供楷感知直播间氛围，不入记忆链路）
    只返回最近15分钟内的弹幕"""
    try:
        global normal_danmu_buffer
        now = time.time()
        # 【可调节】普通弹幕时间窗口：900秒=15分钟，以后改时间改这里
        recent = [item for item in normal_danmu_buffer if now - item.get("ts", 0) < 900]
        return jsonify({"code": 0, "history": recent})
    except Exception as e:
        print(f"[get_normal_chat异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "处理异常"}), 500
@app.route("/get_global_chat", methods=["GET"])
def get_global_chat():
    """返回公共会话缓冲（每个 item 最多两条：说话人一条 + 楷一条）。

    【修复20261009】原先**无条件**产出两条，导致独白在共享上下文里变成「：<独白>」+「楷：<独白>」
    —— 一条无名、且与另一条完全重复（挤占 GLOBAL_CHAT_BUFFER_MAX=5 的公共上下文）。

    判据放在**语义**上，不依赖"说话人为空"这类副作用（第一版就是这么被自己的另一半修复抵消的）：
      · 用户侧只在「说话人非空 **且** 说话人不是楷自己」时产出
        —— 楷的独白没有观众侧，故只留「楷：<独白>」一条（key 名修复后说话人会正确变成"楷"）
      · 正常被动轮（说话人=水友名）→ 照旧两条；即使两侧恰好同文（水友「嗯」/楷「嗯」）也**不删**，
        因为那两条的语义不同（谁说的重要）
      · 说话人缺失但用户侧内容独立 → 视为**不可信**，不喂给模型（宁缺勿给无归属行）
    """
    try:
        global global_chat_buffer
        out_list = []
        for it in global_chat_buffer:
            _who = str(it.get("role_user") or "")
            _u = str(it.get("user_msg") or "")
            _a = str(it.get("ai_msg") or "")
            if _u and _who not in ("", "楷"):
                out_list.append({"role": _who, "content": _u})
            if _a:
                out_list.append({"role": "楷", "content": _a})
        return jsonify({"code": 0, "history": out_list})
    except Exception as e:
        print(f"[get_global_chat异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "处理异常"}), 500
@app.route("/get_all_context", methods=["GET"])
def get_all_context():
    try:
        uid = request.args.get("uid")
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid参数"})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("SELECT summary_content FROM user_summary WHERE uid=?", (uid,))
            sum_row = cur.fetchone()
            summary = sum_row[0] if sum_row else ""
            cur.execute("SELECT affection_score FROM user_affection WHERE uid=?", (uid,))
            aff_row = cur.fetchone()
            affection = aff_row[0] if aff_row else 500
            cur.execute("SELECT last_active_ts, user_name FROM user_summary WHERE uid=?", (uid,))
            act_row = cur.fetchone()
            last_active_ts = act_row[0] if (act_row and act_row[0]) else 0
            cur_username = (act_row[1] if act_row else "") or ""
            # 【批B·舒适圈】该用户累计发言数（熟悉度的真实依据；一次 COUNT，不增加往返）
            try:
                _it_row = cur.execute(
                    "SELECT COUNT(*) FROM messages WHERE username=? AND type='danmu'",
                    (cur_username,)).fetchone() if cur_username else None
                interactions = int((_it_row or [0])[0] or 0)
            except Exception:
                interactions = 0
            cur.execute(
                # 【修复20261008】ORDER BY id → rowid：线上表id主键于9-20丢失(新数据id=NULL)，
                # 导致公共聊天永远读不到最新数据；rowid为隐藏自增列未受影响，改用它排序
                "SELECT type, username, content FROM messages "
                "WHERE (? = '' OR username != ?) "
                "ORDER BY rowid DESC LIMIT 10",
                (cur_username, cur_username)
            )
            rows = cur.fetchall()
            # 【修复20261009】补该用户自己的对话历史：原本只返回 global_chat（全房间公共流），
            # 导致 kai.py 的 history=data.get("history",[]) 恒为空表、生成层看不到该用户本轮上下文。
            # 取法与 /get_chat 完全一致（同一张表、同一数量规则：host_001 取 12 行，其余 6 行），
            # 排序用 rowid（id 主键已丢失），返回时翻转为时间正序。
            # 注意：原码的 conn.close() 在本行上方，必须把 history 查询插在 close 之前，
            #       否则会在已关闭的连接上查询而使整个接口 500（初版即因此踩坑）。
            hist_uid = uid
            hist_rows = cur.execute(
                "SELECT role, content, username, COALESCE(kind,'chat') FROM user_chat_history WHERE uid=? ORDER BY rowid DESC",
                (hist_uid,)
            ).fetchall()
            hist_max = 12 if hist_uid == "host_001" else 6
            hist_rows = hist_rows[:hist_max]
            hist_rows.reverse()
            history = [{"role": r[0], "content": r[1], "username": r[2], "kind": (r[3] if len(r) > 3 else "chat")} for r in hist_rows]
            conn.close()
            public_chat = []
            for mtype, mun, mcontent in reversed(rows):
                if not mcontent:
                    continue
                if mtype == "ai_reply":
                    role = "楷"
                elif mtype == "soliloquy":
                    role = "楷·独白"
                elif mtype == "gift":
                    role = mun + "(礼物)"
                else:
                    role = mun or "观众"
                public_chat.append({"role": role, "content": mcontent})
            return summary, affection, last_active_ts, public_chat, history, interactions
        summary, affection, last_active_ts, public_chat, history, interactions = _db_execute_with_retry(op)
        res = {
            "uid": uid,
            "summary_content": summary,
            "affection_score": affection,
            "last_active_ts": last_active_ts,
            "interactions": interactions,
            "global_chat": public_chat,
            "history": history
        }
        return jsonify({"code": 0, "data": res})
    except Exception as e:
        print(f"[get_all_context异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "处理异常"}), 500
# ═══════════════════════════════════════════════════════════════════════
# 【模块】情绪API
# 说明：global_mood 表：全局情绪XY读写(仅存最新一条)
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

@app.route("/get_global_mood", methods=["GET"])
def get_global_mood():
    try:
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("SELECT x, y FROM global_mood WHERE id=1")
            row = cur.fetchone()
            conn.close()
            if row is None:
                return 0.0, 0.0
            return row[0], row[1]
        x, y = _db_execute_with_retry(op)
        return jsonify({"code": 0, "x": x, "y": y})
    except Exception as e:
        print(f"[get_global_mood异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500

@app.route("/set_global_mood", methods=["POST"])
def set_global_mood():
    try:
        data = request.get_json()
        x = float(data.get("x", 0.0))
        y = float(data.get("y", 0.0))
        x = max(-1.0, min(1.0, x))
        y = max(-1.0, min(1.0, y))
        now_ts = time.time()
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("INSERT OR REPLACE INTO global_mood(id, x, y, update_ts) VALUES (1,?,?,?)", (x, y, now_ts))
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
        return jsonify({"code": 0, "x": x, "y": y})
    except Exception as e:
        print(f"[set_global_mood异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "写入失败"}), 500

# ═══════════════════════════════════════════════════════════════════════
# 【模块】扫描与待办API
# 说明：全用户uid列表/待归档消息统计(开机补偿扫描用)
# 归属：数据层
# ═══════════════════════════════════════════════════════════════════════

@app.route("/list_user_uids", methods=["GET"])
def list_user_uids():
    """返回所有有过原始对话的uid及其最后活跃时间(秒)，供开机补偿扫描/F12全量刷盘/清理不活跃uid"""
    try:
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT DISTINCT h.uid, COALESCE(s.last_active_ts,0) FROM user_chat_history h "
                "LEFT JOIN user_summary s ON h.uid = s.uid"
            ).fetchall()
            conn.close()
            return [{"uid": r[0], "last_active_ts": r[1] or 0} for r in rows]
        users = _db_execute_with_retry(op)
        return jsonify({"code": 0, "users": users})
    except Exception as e:
        print(f"[list_user_uids异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500

@app.route("/get_pending_messages", methods=["GET"])
def get_pending_messages():
    """返回该用户自上次摘要归档(update_time)之后的新增原始对话，count为增量条数"""
    try:
        uid = request.args.get("uid")
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid"})
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            rows = cur.execute(
                # 【修复20261009】统一时间口径 + 修正排序：
                #   1) create_time 是本地时间字符串（datetime('now','localtime')），
                #      update_time 是 UTC 秒整数（int(time.time())），两者直接比较口径不同。
                #      现把 create_time 用 'utc' 转回 epoch 秒，与 update_time 同为绝对时间再比较，消除时区/格式歧义。
                #   2) ORDER BY id ASC → create_time ASC, rowid ASC：同样因 id 主键丢失而失效；
                #      增量归档必须严格按时间先后取，否则摘要内容失真。
                "SELECT role, content, username, COALESCE(kind,'chat') FROM user_chat_history WHERE uid=? "
                "AND CAST(strftime('%s', create_time, 'utc') AS INTEGER) > COALESCE((SELECT update_time FROM user_summary WHERE uid=?),0) "
                "ORDER BY create_time ASC, rowid ASC",
                (uid, uid)
            ).fetchall()
            conn.close()
            history = [{"role": r[0], "content": r[1], "username": r[2], "kind": (r[3] if len(r) > 3 else "chat")} for r in rows]
            return history
        history = _db_execute_with_retry(op)
        return jsonify({"code": 0, "count": len(history), "history": history})
    except Exception as e:
        print(f"[get_pending_messages异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500

# ═══════════════════════════════════════════════════════════════════════
# 【模块】目标2 · 待跟进事件 API（2026-10-09 方案A 重建）
# 说明：pending_followups 表读写，契约与 kai.py 侧既有调用完全一致
# 归属：数据层｜EP2抽取落库 + EP1到点注入 + 摘要侧状态查询
# ═══════════════════════════════════════════════════════════════════════

@app.route("/followup_add", methods=["POST"])
def followup_add():
    """写入待跟进事件；按 (uid,event_text) 去重。
    in : {"uid":..., "events":[{"event_text","due_ts","weight"}, ...]}
    out: {"code":0, "added":<新增条数>}"""
    try:
        data = request.get_json(silent=True) or {}
        uid = data.get("uid")
        events = data.get("events") or []
        if not uid or not isinstance(events, list):
            return jsonify({"code": -1, "msg": "参数不全"})
        now = time.time()
        added = 0
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=3.0)
            cur = conn.cursor()
            n = 0
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                et = (ev.get("event_text") or "").strip()[:60]
                try:
                    due = float(ev.get("due_ts") or 0)
                except Exception:
                    continue
                if not et or due <= 0:
                    continue
                try:
                    w = float(ev.get("weight", 1.0))
                except Exception:
                    w = 1.0
                cur.execute(
                    "INSERT OR IGNORE INTO pending_followups(uid,event_text,due_ts,weight,status,try_count,last_try_ts,create_ts) "
                    "VALUES(?,?,?,?,'pending',0,0,?)", (uid, et, due, w, now))
                if cur.rowcount and cur.rowcount > 0:
                    n += 1
            conn.commit()
            conn.close()
            return n
        added = _db_execute_with_retry(op)
        return jsonify({"code": 0, "added": added})
    except Exception as e:
        print(f"[followup_add异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "写入失败"}), 500


@app.route("/followup_due", methods=["GET"])
def followup_due():
    """取该 uid 所有未终结(status != done/expired)的待跟进事件。
    out: {"code":0,"items":[{id,event_text,due_ts,weight,status,try_count,last_try_ts,create_ts}...]}
    排序：weight DESC, due_ts ASC（与 kai.py 侧注释一致）。
    注意：pending 也一并返回 —— 摘要侧要靠它判断"哪些计划条目仍在跟进、日期要保留"。"""
    try:
        uid = request.args.get("uid")
        if not uid:
            return jsonify({"code": -1, "msg": "缺少uid"})
        try:
            limit = max(1, min(50, int(request.args.get("limit", 20))))
        except Exception:
            limit = 20
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT uid,event_text,due_ts,weight,status,try_count,last_try_ts,create_ts,id "
                "FROM pending_followups WHERE uid=? AND status NOT IN ('done','expired') "
                "ORDER BY weight DESC, due_ts ASC LIMIT ?", (uid, limit)).fetchall()
            conn.close()
            return rows
        rows = _db_execute_with_retry(op)
        items = [{"uid": r[0], "event_text": r[1], "due_ts": r[2], "weight": r[3], "status": r[4],
                  "try_count": r[5], "last_try_ts": r[6], "create_ts": r[7], "id": r[8]} for r in rows]
        return jsonify({"code": 0, "items": items})
    except Exception as e:
        print(f"[followup_due异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500


@app.route("/followup_mark", methods=["POST"])
def followup_mark():
    """更新单条事件状态。
    in : {"id":..., "status":"pending|trying|done|expired", "inc_try":bool}
    out: {"code":0, "updated":<影响行数>}"""
    try:
        data = request.get_json(silent=True) or {}
        fid = data.get("id")
        status = data.get("status")
        if fid is None or status not in ("pending", "trying", "done", "expired"):
            return jsonify({"code": -1, "msg": "参数不全"})
        inc = bool(data.get("inc_try"))
        now = time.time()
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=3.0)
            cur = conn.cursor()
            if inc:
                cur.execute("UPDATE pending_followups SET status=?, try_count=try_count+1, last_try_ts=? WHERE id=?",
                            (status, now, fid))
            else:
                cur.execute("UPDATE pending_followups SET status=? WHERE id=?", (status, fid))
            n = cur.rowcount
            conn.commit()
            conn.close()
            return n
        n = _db_execute_with_retry(op)
        return jsonify({"code": 0, "updated": n})
    except Exception as e:
        print(f"[followup_mark异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "更新失败"}), 500

# ═══════════════════════════════════════════════════════════════════════
# 【模块】ADV主动会话API
# 说明：chat_conv / conv_summary 表读写：楷与主播私聊会话的落库点
# 归属：数据层｜ADV主动会话专用（不进messages公共流、不进向量库）
# ═══════════════════════════════════════════════════════════════════════

# ---- 底层读写函数（route / kai / 测试共用同一逻辑） ----
def _db_conv_add(role, content):
    """chat_conv底层写入：role=kai/host，content=台词"""
    def op():
        conn = sqlite3.connect(DB_FILE, timeout=2.0)
        cur = conn.cursor()
        cur.execute("INSERT INTO chat_conv(role, content) VALUES (?,?)", (role, content))
        conn.commit()
        conn.close()
    _db_execute_with_retry(op)

def _db_conv_recent(n):
    """chat_conv底层读取：最近n条，时间正序"""
    def op():
        conn = sqlite3.connect(DB_FILE, timeout=2.0)
        cur = conn.cursor()
        rows = cur.execute("SELECT role, content FROM chat_conv ORDER BY id DESC LIMIT ?", (n,)).fetchall()
        conn.close()
        rows.reverse()
        return [{"role": r[0], "content": r[1]} for r in rows]
    return _db_execute_with_retry(op)

def _db_conv_count():
    """chat_conv底层计数"""
    def op():
        conn = sqlite3.connect(DB_FILE, timeout=2.0)
        cur = conn.cursor()
        row = cur.execute("SELECT COUNT(*) FROM chat_conv").fetchone()
        conn.close()
        return row[0] if row else 0
    return _db_execute_with_retry(op)

def _db_conv_get_summary():
    """conv_summary底层读取"""
    def op():
        conn = sqlite3.connect(DB_FILE, timeout=2.0)
        cur = conn.cursor()
        row = cur.execute("SELECT summary_content, update_time FROM conv_summary WHERE id=1").fetchone()
        conn.close()
        if row is None:
            return "", 0
        return row[0], row[1]
    return _db_execute_with_retry(op)

def _db_conv_update_summary(summary_content):
    """conv_summary底层写入（覆盖更新）"""
    now_ts = int(time.time())
    def op():
        conn = sqlite3.connect(DB_FILE, timeout=2.0)
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO conv_summary(id, summary_content, update_time) VALUES (1,?,?)",
                    (summary_content, now_ts))
        conn.commit()
        conn.close()
    _db_execute_with_retry(op)

@app.route("/conv_add", methods=["POST"])
def conv_add():
    """写入一条主动会话消息：role=kai/host，content=台词"""
    try:
        data = request.get_json()
        role = data.get("role", "")
        content = data.get("content", "")
        if role not in ("kai", "host") or not content:
            return jsonify({"code": -1, "msg": "参数不全"})
        _db_conv_add(role, content)
        return jsonify({"code": 0, "msg": "会话写入成功"})
    except Exception as e:
        print(f"[conv_add异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "写入失败"}), 500

@app.route("/conv_recent", methods=["GET"])
def conv_recent():
    """读取最近N条主动会话（默认10条，时间正序），供楷生成回复时作为连续上下文"""
    try:
        n = int(request.args.get("n", 10))
        n = max(1, min(50, n))
        history = _db_conv_recent(n)
        return jsonify({"code": 0, "history": history})
    except Exception as e:
        print(f"[conv_recent异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500

@app.route("/conv_count", methods=["GET"])
def conv_count():
    """返回主动会话总条数，供kai判断是否触发摘要更新"""
    try:
        cnt = _db_conv_count()
        return jsonify({"code": 0, "count": cnt})
    except Exception as e:
        print(f"[conv_count异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500

@app.route("/conv_get_summary", methods=["GET"])
def conv_get_summary():
    """读取主动会话长摘要（楷对主播的私聊长期记忆）"""
    try:
        summary, upd = _db_conv_get_summary()
        return jsonify({"code": 0, "summary_content": summary, "update_time": upd})
    except Exception as e:
        print(f"[conv_get_summary异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500

@app.route("/conv_update_summary", methods=["POST"])
def conv_update_summary():
    """写入主动会话长摘要（覆盖更新，只维护一份持续迭代摘要）"""
    try:
        data = request.get_json()
        summary_content = data.get("summary_content", "")
        if not summary_content:
            return jsonify({"code": -1, "msg": "摘要为空"})
        _db_conv_update_summary(summary_content)
        return jsonify({"code": 0, "msg": "摘要写入成功"})
    except Exception as e:
        print(f"[conv_update_summary异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "写入失败"}), 500

# ═══════════════════════════════════════════════════════════════════════
# 【模块】路线C·只追加窗口（2026-10-13）
# 说明：kai.py 进程内 ring 的持久化镜像。三个端点：append（只进）/ recent（重启续读）/ prune（防膨胀）。
# 归属：数据层｜**服务端不做任何窗口策略**（压缩/裁剪/过滤都在 kai.py 侧，保持单一决策点）
# ═══════════════════════════════════════════════════════════════════════

@app.route("/window_append", methods=["POST"])
def window_append():
    """追加一条窗口条目（只进不退）。"""
    try:
        data = request.get_json()
        role = str(data.get("role") or "")
        content = str(data.get("content") or "")
        if role not in ("user", "assistant", "note") or not content:
            return jsonify({"code": -1, "msg": "参数不全"})
        try:
            ts = float(data.get("ts") or time.time())
        except Exception:
            ts = time.time()
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            cur.execute("INSERT INTO window_turns(ts,role,uid,username,kind,content) VALUES (?,?,?,?,?,?)",
                        (ts, role, str(data.get("uid") or ""), str(data.get("username") or ""),
                         str(data.get("kind") or "chat"), content))
            conn.commit()
            conn.close()
        _db_execute_with_retry(op)
        return jsonify({"code": 0})
    except Exception as e:
        print(f"[window_append异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "写入失败"}), 500


@app.route("/window_recent", methods=["GET"])
def window_recent():
    """读最近 N 条窗口条目，**时间正序**返回（重启续读用）。"""
    try:
        try:
            n = max(1, min(200, int(request.args.get("limit", 40))))
        except Exception:
            n = 40
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=2.0)
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT ts,role,uid,username,kind,content FROM window_turns ORDER BY id DESC LIMIT ?",
                (n,)).fetchall()
            conn.close()
            return rows
        rows = _db_execute_with_retry(op) or []
        items = [{"ts": r[0], "role": r[1], "uid": r[2], "username": r[3],
                  "kind": r[4], "content": r[5]} for r in reversed(rows)]
        return jsonify({"code": 0, "items": items, "count": len(items)})
    except Exception as e:
        print(f"[window_recent异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "读取失败"}), 500


@app.route("/window_prune", methods=["POST"])
def window_prune():
    """只保留最近 N 条（防表无限增长）。默认 200。"""
    try:
        data = request.get_json(silent=True) or {}
        try:
            keep = max(10, min(5000, int(data.get("keep", 200))))
        except Exception:
            keep = 200
        def op():
            conn = sqlite3.connect(DB_FILE, timeout=3.0)
            cur = conn.cursor()
            cur.execute("DELETE FROM window_turns WHERE id NOT IN "
                        "(SELECT id FROM window_turns ORDER BY id DESC LIMIT ?)", (keep,))
            n = cur.rowcount
            conn.commit()
            conn.close()
            return n
        n = _db_execute_with_retry(op) or 0
        return jsonify({"code": 0, "deleted": n, "keep": keep})
    except Exception as e:
        print(f"[window_prune异常]{e}")
        traceback.print_exc()
        return jsonify({"code": -1, "msg": "裁剪失败"}), 500

# ═══════════════════════════════════════════════════════════════════════
# 【模块】程序主入口
# 说明：init_db建表后启动Flask(8082)，host=0.0.0.0
# 归属：启动
# ═══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import logging
    # 关闭Flask开发服务器访问日志（每轮询一次刷一条），业务print日志在stdout不受影响
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    init_db()
    app.run(host="0.0.0.0", port=8082, debug=False)
