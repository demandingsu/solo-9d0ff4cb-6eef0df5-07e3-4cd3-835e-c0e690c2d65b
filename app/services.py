"""核心业务逻辑：总谱维护、发谱快照、勘误批量折回与合并。

约定
----
* 音高一律用 MIDI 半音整数（0-127，60 = 中央 C）。
* 移调半音差 shift = 记谱音 - 实音，可正可负：
  记谱音 = 实音 + shift；勘误折回实音 = 改后记谱音 - shift。
* 每次发谱对整份总谱做快照，旧版永远按号查看原样。
* score_edits 记录总谱每一次实音变更。

先后判定（关键）
----------------
毫秒级时间戳在快速连续操作下可能相等，字符串比较会漏掉同毫秒的改音。
因此发谱（issues.seq）与改音（score_edits.seq）共用一个全局单调事件序号，
在写事务内通过 event_seq 原子取号：序号小的先发生，同毫秒也能判清。
迁移前的旧库没有序号，旧版分谱标记 is_legacy=1，改用“快照实音 + 审计链”
推理该音发谱后是否改过；能判清按原规则办，判不清按冲突保留现值并在批次注明。
"""
from __future__ import annotations

import sqlite3
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Literal


class ValidationError(ValueError):
    """表单级别的输入错误（整批无法解析时使用）。"""


# 发谱后是否改过该音的三态结论
Verdict = Literal["clean", "touched", "unknown"]


