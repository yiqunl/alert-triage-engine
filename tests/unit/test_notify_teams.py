"""团队归属：加载校验、服务归属、兜底团队。"""

from pathlib import Path

import pytest

from alert_triage.notify.teams import load_teams, parse_teams, teams_content
from alert_triage.rulebase import RuleError

SHIPPED = Path(__file__).parents[2] / "rules" / "teams.toml"


def teams(fallback="sre", **teams_):
    return {"version": 1, "fallback_team": fallback, "teams": teams_ or {"payments": ["checkout-api"], "sre": []}}


def test_shipped_file_is_valid():
    shipped = load_teams(SHIPPED)
    assert shipped.fallback_team == "sre"
    assert shipped.team_for("orders-db") == "payments"
    assert shipped.team_for("gateway") == "edge"


def test_unknown_service_falls_back():
    assert parse_teams(teams()).team_for("never-heard-of-it") == "sre"


@pytest.mark.parametrize("data, message", [
    ("not a table", "must be a table"),
    ({**teams(), "extra": 1}, "unknown keys"),
    ({"version": 1, "teams": {"sre": []}}, "missing keys"),
    ({**teams(), "version": 0}, "'version' must be >= 1"),
    ({**teams(), "teams": {}}, "non-empty table"),
    (teams(fallback="nobody"), "fallback_team 'nobody' is not a defined team"),
    (teams(a=["x"], b=["x"], sre=[]), "'x' is in both 'a' and 'b'"),
    (teams(a=["x", "x"], sre=[]), "'a' must list distinct"),
    (teams(a=[""], sre=[]), "'a' must list distinct"),
    (teams(a="x", sre=[]), "'a' must list distinct"),
])
def test_invalid_files_are_rejected(data, message):
    with pytest.raises(RuleError, match=message):
        parse_teams(data)


def test_content_ignores_service_order():
    a = parse_teams(teams(a=["x", "y"], sre=[]))
    b = parse_teams(teams(a=["y", "x"], sre=[]))
    c = parse_teams(teams(a=["x"], sre=["y"]))
    assert teams_content(a) == teams_content(b) != teams_content(c)
