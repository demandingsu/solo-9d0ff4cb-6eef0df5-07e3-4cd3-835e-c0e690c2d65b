"""修复回归测试：同毫秒先后、改回原音、旧库迁移与旧谱推理、多版联合判定。

背景：旧实现用毫秒时间戳字符串比较（created_at > issued_at）判定“发谱后是否
动过该音”，同毫秒的改动会漏判，导致稍后处理的勘误把发谱后的改动覆盖。
新实现用全局单调事件序号（event_seq / issues.seq / score_edits.seq）定先后；
迁移前的旧版分谱（is_legacy=1）改用快照实音与改音审计链推理，判不清即冲突注明。
"""
import sqlite3

from app import services
from app.db import get_db, init_db


def _force_same_ms(db, version, note_no):
    """把指定发谱事件与其后该音的改音事件改成完全相同的毫秒时间戳。"""
    ts = "2026-12-01T00:00:00.000+00:00"
    db.execute("UPDATE issues SET issued_at=? WHERE version=?", (ts, version))
    db.execute(
        "UPDATE score_edits SET created_at=? WHERE note_no=? AND old_pitch IS NOT NULL",
        (ts, note_no),
    )
    db.commit()


def test_same_millisecond_edit_after_issue_conflicts(app, db):
    """发谱与发谱后的改音同毫秒：序号仍能判清，勘误冲突且不覆盖。"""
    services.upsert_note(db, 1, 60)
    services.upsert_note(db, 2, 62)
    services.issue_part(db, "降B(+2)", 2)
    db.commit()
    services.upsert_note(db, 1, 61)  # 发谱后改音1
    db.commit()
    _force_same_ms(db, 1, 1)

    result = services.process_errata(db, [
        {"version": 1, "note_no": 1, "new_notated_pitch": 69},  # 折回67，应冲突
        {"version": 1, "note_no": 2, "new_notated_pitch": 66},  # 折回64，应合并
    ])
    assert result["conflict_count"] == 1
    assert result["merged_count"] == 1
    assert services.get_note(db, 1)["real_pitch"] == 61  # 没有被错误覆盖成67
    assert services.get_note(db, 2)["real_pitch"] == 64
    conflict = result["conflicts"][0]
    assert conflict["note_no"] == 1 and "发谱后已改动" in conflict["reason"]


def test_same_millisecond_revert_to_original_still_conflicts(app, db):
    """发谱后改音又改回原音（含同毫秒）：即使现值等于快照音也必须报冲突。"""
    services.upsert_note(db, 1, 60)
    services.issue_part(db, "降B(+2)", 2)
    db.commit()
    services.upsert_note(db, 1, 65)
    db.commit()
    services.upsert_note(db, 1, 60)  # 改回原音
    db.commit()
    _force_same_ms(db, 1, 1)

    result = services.process_errata(db, [
        {"version": 1, "note_no": 1, "new_notated_pitch": 69},
    ])
    assert result["conflict_count"] == 1
    assert result["merged_count"] == 0
    assert services.get_note(db, 1)["real_pitch"] == 60
    assert "发谱后已改动" in result["conflicts"][0]["reason"]


def test_event_seq_is_strictly_ordered(app, db):
    """发谱与改音共用单调序号：先发生的事件序号更小，同毫秒也不乱序。"""
    services.upsert_note(db, 1, 60)          # seq 1（初始录入）
    v = services.issue_part(db, "p", 2)      # seq 2（发谱）
    db.commit()
    services.upsert_note(db, 1, 61)          # seq 3（发谱后改音）
    db.commit()
    issue = services.get_issue(db, v)
    edit = db.execute(
        "SELECT seq FROM score_edits WHERE note_no=1 AND old_pitch=60"
    ).fetchone()
    assert issue["seq"] < edit["seq"]
    assert issue["is_legacy"] == 0


def test_multi_version_any_touched_preserves_note(app, db):
    """同一音的勘误涉及多版：任一版发出后改过该音，整音保留现值，他音照常。"""
    services.upsert_note(db, 1, 60)
    services.upsert_note(db, 2, 62)
    services.issue_part(db, "v1(+2)", 2)
    db.commit()
    services.upsert_note(db, 1, 63)  # 只在 v1 发谱后、v2 发谱前改音1
    db.commit()
    services.issue_part(db, "v2(-5)", -5)
    db.commit()

    result = services.process_errata(db, [
        {"version": 1, "note_no": 1, "new_notated_pitch": 69},  # 折回67
        {"version": 2, "note_no": 1, "new_notated_pitch": 62},  # 折回67（一致）
        {"version": 1, "note_no": 2, "new_notated_pitch": 64},  # 音2干净，折回62
    ])
    assert result["conflict_count"] == 2
    assert result["merged_count"] == 1
    assert services.get_note(db, 1)["real_pitch"] == 63  # 整音保留
    assert services.get_note(db, 2)["real_pitch"] == 62  # 同批他音照常


