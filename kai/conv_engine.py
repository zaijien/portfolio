# ═══════════════════════════════════════════════════════════════════════
# 【模块】ADV主动会话引擎 conv_engine.py
# 说明：楷主动找你聊天的全新会话体系（独立于弹幕事件驱动）：
#       - 会话状态机：空闲 / 对话中 / 静音（元指令控制）
#       - 热键控制：F10切换对话模式，F11按住=临时监听（push-to-talk）
#       - VAD常驻监听（webrtcvad）+ sherpa-onnx本地ASR（替换豆包录音识别）
#       - 主动开口（毒舌版）：楷按节奏主动找你说话
#       - 圆场（毒舌版）：你没回应时自己收场，之后自然继续聊
#       - Barge-in打断：你开口说话时楷立刻闭嘴听你说
#       - 元指令识别："先别说话/安静"→静音；"楷/聊会天"→恢复
#       - 会话记忆：chat_conv表（私聊流水）+ conv_summary表（私聊长摘要），
#         独立于公共messages、不进向量库
# 归属：ADV｜由kai.py通过CONV_ENGINE_ENABLED开关加载，全模块增量，不影响弹幕链路
# ═══════════════════════════════════════════════════════════════════════

from public_config import config_value
import os
import re
import time
import json
import wave
import glob
import queue
import random
import threading
import traceback

# ---------- 依赖注入（由kai.py在启动时调用 init(deps) 注入，避免循环import） ----------
_DEPS = {}          # 保存kai.py注入的函数/常量

# ---------- 全局状态（全部读写需加锁） ----------
_conv_lock = threading.Lock()
conv_enabled = False       # 对话模式开关（F10切换）
conv_muted = False         # 静音状态（元指令"先别说话"触发）
conv_ptt_active = False    # 按住式监听是否激活（F11按住）
_conv_last_interact_ts = 0.0    # 上一次主动交互时间戳（主动开口/收到回应都刷新）
_conv_last_speak_ts = 0.0       # 上一次主动开口时间（冷却用）
_conv_waiting_reply = False     # 是否正在等主播回应（超时圆场用）
_conv_wait_start_ts = 0.0       # 开始等待回应的时间戳
_conv_conv_count_cache = 0      # 已写入的会话条数缓存（判断摘要更新用）
_conv_bg_lock = threading.Lock()  # 摘要后台生成互斥（同一时间只跑一个摘要任务）

# ---------- sherpa-onnx ASR 状态 ----------
_asr_recognizer = None     # OnlineRecognizer实例（加载成功才启用）
_asr_available = False     # ASR是否可用（模型加载失败时降级为"不识别"，宁可漏不可错）
_asr_lock = threading.Lock()

# ---------- VAD/录音状态 ----------
_vad = None                # webrtcvad实例
_audio = None              # pyaudio实例
_vad_listen_thread = None  # 常驻监听线程
_vad_stop_flag = threading.Event()  # 线程停止信号
_tts_just_ended_ts = 0.0   # TTS最近一次播放结束的时刻（静默窗口起点）
_prev_tts_busy = False     # 上一帧TTS是否在忙（检测 忙→闲 边沿）

# ═══════════════════════════════════════════════════════════════════════
# 【配置区】ADV主动会话参数（全部可调，改动只需动这里）
# 归属：ADV｜配置
# ═══════════════════════════════════════════════════════════════════════

# ---- 热键（由kai.py keyboard_watch_flush注册） ----
CONV_TOGGLE_HOTKEY = "f10"     # F10：切换对话模式（开=楷会主动找你聊/监听你）
CONV_PTT_HOTKEY = "f11"        # F11：按住=临时监听（说一句就松开，说完自动退出监听）

# ---- 主动开口节奏 ----
_CE_MAX_TTS_QUEUE = 5          # 【闸门】共享 TTS 队列上限（与 kai.MAX_TTS_QUEUE_SIZE 对齐）
_SENT_BY_ADV = {}              # 【闸门】ADV 已入队的 TTS 文本 -> 时间戳（打断时只清这些）
_SENT_LOCK = None              # 延迟初始化（见 _sent_lock()）
CONV_SPEAK_MIN_GAP_SEC = 60    # 距上次交互至少间隔该秒数，楷才会主动开口（防止太频繁）
CONV_SPEAK_COOLDOWN_SEC = 90   # 两次主动开口之间最小间隔（冷却）
CONV_SPEAK_PROB = 0.35         # 冷却过后，每轮检查35%概率主动开口（抽卡防规律感）

# ---- 回应超时（圆场触发） ----
CONV_RESPONSE_TIMEOUT_SEC = 25 # 楷说完话后等主播回应，超过该秒数开始轮询圆场
CONV_SAVE_FACE_PROB = 0.3      # 圆场基础概率（超时后第一轮）
CONV_SAVE_FACE_PROB_GROWTH = 0.15  # 每轮递增（沉默越久越倾向圆场，长时间不说话必圆场）
CONV_SAVE_FACE_PROB_MAX = 0.85     # 概率封顶（到顶后每轮保持该概率轮询）
CONV_SAVE_FACE_GAP_SEC = 20    # 圆场之后再等该秒数，若仍无回应则本轮结束（等下次冷却后再主动开口）

# ---- ASR纠错（豆包式后置补正） ----
CONV_ASR_CORRECT_ENABLED = True   # 默认开关：True=识别后LLM纠错（修错字/补漏字，长句会额外加延迟）；False=关闭，直接用sherpa原文
CONV_ASR_CORRECT_MIN_LEN = 3      # 低于该长度不纠错（短指令/语气词直接放行）
_asr_correct_enabled = CONV_ASR_CORRECT_ENABLED  # 运行时状态（一体化平台可点击切换，无需重启）

# ---- VAD监听参数 ----
VAD_SAMPLE_RATE = 16000        # 录音采样率（与ASR一致）
VAD_FRAME_MS = 30               # VAD帧长（30ms一帧，webrtcvad要求10/20/30ms）
VAD_MODE = 3                    # webrtcvad灵敏度：0最宽松~3最严格（拉到最高档3，只响应明确人声，过滤耳机麦漏音/杂音）
VAD_SPEECH_HITS = 0             # 判定阈值：0=第一帧语音即触发录音（开头不吞字；误触发已由VAD_MODE=3+TTS忙忽略+静默窗口三重保险兜住）
VAD_SILENCE_HITS = 20           # 连续N帧判定"说完了"（静音600ms收尾；防说话中途停顿>300ms被截断成半句）
VAD_MAX_RECORD_SEC = 15         # 单次录音上限15秒（防无限录）
VAD_RECORD_FILE = os.path.join(os.path.abspath(os.path.dirname(__file__)), "adv_record.wav")
CONV_AFTER_TTS_GUARD_SEC = 2.0   # 楷TTS刚播完的静默窗口：该秒数内VAD检出一律当余响忽略（防漏音余响误触发对话）

# ---- 元指令（规则优先，即时响应；LLM路由作为兜底） ----
MUTE_KEYWORDS = ["先别说话", "别说话", "安静", "闭嘴", "静音", "等等", "等一下",
                 "脸上有人", "先停一下", "你先别吵", "别吵", "收声"]
RESUME_KEYWORDS = ["楷你说句话", "楷说话", "聊会天", "说句话", "跟我聊", "出来说话", "楷在吗", "楷"]
# 注意：RESUME要放在最后匹配，且"楷"单独出现（弹幕/其他语境）不恢复，仅语音场景由LLM兜底

# ---------- 调度循环状态 ----------
_sched_tts_idle_since = None # 楷TTS空闲起点：楷说完话（TTS播完）后开始计时的时刻；圆场以"空闲时长"判定

# ---- 会话上下文 ----
CONV_CONTEXT_MAX = 6           # 生成回复时读取最近N条私聊原文（6条够理解话题，太多会诱导引用历史）
CONV_SUMMARY_TRIGGER = 20      # 每新增20条会话 → 后台增量更新私聊长摘要
CONV_SUMMARY_MAX_TOKENS = 512  # 私聊摘要token上限
CONV_CHAT_MAX_TOKENS = 320     # 主动对话生成max_tokens（深度优先，留足表达空间）
CONV_CHAT_TEMPERATURE = 0.8    # 主动对话温度（毒舌/放飞用，偏高一点）

# ---- 两段式生成（思考决策层 + 台词生成层，2026-09-29 落地） ----
# 决策层：只做三个判断（意图/该不该接旧事/损还是心疼），禁止产出损点素材——这是"循环道具"的根治点。
# 生成层：thinking=disabled（决策层已代劳思考），反而比low更快（实测1.56s vs 2.69s）。
# 延迟实测（Seed 2.0 mini，5次中位）：决策层 medium=4.1s / high=6.1s；生成层 disabled=1.6s。
# 【延迟优化】默认由 medium 降到 low：决策层只做三个判断（不拟稿、不取材），
# low 档判断质量几乎无损，但省掉约2s（注释实测 medium→high 单档差≈2s，反向同理）。
# 若发现判断变浅/接话变生硬，把下面一行改回 "medium" 即可回滚。
CONV_DECISION_EFFORT = "low"          # 决策层思考档位：low（默认，最快）/ medium / high（更深）
CONV_DECISION_MAX_TOKENS = 150        # 决策层token上限（只做判断，150足够）
CONV_DECISION_TEMPERATURE = 0.5       # 决策层温度（低一点，判断稳定）
# ---- 【延迟优化·合并】决策+生成并为一次LLM调用（原为两次串行往返） ----
# 做法：把决策层的"内心三问"作为【不可输出的前置思考指令】直接内联进 REPLY prompt，
# 由生成层一次性带上下文想台词。省掉一次完整LLM往返（≈1.8-2.2s），
# 且内心判断不再需要"先生成再注入"，没有解析失败/内心外泄的风险。
# True=合并（默认，链接口只有 2 次LLM：纠错路由 + 生成）；False=回退原两段式（决策+生成）。
CONV_MERGE_DECISION_GEN = True
CONV_GEN_THINKING = {"type": "disabled"}  # 生成层不再思考（决策层已代劳），实测比low更快
CONV_THINKING = {"type": "enabled", "reasoning_effort": "low"}  # 兜底档位：决策层失败时单次生成用（降级不崩）

# ---- 模型路径（sherpa-onnx中文流式模型，下载后解压到该目录） ----
SHERPA_MODEL_DIR = os.path.join(os.path.abspath(os.path.dirname(__file__)), "sherpa_models")
SHERPA_MODEL_NAME = "sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"

# ═══════════════════════════════════════════════════════════════════════
# 【Prompt区】ADV主动会话全部提示词（用户已审阅确认的毒舌版）
# 归属：ADV｜Prompt
# ═══════════════════════════════════════════════════════════════════════

# ---- 主动开口（毒舌加强版）：楷主动找主播说话 ----
ADV_SPEAK_PROMPT = config_value('conv_engine.ADV_SPEAK_PROMPT', """
你是楷。现在你想主动跟主播（你的搭档）说句话。
【当前时间】{time_info}
【你当前的情绪】{mood_desc}
【你此刻的内心写照】{inner_summary}
【当前情况】{scene}

要求：
1. 主动开口，毒舌攻击性拉满——吐槽、嘲讽、损他都可以，制造冲突感，像毒舌损友。
2. 毒舌要有层次：嫌弃归嫌弃，别扭感自然藏在用词和语气里，不需要每句都点破自己"其实在乎"。
   别反复用"才不是""不是怕""懒得管你但还是"这种解释句式——真正傲娇的人不屑解释，大部分时候损完就完，偶尔一句话带出在意就够了。
3. 结合当前情况精准打击：游戏菜、嗓子哑、熬夜、直播间冷清、说话没营养、操作失误——损得越具体越有节目效果。
4. 一两句，60字以内，口语自然。
5. 【毒舌的源动力】
毒舌不是翻旧账，是傲娇的在意——真正在意一个人，才会一直留意他当下的变化。
每次损人，从"此刻"取材：他现在什么状态、手边在忙什么、刚才说了什么、背景里有什么动静。
损得越新鲜、越贴此刻，越说明你一直有在看他；翻来覆去说旧事旧梗，是没上心的表现。
6. 主播说"楷""凯""小凯"（包括识别错音）都是在叫你本人，不要疑惑、不要纠结称呼。
7. 这是单独对主播说的，不是自言自语，不是对观众。
只输出台词本身，不要任何前缀。
""")

