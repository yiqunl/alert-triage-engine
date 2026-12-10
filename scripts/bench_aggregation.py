"""8b 聚合的基准测试：阈值以下的告警长时间待定时，每批的处理代价是否随时间累积。

待定的告警（outcome = held）每次 drain / tick 都要重新评估一遍。场景：50 个节点，阈值 100
（永远达不到），每批每个节点都来一次新的 firing，连续 N 批：

- flap：每个节点先 resolved、再开始新的一次 firing（正常的抖动）。已恢复的那几次立即抑制，
  每个节点只留一条待定，每批的代价应当基本不随批数增长。
- no-resolve：发送方只发新的 firing（新的 startsAt），从不发 resolved。旧的几次没有恢复信号，
  只能保留（宁可多开），每批代价随批数增长。正常的 Prometheus / Alertmanager 不会这样发。

用法：
    python scripts/bench_aggregation.py                    # 默认 20、40、80 批
    python scripts/bench_aggregation.py --batches 100 200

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
from alert_triage.correlate.rules import parse_rules
from alert_triage.fingerprint.compute import fingerprint
from alert_triage.fingerprint.rules import load_rules
from alert_triage.ingest.model import Alert
from alert_triage.ingest.quality import label_hash
from alert_triage.storage.alerts import AlertRepository
from alert_triage.storage.sqlite import connect

RULES = Path(__file__).parents[1] / "rules"
T0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
NODES = 50
CORRELATE_RULES = parse_rules({"rules": [{
    "id": "default", "version": 1, "priority": 0, "scope": {"global": True},
    "reopen_window_minutes": 30, "quiet_minutes": 5,
    "min_members": 100, "hold_minutes": 24 * 60, "escalate": [],
    "flap_window_minutes": 30, "flap_threshold": 3, "flap_expire_minutes": 60,
}]})


def alert(node: int, status: str, starts_at: datetime, ends_at: datetime | None, now: datetime) -> Alert:
    labels = {"service": "node", "alertname": "HighCPU", "severity": "P3", "pod": f"node-{node}"}
    return Alert(
        status=status, labels=labels, annotations={}, starts_at=starts_at, ends_at=ends_at,
        source="bench", label_hash=label_hash(labels), received_at=now,
    )


def run(batches: int, flap: bool) -> float:
    fp_rules = load_rules(RULES / "fingerprint.toml")
    with tempfile.TemporaryDirectory() as tmp:
        conn = connect(str(Path(tmp) / "bench.db"))
        clock = FakeClock(T0)
        rulebooks = {
            "correlate": SimpleNamespace(rules=CORRELATE_RULES),
            "dependencies": SimpleNamespace(graph=load_graph(RULES / "dependencies.toml")),
        }
        engine = CorrelationEngine(conn, rulebooks, clock)
        repo = AlertRepository(conn)
        start = time.perf_counter()
        for b in range(batches):
            clock.advance(10)
            now, starts = clock.now(), T0 + timedelta(seconds=b)
            alerts = []
            for node in range(NODES):
                if flap and b:  # 上一次先恢复，再开始新的一次
                    previous = T0 + timedelta(seconds=b - 1)
                    alerts.append(alert(node, "resolved", previous, previous + timedelta(milliseconds=500), now))
                alerts.append(alert(node, "firing", starts, None, now))
            pairs = [(a, fingerprint(a, fp_rules)) for a in alerts]
            repo.save_batch("bench", pairs)
            for _, fp in pairs:
                engine.submit(fp.fingerprint)
            engine.drain()
            engine.tick()
        elapsed = time.perf_counter() - start
        conn.close()
    return elapsed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--batches", type=int, nargs="+", default=[20, 40, 80])
    args = parser.parse_args()
    for mode in ("flap", "no-resolve"):
        for batches in args.batches:
            elapsed = run(batches, flap=mode == "flap")
            print(f"{mode:>10}: {batches:4d} batches x {NODES} nodes: {elapsed:.2f}s"
                  f" ({elapsed / batches * 1000:.1f} ms/batch)")


if __name__ == "__main__":
    main()
