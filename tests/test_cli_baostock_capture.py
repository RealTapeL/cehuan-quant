"""BaoStock 快照命令的参数契约测试，不发起外部请求。"""

from cehuan.cli import baostock_capture
from cehuan.cli.main import _parser


def test_baostock_capture_commands_keep_parser_contracts() -> None:
    snapshot = _parser().parse_args([
        "snapshot", "--symbols", "SH600000", "--start", "20250101", "--end", "20250131",
    ])
    universe = _parser().parse_args([
        "universe-snapshot", "--start", "20250101", "--end", "20250131", "--snapshot-id", "test-v1",
    ])

    assert snapshot.batch_size == 30
    assert snapshot.daily_request_budget == 49_000
    assert snapshot.command_handler.__module__ == baostock_capture.__name__
    assert universe.snapshot_id == "test-v1"
    assert universe.resume is False
    assert universe.command_handler.__module__ == baostock_capture.__name__
