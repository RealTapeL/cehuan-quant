"""Qlib 数据桥接命令的 CLI 层。

命令复用规范行情读取器与研究桥接函数；这里仅确定输入、输出和默认回看窗口，
不训练模型，也不执行策略交易。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from cehuan.config import load_config
from cehuan.data.canonical import read_bars
from cehuan.research.qlib_bridge import qlib_momentum_signals, qlib_static_loader_check


def register_qlib_commands(add_parser) -> None:
    """注册静态数据读取检查和动量研究信号命令。"""
    check = add_parser("qlib-check", help="将规范数据交给 Qlib StaticDataLoader 读取")
    check.add_argument("--data", required=True)
    check.add_argument("--output", default="data/processed/qlib_snapshot.parquet")
    check.set_defaults(command_handler=handle_qlib_check)

    signals = add_parser("qlib-signals", help="从 Qlib 静态数据计算动量研究特征")
    signals.add_argument("--data", required=True)
    signals.add_argument("--lookback", type=int)
    signals.add_argument("--data-output", default="data/processed/qlib_snapshot.parquet")
    signals.add_argument("--output", default="outputs/qlib_signals.csv")
    signals.set_defaults(command_handler=handle_qlib_signals)


def handle_qlib_check(args: argparse.Namespace, repo_root: Path) -> int:
    """读取规范行情并运行 Qlib 静态加载检查。"""
    result = qlib_static_loader_check(read_bars(args.data), repo_root / args.output)
    _print_json(result)
    return 0


def handle_qlib_signals(args: argparse.Namespace, repo_root: Path) -> int:
    """按显式或冻结配置中的回看期生成 Qlib 动量研究信号。"""
    config = load_config()
    lookback = int(args.lookback or config["strategy"]["lookback_sessions"])
    result = qlib_momentum_signals(
        read_bars(args.data),
        repo_root / args.data_output,
        repo_root / args.output,
        lookback,
    )
    _print_json(result)
    return 0


def _print_json(result: dict[str, object]) -> None:
    """以 CLI 既有的 UTF-8 中文缩进格式输出结果对象。"""
    print(json.dumps(result, ensure_ascii=False, indent=2))
