"""历史股票池 CLI 的参数与合成导入路径测试。"""

import json

import pandas as pd

from cehuan.cli import universe
from cehuan.cli.main import _parser, main


def test_universe_commands_are_owned_by_universe_module() -> None:
    imported = _parser().parse_args([
        "universe-import", "--input", "members.csv", "--snapshot-id", "members-v1",
    ])
    audit = _parser().parse_args([
        "universe-audit", "--universe", "universe", "--bars", "bars.csv",
    ])
    unknown = _parser().parse_args([
        "universe-unknown-types", "--universe", "universe", "--bars", "bars.csv", "--output", "review.csv",
    ])

    assert imported.command_handler.__module__ == universe.__name__
    assert audit.command_handler.__module__ == universe.__name__
    assert unknown.command_handler.__module__ == universe.__name__


def test_universe_import_cli_writes_synthetic_snapshot(tmp_path, capsys) -> None:
    source = tmp_path / "members.csv"
    pd.DataFrame([{
        "trade_date": "2024-10-08",
        "symbol": "SH600000",
        "source": "synthetic-fixture",
        "source_record_date": "2024-10-08",
        "source_retrieved_at_utc": "2026-12-18T01:00:00Z",
        "security_type": "1",
        "daily_trade_status": "1",
        "is_st": "false",
    }]).to_csv(source, index=False)

    exit_code = main([
        "universe-import", "--input", str(source), "--snapshot-id", "synthetic-v1",
        "--output", str(tmp_path / "snapshots"),
    ])

    result = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert result["state"] == "complete"
    assert (tmp_path / "snapshots" / "synthetic-v1" / "manifest.json").is_file()
