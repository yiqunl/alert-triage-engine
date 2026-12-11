"""路由决定：notify/CLAUDE.md 策略表的每一行。"""

from datetime import datetime, timezone

import pytest

from alert_triage.incidents import model as m
from alert_triage.incidents.model import Incident, TimelineEntry
from alert_triage.notify.teams import parse_teams
from alert_triage.notify.route import (
    CHILD, FLAPPING, INFO, PAGE, QUIET_PERIOD, TICKET, Notify, Suppress, level_for, route,
)

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
TEAMS = parse_teams({"version": 1, "fallback_team": "sre",
                     "teams": {"payments": ["orders-db", "checkout-api"], "sre": []}})
OWNER = ("payments",)


def incident(severity="P1", parent_id=None, flapping=False, service="orders-db"):
    return Incident(fingerprint="f", service=service, alertname="ReplicationLagHigh", status="open",
                    severity=severity, opened_at=NOW, fingerprint_rule_id="default", fingerprint_rule_version=3,
                    id=7, parent_id=parent_id, flapping=flapping)


def entry(kind, **detail):
    return TimelineEntry(at=NOW, kind=kind, detail=detail)


def decide(kind, inc=None, **kw):
    detail = kw.pop("detail", {})
    return route(entry(kind, **detail), inc or incident(), TEAMS, **kw)


@pytest.mark.parametrize("severity, level", [("P1", PAGE), ("P2", PAGE), ("P3", TICKET), ("P4", INFO)])
def test_severity_to_level(severity, level):
    assert level_for(severity) == level
    decision = decide(m.OPENED, incident(severity))
    assert (decision.level, decision.teams) == (level, OWNER)


def test_opened_child_only_informs_its_own_owner():
    decision = decide(m.OPENED, incident("P1", parent_id=3, service="checkout-api"))
    assert (decision.level, decision.teams) == (INFO, OWNER)
    assert "under INC-3" in decision.message


def test_opened_by_hold_is_a_ticket_even_when_severe():
    decision = decide(m.OPENED, incident("P1"), detail={"aggregation": {"trigger": "hold", "members": 1}})
    assert decision.level == TICKET
    threshold = decide(m.OPENED, incident("P1"), detail={"aggregation": {"trigger": "threshold", "members": 10}})
    assert threshold.level == PAGE


def test_unmapped_service_goes_to_the_fallback_team():
    assert decide(m.OPENED, incident(service="mystery")).teams == ("sre",)


@pytest.mark.parametrize("before, after, expected", [
    ("P3", "P1", PAGE),    # ticket -> page：叫人
    ("P4", "P3", TICKET),  # info -> ticket
    ("P2", "P1", None),    # 已经 page 过：不再叫
    ("P4", "P4", None),
])
def test_escalation_notifies_only_when_the_level_goes_up(before, after, expected):
    decision = decide(m.ESCALATED, incident(after), detail={"from": before, "to": after, "reason": "x"})
    assert (decision.level if decision else None) == expected


def test_escalation_of_a_child_or_flapping_incident_is_suppressed():
    detail = {"from": "P3", "to": "P1", "reason": "x"}
    assert decide(m.ESCALATED, incident(parent_id=3), detail=detail) == Suppress(CHILD)
    assert decide(m.ESCALATED, incident(flapping=True), detail=detail) == Suppress(FLAPPING)


def test_reopened():
    assert decide(m.REOPENED, incident("P2")).level == PAGE
    assert decide(m.REOPENED, incident("P2", flapping=True)) == Suppress(FLAPPING)
    assert decide(m.REOPENED, incident("P2", parent_id=3)).level == INFO


def test_flap_in_quiet_period_is_suppressed():
    assert decide(m.RECOVERY_CLEARED) == Suppress(QUIET_PERIOD)


def test_flapping_marked_informs_once():
    decision = decide(m.FLAPPING_MARKED, incident("P1"))
    assert decision.level == INFO and "will not notify" in decision.message


def test_persistent_flapping_reminds_at_the_incidents_own_level():
    decision = decide(m.FLAPPING_PERSISTING, incident("P1", flapping=True), detail={"firings": 11})
    assert decision.level == PAGE and "11 firings" in decision.message
    assert decide(m.FLAPPING_PERSISTING, incident("P1", flapping=True, parent_id=3),
                  detail={"firings": 11}).level == INFO


def test_awaiting_manual_resolve_is_a_ticket_naming_whoever_acked():
    decision = decide(m.AWAITING_MANUAL_RESOLVE, acked_by="colin")
    assert (decision.level, decision.teams) == (TICKET, OWNER)
    assert "acked by colin" in decision.message
    assert "acked by" not in decide(m.AWAITING_MANUAL_RESOLVE).message


def test_resolved_closes_the_loop_with_everyone_notified():
    notified = ("payments", "edge")
    decision = decide(m.RESOLVED, notified=notified)
    assert (decision.level, decision.teams) == (INFO, notified)
    assert decide(m.RESOLVED) is None  # 没通知过任何人（比如一直被抑制）：不发


def test_suspected_upstream_root_asks_the_group_root_owner_to_confirm():
    decision = decide(m.SUSPECTED_UPSTREAM_ROOT, detail={"incident": 9, "service": "orders-db"})
    assert decision.level == INFO and "INC-9" in decision.message


@pytest.mark.parametrize("kind", [
    m.ACKED, m.ALERTS_ATTACHED, m.RECOVERED, m.CHILD_LINKED, m.POSSIBLE_ROOT_OF, m.FLAPPING_CLEARED,
    m.MANUAL_REOPEN, m.RECURRED_AS, m.LINKED_TO_PARENT, m.CHILD_UNLINKED, m.COMMENTED,
])
def test_other_changes_do_not_notify(kind):
    assert decide(kind) is None


def test_child_linked_never_pages_the_parent_again():
    assert decide(m.CHILD_LINKED, incident("P1")) is None
    assert isinstance(decide(m.OPENED, incident("P1")), Notify)


@pytest.mark.parametrize("severity", ["P1", "P2", "P3", "P4"])
@pytest.mark.parametrize("flapping", [False, True])
def test_unlinked_is_always_a_ticket_to_its_own_team(severity, flapping):
    """被人移出组：不看级别、不受 flapping 抑制，固定 ticket 给它自己的团队（Colin 的决定）。"""
    e = TimelineEntry(at=NOW, kind=m.UNLINKED_FROM, actor="colin", detail={"parent": 3})
    decision = route(e, incident(severity, flapping=flapping, service="checkout-api"), TEAMS)
    assert (decision.level, decision.teams) == (TICKET, OWNER)
    assert "unlinked from INC-3 by colin" in decision.message
