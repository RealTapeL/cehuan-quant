"""本地成交复盘与跨文件重复审查的 CLI 工作流。

本模块负责读取计划、成交与可选状态证据，生成有哈希绑定的复盘产物，
并对成交导出重叠做保守分类。这里不连接券商、不推断无成交等于撤单，
也不会自动删除或合并成交记录。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from cehuan.data.security_identity import sha256_file
from cehuan.review.fill_dedup import audit_cross_file_fills
from cehuan.review.import_registry import find_fill_import_record, register_fill_import
from cehuan.review.reconcile import (
    compare_plan_revisions,
    compare_plan_and_fills,
    compare_positions_to_plan,
    read_fills,
    read_order_statuses,
    read_positions,
    review_markdown,
)


def _write_json(value: object, path: Path) -> None:
    """创建父目录并写 UTF-8 JSON；调用方负责输出目录事务与安全边界。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def register_review_commands(add_parser) -> None:
    """注册成交复盘和只读重复审查命令。"""
    review = add_parser("review", help="将成交 CSV 与计划对账")
    review.add_argument("--plan", required=True)
    review.add_argument("--original-plan", help="用户改动计划时，提供发出时原计划以生成逐字段修订差异")
    review.add_argument("--fills", required=True)
    review.add_argument("--positions", help="可选的成交后持仓快照 CSV")
    review.add_argument("--order-statuses", help="可选的带来源散列与时间戳的委托状态证据 CSV")
    review.add_argument("--import-registry", help="可选的本地成交导入登记簿；重复导入同一文件会拒绝")
    review.add_argument("--output-dir", help="复盘产物目录；必须不存在，默认创建唯一私有目录")
    review.add_argument("--mapping")
    review.set_defaults(command_handler=handle_review)

    fills_dedup = add_parser(
        "fills-dedup", help="对规范成交 CSV 做保守的跨文件重叠分类；不会合并或删除记录",
    )
    fills_dedup.add_argument("--prior", action="append", required=True, help="先前成交 CSV；可重复指定")
    fills_dedup.add_argument("--current", required=True, help="本次待检查 CSV")
    fills_dedup.add_argument("--output", required=True, help="分类结果 CSV")
    fills_dedup.add_argument("--execution-id-column", help="经核实后显式指定的稳定成交标识列；默认不假设有此字段")
    fills_dedup.add_argument("--correction-link-column", help="显式指向原成交标识的更正/冲正关联列")
    fills_dedup.add_argument("--status-column", help="可选记录状态列，仅作来源字段保留，不单独推断冲正")
    fills_dedup.set_defaults(command_handler=handle_fills_dedup)


