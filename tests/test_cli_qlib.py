"""Qlib CLI 参数和入口注册测试，不训练模型或下载数据。"""

from cehuan.cli import qlib
from cehuan.cli.main import _parser


def test_qlib_commands_keep_parser_contracts() -> None:
    check = _parser().parse_args(["qlib-check", "--data", "bars.csv"])
    signals = _parser().parse_args(["qlib-signals", "--data", "bars.csv", "--lookback", "10"])

    assert check.output == "data/processed/qlib_snapshot.parquet"
    assert signals.lookback == 10
    assert signals.output == "outputs/qlib_signals.csv"
    assert check.command_handler.__module__ == qlib.__name__
    assert signals.command_handler.__module__ == qlib.__name__
