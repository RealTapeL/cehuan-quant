"""BaoStock 行情与点时股票池快照命令。

本模块提供两类快照的 CLI 编排：股票行情批次快照和逐日证券名单快照。
会话限速、原始响应保存、checkpoint 与审计封存由 `baostock_adapter`、
`universe_snapshot` 等数据层服务负责；这里处理命令参数、进度和续跑指令。
"""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

import pandas as pd

from cehuan.data.baostock_adapter import BaoStockSession, create_baostock_snapshot
from cehuan.data.universe_snapshot import (
    create_baostock_universe_snapshot,
    record_baostock_universe_failure,
)


def register_baostock_capture_commands(add_parser) -> None:
    """注册 BaoStock 行情和点时名单快照命令。"""
    snapshot = add_parser("snapshot", help="获取带原始响应和哈希清单的 BaoStock 私有数据快照")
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
    snapshot.set_defaults(command_handler=handle_snapshot)

    universe = add_parser(
        "universe-snapshot", help="按历史交易日抓取 BaoStock 证券列表，保存股票池、排除项和差异；可分批续跑",
    )
    universe.add_argument("--start", required=True, help="YYYYMMDD 或 YYYY-MM-DD")
    universe.add_argument("--end", required=True, help="YYYYMMDD 或 YYYY-MM-DD")
    universe.add_argument("--snapshot-id", required=True, help="用于续跑的固定任务名")
    universe.add_argument("--batch-size", type=int, help="本次最多抓取的交易日数量；省略时完成全部剩余日期")
    universe.add_argument("--resume", action="store_true", help="从 data/private 中的 partial 任务续跑")
    universe.add_argument("--defer-finalize", action="store_true", help="完成逐日列表后仍保留 partial，等待附加行情进行 ST/覆盖核对")
    universe.add_argument("--bars", help="可选的规范 bars.csv，用于核对行情覆盖与退市样本覆盖")
    universe.add_argument("--output", default="data/private/universes", help="私有股票池快照根目录")
    universe.add_argument("--socket-timeout-seconds", type=float, default=20.0)
    universe.add_argument("--request-interval-seconds", type=float, default=1.0, help="BaoStock 单连接最小请求间隔")
    universe.add_argument("--max-retries", type=int, default=1, help="仅对连接错误执行的有限重试次数")
    universe.add_argument("--retry-base-seconds", type=float, default=2.0, help="指数退避初始等待秒数")
    universe.add_argument("--daily-request-budget", type=int, default=49000, help="低于 BaoStock 官方 50,000 次日限额的本地停止阈值")
    universe.set_defaults(command_handler=handle_universe_snapshot)


def handle_snapshot(args: argparse.Namespace, repo_root: Path) -> int:
    """运行带原始响应和哈希清单的行情快照，并输出部分任务的续跑命令。"""
    if args.symbols:
        symbols = [symbol.strip() for symbol in args.symbols.split(",") if symbol.strip()]
    else:
        symbol_file = Path(args.symbols_file)
        if not symbol_file.is_absolute():
            symbol_file = repo_root / symbol_file
        frame = pd.read_csv(symbol_file, dtype=str)
        if "symbol" not in frame.columns:
            raise ValueError("--symbols-file CSV 必须包含 symbol 列")
        symbols = frame["symbol"].dropna().astype(str).tolist()
    output = Path(args.output)
    if not output.is_absolute():
        output = repo_root / output
    with BaoStockSession(
        socket_timeout_seconds=args.socket_timeout_seconds,
        minimum_interval_seconds=args.request_interval_seconds,
        max_retries=args.max_retries,
        retry_base_seconds=args.retry_base_seconds,
        daily_request_budget=args.daily_request_budget,
        lock_path=repo_root / "data" / "private" / ".baostock-session.lock",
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



def handle_universe_snapshot(args: argparse.Namespace, repo_root: Path) -> int:
    """顺序抓取每日股票池，保留进度、异常原因和可复用续跑参数。"""
    output = Path(args.output)
    if not output.is_absolute():
        output = repo_root / output
    bars = Path(args.bars) if args.bars else None
    if bars is not None and not bars.is_absolute():
        bars = repo_root / bars
    session = BaoStockSession(
        socket_timeout_seconds=args.socket_timeout_seconds,
        minimum_interval_seconds=args.request_interval_seconds,
        max_retries=args.max_retries,
        retry_base_seconds=args.retry_base_seconds,
        daily_request_budget=args.daily_request_budget,
        lock_path=repo_root / "data" / "private" / ".baostock-session.lock",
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
