"""策环命令行入口。模块解析本地数据、研究、回测和人工复盘命令，并将业务交给各自模块；正式基线仍受统一 readiness 门控，命令本身不代表券商自动执行。"""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

import pandas as pd

from cehuan.cli.backtest import register_backtest_command
from cehuan.cli.baseline import register_baseline_commands
from cehuan.cli.daily_research import register_daily_research_commands
from cehuan.cli.lookback import register_lookback_commands
from cehuan.cli.plan import register_plan_command
from cehuan.cli.research import register_research_commands
from cehuan.cli.review import register_review_commands
from cehuan.config import load_config
from cehuan.data.akshare_adapter import make_akshare_provider
from cehuan.data.baostock_adapter import BaoStockSession, create_baostock_snapshot
from cehuan.data.canonical import read_bars, write_bars
from cehuan.data.corporate_actions import DEFAULT_CORPORATE_ACTIONS
from cehuan.data.quality import check_data_quality
from cehuan.data.security_identity import read_security_identity_events, sha256_file
from cehuan.data.pool import fetch_pool_daily
from cehuan.data.security_master import apply_security_master
from cehuan.data.universe_snapshot import (
    audit_baostock_universe_prices,
    create_baostock_universe_snapshot,
    export_baostock_universe_symbol_union,
    record_baostock_universe_failure,
)
from cehuan.data.universe_import import import_historical_universe_csv
from cehuan.data.unknown_types import audit_unknown_security_types
from cehuan.research.qlib_bridge import qlib_momentum_signals, qlib_static_loader_check


REPO_ROOT = Path(__file__).resolve().parents[3]