def utcnow() -> str:
    """带毫秒的 UTC ISO8601，定长可直接做字符串比较（仅用于展示与旧库兜底）。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def begin_write(db: sqlite3.Connection) -> None:
    """开启写事务。已在事务中则沿用（嵌套请求由外层提交）。"""
    if db.in_transaction:
        return
    db.execute("BEGIN IMMEDIATE")


def next_event_seq(db: sqlite3.Connection) -> int:
    """在当前写事务内原子领取全局事件序号。

    UPSERT 在写锁内完成，并发写入者串行排队，序号严格按提交/取锁顺序递增，
    从机制上消除“同毫秒时间戳相等导致先后漏判”。
    """
    db.execute(
        "INSERT INTO event_seq(id, last_value) VALUES (1, 1) "
        "ON CONFLICT(id) DO UPDATE SET last_value = last_value + 1"
    )
    row = db.execute("SELECT last_value FROM event_seq WHERE id = 1").fetchone()
    return row["last_value"]


# ---------------------------------------------------------------- 总谱

def list_notes(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT note_no, real_pitch, updated_at FROM notes ORDER BY note_no"
    ).fetchall()


def get_note(db: sqlite3.Connection, note_no: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT note_no, real_pitch, updated_at FROM notes WHERE note_no = ?",
        (note_no,),
    ).fetchone()


def upsert_note(db: sqlite3.Connection, note_no: int, real_pitch: int) -> bool:
    """录入或修改一个实音。返回 True 表示实际发生了变化。"""
    existing = get_note(db, note_no)
    if existing is None:
        now = utcnow()
        seq = next_event_seq(db)
        db.execute(
            "INSERT INTO notes(note_no, real_pitch, updated_at) VALUES (?, ?, ?)",
            (note_no, real_pitch, now),
        )
        db.execute(
            "INSERT INTO score_edits(note_no, old_pitch, new_pitch, created_at, seq)"
            " VALUES (?, NULL, ?, ?, ?)",
            (note_no, real_pitch, now, seq),
        )
        return True
    if existing["real_pitch"] == real_pitch:
        return False
    now = utcnow()
    seq = next_event_seq(db)
    db.execute(
        "UPDATE notes SET real_pitch = ?, updated_at = ? WHERE note_no = ?",
        (real_pitch, now, note_no),
    )
    db.execute(
        "INSERT INTO score_edits(note_no, old_pitch, new_pitch, created_at, seq)"
        " VALUES (?, ?, ?, ?, ?)",
        (note_no, existing["real_pitch"], real_pitch, now, seq),
    )
    return True


# ---------------------------------------------------------------- 发谱

def list_issues(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT version, label, shift, issued_at, seq, is_legacy"
        " FROM issues ORDER BY version"
    ).fetchall()


def get_issue(db: sqlite3.Connection, version: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT version, label, shift, issued_at, seq, is_legacy"
        " FROM issues WHERE version = ?",
        (version,),
    ).fetchone()


def issue_part(db: sqlite3.Connection, label: str, shift: int) -> int:
    """发一份分谱：取此刻整份总谱快照，记谱音 = 实音 + shift。返回新版号。"""
    row = db.execute("SELECT COALESCE(MAX(version), 0) + 1 AS v FROM issues").fetchone()
    version = row["v"]
    seq = next_event_seq(db)
    db.execute(
        "INSERT INTO issues(version, label, shift, issued_at, seq, is_legacy)"
        " VALUES (?, ?, ?, ?, ?, 0)",
        (version, label, shift, utcnow(), seq),
    )
    db.execute(
        """
        INSERT INTO part_snapshots(version, note_no, notated_pitch, real_pitch)
        SELECT ?, note_no, real_pitch + ?, real_pitch FROM notes
        """,
        (version, shift),
    )
    return version


def get_snapshot(db: sqlite3.Connection, version: int) -> list[sqlite3.Row]:
    return db.execute(
        """
        SELECT s.note_no, s.notated_pitch, s.real_pitch,
               i.shift, i.label, i.issued_at
        FROM part_snapshots s JOIN issues i ON i.version = s.version
        WHERE s.version = ? ORDER BY s.note_no
        """,
        (version,),
    ).fetchall()


# ---------------------------------------------------------------- 勘误

def _note_edits(db: sqlite3.Connection, note_no: int) -> list[sqlite3.Row]:
    """该音的全部改音记录，按实际先后（seq，缺失时退回 id）排列。"""
    return db.execute(
        "SELECT id, old_pitch, new_pitch, created_at, seq"
        " FROM score_edits WHERE note_no = ? ORDER BY COALESCE(seq, id)",
        (note_no,),
    ).fetchall()


def _verdict_modern(
    db: sqlite3.Connection, note_no: int, issue: sqlite3.Row, batch_seq: int
) -> Verdict:
    """新版分谱：用全局事件序号判定，同毫秒也能分清先后。

    改音事件序号满足 发谱序号 < 改音序号 <= 本批序号，即“发谱后、批次前动过”。
    """
    row = db.execute(
        "SELECT 1 FROM score_edits WHERE note_no = ?"
        " AND seq IS NOT NULL AND seq > ? AND seq <= ? LIMIT 1",
        (note_no, issue["seq"], batch_seq),
    ).fetchone()
    return "touched" if row is not None else "clean"


def _verdict_legacy(
    db: sqlite3.Connection, note_no: int, issue: sqlite3.Row
) -> Verdict:
    """旧版分谱（迁移前，无事件序号）：用快照实音与改音记录推理。

    思路：把该音的审计链按时间排序，枚举发谱事件在链上所有可能的插入位置，
    位置必须同时满足
      * 时间戳约束（早于发谱的改音只能在发谱前，晚于的只能在发谱后）；
      * 快照约束（插入位置处链上的实音必须等于快照里该音的实音）。
    所有可行位置结论一致即可判清；存在分歧则无法判清（unknown）。
    """
    snap = db.execute(
        "SELECT real_pitch FROM part_snapshots"
        " WHERE version = ? AND note_no = ?",
        (issue["version"], note_no),
    ).fetchone()
    if snap is None:
        # 快照里没有该音，调用方会先以“快照无此音”记冲突，不会走到这里
        return "unknown"
    snapshot_pitch = snap["real_pitch"]
    issued_at = issue["issued_at"]
    edits = _note_edits(db, note_no)

    # 没有任何改音记录（理论上快照存在就至少有初始录入；防御性处理）
    if not edits:
        return "clean"

    # 校验审计链连续性；断链则无法可靠重建发谱时刻的实音
    for idx, ed in enumerate(edits):
        if ed["old_pitch"] is not None and idx > 0 and ed["old_pitch"] != edits[idx - 1]["new_pitch"]:
            return "unknown"

    def time_ok_before(ed: sqlite3.Row) -> bool:
        # 该改音若放在发谱前，其时间戳不能晚于发谱
        return ed["created_at"] <= issued_at

    def time_ok_after(ed: sqlite3.Row) -> bool:
        # 该改音若放在发谱后，其时间戳不能早于发谱
        return ed["created_at"] >= issued_at

    # 发谱可插在链上位置 k（0..n）：edits[0:k] 在发谱前，edits[k:n] 在发谱后。
    # 插入位置 k 处的实音 = 第 k 条改音之后的值；k=0 时为第一条的起点。
    n = len(edits)
    verdicts: set[Verdict] = set()
    for k in range(n + 1):
        before = edits[:k]
        after = edits[k:]
        if not all(time_ok_before(e) for e in before):
            continue
        if not all(time_ok_after(e) for e in after):
            continue
        # 位置 k 处（发谱瞬间）链上实音：k>0 取第 k 条改音后的 new_pitch，
        # k=0 取第一条改音前的 old_pitch（即初始录入值）
        pitch_at_issue = edits[k - 1]["new_pitch"] if k > 0 else edits[0]["old_pitch"]
        if pitch_at_issue != snapshot_pitch:
            continue
        verdicts.add("touched" if after else "clean")

    if not verdicts:
        # 没有任何位置与快照吻合：数据已无法自洽解释，按无法判清处理
        return "unknown"
    if len(verdicts) == 1:
        return next(iter(verdicts))
    return "unknown"


def _verdict_for(
    db: sqlite3.Connection, note_no: int, issue: sqlite3.Row, batch_seq: int
) -> Verdict:
    if issue["is_legacy"]:
        return _verdict_legacy(db, note_no, issue)
    return _verdict_modern(db, note_no, issue, batch_seq)


def process_errata(
    db: sqlite3.Connection, entries: list[dict[str, int]]
) -> dict[str, Any]:
    """批量处理勘误。

    entries: [{"version": int, "note_no": int, "new_notated_pitch": int}, ...]
    同一事务内完成；BEGIN IMMEDIATE 保证并发批次串行化。
    同一个音的多条勘误折回一致、且涉及的每一版分谱发出后总谱都未动过该音，
    才合并写回一次；其余条目记为 conflict 并保留现值，同批其他音不受影响。
    旧版分谱无法判清“发谱后是否改过”时同样记冲突并在原因中注明。
    """
    if not entries:
        raise ValidationError("没有可处理的勘误条目")

    begin_write(db)
    try:
        batch_id = uuid.uuid4().hex[:12]
        # 本批在全局事件流中的上界序号：锁内领取，此后其他写入者排到本批之后，
        # 保证“发谱后是否动过”的判定与写回处在同一串行视图内，同毫秒也不漏判。
        batch_seq = next_event_seq(db)
        merged: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []

        # 按音符编号归组（同一音可能在不同调的分谱上各改一次）
        groups: dict[int, list[dict[str, int]]] = defaultdict(list)
        for e in entries:
            groups[e["note_no"]].append(e)

        def record(item: dict, status: str, reason: str | None, folded: int | None):
            db.execute(
                """
                INSERT INTO errata(batch_id, version, note_no, new_notated_pitch,
                                   folded_pitch, status, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (batch_id, item["version"], item["note_no"],
                 item["new_notated_pitch"], folded, status, reason, utcnow()),
            )

        for note_no in sorted(groups):
            items = groups[note_no]

            # 1) 逐条做静态校验并折回；无效条目各自记冲突，同音其余条目继续处理
            folded_items: list[tuple[dict, int, sqlite3.Row]] = []
            for item in items:
                version = item["version"]
                new_notated = item["new_notated_pitch"]
                issue = get_issue(db, version)
                if issue is None:
                    reason = f"版号 {version} 不存在"
                    record(item, "conflict", reason, None)
                    conflicts.append({**item, "reason": reason})
                    continue
                snap = db.execute(
                    "SELECT 1 FROM part_snapshots WHERE version=? AND note_no=?",
                    (version, note_no),
                ).fetchone()
                if snap is None:
                    reason = f"版号 {version} 的分谱中没有音符 {note_no}"
                    record(item, "conflict", reason, None)
                    conflicts.append({**item, "reason": reason})
                    continue
                folded = new_notated - issue["shift"]
                if not 0 <= folded <= 127:
                    reason = f"折回实音 {folded} 超出 MIDI 范围 0-127"
                    record(item, "conflict", reason, folded)
                    conflicts.append({**item, "reason": reason})
                    continue
                folded_items.append((item, folded, issue))

            if not folded_items:
                # 该音所有条目都不成立，无法合并（冲突已逐条记录）
                continue

            # 2) 同一音的改法折回后必须一致
            distinct = {folded for _, folded, _ in folded_items}
            if len(distinct) > 1:
                detail = "; ".join(
                    f"版号 {it['version']} 记谱 {it['new_notated_pitch']} → 实音 {f}"
                    for it, f, _ in folded_items
                )
                reason = f"同一音符折回结果不一致：{detail}"
                for item, folded, _ in folded_items:
                    record(item, "conflict", reason, folded)
                    conflicts.append({**item, "folded_pitch": folded, "reason": reason})
                continue

            target = folded_items[0][1]
            current = get_note(db, note_no)
            current_pitch = current["real_pitch"] if current else None

            # 3) 涉及的每一版分谱，逐一判定发谱后该音有没有被动过。
            #    新版按事件序号判；旧版按快照+审计链推理，可能判不清。
            touched_versions: list[int] = []
            unknown_versions: list[int] = []
            seen: set[int] = set()
            for _item, _folded, issue in folded_items:
                if issue["version"] in seen:
                    continue
                seen.add(issue["version"])
                verdict = _verdict_for(db, note_no, issue, batch_seq)
                if verdict == "touched":
                    touched_versions.append(issue["version"])
                elif verdict == "unknown":
                    unknown_versions.append(issue["version"])

            if touched_versions or unknown_versions:
                parts = []
                if touched_versions:
                    parts.append(
                        f"总谱在版号 {','.join(map(str, sorted(touched_versions)))} "
                        f"发谱后已改动该音"
                    )
                if unknown_versions:
                    parts.append(
                        f"旧版号 {','.join(map(str, sorted(unknown_versions)))} "
                        f"缺少事件序号，仅凭快照与改音记录无法判清发谱后是否改过该音"
                    )
                reason = "；".join(parts) + f"（现值 {current_pitch}），保留现值"
                for item, folded, _ in folded_items:
                    record(item, "conflict", reason, folded)
                    conflicts.append({**item, "folded_pitch": folded, "reason": reason})
                continue

            # 4) 一致且未被动过 → 整组合并写回一次
            if current_pitch == target:
                reason = f"折回后与现值 {current_pitch} 一致，无需改写"
                for item, folded, _ in folded_items:
                    record(item, "merged", reason, folded)
                    merged.append({**item, "folded_pitch": folded, "reason": reason})
                continue

            upsert_note(db, note_no, target)
            reason = (
                f"合并 {len(folded_items)} 条勘误，实音 {current_pitch} → {target}"
            )
            for item, folded, _ in folded_items:
                record(item, "merged", reason, folded)
                merged.append({**item, "folded_pitch": folded, "reason": reason})

        db.commit()
        return {
            "batch_id": batch_id,
            "total": len(entries),
            "merged_count": len(merged),
            "conflict_count": len(conflicts),
            "merged": merged,
            "conflicts": conflicts,
        }
    except Exception:
        db.rollback()
        raise


def list_errata_batches(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute(
        """
        SELECT batch_id,
               MIN(created_at) AS created_at,
               COUNT(*) AS item_count,
               SUM(status='merged') AS merged_count,
               SUM(status='conflict') AS conflict_count
        FROM errata GROUP BY batch_id ORDER BY MIN(id) DESC
        """
    ).fetchall()


def get_batch(db: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM errata WHERE batch_id=? ORDER BY id", (batch_id,)
    ).fetchall()