def handle_review(args: argparse.Namespace, repo_root: Path) -> int:
    """校验本地复盘输入、原子发布报告并在成功后登记成交导入。"""
    def input_path(value: str) -> Path:
        """将复盘或成交去重输入路径解析到仓库根目录。参数：value 为 CLI 参数。返回：绝对 Path；不读取或改写文件。"""
        path = Path(value).expanduser()
        return (path if path.is_absolute() else repo_root / path).resolve()

    plan_path = input_path(args.plan)
    fills_path = input_path(args.fills)
    original_plan_path = input_path(args.original_plan) if args.original_plan else None
    positions_path = input_path(args.positions) if args.positions else None
    statuses_path = input_path(args.order_statuses) if args.order_statuses else None
    mapping_path = input_path(args.mapping) if args.mapping else repo_root / "configs" / "huatai_columns.toml"
    tracked_inputs = {
        "plan": plan_path,
        "fills": fills_path,
        "mapping": mapping_path,
    }
    if original_plan_path:
        tracked_inputs["original_plan"] = original_plan_path
    if positions_path:
        tracked_inputs["positions"] = positions_path
    if statuses_path:
        tracked_inputs["order_statuses"] = statuses_path
    input_hashes_before = {name: sha256_file(path) for name, path in tracked_inputs.items()}

    plan_frame = pd.read_csv(plan_path)
    if "plan_purpose" in plan_frame.columns and plan_frame["plan_purpose"].astype(str).eq("RESEARCH_ONLY").any():
        raise ValueError("RESEARCH_ONLY 候选不能作为实际交易计划复盘；请使用通过准入的 MANUAL_REVIEW 计划")
    fills = read_fills(fills_path, mapping_path)
    order_statuses = read_order_statuses(statuses_path) if statuses_path else None
    if order_statuses is not None:
        for _, status_row in order_statuses.iterrows():
            evidence_key = f"order_status_evidence:{status_row['order_id']}"
            evidence_path = Path(status_row["evidence_file"]).resolve()
            evidence_hash = sha256_file(evidence_path)
            if evidence_hash != status_row["evidence_sha256"]:
                raise ValueError(f"委托状态来源原件在解析后发生变化：{status_row['order_id']}")
            tracked_inputs[evidence_key] = evidence_path
            input_hashes_before[evidence_key] = evidence_hash
    report = compare_plan_and_fills(plan_frame, fills, order_statuses=order_statuses)
    position_report = None
    if positions_path:
        positions = read_positions(positions_path, mapping_path)
        position_report = compare_positions_to_plan(plan_frame, positions)
    plan_revision_report = None
    if original_plan_path:
        original_plan_frame = pd.read_csv(original_plan_path)
        plan_revision_report = compare_plan_revisions(original_plan_frame, plan_frame)
        if not plan_revision_report.empty:
            plan_revision_report.insert(0, "change_source", "reviewer_supplied_revision_file")
            plan_revision_report.insert(0, "evidence", "field-level diff; user identity is not independently verified")
    input_hashes_after = {name: sha256_file(path) for name, path in tracked_inputs.items()}
    if input_hashes_before != input_hashes_after:
        raise ValueError("复盘期间输入文件发生变化；拒绝保存不一致结果")

    run_id = f"review-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
    root = Path(args.output_dir).expanduser() if args.output_dir else repo_root / "outputs" / "reviews" / run_id
    if not root.is_absolute():
        root = repo_root / root
    root = root.resolve()
    registry_path = input_path(args.import_registry) if args.import_registry else None
    fills_sha256 = input_hashes_before["fills"]
    plan_ids = plan_frame["plan_id"].dropna().astype(str).unique().tolist() if "plan_id" in plan_frame else []
    cycle_run_id = plan_ids[0] if len(plan_ids) == 1 else None
    if root.exists():
        manifest_path = root / "manifest.json"
        if registry_path is not None and manifest_path.is_file():
            existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            existing_import_reference = existing_manifest.get("fill_import_reference") or {}
            if (
                existing_manifest.get("result_type") == "manual_account_reconciliation_csv_not_broker_connected"
                and existing_manifest.get("input_sha256") == input_hashes_before
                and existing_manifest.get("cycle_run_id") == cycle_run_id
                and existing_import_reference.get("source_sha256") == fills_sha256
            ):
                existing_record = find_fill_import_record(fills_path, registry_path)
                existing_manifest_hash = sha256_file(manifest_path)
                if existing_record is not None:
                    same_run = (
                        existing_record.get("output_manifest_path") == str(manifest_path)
                        and existing_record.get("output_manifest_sha256") == existing_manifest_hash
                    )
                    if same_run:
                        print(f"复盘和成交导入已完成；按原运行恢复成功：{manifest_path}")
                        return 0
                    raise ValueError("该成交文件已登记到另一份复盘产物；本次不会重复计入")
                receipt = register_fill_import(
                    fills_path,
                    registry_path,
                    row_count=len(fills),
                    cycle_run_id=cycle_run_id,
                    output_manifest_path=manifest_path,
                )
                print(f"恢复已发布的复盘并完成成交登记：{manifest_path} ({receipt['import_id']})")
                return 0
        raise FileExistsError(f"复盘输出目录已经存在，拒绝覆盖：{root}")
    fill_import_reference = None
    if registry_path is not None:
        fill_import_reference = {
            "import_id": f"fill-import-{fills_sha256[:16]}",
            "source_sha256": fills_sha256,
            "registry_path": str(registry_path),
        }
    staging = root.with_name(f".{root.name}.staging-{uuid.uuid4().hex[:8]}")
    root.parent.mkdir(parents=True, exist_ok=True)
    staging.mkdir(parents=False, exist_ok=False)
    published = False
    try:
        report.to_csv(staging / "review.csv", index=False)
        if position_report is not None:
            position_report.to_csv(staging / "review_positions.csv", index=False)
        if order_statuses is not None:
            order_statuses.to_csv(staging / "review_order_statuses.csv", index=False)
        if plan_revision_report is not None:
            plan_revision_report.to_csv(staging / "plan_revision_diff.csv", index=False)
        markdown = review_markdown(report, position_report)
        if plan_revision_report is not None:
            markdown += "\n## 计划修订留痕\n\n"
            markdown += f"修改字段的计划行数：{len(plan_revision_report)}。证据类型：用户提供的原计划与修改后计划 CSV 差异；系统不独立验证修改人身份。\n"
            if plan_revision_report.empty:
                markdown += "两份计划字段相同。\n"
        (staging / "review.md").write_text(markdown, encoding="utf-8")
        manifest = {
            "schema_version": 1,
            "run_id": run_id,
            "cycle_run_id": cycle_run_id,
            "result_type": "manual_account_reconciliation_csv_not_broker_connected",
            "input_sha256": input_hashes_before,
            "input_paths": {name: str(path) for name, path in tracked_inputs.items()},
            "position_snapshot_status": "PROVIDED_CSV" if positions_path else "NOT_PROVIDED",
            "order_status_evidence_status": "PROVIDED" if statuses_path else "NOT_PROVIDED",
            "plan_revision_diff_status": "PROVIDED" if original_plan_path else "NOT_PROVIDED",
            "fill_import_reference": fill_import_reference,
            "broker_connection_or_order": False,
        }
        _write_json(manifest, staging / "manifest.json")
        input_hashes_at_publish = {name: sha256_file(path) for name, path in tracked_inputs.items()}
        if input_hashes_before != input_hashes_at_publish:
            raise ValueError("复盘产物写入期间输入文件发生变化；拒绝登记成交")
        os.replace(staging, root)
        published = True
        import_receipt = None
        if registry_path is not None:
            import_receipt = register_fill_import(
                fills_path,
                registry_path,
                row_count=len(fills),
                cycle_run_id=cycle_run_id,
                output_manifest_path=root / "manifest.json",
            )
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        if published:
            shutil.rmtree(root, ignore_errors=True)
        raise
    print(markdown)
    print(f"复盘文件：{root / 'review.md'}\n运行清单：{root / 'manifest.json'}")
    if import_receipt is not None:
        print(f"成交导入登记：{registry_path} ({import_receipt['import_id']})")
    return 0



def handle_fills_dedup(args: argparse.Namespace, repo_root: Path) -> int:
    """分类不同成交文件间的重叠行；仅输出审查结果，不合并账户记录。"""
    def input_path(value: str) -> Path:
        """将复盘或成交去重输入路径解析到仓库根目录。参数：value 为 CLI 参数。返回：绝对 Path；不读取或改写文件。"""
        path = Path(value).expanduser()
        return (path if path.is_absolute() else repo_root / path).resolve()

    report = audit_cross_file_fills(
        [input_path(value) for value in args.prior],
        input_path(args.current),
        execution_id_column=args.execution_id_column,
        correction_link_column=args.correction_link_column,
        status_column=args.status_column,
    )
    output = Path(args.output).expanduser()
    if not output.is_absolute():
        output = repo_root / output
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8", newline="") as handle:
        report.to_csv(handle, index=False)
    counts = report["classification"].value_counts().to_dict() if not report.empty else {}
    summary = {
        "result_type": "synthetic_or_user_normalized_fill_overlap_audit_not_broker_validated",
        "rows": len(report),
        "classification_counts": counts,
        "execution_id_column_assumed": args.execution_id_column,
        "automatic_rows_removed": 0,
        "output": str(output),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0
