"""SQLite 连接与建表。

数据库文件不提交到 git；服务启动时调用 connect() 自动建表。测试用 ":memory:"。
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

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
    -- 关联指纹：接入时按当时的规则算好存下，之后不再重算（规则变更不改写历史，第 13 条）
    fingerprint              TEXT    NOT NULL,
    fingerprint_rule_id      TEXT    NOT NULL,
    fingerprint_rule_version INTEGER NOT NULL,
    -- 关联结果（第 16 条）：由 correlate 写入
    -- 空 = 还没处理（在队列里）；held = 8b 聚合中待定；两者都算守恒等式里的"待定"
    outcome            TEXT    CHECK (outcome IN ('attached', 'suppressed', 'held')),
    incident_id        INTEGER REFERENCES incidents(id),  -- 一条告警最多属于一个事件
    suppress_reason    TEXT,  -- 被抑制的原因，抑制数按原因始终可见（根目录第 5 条）
    CHECK (outcome IS NOT 'attached' OR incident_id IS NOT NULL),
    CHECK (suppress_reason IS NULL OR outcome = 'suppressed'),
    -- 幂等键（根目录第 2 条）：撞上这个索引就是重复投递
    UNIQUE (source, label_hash, starts_at, status)
);
-- 一个联合索引服务两类查询（每多一个索引，每次写入都要多更新一份，风暴时直接拖慢落库）：
-- - correlate 按指纹查告警、查某指纹下待定的告警：直接定位；
-- - 崩溃恢复找出所有待定（outcome 为空或 held）的告警：扫这个索引，不回表，只在启动时做一次。
CREATE INDEX IF NOT EXISTS alerts_by_fingerprint ON alerts (fingerprint, outcome);
-- 8c 判断"事件里的告警是否全部恢复"：按事件找每个成员（来源 + label_hash）最近的一条。
-- 也服务于以后的"事件详情 / RCA 列出这个事件的告警"。
-- 部分索引：新告警落库时 incident_id 都是空，不进这个索引，接入的写入不为它付代价；
-- 只有关联时归入事件（UPDATE）才写索引，这一步在后台 drain 里，不在接入路径上。
CREATE INDEX IF NOT EXISTS alerts_by_incident ON alerts (incident_id, source, label_hash)
    WHERE incident_id IS NOT NULL;

-- 接入计数，按来源分开统计。与 alerts 表没有外键，靠同一事务保持一致。
CREATE TABLE IF NOT EXISTS ingest_counters (
    source TEXT    NOT NULL,
    name   TEXT    NOT NULL,  -- received / accepted / duplicate / rejected
    value  INTEGER NOT NULL,
    PRIMARY KEY (source, name)
);

-- 事件。时间都是处理时间（来自 Clock），UTC。
CREATE TABLE IF NOT EXISTS incidents (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,  -- 对外显示为 INC-<id>
    fingerprint              TEXT    NOT NULL,
    service                  TEXT    NOT NULL,  -- 指纹里必有的两个标签，冗余存一份，
    alertname                TEXT    NOT NULL,  -- 方便展示和通知路由
    status                   TEXT    NOT NULL CHECK (status IN ('open', 'ack', 'resolved')),
    severity                 TEXT    NOT NULL,  -- 当前严重度，只升不降
    manual_lock              INTEGER NOT NULL DEFAULT 0,
    flapping                 INTEGER NOT NULL DEFAULT 0,
    opened_at                TEXT    NOT NULL,
    acked_at                 TEXT,
    resolved_at              TEXT,
    recovered_at             TEXT,              -- 所有告警都恢复的时刻；仍有 firing 时为空
    -- 命中的规则（根目录第 13 条），开事件时写入，之后不改
    fingerprint_rule_id      TEXT    NOT NULL,
    fingerprint_rule_version INTEGER NOT NULL,
    correlate_rule_id        TEXT,
    correlate_rule_version   INTEGER,
    parent_id                INTEGER REFERENCES incidents(id),  -- 二级关联的父事件
    recurrence_of            INTEGER REFERENCES incidents(id)   -- 被锁事件关闭后复发时指向原事件
);
-- 不加"同一指纹只能有一个未关闭事件"的唯一约束：拆分会产生两个同指纹的未关闭事件
CREATE INDEX IF NOT EXISTS incidents_by_fingerprint ON incidents (fingerprint, status);

-- 事件时间线：只追加，repository 不提供修改和删除。
CREATE TABLE IF NOT EXISTS incident_timeline (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,  -- 同一时刻多条记录时决定先后
    incident_id INTEGER NOT NULL REFERENCES incidents(id),
    at          TEXT    NOT NULL,  -- 处理时间
    kind        TEXT    NOT NULL,
    actor       TEXT    NOT NULL,  -- 'system' 或操作人
    detail      TEXT    NOT NULL   -- JSON
);
CREATE INDEX IF NOT EXISTS timeline_by_incident ON incident_timeline (incident_id, id);

-- 规则历史：每个 (规则 id, 版本) 第一次加载时的内容。只追加。
-- 保证"同一个版本号永远指同一份规则"，事件里记录的 (id, version) 才有意义（根目录第 13 条）。
CREATE TABLE IF NOT EXISTS rule_versions (
    kind            TEXT    NOT NULL,  -- 规则类别：fingerprint（之后还有 correlate）
    rule_id         TEXT    NOT NULL,
    version         INTEGER NOT NULL,
    content         TEXT    NOT NULL,  -- 规则内容（除 id、version 外）的规范化 JSON
    first_loaded_at TEXT    NOT NULL,
    PRIMARY KEY (kind, rule_id, version)
);

-- 通知（notify N2）：时间线上每一条需要通知或被抑制的变化，一行一个决定。
-- 时间线当发件箱：timeline_id 唯一，同一条变化不会通知两次。
-- 收件团队和团队文件版本在做决定时写下：团队文件以后改了，历史仍然准确（根目录第 13 条）。
CREATE TABLE IF NOT EXISTS notifications (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    timeline_id     INTEGER NOT NULL UNIQUE REFERENCES incident_timeline(id),
    incident_id     INTEGER NOT NULL REFERENCES incidents(id),
    at              TEXT    NOT NULL,  -- 做决定的处理时间
    kind            TEXT    NOT NULL,  -- 触发它的时间线条目类别
    outcome         TEXT    NOT NULL CHECK (outcome IN ('sent', 'suppressed')),
    level           TEXT,              -- sent：page / ticket / info
    teams           TEXT,              -- sent：收件团队，JSON 数组
    message         TEXT,
    suppress_reason TEXT,              -- suppressed：原因（根目录第 5 条，按原因计数可见）
    teams_version   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS notifications_by_incident ON notifications (incident_id);

-- 通知器读到时间线的哪一条（只有一行）。和通知记录在同一个事务里推进：不重复、不漏。
CREATE TABLE IF NOT EXISTS notify_cursor (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    last_timeline_id INTEGER NOT NULL
);
"""


