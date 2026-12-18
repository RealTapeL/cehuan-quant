"""成交复盘 CLI 注册和重复审查命令的集成测试。"""

import json

import pandas as pd

from cehuan.cli.main import _parser, main
from cehuan.cli.review import handle_fills_dedup, handle_review


def test_review_parser_keeps_required_local_inputs() -> None:
    args = _parser().parse_args(["review", "--plan", "plan.csv", "--fills", "fills.csv"])

    assert args.plan == "plan.csv"
    assert args.fills == "fills.csv"
    assert args.mapping is None
    assert args.command_handler is handle_review


def test_fills_dedup_cli_writes_audit_without_removing_rows(tmp_path, capsys) -> None:
    prior = tmp_path / "prior.csv"
    current = tmp_path / "current.csv"
    output = tmp_path / "dedup.csv"
    pd.DataFrame([{"trade_date": "2026-01-02", "symbol": "SH600000", "side": "BUY", "quantity": 100, "price": 10.0}]).to_csv(prior, index=False)
    pd.DataFrame([{"trade_date": "2026-01-02", "symbol": "SH600000", "side": "BUY", "quantity": 100, "price": 10.0}]).to_csv(current, index=False)

    exit_code = main([
        "fills-dedup", "--prior", str(prior), "--current", str(current), "--output", str(output),
    ])

    summary = json.loads(capsys.readouterr().out)
    result = pd.read_csv(output)
    assert exit_code == 0
    assert summary["automatic_rows_removed"] == 0
    assert len(result) == 1
    assert result.iloc[0]["classification"] == "POSSIBLE_DUPLICATE"
    assert _parser().parse_args([
        "fills-dedup", "--prior", str(prior), "--current", str(current), "--output", str(tmp_path / "another.csv"),
    ]).command_handler is handle_fills_dedup
