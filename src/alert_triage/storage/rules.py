"""规则历史：每个 (规则 id, 版本) 第一次加载时的内容。

用途有两个：
- 保证版本号的含义不变：同一个 (id, version) 内容不能变，版本号只能往上走。
  检查逻辑在各规则模块里，这里只负责读写。
- RCA 时能查到事件记录的 (id, version) 当时具体是什么规则。

只追加，不提供修改和删除。
"""

import sqlite3
from datetime import datetime

from alert_triage.storage.sqlite import to_db_time, transaction


class RuleHistoryRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def known(self, kind: str) -> dict[tuple[str, int], str]:
        """某类规则（如 "fingerprint"）所有加载过的版本：(id, version) -> 内容。"""
        rows = self._conn.execute(
            "SELECT rule_id, version, content FROM rule_versions WHERE kind = ?", (kind,)
        )
        return {(row["rule_id"], row["version"]): row["content"] for row in rows}

    def register(self, kind: str, entries: list[tuple[str, int, str]], now: datetime) -> None:
        """登记 (id, version, 内容)。已登记过的版本保持原样（包括第一次加载的时间）。"""
        with transaction(self._conn):
            self._conn.executemany(
                """
                INSERT OR IGNORE INTO rule_versions (kind, rule_id, version, content, first_loaded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                [(kind, rule_id, version, content, to_db_time(now)) for rule_id, version, content in entries],
            )
