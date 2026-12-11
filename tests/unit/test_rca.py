"""RCA 草稿的纯函数部分：表格转义、时长格式、接口测试不容易构造的线索（flapping、复发）。"""

from datetime import datetime, timedelta, timezone

from alert_triage.incidents import model as m
from alert_triage.incidents.model import Incident, TimelineEntry
from alert_triage.incidents.rca import RcaInput, draft

T0 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
SUMMARY = {"alerts": 1, "deliveries": 1, "members": 1, "sources": ["prom"], "first_starts_at": T0}


def make(incident=None, timeline=(), members=(), now=T0):
    incident = incident or Incident(
        id=7, fingerprint="f", service="api", alertname="HighLatency", status="open", severity="P3",
        opened_at=T0, fingerprint_rule_id="default", fingerprint_rule_version=1)
    return draft(RcaInput(incident=incident, timeline=list(timeline), summary=SUMMARY, members=list(members),
                          children=[], notifications=[], now=now))


def test_pipes_and_newlines_do_not_break_tables():
    text = make(members=[{"source": "prom", "label_hash": "h", "status": "firing", "alerts": 1,
                          "labels": {"path": "/a|b"}}],
                timeline=[TimelineEntry(at=T0, kind="note", detail={"msg": "x|y\nz"})])
    assert "| prom | path=/a\\|b | firing | 1 |" in text
    assert "msg=x\\|y z" in text


def test_long_durations_show_hours():
    assert "- Duration: 2h 03m 04s so far (not resolved)" in make(now=T0 + timedelta(hours=2, minutes=3, seconds=4))


def test_flapping_and_recurrence_are_clues():
    incident = Incident(id=7, fingerprint="f", service="api", alertname="HighLatency", status="open", severity="P3",
                        opened_at=T0, fingerprint_rule_id="default", fingerprint_rule_version=1, recurrence_of=3)
    text = make(incident, timeline=[TimelineEntry(at=T0, kind=m.FLAPPING_MARKED),
                                    TimelineEntry(at=T0, kind=m.RECURRED_AS, detail={"incident": 9})])
    assert "- Marked flapping" in text
    assert "- Recurred as INC-9 after it was resolved." in text
    assert "- Recurrence of INC-3, which a person had resolved." in text
    assert "No correlation clues" not in text


def test_no_notifications_and_no_correlate_rule():
    text = make()
    assert "## Notifications sent\n\n- None." in text
    assert "Correlation rule" not in text and "Team ownership" not in text


def test_starts_at_within_the_same_second_is_not_shown():
    summary = {**SUMMARY, "first_starts_at": T0 - timedelta(milliseconds=500)}
    incident = Incident(id=7, fingerprint="f", service="api", alertname="HighLatency", status="open", severity="P3",
                        opened_at=T0, fingerprint_rule_id="default", fingerprint_rule_version=1)
    text = draft(RcaInput(incident=incident, timeline=[], summary=summary, members=[], children=[],
                          notifications=[], now=T0))
    assert "Earliest alert startsAt" not in text
