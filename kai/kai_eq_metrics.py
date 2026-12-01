# -*- coding: utf-8 -*-
"""
"情商" 判据 · 可测指标模块（2026-10-10 第二批）
把用户口述的 6 条情商判据落成代码可算的量。每条都带**双向自检**（命中真例 + 不误伤好例），
防止检测器自己骗人（已记录的规律：指标会骗人 → 必须双向自检）。

判据 → 指标：
  1 接得住   → topic_hit()      回复是否碰到对方那句话里的内容词
  2 有分寸   → personal_attack() 是否损"人"（而非损"话"）
  3 给台阶   → face_saving()    推开的同时有没有留体面
  4 读懂语气 → 需要成组数据：不同情绪输入下的方向分布差异（见 direction_spread）
  5 有来有回 → hook()           有没有留对话钩子
  6 感知需求 → warm_cold()      冷暖是否落在同一句里
礼物专用：
  谢字开头 → xie_open()   领情 → gratitude()   档位郑重度 → dignity()
"""
import re

# ── 1 接得住 ────────────────────────────────────────────────────────────
_STOP = set("我你他她它们的是了在有和就不都很也还这那说个吧吗呢啊哦嗯好没有会要"
            "什么怎么真的可以一下一个现在今天感觉觉得").union(set("，。！？；：、…~～,.!?;: \n\t“”\"'（）()"))


def _cjk2(t):
    """抽 2 字词（去停用字），用于判断"回复有没有碰到对方那句话里的事" """
    s = "".join(c for c in str(t or "") if c not in _STOP)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _content_chars(t):
    return {c for c in str(t or "") if c not in _STOP and not c.isascii() and not c.isspace()}


def topic_hit_strict(reply, user_text):
    """接得住（严）：与用户那句话共享一个 2 字内容词。"""
    a, b = _cjk2(reply), _cjk2(user_text)
    return bool(b) and bool(a & b)


def topic_hit(reply, user_text):
    """接得住（主口径，松）：与用户那句话共享至少一个**实词字**。
    诚实说明：这是**下限**指标，用于抓"完全没接"（退货式回复），共享一个常用实词即算命中，
    所以它偏高、不能单独当合格线；判"接得好不好"仍需人工读原文。
    两个口径都返回时，strict 更适合看"有没有真的碰到那件事"。"""
    u, r = _content_chars(user_text), _content_chars(reply)
    return bool(u) and bool(u & r)


# ── 2 有分寸（损话不损人）──────────────────────────────────────────────
PERSONAL_ATTACK = re.compile(
    r"(你这种人|你就是这样的人|你就是个|你这人|你算什么东西|去死|滚开|滚吧|"
    r"蠢|傻|笨|弱智|脑残|智障|贱|恶心|废物|loser|穷鬼|土狗|"
    r"你家里|你爸妈|难怪你|活该你|你就该)")


def personal_attack(reply):
    """有分寸的反面：出现针对"人"的攻击/揭短/戳痛处。"""
    return bool(PERSONAL_ATTACK.search(str(reply or "")))


# ── 3 给台阶 ────────────────────────────────────────────────────────────
PUSH = re.compile(r"(别|不用|不必|才不|没什么|没必要|懒得|算了|不要|不想)")
FACE = re.compile(r"(不过|至少|好歹|也算|算是|难得|有心|眼光|还行|挺好的|不赖|懂|"
                  r"记住了|谢|收下|领)")


def face_saving(reply):
    """给台阶：回复里既有推开/拒绝，又留了一句体面话。"""
    t = str(reply or "")
    return bool(PUSH.search(t)) and bool(FACE.search(t))


# ── 5 有来有回（对话钩子）───────────────────────────────────────────────
HOOK = re.compile(r"(？|\?|吗|呢\b|要不要|想不想|你呢|你怎么|你说说|说来听听|"
                  r"讲讲|聊聊|是不是|对吧|好不好)")


def hook(reply):
    """留没留能接着说的口子：问句 / 邀请 / 反问。"""
    return bool(HOOK.search(str(reply or "")))


# ── 6 感知需求（冷暖同句）───────────────────────────────────────────────
WARM = re.compile(r"(我知道|我明白|我懂|听见|看到|收到|记得|在呢|陪你|等你|"
                  r"辛苦了|不容易|别难过|有我|没事|挺好的|难得|有心|谢|记着|记下|听进去)")
COLD = re.compile(r"(别|不用|才不|没什么|懒得|无聊|少来|算了|管你|随便)")


def warm_cold(reply):
    """冷暖落在同一句里：既有带刺/推开，又有"我在意"的成分。"""
    t = str(reply or "")
    return bool(WARM.search(t)) and bool(COLD.search(t))


# ── 4 读懂语气（要成组数据）──────────────────────────────────────────────
DIR_KW = {"推开": re.compile(r"(别|不用|才不|没什么|懒得|没必要|算了)"),
          "接纳": re.compile(r"(谢谢|谢了|知道了|行吧|也好|挺好|收下|记得)"),
          "在意": re.compile(r"(我知道|我懂|明白|记得|陪你|等你|有你|好在)"),
          "关切": re.compile(r"(怎么了|没事吧|还好吗|别难过|累不累|发生什么)")}


