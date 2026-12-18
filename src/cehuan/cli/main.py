"""策环命令行入口。模块解析本地数据、研究、回测和人工复盘命令，并将业务交给各自模块；正式基线仍受统一 readiness 门控，命令本身不代表券商自动执行。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

from cehuan.cli.backtest import register_backtest_command
from cehuan.cli.baseline import register_baseline_commands
from cehuan.cli.baostock_capture import register_baostock_capture_commands
from cehuan.cli.daily_research import register_daily_research_commands
from cehuan.cli.lookback import register_lookback_commands
from cehuan.cli.market_data import register_market_data_commands
from cehuan.cli.plan import register_plan_command
from cehuan.cli.research import register_research_commands
from cehuan.cli.review import register_review_commands
from cehuan.config import load_config
from cehuan.data.canonical import read_bars
from cehuan.data.corporate_actions import DEFAULT_CORPORATE_ACTIONS
from cehuan.data.security_identity import read_security_identity_events, sha256_file
from cehuan.data.universe_snapshot import (
    audit_baostock_universe_prices,
    export_baostock_universe_symbol_union,
)
from cehuan.data.universe_import import import_historical_universe_csv
from cehuan.data.unknown_types import audit_unknown_security_types
from cehuan.research.qlib_bridge import qlib_momentum_signals, qlib_static_loader_check


REPO_ROOT = Path(__file__).resolve().parents[3]


def _configured_path(config: dict[str, object], key: str, argument: str | None) -> Path | None:
    """从命令行参数或配置中解析可选路径。参数：config 为配置字典，key 为数据路径键，argument 为可选显式参数。返回：绝对/仓库相对 Path；未提供时返回 None。"""
    value = argument or config.get("data", {}).get(key)
    if not value:
        return None
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else REPO_ROOT / path


def _parser() -> argparse.ArgumentParser:
    """构建策环 argparse 命令与参数树。返回：包含采集、审计、研究、排名、回测与复盘子命令的 ArgumentParser；只定义接口，不执行命令。"""
    parser = argparse.ArgumentParser(prog="cehuan", description="策环：本地量化研究与人工审核工具")
    subs = parser.add_subparsers(dest="command", required=True)

    register_market_data_commands(subs.add_parser)

    register_baostock_capture_commands(subs.add_parser)

    universe_import = subs.add_parser(
        "universe-import", help="导入带逐日来源日期的外部历史股票池 CSV，不使用当前名单回填历史",
    )
    universe_import.add_argument("--input", required=True, help="历史成员 CSV；字段见 docs/data-contract.md")
    universe_import.add_argument("--snapshot-id", required=True)
    universe_import.add_argument("--output", default="data/private/universes")

    universe_symbols = subs.add_parser(
        "universe-symbols", help="从完成验证的历史股票池导出实际出现过的 type=1 证券并集",
    )
    universe_symbols.add_argument("--universe", required=True, help="已封存快照或全部日期均已验证的 partial 路径")
    universe_symbols.add_argument("--output", required=True, help="输出包含 symbol 列的私有 CSV")

    register_backtest_command(subs.add_parser)

    universe_audit = subs.add_parser("universe-audit", help="核对每日股票池、行情覆盖、停牌状态差异和退市样本覆盖")
    universe_audit.add_argument("--universe", required=True, help="包含 manifest.json 与 securities_by_date.csv 的股票池快照目录")
    universe_audit.add_argument("--bars", required=True, help="规范 bars.csv")
    universe_audit.add_argument("--identity-events", help="证券身份变更事件 CSV；默认读取配置")
    universe_audit.add_argument("--out-date-evidence", help="逐条退市边界独立证据 CSV；默认读取配置")
    universe_audit.add_argument("--output", default="outputs/universe-audit", help="私有审计结果目录")

    unknown_types = subs.add_parser("universe-unknown-types", help="按证券代码汇总 UNKNOWN_TYPE 成员与行情窗口；不自动推断证券类型")
    unknown_types.add_argument("--universe", required=True, help="股票池快照目录或 securities_by_date.csv")
    unknown_types.add_argument("--bars", required=True, help="规范日线 CSV，仅用于报告行情行覆盖观察")
    unknown_types.add_argument("--output", required=True, help="CSV 复核登记表；复跑会保留已有人工分类")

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

        if args.command == "universe-import":
            source = Path(args.input)
            output = Path(args.output)
            if not source.is_absolute():
                source = REPO_ROOT / source
            if not output.is_absolute():
                output = REPO_ROOT / output
            result = import_historical_universe_csv(source, output, args.snapshot_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command == "universe-symbols":
            universe = Path(args.universe)
            output = Path(args.output)
            if not universe.is_absolute():
                universe = REPO_ROOT / universe
            if not output.is_absolute():
                output = REPO_ROOT / output
            result = export_baostock_universe_symbol_union(universe, output)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command == "universe-audit":
            config = load_config()
            universe = Path(args.universe)
            bars = Path(args.bars)
            output = Path(args.output)
            if not universe.is_absolute():
                universe = REPO_ROOT / universe
            if not bars.is_absolute():
                bars = REPO_ROOT / bars
            if not output.is_absolute():
                output = REPO_ROOT / output
            identity_path = _configured_path(config, "security_identity_events_file", args.identity_events)
            out_date_path = _configured_path(config, "out_date_evidence_file", args.out_date_evidence)
            identity_events = read_security_identity_events(identity_path) if identity_path else None
            result = audit_baostock_universe_prices(
                universe,
                bars,
                output,
                security_identity_events=identity_events,
                security_identity_events_sha256=sha256_file(identity_path) if identity_path else None,
                out_date_evidence_path=out_date_path,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["healthy"] else 2

        if args.command == "universe-unknown-types":
            universe_path = Path(args.universe).expanduser()
            bars_path = Path(args.bars).expanduser()
            output_path = Path(args.output).expanduser()
            if not universe_path.is_absolute():
                universe_path = REPO_ROOT / universe_path
            if not bars_path.is_absolute():
                bars_path = REPO_ROOT / bars_path
            if not output_path.is_absolute():
                output_path = REPO_ROOT / output_path
            result = audit_unknown_security_types(universe_path, bars_path, output_path)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["classification_partition_balances"] else 2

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
