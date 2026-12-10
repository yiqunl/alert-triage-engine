"""label_hash 计算与质量标记。"""

import hashlib
import json
from datetime import datetime, timedelta

# 时间戳比"现在"晚超过这个值，认为发送方时钟有问题。节点间漂移通常是秒级。
FUTURE_TOLERANCE = timedelta(minutes=1)

CLOCK_SUSPECT = "clock_suspect"


def label_hash(labels: dict[str, str]) -> str:
    """对全部 labels 计算哈希（根目录第 2 条）。

    按 key 排序后序列化，保证同样的 labels 顺序不同时结果相同。
    """
    canonical = json.dumps(labels, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def quality_flags(event_time: datetime, now: datetime) -> tuple[str, ...]:
    """根据事件时间和处理时间给出质量标记。标记只是信息，告警照常接收。

    告警是状态而不是事件（根目录第 10 条）：startsAt 在一小时前很正常，
    所以不检查"迟到"，只检查时间戳是否在未来——问题不可能在未来才开始。
    """
    if event_time > now + FUTURE_TOLERANCE:
        return (CLOCK_SUSPECT,)
    return ()
