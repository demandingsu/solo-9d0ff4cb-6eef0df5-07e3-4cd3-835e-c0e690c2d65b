-- 谱务勘误系统数据库结构
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- 一个声部的总谱：按固定音符编号保存实音（MIDI 半音数，60 = C4）
CREATE TABLE IF NOT EXISTS notes (
    note_no     INTEGER PRIMARY KEY,
    real_pitch  INTEGER NOT NULL CHECK (real_pitch BETWEEN 0 AND 127),
    updated_at  TEXT NOT NULL
);

-- 全局事件序号：发谱与改音在写事务内串行取号，
-- 用单调序号定义“实际发生先后”，同毫秒的操作也不会乱序。
CREATE TABLE IF NOT EXISTS event_seq (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    last_value  INTEGER NOT NULL DEFAULT 0
);

-- 每次发分谱生成一个版号；shift = 记谱音 - 实音 的半音差（可正可负）
-- seq        ：发谱事件的全局序号（新库必填）
-- is_legacy  ：迁移前的老版分谱，同毫秒先后无法用序号复原，需快照推理
CREATE TABLE IF NOT EXISTS issues (
    version     INTEGER PRIMARY KEY,
    label       TEXT NOT NULL,
    shift       INTEGER NOT NULL,
    issued_at   TEXT NOT NULL,
    seq         INTEGER,
    is_legacy   INTEGER NOT NULL DEFAULT 0
);

-- 发谱时刻的整份快照：旧版按号查看原样，不随后续改音变化
CREATE TABLE IF NOT EXISTS part_snapshots (
    version         INTEGER NOT NULL,
    note_no         INTEGER NOT NULL,
    notated_pitch   INTEGER NOT NULL,
    real_pitch      INTEGER NOT NULL,
    PRIMARY KEY (version, note_no),
    FOREIGN KEY (version) REFERENCES issues(version)
);

-- 勘误批次处理结果（含被驳回的冲突条目，全程留痕）
CREATE TABLE IF NOT EXISTS errata (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id          TEXT NOT NULL,
    version           INTEGER NOT NULL,
    note_no           INTEGER NOT NULL,
    new_notated_pitch INTEGER NOT NULL,
    folded_pitch      INTEGER,
    status            TEXT NOT NULL CHECK (status IN ('merged', 'conflict')),
    reason            TEXT,
    created_at        TEXT NOT NULL
);

-- 总谱实音修改审计：用于判断“发谱后该音有没有被动过”
-- seq：改音事件的全局序号，与 issues.seq 同域可比（新库必填）
CREATE TABLE IF NOT EXISTS score_edits (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    note_no     INTEGER NOT NULL,
    old_pitch   INTEGER,
    new_pitch   INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    seq         INTEGER
);

CREATE INDEX IF NOT EXISTS idx_errata_batch ON errata(batch_id);
CREATE INDEX IF NOT EXISTS idx_snap_version ON part_snapshots(version);
-- seq 相关索引由 db.py 迁移在补齐列之后创建（旧库升级时列尚不存在）
