"""团队归属：每个服务的告警通知哪个团队。

只做到团队这一级（Colin 的决定）：通知发给团队，团队里具体叫谁、怎么轮换、调班替班，
是值班系统（如 PagerDuty）的事，本服务不重复实现。

文件格式（TOML，rules/teams.toml）：

    version = 1
    fallback_team = "sre"
    [teams]
    payments = ["checkout-api", "orders-db"]
    sre = []

- 没有归属的服务一律通知 fallback_team，绝不丢掉通知（根目录第 5 条）；它必须是已定义的团队。
- 一个服务只能属于一个团队，否则"通知谁"有歧义。

只有一份，和依赖图一样当作只有一条"规则"（id 固定为 "teams"）的 RuleBook 持有：
版本号保护、`POST /rules/teams/reload`、/health 的展示都与其他规则文件共用。
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alert_triage import rulebase
from alert_triage.rulebase import RuleError

TEAMS_ID = "teams"
KEYS = {"version", "fallback_team", "teams"}


@dataclass(frozen=True)
class Teams:
    version: int
    fallback_team: str
    services: dict[str, tuple[str, ...]]  # 团队 -> 服务，按文件原样
    id: str = TEAMS_ID
    priority: int = 0

    def team_for(self, service: str) -> str:
        for team, services in self.services.items():
            if service in services:
                return team
        return self.fallback_team


class RuleBook(rulebase.RuleBook[Teams]):
    kind = "teams"

    def load(self, path: Path) -> tuple[Teams, ...]:
        return (load_teams(path),)

    def content(self, teams: Teams) -> str:
        return teams_content(teams)

    @property
    def teams(self) -> Teams:
        return self.rules[0]


def load_teams(path: str | Path) -> Teams:
    return parse_teams(rulebase.read_toml(path))


def parse_teams(data: Any) -> Teams:
    where = "teams"
    if not isinstance(data, dict):
        raise RuleError(f"{where}: must be a table")
    unknown, missing = set(data) - KEYS, KEYS - set(data)
    if unknown:
        raise RuleError(f"{where}: unknown keys {sorted(unknown)}")
    if missing:
        raise RuleError(f"{where}: missing keys {sorted(missing)}")
    if rulebase.int_field(data, "version", where) < 1:
        raise RuleError(f"{where}: 'version' must be >= 1")
    raw = data["teams"]
    if not isinstance(raw, dict) or not raw:
        raise RuleError(f"{where}: 'teams' must be a non-empty table of team = [services]")
    owner: dict[str, str] = {}
    for team, services in raw.items():
        if not (isinstance(services, list) and all(isinstance(s, str) and s for s in services)
                and len(set(services)) == len(services)):
            raise RuleError(f"{where}: '{team}' must list distinct, non-empty service names")
        for service in services:
            if service in owner:
                raise RuleError(f"{where}: service {service!r} is in both {owner[service]!r} and {team!r}")
            owner[service] = team
    if data["fallback_team"] not in raw:
        raise RuleError(f"{where}: fallback_team {data['fallback_team']!r} is not a defined team")
    return Teams(version=data["version"], fallback_team=data["fallback_team"],
                 services={team: tuple(services) for team, services in raw.items()})


def teams_content(teams: Teams) -> str:
    """版本号保护比较的内容（服务的顺序不同不算改内容）。"""
    return json.dumps({"fallback_team": teams.fallback_team,
                       "teams": {t: sorted(s) for t, s in teams.services.items()}},
                      sort_keys=True, ensure_ascii=False)
