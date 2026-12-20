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


def test_prepared_dataset_records_hash_and_diagnostic_window_without_changing_engine_arguments():
    """研究窗口登记与诊断引擎裁剪行为分开，输入来源可复核。"""
    from pathlib import Path
    import hashlib

    from cehuan.backtest.cli_inputs import prepare_backtest_inputs
    from cehuan.config import load_config

    root = Path(__file__).resolve().parents[1]
    data = root / "examples" / "demo_daily.csv"
    args = cli_main._parser().parse_args([
        "backtest", "--data", str(data), "--cash", "100000", "--diagnostic",
        "--evaluation-start", "2025-01-04", "--evaluation-end", "2025-01-05",
    ])
    prepared = prepare_backtest_inputs(args, load_config(), root)
    assert prepared.dataset.bars.path == data
    assert prepared.dataset.bars.sha256 == hashlib.sha256(data.read_bytes()).hexdigest()
    assert prepared.dataset.eligibility_source == "unverified_input"
    assert prepared.dataset.quality is None
    assert prepared.study.start.isoformat() == "2025-01-04"
    assert prepared.study.end.isoformat() == "2025-01-05"
    assert prepared.engine_kwargs["evaluation_start"] is None
    assert prepared.engine_kwargs["evaluation_end"] is None


def test_study_spec_rejects_invalid_date_order():
    """登记窗口必须按预热、评价开始和结束日期排序。"""
    from datetime import date
    import pytest
    from cehuan.backtest.cli_inputs import StudySpec

    with pytest.raises(ValueError, match="warmup_start <= start <= end"):
        StudySpec("candidate", date(2024, 1, 1), date(2024, 2, 1), date(2024, 1, 31))


def test_prevalidated_dataset_binds_quality_and_bars(tmp_path):
    """预过滤行情和质量文件均记录散列；报告错绑行情时继续拒绝。"""
    import hashlib
    import json
    from pathlib import Path
    import pytest

    from cehuan.backtest.cli_inputs import prepare_backtest_inputs
    from cehuan.config import load_config

    root = Path(__file__).resolve().parents[1]
    bars = root / "examples" / "demo_daily.csv"
    quality = tmp_path / "quality.json"
    quality.write_text(json.dumps({"healthy": True, "data_sha256": hashlib.sha256(bars.read_bytes()).hexdigest()}))
    args = cli_main._parser().parse_args([
        "backtest", "--data", str(bars), "--cash", "100000", "--diagnostic",
        "--prevalidated-quality", str(quality),
    ])
    prepared = prepare_backtest_inputs(args, load_config(), root)
    assert prepared.dataset.eligibility_source == "prevalidated_quality"
    assert prepared.dataset.quality.path == quality
    assert prepared.dataset.quality.sha256 == hashlib.sha256(quality.read_bytes()).hexdigest()
    quality.write_text(json.dumps({"healthy": True, "data_sha256": "0" * 64}))
    with pytest.raises(ValueError, match="SHA-256 不一致"):
        prepare_backtest_inputs(args, load_config(), root)
