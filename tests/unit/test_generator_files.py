"""场景文件、时间压缩、发送器的节奏与出错处理。"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from alert_triage.generators.cascade import cascade
from alert_triage.generators.files import ScenarioFileError, dump, load, scaled
from alert_triage.generators.flapping import flapping
from alert_triage.generators.sender import SendError, send
from alert_triage.generators.slow_burn import slow_burn
from alert_triage.generators.storm import storm

START = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("scenario", [storm(), flapping(), cascade(True), cascade(False),
                                      slow_burn(), slow_burn(True)],
                         ids=lambda s: s.name)
def test_export_then_load_is_lossless(tmp_path, scenario):
    path = tmp_path / "s.jsonl"
    dump(scenario, path)
    assert load(path) == scenario


def test_file_is_one_header_then_one_line_per_step(tmp_path):
    path = tmp_path / "c.jsonl"
    dump(cascade(), path)
    lines = path.read_text(encoding="utf-8").splitlines()
    header = json.loads(lines[0])
    assert (header["format_version"], header["name"]) == (1, "cascade")
    assert len(lines) == 1 + len(cascade().steps)


def write_lines(tmp_path, *lines):
    path = tmp_path / "bad.jsonl"
    path.write_text("\n".join(json.dumps(x) if not isinstance(x, str) else x for x in lines), encoding="utf-8")
    return path


HEADER = {"format_version": 1, "name": "x", "description": "", "until": 60}
ALERT = {"status": "firing", "labels": {"service": "a", "alertname": "b", "severity": "critical"}, "starts": 0}
STEP = {"at": 5, "format": "generic", "source": "s", "alerts": [ALERT]}


@pytest.mark.parametrize("lines, message", [
    ((), "empty file"),
    (("{not json",), ":1: invalid JSON"),
    (({**HEADER, "format_version": 2},), ":1: format_version must be 1"),
    ((HEADER, {**STEP, "format": "xml"}), ":2: format must be one of"),
    ((HEADER, {**STEP, "at": -1}), ":2: at must be a non-negative number"),
    ((HEADER, {**STEP, "alerts": [{**ALERT, "labels": {"service": "a"}}]}), ":2: labels must include alertname"),
    ((HEADER, {**STEP, "alerts": [{**ALERT, "ends": 3}]}), ":2: only resolved alerts have ends"),
    ((HEADER, {**STEP, "at": 9}, STEP), ":2: steps must be in time order"),
])
def test_bad_files_report_the_line(tmp_path, lines, message):
    with pytest.raises(ScenarioFileError, match=message):
        load(write_lines(tmp_path, *lines))


def test_scaled_compresses_every_time_but_not_the_shape():
    original = cascade()
    fast = scaled(original, 10)
    assert fast.until == original.until / 10
    for slow_step, fast_step in zip(original.steps, fast.steps):
        assert fast_step.at == slow_step.at / 10
        for a, b in zip(slow_step.alerts, fast_step.alerts):
            assert (b.starts, b.labels) == (a.starts / 10, a.labels)
            assert b.ends == (None if a.ends is None else a.ends / 10)
    with pytest.raises(ValueError):
        scaled(original, 0)


def test_send_waits_between_steps_and_counts_outcomes():
    scenario = cascade()
    waits, posted = [], []

    def post(path, body):
        posted.append(path)
        return 200, {"results": [{"index": i, "outcome": "accepted"} for i in range(len(body))]}

    outcomes = send(scenario, post, START, waits.append)
    assert len(posted) == len(scenario.steps)
    # 等待的总时长 = 最后一步的偏移；同一时刻的两步之间不等
    assert sum(waits) == scenario.steps[-1].at.total_seconds()
    assert all(w > 0 for w in waits)
    assert outcomes == {"accepted": 8}


def test_send_stops_at_the_first_error():
    posted = []

    def post(path, body):
        posted.append(path)
        return 500, None

    with pytest.raises(SendError, match="returned HTTP 500"):
        send(cascade(), post, START, lambda seconds: None)
    assert len(posted) == 1


def test_send_timestamps_are_never_in_the_future():
    """请求体里的时间 = 开始时间 + 偏移；每一步发出时，它描述的故障都已经开始。"""
    scenario = scaled(storm(), 20)
    assert all(a.starts <= step.at for step in scenario.steps for a in step.alerts)
    assert all(a.ends <= step.at for step in scenario.steps for a in step.alerts if a.ends is not None)
