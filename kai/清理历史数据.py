import sqlite3
import os

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DB_FILE = os.path.join(BASE_DIR, "live_msg.db")

def clean_chat_history():
    conn = sqlite3.connect(DB_FILE, timeout=2.0)
    cur = conn.cursor()
    # 只清空原始对话流水，保留摘要、好感表
    cur.execute("DELETE FROM user_chat_history;")
    conn.commit()
    cnt = cur.execute("SELECT COUNT(*) FROM user_chat_history").fetchone()[0]
    print(f"清理完成，user_chat_history剩余记录数：{cnt}")
    conn.close()

if __name__ == "__main__":
    print("⚠即将清空全部user_chat_history原始对话记录！摘要、好感数据保留。")
    inp = input("确认输入 yes 执行清理：")
    if inp.strip() == "yes":
        clean_chat_history()
        print("✅清理完毕，重启server.py生效。")
    else:
        print("❌已取消清理")
