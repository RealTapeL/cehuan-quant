"""正式 readiness 与诊断 CLI 的参数门控回归测试。"""

import pytest

from cehuan.cli.main import _parser, main


def test_baseline_readiness_cli_parser_keeps_required_window_and_output() -> None:
    args = _parser().parse_args([
        "baseline-readiness",
        "--data", "bars.csv",
        "--universe", "universe",
        "--point-in-time-quality", "quality.json",
        "--identity-events", "identity.csv",
        "--out-date-evidence", "out-date.csv",
        "--unknown-type-review", "unknown.csv",
        "--unknown-type-bars", "bars.csv",
        "--corporate-actions", "actions.csv",
        "--corporate-action-coverage", "coverage.csv",
        "--market-rules", "rules.csv",
        "--fees", "fees.csv",
        "--benchmark-data", "benchmark.csv",
        "--start", "2024-01-01",
        "--end", "2024-12-31",
        "--output", "readiness.json",
    ])

    assert args.start == "2024-01-01"
    assert args.end == "2024-12-31"
    assert args.command_handler.__name__ == "handle_baseline_readiness"


def test_baseline_diagnostics_still_requires_explicit_diagnostic_mode(tmp_path, capsys) -> None:
    exit_code = main([
        "baseline-diagnostics",
        "--data", str(tmp_path / "bars.csv"),
        "--universe", str(tmp_path / "universe.csv"),
        "--benchmark-data", str(tmp_path / "benchmark.csv"),
        "--cash", "100000",
    ])

    assert exit_code == 1
    assert "请显式附加 --diagnostic" in capsys.readouterr().err


def test_baseline_readiness_keeps_unresolved_input_summary_required() -> None:
    with pytest.raises(SystemExit) as exc_info:
        _parser().parse_args(["baseline-readiness", "--data", "bars.csv"])

    assert exc_info.value.code == 2
