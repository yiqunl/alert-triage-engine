"""SQLite 连接与建表。

数据库文件不提交到 git；服务启动时调用 connect() 自动建表。测试用 ":memory:"。
"""

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id                 INTEGER PRIMARY KEY,
    source             TEXT    NOT NULL,
    label_hash         TEXT    NOT NULL,
    starts_at          TEXT    NOT NULL,  -- UTC，固定格式的 ISO 字符串
    status             TEXT    NOT NULL,
    ends_at            TEXT,
    labels             TEXT    NOT NULL,  -- JSON
    annotations        TEXT    NOT NULL,  -- JSON
    quality_flags      TEXT    NOT NULL,  -- JSON
    source_ref         TEXT,              -- 发送方提供的引用（fingerprint / event_id），只用于排查
    first_received_at  TEXT    NOT NULL,
    last_received_at   TEXT    NOT NULL,
    delivery_count     INTEGER NOT NULL DEFAULT 1,
    -- 幂等键（根目录第 2 条）：撞上这个索引就是重复投递
    UNIQUE (source, label_hash, starts_at, status)
);

-- 接入计数，按来源分开统计。与 alerts 表没有外键，靠同一事务保持一致。
CREATE TABLE IF NOT EXISTS ingest_counters (
    source TEXT    NOT NULL,
    name   TEXT    NOT NULL,  -- received / accepted / duplicate / rejected
    value  INTEGER NOT NULL,
    PRIMARY KEY (source, name)
);
"""


def connect(path: str) -> sqlite3.Connection:
    """打开数据库、开启 WAL、确保表存在。"""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # 内存数据库会忽略，返回 memory
    # WAL 模式下 NORMAL 是 SQLite 官方推荐搭配：不再每次提交都 fsync。
    # 程序崩溃不丢数据；整机断电可能丢最近一小段已提交的数据（数据库不会损坏）。
    # 实测写入能力约提升 7 倍（scripts/bench_ingest.py）。取舍见 design-journal。
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    return conn
