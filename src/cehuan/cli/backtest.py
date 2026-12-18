"""回测命令的 CLI 适配层。

本模块负责注册回测参数并编排既有三个阶段：通过
``backtest.cli_inputs`` 准备和验证输入、调用 ``backtest.engine``，再由
``backtest.artifacts`` 发布结果。准入规则与数据装配仍归输入准备模块，
模拟计算仍归引擎；本层只保持命令行参数、退出码和终端输出契约。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from cehuan.backtest.artifacts import write_backtest_artifacts
from cehuan.backtest.cli_inputs import prepare_backtest_inputs
from cehuan.backtest.engine import run_backtest
from cehuan.config import load_config


def register_backtest_command(add_parser) -> None:
    """注册回测 CLI 参数。

    参数：``add_parser`` 是 argparse 子命令注册器。返回：无；将原有参数名、
    默认值、choices 和 help 文案绑定到 ``backtest`` 命令。副作用：修改解析器。
    """
    backtest = add_parser("backtest", help="运行技术基线回测")
    backtest.add_argument("--data", required=True)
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
    config = load_config(args.config)
    prepared = prepare_backtest_inputs(args, config, repo_root)

    run_started_at_utc = datetime.now(timezone.utc).isoformat()
    result = run_backtest(prepared.bars, args.cash, config, **prepared.engine_kwargs)
    run_completed_at_utc = datetime.now(timezone.utc).isoformat()

    prepared.verify_after_run(result)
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
