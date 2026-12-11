"""场景文件（JSONL）：导出、读取，以及按倍速压缩场景的时间。

文件存的是场景本身（相对时间），不是渲染好的请求体：同一个文件可以从任意时刻回放，
也能用 --speed 压缩。第一行是文件头，之后每行一步：

    {"format_version": 1, "name": "...", "description": "...", "until": 1870}
    {"at": 21, "format": "alertmanager", "source": "prom-storm",
     "alerts": [{"status": "firing", "labels": {...}, "starts": 16, "ends": null, "summary": "..."}]}

时间都是相对场景开始的秒数。读取是系统边界（文件可能是手改的），校验结构，出错时报出行号。
"""

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from alert_triage.generators.scenario import FORMATS, Scenario, Step, SyntheticAlert

FORMAT_VERSION = 1
STATUSES = ("firing", "resolved")


class ScenarioFileError(ValueError):
    pass


def dump(scenario: Scenario, path: str | Path) -> None:
    header = {"format_version": FORMAT_VERSION, "name": scenario.name,
              "description": scenario.description, "until": _seconds(scenario.until)}
    lines = [header] + [_step_to_dict(step) for step in scenario.steps]
    Path(path).write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def load(path: str | Path) -> Scenario:
    lines = [line for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        raise ScenarioFileError(f"{path}: empty file")
    header = _parse(lines[0], path, 1)
    _check(header.get("format_version") == FORMAT_VERSION, path, 1,
           f"format_version must be {FORMAT_VERSION}")
    _check(isinstance(header.get("name"), str), path, 1, "name must be a string")
    steps = tuple(_step_from_dict(_parse(line, path, n), path, n) for n, line in enumerate(lines[1:], start=2))
    _check(list(steps) == sorted(steps, key=lambda s: s.at), path, 2, "steps must be in time order")
    until = _offset(header.get("until"), path, 1, "until")
    return Scenario(header["name"], str(header.get("description", "")), steps, until)


def scaled(scenario: Scenario, speed: float) -> Scenario:
    """把场景的时间整体压缩 speed 倍：请求间隔和告警的开始 / 结束时间一起缩短。
    服务自己的窗口（静默期、flapping 窗口）不会跟着压缩。"""
    if speed <= 0:
        raise ValueError(f"speed must be positive, got {speed}")

    def shrink(offset: timedelta) -> timedelta:
        return offset / speed

    steps = tuple(
        replace(step, at=shrink(step.at), alerts=tuple(
            replace(a, starts=shrink(a.starts), ends=None if a.ends is None else shrink(a.ends))
            for a in step.alerts))
        for step in scenario.steps
    )
    return replace(scenario, steps=steps, until=shrink(scenario.until))


def _seconds(offset: timedelta) -> float | int:
    seconds = offset.total_seconds()
    return int(seconds) if seconds == int(seconds) else seconds


def _step_to_dict(step: Step) -> dict:
    return {
        "at": _seconds(step.at),
        "format": step.format,
        "source": step.source,
        "alerts": [
            {"status": a.status, "labels": a.labels, "starts": _seconds(a.starts),
             "ends": None if a.ends is None else _seconds(a.ends), "summary": a.summary}
            for a in step.alerts
        ],
    }


def _step_from_dict(raw: dict, path, n: int) -> Step:
    _check(raw.get("format") in FORMATS, path, n, f"format must be one of {FORMATS}")
    _check(isinstance(raw.get("source"), str) and raw["source"], path, n, "source must be a non-empty string")
    alerts = raw.get("alerts")
    _check(isinstance(alerts, list) and alerts, path, n, "alerts must be a non-empty list")
    return Step(_offset(raw.get("at"), path, n, "at"), raw["format"], raw["source"],
                tuple(_alert_from_dict(a, path, n) for a in alerts))


def _alert_from_dict(raw, path, n: int) -> SyntheticAlert:
    _check(isinstance(raw, dict), path, n, "each alert must be an object")
    status = raw.get("status")
    _check(status in STATUSES, path, n, f"alert status must be one of {STATUSES}")
    labels = raw.get("labels")
    _check(isinstance(labels, dict) and all(isinstance(v, str) for v in labels.values()),
           path, n, "labels must be an object of strings")
    for name in ("service", "alertname", "severity"):
        _check(name in labels, path, n, f"labels must include {name}")
    ends = None if raw.get("ends") is None else _offset(raw["ends"], path, n, "ends")
    _check((status == "resolved") == (ends is not None), path, n, "only resolved alerts have ends")
    return SyntheticAlert(status, labels, _offset(raw.get("starts"), path, n, "starts"), ends,
                          str(raw.get("summary", "")))


def _offset(value, path, n: int, field: str) -> timedelta:
    _check(isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0,
           path, n, f"{field} must be a non-negative number of seconds")
    return timedelta(seconds=value)


def _parse(line: str, path, n: int) -> dict:
    try:
        value = json.loads(line)
    except json.JSONDecodeError as error:
        raise ScenarioFileError(f"{path}:{n}: invalid JSON: {error.msg}") from None
    _check(isinstance(value, dict), path, n, "each line must be a JSON object")
    return value


def _check(condition, path, n: int, message: str) -> None:
    if not condition:
        raise ScenarioFileError(f"{path}:{n}: {message}")
