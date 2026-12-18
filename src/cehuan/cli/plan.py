"""人工审核研究计划的命令行适配层。

本模块把 CLI 参数和本地输入绑定交给 ``signals.plan`` 的业务接口；负责在
生成前后校验输入哈希，并将计划、准入报告及清单写到独立 ``outputs/plans``
目录。计划只是研究/人工审核材料，不会连接券商或发送委托。
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

import pandas as pd

from cehuan.config import load_config
from cehuan.data.canonical import read_bars
from cehuan.data.security_identity import sha256_file
from cehuan.data.security_master import apply_security_master
from cehuan.research.baseline_readiness import READINESS_CONTEXT_KEYS, readiness_input_hashes
from cehuan.review.reconcile import read_positions
from cehuan.signals.plan import PlanReadinessError, generate_plan, plan_markdown


def register_plan_command(add_parser) -> None:
    """注册计划命令参数，保持现有名称与默认值。"""
    plan = add_parser("plan", help="生成独立的人工审核交易计划")
    plan.add_argument("--data", required=True)
    plan.add_argument("--cash", type=float, required=True)
    plan.add_argument("--positions")
    plan.add_argument("--config")
    plan.add_argument("--security-master")
    plan.add_argument("--calendar", help="交易日历 CSV；人工审核模式必需")
    plan.add_argument("--universe", help="逐日 STOCK_MEMBER 股票池 CSV；人工审核模式必需")
    plan.add_argument("--mapping")
    plan.add_argument("--purpose", choices=["RESEARCH_ONLY", "MANUAL_REVIEW"], default="RESEARCH_ONLY")
    plan.add_argument("--positions-as-of", help="持仓快照时点，ISO-8601 且必须含时区")
    plan.add_argument("--formal-readiness", help="正式基线 readiness JSON；人工审核模式必需")
    plan.add_argument("--readiness-inputs", help="历史 readiness 实际输入清单 JSON；人工审核模式必需，与报告分开提供")
    plan.set_defaults(command_handler=run_plan_command)


def run_plan_command(args: argparse.Namespace, repo_root: Path) -> int:
    """读取计划输入、调用领域接口并发布有哈希绑定的研究产物。"""
    readiness_context = None
    readiness_evaluation_window = None
    readiness_manifest_path = Path(args.readiness_inputs).expanduser().resolve() if args.readiness_inputs else None
    if readiness_manifest_path is not None:
        readiness_manifest = json.loads(readiness_manifest_path.read_text(encoding="utf-8"))
        if readiness_manifest.get("schema") != "cehuan.plan_readiness_inputs.v1":
            raise ValueError("readiness 输入清单 schema 必须是 cehuan.plan_readiness_inputs.v1")
        raw_paths = readiness_manifest.get("paths")
        if not isinstance(raw_paths, dict) or set(raw_paths) != set(READINESS_CONTEXT_KEYS):
            raise ValueError("readiness 输入清单 paths 必须逐项提供完整历史审计输入")
        readiness_context = {
            key: (
                Path(value).expanduser()
                if Path(value).expanduser().is_absolute()
                else readiness_manifest_path.parent / Path(value).expanduser()
            )
            for key, value in raw_paths.items()
        }
        window = readiness_manifest.get("evaluation_window")
        if not isinstance(window, dict) or not {"start", "end"}.issubset(window):
            raise ValueError("readiness 输入清单必须包含 evaluation_window.start/end")
        readiness_evaluation_window = {"start": str(window["start"]), "end": str(window["end"])}

    input_paths = {
        "bars": Path(args.data).expanduser().resolve(),
        "config": Path(args.config).expanduser().resolve() if args.config else repo_root / "configs" / "default.toml",
        "positions": Path(args.positions).expanduser().resolve() if args.positions else None,
        "position_mapping": (
            Path(args.mapping).expanduser().resolve()
            if args.mapping else (repo_root / "configs" / "huatai_columns.toml" if args.positions else None)
        ),
        "security_master": Path(args.security_master).expanduser().resolve() if args.security_master else None,
        "calendar": Path(args.calendar).expanduser().resolve() if args.calendar else None,
        "universe": Path(args.universe).expanduser().resolve() if args.universe else None,
        "formal_readiness": Path(args.formal_readiness).expanduser().resolve() if args.formal_readiness else None,
        "readiness_inputs": readiness_manifest_path,
    }
    hashes_before = {
        name: sha256_file(path)
        for name, path in input_paths.items()
        if path is not None and path.is_file()
    }
    readiness_hashes_before = readiness_input_hashes(**readiness_context) if readiness_context else None

    config = load_config(args.config)
    bars = read_bars(args.data)
    if args.security_master:
        bars = apply_security_master(bars, pd.read_csv(args.security_master))
    positions = read_positions(args.positions, args.mapping) if args.positions else None
    calendar = pd.read_csv(args.calendar, dtype=str) if args.calendar else None
    universe = pd.read_csv(args.universe, dtype=str, keep_default_na=False) if args.universe else None
    positions_as_of = datetime.fromisoformat(args.positions_as_of.replace("Z", "+00:00")) if args.positions_as_of else None
    formal_readiness = (
        json.loads(Path(args.formal_readiness).expanduser().read_text(encoding="utf-8"))
        if args.formal_readiness else None
    )
    try:
        plan_frame = generate_plan(
            bars, args.cash, config, positions, calendar=calendar, universe=universe,
            purpose=args.purpose, positions_as_of=positions_as_of,
            formal_readiness=formal_readiness, readiness_context=readiness_context,
            readiness_evaluation_window=readiness_evaluation_window,
        )
    except PlanReadinessError as exc:
        folder = repo_root / "outputs" / "plans" / f"readiness-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
        folder.mkdir(parents=True, exist_ok=False)
        exc.report["input_bindings"] = {
            label: {"path": str(input_paths[label]), "sha256": digest}
            for label, digest in hashes_before.items()
        }
        exc.report["historical_baseline_input_hashes"] = readiness_hashes_before
        _write_json(exc.report, folder / "plan-readiness.json")
        print(f"未生成计划：准入检查未通过，报告已保存到 {folder / 'plan-readiness.json'}", file=sys.stderr)
        return 1

    hashes_after = {
        name: sha256_file(path)
        for name, path in input_paths.items()
        if path is not None and path.is_file()
    }
    if hashes_after != hashes_before:
        raise ValueError("交易计划输入文件在生成过程中发生变化；没有发布计划文件")
    if readiness_context is not None and readiness_input_hashes(**readiness_context) != readiness_hashes_before:
        raise ValueError("历史 readiness 输入在计划生成期间发生变化；没有发布计划文件")

    plan_id = str(plan_frame["plan_id"].iloc[0]) if not plan_frame.empty else "empty-plan"
    folder = repo_root / "outputs" / "plans" / plan_id
    folder.mkdir(parents=True, exist_ok=False)
    plan_path = folder / "plan.csv"
    plan_frame.to_csv(plan_path, index=False)
    (folder / "plan.md").write_text(plan_markdown(plan_frame), encoding="utf-8")
    readiness_report = plan_frame.attrs.get("readiness_report", {
        "schema": "cehuan.plan_readiness.v1", "status": "RESEARCH_ONLY",
        "checks": {}, "blocking_reasons": [], "plan_is_order": False, "orders_generated": False,
    })
    readiness_report["plan_purpose"] = args.purpose
    readiness_report["input_bindings"] = {
        label: {"path": str(input_paths[label]), "sha256": digest}
        for label, digest in hashes_before.items()
    }
    readiness_report["historical_baseline_input_hashes"] = readiness_hashes_before
    _write_json(readiness_report, folder / "plan-readiness.json")
    _write_json({
        "schema": "cehuan.plan_input_manifest.v1",
        "plan_id": plan_id,
        "classification": args.purpose,
        "inputs": readiness_report["input_bindings"],
        "plan_sha256": sha256_file(plan_path),
        "orders_generated": False,
        "broker_connected": False,
    }, folder / "plan-manifest.json")
    print(f"计划已保存：{plan_path}\n性质：{args.purpose}；本命令不会连接券商或下单。")
    if not plan_frame.empty:
        print(plan_frame[["symbol", "action", "planned_shares", "reference_price", "major_risks"]].to_string(index=False))
    return 0


def _write_json(value: object, path: Path) -> None:
    """将计划准入或来源 manifest 写为 UTF-8 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
