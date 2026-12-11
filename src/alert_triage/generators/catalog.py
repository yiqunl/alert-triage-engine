"""内置场景的名字 -> 生成函数。命令行和演示页面共用。"""

from collections.abc import Callable

from alert_triage.generators.cascade import cascade
from alert_triage.generators.cascade_storm import cascade_storm
from alert_triage.generators.flapping import flapping
from alert_triage.generators.scenario import Scenario
from alert_triage.generators.slow_burn import slow_burn
from alert_triage.generators.storm import storm

SCENARIOS: dict[str, Callable[[], Scenario]] = {
    "storm": storm,
    "flapping": flapping,
    "cascade": lambda: cascade(root_first=True),
    "cascade-reversed": lambda: cascade(root_first=False),
    "cascade-storm": cascade_storm,
    "slow-burn": slow_burn,
    "slow-burn-cascade": lambda: slow_burn(with_root_cause=True),
}
