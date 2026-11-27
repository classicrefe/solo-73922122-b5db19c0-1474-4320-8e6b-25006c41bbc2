"""SQLite 持久化层。

所有状态都落在 SQLite 里，应用进程不保存任何内存状态，
因此重启后罚时、待放名单、离席记录都还在。
"""
from __future__ import annotations

import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS penalties (
  id                   INTEGER PRIMARY KEY AUTOINCREMENT,
  player               TEXT NOT NULL,
  registered_second    INTEGER NOT NULL,   -- 登记时的比赛秒
  seq                  INTEGER NOT NULL,   -- 全局登记顺序（与进球共用，用于同秒排序）
  status               TEXT NOT NULL DEFAULT 'queued',  -- queued | active | ended
  start_second         INTEGER,            -- 开始计时
  scheduled_end_second INTEGER,            -- 计划结束 = start + 120
  actual_end_second    INTEGER,            -- 实际结束（到期或提前）
  end_reason           TEXT                -- expired | goal
);

CREATE TABLE IF NOT EXISTS goals (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  second INTEGER NOT NULL,
  seq    INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',   -- active | revoked
  note   TEXT
);

CREATE TABLE IF NOT EXISTS instructions (
  id                        INTEGER PRIMARY KEY AUTOINCREMENT,  -- 放人指令号
  penalty_id                INTEGER NOT NULL REFERENCES penalties(id),
  released_second           INTEGER NOT NULL,  -- 应放人的比赛秒（罚单结束时刻）
  reason                    TEXT NOT NULL,     -- expired | goal
  goal_id                   INTEGER REFERENCES goals(id),
  status                    TEXT NOT NULL DEFAULT 'pending',  -- pending | confirmed | superseded
  superseded_by_reversal_id INTEGER,
  created_reversal_id       INTEGER            -- 由哪次改判换发（NULL = 正常流程产生）
);

CREATE TABLE IF NOT EXISTS departures (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  instruction_id   INTEGER NOT NULL REFERENCES instructions(id),
  penalty_id       INTEGER NOT NULL REFERENCES penalties(id),
  confirmed_second INTEGER NOT NULL,           -- 确认离席时的比赛秒
  early_release    INTEGER NOT NULL            -- 是否提前放人（未服满 120 秒）
);

CREATE TABLE IF NOT EXISTS reversals (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  goal_id          INTEGER NOT NULL REFERENCES goals(id),
  requested_second INTEGER NOT NULL,
  status           TEXT NOT NULL DEFAULT 'pending',  -- pending | applied
  applied_second   INTEGER
);
"""


def db_path() -> str:
    return os.environ.get("PENALTY_DB", "penaltybox.db")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('clock_second', 0)")
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('seq', 0)")
        conn.commit()
    finally:
        conn.close()
