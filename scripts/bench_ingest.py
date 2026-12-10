"""接入落库的基准测试：比较 SQLite synchronous=FULL / NORMAL，以及每个事务的告警数。

只测存储层（repository.save_batch，含计数器），不经过 HTTP。--batch 模拟一个请求带几条告警
（接入是一个请求一个事务）；默认 1，即每条告警单独一个请求。
它回答的问题是"风暴时数据库写得过来吗"；端到端的风暴压测等场景生成器完成后再做。

用法：
    python scripts/bench_ingest.py              # 默认 5000 条
    python scripts/bench_ingest.py --count 20000
    python scripts/bench_ingest.py --count 20000 --batch 100

数据库建在临时目录里，跑完自动删除。结果和磁盘、操作系统有关，只看量级。
"""

import argparse
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alert_triage.fingerprint.compute import FingerprintResult
from alert_triage.ingest.model import Alert
from alert_triage.ingest.quality import label_hash
from alert_triage.storage.alerts import AlertRepository
from alert_triage.storage.sqlite import connect

FP = FingerprintResult("bench", "default", 1)  # 只测落库，指纹用固定值
T0 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


def storm(count: int) -> list[Alert]:
    """模拟风暴：同一个告警名，来自 count 个不同的 pod。"""
    alerts = []
    for i in range(count):
        labels = {"service": "checkout-api", "alertname": "HighLatency", "pod": f"pod-{i}"}
        alerts.append(
            Alert(
                status="firing",
                labels=labels,
                annotations={"summary": "p99 latency above 2s"},
                starts_at=T0,
                ends_at=None,
                source="bench",
                label_hash=label_hash(labels),
                received_at=T0 + timedelta(milliseconds=i),
            )
        )
    return alerts


def run(sync: str, alerts: list[Alert], batch: int) -> float:
    with tempfile.TemporaryDirectory() as tmp:
        conn = connect(str(Path(tmp) / "bench.db"))
        conn.execute(f"PRAGMA synchronous={sync}")  # 覆盖 connect 里的默认值，便于对比
        repo = AlertRepository(conn)
        start = time.perf_counter()
        for i in range(0, len(alerts), batch):
            repo.save_batch("bench", [(alert, FP) for alert in alerts[i:i + batch]])
        elapsed = time.perf_counter() - start
        conn.close()
    return elapsed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, default=5000)
    parser.add_argument("--batch", type=int, default=1, help="alerts per request (transaction)")
    args = parser.parse_args()

    alerts = storm(args.count)
    for sync in ("FULL", "NORMAL"):
        elapsed = run(sync, alerts, args.batch)
        print(
            f"synchronous={sync:<6}  {args.count} alerts, {args.batch} per transaction: "
            f"{elapsed:.2f}s -> {args.count / elapsed:,.0f} alerts/s"
        )


if __name__ == "__main__":
    main()