def to_db_time(value: datetime) -> str:
    """时间统一存成固定精确到微秒的 ISO 字符串，保证字符串比较（UNIQUE、MAX）与时间先后一致。"""
    return value.isoformat(timespec="microseconds")


def from_db_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """可嵌套的事务。所有 repository 的写方法都用它，不直接用 `with conn`。

    - 最外层负责 BEGIN 和 COMMIT；出错（任何异常）整体 ROLLBACK，异常照常抛出。
    - 已经在事务里时，内层什么都不做，直接并入外层：单独调用一个 repository 方法时
      它自己就是一个事务；correlate 把"更新事件"和"写告警 outcome"包在一个外层事务里时，
      它们合成一个事务，崩溃时要么都完成、要么都没发生。
    - 为什么不能用 `with conn`：它在退出时总是提交，嵌套时内层会把外层做到一半的工作提前提交。
    - 内层出错不会单独回滚，异常交给最外层决定（本项目不在事务中途吞掉异常，不需要 SAVEPOINT）。
    """
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def connect(path: str) -> sqlite3.Connection:
    """打开数据库、开启 WAL 和外键检查、确保表存在。"""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")  # SQLite 默认不检查外键，每个连接都要打开
    conn.execute("PRAGMA journal_mode=WAL")  # 内存数据库会忽略，返回 memory
    # WAL 模式下 NORMAL 是 SQLite 官方推荐搭配：不再每次提交都 fsync。
    # 程序崩溃不丢数据；整机断电可能丢最近一小段已提交的数据（数据库不会损坏）。
    # 实测写入能力约提升 7 倍（scripts/bench_ingest.py）。取舍见 design-journal。
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    return conn
