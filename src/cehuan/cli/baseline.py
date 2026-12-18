"""正式基线准入审计与研究诊断 CLI。

这里负责收集、解析并校验基线命令的文件输入，再调用 readiness 或
敏感性诊断服务。正式门槛仍由 `research.baseline_readiness` 计算；诊断命令
必须显式声明 `--diagnostic`，不会把规则回退的研究结果包装成正式基线。
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from cehuan.config import load_config
from cehuan.data.canonical import read_bars
from cehuan.data.security_identity import read_security_identity_events
from cehuan.research.baseline_diagnostics import run_baseline_sensitivity
from cehuan.research.baseline_readiness import (
    build_baseline_readiness,
    readiness_input_hashes,
)


def register_baseline_commands(add_parser) -> None:
    """注册正式基线 readiness 和非正式敏感性诊断命令。"""
    readiness = add_parser(
        "baseline-readiness", help="审计正式历史基线的输入完整性并生成散列绑定报告；不运行回测",
    )
    readiness.add_argument("--data", required=True, help="经过点时过滤的规范 bars.csv")
    readiness.add_argument("--universe", required=True, help="包含 manifest.json 和 securities_by_date.csv 的快照目录")
    readiness.add_argument("--point-in-time-quality", required=True)
    readiness.add_argument("--identity-events", required=True)
    readiness.add_argument("--out-date-evidence", required=True)
    readiness.add_argument("--unknown-type-review", required=True)
    readiness.add_argument("--unknown-type-summary", help="默认读取 --unknown-type-review.csv.summary.json")
    readiness.add_argument("--unknown-type-bars", required=True)
    readiness.add_argument("--corporate-actions", required=True)
    readiness.add_argument("--corporate-action-coverage", required=True)
    readiness.add_argument("--market-rules", required=True)
    readiness.add_argument("--fees", required=True)
    readiness.add_argument("--benchmark-data", required=True)
    readiness.add_argument("--config")
    readiness.add_argument("--start", required=True, help="评价窗口开始日期 YYYY-MM-DD")
    readiness.add_argument("--end", required=True, help="评价窗口结束日期 YYYY-MM-DD")
    readiness.add_argument("--output", required=True, help="私有 baseline_readiness.json 输出路径")
    readiness.set_defaults(command_handler=handle_baseline_readiness)

    diagnostics = add_parser("baseline-diagnostics", help="按日期股票池运行冻结基线及单假设敏感性对照")
    diagnostics.add_argument("--data", required=True, help="规范 bars.csv")
    diagnostics.add_argument("--universe", required=True, help="股票池快照目录或 securities_by_date.csv")
    diagnostics.add_argument("--benchmark-data", required=True, help="独立基准规范日线 CSV")
    diagnostics.add_argument("--cash", type=float, required=True, help="研究演示资金，不是账户资金")
    diagnostics.add_argument("--config", help="策略配置；默认使用冻结的 configs/default.toml")
    diagnostics.add_argument("--output", help="私有结果目录；默认创建带时间戳的 outputs 子目录")
    diagnostics.add_argument("--diagnostic", action="store_true", help="确认本命令只运行非正式敏感性诊断")
    diagnostics.set_defaults(command_handler=handle_baseline_diagnostics)


def _repo_path(value: str, repo_root: Path) -> Path:
    """展开用户路径并把相对路径解释为仓库根目录路径。"""
    path = Path(value).expanduser()
    return path if path.is_absolute() else repo_root / path


def _configured_path(config: dict[str, object], key: str, argument: str | None, repo_root: Path) -> Path | None:
    """按 CLI 覆盖优先级解析数据配置路径，保持旧入口的相对路径语义。"""
    value = argument or config.get("data", {}).get(key)
    if not value:
        return None
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else repo_root / path


def _write_json(value: object, path: Path) -> None:
    """创建目标父目录并写入 UTF-8 JSON 报告。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def handle_baseline_readiness(args: argparse.Namespace, repo_root: Path) -> int:
    """重建正式 readiness 报告并按程序结论返回退出码。

    必需输入在读取前统一检查存在性，散列使用 readiness 服务规定的算法；
    返回码沿用原 CLI：READY 为 0，存在阻断项为 2。此命令只审计，不运行回测。
    """
    data_path = _repo_path(args.data, repo_root)
    universe_path = _repo_path(args.universe, repo_root)
    quality_path = _repo_path(args.point_in_time_quality, repo_root)
    identity_path = _repo_path(args.identity_events, repo_root)
    out_date_path = _repo_path(args.out_date_evidence, repo_root)
    unknown_review_path = _repo_path(args.unknown_type_review, repo_root)
    unknown_summary_path = (
        _repo_path(args.unknown_type_summary, repo_root)
        if args.unknown_type_summary
        else unknown_review_path.with_suffix(unknown_review_path.suffix + ".summary.json")
    )
    unknown_bars_path = _repo_path(args.unknown_type_bars, repo_root)
    actions_path = _repo_path(args.corporate_actions, repo_root)
    action_coverage_path = _repo_path(args.corporate_action_coverage, repo_root)
    rules_path = _repo_path(args.market_rules, repo_root)
    fees_path = _repo_path(args.fees, repo_root)
    benchmark_path = _repo_path(args.benchmark_data, repo_root)
    config_path = _repo_path(args.config, repo_root) if args.config else repo_root / "configs" / "default.toml"
    output_path = _repo_path(args.output, repo_root)
    required_paths = (
        data_path, universe_path, quality_path, identity_path, out_date_path,
        unknown_review_path, unknown_summary_path, unknown_bars_path, actions_path,
        action_coverage_path, rules_path, fees_path, benchmark_path, config_path,
    )
    absent = [str(path) for path in required_paths if not path.exists()]
    if absent:
        raise FileNotFoundError("正式基线审计输入不存在：" + ", ".join(absent))

    hashes = readiness_input_hashes(
        data=data_path,
        point_in_time_quality=quality_path,
        universe=universe_path,
        identity_events=identity_path,
        out_date_evidence=out_date_path,
        unknown_type_review=unknown_review_path,
        unknown_type_summary=unknown_summary_path,
        unknown_type_bars=unknown_bars_path,
        corporate_actions=actions_path,
        corporate_action_coverage=action_coverage_path,
        market_rules=rules_path,
        fees=fees_path,
        benchmark=benchmark_path,
        config=config_path,
    )
    report = build_baseline_readiness(
        data=read_bars(data_path),
        input_hashes=hashes,
        universe=universe_path,
        identity_events_path=identity_path,
        out_date_evidence_path=out_date_path,
        unknown_type_review_path=unknown_review_path,
        unknown_type_summary_path=unknown_summary_path,
        unknown_type_bars_path=unknown_bars_path,
        point_in_time_quality_path=quality_path,
        corporate_actions_path=actions_path,
        corporate_action_coverage_path=action_coverage_path,
        market_rules_path=rules_path,
        fees_path=fees_path,
        benchmark=read_bars(benchmark_path),
        evaluation_start=args.start,
        evaluation_end=args.end,
    )
    _write_json(report, output_path)
    print(json.dumps({
        "readiness_report": str(output_path),
        "decision": report["decision"],
        "blockers": report["blockers"],
        "report_sha256": report["report_sha256"],
    }, ensure_ascii=False, indent=2))
    return 0 if report["ready"] else 2


