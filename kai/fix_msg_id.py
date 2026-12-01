# -*- coding: utf-8 -*-
"""fix_msg_id.py — 修 messages / user_chat_history 的 id 主键（让 id 重新=rowid）

【为什么】这两张表的 DDL 是 `id INTEGER`，**少了 PRIMARY KEY** —— 只有
`INTEGER PRIMARY KEY` 才是 SQLite 的 rowid 别名。少了它，插入不写 id 就留 NULL
（实测 messages 1400/1828、user_chat_history 908/1202 为 NULL），
于是任何 `ORDER BY id DESC` / 按 id 分页都取不到最新数据（9-20 起就是这个状态）。
`server.py` 的查询**早已全部改用 rowid**，所以线上功能不受影响；
本脚本修的是**表结构本身**，让 id 重新有意义（外部工具、手工查询、将来新代码都不用再记这条坑）。

【怎么做】建新表（id 作主键）→ 按原 rowid 灌数据（id=rowid，**rowid 原样保留**）→ 删旧表 → 改名。
整件事在**一个事务**里；任何一步失败自动回滚。其余列一字不动。

【用法】
    python fix_msg_id.py            # 演练：事务内做完所有验证后**回滚**，库里无改动
    python fix_msg_id.py --apply    # 真修：先自动备份 live_msg.db，再提交

【安全性】server.py 每次操作都是新建连接 + timeout=2.0 + 带重试 + try/except，
所以本脚本那一瞬间的写锁最多被它重试掉，不会丢消息。仍建议**停播时**执行。
"""
import os
import shutil
import sqlite3
import sys
import time

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_msg.db")
TABLES = ("messages", "user_chat_history")
APPLY = ("--apply" in sys.argv)


def digest(c, t, cols):
    """整表指纹：按 rowid 取所有列（id 列用 rowid 代替）→ 校验"内容一字未动 + rowid 未变"。"""
    import hashlib
    h = hashlib.sha256()
    sel = ",".join(("rowid" if x == "id" else '"%s"' % x) for x in cols)
    for row in c.execute('SELECT %s FROM "%s" ORDER BY rowid' % (sel, t)):
        h.update(repr(row).encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def main():
    print("库: %s" % DB)
    print("模式: %s\n" % ("真修（先备份再提交）" if APPLY else "演练（做完验证后回滚，不改库）"))
    if not os.path.exists(DB):
        print("[!!] 找不到 live_msg.db"); return 1
    if APPLY:
        bak = DB + ".bak_idfix_" + time.strftime("%m%d_%H%M%S")
        shutil.copyfile(DB, bak)
        print("[OK] 已备份 → %s\n" % bak)

    c = sqlite3.connect(DB, timeout=10.0)
    c.execute("PRAGMA busy_timeout=8000")
    plan = {}
    for t in TABLES:
        row = c.execute("SELECT sql FROM sqlite_master WHERE name=?", (t,)).fetchone()
        if not row:
            print("  跳过 %s（表不存在）" % t); continue
        ddl = row[0]
        if "PRIMARY KEY" in ddl.upper():
            print("  跳过 %s（已经是主键，不用修）" % t); continue
        cols = [r[1] for r in c.execute("PRAGMA table_info(%s)" % t)]
        plan[t] = (ddl, cols,
                   c.execute('SELECT COUNT(*) FROM "%s"' % t).fetchone()[0],
                   c.execute('SELECT COUNT(*) FROM "%s" WHERE id IS NULL' % t).fetchone()[0],
                   digest(c, t, cols))
        print("  待修 %-20s 行=%-6d id NULL=%-6d 指纹=%s" % (t, plan[t][2], plan[t][3], plan[t][4]))
    if not plan:
        print("\n没有需要修的表。"); c.close(); return 0

    c.execute("BEGIN IMMEDIATE")
    try:
        for t, (ddl, cols, n0, nul0, dig0) in plan.items():
            new = (ddl.replace('CREATE TABLE "%s"' % t, 'CREATE TABLE "%s_new"' % t)
                      .replace("CREATE TABLE %s" % t, 'CREATE TABLE "%s_new"' % t)
                      .replace("id INTEGER,", "id INTEGER PRIMARY KEY,", 1))
            if "INTEGER PRIMARY KEY" not in new:
                raise RuntimeError("%s 的 DDL 替换失败：%s" % (t, ddl[:120]))
            c.execute(new)
            cl = ",".join('"%s"' % x for x in cols)
            sel = ",".join(("rowid" if x == "id" else '"%s"' % x) for x in cols)
            c.execute('INSERT INTO "%s_new" (%s) SELECT %s FROM "%s"' % (t, cl, sel, t))
            c.execute('DROP TABLE "%s"' % t)
            c.execute('ALTER TABLE "%s_new" RENAME TO "%s"' % (t, t))

        print("\n  ── 事务内验证 ──")
        ok = True
        for t, (ddl, cols, n0, nul0, dig0) in plan.items():
            ddl2 = c.execute("SELECT sql FROM sqlite_master WHERE name=?", (t,)).fetchone()[0]
            n = c.execute('SELECT COUNT(*) FROM "%s"' % t).fetchone()[0]
            nul = c.execute('SELECT COUNT(*) FROM "%s" WHERE id IS NULL' % t).fetchone()[0]
            bad = c.execute('SELECT COUNT(*) FROM "%s" WHERE id != rowid' % t).fetchone()[0]
            pk = "INTEGER PRIMARY KEY" in ddl2.upper()
            same = (digest(c, t, cols) == dig0)
            newest = c.execute('SELECT id FROM "%s" ORDER BY id DESC LIMIT 1' % t).fetchone()
            good = pk and n == n0 and nul == 0 and bad == 0 and same
            ok = ok and good
            print("    %-20s PK=%-5s 行 %d→%d  id NULL %d→%d  id!=rowid=%d  内容未动=%s  最新id=%s  %s"
                  % (t, pk, n0, n, nul0, nul, bad, same, newest[0] if newest else "-",
                     "✓" if good else "✗"))
        if APPLY and ok:
            c.commit(); print("\n[OK] 已提交（表结构已修好）")
        else:
            c.rollback()
            print("\n%s" % ("[演练通过] 已回滚，库里无任何改动 —— 要真修请加 --apply"
                            if ok else "[!!] 验证不过，已回滚"))
        return 0 if ok else 1
    except Exception as e:
        c.rollback()
        print("\n[!!] 异常已回滚: %s" % e)
        return 1
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main())
