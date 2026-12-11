"""命令行：list、export、report、参数错误。send 走真实网络，由冒烟测试覆盖。"""

import pytest

from alert_triage.generators.__main__ import main
from alert_triage.generators.catalog import SCENARIOS
from alert_triage.generators.files import load


def test_list_shows_every_scenario(capsys):
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert all(name in out for name in SCENARIOS)


def test_export_writes_a_loadable_file(tmp_path, capsys):
    path = tmp_path / "storm.jsonl"
    assert main(["export", "storm", "-o", str(path)]) == 0
    assert load(path) == SCENARIOS["storm"]()


def test_report_from_a_file_shows_the_group_and_conservation(tmp_path, capsys):
    path = tmp_path / "cascade.jsonl"
    main(["export", "cascade", "-o", str(path)])
    capsys.readouterr()
    assert main(["report", str(path)]) == 0
    out = capsys.readouterr().out
    assert "INC-2 checkout-api HighErrorRate P2 resolved (child of INC-1)" in out
    assert "alerts_attached" not in out  # 默认省略
    assert out.rstrip().endswith("attached 8 + pending 0  (balanced)")


def test_report_full_shows_every_entry(capsys):
    assert main(["report", "cascade", "--full"]) == 0
    assert "alerts_attached" in capsys.readouterr().out


def test_unknown_file_is_an_error_not_a_traceback(tmp_path, capsys):
    assert main(["report", str(tmp_path / "missing.jsonl")]) == 1
    assert "error:" in capsys.readouterr().err


def test_send_rejects_non_positive_speed():
    with pytest.raises(SystemExit):
        main(["send", "cascade", "--to", "http://localhost:1", "--speed", "0"])
