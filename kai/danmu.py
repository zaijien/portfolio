# ═══════════════════════════════════════════════════════════════════════
# 【模块】文件头总览
# 说明：弹幕流：B站直播间blivedm长连接，抓取弹幕/礼物/SC/上舰/进场，双推8082(入库)+8081(kai处理)
# 归属：采集层
# ═══════════════════════════════════════════════════════════════════════

from public_config import config_value
import asyncio
import aiohttp
import blivedm
import requests
# ====================== 配置区 ======================
# ═══════════════════════════════════════════════════════════════════════
# 【模块】配置区
# 说明：房间号/Cookie(真实UID识别)/8082与8081地址/自身UID过滤/唤醒词
# 归属：采集层
# ═══════════════════════════════════════════════════════════════════════

ROOM_ID = config_value('KAI_BILI_ROOM_ID', 0)
# ╔══════════════════════════════════════════════════════════════╗
# ║  ⚠️ B站COOKIE（真实UID识别用，与kai.py的BILI_COOKIE同一份）    ║
# ║  👉 失效时浏览器复制新cookie替换下行引号内内容，两个文件一起换  ║
# ╚══════════════════════════════════════════════════════════════╝
COOKIE = config_value('KAI_BILI_COOKIE', "")
BRIDGE_URL = "http://127.0.0.1:8082"
KAI_API_URL = "http://127.0.0.1:8081"
HTTP_TIMEOUT = 10   # 统一超时10秒
SELF_UID = config_value('KAI_BILI_SELF_UID', 0)  # 楷发弹幕所用账号的UID(当前小号)：该账号的弹幕/礼物不归档、不触发回复(避免自己发的独白被当成水友记忆)
WAKE_WORDS = ["@楷", "楷", "小楷"]  # 关键词触发判定（与kai.py WAKE_WORDS保持一致）：命中=弹幕入库归档；未命中=只进全局缓冲供感知，不入库
# ===================================================
def _make_uid(numeric_uid, username):
    """优先用B站数字UID做唯一标识(全局唯一不撞库)，拿不到时降级用昵称"""
    try:
        if numeric_uid and int(numeric_uid) > 0:
            return f"name_{numeric_uid}"
    except (TypeError, ValueError):
        pass
    return f"name_{username}"
# ═══════════════════════════════════════════════════════════════════════
# 【模块】事件回调处理
# 说明：弹幕(关键词标记)→8082+8081；礼物/SC/上舰→8082+8081；进场→仅8081(主动模式欢迎)
# 归属：采集层
# ═══════════════════════════════════════════════════════════════════════

