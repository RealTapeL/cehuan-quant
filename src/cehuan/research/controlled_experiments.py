"""受控候选实验器。它只允许通过登记的参数路径创建独立候选配置，并复用现有回测入口比较候选与基线；不修改当前有效策略，未实现规则必须明确阻断。"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
from typing import Any

import pandas as pd

from cehuan.backtest.engine import run_backtest


SUPPORTED_HYPOTHESIS_PATHS = {
    "strategy.rebalance_sessions": {"kind": "integer", "minimum": 1, "maximum": 30},
    "strategy.lookback_sessions": {"kind": "integer", "minimum": 2, "maximum": 30},
    "strategy.min_momentum": {"kind": "number", "minimum": -0.5, "maximum": 0.5},
}
MAX_CHANGES_PER_EXPERIMENT = 1


def build_experiment_capabilities(baseline_config: dict[str, Any]) -> dict[str, Any]:
    """根据执行器白名单和冻结配置生成 Agent 可见的实验能力说明。
    参数：baseline_config 为只读基线配置。
    返回：受支持路径、类型/范围、当前值和单变量限制。
    限制：能力清单是提示信息，输出仍需由执行器再次校验。"""
    parameters: list[dict[str, Any]] = []
    for path, contract in SUPPORTED_HYPOTHESIS_PATHS.items():
        section, key = path.split(".", 1)
        if section not in baseline_config or key not in baseline_config[section]:
            raise ValueError(f"冻结策略配置缺少受控实验参数：{path}")
        current_value = baseline_config[section][key]
        if isinstance(current_value, bool) or not isinstance(current_value, (int, float)):
            raise ValueError(f"冻结策略参数类型与受控实验映射不一致：{path}")
        parameters.append({
            "config_path": path,
            "value_type": contract["kind"],
            "minimum_inclusive": contract["minimum"],
            "maximum_inclusive": contract["maximum"],
            "current_value": current_value,
        })
    return {
        "source": "cehuan.research.controlled_experiments.SUPPORTED_HYPOTHESIS_PATHS",
        "maximum_changes_per_experiment": MAX_CHANGES_PER_EXPERIMENT,
        "supported_parameters": parameters,
    }


def _sha256(path: Path) -> str:
    """计算文件的 SHA-256。
    参数：path 为待摘要文件。
    返回：十六进制摘要；读取失败时抛出异常。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json_write(value: object, path: Path) -> None:
    """以项目约定写入 JSON 文件。
    参数：value 为可序列化对象，path 为目标路径。
    副作用：创建或写入目标文件；调用方需保证 run_dir 唯一以避免覆盖。"""
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")


