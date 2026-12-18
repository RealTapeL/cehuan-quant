"""历史股票池的导入、导出与质量审计命令。

本模块只编排命令行参数、路径解析和结果输出；成员规范、覆盖审计及未知类型
分类由对应的数据层模块负责。审计失败保留原有非零退出码，不将未知成员推断为股票。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from cehuan.config import load_config
from cehuan.data.security_identity import read_security_identity_events, sha256_file
from cehuan.data.universe_import import import_historical_universe_csv
from cehuan.data.universe_snapshot import (
    audit_baostock_universe_prices,
    export_baostock_universe_symbol_union,
)
from cehuan.data.unknown_types import audit_unknown_security_types


def register_universe_commands(add_parser) -> None:
    """注册股票池文件导入、证券并集导出和质量审计命令。"""
    universe_import = add_parser(
        "universe-import", help="导入带逐日来源日期的外部历史股票池 CSV，不使用当前名单回填历史",
    )
    universe_import.add_argument("--input", required=True, help="历史成员 CSV；字段见 docs/data-contract.md")
    universe_import.add_argument("--snapshot-id", required=True)
    universe_import.add_argument("--output", default="data/private/universes")
    universe_import.set_defaults(command_handler=handle_universe_import)

    universe_symbols = add_parser(
        "universe-symbols", help="从完成验证的历史股票池导出实际出现过的 type=1 证券并集",
    )
    universe_symbols.add_argument("--universe", required=True, help="已封存快照或全部日期均已验证的 partial 路径")
    universe_symbols.add_argument("--output", required=True, help="输出包含 symbol 列的私有 CSV")
    universe_symbols.set_defaults(command_handler=handle_universe_symbols)

    universe_audit = add_parser(
        "universe-audit", help="核对每日股票池、行情覆盖、停牌状态差异和退市样本覆盖",
    )
    universe_audit.add_argument("--universe", required=True, help="包含 manifest.json 与 securities_by_date.csv 的股票池快照目录")
    universe_audit.add_argument("--bars", required=True, help="规范 bars.csv")
    universe_audit.add_argument("--identity-events", help="证券身份变更事件 CSV；默认读取配置")
    universe_audit.add_argument("--out-date-evidence", help="逐条退市边界独立证据 CSV；默认读取配置")
    universe_audit.add_argument("--output", default="outputs/universe-audit", help="私有审计结果目录")
    universe_audit.set_defaults(command_handler=handle_universe_audit)

    unknown_types = add_parser(
        "universe-unknown-types", help="按证券代码汇总 UNKNOWN_TYPE 成员与行情窗口；不自动推断证券类型",
    )
    unknown_types.add_argument("--universe", required=True, help="股票池快照目录或 securities_by_date.csv")
    unknown_types.add_argument("--bars", required=True, help="规范日线 CSV，仅用于报告行情行覆盖观察")
    unknown_types.add_argument("--output", required=True, help="CSV 复核登记表；复跑会保留已有人工分类")
    unknown_types.set_defaults(command_handler=handle_unknown_types)


def handle_universe_import(args: argparse.Namespace, repo_root: Path) -> int:
    """导入有逐日来源日期的历史成员文件并输出导入清单。"""
    source = _repo_path(args.input, repo_root)
    output = _repo_path(args.output, repo_root)
    result = import_historical_universe_csv(source, output, args.snapshot_id)
    _print_json(result)
    return 0


def handle_universe_symbols(args: argparse.Namespace, repo_root: Path) -> int:
    """从通过验证的快照导出实际出现过的股票证券并集。"""
    universe = _repo_path(args.universe, repo_root)
    output = _repo_path(args.output, repo_root)
    result = export_baostock_universe_symbol_union(universe, output)
    _print_json(result)
    return 0


def handle_universe_audit(args: argparse.Namespace, repo_root: Path) -> int:
    """核对股票池与行情覆盖，并保留身份及退市边界证据绑定。"""
    config = load_config()
    universe = _repo_path(args.universe, repo_root)
    bars = _repo_path(args.bars, repo_root)
    output = _repo_path(args.output, repo_root)
    identity_path = _configured_path(config, "security_identity_events_file", args.identity_events, repo_root)
    out_date_path = _configured_path(config, "out_date_evidence_file", args.out_date_evidence, repo_root)
    identity_events = read_security_identity_events(identity_path) if identity_path else None
    result = audit_baostock_universe_prices(
        universe,
        bars,
        output,
        security_identity_events=identity_events,
        security_identity_events_sha256=sha256_file(identity_path) if identity_path else None,
        out_date_evidence_path=out_date_path,
    )
    _print_json(result)
    return 0 if result["healthy"] else 2


def handle_unknown_types(args: argparse.Namespace, repo_root: Path) -> int:
    """生成未知证券类型复核表，并按分类分区是否平衡返回状态码。"""
    universe = _repo_path(args.universe, repo_root)
    bars = _repo_path(args.bars, repo_root)
    output = _repo_path(args.output, repo_root)
    result = audit_unknown_security_types(universe, bars, output)
    _print_json(result)
    return 0 if result["classification_partition_balances"] else 2


def _configured_path(
    config: dict[str, object], key: str, argument: str | None, repo_root: Path,
) -> Path | None:
    """优先解析显式路径，否则从 data 配置读取；未配置时返回 None。"""
    value = argument or config.get("data", {}).get(key)
    if not value:
        return None
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else repo_root / path


def _repo_path(value: str | Path, repo_root: Path) -> Path:
    """将用户路径展开为绝对路径；相对路径仍相对于仓库根目录。"""
    path = Path(value)
    return path if path.is_absolute() else repo_root / path


def _print_json(result: dict[str, object]) -> None:
    """以 CLI 既有的 UTF-8 中文缩进格式输出结果对象。"""
    print(json.dumps(result, ensure_ascii=False, indent=2))