def _provider_for(config: dict[str, object], source: str | None):
    """按显式来源或配置选择 AKShare 数据提供器。参数：config 为项目配置，source 可覆盖默认来源。返回：相应 provider 对象；配置值不等于数据覆盖已验证。"""
    configured = str(config.get("data", {}).get("provider", "eastmoney"))
    return make_akshare_provider(source or configured)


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

    fetch = subs.add_parser("fetch", help="通过 AKShare 获取单只 A 股日线并检查质量")
    fetch.add_argument("--symbol", required=True)
    fetch.add_argument("--start", required=True, help="YYYYMMDD")
    fetch.add_argument("--end", required=True, help="YYYYMMDD")
    fetch.add_argument("--name")
    fetch.add_argument("--source", choices=("eastmoney", "tencent"), help="行情来源；默认读取配置")
    fetch.add_argument("--max-age-days", type=int, help="可选的最大日历日滞后；未提供交易日历时仅作粗略检查")
    fetch.add_argument("--calendar", help="可选交易日历 CSV，用于检查行情日期覆盖")
    fetch.add_argument("--output")
    fetch.add_argument("--security-master", help="带有效日期的证券状态 CSV")

    fetch_pool = subs.add_parser("fetch-pool", help="按有限股票池 CSV 顺序获取完整日线；失败时不保存部分结果")
    fetch_pool.add_argument("--universe", required=True, help="包含 symbol/name 列的 CSV")
    fetch_pool.add_argument("--start", required=True, help="YYYYMMDD")
    fetch_pool.add_argument("--end", required=True, help="YYYYMMDD")
    fetch_pool.add_argument("--security-master")
    fetch_pool.add_argument("--source", choices=("eastmoney", "tencent"), help="行情来源；默认读取配置")
    fetch_pool.add_argument("--max-age-days", type=int, help="可选的最大日历日滞后；未提供交易日历时仅作粗略检查")
    fetch_pool.add_argument("--calendar", help="可选交易日历 CSV，用于检查行情日期覆盖")
    fetch_pool.add_argument("--output", default="data/private/raw/pool_daily.csv")

    snapshot = subs.add_parser("snapshot", help="获取带原始响应和哈希清单的 BaoStock 私有数据快照")
    symbol_source = snapshot.add_mutually_exclusive_group(required=True)
    symbol_source.add_argument("--symbols", help="逗号分隔的沪深代码，例如 SH600519,SZ000001")
    symbol_source.add_argument("--symbols-file", help="含 symbol 列的 CSV；适用于从历史股票池生成的大任务")
    snapshot.add_argument("--start", required=True, help="YYYYMMDD 或 YYYY-MM-DD")
    snapshot.add_argument("--end", required=True, help="YYYYMMDD 或 YYYY-MM-DD")
    snapshot.add_argument("--snapshot-id", help="可选的快照版本名；已存在时拒绝覆盖")
    snapshot.add_argument("--benchmark-symbol", default="SH000300", help="指数基准代码；独立保存，不进入股票池")
    snapshot.add_argument("--batch-size", type=int, default=30, help="每批证券数，1–30；大任务可续跑")
    snapshot.add_argument("--max-batches", type=int, help="本次最多执行的批次数，便于分段下载")
    snapshot.add_argument("--resume", action="store_true", help="续跑同一 snapshot-id 的未完成批次")
    snapshot.add_argument("--output", default="data/private/snapshots", help="私有快照根目录")
    snapshot.add_argument("--socket-timeout-seconds", type=float, default=20.0)
    snapshot.add_argument("--request-interval-seconds", type=float, default=1.0, help="BaoStock 单连接最小请求间隔")
    snapshot.add_argument("--max-retries", type=int, default=1, help="仅对连接错误执行的有限重试次数")
    snapshot.add_argument("--retry-base-seconds", type=float, default=2.0, help="指数退避初始等待秒数")
    snapshot.add_argument("--daily-request-budget", type=int, default=49000, help="低于 BaoStock 官方 50,000 次日限额的本地停止阈值")

    universe_snapshot = subs.add_parser(
        "universe-snapshot", help="按历史交易日抓取 BaoStock 证券列表，保存股票池、排除项和差异；可分批续跑",
    )
    universe_snapshot.add_argument("--start", required=True, help="YYYYMMDD 或 YYYY-MM-DD")
    universe_snapshot.add_argument("--end", required=True, help="YYYYMMDD 或 YYYY-MM-DD")
    universe_snapshot.add_argument("--snapshot-id", required=True, help="用于续跑的固定任务名")
    universe_snapshot.add_argument("--batch-size", type=int, help="本次最多抓取的交易日数量；省略时完成全部剩余日期")
    universe_snapshot.add_argument("--resume", action="store_true", help="从 data/private 中的 partial 任务续跑")
    universe_snapshot.add_argument("--defer-finalize", action="store_true", help="完成逐日列表后仍保留 partial，等待附加行情进行 ST/覆盖核对")
    universe_snapshot.add_argument("--bars", help="可选的规范 bars.csv，用于核对行情覆盖与退市样本覆盖")
    universe_snapshot.add_argument("--output", default="data/private/universes", help="私有股票池快照根目录")
    universe_snapshot.add_argument("--socket-timeout-seconds", type=float, default=20.0)
    universe_snapshot.add_argument("--request-interval-seconds", type=float, default=1.0, help="BaoStock 单连接最小请求间隔")
    universe_snapshot.add_argument("--max-retries", type=int, default=1, help="仅对连接错误执行的有限重试次数")
    universe_snapshot.add_argument("--retry-base-seconds", type=float, default=2.0, help="指数退避初始等待秒数")
    universe_snapshot.add_argument("--daily-request-budget", type=int, default=49000, help="低于 BaoStock 官方 50,000 次日限额的本地停止阈值")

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

    quality = subs.add_parser("quality", help="检查规范化日线 CSV")
    quality.add_argument("--data", required=True)
    quality.add_argument("--max-age-days", type=int, help="可选的最大日历日滞后；未提供交易日历时仅作粗略检查")
    quality.add_argument("--calendar", help="交易日历 CSV，用于检查行情日期覆盖")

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

        if args.command == "fetch":
            config = load_config()
            bars = _provider_for(config, args.source).fetch_daily(args.symbol, args.start, args.end, name=args.name)
            if args.security_master:
                bars = apply_security_master(bars, pd.read_csv(args.security_master))
            quality = check_data_quality(
                bars,
                max_age_days=args.max_age_days,
                large_change_warning=float(config["data"]["large_daily_price_change_warning"]),
                calendar=pd.read_csv(args.calendar, dtype=str) if args.calendar else None,
            )
            output = Path(args.output) if args.output else REPO_ROOT / "data" / "private" / "raw" / f"{args.symbol}_daily.csv"
            write_bars(bars, output)
            print(json.dumps({"saved_to": str(output), "quality": quality}, ensure_ascii=False, indent=2))
            return 0 if quality["healthy"] else 2

        if args.command == "fetch-pool":
            config = load_config()
            universe = pd.read_csv(args.universe, dtype={"symbol": str})
            bars = fetch_pool_daily(
                _provider_for(config, args.source), universe, args.start, args.end,
                max_symbols=int(config["data"].get("max_symbols_per_fetch", 50)),
                delay_seconds=float(config["data"].get("request_delay_seconds", 0.25)),
            )
            if args.security_master:
                bars = apply_security_master(bars, pd.read_csv(args.security_master))
            quality = check_data_quality(
                bars,
                max_age_days=args.max_age_days,
                large_change_warning=float(config["data"]["large_daily_price_change_warning"]),
                calendar=pd.read_csv(args.calendar, dtype=str) if args.calendar else None,
            )
            if not quality["healthy"]:
                raise ValueError("股票池数据质量检查未通过：" + "；".join(quality["errors"]))
            output = Path(args.output)
            if not output.is_absolute():
                output = REPO_ROOT / output
            write_bars(bars, output)
            print(json.dumps({"saved_to": str(output), "quality": quality}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "snapshot":
            if args.symbols:
                symbols = [symbol.strip() for symbol in args.symbols.split(",") if symbol.strip()]
            else:
                symbol_file = Path(args.symbols_file)
                if not symbol_file.is_absolute():
                    symbol_file = REPO_ROOT / symbol_file
                frame = pd.read_csv(symbol_file, dtype=str)
                if "symbol" not in frame.columns:
                    raise ValueError("--symbols-file CSV 必须包含 symbol 列")
                symbols = frame["symbol"].dropna().astype(str).tolist()
            output = Path(args.output)
            if not output.is_absolute():
                output = REPO_ROOT / output
            with BaoStockSession(
                socket_timeout_seconds=args.socket_timeout_seconds,
                minimum_interval_seconds=args.request_interval_seconds,
                max_retries=args.max_retries,
                retry_base_seconds=args.retry_base_seconds,
                daily_request_budget=args.daily_request_budget,
                lock_path=REPO_ROOT / "data" / "private" / ".baostock-session.lock",
            ) as session:
                result = create_baostock_snapshot(
                    session,
                    symbols=symbols,
                    start_date=args.start,
                    end_date=args.end,
                    root=output,
                    snapshot_id=args.snapshot_id,
                    benchmark_symbol=args.benchmark_symbol,
                    batch_size=args.batch_size,
                    max_batches=args.max_batches,
                    resume=args.resume,
                )
            if result.get("state") == "partial":
                if args.symbols_file:
                    source_args = f"--symbols-file {shlex.quote(args.symbols_file)}"
                else:
                    source_args = f"--symbols {shlex.quote(args.symbols)}"
                result["resume_command"] = (
                    "uv run --extra baostock cehuan snapshot "
                    f"{source_args} --start {shlex.quote(args.start)} --end {shlex.quote(args.end)} "
                    f"--snapshot-id {shlex.quote(result['snapshot_id'])} --batch-size {args.batch_size} "
                    f"--benchmark-symbol {shlex.quote(args.benchmark_symbol)} --resume "
                    f"--output {shlex.quote(args.output)}"
                )
                summary = result
            else:
                summary = {
                    "snapshot_path": result["snapshot_path"],
                    "snapshot_id": result["snapshot_id"],
                    "date_range": result["date_range"],
                    "universe": result["universe"],
                    "benchmark": result["benchmark"],
                    "coverage": result["coverage"],
                    "normalized_bars_sha256": result["normalized_bars_sha256"],
                    "manifest": str(Path(result["snapshot_path"]) / "manifest.json"),
                }
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0

        if args.command == "universe-snapshot":
            output = Path(args.output)
            if not output.is_absolute():
                output = REPO_ROOT / output
            bars = Path(args.bars) if args.bars else None
            if bars is not None and not bars.is_absolute():
                bars = REPO_ROOT / bars
            session = BaoStockSession(
                socket_timeout_seconds=args.socket_timeout_seconds,
                minimum_interval_seconds=args.request_interval_seconds,
                max_retries=args.max_retries,
                retry_base_seconds=args.retry_base_seconds,
                daily_request_budget=args.daily_request_budget,
                lock_path=REPO_ROOT / "data" / "private" / ".baostock-session.lock",
            )

            def report_universe_progress(item: dict[str, object]) -> None:
                """输出节流后的股票池快照进度事件。参数：item 为已处理日期、总日期数等程序状态。返回：None；首日、每 25 日及末日向 stdout 写 JSON，不改变采集状态。"""
                completed_dates = int(item["completed_dates"])
                total_dates = int(item["total_dates"])
                if completed_dates == 1 or completed_dates % 25 == 0 or completed_dates == total_dates:
                    print(json.dumps({"event": "universe_checkpoint", **item}, ensure_ascii=False), flush=True)

            try:
                with session:
                    result = create_baostock_universe_snapshot(
                        session,
                        start_date=args.start,
                        end_date=args.end,
                        root=output,
                        snapshot_id=args.snapshot_id,
                        batch_size=args.batch_size,
                        resume=args.resume,
                        bars_path=bars,
                        defer_finalize=args.defer_finalize,
                        progress_callback=report_universe_progress,
                    )
            except KeyboardInterrupt:
                interrupted = RuntimeError("BaoStock 采集被操作员中断；最近已验证日期和请求日志已保留")
                interrupted.category = "operator_interrupted"
                record_baostock_universe_failure(
                    output, args.snapshot_id, args.start, args.end, session, interrupted,
                )
                print(str(interrupted), file=sys.stderr)
                return 130
            except Exception as exc:
                if getattr(exc, "category", None) != "local_concurrency_stop":
                    record_baostock_universe_failure(
                        output, args.snapshot_id, args.start, args.end, session, exc,
                    )
                raise
            if result.get("state") == "partial":
                resume_command = (
                    "uv run --extra baostock cehuan universe-snapshot "
                    f"--start {shlex.quote(args.start)} --end {shlex.quote(args.end)} "
                    f"--snapshot-id {shlex.quote(args.snapshot_id)} --resume --output {shlex.quote(args.output)} "
                    f"--socket-timeout-seconds {args.socket_timeout_seconds} "
                    f"--request-interval-seconds {args.request_interval_seconds} "
                    f"--max-retries {args.max_retries} --retry-base-seconds {args.retry_base_seconds} "
                    f"--daily-request-budget {args.daily_request_budget}"
                )
                if args.bars:
                    resume_command += f" --bars {shlex.quote(args.bars)}"
                result["resume_command"] = resume_command
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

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

        if args.command == "quality":
            config = load_config()
            quality = check_data_quality(
                read_bars(args.data),
                max_age_days=args.max_age_days,
                large_change_warning=float(config["data"]["large_daily_price_change_warning"]),
                calendar=pd.read_csv(args.calendar, dtype=str) if args.calendar else None,
            )
            print(json.dumps(quality, ensure_ascii=False, indent=2))
            return 0 if quality["healthy"] else 2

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
