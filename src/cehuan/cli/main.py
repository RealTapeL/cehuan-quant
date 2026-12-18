"""策环命令行入口。模块解析本地数据、研究、回测和人工复盘命令，并将业务交给各自模块；正式基线仍受统一 readiness 门控，命令本身不代表券商自动执行。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from cehuan.cli.backtest import register_backtest_command
from cehuan.cli.baseline import register_baseline_commands
from cehuan.cli.baostock_capture import register_baostock_capture_commands
from cehuan.cli.daily_research import register_daily_research_commands
from cehuan.cli.lookback import register_lookback_commands
from cehuan.cli.market_data import register_market_data_commands
from cehuan.cli.plan import register_plan_command
from cehuan.cli.research import register_research_commands
from cehuan.cli.review import register_review_commands
from cehuan.cli.universe import register_universe_commands
from cehuan.data.canonical import read_bars
from cehuan.data.corporate_actions import DEFAULT_CORPORATE_ACTIONS
from cehuan.config import load_config
from cehuan.research.qlib_bridge import qlib_momentum_signals, qlib_static_loader_check


REPO_ROOT = Path(__file__).resolve().parents[3]


def _parser() -> argparse.ArgumentParser:
    """构建策环 argparse 命令与参数树。返回：包含采集、审计、研究、排名、回测与复盘子命令的 ArgumentParser；只定义接口，不执行命令。"""
    parser = argparse.ArgumentParser(prog="cehuan", description="策环：本地量化研究与人工审核工具")
    subs = parser.add_subparsers(dest="command", required=True)

    register_market_data_commands(subs.add_parser)

    register_baostock_capture_commands(subs.add_parser)

    register_universe_commands(subs.add_parser)

    register_backtest_command(subs.add_parser)

    register_baseline_commands(subs.add_parser)

    register_plan_command(subs.add_parser)

    register_research_commands(subs.add_parser)

    register_daily_research_commands(subs.add_parser)

    register_lookback_commands(subs.add_parser)

    register_review_commands(subs.add_parser)

    qlib = subs.add_parser("qlib-check", help="将规范数据交给 Qlib StaticDataLoader 读取")
    qlib.add_argument("--data", required=True)
    qlib.add_argument("--output", default="data/processed/qlib_snapshot.parquet")

    qlib_signals = subs.add_parser("qlib-signals", help="从 Qlib 静态数据计算动量研究特征")
    qlib_signals.add_argument("--data", required=True)
    qlib_signals.add_argument("--lookback", type=int)
    qlib_signals.add_argument("--data-output", default="data/processed/qlib_snapshot.parquet")
    qlib_signals.add_argument("--output", default="outputs/qlib_signals.csv")

    return parser


def main(argv: list[str] | None = None) -> int:
    """解析命令行并分发到数据、研究、回测或人工复盘入口。参数：argv 可注入命令参数，None 时读取进程参数。返回：进程退出码。副作用：按子命令读写文件或请求所配置的数据源；正式回测经过门控，review 只处理本地导入记录，不下单。异常：操作错误转换为非零退出码或由分支明确抛出。"""
    args = _parser().parse_args(argv)
    try:
        handler = getattr(args, "command_handler", None)
        if handler is not None:
            return handler(args, REPO_ROOT)

        if args.command == "qlib-check":
            result = qlib_static_loader_check(read_bars(args.data), REPO_ROOT / args.output)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command == "qlib-signals":
            config = load_config()
            result = qlib_momentum_signals(
                read_bars(args.data),
                REPO_ROOT / args.data_output,
                REPO_ROOT / args.output,
                int(args.lookback or config["strategy"]["lookback_sessions"]),
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