def handle_baseline_diagnostics(args: argparse.Namespace, repo_root: Path) -> int:
    """运行明确标记的敏感性诊断，拒绝把回退假设作为正式基线。"""
    # 此命令历史上没有展开路径中的 `~`，维持原有 CLI 路径语义。
    diagnostic_path = lambda value: Path(value) if Path(value).is_absolute() else repo_root / Path(value)
    data_path = diagnostic_path(args.data)
    universe_path = diagnostic_path(args.universe)
    benchmark_path = diagnostic_path(args.benchmark_data)
    output = diagnostic_path(args.output) if args.output else repo_root / "outputs" / "baseline-diagnostics" / (
        f"chq-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    )
    if universe_path.is_dir():
        universe_path = universe_path / "securities_by_date.csv"
    config = load_config(args.config)
    if not args.diagnostic:
        raise ValueError(
            "baseline-diagnostics 只运行含规则回退的研究敏感性场景；请显式附加 --diagnostic，"
            "不得将其结果称为正式基线"
        )
    identity_path = _configured_path(config, "security_identity_events_file", None, repo_root)
    identity_events = read_security_identity_events(identity_path) if identity_path else None
    result = run_baseline_sensitivity(
        bars=read_bars(data_path),
        membership=pd.read_csv(universe_path, dtype=str, keep_default_na=False),
        benchmark=read_bars(benchmark_path),
        initial_cash_cny=args.cash,
        frozen_config=config,
        output_dir=output,
        security_identity_events=identity_events,
        diagnostic=True,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0
