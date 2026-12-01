"""SQLite 访问层：连接、迁移、完整性开关。

约定：
- 迁移只向前追加。已应用的迁移文件不得修改；修正用新编号的迁移文件。
- 每个迁移在单个事务内应用，并把登记写入 schema_migrations，二者原子提交。
- 连接默认开启外键；触发器已保证 event/run/prediction 只追加。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from store.timeutil import iso_ts, now

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

_SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    migration_id TEXT PRIMARY KEY,
    applied_at   TEXT NOT NULL
);
"""


def connect(db_path: str | Path, *, readonly: bool = False) -> sqlite3.Connection:
    """打开连接。默认创建父目录、开启外键与 WAL。"""
    path = Path(db_path)
    if readonly:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA journal_mode = WAL")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def applied_migrations(conn: sqlite3.Connection) -> list[str]:
    conn.executescript(_SCHEMA_MIGRATIONS_DDL)
    rows = conn.execute(
        "SELECT migration_id FROM schema_migrations ORDER BY migration_id"
    ).fetchall()
    return [row["migration_id"] for row in rows]


def apply_migrations(conn: sqlite3.Connection) -> list[str]:
    """应用尚未执行的迁移，返回本次新应用的 id 列表。"""
    applied = set(applied_migrations(conn))
    newly_applied: list[str] = []

    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        migration_id = sql_file.stem
        if migration_id in applied:
            continue
        body = sql_file.read_text(encoding="utf-8")
        # executescript 会先隐式提交并忽略外层事务，因此把 BEGIN/COMMIT 写进脚本本身，
        # 保证「建表 + 登记」原子生效：要么都成功，要么都不落库。
        script = (
            "BEGIN IMMEDIATE;\n"
            f"{body}\n"
            "INSERT INTO schema_migrations (migration_id, applied_at) "
            f"VALUES ('{migration_id}', '{iso_ts(now())}');\n"
            "COMMIT;\n"
        )
        # 迁移期关闭外键：重建表（DROP 父表）时子表会挡住，
        # 而 SQLite 不能在事务内切换该 pragma，只能包在 executescript 之外。
        # 运行期连接仍在 connect() 里打开外键，不受影响。
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.executescript(script)
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        newly_applied.append(migration_id)

    return newly_applied


def table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall()
    return [row["name"] for row in rows]


def trigger_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' ORDER BY name"
    ).fetchall()
    return [row["name"] for row in rows]
