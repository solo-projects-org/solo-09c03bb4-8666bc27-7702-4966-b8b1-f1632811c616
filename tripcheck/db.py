"""SQLite 存储:上传版本、核对记录、已发布日报、许可期台账。"""

import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    biz_date TEXT NOT NULL,              -- 业务日期 YYYY-MM-DD
    kind TEXT NOT NULL CHECK (kind IN ('departures', 'receipts')),
    uploaded_at TEXT NOT NULL,
    source TEXT,                         -- 文件名 / 粘贴 / 样例
    payload TEXT NOT NULL                -- JSON 行数据
);
CREATE INDEX IF NOT EXISTS idx_uploads_date_kind ON uploads (biz_date, kind, id);

CREATE TABLE IF NOT EXISTS reconciliations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    biz_date TEXT NOT NULL,
    departures_upload_id INTEGER NOT NULL,  -- 核对时点的出场表版本
    receipts_upload_id INTEGER NOT NULL,    -- 核对时点的收车表版本
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,                   -- balanced / unbalanced / total_mismatch
    detail TEXT NOT NULL                    -- JSON 核对结果
);
CREATE INDEX IF NOT EXISTS idx_recon_date ON reconciliations (biz_date, id);

CREATE TABLE IF NOT EXISTS reports (
    biz_date TEXT PRIMARY KEY,              -- 同日唯一, 发布成功即替换
    reconciliation_id INTEGER NOT NULL,
    published_at TEXT NOT NULL,
    detail TEXT NOT NULL                    -- JSON 日报快照
);

CREATE TABLE IF NOT EXISTS ledgers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site TEXT NOT NULL,                     -- 消纳场名
    period_start TEXT NOT NULL,             -- 许可期起日(含)
    period_end TEXT NOT NULL,               -- 许可期止日(含, 须已结束)
    trip_limit INTEGER NOT NULL,            -- 许可期累计车次上限
    missing_cap INTEGER NOT NULL,           -- 缺报日统一的单日车次上界
    status TEXT NOT NULL,                   -- building / active / failed / replaced
    created_at TEXT NOT NULL,
    activated_at TEXT,
    report_count INTEGER,                   -- 启用时纳入的期内日报数
    error TEXT                              -- 建账失败原因
);
-- 任一时刻至多一份 active(现行)台账, 由建账/启用逻辑保证

CREATE TABLE IF NOT EXISTS ledger_entries (
    ledger_id INTEGER NOT NULL,
    biz_date TEXT NOT NULL,
    trips INTEGER,                          -- 当日该场实报车次; NULL = 缺报
    PRIMARY KEY (ledger_id, biz_date)
);
"""


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DB_PATH"])
        g.db.row_factory = sqlite3.Row
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()
