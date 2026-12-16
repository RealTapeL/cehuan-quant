"""回归测试回测 CLI 的输入准入边界；不访问外部数据服务。"""

from cehuan.cli import main as cli_main


def test_backtest_cli_formal_mode_reports_missing_readiness_arguments(capsys):
    """正式模式缺少审计输入时应在读取行情前拒绝并保留 CLI 退出码。"""
    exit_code = cli_main.main(["backtest", "--data", "missing.csv", "--cash", "1000", "--formal"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "正式基线缺少参数：--readiness" in captured.err
    assert "--evaluation-end" in captured.err


def test_backtest_cli_preserves_identity_read_error_before_formal_argument_gate(tmp_path, monkeypatch, capsys):
    """正式参数检查前仍先读取配置指定的身份事件表，保持既有错误优先级。"""
    monkeypatch.setattr(cli_main, "REPO_ROOT", tmp_path)
    exit_code = cli_main.main(["backtest", "--data", "missing.csv", "--cash", "1000", "--formal"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "证券身份事件表不存在" in captured.err


def test_backtest_cli_diagnostic_rejects_one_sided_market_rule_input(capsys):
    """诊断模式必须成对提供有效日期规则和费率。"""
    exit_code = cli_main.main([
        "backtest", "--data", "missing.csv", "--cash", "1000", "--diagnostic",
        "--accounting-mode", "ledger_v2", "--market-rules", "rules.csv",
    ])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "研究诊断的 --market-rules 与 --fees 必须成对提供" in captured.err


def test_backtest_cli_checkpoint_requires_trading_calendar_before_file_read(capsys):
    """完整策略 checkpoint 缺交易日历时按既有门控拒绝，不尝试读取 checkpoint。"""
    exit_code = cli_main.main([
        "backtest", "--data", "missing.csv", "--cash", "1000", "--diagnostic",
        "--accounting-mode", "ledger_v2", "--backtest-checkpoint", "missing-checkpoint.json",
    ])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "--backtest-checkpoint 必须同时提供 --trading-calendar" in captured.err
