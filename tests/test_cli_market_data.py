"""AKShare 行情命令的参数契约和合成数据集成测试。"""

import json
from pathlib import Path

import pandas as pd

from cehuan.cli import market_data
from cehuan.cli.main import _parser, main


def test_market_data_commands_keep_parser_contracts() -> None:
    fetch = _parser().parse_args(["fetch", "--symbol", "SH600000", "--start", "20250101", "--end", "20250131"])
    pool = _parser().parse_args([
        "fetch-pool", "--universe", "pool.csv", "--start", "20250101", "--end", "20250131",
    ])
    quality = _parser().parse_args(["quality", "--data", "bars.csv"])

    assert fetch.source is None and fetch.output is None
    assert pool.output == "data/private/raw/pool_daily.csv"
    assert quality.calendar is None
    assert fetch.command_handler.__module__ == market_data.__name__
    assert pool.command_handler.__module__ == market_data.__name__
    assert quality.command_handler.__module__ == market_data.__name__


def test_fetch_cli_reuses_injected_provider_and_persists_synthetic_bars(tmp_path, monkeypatch, capsys) -> None:
    source = pd.read_csv(Path("examples/demo_daily.csv"))
    single_symbol = source.loc[source["symbol"].eq("SIM001")].copy()
    single_symbol["symbol"] = "SH600000"

    class StubProvider:
        def fetch_daily(self, symbol, start_date, end_date, name=None):
            assert symbol == "SH600000"
            return single_symbol.copy()

    monkeypatch.setattr(market_data, "_provider_for", lambda config, provider: StubProvider())
    output = tmp_path / "synthetic-bars.csv"

    exit_code = main([
        "fetch", "--symbol", "SH600000", "--start", "20250101", "--end", "20250910",
        "--output", str(output),
    ])

    result = json.loads(capsys.readouterr().out)
    saved = pd.read_csv(output, dtype={"symbol": str})
    assert exit_code == 0
    assert result["quality"]["healthy"] is True
    assert set(saved["symbol"]) == {"SH600000"}


def test_quality_cli_reports_synthetic_fixture_without_network(capsys) -> None:
    exit_code = main(["quality", "--data", "examples/demo_daily.csv"])

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert report["row_count"] == 720
    assert report["healthy"] is True