def _apply_one_change(baseline_config: dict[str, Any], change: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """将一项已登记的参数变更应用到配置副本。
    参数：baseline_config 为冻结配置，change 描述单一路径和值。
    返回：新的候选配置及规范化变更记录。
    异常：路径不受支持、值越界或类型不符时拒绝，不触碰基线配置。"""
    path = str(change["config_path"])
    contract = SUPPORTED_HYPOTHESIS_PATHS.get(path)
    if contract is None:
        return None, f"{path} 尚未进入受控实验映射清单，状态为 PENDING_IMPLEMENTATION"
    section, key = path.split(".", 1)
    actual_current = baseline_config.get(section, {}).get(key)
    if change.get("current_value") != actual_current:
        return None, f"{path} current_value 与冻结基线不一致；拒绝套用旧假设"
    value = change.get("proposed_value")
    if contract["kind"] == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return None, f"{path} proposed_value 必须是整数"
    elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return None, f"{path} proposed_value 必须是有限数值"
    if not contract["minimum"] <= float(value) <= contract["maximum"]:
        return None, f"{path} proposed_value 超出受控范围"
    candidate = copy.deepcopy(baseline_config)
    candidate[section][key] = value
    return candidate, None


def review_research_proposal(hypothesis: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """检查单项研究提案能否映射到受控参数，不执行实验或修改基线配置。

    不支持的规则保留待实现；已支持参数仍由同模块的配置映射器校验
    当前值、类型和范围，避免报告入口各自实现一套准入规则。
    """
    changes = hypothesis["proposed_changes"]
    if len(changes) != 1:
        return {
            "status": "REJECTED_CHANGE_COUNT",
            "items": [{"status": "REJECTED", "reason": "本阶段只接受一项可检验改动。"}],
        }
    change = changes[0]
    path = change["config_path"]
    if path not in SUPPORTED_HYPOTHESIS_PATHS:
        return {
            "status": "PENDING_IMPLEMENTATION",
            "items": [{
                "config_path": path,
                "status": "PENDING_IMPLEMENTATION",
                "reason": "该参数/规则不在受控实验器支持清单；没有被应用或执行。",
            }],
        }
    _, reason = _apply_one_change(config, change)
    if reason:
        return {
            "status": "REJECTED_SUPPORTED_PARAMETER_CHANGE",
            "items": [{"config_path": path, "status": "REJECTED", "reason": reason}],
        }
    return {
        "status": "VALIDATED_PROPOSAL_NOT_EXECUTED",
        "items": [{
            "config_path": path,
            "current_value": change.get("current_value"),
            "proposed_value": change.get("proposed_value"),
            "status": "VALIDATED_PROPOSAL_ONLY",
            "reason": "通过受控参数范围校验；没有改动有效策略，也没有运行回测。",
        }],
    }


def run_candidate_experiment(
    *,
    run_dir: Path,
    bars: pd.DataFrame,
    baseline_config: dict[str, Any],
    baseline_backtest: dict[str, Any],
    hypothesis: dict[str, Any],
) -> dict[str, str]:
    """在相同输入和初始条件下运行一个受控候选实验。
    参数：run_dir 为独立目录，bars 为规范行情，baseline_config/backtest 为基线，hypothesis 为候选假设。
    返回：实验状态、参数差异、指标和产物清单。
    副作用：写入候选配置、结果和哈希；复用回测引擎。
    异常：假设不是单一受支持改动或回测被门控时明确失败。"""
    run_dir = run_dir.expanduser().resolve()
    bars_path = run_dir / "synthetic_bars.csv"
    baseline_metrics_path = run_dir / "baseline_metrics.json"
    if not bars_path.is_file() or not baseline_metrics_path.is_file():
        raise FileNotFoundError("候选实验需要 synthetic-cycle 已写出的基线行情和基线指标")
    bars_sha256 = _sha256(bars_path)
    frame_digest = hashlib.sha256(bars.to_csv(index=False, lineterminator="\n").encode("utf-8")).hexdigest()
    if bars_sha256 != frame_digest:
        raise ValueError("候选实验行情与 synthetic-cycle 冻结行情字节不一致")

    registration: dict[str, Any] = {
        "schema": "cehuan.controlled_synthetic_experiment.v1",
        "experiment_id": hypothesis["experiment_id"],
        "hypothesis_id": hypothesis["hypothesis_id"],
        "result_type": "synthetic_candidate_comparison_not_market_research",
        "status": "NOT_RUN",
        "input_bars_sha256": bars_sha256,
        "baseline_config_sha256": _sha256(run_dir / "baseline_config.json"),
        "baseline_metrics_sha256": _sha256(baseline_metrics_path),
        "same_data_and_initial_conditions": True,
        "same_backtest_engine": "cehuan.backtest.engine.run_backtest",
        "same_accounting_mode": "ledger_v2",
        "changed_parameters": [],
        "pending_implementation": [],
        "broker_connected": False,
        "orders_generated": False,
    }
    changes = hypothesis["proposed_changes"]
    if hypothesis["status"] != "PROPOSED":
        registration["status"] = "BLOCKED_BY_HYPOTHESIS_STATUS"
        registration["pending_implementation"] = [f"hypothesis status is {hypothesis['status']}; candidate not executed"]
        _json_write(registration, run_dir / "candidate_experiment.json")
        return {"candidate_experiment": "candidate_experiment.json"}
    if len(changes) != MAX_CHANGES_PER_EXPERIMENT:
        registration["status"] = "REJECTED_CHANGE_COUNT_NOT_CONTROLLED"
        registration["pending_implementation"] = [
            f"one-factor-at-a-time contract requires exactly {MAX_CHANGES_PER_EXPERIMENT} proposed change"
        ]
        _json_write(registration, run_dir / "candidate_experiment.json")
        return {"candidate_experiment": "candidate_experiment.json"}
    candidate_config, reason = _apply_one_change(baseline_config, changes[0])
    if reason:
        registration["status"] = "NEEDS_IMPLEMENTATION_OR_REVIEW"
        registration["pending_implementation"] = [reason]
        registration["changed_parameters"] = [{
            "config_path": changes[0]["config_path"],
            "proposed_value": changes[0]["proposed_value"],
            "status": "PENDING_IMPLEMENTATION",
        }]
        _json_write(registration, run_dir / "candidate_experiment.json")
        return {"candidate_experiment": "candidate_experiment.json"}

    assert candidate_config is not None
    _json_write(candidate_config, run_dir / "candidate_config.json")
    candidate = run_backtest(
        bars,
        100_000.0,
        candidate_config,
        security_identity_events=pd.DataFrame(),
        corporate_actions=pd.DataFrame(),
        accounting_mode="ledger_v2",
    )
    candidate_metrics = dict(candidate["metrics"])
    candidate_metrics.update({
        "experiment_id": hypothesis["experiment_id"],
        "hypothesis_id": hypothesis["hypothesis_id"],
        "result_type": "synthetic_candidate_comparison_not_market_research",
    })
    _json_write(candidate_metrics, run_dir / "candidate_metrics.json")
    candidate["equity_curve"].to_csv(run_dir / "candidate_equity_curve.csv", index=False)
    candidate["trades"].to_csv(run_dir / "candidate_trades.csv", index=False)
    registration.update({
        "status": "COMPLETED_SYNTHETIC_ONLY",
        "changed_parameters": [{
            "config_path": changes[0]["config_path"],
            "baseline_value": changes[0].get("current_value"),
            "candidate_value": changes[0]["proposed_value"],
            "status": "APPLIED_TO_CANDIDATE_CONFIG_ONLY",
        }],
        "candidate_config_sha256": _sha256(run_dir / "candidate_config.json"),
        "candidate_metrics_sha256": _sha256(run_dir / "candidate_metrics.json"),
        "candidate_trades_sha256": _sha256(run_dir / "candidate_trades.csv"),
        "baseline_trade_count": int(len(baseline_backtest["trades"])),
        "candidate_trade_count": int(len(candidate["trades"])),
        "metric_comparison": {
            "baseline_total_return": baseline_backtest["metrics"].get("total_return"),
            "candidate_total_return": candidate["metrics"].get("total_return"),
            "baseline_max_drawdown": baseline_backtest["metrics"].get("max_drawdown"),
            "candidate_max_drawdown": candidate["metrics"].get("max_drawdown"),
            "interpretation": "程序计算结果仅描述此合成输入；不构成策略收益或优劣结论。",
        },
    })
    _json_write(registration, run_dir / "candidate_experiment.json")
    return {
        "candidate_config": "candidate_config.json",
        "candidate_metrics": "candidate_metrics.json",
        "candidate_equity_curve": "candidate_equity_curve.csv",
        "candidate_trades": "candidate_trades.csv",
        "candidate_experiment": "candidate_experiment.json",
    }