class MyHandler(blivedm.BaseHandler):
    # 弹幕回调
    def _on_danmaku(self, client, message):
        if getattr(message, 'uid', 0) == SELF_UID: return  # 自己账号的弹幕(独白/测试)不处理
        username = message.uname
        content = message.msg
        # 优先使用弹幕流自带数字UID(需配置COOKIE)，拿不到(未登录/失效)时降级昵称
        uid = _make_uid(getattr(message, 'uid', 0), username)
        print(f"【弹幕】uid={uid} | {username}: {content}")
        hit_keyword = any(w in content for w in WAKE_WORDS)
        payload_8082 = {"username": username, "content": content, "keyword": hit_keyword}
        payload_kai = {"username": username, "content": content, "uid": uid}
        try:
            requests.post(f"{BRIDGE_URL}/danmu", json=payload_8082, timeout=HTTP_TIMEOUT)
        except Exception as e:
            print(f"弹幕推送8082失败：{e}")
        try:
            requests.post(f"{KAI_API_URL}/api/danmu", json=payload_kai, timeout=HTTP_TIMEOUT)
        except Exception as e:
            print(f"弹幕推送kai(8081)失败：{e}")
    # 礼物回调
    def _on_gift(self, client, message):
        if getattr(message, 'uid', 0) == SELF_UID: return  # 自己账号的礼物不处理
        username = message.uname
        gift_name = message.gift_name
        num = message.num
        uid = _make_uid(getattr(message, 'uid', 0), username)
        print(f"【礼物】uid={uid} | {username} 赠送 {gift_name} ×{num}")
        payload_8082 = {"username": username, "gift_name": gift_name, "num": num}
        payload_kai = {"username": username, "gift_name": gift_name, "num": num, "uid": uid}
        try:
            requests.post(f"{BRIDGE_URL}/gift", json=payload_8082, timeout=HTTP_TIMEOUT)
        except Exception as e:
            print(f"礼物推送8082失败：{e}")
        try:
            requests.post(f"{KAI_API_URL}/api/gift", json=payload_kai, timeout=HTTP_TIMEOUT)
        except Exception as e:
            print(f"礼物推送kai(8081)失败：{e}")
    # SC醒目留言
    def _on_super_chat(self, client, message):
        if getattr(message, 'uid', 0) == SELF_UID: return  # 自己账号的SC不处理
        username = message.uname
        content = message.msg
        price = message.price
        uid = _make_uid(getattr(message, 'uid', 0), username)
        print(f"【SC】uid={uid} | {username} ¥{price}: {content}")
        payload_8082 = {"username": username, "msg": content, "price": price}
        payload_kai = {"username": username, "msg": content, "price": price, "uid": uid}
        try:
            requests.post(f"{BRIDGE_URL}/superchat", json=payload_8082, timeout=HTTP_TIMEOUT)
        except Exception as e:
            print(f"SC推送8082失败：{e}")
        try:
            requests.post(f"{KAI_API_URL}/api/superchat", json=payload_kai, timeout=HTTP_TIMEOUT)
        except Exception as e:
            print(f"SC推送kai(8081)失败：{e}")
    # 大航海上舰
    def _on_guard_buy(self, client, message):
        if getattr(message, 'uid', 0) == SELF_UID: return  # 自己账号的上舰不处理
        username = message.uname
        guard_name = message.guard_name
        uid = _make_uid(getattr(message, 'uid', 0), username)
        print(f"【大航海】uid={uid} | {username} 开通 {guard_name}")
        payload_8082 = {"username": username, "guard_name": guard_name}
        payload_kai = {"username": username, "guard_name": guard_name, "uid": uid}
        try:
            requests.post(f"{BRIDGE_URL}/guard", json=payload_8082, timeout=HTTP_TIMEOUT)
        except Exception as e:
            print(f"上舰推送8082失败：{e}")
        try:
            requests.post(f"{KAI_API_URL}/api/guard", json=payload_kai, timeout=HTTP_TIMEOUT)
        except Exception as e:
            print(f"上舰推送kai(8081)失败：{e}")

    # 进场事件回调(观众进入直播间)
    def _on_interact_word_v2(self, client, message):
        try:
            uid_n = getattr(message, 'uid', 0)
            if uid_n == SELF_UID: return  # 自己账号不处理
            if getattr(message, 'msg_type', 0) != 1: return  # 仅进场(msg_type=1)，关注/分享不触发
            username = getattr(message, 'username', '') or getattr(message, 'uname', '')
            uid_s = _make_uid(uid_n, username)
            print(f"【进场】uid={uid_s} | {username}")
            requests.post(f"{KAI_API_URL}/api/enter", json={"username": username, "uid": uid_s}, timeout=HTTP_TIMEOUT)
        except Exception as e:
            print(f"进场推送kai(8081)失败：{e}")

# ═══════════════════════════════════════════════════════════════════════
# 【模块】Cookie检测
# 说明：启动时校验B站登录态，失效降级昵称并告警
# 归属：采集层
# ═══════════════════════════════════════════════════════════════════════

def check_cookie():
    """启动时检测COOKIE是否有效，无效则警告(拿不到真实UID会降级昵称)"""
    if not COOKIE:
        print("[Cookie检测] danmu.py COOKIE 未配置，弹幕UID将降级为昵称(可能撞库)")
        return
    try:
        d = requests.get("https://api.bilibili.com/x/web-interface/nav",
                         headers={"Cookie": COOKIE, "User-Agent": "Mozilla/5.0 Chrome/120.0"}, timeout=10).json()
        if d.get("code") == 0 and d.get("data", {}).get("isLogin"):
            print(f"[Cookie检测] 登录有效，账号: {d['data'].get('uname')}（弹幕将携带真实UID）")
        else:
            print(f"[Cookie检测] COOKIE 已失效！请更新 danmu.py 配置区 COOKIE（与kai.py BILI_COOKIE保持一致）")
    except Exception as e:
        print(f"[Cookie检测] 检测失败: {e}")

# ═══════════════════════════════════════════════════════════════════════
# 【模块】程序主入口
# 说明：blivedm连接直播间(带cookie拿真实UID)，长驻监听
# 归属：启动
# ═══════════════════════════════════════════════════════════════════════

async def main():
    check_cookie()
    session = aiohttp.ClientSession(cookies={k: v for k, _, v in
                                            [item.strip().partition("=") for item in COOKIE.split(";") if item.strip()]})
    client = blivedm.BLiveClient(ROOM_ID, session=session)
    handler = MyHandler()
    client.set_handler(handler)
    client.start()
    print(f"[OK] blivedm 启动成功，监听房间：{ROOM_ID}（带cookie，可拿真实UID）")
    try:
        await client.join()
    finally:
        try:
            await client.stop_and_close()
            await session.close()
        except Exception:
            pass

if __name__ == '__main__':
    asyncio.run(main())
