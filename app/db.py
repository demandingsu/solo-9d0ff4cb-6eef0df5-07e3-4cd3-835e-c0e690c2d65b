"""SQLite 连接与初始化。"""
import os
import sqlite3

from flask import g

DB_PATH = os.environ.get("SCORE_DB", "/data/score.db")
SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "schema.sql")


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        from flask import current_app

        path = current_app.config["DB_PATH"]
        conn = sqlite3.connect(path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        g.db = conn
    return g.db


def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    # init_db 的迁移连接未设 row_factory，PRAGMA 返回元组，列名在第 2 列
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate(conn: sqlite3.Connection) -> None:
    """对旧版库做幂等升级：补事件序号列/表，回填历史事件序号。

    旧库的发谱与改音只有毫秒级时间戳，同毫秒跨表先后无法复原：
    * 新列/新表缺失时补齐；
    * 历史发谱与改音按 (时间戳, 表, id) 合并排序，统一回填 seq；
    * 迁移前已存在的版号标记 is_legacy=1，勘误时走快照推理判定。
    """
    issue_cols = _table_columns(conn, "issues")
    edit_cols = _table_columns(conn, "score_edits")

    if "seq" not in issue_cols:
        conn.execute("ALTER TABLE issues ADD COLUMN seq INTEGER")
    if "is_legacy" not in issue_cols:
        conn.execute(
            "ALTER TABLE issues ADD COLUMN is_legacy INTEGER NOT NULL DEFAULT 0"
        )
    if "seq" not in edit_cols:
        conn.execute("ALTER TABLE score_edits ADD COLUMN seq INTEGER")

    conn.execute(
        "CREATE TABLE IF NOT EXISTS event_seq ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), last_value INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_issues_seq ON issues(seq)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_edits_seq ON score_edits(seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_edits_note ON score_edits(note_no)"
    )

    # 只在尚未回填过时执行；回填后 event_seq 一定有行。
    seeded = conn.execute("SELECT 1 FROM event_seq WHERE id = 1").fetchone()
    if seeded is not None:
        return

    # 历史事件统一排序：时间戳为主，同毫秒时发谱排在改音之前
    # （保守默认；真实先后由勘误时的快照推理兜底，判不清即注明）。
    events: list[tuple[str, int, str]] = []
    for r in conn.execute("SELECT version, issued_at FROM issues ORDER BY version"):
        events.append((r["issued_at"], 0, r["version"]))
    for r in conn.execute("SELECT id, created_at FROM score_edits ORDER BY id"):
        events.append((r["created_at"], 1, r["id"]))
    events.sort(key=lambda x: (x[0], x[1], x[2]))

    for seq, (_ts, kind, row_id) in enumerate(events, start=1):
        if kind == 0:
            conn.execute(
                "UPDATE issues SET seq = ?, is_legacy = 1 WHERE version = ?",
                (seq, row_id),
            )
        else:
            conn.execute(
                "UPDATE score_edits SET seq = ? WHERE id = ?", (seq, row_id)
            )

    conn.execute(
        "INSERT INTO event_seq(id, last_value) VALUES (1, ?)", (len(events),)
    )


def init_db(path: str = DB_PATH):
    """建库/升级（幂等）。容器启动入口与测试共用。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        with open(SCHEMA_PATH, encoding="utf-8") as f:
            conn.executescript(f.read())
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


def init_app(app):
    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db(app.config["DB_PATH"])
