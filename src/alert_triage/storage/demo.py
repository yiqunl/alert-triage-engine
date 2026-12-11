"""演示用的"清空数据"（demo 模块的 reset）。SQL 都在这里（根目录第 11 条）。

只在显式打开开关（ALERT_TRIAGE_DEMO_RESET）时由 demo 接口调用，生产环境绝不能打开。
"""

import sqlite3

from alert_triage.storage.sqlite import transaction

# 按外键依赖的顺序删：引用别人的先删（通知引用时间线和事件，告警引用事件）
TABLES = ("notifications", "notify_cursor", "incident_timeline", "alerts", "incidents", "ingest_counters")


class DemoDataRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def reset(self) -> dict[str, int]:
        """一个事务里清空告警、事件、时间线、通知、通知游标和接入计数，返回每张表删了多少行。

        规则版本历史（rule_versions）保留：它保证同一个版本号永远指同一份规则（根目录第 13 条），
        清掉它等于放松这层保护。自增序号一起归零，清空后的第一个事件又是 INC-1；
        时间线序号和通知游标同时归零，通知器从头读新的时间线，不会跳过也不会重复。
        """
        deleted = {}
        with transaction(self._conn):
            for table in TABLES:
                deleted[table] = self._conn.execute(f"DELETE FROM {table}").rowcount
            self._conn.execute(
                f"DELETE FROM sqlite_sequence WHERE name IN ({', '.join('?' * len(TABLES))})", TABLES)
        return deleted
