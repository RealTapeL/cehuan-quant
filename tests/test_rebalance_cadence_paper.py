"""验证 20/10 日配对纸面调度、空目标、缺排名恢复与 checkpoint 续跑。"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from cehuan.research.rebalance_cadence_paper import (
    _read_checkpoint,
    run_synthetic_acceptance,
)


def test_synthetic_acceptance_records_d10_swap_and_all_40_sessions(tmp_path: Path) -> None:
    """完整合成验收应产生 40 行，并覆盖登记的调仓相位和异常边界。"""
    result = run_synthetic_acceptance(tmp_path / "cadence-demo")
    daily = pd.read_csv(result["daily_comparison"], dtype=str, keep_default_na=False)

    assert len(daily) == 40
    assert daily["session_label"].tolist() == [f"D{index}" for index in range(40)]
    d0, d10, d20, d30 = (daily.iloc[index] for index in (0, 10, 20, 30))
    assert d0["group20_updated"] == d0["group10_updated"] == "True"
    assert d10["group20_updated"] == "False" and d10["group10_updated"] == "True"
    assert json.loads(d10["group10_entered"]) == ["SZ000001"]
    assert json.loads(d10["group10_exited"]) == ["SH600008"]
    assert d10["group20_targets"] == d0["group20_targets"]
    assert d20["group20_updated"] == d20["group10_updated"] == "True"
    assert d30["group20_updated"] == "False" and d30["group10_updated"] == "True"
    assert daily.iloc[-1]["period_status"] == "COMPLETE"
    assert result["resume_equal_to_continuous"] is True
    assert result["empty_target_check"] == "PASSED"
    assert result["missing_d10_recovery_check"] == "PASSED"
    assert result["missing_d10_period_status"] == "INCOMPLETE"


def test_checkpoint_tampering_is_rejected_after_synthetic_resume(tmp_path: Path) -> None:
    """续跑 checkpoint 的状态变化不能靠改写内容通过哈希校验。"""
    result = run_synthetic_acceptance(tmp_path / "cadence-demo")
    checkpoint_path = Path(result["resume_comparison"]).parent / "schedule-checkpoint.json"
    value = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    value["next_session_index"] = 39
    checkpoint_path.write_text(json.dumps(value), encoding="utf-8")

    with pytest.raises(ValueError, match="状态哈希不匹配"):
        _read_checkpoint(checkpoint_path, expected_plan_sha256=value["input_plan_sha256"])
