"""回测命令的 CLI 适配层。

本模块负责注册回测参数并编排既有三个阶段：通过
``backtest.cli_inputs`` 准备和验证输入、调用 ``backtest.engine``，再由
``backtest.artifacts`` 发布结果。准入规则与数据装配仍归输入准备模块，
模拟计算仍归引擎；本层只保持命令行参数、退出码和终端输出契约。
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from cehuan.backtest.artifacts import write_backtest_artifacts
from cehuan.backtest.cli_inputs import prepare_backtest_inputs
from cehuan.config import load_config
from cehuan.data.research_dataset import load_research_dataset


def register_backtest_command(add_parser) -> None:
    """注册回测 CLI 参数。

    参数：``add_parser`` 是 argparse 子命令注册器。返回：无；将原有参数名、
    默认值、choices 和 help 文案绑定到 ``backtest`` 命令。副作用：修改解析器。
    """
    backtest = add_parser("backtest", help="运行技术基线回测")
    backtest.add_argument("--data")
    backtest.add_argument("--dataset", help="已封存的 canonical dataset 目录")
    backtest.add_argument("--cash", type=float, required=True)
    backtest.add_argument("--config")
    backtest.add_argument("--security-master")
    backtest.add_argument("--benchmark-data", help="可选独立基准规范日线 CSV")
    backtest.add_argument("--universe", help="仅供 --diagnostic 使用的每日股票池 CSV 或快照目录")
    backtest.add_argument("--prevalidated-quality", help="universe-audit 生成且与已过滤 --data 哈希匹配的 point_in_time_quality.json")
    backtest.add_argument("--identity-events", help="证券身份变更事件 CSV；默认读取配置")
    backtest.add_argument("--out-date-evidence", help="正式模式下绑定的逐条退市边界证据登记表")
    backtest.add_argument("--unknown-type-review", help="正式模式下绑定的未知类型逐代码分类表")
    backtest.add_argument("--unknown-type-summary", help="未知类型审计生成的 summary.json")
    backtest.add_argument("--unknown-type-bars", help="未知类型行情覆盖检查所用的原始规范 bars.csv")
    backtest.add_argument("--formal", action="store_true", help="正式历史基线；必须提供通过审计且与本次输入完全匹配的 readiness 报告")
    backtest.add_argument("--diagnostic", action="store_true", help="显式运行非正式研究诊断，可使用配置回退规则")
    backtest.add_argument(
        "--accounting-mode", choices=("legacy", "ledger_shadow", "ledger_v2"), default="legacy",
        help="研究账务路径；ledger_v2 是非正式诊断，不能用于 formal",
    )
    backtest.add_argument("--readiness", help="由 baseline-readiness 生成的就绪报告")
    backtest.add_argument("--readiness-universe", help="正式模式下绑定 readiness 的点时股票池快照目录")
    backtest.add_argument("--readiness-quality", help="正式模式下绑定 readiness 的点时质量 JSON")
    backtest.add_argument("--corporate-actions", help="正式模式下使用的公司行动表")
    backtest.add_argument("--accounting-events", help="带来源原件与人工复核字段的事件 CSV；仅限 ledger_v2 研究诊断")
    backtest.add_argument("--accounting-opening-snapshot", help="ledger_v2 分窗口续跑使用的前一期 accounting_snapshot.json")
    backtest.add_argument("--backtest-checkpoint", help="完整 rule-based ledger_v2 研究策略续跑 checkpoint")
    backtest.add_argument("--trading-calendar", help="checkpoint 续跑所用交易日历 CSV，至少覆盖期末后的下一开市日")
    backtest.add_argument("--corporate-action-coverage", help="逐证券公司行动覆盖与来源复核表")
    backtest.add_argument("--market-rules", help="有效日期交易规则 CSV")
    backtest.add_argument("--fees", help="有效日期历史费率 CSV")
    backtest.add_argument("--evaluation-start", help="正式模式评价区间开始日期 YYYY-MM-DD")
    backtest.add_argument("--evaluation-end", help="正式模式评价区间结束日期 YYYY-MM-DD")
    backtest.set_defaults(command_handler=run_backtest_command)


def run_backtest_command(args: argparse.Namespace, repo_root: Path) -> int:
    """准备、运行并发布一次回测。

    参数：``args`` 是 ``backtest`` 参数；``repo_root`` 用于配置默认路径及输出根目录。
    返回：成功为 0。副作用：读取用户指定输入、运行引擎、在 ``outputs`` 发布独立实验。
    准入和运行中哈希核对由准备对象负责；错误向 ``main`` 传播，以保留原 CLI 错误处理。
    """
    dataset = None
    if args.dataset:
        conflicting = ("data", "universe", "prevalidated_quality", "identity_events", "corporate_actions",
                       "trading_calendar", "market_rules", "fees", "security_master", "benchmark_data",
                       "accounting_events", "accounting_opening_snapshot", "backtest_checkpoint")
        if any(getattr(args, key) for key in conflicting):
            raise ValueError("--dataset 不能与旧行情、股票池或账务来源 flags 混用")
        dataset = load_research_dataset(Path(args.dataset) if Path(args.dataset).is_absolute() else repo_root / args.dataset)
        if ((args.evaluation_start and args.evaluation_start != dataset.evaluation_start.isoformat())
                or (args.evaluation_end and args.evaluation_end != dataset.evaluation_end.isoformat())):
            raise ValueError("BLOCKED: 评价窗口与 dataset 不一致")
        # TODO: 引擎尚未隔离预热交易与基准，禁止带 WARMUP 的 dataset 运行。
        if dataset.warmup_start < dataset.evaluation_start:
            raise ValueError("BLOCKED: dataset 包含 WARMUP；预热不交易功能尚未实现")
        if dataset.purpose == "COMPATIBILITY_FIXTURE":
            if not args.diagnostic or args.formal:
                raise ValueError("兼容夹具仅供诊断，不得用于研究结论或正式基线")
            print("COMPATIBILITY_FIXTURE：仅用于兼容测试，不能用于研究结论", file=sys.stderr)
        missing_sources = [role for role in ("market_rules", "fees") if role not in dataset.files]
        if missing_sources:
            raise ValueError("BLOCKED: dataset 缺少来源：" + ", ".join(missing_sources))
        args = copy.copy(args)
        args.evaluation_start = dataset.evaluation_start.isoformat()
        args.evaluation_end = dataset.evaluation_end.isoformat()
        args.data = str(dataset.files["bars"])
        args.identity_events = str(dataset.files["identity_events"])
        args.corporate_actions = str(dataset.files["corporate_actions"])
        args.trading_calendar = str(dataset.files["calendar"]) if args.accounting_mode == "ledger_v2" else None
        args.market_rules = str(dataset.files["market_rules"]) if "market_rules" in dataset.files else None
        args.fees = str(dataset.files["fees"]) if "fees" in dataset.files else None
        # 兼容夹具保留原引擎质量检查口径，避免改变 golden。
        args.prevalidated_quality = str(dataset.files["quality"]) if dataset.purpose != "COMPATIBILITY_FIXTURE" else None
    else:
        if not args.data:
            raise ValueError("请提供 --dataset，或在兼容期提供 --data")
        print("DEPRECATED：旧行情输入入口将在后续版本迁移至 --dataset", file=sys.stderr)
    config = load_config(args.config)
    prepared = prepare_backtest_inputs(args, config, repo_root)
    if dataset is not None and "evaluation_bars" in dataset.files:
        # 无预热且字节一致时，沿用冻结来源路径，使 checkpoint 保持可重现。
        if dataset.file_sha256["evaluation_bars"] == dataset.file_sha256["bars"]:
            prepared.engine_kwargs["source_data_path"] = dataset.files["evaluation_bars"]

    run_started_at_utc = datetime.now(timezone.utc).isoformat()
    result = prepared.run(args.cash, config)
    run_completed_at_utc = datetime.now(timezone.utc).isoformat()

    prepared.verify_after_run(result)
    if dataset is not None:
        dataset.verify_unchanged()
    folder, published_metrics = write_backtest_artifacts(
        repo_root / "outputs",
        result,
        config,
        run_started_at_utc=run_started_at_utc,
        run_completed_at_utc=run_completed_at_utc,
        input_copies=prepared.artifact_inputs,
        accounting_event_source_audit=(
            prepared.accounting_event_bundle.source_audit
            if prepared.accounting_event_bundle is not None else None
        ),
        universe_summary=prepared.universe_summary,
        universe_discrepancies=prepared.universe_discrepancies,
    )
    print(json.dumps({
        "experiment_dir": str(folder),
        "metrics": _console_metrics_summary(published_metrics),
    }, ensure_ascii=False, indent=2))
    return 0


def _console_metrics_summary(metrics: dict[str, object]) -> dict[str, object]:
    """压缩终端展示中的滚动窗口明细，不修改归档指标。"""
    summary = dict(metrics)
    evaluation = summary.get("chronological_evaluation")
    if isinstance(evaluation, dict):
        evaluation_summary = dict(evaluation)
        rolling = evaluation_summary.get("rolling_fixed_rule_diagnostics")
        if isinstance(rolling, dict):
            rolling_summary = dict(rolling)
            windows = rolling_summary.pop("windows", [])
            rolling_summary["window_count"] = len(windows)
            evaluation_summary["rolling_fixed_rule_diagnostics"] = rolling_summary
        summary["chronological_evaluation"] = evaluation_summary
    return summary
