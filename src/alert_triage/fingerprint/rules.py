"""指纹规则：每条规则用 include_labels 或 exclude_labels 挑出参与指纹的标签。

规则文件的公共部分（scope、priority、规则集校验、版本号保护、重新加载）在 alert_triage.rulebase，
这里只定义指纹规则自己的字段。

文件格式（TOML）：

    [[rules]]
    id = "default"
    version = 1
    priority = 0
    scope = { global = true }
    exclude_labels = ["instance", "pod"]
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alert_triage import rulebase
from alert_triage.rulebase import RuleError, Scope  # noqa: F401  （调用方从这里导入）

RULE_KEYS = rulebase.COMMON_KEYS | {"include_labels", "exclude_labels"}


@dataclass(frozen=True)
class FingerprintRule:
    id: str
    version: int
    priority: int
    scope: Scope
    # 二选一：include 表示"只用这些"，exclude 表示"除了这些都用"
    include_labels: frozenset[str] | None = None
    exclude_labels: frozenset[str] | None = None


class RuleBook(rulebase.RuleBook[FingerprintRule]):
    kind = "fingerprint"

    def load(self, path: Path) -> tuple[FingerprintRule, ...]:
        return load_rules(path)

    def content(self, rule: FingerprintRule) -> str:
        return rule_content(rule)


def load_rules(path: str | Path) -> tuple[FingerprintRule, ...]:
    """读取并校验规则文件。任何问题都抛 RuleError（包括文件读不到、TOML 语法错误）。"""
    return _parse_tables(rulebase.load_toml(path))


def parse_rules(data: Any) -> tuple[FingerprintRule, ...]:
    """校验已解析的规则数据，返回按 priority 从高到低排序的规则。"""
    return _parse_tables(rulebase.rule_tables(data))


def rule_content(rule: FingerprintRule) -> str:
    """规则内容（除 id、version 外的全部字段）的规范化 JSON，用来判断"内容变没变"。

    priority 和 scope 也算内容：它们改变的是"哪些告警用这条规则"，同样影响归类结果。
    """
    return json.dumps(
        {
            "priority": rule.priority,
            "scope": {"service": rule.scope.service, "alertname": rule.scope.alertname},
            "include_labels": sorted(rule.include_labels) if rule.include_labels is not None else None,
            "exclude_labels": sorted(rule.exclude_labels) if rule.exclude_labels is not None else None,
        },
        sort_keys=True,
        ensure_ascii=False,
    )


def _parse_tables(tables: list[dict]) -> tuple[FingerprintRule, ...]:
    return rulebase.check_rule_set([_parse_rule(raw, index) for index, raw in enumerate(tables)])


def _parse_rule(raw: Any, index: int) -> FingerprintRule:
    where = rulebase.check_common(raw, index, RULE_KEYS)

    has_include = "include_labels" in raw
    if has_include == ("exclude_labels" in raw):
        raise RuleError(f"{where}: exactly one of include_labels / exclude_labels is required")
    field = "include_labels" if has_include else "exclude_labels"
    labels = _label_list(raw[field], field, where)

    return FingerprintRule(
        id=raw["id"],
        version=raw["version"],
        priority=raw["priority"],
        scope=rulebase.parse_scope(raw.get("scope"), where),
        include_labels=labels if has_include else None,
        exclude_labels=None if has_include else labels,
    )


def _label_list(value: Any, field: str, where: str) -> frozenset[str]:
    # 空列表是合法的：include_labels = [] 表示只按 service + alertname 聚合（最粗）
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise RuleError(f"{where}: '{field}' must be a list of non-empty strings")
    if len(set(value)) != len(value):
        raise RuleError(f"{where}: '{field}' contains duplicates")
    return frozenset(value)