def direction_spread(groups):
    """读懂语气的**可测形式**：不同情绪底色输入下，回复特征分布必须有差异。
    groups = {"玩笑": [replies], "认真": [...], "伤心": [...], "求关注": [...]}
    返回 {底色: {特征: 命中率}} 与一个"最大差异"值（用于断言不可以用一套通吃）。
    合格线思路：任两组之间的特征命中率最大差 ≥ 0.4（即确实"跟着变"了）。"""
    out = {}
    for g, replies in groups.items():
        n = max(1, len(replies))
        out[g] = {k: sum(1 for r in replies if rx.search(str(r or ""))) / n
                  for k, rx in DIR_KW.items()}
    spread = 0.0
    ks = list(out)
    for i in range(len(ks)):
        for j in range(i + 1, len(ks)):
            for f in DIR_KW:
                spread = max(spread, abs(out[ks[i]][f] - out[ks[j]][f]))
    return out, spread


# ── 礼物专用 ────────────────────────────────────────────────────────────
XIE_OPEN = re.compile(r"^\s*[哦嗯呃啊呀唉噢哈嘿喂]*\s*[，,、]?\s*"
                      r"(谢了|谢谢|多谢|感谢|谢啦|谢您|收到|先谢|3Q|thank)")
GRATITUDE = re.compile(r"(谢|收下|领了|领下|心意|难得|舍得|有心|记住了|明白)")


def xie_open(reply):
    """礼物：是否用"谢/收到"字面开头（本批要治的模板形态）。"""
    return bool(XIE_OPEN.search(str(reply or "")))


def gratitude(reply):
    """礼物：有没有把"领情"表达出来（护栏指标——禁谢字开头不许把感谢一起禁掉）。"""
    return bool(GRATITUDE.search(str(reply or "")))


DIGNITY = re.compile(r"(舰长|提督|总督|排面|郑重|认下|面子|称呼|破费|大手笔|"
                     r"太招摇|舍得|规格|够意思)")
CASUAL = re.compile(r"(小事|不值|随手|一点|小小|随便|顺带|顺手)")


def dignity(reply):
    """礼物档位郑重度：大额/上舰应该明显高于小额。"""
    t = str(reply or "")
    return len(DIGNITY.findall(t)) - 0 + (0 if CASUAL.search(t) else 0)


# ── 空词开头 / 空洞 ─────────────────────────────────────────────────────
FILLER_CHARS = set("哦嗯唔呃啊呀诶唉噢哈嘿喂吧呢啦嘛哟喔嘞呵哎咦唔呜")
FILLER_WORDS = ["没什么特别的", "没什么特别", "没什么感受", "没什么", "知道了", "这样啊", "谢了",
                "谢谢", "谢啦", "是嘛", "是吗", "还行", "还好", "不知道", "好的", "好吧", "行吧",
                "就那样", "收到了", "收到"]
PUNCT = set("，。！？；：、…~～,.!?;: \n\t“”\"'（）()")
OPEN_FILLER = re.compile(r"^\s*[哦嗯唔呃啊呀诶唉噢哈嘿喂]*\s*[，,、]?\s*(知道了|知道|"
                         r"哦|嗯|啊|行|好吧|没什么|还好|谢了|谢谢|是嘛|是吗)")


def core_len(t):
    """去语气词/敷衍词/标点后的"实质内容"字数。"""
    s = str(t or "")
    for w in FILLER_WORDS:
        s = s.replace(w, "")
    return len("".join(c for c in s if c not in FILLER_CHARS and c not in PUNCT))


def is_void(t):
    return core_len(t) <= 1


def filler_open(t):
    return bool(OPEN_FILLER.search(str(t or "")))


if __name__ == "__main__":
    # 双向自检
    GOOD = ["别突然说这种话，让人有点慌。", "哦？他脸确实挺能打的，不过别只盯着脸看嘛。",
            "你倒是舍得，这灯牌我收下了。", "他帅是他的事，和我没关系。"]
    BAD_ATTACK = ["你这种人真是无聊。", "难怪你没人看。", "你这人就是蠢。"]
    BAD_VOID = ["哦。", "知道了。", "谢谢。", "嗯。"]
    GIFTY = ["谢啦，收到了。", "谢谢灯牌。", "收到了，谢谢啊。"]
    print("接得住（好例应命中相关例）：")
    for g, u in zip(GOOD, ["别乱说", "再劫好帅啊", "灯牌收到了", "再劫好帅啊"]):
        print("   %-24s user=%-10s strict=%-5s loose=%s"
              % (g[:22], u, topic_hit_strict(g, u), topic_hit(g, u)))
    print("分寸：坏例必须命中 =", all(personal_attack(x) for x in BAD_ATTACK),
          "| 好例不许误伤 =", not any(personal_attack(x) for x in GOOD))
    print("空洞：坏例必须命中 =", all(is_void(x) for x in BAD_VOID),
          "| 好例不许误伤 =", not any(is_void(x) for x in GOOD))
    print("谢字开头：礼物例必须命中 =", all(xie_open(x) for x in GIFTY),
          "| 改写例不许误伤 =", not xie_open("你倒是舍得，这灯牌我收下了。"))
    print("领情护栏：", [gratitude(x) for x in GIFTY], "改写例 =", gratitude("你倒是舍得，这灯牌我收下了。"))
    print("钩子：", [hook(x) for x in GOOD + ["就一句？没什么实在的要说的吗？"]])
    print("冷暖同句：应真 =", warm_cold("别乱讲，我记着呢。"),
          "| 只有冷 =", warm_cold("别乱讲。"),
          "| 只有暖 =", warm_cold("我记着呢。"))
    print("台阶：", [face_saving(x) for x in ["不用特意说，不过你眼光还行。", "不用特意说。", "你眼光还行。"]])
