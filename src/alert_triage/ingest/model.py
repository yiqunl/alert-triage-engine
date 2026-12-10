"""内部告警模型（根目录 CLAUDE.md 第 0 条）。

Alert = Prometheus 单条告警结构 + 接入元数据。元数据不放进 labels，
否则每次都会变的值会破坏指纹和 label_hash。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Status = Literal["firing", "resolved"]


@dataclass(frozen=True)
class Alert:
    # —— Prometheus 单条告警结构 ——
    status: Status
    labels: dict[str, str]
    annotations: dict[str, str]
    starts_at: datetime
    ends_at: datetime | None  # 未结束时为 None

    # —— 接入元数据 ——
    source: str
    label_hash: str  # 全部 labels 的哈希，用于判重；不是关联指纹
    received_at: datetime  # 处理时间，来自 Clock
    quality_flags: tuple[str, ...] = ()
    source_fingerprint: str | None = None  # 发送方自带的 fingerprint，只用于排查对照

    @property
    def event_time(self) -> datetime:
        """事件时间：firing 取开始时间，resolved 取恢复时间。"""
        if self.status == "resolved" and self.ends_at is not None:
            return self.ends_at
        return self.starts_at


@dataclass(frozen=True)
class Rejection:
    """一条无法接收的告警：在批量中的位置 + 原因。"""

    index: int
    reason: str
