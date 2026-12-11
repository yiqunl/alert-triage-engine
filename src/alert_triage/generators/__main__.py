"""命令行：python -m alert_triage.generators <list|export|send|report> ...

  list                                  列出场景
  export <场景> -o file.jsonl            导出成场景文件
  send <场景或文件> --to URL [--speed N]  按时间间隔发给正在跑的服务（demo）
  report <场景或文件> [--full]            在进程内回放，打印事件时间线和守恒等式

场景参数一律用默认值；想要别的形状，导出文件、编辑后再回放。
"""

import argparse
import sys
import time
from collections.abc import Callable

from alert_triage.clock import SystemClock
from alert_triage.generators.cascade import cascade
from alert_triage.generators.files import ScenarioFileError, dump, load, scaled
from alert_triage.generators.flapping import flapping
from alert_triage.generators.scenario import Scenario
from alert_triage.generators.sender import SendError, http_post, send
from alert_triage.generators.slow_burn import slow_burn
from alert_triage.generators.storm import storm

SCENARIOS: dict[str, Callable[[], Scenario]] = {
    "storm": storm,
    "flapping": flapping,
    "cascade": lambda: cascade(root_first=True),
    "cascade-reversed": lambda: cascade(root_first=False),
    "slow-burn": slow_burn,
    "slow-burn-cascade": lambda: slow_burn(with_root_cause=True),
}


def resolve(name_or_path: str) -> Scenario:
    """场景名 -> 生成；否则当作场景文件读取。"""
    if name_or_path in SCENARIOS:
        return SCENARIOS[name_or_path]()
    return load(name_or_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m alert_triage.generators")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="list scenarios")
    export = commands.add_parser("export", help="write a scenario to a JSONL file")
    export.add_argument("scenario", choices=SCENARIOS)
    export.add_argument("-o", "--output", required=True)
    send_cmd = commands.add_parser("send", help="send a scenario to a running service")
    send_cmd.add_argument("scenario", help="scenario name or JSONL file")
    send_cmd.add_argument("--to", required=True, help="service base URL, e.g. http://localhost:8000")
    send_cmd.add_argument("--speed", type=float, default=1.0, help="compress scenario time N times")
    report_cmd = commands.add_parser("report", help="replay in-process and print the incidents")
    report_cmd.add_argument("scenario", help="scenario name or JSONL file")
    report_cmd.add_argument("--full", action="store_true", help="show every timeline entry")
    args = parser.parse_args(argv)

    try:
        if args.command == "list":
            for name, make in SCENARIOS.items():
                print(f"{name:18} {make().description}")
        elif args.command == "export":
            scenario = SCENARIOS[args.scenario]()
            dump(scenario, args.output)
            print(f"wrote {len(scenario.steps)} steps to {args.output}")
        elif args.command == "send":
            if args.speed <= 0:
                parser.error("--speed must be positive")
            scenario = scaled(resolve(args.scenario), args.speed)
            print(f"sending {scenario.name} ({len(scenario.steps)} requests over "
                  f"{scenario.steps[-1].at.total_seconds():.0f}s) to {args.to}")
            outcomes = send(scenario, http_post(args.to), SystemClock().now(), time.sleep)
            print("done: " + ", ".join(f"{k} {v}" for k, v in sorted(outcomes.items())))
        else:
            from alert_triage.generators.report import MissingDevDependency, report
            try:
                print(report(resolve(args.scenario), full=args.full))
            except MissingDevDependency as error:
                print(error, file=sys.stderr)
                return 1
    except (ScenarioFileError, SendError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
