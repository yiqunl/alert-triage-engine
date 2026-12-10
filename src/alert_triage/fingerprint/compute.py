"""选规则、算关联指纹。

纯函数：同样的告警 labels 和规则，永远得到同样的结果，不依赖时间。
"""

import hashlib
import json
from dataclasses import dataclass

from alert_triage.fingerprint.rules import FingerprintRule
from alert_triage.rulebase import select_rule
from alert_triage.ingest.model import Alert

# 无论规则怎么写都参与指纹：保证不会跨服务、跨告警名合并
ALWAYS_INCLUDED = ("service", "alertname")


@dataclass(frozen=True)
class FingerprintResult:
    fingerprint: str
    rule_id: str  # 事件据此记录"按哪条规则归类"
    rule_version: int


def fingerprint(alert: Alert, rules: tuple[FingerprintRule, ...]) -> FingerprintResult:
    rule = select_rule(alert.labels, rules)
    selected = _select_labels(alert.labels, rule)
    return FingerprintResult(
        fingerprint=_hash(selected),
        rule_id=rule.id,
        rule_version=rule.version,
    )


def _select_labels(labels: dict[str, str], rule: FingerprintRule) -> dict[str, str]:
    if rule.include_labels is not None:
        keep = rule.include_labels | set(ALWAYS_INCLUDED)
        # include 了告警里没有的标签：当作不存在，不报错
        return {k: v for k, v in labels.items() if k in keep}
    drop = rule.exclude_labels - set(ALWAYS_INCLUDED)
    return {k: v for k, v in labels.items() if k not in drop}


def _hash(labels: dict[str, str]) -> str:
    # 按 key 排序，labels 顺序不同结果也相同。
    # 不把规则 id / version 算进去：规则只改了版本号、挑出的标签没变时，指纹保持不变。
    canonical = json.dumps(labels, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