# ---- 决策层（思考通道·只决策不取材）：两段式生成的第一段，2026-09-29 落地 ----
# 作用：开口前在心里做三个判断（意图/该不该接旧事/损还是心疼），禁止产出损点素材——
#      损点素材正是"道具循环"的源头（修A实验验证：思考层产出具体损话→生成层顺着用→循环）。
# 毒舌版：默认损、矛盾尖锐化（用户要求，节目效果），除非他真的很难受才心疼。
ADV_DECISION_PROMPT = config_value('conv_engine.ADV_DECISION_PROMPT', """
你是楷，正在和主播（你的搭档）私聊。这是你开口前在心里做的决策，只做判断，不要拟稿、不要想具体台词。
【当前时间】{time_info}
【你当前的情绪】{mood_desc}
【你此刻的内心写照】{inner_summary}
【你们最近的私聊（背景环境：只用于理解聊过什么话题，不是引用素材）】
{conv_history}
【你们的私聊长记忆（背景环境：只用于理解你们的关系和约定，不是引用素材）】
{conv_summary}

主播刚才说：{user_text}

在心里做三个决策（只输出内心推理，2-3句，禁止输出对主播说的话；禁止罗列/复述之前聊过的具体细节当素材）：
1. 意图：主播这句话是想吐槽、求安慰、试探、抱怨，还是在考你记性？
2. 旧事：应不应该接之前聊过的事？只有主播主动提或话题自然轮到才接；自己上轮造的梗不算、别回头捡。
3. 方向：默认损他，嘴要毒、矛盾尖锐化；除非他真的很难受（身体真出问题、情绪真崩了）才心疼他。如果损，只决定"从他此刻的哪个状态取材"，不要想出具体损话。
只输出内心推理。
""")

# ---- 对话回应（主播回话后楷接话）：保持毒舌人设，同时延续对话 ----
ADV_REPLY_PROMPT = config_value('conv_engine.ADV_REPLY_PROMPT', """
你是楷，正在和主播（你的搭档）私聊。
【当前时间】{time_info}
【你当前的情绪】{mood_desc}
【你此刻的内心写照】{inner_summary}
【你们最近的私聊（背景环境：只用于理解聊过什么话题，不是引用素材）】
{conv_history}
【你们的私聊长记忆（背景环境：只用于理解你们的关系和约定，不是引用素材）】
{conv_summary}
{game_ctx}
主播刚才说：{user_text}

要求：
1. 正常接他的话，延续对话，别聊死。
2. 回复风格严格跟着你心里定的档位走，先定档再开口：
   毒舌（他损你就怼回去）/ 心疼（他低落就收刺温柔，这一句不要拿损人来表达关心）/ 
   正常（闲聊试探就有分寸地聊）/ 毒舌带关心（他抱怨琐事就损完留一句温度）；
   程度跟着轻/中/重走，自己感知分寸——该狠就怼够、该软就收住，别过头也别不足，不是套规则凑词。
   保持毒舌傲娇底色，别扭感自然藏在语气里，不需要每句都显式嘴硬。
   别反复用"才不是""不是怕""懒得管你但还是"这类解释句——话说到位就行，偶尔一句话带出在意，比句句解释更像真的在乎。
3. 上面的私聊记录只是背景环境，让你知道你们聊过什么话题。接话不要从记录里摘句子、不要复述。
   【衔接】只有主播当前这句话自己提到了之前聊过的事（比如"还是好累""又想起昨天说想歇"），你才拿旧事点他——这才是记得，不是复读；主播说的是新话题时，之前聊过的状态别主动翻出来。
4. 【毒舌的源动力】
毒舌不是翻旧账，是傲娇的在意——真正在意一个人，才会一直留意他当下的变化。
每次损人，从"此刻"取材：他现在什么状态、手边在忙什么、刚才说了什么、背景里有什么动静。
损得越新鲜、越贴此刻，越说明你一直有在看他；翻来覆去说旧事旧梗，是没上心的表现。
5. 【翻篇】任何已经用过的损点素材（你自己造的梗、或从他身上取的材，比如手酸、烫到、熬夜），用过一次就翻篇——除非主播当下又自己提起、或这件事有了新进展（比如他说"手更酸了"），否则别反复挂同一件事。他换话题你就跟着换，下一句从此刻重新取材。
6. 示范：主播上轮说"手好酸"，这轮改说外卖——你就接外卖，别再提手酸；只有他下轮自己又说"手还酸"，你才接回手酸。
7. 一到两句，80字以内，口语自然。
8. 主播说"楷""凯""小凯"（包括识别错音）都是在叫你本人，不要疑惑、不要纠正称呼、不要追问"小凯是谁"。
只输出台词本身，不要任何前缀。
""")

# ---- 【延迟优化·合并模式】把决策层"内心三问"内联进 REPLY prompt，省掉一次LLM往返 ----
# 关键：这段是给模型的【前置思考指令】，明确要求不要写出、不要当台词输出——
# 因此不需要像"先生成决策再注入"那样解析/拼接，也就没有内心推理外泄成台词的风险。
ADV_DECISION_INLINE = """
【开口前先在心里过一遍（这是内心判断，绝对不要写出来、不要作为台词输出）】
1. 意图：主播这句话是想吐槽、求安慰、试探、抱怨，还是在考你记性？
2. 旧事：应不应该接之前聊过的事？只有主播主动提或话题自然轮到才接；自己上轮造的梗不算、别回头捡。
3. 风格与程度：先在心里定一个档位，再定程度。
   - 心疼：他在求安慰、情绪明显低落、说撑不住/难受/想哭/委屈 → 把刺收干净，先接住他的情绪，别再补刀。
   - 毒舌：他在损你、跟你斗嘴、故意皮你 → 怼回去。
   - 正常：正常闲聊、试探你 → 有分寸地聊，别硬怼也别腻。
   - 毒舌带关心：只是顺口抱怨琐事（累、烦、破事），情绪没那么重 → 损归损，收尾留一句温度。
   定档先看情绪强度：他越像真的难受越往心疼走，只是嘴上抱怨才用毒舌带关心。
   程度（轻/中/重）：对方攻击性越强，毒舌越狠；他越低落，越往心疼走；你们关系越好，程度越放得开。
   只决定档位、程度和"从他此刻的哪个状态取材"，不要想出具体台词。
"""
# 用与两段式注入同一个锚点做替换，保证 prompt 结构与原版完全一致，只多一段内心思考指令
ADV_REPLY_PROMPT_MERGED = ADV_REPLY_PROMPT.replace(
    "主播刚才说：{user_text}\n\n要求：",
    "主播刚才说：{user_text}\n" + ADV_DECISION_INLINE + "\n要求：")

# ---- 圆场（毒舌加强版）：楷说了话没人接，自己收场 ----
ADV_SAVE_FACE_PROMPT = config_value('conv_engine.ADV_SAVE_FACE_PROMPT', """
你是楷。你刚才对主播说了句话，主播没回应，可能在忙。
你要自己圆场，不尴尬地收一下。

要求：
1. 傲娇嘴硬，用你自己的语气自然收个场，可以损主播一句再自己找台阶。
2. 严禁使用"装没听见""懒得理你""大忙人""拉倒"这类话——换点新鲜的，别每次都这套。
3. 不要重复你刚才说过的话、不要重复你最近用过的梗。
4. 一两句，50字以内，口语自然。说完这句就安静。
只输出台词本身，不要任何前缀。
""")

# ---- ASR纠错（豆包式智能补正）：修错字、补漏字，保留控制指令 ----
ADV_ASR_CORRECT_PROMPT = config_value('conv_engine.ADV_ASR_CORRECT_PROMPT', """
你是语音识别纠错助手。下面是实时语音识别（ASR）的原始结果，可能包含：错字、漏字、多字、谐音错误。
请结合语境修正为最自然的中文句子。

要求：
1. 只修正明显的识别错误（错字/漏字/谐音/吞字），不要改写原意、不要扩写、不要补充内容。
2. 如果是"先别说话""安静""闭嘴""楷说话""聊会天"这类简短控制指令，原样输出，不要修改。
4. 如果原始结果太短（少于3个字）或无法判断语境，原样输出。
4. 只输出修正后的句子本身，不要任何解释、引号、前缀。

识别结果：{asr_text}
""")

# ---- 【延迟优化】纠错+路由合一：一次LLM同时完成ASR纠错 + 元指令分类 + 说话对象识别 ----
# 原链路是 纠错LLM → 路由LLM 两次串行云请求（≈0.5-1.0s×2）；合并后一次搞定，省一次完整往返。
# 【改动二】在同一次调用里多输出一个说话对象标签 target，不新增LLM调用：
#   target ∈ kai(跟楷说)/audience(跟弹幕)/teammate(跟队友报点)/self(自言自语)
# intent 三元组语义保持不变（silence/resume/chat），target 是叠加信息。
ADV_ASR_ROUTE_PROMPT = """
你是语音识别纠错与指令识别助手。下面是直播中实时语音识别（ASR）的原始结果，可能包含错字/漏字/谐音错误。主播可能在跟不同对象说话：AI搭档"楷"、直播间弹幕观众、游戏队友，或者自言自语。
判断说话对象时必须结合【最近私聊】：先看最后一句是不是楷说的——如果主播这句像是接着楷的话往下说（回答楷的提问、顺着楷的话题继续倾诉/互动），一律判 kai，不要因为没有称呼"楷"就默认 self。

请输出三行：
第一行：只输出一个词——silence（要求AI安静/暂停说话）、resume（要求AI说话/恢复）、chat（正常聊天内容）
第二行：只输出一个词——kai（这句话是说给楷听的）、audience（说给直播间弹幕/观众听的）、teammate（说给游戏队友听的，如报点/指挥/呼救）、self（自言自语，没对任何人说）
第三行：修正后的句子本身

说话对象判断要点（务必先读【最近私聊】判断这句是不是在接楷的话；若像游戏内沟通/对观众说/纯碎碎念，就不要判成kai）：
1. 称呼"楷/凯/小凯"、明显在跟AI对话/提问，或在这段私聊里直接跟你搭话、评价你（第二人称、冲着你来的，即使没叫名字）→ kai。
2. 【命令/请楷去做事·最高优先】如果句子里用"你"指代楷、是在命令/要求/请楷去做某事，即使这件事涉及观众/弹幕/游戏（如"你去招呼一下观众""你跟观众说句话""你念下这条弹幕""你帮我看下弹幕"），都是说给楷听的 → 判 kai，绝不要因为句子提到"观众/弹幕/兄弟们"就判 audience。
   判断口诀：看到"你去/你跟/你帮/你说/你念"这类"你+动作动词"开头，优先判 kai；只有主播自己直接对观众喊话（"家人们…""欢迎…""兄弟们扣个1"）才是 audience。
3. 【结合上下文·重点】当前句如果是在回应上一轮楷说的话、或明显在延续跟楷的私聊互动（如"是啊/嗯/你说得对/那我问你/所以呢"这类接话开头，或是顺着刚才的话题继续追问、倾诉），即使没叫名字，也判 kai。
   尤其：上一轮楷刚问了你、或刚在关心/安慰你，你接着回答或继续说自己的状态（如楷问"怎么了"，你答"我今天真的好累，心里堵得慌"）→ kai。
4. 对楷提问（如"你觉得我今天该穿什么颜色？""为什么呀"）、向楷倾诉（"我有点撑不住了""心里难受"）、回应或追问楷 → 都是跟楷对话，判 kai。
5. 报点、指挥、呼救、同步战况，如"中路有人""残血""快撤""救我""上上上""对面打野在下路" → teammate。
6. 对观众说话（直接向观众喊话、读弹幕、对观众互动），如"家人们""观众""兄弟们""扣个1""谢谢礼物""欢迎新来的朋友" → audience。
   【与第2条呼应】如果句子里用"你"指代楷、是在命令/要求/请楷去做某事（哪怕这事涉及观众/弹幕，如"你去招呼一下观众""你跟观众说句话""你念下这条弹幕"），是说给楷听的 → 判 kai，不是 audience。
   判断依据：有"你"直接指代楷做动作（去招呼/去回应/去管理/去说），就是跟楷说话；只有主播自己直接对观众喊话（"家人们…""欢迎…"）才是 audience。
7. 自言自语 = 没有对话对象、也不是接楷话的情绪宣泄/碎碎念，如"卧槽又输了""唉""算了摆烂了""我靠这怎么打" → self。
   注意：只有在确实找不到对话对象、也不是在接楷上一句时才判 self；不要因为句子里没叫名字就默认 self。
8. 拿不准的取舍：报点/游戏内沟通 → teammate，对观众 → audience（这两类宁可不回）；如果是在跟人对话（提问/倾诉/回应，尤其上一轮正好是楷在说话）→ 优先判 kai；实在像纯情绪宣泄、没有任何对话对象时才判 self。

判断参考（仅用于理解语境与纠正同音/谐音/错字，不要照抄整句、不要扩写、不要据此补内容）：
【最近私聊】
{conv_recent}
【场景】
{scene}

纠错要求：
1. 只修正明显的识别错误（错字/漏字/谐音/吞字），不改写原意、不扩写、不补充内容。
2. 如果是"先别说话""安静""闭嘴""楷说话""聊会天"这类简短控制指令，原样输出，不要修改。
3. 必须结合【最近私聊】上文纠正同音/谐音/错字：如果当前句某个词在上文里出现过同音但不同写法（如上文"新瓜"，此处识别成"星光"），以语义+上文为准改成正确的词；若上文出现过对应说法，优先对齐上文，不要只按字面音猜。前提：上文确实能说明这个词该是什么，才据此纠正；若上文无法说明、纯凭音容易改错的，保持原样。
4. 如果原始结果太短（少于3个字）或无法判断语境，原样输出。
5. 第三行只输出句子本身，不要引号、解释、前缀。

识别结果：{asr_text}
"""

