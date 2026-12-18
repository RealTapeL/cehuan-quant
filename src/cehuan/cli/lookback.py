"""10 日/20 日配对实验 CLI 入口。

本模块注册冻结登记实验的采集与排名命令，并负责路径边界、配置关联和
manifest 摘要。数据采集与排名规则仍由 `research.lookback_pair*` 实现；
本 CLI 不改变冻结日期、股票池或策略配置。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from cehuan.config import load_config
from cehuan.research.lookback_pair import create_lookback_pair_ranking
from cehuan.research.lookback_pair_capture import capture_lookback_pair_inputs


def register_lookback_commands(add_parser) -> None:
    """注册配对排名与冻结输入采集命令及其处理器。"""
    rank = add_parser(
        "lookback-pair-rank",
        help="按固定登记为 10 日与 20 日动量生成配对纸面排名；不计算收益或生成订单",
    )
    rank.add_argument("--data", required=True, help="同一来源的规范 bars.csv")
    rank.add_argument("--calendar", required=True, help="覆盖信号日和完整 21 日信号窗口的交易日历")
    rank.add_argument("--universe", required=True, help="逐日固定池成员 CSV，需覆盖 21 个信号窗口开市日")
    rank.add_argument("--pool", required=True, help="登记冻结的 selected_pool.csv")
    rank.add_argument("--capture-manifest", required=True, help="绑定本次所有输入散列的采集清单")
    rank.add_argument(
        "--registration-freeze",
        default="data/private/experiments/lookback-10-vs-20-forward-20261217-v1/registration-freeze.json",
    )
    rank.add_argument("--identity-events", help="证券身份事件 CSV；默认读取冻结配置中的路径")
    rank.add_argument("--config", default="configs/default.toml", help="必须与登记冻结配置哈希一致")
    rank.add_argument("--signal-date", required=True, help="登记的固定信号日 YYYY-MM-DD")
    rank.add_argument("--output-dir", required=True, help="必须为 data/private/ 下的新目录；已存在时拒绝覆盖")
    rank.set_defaults(command_handler=handle_lookback_pair_rank)

    capture = add_parser(
        "lookback-pair-capture",
        help="按冻结登记采集 10 只固定证券的配对排名输入；严格限时、限次，不生成排名",
    )
    capture.add_argument("--signal-date", default="2026-12-17", help="只能是登记的固定信号日 2026-12-17")
    capture.add_argument("--output-dir", required=True, help="data/private/ 下尚不存在的本次采集目录")
    capture.add_argument(
        "--registration-freeze",
        default="data/private/experiments/lookback-10-vs-20-forward-20261217-v1/registration-freeze.json",
    )
    capture.add_argument("--config", default="configs/default.toml", help="必须与登记冻结配置哈希一致")
    capture.add_argument(
        "--pool", default="data/private/experiments/forward-small-20261106-akshare-v1/selected_pool.csv",
        help="登记冻结的 10 只证券名单，不可替换或扩展",
    )
    capture.add_argument("--identity-events", help="身份事件 CSV；默认读取冻结配置中的路径")
    capture.add_argument("--resume", action="store_true", help="在 15:20 或 15:35 对同一目录续跑失败请求")
    capture.set_defaults(command_handler=handle_lookback_pair_capture)


def _repo_path(value: str, repo_root: Path) -> Path:
    """按仓库 CLI 约定解析用户路径，并展开 `~`。"""
    path = Path(value).expanduser()
    return (path if path.is_absolute() else repo_root / path).resolve()


def _identity_path(config: dict[str, object], override: str | None, repo_root: Path) -> Path:
    """解析身份事件文件；显式参数优先，否则使用配置路径。"""
    data = config.get("data", {})
    value = override or data.get("security_identity_events_file")
    if not value:
        raise ValueError("缺少证券身份事件输入路径")
    path = Path(str(value)).expanduser()
    # 保持旧 CLI `_configured_path()` 的路径语义：不对配置来源额外 realpath。
    return path if path.is_absolute() else repo_root / path


def _require_private_output(output_path: Path, repo_root: Path, command: str) -> None:
    """阻止配对实验将产物写到私有数据目录之外。"""
    private_root = (repo_root / "data" / "private").resolve()
    if private_root not in output_path.parents:
        raise ValueError(f"{command} 的 output-dir 必须位于 data/private/ 下")


def handle_lookback_pair_rank(args: argparse.Namespace, repo_root: Path) -> int:
    """校验排名输入路径并调用冻结配对排名器。"""
    config_path = _repo_path(args.config, repo_root)
    config = load_config(config_path)
    identity_path = _identity_path(config, args.identity_events, repo_root)
    output_path = _repo_path(args.output_dir, repo_root)
    _require_private_output(output_path, repo_root, "lookback-pair-rank")
    result = create_lookback_pair_ranking(
        bars_path=_repo_path(args.data, repo_root),
        config_path=config_path,
        calendar_path=_repo_path(args.calendar, repo_root),
        universe_path=_repo_path(args.universe, repo_root),
        pool_path=_repo_path(args.pool, repo_root),
        identity_events_path=identity_path,
        registration_freeze_path=_repo_path(args.registration_freeze, repo_root),
        capture_manifest_path=_repo_path(args.capture_manifest, repo_root),
        signal_date=args.signal_date,
        output_dir=output_path,
        mode="FORWARD_PAPER",
    )
    manifest = result["manifest"]
    print(json.dumps({
        "experiment_id": manifest["experiment_id"],
        "output_dir": result["output_dir"],
        "status": manifest["status"],
        "signal_date": manifest["signal_date"],
        "classification": manifest["classification"],
        "common_candidate_count": manifest.get("common_candidate_count"),
        "top5": manifest.get("top5"),
        "output_files": manifest.get("output_files"),
        "blocking_reasons": manifest["blocking_reasons"],
        "forward_outcomes_computed": manifest["forward_outcomes_computed"],
        "orders_generated": manifest["orders_generated"],
        "formal_baseline": manifest["formal_baseline"],
    }, ensure_ascii=False, indent=2))
    return 0 if manifest["status"] == "CAPTURED_FORWARD_RANKING_ONLY" else 2


def handle_lookback_pair_capture(args: argparse.Namespace, repo_root: Path) -> int:
    """校验冻结采集边界并调度有限请求采集器。"""
    config_path = _repo_path(args.config, repo_root)
    config = load_config(config_path)
    identity_path = _identity_path(config, args.identity_events, repo_root)
    output_path = _repo_path(args.output_dir, repo_root)
    _require_private_output(output_path, repo_root, "lookback-pair-capture")
    result = capture_lookback_pair_inputs(
        output_dir=output_path,
        registration_freeze_path=_repo_path(args.registration_freeze, repo_root),
        config_path=config_path,
        pool_path=_repo_path(args.pool, repo_root),
        identity_events_path=identity_path,
        signal_date=args.signal_date,
        resume=args.resume,
    )
    manifest = result["manifest"]
    print(json.dumps({
        "experiment_id": manifest["experiment_id"],
        "output_dir": result["output_dir"],
        "signal_date": manifest["signal_date"],
        "status": manifest["status"],
        "last_stage": manifest.get("last_stage"),
        "request_states": {
            key: {"status": value.get("status"), "attempts": len(value.get("attempts", []))}
            for key, value in manifest.get("requests", {}).items()
        },
        "calendar_outcome_horizon_status": manifest.get("calendar_outcome_horizon_status"),
        "blocking_reasons": manifest.get("blocking_reasons", []),
        "rankings_generated": manifest.get("rankings_generated", False),
        "orders_generated": manifest.get("orders_generated", False),
        "formal_baseline": manifest.get("formal_baseline", "NOT_READY"),
    }, ensure_ascii=False, indent=2))
    return 0 if manifest["status"] == "CAPTURED_INPUTS_READY" else 2
