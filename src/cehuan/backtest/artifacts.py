"""把一次已核验的回测结果发布为独立实验归档。"""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pandas as pd

from cehuan.data.security_identity import sha256_file


def _write_json(value: object, path: Path) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def _runtime_manifest(
    experiment: str,
    metrics: Mapping[str, Any],
    result: Mapping[str, Any],
    candidate_pool_sha256: str,
    run_started_at_utc: str,
    run_completed_at_utc: str,
) -> dict[str, Any]:
    """记录候选池、输入哈希和本次运行的生成时段。"""
    return {
        "schema_version": 1,
        "manifest_type": "BACKTEST_RUNTIME_ARTIFACT_MANIFEST",
        "experiment_id": experiment,
        "run_started_at_utc": run_started_at_utc,
        "run_completed_at_utc": run_completed_at_utc,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "runtime_artifacts": {
            "candidate-pool-by-signal.csv": {
                "path": "candidate-pool-by-signal.csv",
                "sha256": candidate_pool_sha256,
                "row_count": int(len(result["candidate_pool"])),
                "signal_dates": sorted(result["candidate_pool"]["signal_date"].astype(str).unique().tolist()),
                "generation_source": "candidate rows captured from rank_precomputed_day inside run_backtest and sealed by this CLI run output manifest",
                "generation_timestamp_precision": "within_run_interval_only; per-row historical publication time is not proved",
            }
        },
        "input_bindings": {
            "source_input_file_sha256": metrics.get("current_window_input_file_sha256"),
            "normalized_data_version_sha256": metrics.get("data_version_sha256"),
            "config_sha256": metrics.get("config_sha256"),
            "code_commit": metrics.get("git_commit"),
            "code_worktree_dirty": metrics.get("git_dirty"),
        },
        "authenticity": {
            "manifest_signature": "UNSIGNED",
            "trusted_external_timestamp": "UNVERIFIED",
            "meaning": "The manifest binds the candidate artifact produced by this CLI run; it is not tamper-proof proof of wall-clock creation time or vendor availability.",
        },
        "result_type": metrics.get("result_type"),
        "broker_connected": False,
        "orders_generated": False,
    }


def write_backtest_artifacts(
    output_root: Path,
    result: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    run_started_at_utc: str,
    run_completed_at_utc: str,
    input_copies: Mapping[str, Path | None],
    accounting_event_source_audit: pd.DataFrame | None = None,
    universe_summary: Mapping[str, Any] | None = None,
    universe_discrepancies: pd.DataFrame | None = None,
) -> tuple[Path, dict[str, Any]]:
    """写齐实验文件再发布目录，并保留终端及旧工具读取的便捷输出。"""
    metrics = dict(result["metrics"])
    experiment = str(metrics["experiment_id"])
    experiment_root = output_root / "experiments"
    target = experiment_root / experiment
    experiment_root.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(f"回测实验目录已存在：{target}")

    with TemporaryDirectory(prefix=".backtest-", dir=experiment_root) as temporary:
        stage = Path(temporary) / "artifacts"
        stage.mkdir()
        for name, source in input_copies.items():
            if source is not None:
                shutil.copyfile(source, stage / name)
        if accounting_event_source_audit is not None:
            accounting_event_source_audit.to_csv(stage / "accounting_event_source_audit.csv", index=False)

        for key, name in (
            ("equity_curve", "equity_curve.csv"),
            ("candidate_pool", "candidate-pool-by-signal.csv"),
            ("trades", "trades.csv"),
            ("blocked_orders", "blocked_orders.csv"),
            ("security_events", "security_events.csv"),
            ("open_positions", "open_positions.csv"),
        ):
            result[key].to_csv(stage / name, index=False)
        candidate_pool_sha256 = sha256_file(stage / "candidate-pool-by-signal.csv")
        metrics["candidate_pool_file_sha256"] = candidate_pool_sha256
        if "accounting_journal" in result:
            result["accounting_journal"].to_csv(stage / "accounting_journal.csv", index=False)
        if "accounting_snapshot" in result:
            snapshot = result["accounting_snapshot"]
            _write_json(asdict(snapshot) if is_dataclass(snapshot) else snapshot, stage / "accounting_snapshot.json")
        if "backtest_checkpoint" in result:
            checkpoint = stage / "backtest_checkpoint.json"
            _write_json(result["backtest_checkpoint"].to_dict(), checkpoint)
            metrics["backtest_checkpoint_file_sha256"] = sha256_file(checkpoint)
        if universe_summary is not None:
            if universe_discrepancies is None:
                raise ValueError("点时股票池审计缺少差异明细")
            _write_json(universe_summary, stage / "point_in_time_universe_audit.json")
            universe_discrepancies.to_csv(stage / "point_in_time_universe_discrepancies.csv", index=False)

        _write_json(metrics, stage / "metrics.json")
        (stage / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _write_json(
            _runtime_manifest(
                experiment, metrics, result, candidate_pool_sha256, run_started_at_utc, run_completed_at_utc,
            ),
            stage / "experiment-manifest.json",
        )
        if target.exists():
            raise FileExistsError(f"回测实验目录已存在：{target}")
        stage.rename(target)

    for source, alias in (
        ("metrics.json", "backtest_metrics.json"),
        ("trades.csv", "trades.csv"),
        ("equity_curve.csv", "equity_curve.csv"),
    ):
        shutil.copyfile(target / source, output_root / alias)
    return target, metrics