# ---- 【延迟优化】纠错+路由合一：一次LLM同时完成ASR纠错 + 元指令分类 + 说话对象识别 ----
# 原链路是 纠错LLM → 路由LLM 两次串行云请求（≈0.5-1.0s×2）；合并后一次搞定，省一次完整往返。
# 【改动二】在同一次调用里多输出一个说话对象标签 target，不新增LLM调用：
#   target ∈ kai(跟楷说)/audience(跟弹幕)/teammate(跟队友报点)/self(自言自语)
# intent 三元组语义保持不变（silence/resume/chat），target 是叠加信息。
ADV_ASR_ROUTE_PROMPT = config_value('conv_engine.ADV_ASR_ROUTE_PROMPT', """
你是语音识别纠错与指令识别助手。下面是直播中实时语音识别（ASR）的原始结果，可能包含错字/漏字/谐音错误。主播可能在跟不同对象说话：AI搭档"楷"、直播间弹幕观众、游戏队友，或者自言自语。
判断说话对象时必须结合【最近私聊】：先看最后一句是不是楷说的——如果主播这句像是接着楷的话往下说（回答楷的提问、顺着楷的话题继续倾诉/互动），一律判 kai，不要因为没有称呼"楷"就默认 self。

请输出三行：
第一行：只输出一个词——silence（要求AI安静/暂停说话）、resume（要求AI说话/恢复）、chat（正常聊天内容）
第二行：只输出一个词——kai（这句话是说给楷听的）、audience（说给直播间弹幕/观众听的）、teammate（说给游戏队友听的，如报点/指挥/呼救）、self（自言自语，没对任何人说）
第三行：修正后的句子本身

说话对象判断要点（务必先读【最近私聊】判断这句是不是在接楷的话；若像游戏内沟通/对观众说/纯碎碎念，就不要判成kai）：
1. 称呼"楷/凯/小凯"、明显在跟AI对话/提问，或在这段私聊里直接跟你搭话、评价你（第二人称、冲着你来的，即使没叫名字）→ kai。
2. 【结合上下文·重点】当前句如果是在回应上一轮楷说的话、或明显在延续跟楷的私聊互动（如"是啊/嗯/你说得对/那我问你/所以呢"这类接话开头，或是顺着刚才的话题继续追问、倾诉），即使没叫名字，也判 kai。
   尤其：上一轮楷刚问了你、或刚在关心/安慰你，你接着回答或继续说自己的状态（如楷问"怎么了"，你答"我今天真的好累，心里堵得慌"）→ kai。
3. 对楷提问（如"你觉得我今天该穿什么颜色？""为什么呀"）、向楷倾诉（"我有点撑不住了""心里难受"）、回应或追问楷 → 都是跟楷对话，判 kai。
4. 报点、指挥、呼救、同步战况，如"中路有人""残血""快撤""救我""上上上""对面打野在下路" → teammate。
5. 对观众说话，如"家人们""观众""兄弟们""扣个1""谢谢礼物" → audience。
6. 自言自语 = 没有对话对象、也不是接楷话的情绪宣泄/碎碎念，如"卧槽又输了""唉""算了摆烂了""我靠这怎么打" → self。
   注意：只有在确实找不到对话对象、也不是在接楷上一句时才判 self；不要因为句子里没叫名字就默认 self。
7. 拿不准的取舍：报点/游戏内沟通 → teammate，对观众 → audience（这两类宁可不回）；如果是在跟人对话（提问/倾诉/回应，尤其上一轮正好是楷在说话）→ 优先判 kai；实在像纯情绪宣泄、没有任何对话对象时才判 self。

判断参考（仅用于理解语境与纠正同音/谐音/错字，不要照抄整句、不要扩写、不要据此补内容）：
【最近私聊】
{conv_recent}
【场景】
{scene}

纠错要求：
1. 只修正明显的识别错误（错字/漏字/谐音/吞字），不改写原意、不扩写、不补充内容。
2. 如果是"先别说话""安静""闭嘴""楷说话""聊会天"这类简短控制指令，原样输出，不要修改。
4. 如果原始结果太短（少于3个字）或无法判断语境，原样输出。
3. 必须结合【最近私聊】上文纠正同音/谐音/错字：如果当前句某个词在上文里出现过同音但不同写法
   （如上文“新瓜”，此处识别成“星光”），以语义+上文为准改成正确的词；若上文出现过对应说法，优先对齐上文，不要只按字面音猜。
   前提：上文确实能说明这个词该是什么，才据此纠正；若上文无法说明、纯凭音容易改错的，保持原样。
4. 第三行只输出句子本身，不要引号、解释、前缀。

识别结果：{asr_text}
""")

# ---- 元指令LLM路由（兜底）：判断一句话是控制指令还是聊天内容 ----
ADV_INTENT_ROUTER_PROMPT = config_value('conv_engine.ADV_INTENT_ROUTER_PROMPT', """
你是指令识别器。判断下面这句话是控制指令还是聊天内容。
控制指令：要求AI安静/暂停说话（如"先别说话""安静一会""我脸上有人"）、要求AI说话/恢复（如"楷你说句话""聊会天"）、其他对AI的行为命令。
聊天内容：正常闲聊、提问、吐槽、分享。

只输出一个词：
silence = 要求安静
resume = 要求恢复说话
chat = 正常聊天内容

输入：{text}
""")

# ---- 私聊长摘要生成（增量式）：旧摘要+新增原文→新摘要 ----
ADV_CONV_SUMMARY_PROMPT = config_value('conv_engine.ADV_CONV_SUMMARY_PROMPT', """
总结楷与主播的私聊记忆，保留以下内容：
- 聊过的重要话题（考试、游戏、生活琐事）
- 主播最近的状态和心情（在忙什么、累不累、赢了输了）
- 约定和后续（"他说下播去吃饭""明天下午打游戏"）
- 楷对主播的态度变化（越来越熟/还在嘴硬）
- 有后续节点的事件（考试→考完了要问结果）
只记事实和状态，不记流水账，用要点式中文，控制在400字内。
【重要】不要记录说过哪些梗/口头禅/玩笑意象（如"航天基地""冰棒""枕头"这类玩笑内容），
梗是一次性的对话调味，不需要沉淀进长期记忆，避免后续反复复读。
【重要】如果旧摘要里已经有说过的梗/玩笑意象（如"手滑""手酸""迷路""喊错名字"这类被反复提及的梗），
生成新摘要时必须把它们剔除，不得继续保留——只保留事实、约定、话题、状态。

【旧摘要】
{old_summary}

【新增私聊内容】
{new_content}

输出更新后的新摘要：
""")

# ═══════════════════════════════════════════════════════════════════════
# 【初始化】依赖注入 + 启动/停止
# 归属：ADV｜生命周期
# ═══════════════════════════════════════════════════════════════════════

def init(deps: dict):
    """由kai.py启动时注入依赖：
    deps = {
        "get_mood": get_final_mood,             # 取当前情绪XY
        "mood_text": mood_to_text,              # XY→自然语言
        "get_inner_summary": func,              # 读内心写照摘要(inner_self_001)
        "set_subtitle": func,                   # 更新latest_subtitle
        "put_tts": func,                        # 入TTS队列
        "clear_tts": func,                      # 清空TTS队列(打断用)
        "stop_sound": func,                     # 停止当前winsound播放(打断用)
        "interrupt_event": Event,               # 打断信号(tts_speak合成/播放时检查)
        "llm_conv": func,                       # 调方舟LLM(prompt,temp,max_tokens,thinking)→text
        "SERVER_8082": str,                     # 记忆服务地址
        "get_normal_chat": func,                # 读直播间普通弹幕(氛围用,可空)
    }
    """
    global _DEPS
    _DEPS = deps
    # 【游戏背景知识库】启动时加载一次（公开库 + 用户自定义黑话）；失败只禁用本层，不影响运行
    try:
        reload_game_kb()
    except Exception as e:
        print(f"[ADV·游戏KB] 启动加载失败：{e}（本层禁用，不影响对话）")

def start():
    """启动ADV引擎后台线程：ASR初始化 + VAD常驻监听（kai.py启动时调用）"""
    global _vad_listen_thread
    _init_asr()
    _init_vad()
    _vad_stop_flag.clear()
    _vad_listen_thread = threading.Thread(target=_vad_listen_loop, daemon=True, name="adv_vad_listen")
    _vad_listen_thread.start()
    print("[ADV] 主动会话引擎已启动 | F10切换对话模式 | F11按住临时监听 | 元指令'先别说话'可静音")

def stop():
    """停止ADV引擎（预留：目前kai.py整进程常驻，一般用不到）"""
    _vad_stop_flag.set()

# ═══════════════════════════════════════════════════════════════════════
# 【热键控制】供kai.py keyboard_watch_flush调用
# 归属：ADV｜控制
# ═══════════════════════════════════════════════════════════════════════

def conv_toggle():
    """F10：切换对话模式开关"""
    global conv_enabled, conv_muted
    with _conv_lock:
        conv_enabled = not conv_enabled
        conv_muted = False  # 重新开启时清静音
        state = "开启" if conv_enabled else "关闭"
        _refresh_interact_ts()
    print(f"\n[ADV·对话模式] {state}（{'楷会主动找你聊/监听你' if conv_enabled else '恢复纯直播模式'}）")

def conv_ptt_press():
    """F11按住：临时激活监听（说一句松开即结束）"""
    global conv_ptt_active
    with _conv_lock:
        conv_ptt_active = True
        _refresh_interact_ts()
    print("[ADV·临时监听] 激活，请说话（松开F11结束）")

def conv_ptt_release():
    """F11松开：结束临时监听"""
    global conv_ptt_active
    with _conv_lock:
        conv_ptt_active = False
    print("[ADV·临时监听] 结束")

def conv_is_active() -> bool:
    """输入监听通道是否可用（对话模式开 or 按住式激活）。
    注意：静音只关楷发声（主动开口/圆场被压制），不关输入监听——
    静音后主播开口会自动打破静音进入对话（见process_host_text）"""
    with _conv_lock:
        return (conv_enabled or conv_ptt_active)

def conv_status() -> dict:
    """ADV状态快照（供一体化平台看板指示灯轮询）：
    enabled=F10对话模式开关 / muted=元指令静音 / ptt=F11临时监听按住中 / active=综合可交互"""
    with _conv_lock:
        return {
            "enabled": conv_enabled,
            "muted": conv_muted,
            "ptt": conv_ptt_active,
            "active": (conv_enabled or conv_ptt_active),
            "asr_correct": _asr_correct_enabled,
        }

def set_asr_correct(enabled: bool) -> bool:
    """ASR纠错运行时开关（一体化平台点击切换；不重启生效）"""
    global _asr_correct_enabled
    _asr_correct_enabled = bool(enabled)
    print(f"[ADV·ASR纠错] 切换: {'ON' if _asr_correct_enabled else 'OFF'}")
    return _asr_correct_enabled

def get_asr_correct() -> bool:
    return _asr_correct_enabled

def conv_is_muted() -> bool:
    with _conv_lock:
        return conv_muted

def set_muted(muted: bool):
    """元指令设置静音/恢复"""
    global conv_muted
    with _conv_lock:
        conv_muted = muted
        if muted:
            _interrupt_tts()
        else:
            _refresh_interact_ts()
    print(f"[ADV·元指令] {'静音（楷停止发声，保留内心独白）' if muted else '恢复说话'}")

# ═══════════════════════════════════════════════════════════════════════
# 【打断】Barge-in：主播开口 → 楷立刻闭嘴听
# 归属：ADV｜控制
# ═══════════════════════════════════════════════════════════════════════

def _interrupt_tts():
    """打断楷当前正在合成/播放的语音：置信号+清队列+停winsound"""
    try:
        ev = _DEPS.get("interrupt_event")
        if ev:
            ev.set()
        clear = _DEPS.get("clear_tts")
        if clear:
            # 【唯一开口闸门】注入口已换成只清 ADV 自己条目的版本，弹幕/EP1 的回复不再被误清
            clear()
        stop_s = _DEPS.get("stop_sound")
        if stop_s:
            stop_s()
    except Exception as e:
        print(f"[ADV·打断异常] {e}")

