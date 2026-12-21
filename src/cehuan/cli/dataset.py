"""构建独立研究数据集的命令行入口。"""
from __future__ import annotations

import json
from pathlib import Path

from cehuan.data.dataset_builder import build_dataset


def register_dataset_command(add_parser) -> None:
    """注册一次性构建器；所有来源显式提供。"""
    parser = add_parser("dataset-build", help="核验冻结来源并构建研究 dataset")
    for name in ("output", "evaluation-bars", "calendar", "identity-events", "corporate-actions",
                 "warmup-start", "start", "end"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--snapshot-id", help="兼容旧调用；来源 ID 从各自清单读取")
    for name in ("audit-quality", "membership", "warmup-membership", "raw-bars", "market-rules", "fees", "fixture-evidence",
                 "bars-manifest", "universe-manifest", "warmup-universe-manifest"):
        parser.add_argument("--" + name)
    parser.add_argument("--compatibility-fixture", action="store_true")
    parser.set_defaults(command_handler=run_dataset_build)


def run_dataset_build(args, repo_root: Path) -> int:
    """读取本地输入并发布，不访问网络。"""
    path_keys = ("output", "evaluation_bars", "calendar", "identity_events", "corporate_actions",
                 "audit_quality", "membership", "warmup_membership", "raw_bars", "market_rules", "fees", "fixture_evidence",
                 "bars_manifest", "universe_manifest", "warmup_universe_manifest")
    options = {}
    for key in path_keys:
        value = getattr(args, key)
        path = Path(value).expanduser() if value else None
        options[key] = (path if path.is_absolute() else repo_root / path) if path else None
    for key in ("warmup_start", "start", "end", "snapshot_id", "compatibility_fixture"):
        options[key] = getattr(args, key)
    output = build_dataset(**options)
    print(json.dumps({"dataset_dir": str(output), "status": "SEALED", "formal_baseline": "NOT_READY"},
                     ensure_ascii=False, indent=2))
    return 0
