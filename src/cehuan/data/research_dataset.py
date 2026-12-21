"""验证研究数据集的 manifest、固定来源和交易日阶段。

本模块不访问数据供应商，不把名单证据作为运行时股票池重新过滤。验证不代表
公司行动、费率或历史可得时间已获人工确认。
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from cehuan.data.security_identity import sha256_file


@dataclass(frozen=True)
class VerifiedResearchDataset:
    """已验证文件字节的目录描述；会员名单仅作为摘要证据。"""

    root: Path
    dataset_id: str
    manifest_sha256: str
    files: dict[str, Path]
    file_sha256: dict[str, str]
    warmup_start: date
    evaluation_start: date
    evaluation_end: date
    purpose: str

    def verify_unchanged(self) -> None:
        """发布结果前重新核对文件及 manifest，变更时阻断。"""
        if sha256_file(self.root / "manifest.json") != self.manifest_sha256:
            raise ValueError("dataset manifest 在运行期间发生变化")
        for role, path in self.files.items():
            if not path.is_file() or sha256_file(path) != self.file_sha256[role]:
                raise ValueError(f"dataset 输入在运行期间发生变化：{role}")


def dataset_id_from_manifest(manifest: dict[str, Any]) -> str:
    """按固定编码对不含 dataset_id 的 manifest 求 SHA-256。"""
    payload = {key: value for key, value in manifest.items() if key != "dataset_id"}
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_research_dataset(root: str | Path) -> VerifiedResearchDataset:
    """验证唯一数据集及 phase 窗口；不读取成员文件内容。"""
    root = Path(root).expanduser().resolve()
    manifest_file = root / "manifest.json"
    manifest_sha = sha256_file(manifest_file)
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1:
        raise ValueError("不支持的 dataset schema_version")
    if manifest.get("dataset_id") != dataset_id_from_manifest(manifest):
        raise ValueError("dataset_id 与 manifest 内容不匹配")
    entries = manifest.get("files")
    if not isinstance(entries, dict):
        raise ValueError("dataset manifest 缺少文件登记")
    purpose = manifest.get("purpose", "RESEARCH")
    if purpose not in {"RESEARCH", "COMPATIBILITY_FIXTURE"}:
        raise ValueError("dataset purpose 无效")
    required = {"bars", "quality", "calendar", "bar_phase", "identity_events", "corporate_actions"}
    if purpose != "COMPATIBILITY_FIXTURE":
        required.add("membership")
    if not required.issubset(entries):
        raise ValueError("dataset 缺少必需文件：" + ", ".join(sorted(required - entries.keys())))
    paths: dict[str, Path] = {}
    hashes: dict[str, str] = {}
    for role, entry in entries.items():
        if not isinstance(entry, dict) or not all(entry.get(k) for k in ("path", "sha256", "snapshot_id")):
            raise ValueError(f"dataset 文件登记缺少路径、哈希或来源快照：{role}")
        source = Path(entry["path"]).expanduser()
        if not source.is_absolute():
            source = root / source
        # Paths must be fixed canonical paths: do not let a new symlink redirect a source.
        if source.is_symlink():
            raise ValueError(f"dataset 文件不得为符号链接：{role}")
        source = source.resolve()
        expected = entry["sha256"]
        if not isinstance(expected, str) or len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
            raise ValueError(f"dataset 文件哈希格式无效：{role}")
        if not source.is_file() or sha256_file(source) != expected:
            raise ValueError(f"dataset 文件不存在或哈希不一致：{role}")
        paths[role] = source
        hashes[role] = expected
    quality = json.loads(paths["quality"].read_text(encoding="utf-8"))
    if not quality.get("healthy") or quality.get("data_sha256") != hashes["bars"]:
        raise ValueError("dataset quality 未通过或未绑定完整行情")
    for role in ("calendar", "bar_phase", "identity_events"):
        if quality.get(f"{role}_sha256") != hashes[role]:
            raise ValueError(f"dataset quality 未绑定对应来源：{role}")
    if "membership" in hashes and quality.get("membership_sha256") != hashes["membership"]:
        raise ValueError("dataset quality 未绑定对应来源：membership")
    if purpose == "COMPATIBILITY_FIXTURE":
        if (quality.get("warmup_membership_status") != "NOT_APPLICABLE"
                or quality.get("evaluation_membership_status") != "NOT_APPLICABLE"):
            raise ValueError("兼容夹具必须将成员状态标记为 NOT_APPLICABLE")
    else:
        if quality.get("warmup_membership_status") != "VERIFIED":
            raise ValueError("BLOCKED: 缺少预热成员证据")
        if quality.get("evaluation_membership_status") != "VERIFIED":
            raise ValueError("BLOCKED: 缺少评价期成员证据")
    try:
        warmup_start = date.fromisoformat(manifest["window"]["warmup_start"])
        start = date.fromisoformat(manifest["window"]["start"])
        end = date.fromisoformat(manifest["window"]["end"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("dataset 窗口日期无效") from exc
    if not warmup_start <= start <= end:
        raise ValueError("dataset 窗口日期顺序无效")
    with paths["calendar"].open(encoding="utf-8", newline="") as f:
        calendar = list(csv.DictReader(f))
    open_days = set()
    for row in calendar:
        try:
            day = date.fromisoformat(row["trade_date"])
        except (KeyError, ValueError) as exc:
            raise ValueError("dataset 日历日期无效") from exc
        if row.get("is_open", "").lower() == "true" and warmup_start <= day <= end:
            if day in open_days:
                raise ValueError("dataset 日历开市日重复")
            open_days.add(day)
    with paths["bar_phase"].open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != ["trade_date", "phase"]:
            raise ValueError("bar_phase 必须包含 trade_date,phase")
        phases: dict[date, str] = {}
        for row in reader:
            try:
                day = date.fromisoformat(row["trade_date"])
            except (KeyError, ValueError) as exc:
                raise ValueError("bar_phase 日期无效") from exc
            if day in phases:
                raise ValueError("bar_phase 日期重复")
            phases[day] = row["phase"]
    if set(phases) != open_days or not open_days:
        raise ValueError("bar_phase 与窗口内交易日历不一致")
    if start not in open_days or end not in open_days or warmup_start not in open_days:
        raise ValueError("dataset 窗口端点必须是日历开市日")
    if any(phase != ("WARMUP" if day < start else "EVALUATION") for day, phase in phases.items()):
        raise ValueError("bar_phase 与评价窗口不一致")
    if sha256_file(manifest_file) != manifest_sha:
        raise ValueError("dataset manifest 在读取期间发生变化")
    return VerifiedResearchDataset(root, manifest["dataset_id"], manifest_sha, paths, hashes,
                                   warmup_start, start, end, purpose)