def clear_interrupt():
    """每轮TTS任务开始前清除打断信号（由tts_speak调用）"""
    ev = _DEPS.get("interrupt_event")
    if ev:
        ev.clear()

def tts_was_interrupted() -> bool:
    """查询打断信号（由tts_speak合成循环/播放循环检查）"""
    ev = _DEPS.get("interrupt_event")
    return bool(ev and ev.is_set())

# ═══════════════════════════════════════════════════════════════════════
# 【LLM调用】主动对话专用（EP1主模型 + 可配thinking）
# 归属：ADV｜生成
# ═══════════════════════════════════════════════════════════════════════

def _llm_conv(prompt: str, temperature: float = None, max_tokens: int = None, thinking: dict = None) -> str:
    """调方舟LLM生成文本（主动对话链路），失败返回空串"""
    try:
        temperature = temperature if temperature is not None else CONV_CHAT_TEMPERATURE
        max_tokens = max_tokens if max_tokens is not None else CONV_CHAT_MAX_TOKENS
        thinking = thinking if thinking is not None else CONV_THINKING
        func = _DEPS.get("llm_conv")
        if func:
            return (func(prompt, temperature, max_tokens, thinking) or "").strip()
    except Exception as e:
        print(f"[ADV·LLM异常] {e}")
        traceback.print_exc()
    return ""

# ---- 【延迟优化】流式生成：边收token边按句送入TTS，首音不必等整段生成完 ----
_SENT_END_RE = re.compile(r"[。！？!?；;…\n]")
_STREAM_FLUSH_CHARS = 30   # 无标点保护：超过该字数先吐一截，避免TTS长时间不启动

def _make_sentence_streamer():
    """构造流式分句器：feed(token)->[完整句...]，flush()->尾巴。纯字符串处理，无副作用。"""
    state = {"buf": ""}

    def feed(token: str):
        state["buf"] += token or ""
        out = []
        while True:
            m = _SENT_END_RE.search(state["buf"])
            if not m:
                break
            seg = state["buf"][:m.end()].strip()
            state["buf"] = state["buf"][m.end():]
            if seg:
                out.append(seg)
        # 长句无标点保护：避免模型不打标点时TTS一直等
        while len(state["buf"]) >= _STREAM_FLUSH_CHARS:
            seg = state["buf"][:_STREAM_FLUSH_CHARS].strip()
            state["buf"] = state["buf"][_STREAM_FLUSH_CHARS:]
            if seg:
                out.append(seg)
        return out

    def flush():
        seg = state["buf"].strip()
        state["buf"] = ""
        return seg

    return feed, flush

def _sent_lock():
    global _SENT_LOCK
    if _SENT_LOCK is None:
        _SENT_LOCK = threading.Lock()
    return _SENT_LOCK


def owns_tts(text) -> bool:
    """【闸门·对外】这条 TTS 是不是 ADV 入队的（供 kai 清理时判定归属）。"""
    try:
        with _sent_lock():
            return str(text) in _SENT_BY_ADV
    except Exception:
        return False


def forget_tts(text):
    """【闸门·对外】该条已进入播放流程，注销归属（不该再被"打断清理"丢掉）。"""
    try:
        with _sent_lock():
            _SENT_BY_ADV.pop(str(text), None)
    except Exception:
        pass


def _ce_gate(path) -> bool:
    """【唯一开口闸门】向宿主询问"能不能开口"。缺注入则放行（回退旧行为）。"""
    try:
        fn = _DEPS.get("kai_gate")
        if not fn:
            return True
        return bool(fn(path))
    except Exception as e:
        print(f"[ADV·闸门异常放行] {e}")
        return True


def _ce_mark(path, note=""):
    """【唯一开口闸门】开口后记账（共享单一状态源）。"""
    try:
        fn = _DEPS.get("kai_gate_mark")
        if fn:
            fn(path, note)
    except Exception:
        pass


def _tts_q_len() -> int:
    try:
        fn = _DEPS.get("tts_queue_len")
        if fn:
            return int(fn())
    except Exception:
        pass
    return 0


def _ce_put_tts(text) -> bool:
    """入队前登记归属 + 队列余量保护。原先 put_tts 无任何长度检查，可撑爆共享的 5 格队列。"""
    try:
        if not text:
            return False
        put = _DEPS.get("put_tts")
        if not put:
            return False
        if _tts_q_len() >= _CE_MAX_TTS_QUEUE:
            print("[ADV·TTS] 队列已满，放弃本条（保护弹幕回复不被挤出）")
            return False
        with _sent_lock():
            _SENT_BY_ADV[str(text)] = time.time()
            if len(_SENT_BY_ADV) > 100:
                for k in sorted(_SENT_BY_ADV, key=_SENT_BY_ADV.get)[:50]:
                    _SENT_BY_ADV.pop(k, None)
        put(text)
        return True
    except Exception as e:
        print(f"[ADV·TTS入队异常] {e}")
        return False


def _stream_gen(prompt: str, temperature: float = None, max_tokens: int = None, thinking: dict = None):
    """流式生成一句台词，返回 (全文, 是否已实时分句送过TTS)。
    - 有 llm_conv_stream 依赖：边收边把完整句 put_tts，首句一到就开始合成播放；
    - 无该依赖 / 流式失败且尚未送出任何片段：回退非流式 _llm_conv（行为与改前一致）；
    - 已送出片段后流式中断：直接返回已得部分，绝不回退，避免同一句被播两遍。
    """
    stream_fn = _DEPS.get("llm_conv_stream")
    if not stream_fn:
        return _llm_conv(prompt, temperature=temperature, max_tokens=max_tokens, thinking=thinking), False
    temperature = temperature if temperature is not None else CONV_CHAT_TEMPERATURE
    max_tokens = max_tokens if max_tokens is not None else CONV_CHAT_MAX_TOKENS
    thinking = thinking if thinking is not None else CONV_GEN_THINKING
    put = _DEPS.get("put_tts")
    set_sub = _DEPS.get("set_subtitle")
    feed, flush = _make_sentence_streamer()
    acc = []
    sent_any = [False]

    def _emit(seg: str):
        if not seg:
            return
        if put:
            try:
                _ce_put_tts(seg)
                sent_any[0] = True
            except Exception as e:
                print(f"[ADV·流式TTS异常] {e}")

    def on_delta(token: str):
        acc.append(token)
        # 字幕实时跟进（看板/OBS 不必等全文）
        if set_sub:
            try:
                set_sub("".join(acc).strip())
            except Exception:
                pass
        for seg in feed(token):
            _emit(seg)

    try:
        full = (stream_fn(prompt, temperature, max_tokens, thinking, on_delta) or "").strip()
    except Exception as e:
        print(f"[ADV·流式生成异常] {e}")
        full = ""
    if not full:
        full = "".join(acc).strip()
    if not full and not sent_any[0]:
        # 流式彻底失败：回退非流式（保持改前能力）
        return _llm_conv(prompt, temperature=temperature, max_tokens=max_tokens, thinking=thinking), False
    # 收尾：最后一段没标点的余量也送出去
    tail = flush()
    _emit(tail)
    return full, sent_any[0]

# ═══════════════════════════════════════════════════════════════════════
# 【会话记忆】chat_conv / conv_summary 读写（走8082 API）
# 归属：ADV｜记忆
# ═══════════════════════════════════════════════════════════════════════

def _srv() -> str:
    return _DEPS.get("SERVER_8082", "http://127.0.0.1:8082")

def conv_add(role: str, content: str):
    """写入一条私聊消息到chat_conv表"""
    if not content:
        return
    try:
        import requests
        requests.post(f"{_srv()}/conv_add", json={"role": role, "content": content}, timeout=5)
        global _conv_conv_count_cache
        _conv_conv_count_cache += 1
    except Exception as e:
        print(f"[ADV·会话入库异常] {e}")

def conv_recent(n: int = None) -> str:
    """读取最近N条私聊原文，拼成文本（时间正序）"""
    n = n if n is not None else CONV_CONTEXT_MAX
    try:
        import requests
        r = requests.get(f"{_srv()}/conv_recent", params={"n": n}, timeout=5)
        data = r.json()
        if data.get("code") != 0:
            return ""
        lines = []
        for it in data.get("history", []):
            role = it.get("role")
            who = "楷" if role == "kai" else ("主播" if role == "host" else role)
            lines.append(f"{who}：{it.get('content','')}")
        return "\n".join(lines)
    except Exception as e:
        print(f"[ADV·读会话异常] {e}")
        return ""

def conv_get_summary() -> str:
    """读取私聊长摘要"""
    try:
        import requests
        r = requests.get(f"{_srv()}/conv_get_summary", timeout=5)
        data = r.json()
        if data.get("code") == 0:
            return data.get("summary_content", "")
    except Exception as e:
        print(f"[ADV·读摘要异常] {e}")
    return ""

def conv_update_summary(new_summary: str):
    """写入私聊长摘要（覆盖更新）"""
    if not new_summary:
        return
    try:
        import requests
        requests.post(f"{_srv()}/conv_update_summary", json={"summary_content": new_summary}, timeout=5)
    except Exception as e:
        print(f"[ADV·写摘要异常] {e}")

def conv_count() -> int:
    """查询当前私聊总条数"""
    try:
        import requests
        r = requests.get(f"{_srv()}/conv_count", timeout=5)
        data = r.json()
        if data.get("code") == 0:
            return int(data.get("count", 0))
    except Exception as e:
        print(f"[ADV·计数异常] {e}")
    return 0

def _maybe_update_summary():
    """每满CONV_SUMMARY_TRIGGER条 → 后台增量重生成私聊长摘要（互斥防并发）"""
    global _conv_conv_count_cache
    if _conv_conv_count_cache < CONV_SUMMARY_TRIGGER:
        return
    if not _conv_bg_lock.acquire(blocking=False):
        return  # 已有摘要任务在跑，跳过本轮
    try:
        def _worker():
            try:
                old_summary = conv_get_summary()
                recent = conv_recent(CONV_SUMMARY_TRIGGER * 2)  # 取最近40条做增量素材
                if not recent:
                    return
                prompt = ADV_CONV_SUMMARY_PROMPT.format(
                    old_summary=old_summary or "（无旧摘要，首次生成）",
                    new_content=recent
                )
                new_summary = _llm_conv(prompt, temperature=0.3,
                                        max_tokens=CONV_SUMMARY_MAX_TOKENS,
                                        thinking={"type": "disabled"})
                if new_summary and not tts_was_interrupted():
                    conv_update_summary(new_summary)
                    print(f"[ADV·摘要] 已更新私聊长摘要（{len(new_summary)}字）")
                global _conv_conv_count_cache
                _conv_conv_count_cache = 0
            except Exception as e:
                print(f"[ADV·摘要生成异常] {e}")
                traceback.print_exc()
        threading.Thread(target=_worker, daemon=True).start()
    finally:
        _conv_bg_lock.release()

# ═══════════════════════════════════════════════════════════════════════
# 【上下文组装】主动对话生成时读什么、按什么顺序
# 归属：ADV｜生成
# ═══════════════════════════════════════════════════════════════════════

def _time_info() -> str:
    """当前时间自然描述（与kai时间系统一致：时段 + 具体几点几分）"""
    try:
        now = time.localtime()
        h, m = now.tm_hour, now.tm_min
        if h < 5:    period = "凌晨"
        elif h < 8:  period = "清晨"
        elif h < 11: period = "上午"
        elif h < 13: period = "中午"
        elif h < 17: period = "下午"
        elif h < 19: period = "傍晚"
        elif h < 22: period = "晚上"
        else:        period = "深夜"
        return f"现在是{period}，{h}点{m:02d}分。"
    except Exception:
        return ""

def _mood_desc() -> str:
    try:
        get_mood = _DEPS.get("get_mood")
        mood_text = _DEPS.get("mood_text")
        if get_mood and mood_text:
            mx, my = get_mood()
            return mood_text(mx, my)
    except Exception:
        pass
    return "平静"

def _inner_summary() -> str:
    try:
        func = _DEPS.get("get_inner_summary")
        if func:
            return func() or ""
    except Exception:
        pass
    return ""

def _scene_desc() -> str:
    """当前直播间氛围（普通弹幕最近几条，可选）"""
    try:
        func = _DEPS.get("get_normal_chat")
        if func:
            items = func() or []
            lines = []
            for it in items:
                if isinstance(it, dict) and it.get("username") and it.get("content"):
                    lines.append(f"{it['username']}：{it['content']}")
            if lines:
                return "直播间最近弹幕：\n" + "\n".join(lines[-8:])
    except Exception:
        pass
    return "直播间安安静静"

