"""策环测试模块：验证回测 CLI 将实际候选池封存进运行清单。 测试均应使用受控夹具，不访问真实券商；涉及网络的分支由测试替身隔离。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pandas as pd
import pytest

from cehuan.backtest.artifacts import write_backtest_artifacts
from cehuan.cli.main import main as cli_main
from cehuan.research.candidate_artifacts import (
    classify_candidate_inventory,
    inspect_original_run_candidate_anchor,
)
from test_core_workflow import bars


def test_backtest_cli_seals_candidate_pool_in_run_manifest(tmp_path: Path, monkeypatch, capsys) -> None:
    """验证回测CLI封存候选股票池在运行清单。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录；`monkeypatch`：pytest 提供的环境/属性替换工具；`capsys`：pytest 提供的标准输出捕获工具。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    import cehuan.cli.main as cli_module

    data_path = tmp_path / "bars.csv"
    bars(days=30).to_csv(data_path, index=False)
    output_root = tmp_path / "project-output"
    monkeypatch.setattr(cli_module, "REPO_ROOT", output_root)
    repo = Path(__file__).resolve().parents[1]

    code = cli_main([
        "backtest", "--diagnostic", "--data", str(data_path), "--cash", "100000",
        "--config", str(repo / "configs/default.toml"),
        "--identity-events", str(repo / "configs/security_identity_events.csv"),
        "--corporate-actions", str(repo / "configs/corporate_actions.csv"),
    ])
    assert code == 0
    output = json.loads(capsys.readouterr().out)["experiment_dir"]
    output_dir = Path(output)
    candidate = output_dir / "candidate-pool-by-signal.csv"
    manifest_path = output_dir / "experiment-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = manifest["runtime_artifacts"]["candidate-pool-by-signal.csv"]["sha256"]
    assert hashlib.sha256(candidate.read_bytes()).hexdigest() == expected
    metrics_path = output_dir / "metrics.json"
    assert json.loads(metrics_path.read_text(encoding="utf-8"))["candidate_pool_file_sha256"] == expected
    for experiment_file, latest_file in (
        ("metrics.json", "backtest_metrics.json"), ("trades.csv", "trades.csv"), ("equity_curve.csv", "equity_curve.csv"),
    ):
        assert (output_dir / experiment_file).read_bytes() == (output_root / "outputs" / latest_file).read_bytes()
    assert manifest["runtime_artifacts"]["candidate-pool-by-signal.csv"]["row_count"] > 0
    assert manifest["authenticity"]["trusted_external_timestamp"] == "UNVERIFIED"
    assert manifest["broker_connected"] is False
    assert manifest["orders_generated"] is False
    anchor = classify_candidate_inventory(candidate, None)
    assert anchor["status"] == "NOT_PROVIDED"
    assert anchor["original_run_time_anchor"] == "UNVERIFIED"
    runtime_anchor = inspect_original_run_candidate_anchor(manifest_path, candidate)
    assert runtime_anchor["status"] == "UNVERIFIED"
    assert runtime_anchor["manifest_status"] == "RUNTIME_HASH_CLAIM_MATCHED_BUT_MANIFEST_AUTHENTICITY_UNVERIFIED"



def test_backtest_export_failure_preserves_previous_outputs(tmp_path, monkeypatch):
    """实验写到一半失败时，只清理临时目录，保留上一轮已发布的结果。"""
    outputs = tmp_path / "outputs"
    previous = outputs / "experiments" / "previous"
    previous.mkdir(parents=True)
    for file_name in ("backtest_metrics.json", "trades.csv", "equity_curve.csv"):
        (outputs / file_name).write_text("previous output\n", encoding="utf-8")
    result = {
        "metrics": {"experiment_id": "incomplete"},
        **{name: pd.DataFrame({"signal_date": ["2026-11-20"]}) for name in (
            "equity_curve", "candidate_pool", "trades", "blocked_orders", "security_events", "open_positions",
        )},
    }
    write_csv = pd.DataFrame.to_csv

    def fail_on_trade_csv(frame, path, *args, **kwargs):
        if path.name == "trades.csv":
            assert path.with_name("candidate-pool-by-signal.csv").is_file()
            raise OSError("simulate a failed write")
        return write_csv(frame, path, *args, **kwargs)

    monkeypatch.setattr(pd.DataFrame, "to_csv", fail_on_trade_csv)
    with pytest.raises(OSError, match="simulate a failed write"):
        write_backtest_artifacts(
            outputs, result, {}, input_copies={},
            run_started_at_utc="2026-11-20T10:30:00+00:00", run_completed_at_utc="2026-11-20T10:31:00+00:00",
        )

    assert list((outputs / "experiments").iterdir()) == [previous]
    for file_name in ("backtest_metrics.json", "trades.csv", "equity_curve.csv"):
        assert (outputs / file_name).read_text(encoding="utf-8") == "previous output\n"
