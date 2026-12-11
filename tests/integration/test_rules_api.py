"""指纹规则在应用里的集成测试：启动加载、/health 展示、手动重新加载。"""

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from alert_triage.app import create_app
from alert_triage.clock import FakeClock
from alert_triage.fingerprint.rules import RuleError

NOW = datetime(2026, 12, 9, 10, 1, tzinfo=timezone.utc)
RELOAD = "/rules/fingerprint/reload"

GLOBAL_ONLY = """
[[rules]]
id = "default"
version = 1
priority = 0
scope = { global = true }
exclude_labels = ["pod"]
"""

WITH_TEAM_RULE = GLOBAL_ONLY + """
[[rules]]
id = "checkout-by-region"
version = 1
priority = 10
scope = { service = "checkout-api" }
include_labels = ["region"]
"""


@pytest.fixture
def rules_file(tmp_path):
    path = tmp_path / "fingerprint.toml"
    path.write_text(GLOBAL_ONLY, encoding="utf-8")
    return path


@pytest.fixture
def client(tmp_path, rules_file):
    app = create_app(db_path=str(tmp_path / "a.db"), clock=FakeClock(NOW), rules_path=str(rules_file), correlate_interval=None)
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def active_ids(client):
    return [r["id"] for r in client.get("/health").json()["fingerprint_rules"]]


def test_health_shows_active_rules(client):
    assert client.get("/health").json()["fingerprint_rules"] == [
        {"id": "default", "version": 1, "priority": 0}
    ]


def test_reload_applies_edited_file(client, rules_file):
    rules_file.write_text(WITH_TEAM_RULE, encoding="utf-8")
    response = client.post(RELOAD)
    assert response.status_code == 200
    assert [r["id"] for r in response.json()["active_rules"]] == ["checkout-by-region", "default"]
    assert active_ids(client) == ["checkout-by-region", "default"]


def test_failed_reload_is_422_and_keeps_old_rules(client, rules_file):
    rules_file.write_text(WITH_TEAM_RULE.replace("priority = 10", "priority = 0"), encoding="utf-8")
    response = client.post(RELOAD)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert "checkout-by-region" in detail["error"]
    assert detail["active_rules"] == [{"id": "default", "version": 1, "priority": 0}]
    assert active_ids(client) == ["default"]


def test_reload_after_fixing_the_file_succeeds(client, rules_file):
    rules_file.write_text("broken [", encoding="utf-8")
    assert client.post(RELOAD).status_code == 422
    rules_file.write_text(WITH_TEAM_RULE, encoding="utf-8")
    assert client.post(RELOAD).status_code == 200
    assert active_ids(client) == ["checkout-by-region", "default"]


def test_app_refuses_to_start_with_invalid_rules(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_text("broken [", encoding="utf-8")
    with pytest.raises(RuleError):
        create_app(db_path=str(tmp_path / "a.db"), rules_path=str(path))


def test_reload_rejects_content_change_without_version_bump(client, rules_file):
    rules_file.write_text(GLOBAL_ONLY.replace('["pod"]', '["pod", "host"]'), encoding="utf-8")
    response = client.post(RELOAD)
    assert response.status_code == 422
    assert "bump the version" in response.json()["detail"]["error"]
    assert active_ids(client) == ["default"]


def test_app_refuses_to_start_when_version_content_changed(tmp_path, rules_file):
    db = str(tmp_path / "a.db")
    create_app(db_path=db, clock=FakeClock(NOW), rules_path=str(rules_file))
    rules_file.write_text(GLOBAL_ONLY.replace('["pod"]', '["pod", "host"]'), encoding="utf-8")
    with pytest.raises(RuleError, match="different content"):
        create_app(db_path=db, clock=FakeClock(NOW), rules_path=str(rules_file))


# ---------- 关联规则 ----------

def test_health_shows_correlate_rules(client):
    assert client.get("/health").json()["correlate_rules"] == [
        {"id": "default", "version": 4, "priority": 0}
    ]


def test_correlate_rules_reload(client, tmp_path):
    response = client.post("/rules/correlate/reload")
    assert response.status_code == 200
    assert response.json() == {"active_rules": [{"id": "default", "version": 4, "priority": 0}]}


def test_unknown_rule_kind_is_404(client):
    assert client.post("/rules/burnrate/reload").status_code == 404


def test_app_refuses_to_start_with_invalid_correlate_rules(tmp_path, rules_file):
    bad = tmp_path / "correlate.toml"
    bad.write_text('[[rules]]\nid = "default"\nversion = 1\npriority = 0\nscope = { global = true }\n',
                   encoding="utf-8")
    with pytest.raises(RuleError, match="must set every setting"):
        create_app(db_path=str(tmp_path / "a.db"), rules_path=str(rules_file), correlate_rules_path=str(bad))


# ---------- 依赖图 ----------

def test_health_shows_dependency_graph(client):
    assert client.get("/health").json()["dependency_graph"] == [{"id": "graph", "version": 1, "priority": 0}]


def test_dependency_graph_reload(client):
    response = client.post("/rules/dependencies/reload")
    assert response.status_code == 200
    assert response.json() == {"active_rules": [{"id": "graph", "version": 1, "priority": 0}]}


def test_dependency_graph_with_a_cycle_is_422_and_keeps_old_graph(tmp_path, rules_file):
    graph = tmp_path / "dependencies.toml"
    graph.write_text('version = 1\nlink_window_minutes = 15\n[depends_on]\na = ["b"]\n', encoding="utf-8")
    app = create_app(db_path=str(tmp_path / "g.db"), clock=FakeClock(NOW), rules_path=str(rules_file),
                     dependencies_path=str(graph), correlate_interval=None)
    with TestClient(app) as c:
        graph.write_text('version = 2\nlink_window_minutes = 15\n[depends_on]\na = ["b"]\nb = ["a"]\n',
                         encoding="utf-8")
        response = c.post("/rules/dependencies/reload")
        assert response.status_code == 422
        assert "cycle a -> b -> a" in response.json()["detail"]["error"]
        assert response.json()["detail"]["active_rules"] == [{"id": "graph", "version": 1, "priority": 0}]


def test_app_refuses_to_start_with_an_invalid_dependency_graph(tmp_path, rules_file):
    graph = tmp_path / "dependencies.toml"
    graph.write_text('version = 1\nlink_window_minutes = 15\n[depends_on]\na = ["a"]\n', encoding="utf-8")
    with pytest.raises(RuleError, match="cannot depend on itself"):
        create_app(db_path=str(tmp_path / "g.db"), clock=FakeClock(NOW), rules_path=str(rules_file),
                   dependencies_path=str(graph))


def test_teams_are_listed_and_reloadable(client):
    assert client.get("/health").json()["teams"] == [{"id": "teams", "version": 1, "priority": 0}]
    assert client.post("/rules/teams/reload").status_code == 200


def test_app_refuses_to_start_with_an_invalid_teams_file(tmp_path, rules_file):
    teams = tmp_path / "teams.toml"
    teams.write_text('version = 1\nfallback_team = "nobody"\n[teams]\na = ["x"]\n', encoding="utf-8")
    with pytest.raises(RuleError, match="fallback_team 'nobody'"):
        create_app(db_path=str(tmp_path / "t.db"), clock=FakeClock(NOW), rules_path=str(rules_file),
                   teams_path=str(teams))