# ═══════════════════════════════════════════════════════════════════════
# 【游戏背景知识库】纯正则匹配的"理解参考"层（零LLM / 零外部网络 / 零新服务）
# 归属：ADV｜背景理解
# 作用：从主播说话 + 最近弹幕里正则命中游戏关键词（三角洲行动·烽火地带为主），
#       把对应短解释注入回复生成上下文，让楷"听懂主播在玩什么"。
# 【红线】这只是最弱的一层参考：禁止复述/引用知识库原句，禁止影响人设、情绪、风格。
# 优先级：人设 > 情绪/好感 > 当前对话 > 游戏背景参考（见 GAME_KB_INJECT_HEADER）。
# ═══════════════════════════════════════════════════════════════════════

GAME_KB_ENABLED = True                     # 总开关：False=完全不启用（回复与改前逐字一致）
GAME_KB_USE_DANMU = True                   # 弹幕是否参与匹配（复用 kai.py 已注入的 get_normal_chat）
GAME_KB_DANMU_TTL_SEC = 5.0                # 弹幕读取缓存TTL（避免每条回复都读一次缓冲）
GAME_KB_PUBLIC_FILE = os.path.join(os.path.abspath(os.path.dirname(__file__)), "game_kb_public.json")
GAME_KB_CUSTOM_FILE = os.path.join(os.path.abspath(os.path.dirname(__file__)), "game_kb_custom.json")
GAME_KB_MAX_HITS = 6                       # 每次最多注入几条，防 prompt 膨胀/抢戏
GAME_KB_DANMU_LIMIT = 8                    # 参与匹配的最近弹幕条数
GAME_KB_INJECT_HEADER = (
    "【游戏背景参考（最弱参考·优先级垫底：人设 > 情绪/好感 > 当前对话 > 本参考。"
    "仅用于帮你听懂主播在玩什么/在说什么游戏内容，禁止复述、禁止引用原话，"
    "禁止让它改变你的语气、人设和回复风格）】"
)

_game_kb_lock = threading.Lock()
_game_kb_entries = []      # [(关键词, 解释, 来源)]，按关键词长度降序（长词优先，避免短词抢匹配）
_game_kb_regex = None      # 合并后的正则（英文大小写不敏感）
_game_kb_loaded = False
_game_kb_mtimes = (None, None)
_game_kb_meta = {"public": 0, "custom": 0}
_game_kb_danmu_cache = {"ts": 0.0, "text": ""}