# ------------------------------------------------------------ 旧库迁移

def _build_legacy_db(path):
    """用迁移前的旧表结构手工建库，覆盖三类旧谱判定场景与一条历史批次。"""
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE notes(note_no INTEGER PRIMARY KEY, real_pitch INTEGER NOT NULL,
                       updated_at TEXT NOT NULL);
    CREATE TABLE issues(version INTEGER PRIMARY KEY, label TEXT NOT NULL,
                        shift INTEGER NOT NULL, issued_at TEXT NOT NULL);
    CREATE TABLE part_snapshots(version INTEGER NOT NULL, note_no INTEGER NOT NULL,
        notated_pitch INTEGER NOT NULL, real_pitch INTEGER NOT NULL,
        PRIMARY KEY(version, note_no));
    CREATE TABLE errata(id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL,
        version INTEGER NOT NULL, note_no INTEGER NOT NULL, new_notated_pitch INTEGER NOT NULL,
        folded_pitch INTEGER, status TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL);
    CREATE TABLE score_edits(id INTEGER PRIMARY KEY AUTOINCREMENT, note_no INTEGER NOT NULL,
        old_pitch INTEGER, new_pitch INTEGER NOT NULL, created_at TEXT NOT NULL);
    """)
    t0, t1, t2, t3 = (
        "2026-11-01T10:00:00.000+00:00",
        "2026-11-01T10:00:01.000+00:00",
        "2026-11-01T10:00:02.000+00:00",
        "2026-11-01T10:00:03.000+00:00",
    )
    for no, pit in [(1, 60), (2, 62), (3, 64), (4, 65)]:
        c.execute("INSERT INTO notes VALUES(?,?,?)", (no, pit, t0))
        c.execute(
            "INSERT INTO score_edits(note_no,old_pitch,new_pitch,created_at)"
            " VALUES(?,?,?,?)", (no, None, pit, t0))
    c.execute("INSERT INTO issues VALUES(1,'降B单簧管',2,?)", (t1,))
    c.execute(
        "INSERT INTO part_snapshots SELECT 1,note_no,real_pitch+2,real_pitch FROM notes")
    # 音2：发谱后明确改音（时间戳晚），可判 touched
    c.execute("UPDATE notes SET real_pitch=70, updated_at=? WHERE note_no=2", (t2,))
    c.execute(
        "INSERT INTO score_edits(note_no,old_pitch,new_pitch,created_at)"
        " VALUES(2,62,70,?)", (t2,))
    # 音3：与发谱同毫秒 64->66->64 往返，快照=现值=64，无法判清
    c.execute("UPDATE notes SET real_pitch=66, updated_at=? WHERE note_no=3", (t1,))
    c.execute(
        "INSERT INTO score_edits(note_no,old_pitch,new_pitch,created_at)"
        " VALUES(3,64,66,?)", (t1,))
    c.execute("UPDATE notes SET real_pitch=64, updated_at=? WHERE note_no=3", (t1,))
    c.execute(
        "INSERT INTO score_edits(note_no,old_pitch,new_pitch,created_at)"
        " VALUES(3,66,64,?)", (t1,))
    # 音4：发谱后没动，可判 clean
    c.execute(
        "INSERT INTO errata(batch_id,version,note_no,new_notated_pitch,folded_pitch,"
        "status,reason,created_at) VALUES('oldbatch0001',1,4,67,65,'merged','历史批次',?)",
        (t3,))
    c.commit()
    c.close()


def test_legacy_db_migration_and_verdicts(app, tmp_path):
    legacy_path = tmp_path / "legacy.db"
    _build_legacy_db(str(legacy_path))
    init_db(str(legacy_path))  # 触发迁移

    app.config["DB_PATH"] = str(legacy_path)
    with app.app_context():
        db = get_db()
        issue = services.get_issue(db, 1)
        assert issue["is_legacy"] == 1 and issue["seq"] is not None
        # 历史事件全部回填了序号且不重复
        seqs = [r[0] for r in db.execute("SELECT seq FROM issues WHERE seq IS NOT NULL")]
        seqs += [r[0] for r in db.execute("SELECT seq FROM score_edits WHERE seq IS NOT NULL")]
        assert len(seqs) == len(set(seqs))

        assert services._verdict_legacy(db, 2, issue) == "touched"
        assert services._verdict_legacy(db, 3, issue) == "unknown"
        assert services._verdict_legacy(db, 4, issue) == "clean"

        result = services.process_errata(db, [
            {"version": 1, "note_no": 2, "new_notated_pitch": 72},  # 冲突：已动过
            {"version": 1, "note_no": 3, "new_notated_pitch": 67},  # 冲突：判不清
            {"version": 1, "note_no": 4, "new_notated_pitch": 68},  # 合并：干净
        ])
        assert result["merged_count"] == 1
        assert result["conflict_count"] == 2
        reasons = " ".join(c["reason"] for c in result["conflicts"])
        assert "发谱后已改动" in reasons
        assert "无法判清" in reasons
        notes = {r["note_no"]: r["real_pitch"] for r in services.list_notes(db)}
        assert notes == {1: 60, 2: 70, 3: 64, 4: 66}

        # 旧批次与旧谱快照仍可查
        old = services.get_batch(db, "oldbatch0001")
        assert len(old) == 1 and old[0]["status"] == "merged"
        snap = {r["note_no"]: r["notated_pitch"]
                for r in services.get_snapshot(db, 1)}
        assert snap == {1: 62, 2: 64, 3: 66, 4: 67}


def test_legacy_same_ms_resolvable_by_snapshot(app, tmp_path):
    """旧库同毫秒改音但未改回快照音：快照能定位，判 touched 而非 unknown。"""
    p = tmp_path / "legacy2.db"
    c = sqlite3.connect(p)
    c.executescript("""
    CREATE TABLE notes(note_no INTEGER PRIMARY KEY, real_pitch INTEGER NOT NULL,
                       updated_at TEXT NOT NULL);
    CREATE TABLE issues(version INTEGER PRIMARY KEY, label TEXT NOT NULL,
                        shift INTEGER NOT NULL, issued_at TEXT NOT NULL);
    CREATE TABLE part_snapshots(version INTEGER NOT NULL, note_no INTEGER NOT NULL,
        notated_pitch INTEGER NOT NULL, real_pitch INTEGER NOT NULL,
        PRIMARY KEY(version, note_no));
    CREATE TABLE errata(id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL,
        version INTEGER NOT NULL, note_no INTEGER NOT NULL, new_notated_pitch INTEGER NOT NULL,
        folded_pitch INTEGER, status TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL);
    CREATE TABLE score_edits(id INTEGER PRIMARY KEY AUTOINCREMENT, note_no INTEGER NOT NULL,
        old_pitch INTEGER, new_pitch INTEGER NOT NULL, created_at TEXT NOT NULL);
    """)
    ts = "2026-11-02T10:00:00.000+00:00"
    c.execute("INSERT INTO notes VALUES(1,61,?)", (ts,))
    c.execute(
        "INSERT INTO score_edits(note_no,old_pitch,new_pitch,created_at)"
        " VALUES(1,NULL,60,?)", (ts,))
    c.execute("INSERT INTO issues VALUES(1,'p',2,?)", (ts,))
    c.execute("INSERT INTO part_snapshots VALUES(1,1,62,60)")
    c.execute(
        "INSERT INTO score_edits(note_no,old_pitch,new_pitch,created_at)"
        " VALUES(1,60,61,?)", (ts,))
    c.commit()
    c.close()

    init_db(str(p))
    app.config["DB_PATH"] = str(p)
    with app.app_context():
        db = get_db()
        issue = services.get_issue(db, 1)
        assert services._verdict_legacy(db, 1, issue) == "touched"
        result = services.process_errata(db, [
            {"version": 1, "note_no": 1, "new_notated_pitch": 63}])
        assert result["conflict_count"] == 1
        assert services.get_note(db, 1)["real_pitch"] == 61


def test_migration_is_idempotent(app, tmp_path):
    legacy_path = tmp_path / "legacy3.db"
    _build_legacy_db(str(legacy_path))
    init_db(str(legacy_path))
    app.config["DB_PATH"] = str(legacy_path)
    with app.app_context():
        db = get_db()
        before = db.execute("SELECT last_value FROM event_seq").fetchone()["last_value"]
        init_db(str(legacy_path))  # 再来一次
        after = db.execute("SELECT last_value FROM event_seq").fetchone()["last_value"]
        assert before == after
        legacy_flags = [r[0] for r in db.execute(
            "SELECT is_legacy FROM issues ORDER BY version")]
        assert legacy_flags == [1]
