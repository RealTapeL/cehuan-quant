"""AKShare 行情抓取与质量检查 CLI。

本模块负责参数、provider 选择、行情请求、证券主数据连接、质量门控和规范行情落盘；
供应商字段转换由 adapter 与 canonical 模块负责。质量报告中的通过状态只表示本地检查，
不证明供应商历史覆盖完整或当时可得。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

from cehuan.config import load_config
from cehuan.data.akshare_adapter import make_akshare_provider
from cehuan.data.canonical import read_bars, write_bars
from cehuan.data.pool import fetch_pool_daily
from cehuan.data.quality import check_data_quality
from cehuan.data.security_master import apply_security_master


def register_market_data_commands(add_parser) -> None:
    """注册单股、有限股票池抓取与规范行情质量检查命令。"""
    fetch = add_parser("fetch", help="通过 AKShare 获取单只 A 股日线并检查质量")
    fetch.add_argument("--symbol", required=True)
    fetch.add_argument("--start", required=True, help="YYYYMMDD")
    fetch.add_argument("--end", required=True, help="YYYYMMDD")
    fetch.add_argument("--name")
    fetch.add_argument("--source", choices=("eastmoney", "tencent"), help="行情来源；默认读取配置")
    fetch.add_argument("--max-age-days", type=int, help="可选的最大日历日滞后；未提供交易日历时仅作粗略检查")
    fetch.add_argument("--calendar", help="可选交易日历 CSV，用于检查行情日期覆盖")
    fetch.add_argument("--output")
    fetch.add_argument("--security-master", help="带有效日期的证券状态 CSV")
    fetch.set_defaults(command_handler=handle_fetch)

    fetch_pool = add_parser("fetch-pool", help="按有限股票池 CSV 顺序获取完整日线；失败时不保存部分结果")
    fetch_pool.add_argument("--universe", required=True, help="包含 symbol/name 列的 CSV")
    fetch_pool.add_argument("--start", required=True, help="YYYYMMDD")
    fetch_pool.add_argument("--end", required=True, help="YYYYMMDD")
    fetch_pool.add_argument("--security-master")
    fetch_pool.add_argument("--source", choices=("eastmoney", "tencent"), help="行情来源；默认读取配置")
    fetch_pool.add_argument("--max-age-days", type=int, help="可选的最大日历日滞后；未提供交易日历时仅作粗略检查")
    fetch_pool.add_argument("--calendar", help="可选交易日历 CSV，用于检查行情日期覆盖")
    fetch_pool.add_argument("--output", default="data/private/raw/pool_daily.csv")
    fetch_pool.set_defaults(command_handler=handle_fetch_pool)

    quality = add_parser("quality", help="检查规范化日线 CSV")
    quality.add_argument("--data", required=True)
    quality.add_argument("--max-age-days", type=int, help="可选的最大日历日滞后；未提供交易日历时仅作粗略检查")
    quality.add_argument("--calendar", help="交易日历 CSV，用于检查行情日期覆盖")
    quality.set_defaults(command_handler=handle_quality)


def _provider_for(config: dict[str, object], source: str | None):
    """优先采用显式来源，否则读取配置中的 AKShare 行情 provider。"""
    configured = str(config.get("data", {}).get("provider", "eastmoney"))
    return make_akshare_provider(source or configured)


def _print_quality_and_return(quality: dict[str, object]) -> int:
    """输出质量摘要并按健康状态返回原 CLI 退出码。"""
    print(json.dumps(quality, ensure_ascii=False, indent=2))
    return 0 if quality["healthy"] else 2


def handle_fetch(args: argparse.Namespace, repo_root: Path) -> int:
    """抓取单只证券日线，按现有质量规则检查后保存规范行情。"""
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
    # Keep the original fetch command path rule: an explicit relative output is cwd-relative.
    output = Path(args.output) if args.output else repo_root / "data" / "private" / "raw" / f"{args.symbol}_daily.csv"
    write_bars(bars, output)
    print(json.dumps({"saved_to": str(output), "quality": quality}, ensure_ascii=False, indent=2))
    return 0 if quality["healthy"] else 2


def handle_fetch_pool(args: argparse.Namespace, repo_root: Path) -> int:
    """按股票池顺序抓取完整行情；质量失败时不发布部分结果。"""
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
        output = repo_root / output
    write_bars(bars, output)
    print(json.dumps({"saved_to": str(output), "quality": quality}, ensure_ascii=False, indent=2))
    return 0


def handle_quality(args: argparse.Namespace, repo_root: Path) -> int:
    """读取已规范化行情并运行质量检查；不触发网络请求。"""
    config = load_config()
    quality = check_data_quality(
        read_bars(args.data),
        max_age_days=args.max_age_days,
        large_change_warning=float(config["data"]["large_daily_price_change_warning"]),
        calendar=pd.read_csv(args.calendar, dtype=str) if args.calendar else None,
    )
    return _print_quality_and_return(quality)
