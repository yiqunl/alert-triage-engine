"""实时发送器：把场景按时间间隔发给一个正在跑的服务（demo 用）。

时间戳取真实时钟：场景从"现在"开始，请求体里的时间 = 开始时间 + 偏移量。
等待和发请求都是注入进来的函数，测试里不真等、不真发。
出错（非 200 或连不上）就停下并报出是哪一步，不自动重试：演示工具出错时应该让人看到。
"""

import json
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from datetime import datetime

from alert_triage.generators.scenario import Scenario, render_body


class SendError(RuntimeError):
    pass


def http_post(base_url: str) -> Callable[[str, object], tuple[int, dict | None]]:
    """返回一个发请求的函数：(路径, 请求体) -> (HTTP 状态码, 响应 JSON)。"""
    def post(path: str, body: object) -> tuple[int, dict | None]:
        request = urllib.request.Request(
            base_url.rstrip("/") + path, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, None
        except OSError as error:  # 连不上、超时
            raise SendError(f"cannot reach {base_url}: {error}") from None
    return post


def send(
    scenario: Scenario,
    post: Callable[[str, object], tuple[int, dict | None]],
    start: datetime,
    wait: Callable[[float], None],
) -> Counter:
    """按场景的时间线逐步发送，返回各种接入结果的计数（accepted / duplicate / rejected）。"""
    outcomes: Counter = Counter()
    elapsed = 0.0
    for step in scenario.steps:
        target = step.at.total_seconds()
        if target > elapsed:
            wait(target - elapsed)
            elapsed = target
        path, body = render_body(step, start)
        status, response = post(path, body)
        if status != 200:
            raise SendError(f"{scenario.name}: {path} at +{step.at} returned HTTP {status}")
        outcomes.update(result["outcome"] for result in response["results"])
    return outcomes
