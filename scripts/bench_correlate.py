"""关联引擎的基准测试：单指纹风暴的 drain 速度。

风暴里同一指纹的告警成千上万，drain 时每条告警都要查"同一条告警的 resolved / firing"。
这些查询必须走索引，否则处理一个指纹的时间随告警数平方增长。这个脚本用来确认这一点：
告警数放大 10 倍，处理速度应当基本不变。

用法：
    python scripts/bench_correlate.py                 # 默认 1000 和 10000 条
    python scripts/bench_correlate.py --counts 50000

数据库建在临时目录里，跑完自动删除。结果和磁盘、操作系统有关，只看量级。
"""

import argparse
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from alert_triage.clock import FakeClock
from alert_triage.correlate.engine import CorrelationEngine
from alert_triage.correlate.dependencies import load_graph
from alert_triage.correlate.rules import load_rules as load_correlate_rules
from alert_triage.fingerprint.compute import fingerprint
from alert_triage.fingerprint.rules import load_rules as load_fingerprint_rules
from alert_triage.ingest.model import Alert
from alert_triage.ingest.quality import label_hash
from alert_triage.storage.alerts import AlertRepository
from alert_triage.storage.sqlite import connect

RULES = Path(__file__).parents[1] / "rules"
T0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def run(count: int) -> float:
    fp_rules = load_fingerprint_rules(RULES / "fingerprint.toml")
    rulebooks = {
        "correlate": SimpleNamespace(rules=load_correlate_rules(RULES / "correlate.toml")),
        "dependencies": SimpleNamespace(graph=load_graph(RULES / "dependencies.toml")),
    }
    with tempfile.TemporaryDirectory() as tmp:
        conn = connect(str(Path(tmp) / "bench.db"))
        clock = FakeClock(T0)
        engine = CorrelationEngine(conn, rulebooks, clock)
        repo = AlertRepository(conn)
        alerts = []
        for i in range(count):  # 风暴：同一个告警名，来自 count 个不同的 pod
            labels = {"service": "checkout-api", "alertname": "HighLatency", "severity": "P2", "pod": f"pod-{i}"}
            alerts.append(Alert(
                status="firing", labels=labels, annotations={}, starts_at=T0 - timedelta(minutes=1),
                ends_at=None, source="bench", label_hash=label_hash(labels), received_at=T0,
            ))
        for i in range(0, count, 100):  # 按 Alertmanager 的方式一个请求 100 条
            pairs = [(a, fingerprint(a, fp_rules)) for a in alerts[i:i + 100]]
            repo.save_batch("bench", pairs)
            for _, fp in pairs:
                engine.submit(fp.fingerprint)
        start = time.perf_counter()
        engine.drain()
        elapsed = time.perf_counter() - start
        conn.close()
    return elapsed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--counts", type=int, nargs="+", default=[1000, 10000])
    args = parser.parse_args()
    for count in args.counts:
        elapsed = run(count)
        print(f"{count} alerts on one fingerprint: drain {elapsed:.2f}s -> {count / elapsed:,.0f} alerts/s")


if __name__ == "__main__":
    main()
