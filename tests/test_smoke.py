"""冒烟测试：确认包能被导入、测试框架能跑起来。"""

import alert_triage


def test_package_imports():
    assert alert_triage.__version__ == "0.1.0"