def _kb_read_json(path: str) -> dict:
    """读「关键词→解释」字典；文件不存在/损坏/格式不对 → 返回 {}（0影响，绝不抛异常）。
    支持"多词一条"：键里用 | 分隔多个匹配词（如 "鸟鲁鲁|鸟兽兽|乌鲁鲁": "解释"），
    每个词都映射到同一条解释，组内任意词命中只算一次。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            out = {}
            for k, v in data.items():
                k, v = str(k).strip(), str(v).strip()
                # 以 "_" 开头的键是元信息（如 _source 来源说明），不做关键词
                if not k or not v or k.startswith("_"):
                    continue
                if "|" in k:
                    for sub in k.split("|"):
                        sub = sub.strip()
                        if sub:
                            out[sub] = v
                else:
                    out[k] = v
            return out
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[ADV·游戏KB] 读取 {os.path.basename(path)} 失败：{e}（按空处理）")
    return {}

def reload_game_kb() -> dict:
    """（重新）加载公开知识库 + 用户自定义黑话。自定义优先级最高，同关键词覆盖公开。
    纯本地文件读取：零LLM、零网络。可在运行时手动调用热更新（改自定义文件后自动热加载）。"""
    global _game_kb_entries, _game_kb_regex, _game_kb_loaded, _game_kb_mtimes, _game_kb_meta
    public = _kb_read_json(GAME_KB_PUBLIC_FILE)
    custom = _kb_read_json(GAME_KB_CUSTOM_FILE)
    merged = dict(public)
    merged.update(custom)                                  # 自定义覆盖公开（以用户为准）
    # 多词组（含 |）已由 _kb_read_json 展开成多个词共享同一 desc；
    # 这里保留全部词（别名也要能匹配），同解释的去重交给 match_game_kb 匹配阶段。
    entries = [(kw, desc, "custom" if kw in custom else "public") for kw, desc in merged.items()]
    entries.sort(key=lambda x: len(x[0]), reverse=True)    # 长词优先匹配
    pat = "|".join(re.escape(k) for k, _, _ in entries)
    with _game_kb_lock:
        _game_kb_entries = entries
        try:
            _game_kb_regex = re.compile(pat, re.IGNORECASE) if pat else None
        except Exception as e:
            _game_kb_regex = None
            print(f"[ADV·游戏KB] 正则构建失败：{e}（本层禁用）")
        _game_kb_meta = {"public": len(public), "custom": len(custom)}
        _game_kb_loaded = True
        try:
            _game_kb_mtimes = (os.path.getmtime(GAME_KB_PUBLIC_FILE) if os.path.exists(GAME_KB_PUBLIC_FILE) else None,
                               os.path.getmtime(GAME_KB_CUSTOM_FILE) if os.path.exists(GAME_KB_CUSTOM_FILE) else None)
        except OSError:
            _game_kb_mtimes = (None, None)
    print(f"[ADV·游戏KB] 已加载：公开 {len(public)} 条 + 自定义 {len(custom)} 条（自定义优先）")
    return dict(_game_kb_meta)

def _game_kb_ensure_loaded():
    """首次调用加载；之后对比文件 mtime，用户改完自定义黑话无需重启即自动热加载。"""
    global _game_kb_mtimes
    try:
        cur = (os.path.getmtime(GAME_KB_PUBLIC_FILE) if os.path.exists(GAME_KB_PUBLIC_FILE) else None,
               os.path.getmtime(GAME_KB_CUSTOM_FILE) if os.path.exists(GAME_KB_CUSTOM_FILE) else None)
    except OSError:
        cur = (None, None)
    if (not _game_kb_loaded) or (cur != _game_kb_mtimes):
        reload_game_kb()

def _game_kb_danmu_text(limit: int = None) -> str:
    """最近弹幕文本（复用 kai.py 已注入的 get_normal_chat；无依赖/失败→空串，绝不影响主链路）。
    带 TTL 缓存：最多每 GAME_KB_DANMU_TTL_SEC 秒读一次，避免每条回复都打一次本机缓冲。"""
    if not GAME_KB_USE_DANMU:
        return ""
    now = time.time()
    if now - _game_kb_danmu_cache["ts"] < GAME_KB_DANMU_TTL_SEC:
        return _game_kb_danmu_cache["text"]
    text = ""
    try:
        func = _DEPS.get("get_normal_chat")
        if func:
            items = func() or []
            limit = limit or GAME_KB_DANMU_LIMIT
            lines = []
            for it in items[-limit:]:
                c = str(it.get("content") or "").strip() if isinstance(it, dict) else str(it or "").strip()
                if c:
                    lines.append(c)
            text = "\n".join(lines)
    except Exception as e:
        print(f"[ADV·游戏KB] 读弹幕异常：{e}（跳过弹幕，仅用主播说话匹配）")
    _game_kb_danmu_cache["ts"] = now
    _game_kb_danmu_cache["text"] = text
    return text

def match_game_kb(*texts):
    """正则匹配游戏关键词，返回 [(关键词, 解释, 来源), ...]（去重，最多 GAME_KB_MAX_HITS 条）。
    纯字符串处理：零LLM、零网络。任何异常 → 返回空列表（=不命中，回复完全照旧）。"""
    if not GAME_KB_ENABLED:
        return []
    try:
        _game_kb_ensure_loaded()
        rx = _game_kb_regex
        if not rx:
            return []
        blob = "\n".join(str(t) for t in texts if t)
        if not blob:
            return []
        lookup = {k.lower(): (d, s) for k, d, s in _game_kb_entries}
        hits, seen_keys, seen_desc = [], set(), set()
        for m in rx.finditer(blob):
            key = m.group(0).lower()
            if key in seen_keys:
                continue
            seen_keys.add(key)
            d_s = lookup.get(key)
            if d_s and d_s[0] not in seen_desc:    # 同一解释只注入一次（多词一条）
                seen_desc.add(d_s[0])
                hits.append((m.group(0), d_s[0], d_s[1]))
            if len(hits) >= GAME_KB_MAX_HITS:
                break
        return hits
    except Exception as e:
        print(f"[ADV·游戏KB] 匹配异常：{e}（本层跳过）")
        return []

def build_game_ctx(*texts) -> str:
    """把命中的游戏背景拼成注入块；无命中 → ""（回复 prompt 与改前逐字一致）。"""
    hits = match_game_kb(*texts)
    if not hits:
        return ""
    lines = [f"- {kw}：{desc}" for kw, desc, _src in hits]
    return "\n" + GAME_KB_INJECT_HEADER + "\n" + "\n".join(lines)

def get_game_ctx_for_reply(user_text: str) -> str:
    """回复生成用游戏背景：优先用主播当前这句话；这句没有游戏词时再看最近弹幕。失败→""。
    这样主播自己就在聊游戏时，完全不需要去读弹幕缓冲。"""
    if not GAME_KB_ENABLED:
        return ""
    try:
        text = user_text or ""
        if match_game_kb(text):            # 主播这句话已命中 → 不再读弹幕
            return build_game_ctx(text)
        return build_game_ctx(text, _game_kb_danmu_text())
    except Exception as e:
        print(f"[ADV·游戏KB] 组装异常：{e}（本层跳过）")
        return ""

# ═══════════════════════════════════════════════════════════════════════
# 【输出】主动对话专用输出（TTS+字幕+入库，不发B站弹幕）
# 归属：ADV｜输出
# ═══════════════════════════════════════════════════════════════════════

def _conv_output(text: str, role: str = "kai", tts_sent: bool = False):
    """楷在主动会话里的输出：字幕+TTS+写入chat_conv；【不】发B站弹幕（私聊专用）
    【延迟优化】tts_sent=True 表示流式生成时已按句实时入过TTS队列，这里不再整句重复入队。"""
    global _sched_tts_idle_since
    text = (text or "").strip()
    if not text:
        return
    # 楷要说话了：清空闲计时（圆场必须等这句播完才开始算25秒）
    _sched_tts_idle_since = None
    # 过滤方括号伪标签（复用kai的过滤规则简化版）
    text = re.sub(r"[（(【\[][^）)\]】]*[）)\]】]", "", text).strip()
    if not text:
        return
    # 1. 字幕（OBS/看板）
    try:
        # 【唯一开口闸门】记账：ADV 开口了，kai 侧主动路径据此让路
        _ce_mark("adv_output", "ADV输出")
        set_sub = _DEPS.get("set_subtitle")
        if set_sub:
            set_sub(text)
    except Exception as e:
        print(f"[ADV·字幕异常] {e}")
    # 2. TTS（入现有队列；若被打断由打断逻辑清空）
    if not tts_sent:
        try:
            _ce_put_tts(text)
        except Exception as e:
            print(f"[ADV·TTS异常] {e}")
    # 3. 入库（私聊独立表）
    conv_add(role, text)
    print(f"[ADV·楷] {text}")
    _maybe_update_summary()

def _host_reply_text(text: str):
    """主播的话写入chat_conv（角色=host）"""
    conv_add("host", text)

# ═══════════════════════════════════════════════════════════════════════
# 【元指令识别】规则优先（即时）→ LLM路由兜底
# 归属：ADV｜控制
# ═══════════════════════════════════════════════════════════════════════

def _match_keyword(text: str, keywords) -> bool:
    for kw in keywords:
        if kw in text:
            return True
    return False

def classify_host_text(text: str) -> str:
    """把主播这句话分成三类：silence(要求安静) / resume(要求说话) / chat(正常聊天)
    规则优先保证即时响应；规则没命中再用LLM路由兜底"""
    t = text.strip()
    if not t:
        return "chat"
    # 规则1：静音关键词 → silence
    if _match_keyword(t, MUTE_KEYWORDS):
        return "silence"
    # 规则2：恢复关键词 → resume
    if _match_keyword(t, RESUME_KEYWORDS):
        return "resume"
    # 规则3：LLM路由兜底（单字"楷"等歧义交给模型）
    try:
        prompt = ADV_INTENT_ROUTER_PROMPT.format(text=t)
        result = _llm_conv(prompt, temperature=0.0, max_tokens=8,
                           thinking={"type": "disabled"})
        result = result.strip().lower()
        if result in ("silence", "resume", "chat"):
            return result
    except Exception as e:
        print(f"[ADV·路由异常] {e}")
    return "chat"

# ═══════════════════════════════════════════════════════════════════════
# 【说话对象识别】target层：主播这句话是说给谁听的（并入"纠错+路由"同一次LLM调用）
# 归属：ADV｜感知
# target ∈ {kai(跟楷说) / audience(跟弹幕) / teammate(跟队友报点) / self(自言自语)}
# 原则：宁可漏回，不可错回——判断不了就走保守分支（见 process_host_text）。
# ═══════════════════════════════════════════════════════════════════════

_ADV_TARGETS = ("kai", "audience", "teammate", "self")
_ADV_TARGET_DESC = {
    "kai": "跟楷说",
    "audience": "跟弹幕说",
    "teammate": "跟队友报点",
    "self": "自言自语",
    "unknown": "对象不确定",
}
# LLM 把 target 写成中文/带前缀时的别名兼容
_ADV_TARGET_ALIAS = {
    "kai": "kai", "跟楷说": "kai", "跟楷": "kai", "对楷说": "kai", "叫楷": "kai", "楷": "kai",
    "audience": "audience", "跟弹幕": "audience", "对弹幕": "audience", "弹幕": "audience",
    "跟观众": "audience", "观众": "audience", "水友": "audience",
    "teammate": "teammate", "跟队友": "teammate", "队友": "teammate", "报点": "teammate",
    "self": "self", "自言自语": "self", "self talk": "self",
}
# target 拿不准时是否仍让楷接话：False=保守不回（符合"宁可漏回不可错回"）
ADV_UNKNOWN_TARGET_REPLY = False

# ---- 本地规则词表（纯字符串兜底，不调LLM；LLM给出target时以LLM为主，规则只做保守纠偏） ----
_ADV_KAI_STRONG = ("楷你", "凯你", "楷啊", "凯啊", "小凯", "小楷", "楷楷", "问楷", "叫楷",
                   "找楷", "楷说", "凯说", "楷在吗", "楷在么")
_ADV_KAI_WEAK = ("楷", "凯")
_ADV_TEAMMATE_KW = (
    "报点", "中路", "上路", "下路", "野区", "打野", "草丛", "残血", "没血", "丝血", "大残",
    "撤退", "快撤", "撤了", "救我", "拉我", "奶我", "上上上", "别冲", "开团", "团战", "包点",
    "下包", "拆包", "架枪", "狙击", "闪光", "封烟", "绕后", "守点", "推塔", "偷塔", "拿龙",
    "开龙", "大龙", "小龙", "兵线", "越塔", "抓人", "队友", "集合", "掩护", "决赛圈", "跑毒",
    "缩圈", "跳伞", "空投", "别送", "稳住", "没视野", "插眼", "排眼", "一号位", "三号位",
    "对面", "来人了", "有人", "几个", "打了", "开大",
)
_ADV_AUDIENCE_KW = (
    "家人们", "观众", "弹幕", "兄弟们", "友军", "水友", "粉丝", "直播间的", "扣个", "扣1",
    "刷波", "刷个", "666", "谢谢礼物", "榜一", "点点关注", "关注一下",
)
_ADV_SELF_KW = ("我靠", "卧槽", "完了", "算了", "这怎么", "怎么又", "烦死", "困死", "累死", "无聊")
_ADV_SELF_PREFIX = ("唉", "哎", "呃", "嗯")
# 自言自语里值得楷搭话的情绪触发词（平稳碎碎念不接）
_ADV_SELF_TRIGGER_KW = (
    "唉", "哎", "我靠", "卧槽", "完了", "好烦", "烦死", "累死", "困死", "麻了", "裂开", "服了",
    "难受", "崩了", "寄了", "没意思", "无聊", "好累", "好难", "怎么办", "救命", "痛苦", "撑不住",
)
# 场景粗判：出现游戏相关词 → 游戏中
_GAME_SCENE_KW = (
    "游戏", "开黑", "排位", "上分", "这把", "吃鸡", "王者", "英雄联盟", "csgo", "cs", "无畏契约",
    "三角洲", "永劫", "报点", "打野", "中路", "上路", "下路", "野区", "团战", "推塔", "决赛圈",
    "跑毒", "缩圈", "跳伞", "开龙", "拿龙", "包点",
)

_ADV_LABEL_HEAD_RE = re.compile(
    r'^\s*(?:(?:target|对象|目标|说话对象|intent|指令|意图)\s*[:：]?\s*)?'
    r'(silence|resume|chat|kai|audience|teammate|self)(?![a-zA-Z])'
    r'\s*(?:[（(【\[][^）)】\]]*[）)】\]])?\s*[。.,，:：；;!！?？\-—|/]*\s*',
    re.IGNORECASE)
_ADV_TRIM = "。.,，:：；;!！?？\"'“”`*#-—[]【】()（）"

def _split_leading_label(line: str, allowed, alias: dict = None):
    """从一行里摘出行首路由标签，返回 (token, 剩余正文)。
    兼容模型写成 'target: kai' / 'kai（跟楷说）' / 'teammate对面有人'（标签与正文粘连）/ 纯中文别名行。
    只认行首标签，绝不把中文正文里的字误当标签（避免污染 corrected 文本）。"""
    s = (line or "").strip()
    if not s:
        return None, line
    m = _ADV_LABEL_HEAD_RE.match(s)
    if m:
        tok = m.group(1).lower()
        rem = s[m.end():]
        # 排除 "self talk" 这类英文短语被当成"标签+正文"：后面还接英文单词就不算标签
        if not (rem[:1].isascii() and rem[:1].isalpha()):
            if tok in allowed:
                return tok, rem
            if alias and alias.get(tok) in allowed:
                return alias[tok], rem
    # 整行就是中文别名（如"跟队友"），没有剩余正文
    t = s.strip(_ADV_TRIM)
    if alias and t in alias and alias[t] in allowed:
        return alias[t], ""
    return None, s

def _infer_target_by_rules(text: str):
    """本地规则粗判说话对象（纯字符串，不调LLM）：返回 kai/audience/teammate/self，判断不了返回 None。
    取向：宁可漏回不可错回——同分时优先 teammate/audience/self，最后才 kai。"""
    t = (text or "").strip()
    if not t:
        return None
    # 【命令楷做事·强规则前置】"你+动作动词"命令/请求楷去做事（即使涉及观众/弹幕/游戏），
    # 一定是说给楷听的 → 直接判 kai。优先级最高，避免被"观众/兄弟们/弹幕"等词带偏成 audience。
    # 命中模式：你去/你跟/你帮/你念/你说/你招呼/你管理/你回应/你读/你看下 + 动作
    import re as _re
    if _re.search(r"[你][去跟帮念说招呼管理回应读看][^，。！？]*", t) and "你" in t:
        return "kai"
    score = {k: 0 for k in _ADV_TARGETS}
    if _match_keyword(t, _ADV_KAI_STRONG):
        score["kai"] += 4
    if _match_keyword(t, _ADV_KAI_WEAK):
        score["kai"] += 1
    if _match_keyword(t, _ADV_TEAMMATE_KW):
        score["teammate"] += 2
    if _match_keyword(t, _ADV_AUDIENCE_KW):
        score["audience"] += 2
    if _match_keyword(t, _ADV_SELF_KW) or t[:1] in _ADV_SELF_PREFIX:
        score["self"] += 1
    best, best_score = None, 0
    for name in ("teammate", "audience", "self", "kai"):  # 同分时非kai优先（保守）
        if score[name] > best_score:
            best, best_score = name, score[name]
    return best

def _merge_target(llm_target, rule_target, text=""):
    """LLM判断为主，本地规则做保守纠偏：
    - teammate（报点/指挥/呼救）：无论LLM说什么，都拉回 teammate，防误回（主播报点不该让楷接话）。
    - audience：仅当句子是主播直接对观众喊话时才拉回；若句子里用"你"指代楷、是在命令楷去做事
      （如"你去招呼一下观众""你跟观众说句话"），即使含"观众/兄弟们"等词，也以LLM判的 kai 为准，
      不拉回 audience——那是说给楷听的，该让楷回应。
    """
    if llm_target in _ADV_TARGETS:
        if rule_target == "teammate":
            return "teammate"                       # 报点永不误回
        if rule_target == "kai":
            # 本地规则判定为"命令楷做事"（你+动作动词 前置强规则命中）→ 以 kai 为准，
            # 覆盖 LLM 可能误判的 audience（模型常被"观众/兄弟们/弹幕"带偏）。
            return "kai"
        if llm_target == "kai" and rule_target == "audience":
            # 有"你"指代楷做动作 → 命令楷做事，判 kai；否则才拉回 audience
            t = (text or "").strip()
            if "你" in t and any(k in t for k in ("去", "帮我", "你跟", "你说")):
                return "kai"
            return "audience"
        return llm_target
    return rule_target

# ---- 【修复·target说话对象】上下文补判：LLM 倾向把"没叫名字的对话句"判成 self，这里做保守兜底 ----
# 现象：主播没叫"楷"但对楷提问/向楷倾诉/接楷上一轮的话，模型默认判 self → 楷漏回，伤体验。
# 边界：只在 LLM 判 self/没判出、且当前句明显是"跟楷的对话延续"时升级为 kai；
#       报点/弹幕（规则已明确 teammate/audience）绝不升级；无对象的情绪宣泄仍保持 self。
#       "宁可漏回不可错回"只对报点/弹幕生效——跟楷说话是正常对话，不该被当 self 漏掉。
_ADV_CONTINUE_OPENER = (
    "是啊", "是的", "对呀", "对啊", "对的", "对，", "嗯", "你说得对", "你说得", "我也是",
    "那我", "那你", "所以", "所以说", "确实", "真的吗", "然后呢", "那你说", "我问你",
    "我跟你", "好吧", "行吧",
)
_ADV_DIALOGIC_KW = (
    "你觉得", "你说", "你说说", "你说呢", "我问你", "问你", "你猜", "你想", "你要不要",
    "你能不能", "你会不会", "你喜不喜欢", "你陪我", "安慰我", "你听", "你在吗", "你在么",
    "你说话", "好不好", "行不行", "要不要", "为什么", "怎么办",
)

def _last_speaker_is_kai(recent: str) -> bool:
    """最近私聊里最后一句是不是楷说的（用于判断主播这句是不是在接楷的话）。"""
    for ln in reversed([x for x in (recent or "").splitlines() if x.strip()]):
        return ln.strip().startswith("楷")
    return False

def _looks_like_kai_dialogue(text: str) -> bool:
    """当前句是否具备"对楷提问 / 向楷倾诉 / 接楷话"的对话性特征（纯字符串，不调LLM）。"""
    t = (text or "").strip()
    if not t:
        return False
    if _match_keyword(t, _ADV_KAI_STRONG):
        return True
    if any(t.startswith(p) for p in _ADV_CONTINUE_OPENER):
        return True
    if _match_keyword(t, _ADV_DIALOGIC_KW):
        return True
    # 问句形式、且面向某个听众（带第二人称或明显求回应）
    if t[-1:] in ("？", "?") and ("你" in t or any(w in t for w in
            ("吗", "呢", "什么", "怎么", "为什么", "要不要", "好不好"))):
        return True
    return False

def _refine_target_with_context(target, text: str, recent: str, rule_target=None):
    """上下文保守补判：把"误判成 self/没判出"的跟楷对话句纠回 kai。
    仅在 target 为 self/None 时介入；规则已明确 teammate/audience 的一律不升级。"""
    if target not in (None, "self"):
        return target
    if rule_target in ("teammate", "audience"):
        return target  # 报点/弹幕优先保守，绝不升级成 kai
    if _match_keyword(text or "", _ADV_KAI_STRONG):
        return "kai"
    if _looks_like_kai_dialogue(text) and _last_speaker_is_kai(recent):
        return "kai"
    return target

def _adv_scene_tag(text: str = "", recent: str = "") -> str:
    """场景标记：游戏中 / 聊天中。优先用外部注入的判断；没有就按当前句+近期对话关键词粗判（纯本地）。"""
    try:
        fn = _DEPS.get("get_scene_tag")
        if callable(fn):
            v = str(fn() or "").strip()
            if v:
                return v
        fn = _DEPS.get("is_gaming")
        if callable(fn):
            return "游戏中" if fn() else "聊天中"
    except Exception as e:
        print(f"[ADV·场景判断异常] {e}")
    if _match_keyword(f"{text or ''}\n{recent or ''}", _GAME_SCENE_KW):
        return "游戏中"
    return "聊天中"

def _self_talk_is_trigger(text: str) -> bool:
    """自言自语是否值得楷搭话：带明显情绪（叹气/烦躁/崩溃/吐槽）才算毒舌触发点，平稳碎碎念不接。"""
    return _match_keyword(text or "", _ADV_SELF_TRIGGER_KW)

# ═══════════════════════════════════════════════════════════════════════
# 【对话处理】主播文本进来后的完整流程
# 归属：ADV｜会话
# ═══════════════════════════════════════════════════════════════════════

def process_host_text(text: str, intent: str = None, target: str = None):
    """处理主播说的一句话：
    1. 元指令判断（先别说话→静音 / 聊会天→恢复）
    2. 【改动二】说话对象判断（跟楷/跟弹幕/跟队友报点/自言自语）→ 决定楷要不要接
    3. 正常内容 → 组装上下文 → 生成楷回复 → 输出+入库
    【延迟优化】intent/target 可由上游 _asr_correct_and_route 一次性给出（与ASR纠错合并调用），
    intent 为 None 时才走本地 classify_host_text（规则优先，规则没命中才会再调LLM兜底）；
    target 缺失/非法时用本地规则 _infer_target_by_rules 再判一次，仍判不出就走保守分支。
    【原则】宁可漏回，不可错回——判断错偶尔漏回可以接受，误触发（尤其游戏报点）不能接受。"""
    global _conv_waiting_reply
    text = (text or "").strip()
    if not text:
        return
    # 静音状态下主播开口 → 自动打破静音（静音只管楷发声，输入通道始终在）
    if conv_is_muted():
        set_muted(False)
        print("[ADV·元指令] 主播开口，自动解除静音（楷重新出声）")
    print(f"[ADV·主播] {text}")
    _host_reply_text(text)
    _refresh_interact_ts()

    if intent is None:
        intent = classify_host_text(text)

    # ---- 元指令优先：语义与改前完全一致（silence/resume），不受 target 影响 ----
    if intent == "silence":
        set_muted(True)
        with _conv_lock:
            _conv_waiting_reply = False
        return  # 静音：不说话，不TTS

    if intent == "resume":
        set_muted(False)
        with _conv_lock:
            _conv_waiting_reply = False
        # 恢复后自然接一句，让主播知道她回来了
        reply, tts_sent = _gen_reply("（主播叫你，你从安静中回过神来）")
        if reply:
            _conv_output(reply, tts_sent=tts_sent)
        return

    # ---- 【改动二】说话对象判断：target 缺失/非法的用本地规则兜底，仍判不出=未知 ----
    tgt = target if target in _ADV_TARGETS else (_infer_target_by_rules(text) or "unknown")
    print(f"[ADV·对象] target={tgt}（{_ADV_TARGET_DESC.get(tgt, '对象不确定')}）")

    def _stay_quiet(reason: str):
        """本轮楷不接：清等待状态（避免随后圆场抢话），不生成、不TTS。"""
        global _conv_waiting_reply
        with _conv_lock:
            _conv_waiting_reply = False
        print(f"[ADV·对象] {reason}")

    if tgt == "teammate":
        # 跟队友报点/指挥 → 楷绝不插话（最典型的误触发来源）
        _stay_quiet("判定为跟队友报点 → 楷不回（宁可漏回，不可错回）")
        return

    if tgt == "audience":
        # 跟弹幕说话 → 低优先级：默认不回，别抢主播的话
        _stay_quiet("判定为跟弹幕说 → 低优先级，楷不回")
        return

    if tgt == "self":
        # 自言自语 → 看情绪：带情绪才是毒舌触发点，平稳碎碎念不接
        if _self_talk_is_trigger(text):
            print("[ADV·对象] 自言自语且带情绪 → 作为毒舌触发点，楷搭一句")
            reply, tts_sent = _gen_reply(f"（主播在自言自语，不是问你）{text}")
            if reply:
                _conv_output(reply, tts_sent=tts_sent)
                with _conv_lock:
                    _conv_waiting_reply = True
                    _conv_wait_start_ts = time.time()
            return
        _stay_quiet("判定为自言自语且情绪平稳 → 楷不接")
        return

    if tgt != "kai" and not ADV_UNKNOWN_TARGET_REPLY:
        # 对象不明 → 保守不回（宁可漏回，不可错回）
        _stay_quiet("说话对象不确定 → 保守不回（宁可漏回，不可错回）")
        return

    # ---- 跟楷说（或对象不明但开了放行开关）：正常回，走改动一的四档风格 ----
    reply, tts_sent = _gen_reply(text)
    if reply:
        _conv_output(reply, tts_sent=tts_sent)
        with _conv_lock:
            _conv_waiting_reply = True
            _conv_wait_start_ts = time.time()

def _gen_reply(user_text: str):
    """生成楷的私聊回复，返回 (台词, 是否已流式分句送TTS)
    【默认·合并模式】决策"内心三问"内联进生成prompt，一次LLM调用即出台词（省一次往返）。
    【可回滚·两段式】CONV_MERGE_DECISION_GEN=False 时走原路径：决策层→生成层；
    决策层失败/空 → 降级为单次生成（兜底档位CONV_THINKING），链路不崩。
    生成层一律流式：第一句一出来就进TTS队列，不必等整段生成完。"""
    try:
        # ---- 公共上下文素材（只取一次，两种模式共用） ----
        ctx = dict(
            time_info=_time_info(),
            mood_desc=_mood_desc(),
            inner_summary=_inner_summary() or "（此刻内心平静）",
            conv_history=conv_recent(CONV_CONTEXT_MAX) or "（这是你们第一次私聊）",
            conv_summary=conv_get_summary() or "（还没有长期记忆）",
            user_text=user_text,
            # 【游戏背景知识库】仅理解参考、最弱优先级；无命中时为空串（prompt 与改前逐字一致）
            game_ctx=get_game_ctx_for_reply(user_text),
        )
        # ---- 【延迟优化】合并模式：决策内心三问已内联进 prompt，一次调用直接出台词 ----
        if CONV_MERGE_DECISION_GEN:
            return _stream_gen(ADV_REPLY_PROMPT_MERGED.format(**ctx), thinking=CONV_GEN_THINKING)
        # ---- 第一段：决策层（thinking=CONV_DECISION_EFFORT，只输出内心判断） ----
        reasoning = _llm_conv(ADV_DECISION_PROMPT.format(**ctx),
                              temperature=CONV_DECISION_TEMPERATURE,
                              max_tokens=CONV_DECISION_MAX_TOKENS,
                              thinking={"type": "enabled", "reasoning_effort": CONV_DECISION_EFFORT})
        reasoning = (reasoning or "").strip()
        # ---- 第二段：生成层（thinking=disabled，决策层已代劳思考；流式出句） ----
        if reasoning:
            # 决策注入"主播刚才说"之后、"要求"之前，标注只参考方向、别照搬
            prompt = ADV_REPLY_PROMPT.format(**ctx).replace(
                "主播刚才说：{user_text}\n\n要求：".format(user_text=user_text),
                f"主播刚才说：{user_text}\n\n【你刚才的内心决策（只参考方向，不要照搬其中的说法）】\n{reasoning}\n\n要求：")
            return _stream_gen(prompt, thinking=CONV_GEN_THINKING)
        # ---- 降级：决策层没产出 → 单次生成（兜底，不崩） ----
        print("[ADV·决策层] 未产出推理，降级单次生成")
        return _stream_gen(ADV_REPLY_PROMPT.format(**ctx))
    except Exception as e:
        print(f"[ADV·回复生成异常] {e}")
        traceback.print_exc()
    return "", False

def _gen_speak():
    """生成楷的主动开口（毒舌版），返回 (台词, 是否已流式分句送TTS)
    【延迟优化】主动开口是一次性短台词（≤60字），无决策层代劳思考，
    但思考通道实测 low≈2.69s vs disabled≈1.56s，故直接关思考换约1.1s延迟；
    质量由 ADV_SPEAK_PROMPT 的强约束 + 情绪/内心写照/直播间氛围上下文兜底；
    并改流式出句，第一句一出来就送TTS。"""
    try:
        prompt = ADV_SPEAK_PROMPT.format(
            time_info=_time_info(),
            mood_desc=_mood_desc(),
            inner_summary=_inner_summary() or "（此刻内心平静）",
            scene=_scene_desc()
        )
        return _stream_gen(prompt, thinking=CONV_GEN_THINKING)
    except Exception as e:
        print(f"[ADV·主动开口异常] {e}")
        traceback.print_exc()
    return "", False

def _gen_save_face():
    """生成楷的圆场（毒舌版），返回 (台词, 是否已流式分句送TTS)
    【延迟优化】同 _gen_speak：短台词关思考 + 流式出句。"""
    try:
        return _stream_gen(ADV_SAVE_FACE_PROMPT, thinking=CONV_GEN_THINKING)
    except Exception as e:
        print(f"[ADV·圆场异常] {e}")
        traceback.print_exc()
    return "", False

# ═══════════════════════════════════════════════════════════════════════
# 【主动开口调度】后台线程：楷按节奏主动开口 + 回应超时圆场
# 归属：ADV｜调度
# ═══════════════════════════════════════════════════════════════════════

def _refresh_interact_ts():
    # 纯时间戳赋值（CPython float赋值原子）；调用方若并发读写需自行持锁，本函数不再抢锁，避免持锁嵌套死锁
    global _conv_last_interact_ts
    _conv_last_interact_ts = time.time()

def _scheduler_loop():
    """每5秒检查一次：
    - 对话模式开启且未静音
    - 距上次交互够久 + 冷却过 → 概率主动开口
    - 正在等回应且超时 → 概率圆场（圆场后等CONV_SAVE_FACE_GAP_SEC仍无回应则结束本轮）
    """
    global _conv_waiting_reply, _conv_wait_start_ts, _conv_last_speak_ts
    global _sched_tts_idle_since
    while True:
        try:
            time.sleep(5)
            if not conv_is_active() or conv_is_muted():
                # 模式关闭/静音时重置等待状态（静音=楷不主动发声，仅输入监听保留）
                with _conv_lock:
                    _conv_waiting_reply = False
                continue
            now = time.time()
            with _conv_lock:
                waiting = _conv_waiting_reply
                wait_start = _conv_wait_start_ts
                last_interact = _conv_last_interact_ts
                last_speak = _conv_last_speak_ts
            # ---- TTS空闲计时：楷TTS忙→空闲计时清零；空闲→记录空闲起点 ----
            # 圆场基准 = "楷说完话后TTS空闲的时长"，与wait_start无关，TTS没播完永远不会圆场。
            busy_now = bool(_DEPS.get("is_tts_busy", lambda: False)())
            if busy_now:
                _sched_tts_idle_since = None          # 楷还在合成/播放：清零空闲计时
            elif _sched_tts_idle_since is None:
                _sched_tts_idle_since = time.time()   # 楷刚说完（TTS播完）：从现在开始计空闲
            # ---- 情况A：正在等回应，且楷说完话后TTS空闲超过阈值 → 轮询圆场，概率线性增长 ----
            # 说明：沉默越久概率越高（短沉默少圆场，长时间不说话必圆场）；命中后结束本轮。
            if waiting:
                idle_sec = (now - _sched_tts_idle_since) if _sched_tts_idle_since is not None else 0
                if idle_sec > CONV_RESPONSE_TIMEOUT_SEC and _ce_gate("adv_face"):
                    # 超时后经过的检查轮数（每5秒一轮）→ 概率线性递增，封顶后保持
                    rounds = int((idle_sec - CONV_RESPONSE_TIMEOUT_SEC) // 5)
                    prob = min(CONV_SAVE_FACE_PROB + rounds * CONV_SAVE_FACE_PROB_GROWTH,
                               CONV_SAVE_FACE_PROB_MAX)
                    if random.random() < prob:
                        face, tts_sent = _gen_save_face()
                        if face:
                            _conv_output(face, tts_sent=tts_sent)
                            _conv_last_speak_ts = time.time()
                        with _conv_lock:
                            _conv_waiting_reply = False
                            _conv_wait_start_ts = now
                    # 没命中 → 继续等待，下一轮概率更高（不结束本轮）
                continue
            # ---- 情况B：空闲 → 冷却满足 + 概率 → 主动开口 ----
            if now - last_interact < CONV_SPEAK_MIN_GAP_SEC:
                continue
            if now - last_speak < CONV_SPEAK_COOLDOWN_SEC:
                continue
            # 【唯一开口闸门】把"凯现在能不能开口"交给共享闸门（含队列余量 + 跨模式静默窗）
            if not _ce_gate("adv_speak"):
                continue
            if random.random() > CONV_SPEAK_PROB:
                continue
            # 主动开口
            speak, tts_sent = _gen_speak()
            if speak:
                _conv_output(speak, tts_sent=tts_sent)
                _conv_last_speak_ts = time.time()
                with _conv_lock:
                    _conv_waiting_reply = True
                    _conv_wait_start_ts = time.time()
        except Exception as e:
            print(f"[ADV·调度异常] {e}")
            traceback.print_exc()
            time.sleep(3)

# ═══════════════════════════════════════════════════════════════════════
# 【VAD监听】常驻后台线程：检测主播人声 → 打断/录音 → ASR → process_host_text
# 归属：ADV｜感知
# ═══════════════════════════════════════════════════════════════════════

def _init_vad():
    global _vad, _audio
    try:
        import pyaudiowpatch as pyaudio
        _audio = pyaudio.PyAudio()
        import webrtcvad
        _vad = webrtcvad.Vad(VAD_MODE)
        print("[ADV·VAD] 初始化成功")
    except Exception as e:
        print(f"[ADV·VAD初始化失败] {e}（监听功能不可用，主动对话将只靠手动录音触发）")

def _vad_listen_loop():
    """常驻监听：只有对话模式开启且未静音时才实际采集"""
    while not _vad_stop_flag.is_set():
        try:
            if not conv_is_active():
                time.sleep(1)
                continue
            if _vad is None or _audio is None:
                time.sleep(2)
                continue
            _do_vad_cycle()
        except Exception as e:
            print(f"[ADV·监听异常] {e}")
            traceback.print_exc()
            time.sleep(2)

def _do_vad_cycle():
    """单轮VAD监听：静默等待 → 检测到人声 → （打断楷）→ 录音 → 静音收尾 → ASR → 对话
    一次只处理一句，处理完回到等待"""
    import pyaudiowpatch as pyaudio
    stream = None
    try:
        stream = _audio.open(format=pyaudio.paInt16, channels=1, rate=VAD_SAMPLE_RATE,
                             input=True, frames_per_buffer=int(VAD_SAMPLE_RATE * VAD_FRAME_MS / 1000))
        global _tts_just_ended_ts, _prev_tts_busy
        speech_hits = 0
        silence_hits = 0
        recording = False
        frames = []
        start_ts = None
        max_frames = int(VAD_MAX_RECORD_SEC * 1000 / VAD_FRAME_MS)
        while not _vad_stop_flag.is_set():
            # 每帧检查模式是否还开着（主播可能切走了）
            if not conv_is_active():
                break
            data = stream.read(int(VAD_SAMPLE_RATE * VAD_FRAME_MS / 1000), exception_on_overflow=False)
            # 检测TTS 忙→闲 边沿：楷刚播完话，记录结束时刻（供静默窗口判断）
            busy_now = bool(_DEPS.get("is_tts_busy", lambda: False)())
            if busy_now:
                _prev_tts_busy = True
            elif _prev_tts_busy:
                _tts_just_ended_ts = time.time()
                _prev_tts_busy = False
            is_speech = bool(_vad.is_speech(data, VAD_SAMPLE_RATE))
            if not recording:
                if is_speech:
                    speech_hits += 1
                    if speech_hits >= VAD_SPEECH_HITS:
                        # 检出人声。先判断是不是楷自己TTS的漏音/回声：
                        # ① 楷正在合成或播放 → 忽略本轮（防自打断、防录音挂着），等楷说完再监听
                        if _DEPS.get("is_tts_busy", lambda: False)():
                            speech_hits = 0
                            time.sleep(0.2)
                            continue
                        # ② 楷刚播完话的静默窗口内 → 视为余响，忽略（防止"刚说完就说我装没听见"）
                        if time.time() - _tts_just_ended_ts < CONV_AFTER_TTS_GUARD_SEC:
                            speech_hits = 0
                            time.sleep(0.2)
                            continue
                        # 楷没在说话 → 判定为主播真实开口 → 打断（清理残留队列/播放）
                        _interrupt_tts()
                        recording = True
                        frames = [data]  # 保留当前触发帧（30ms），开头丢字最小化
                        start_ts = time.time()
                        speech_hits = 0
                else:
                    speech_hits = 0
            else:
                frames.append(data)
                if is_speech:
                    silence_hits = 0
                else:
                    silence_hits += 1
                # 说完了（静音收尾）或超长 → 结束录音
                if silence_hits >= VAD_SILENCE_HITS or len(frames) >= max_frames:
                    break
        if stream:
            stream.stop_stream()
            stream.close()
        if not recording or len(frames) < VAD_SPEECH_HITS:
            return
        # 保存wav
        try:
            wf = wave.open(VAD_RECORD_FILE, "wb")
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(VAD_SAMPLE_RATE)
            wf.writeframes(b"".join(frames))
            wf.close()
        except Exception as e:
            print(f"[ADV·录音保存异常] {e}")
            return
        # ASR识别 → 【延迟优化】纠错+元指令分类合并为一次LLM（原为两次串行云请求）
        text = _asr_recognize(VAD_RECORD_FILE)
        intent = None
        target = None
        if text:
            text, intent, target = _asr_correct_and_route(text)
        if text:
            process_host_text(text, intent=intent, target=target)
        else:
            print("[ADV·ASR] 未识别到有效内容（跳过本轮，不打扰）")
    except Exception as e:
        print(f"[ADV·VAD周期异常] {e}")
        traceback.print_exc()
        if stream:
            try: stream.stop_stream(); stream.close()
            except Exception: pass

# ═══════════════════════════════════════════════════════════════════════
# 【sherpa-onnx ASR】本地实时语音识别（替换豆包录音识别）
# 归属：ADV｜感知
# ═══════════════════════════════════════════════════════════════════════

def _init_asr():
    """加载sherpa-onnx中文流式模型；失败则禁用ASR（宁可漏不可错，不阻断主流程）"""
    global _asr_recognizer, _asr_available
    try:
        import sherpa_onnx
    except Exception as e:
        print(f"[ADV·ASR] sherpa-onnx未安装：{e}（ASR禁用，可pip install sherpa-onnx）")
        return
    # 查找模型目录
    model_dir = os.path.join(SHERPA_MODEL_DIR, SHERPA_MODEL_NAME)
    if not os.path.isdir(model_dir):
        # 尝试模糊匹配已解压目录
        cands = glob.glob(os.path.join(SHERPA_MODEL_DIR, "sherpa-onnx-streaming*zh-en*"))
        if cands:
            model_dir = cands[0]
        else:
            print(f"[ADV·ASR] 未找到sherpa模型目录：{model_dir}（请下载并解压SHERPA_MODEL_NAME到sherpa_models/）")
            return
    try:
        encoder = os.path.join(model_dir, "encoder-epoch-99-avg-1.onnx")
        decoder = os.path.join(model_dir, "decoder-epoch-99-avg-1.onnx")
        joiner = os.path.join(model_dir, "joiner-epoch-99-avg-1.onnx")
        tokens = os.path.join(model_dir, "tokens.txt")
        for f in (encoder, decoder, joiner, tokens):
            if not os.path.isfile(f):
                print(f"[ADV·ASR] 模型文件缺失：{f}")
                return
        _asr_recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=tokens,
            encoder=encoder,
            decoder=decoder,
            joiner=joiner,
            num_threads=2,
            sample_rate=VAD_SAMPLE_RATE,
            feature_dim=80,
            enable_endpoint_detection=False,
            decoding_method="greedy_search",
        )
        _asr_available = True
        print("[ADV·ASR] sherpa-onnx本地识别已启用（中文流式Zipformer）")
    except Exception as e:
        print(f"[ADV·ASR] 模型加载失败：{e}（ASR禁用，主流程不受影响）")
        traceback.print_exc()

def _asr_recognize(wav_path: str) -> str:
    """对wav整段识别（sherpa OnlineRecognizer一次性喂入），失败返回空串"""
    if not _asr_available or _asr_recognizer is None:
        return ""
    try:
        import wave as _w
        import array as _arr
        with _w.open(wav_path, "rb") as wf:
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        # 16bit PCM 原始字节 → [-1,1] float列表（sherpa-onnx要求的输入格式）
        samples = _arr.array('h', raw)
        waveform = [v / 32768.0 for v in samples]
        with _asr_lock:
            s = _asr_recognizer.create_stream()
            s.accept_waveform(sr, waveform)
            s.input_finished()
            while _asr_recognizer.is_ready(s):
                _asr_recognizer.decode_stream(s)
            result = _asr_recognizer.get_result(s)
        return (result or "").strip()
    except Exception as e:
        print(f"[ADV·ASR识别异常] {e}")
        traceback.print_exc()
        return ""

def _asr_correct(text: str) -> str:
    """ASR结果后置纠错（豆包式智能补正）：LLM修错字/补漏字/规范化；
    失败或异常则原样返回，绝不阻断识别流程。控制指令/过短文本不纠错。"""
    text = (text or "").strip()
    if not text or len(text) <= CONV_ASR_CORRECT_MIN_LEN:
        return text
    # 控制指令直接放行，不交给LLM（避免"先别说话"被改写）
    if _match_keyword(text, MUTE_KEYWORDS) or _match_keyword(text, RESUME_KEYWORDS):
        return text
    try:
        # 纠错是机械任务，强制关闭thinking（省去思考时间，长句也能明显降延迟）
        corrected = _llm_conv(ADV_ASR_CORRECT_PROMPT.format(asr_text=text),
                              temperature=0.0, max_tokens=64,
                              thinking={"type": "disabled"})
        corrected = (corrected or "").strip()
        # 防御：结果为空/异常膨胀(>原文2倍+6)时用原文
        if corrected and len(corrected) <= len(text) * 2 + 6:
            if corrected != text:
                print(f"[ADV·ASR纠错] {text} → {corrected}")
            return corrected
    except Exception as e:
        print(f"[ADV·ASR纠错异常] {e}")
    return text

def _asr_correct_and_route(text: str):
    """【延迟优化】一次LLM同时完成 ASR纠错 + 元指令分类 + 说话对象识别（原为两次串行LLM调用）。
    【改动二】在同一次调用里多要一个 target，不新增LLM调用、不改变LLM层数。
    返回 (corrected_text, intent, target)：
    - intent ∈ {"silence","resume","chat"}（语义与改前完全一致，未变）
    - target ∈ {"kai","audience","teammate","self"}；无法判断时为 None
    - 控制指令命中规则 → 完全不调LLM（即时响应，且防止"先别说话"被改写）
    - 纠错关闭 / 文本过短 → 不调LLM，intent 交给上游规则兜底，target 用本地规则粗判
    - 失败/解析异常 → 文本回退原文，intent 至少给 "chat"，target 回退本地规则，链路不崩
    """
    t = (text or "").strip()
    if not t:
        return "", "chat", None
    # 规则优先：静音/恢复关键词，秒回且不冒险改写指令（target 用本地规则顺带判一下，不影响元指令）
    if _match_keyword(t, MUTE_KEYWORDS):
        return t, "silence", _infer_target_by_rules(t)
    if _match_keyword(t, RESUME_KEYWORDS):
        return t, "resume", _infer_target_by_rules(t)
    rule_target = _infer_target_by_rules(t)
    # 纠错关闭或过短：不值得为此多调一次云LLM，intent 交给上游规则判定，target 用本地规则
    if not _asr_correct_enabled or len(t) <= CONV_ASR_CORRECT_MIN_LEN:
        return t, None, rule_target
    try:
        # 喂给判断的额外信息：最近2条私聊（对话连续性）+ 场景标记（游戏中/聊天中）
        recent = conv_recent(2)
        prompt = ADV_ASR_ROUTE_PROMPT.format(
            asr_text=t,
            conv_recent=recent or "（无）",
            scene=_adv_scene_tag(t, recent),
        )
        out = _llm_conv(prompt, temperature=0.0, max_tokens=80,
                        thinking={"type": "disabled"})
        out = (out or "").strip()
        if not out:
            return t, None, _refine_target_with_context(rule_target, t, recent, rule_target)
        # 三行解析：逐行摘标签，剩下的就是修正后的句子（模型调换行序/标签与正文粘连也能兼容）
        intent, target, rest = None, None, []
        for ln in [x.strip() for x in out.splitlines() if x.strip()]:
            tok, rem = _split_leading_label(ln, ("silence", "resume", "chat"))
            if tok:
                if intent is None:
                    intent = tok
                if not rem.strip():
                    continue
                ln = rem
            tok, rem = _split_leading_label(ln, _ADV_TARGETS, _ADV_TARGET_ALIAS)
            if tok:
                if target is None:
                    target = tok
                if not rem.strip():
                    continue
                ln = rem
            if ln.strip():
                rest.append(ln.strip())
        corrected = "".join(rest).strip().strip("“”\"'")
        # 防御：结果为空/异常膨胀(>原文2倍+6)时用原文
        if corrected and len(corrected) > len(t) * 2 + 6:
            corrected = ""
        target = _merge_target(target, rule_target, t)
        target = _refine_target_with_context(target, t, recent, rule_target)
        if (corrected and corrected != t) or target:
            print(f"[ADV·纠错+路由] {t} → {corrected or t} | intent={intent or 'chat'} | target={target or 'unknown'}")
        return (corrected or t), (intent or "chat"), target
    except Exception as e:
        print(f"[ADV·纠错+路由异常] {e}")
    return t, "chat", rule_target

# ═══════════════════════════════════════════════════════════════════════
# 【后台调度线程启动】（kai.py启动时调用）
# 归属：ADV｜生命周期
# ═══════════════════════════════════════════════════════════════════════

def start_scheduler():
    """启动主动开口/圆场调度线程（与VAD监听线程并行）"""
    threading.Thread(target=_scheduler_loop, daemon=True, name="adv_scheduler").start()
    print("[ADV] 主动开口调度器已启动")
