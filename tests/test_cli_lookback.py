"""冻结配对实验 CLI 参数与目录边界契约测试。"""

from pathlib import Path

import pytest

from cehuan.cli.lookback import _require_private_output
from cehuan.cli.main import _parser


def test_lookback_rank_cli_keeps_registered_defaults() -> None:
    args = _parser().parse_args([
        "lookback-pair-rank",
        "--data", "bars.csv",
        "--calendar", "calendar.csv",
        "--universe", "members.csv",
        "--pool", "pool.csv",
        "--capture-manifest", "capture.json",
        "--signal-date", "2026-12-17",
        "--output-dir", "data/private/run-1",
    ])

    assert args.config == "configs/default.toml"
    assert args.registration_freeze.endswith("lookback-10-vs-20-forward-20261217-v1/registration-freeze.json")
    assert args.signal_date == "2026-12-17"
    assert args.command_handler.__name__ == "handle_lookback_pair_rank"


def test_lookback_capture_cli_keeps_fixed_date_and_pool() -> None:
    args = _parser().parse_args([
        "lookback-pair-capture",
        "--output-dir", "data/private/capture-1",
    ])

    assert args.signal_date == "2026-12-17"
    assert args.pool.endswith("forward-small-20261106-akshare-v1/selected_pool.csv")
    assert args.resume is False
    assert args.command_handler.__name__ == "handle_lookback_pair_capture"


def test_lookback_outputs_must_remain_under_private_data(tmp_path: Path) -> None:
    _require_private_output(tmp_path / "data/private/run", tmp_path, "lookback-pair-rank")

    with pytest.raises(ValueError, match="必须位于 data/private"):
        _require_private_output(tmp_path / "outputs/run", tmp_path, "lookback-pair-rank")
