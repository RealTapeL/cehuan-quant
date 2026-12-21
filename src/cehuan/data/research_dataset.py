"""验证研究数据集的 manifest、固定来源和交易日阶段。

本模块不访问数据供应商，不把名单证据作为运行时股票池重新过滤。验证不代表
公司行动、费率或历史可得时间已获人工确认。
"""

from __future__ import annotations

import csv
import hashlib
import json
import subprocess
from dataclasses import dataclass, field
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
    provenance_files: dict[Path, str] = field(default_factory=dict)

    def verify_unchanged(self) -> None:
        """发布结果前重新核对文件及 manifest，变更时阻断。"""
        if sha256_file(self.root / "manifest.json") != self.manifest_sha256:
            raise ValueError("dataset manifest 在运行期间发生变化")
        for role, path in self.files.items():
            if path.absolute() != path.resolve() or not path.is_file() or sha256_file(path) != self.file_sha256[role]:
                raise ValueError(f"dataset 输入在运行期间发生变化：{role}")
        for path, expected in self.provenance_files.items():
            if path.absolute() != path.resolve() or not path.is_file() or sha256_file(path) != expected:
                raise ValueError(f"dataset 来源清单在运行期间发生变化：{path}")


def dataset_id_from_manifest(manifest: dict[str, Any]) -> str:
    """按固定编码对不含 dataset_id 的 manifest 求 SHA-256。"""
    payload = {key: value for key, value in manifest.items() if key != "dataset_id"}
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_audit_artifact(source: dict[str, Any], role: str, digest: str) -> None:
    """校验审计文件及两份上游清单之间的真实哈希绑定。"""
    try:
        audit_path = Path(source["audit_path"])
        bars_path = Path(source["bars_manifest_path"])
        universe_path = Path(source["universe_manifest_path"])
        for path, expected in ((audit_path, source["audit_sha256"]),
                               (bars_path, source["bars_manifest_sha256"]),
                               (universe_path, source["universe_manifest_sha256"])):
            if not path.is_absolute() or path.absolute() != path.resolve() or not path.is_file() or sha256_file(path) != expected:
                raise ValueError("来源文件哈希不符")
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        bars = json.loads(bars_path.read_text(encoding="utf-8"))
        universe = json.loads(universe_path.read_text(encoding="utf-8"))
        if (audit["healthy"] is not True or audit["universe_reconciliation_quality"]["healthy"] is not True
                or audit["universe_reconciliation_quality"]["unresolved_missing_bar_rows"] != 0
                or audit["source_bars_sha256"] != bars["file_sha256"]["bars.csv"]
                or audit["universe_snapshot_id"] != universe["snapshot_id"]
                or audit["universe_reconciliation_quality"]["source_artifact_sha256"] != universe["files_sha256"]["securities_by_date.csv"]
                or Path(audit["raw_bar_quality"]["source_manifest_file"]).resolve() != bars_path.resolve()
                or (role == "evaluation_bars" and audit["data_sha256"] != digest)
                or (role == "audit_quality" and source["audit_sha256"] != digest)
                or role not in {"evaluation_bars", "audit_quality"}):
            raise ValueError("审计来源绑定不匹配")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"BLOCKED: 审计来源无效：{role}: {exc}") from exc


def validate_repo_file(source: dict[str, Any], digest: str) -> None:
    """核对指定 Git 提交中的文件内容；不把工作区路径冒充冻结来源。"""
    try:
        root = Path(source["repo_root"])
        relative = Path(source["repo_path"])
        commit = source["commit"]
        if (not root.is_absolute() or root.absolute() != root.resolve() or relative.is_absolute() or ".." in relative.parts
                or not isinstance(commit, str) or len(commit) != 40
                or any(c not in "0123456789abcdef" for c in commit)):
            raise ValueError("仓库路径或提交无效")
        object_name = f"{commit}:{relative.as_posix()}"
        size = subprocess.run(["git", "-C", str(root), "cat-file", "-s", object_name],
                              check=True, capture_output=True)
        if int(size.stdout.strip()) > 16 * 1024 * 1024:
            raise ValueError("仓库文件过大")
        result = subprocess.run(["git", "-C", str(root), "show", object_name],
                                check=True, capture_output=True)
        if hashlib.sha256(result.stdout).hexdigest() != digest:
            raise ValueError("仓库文件哈希不匹配")
    except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"BLOCKED: 仓库文件来源无效：{exc}") from exc


def load_research_dataset(root: str | Path) -> VerifiedResearchDataset:
    """验证唯一数据集及 phase 窗口；不读取成员文件内容。"""
    root = Path(root).expanduser().resolve()
    manifest_file = root / "manifest.json"
    manifest_sha = sha256_file(manifest_file)
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if manifest.get("schema_version") not in {1, 2}:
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
    pending = {role: set(entry["source"].get("parents", {})) for role, entry in entries.items()
               if isinstance(entry, dict) and isinstance(entry.get("source"), dict)
               and entry["source"].get("kind") == "derived" and isinstance(entry["source"].get("parents"), dict)}
    while pending:
        ready = {role for role, parents in pending.items() if not (parents & pending.keys())}
        if not ready:
            raise ValueError("BLOCKED: 派生来源存在循环")
        for role in ready:
            del pending[role]
    paths: dict[str, Path] = {}
    hashes: dict[str, str] = {}
    provenance_files: dict[Path, str] = {}
    for role, entry in entries.items():
        if (isinstance(entry, dict) and isinstance(entry.get("source"), dict)
                and entry["source"].get("kind") == "not_provided"):
            if role in required:
                raise ValueError(f"BLOCKED: 必需来源未提供：{role}")
            if not entry["source"].get("reason"):
                raise ValueError(f"BLOCKED: 未提供来源原因：{role}")
            continue
        if not isinstance(entry, dict) or not all(entry.get(k) for k in ("path", "sha256")):
            raise ValueError(f"dataset 文件登记缺少路径、哈希或来源快照：{role}")
        source_info = entry.get("source")
        if source_info is None:
            raise ValueError(f"BLOCKED: dataset 缺少来源类型：{role}")
        if source_info is not None and (not isinstance(source_info, dict) or source_info.get("kind") not in
                {"snapshot", "review_package", "audit_artifact", "derived", "repo_file", "not_provided"}):
            raise ValueError(f"dataset 来源类型无效：{role}")
        if isinstance(source_info, dict) and source_info.get("kind") == "derived":
            parents = source_info.get("parents")
            if not source_info.get("generator") or not source_info.get("code_commit") or not isinstance(parents, dict) or not parents:
                raise ValueError(f"BLOCKED: 派生来源缺少父项或生成器：{role}")
            commit = source_info.get("code_commit")
            generator_sha = source_info.get("generator_sha256")
            if manifest["schema_version"] == 2 and (not isinstance(commit, str) or len(commit) != 40
                    or any(c not in "0123456789abcdef" for c in commit)
                    or not isinstance(generator_sha, str) or len(generator_sha) != 64
                    or any(c not in "0123456789abcdef" for c in generator_sha)
                    or not isinstance(source_info.get("generator_dirty"), bool)):
                raise ValueError(f"BLOCKED: 派生来源代码提交或生成器哈希无效：{role}")
            if any(parent not in entries or entries[parent].get("sha256") != digest or parent == role
                   for parent, digest in parents.items()):
                raise ValueError(f"dataset 派生父项哈希不一致：{role}")
        elif isinstance(source_info, dict) and source_info.get("kind") == "snapshot":
            source_manifest = Path(source_info.get("manifest_path", ""))
            if not source_manifest.is_absolute():
                source_manifest = root / source_manifest
            if source_manifest.absolute() != source_manifest.resolve() or not source_manifest.is_file() or sha256_file(source_manifest) != source_info.get("manifest_sha256"):
                raise ValueError(f"BLOCKED: 快照 manifest 哈希不匹配：{role}")
            provenance_files[source_manifest] = source_info["manifest_sha256"]
            snapshot = json.loads(source_manifest.read_text(encoding="utf-8"))
            file_name = source_info.get("file_name")
            if file_name is not None and (not isinstance(file_name, str) or Path(file_name).is_absolute()
                                          or ".." in Path(file_name).parts):
                raise ValueError(f"BLOCKED: 快照文件路径越界：{role}")
            hashes_in_manifest = snapshot.get("file_sha256") or snapshot.get("files_sha256") or {}
            expected_file = hashes_in_manifest.get(file_name) if file_name else source_info.get("manifest_sha256")
            if snapshot.get("snapshot_id") != source_info.get("snapshot_id") or expected_file != entry["sha256"]:
                raise ValueError(f"BLOCKED: 快照文件来源不匹配：{role}")
            recorded_path = Path(entry["path"])
            if not recorded_path.is_absolute():
                recorded_path = root / recorded_path
            expected_path = source_manifest.parent / file_name if file_name else source_manifest
            if recorded_path.resolve() != expected_path.resolve():
                raise ValueError(f"BLOCKED: 快照文件路径与登记不符：{role}")
        elif isinstance(source_info, dict) and source_info.get("kind") == "audit_artifact":
            validate_audit_artifact(source_info, role, entry["sha256"])
            for path_key, hash_key in (("audit_path", "audit_sha256"), ("bars_manifest_path", "bars_manifest_sha256"),
                                       ("universe_manifest_path", "universe_manifest_sha256")):
                provenance_files[Path(source_info[path_key])] = source_info[hash_key]
        elif isinstance(source_info, dict) and source_info.get("kind") == "repo_file":
            validate_repo_file(source_info, entry["sha256"])
            recorded_path = Path(entry["path"])
            if not recorded_path.is_absolute():
                recorded_path = root / recorded_path
            if recorded_path.resolve() != (Path(source_info["repo_root"]) / source_info["repo_path"]).resolve():
                raise ValueError(f"BLOCKED: 仓库文件路径与来源不符：{role}")
        if isinstance(source_info, dict) and source_info.get("kind") == "review_package":
            if purpose != "COMPATIBILITY_FIXTURE" or not all(source_info.get(k) for k in
                    ("package_id", "source_manifest_path", "manifest_sha256", "review_run_id")):
                raise ValueError(f"dataset 复核来源登记无效：{role}")
            package_path = Path(source_info["source_manifest_path"])
            if not package_path.is_absolute():
                package_path = root / package_path
            if package_path.absolute() != package_path.resolve() or not package_path.is_file() or sha256_file(package_path) != source_info["manifest_sha256"]:
                raise ValueError(f"dataset 复核来源哈希不一致：{role}")
            provenance_files[package_path] = source_info["manifest_sha256"]
            try:
                package = json.loads(package_path.read_text(encoding="utf-8"))
                scope = package["scope"]
                names = {"identity_events": "identity-events-reviewed.csv", "corporate_actions": "corporate-actions-reviewed.csv",
                         "market_rules": "market-rules-reviewed.csv", "fees": "fee-schedule-reviewed.csv"}
                bindings = {**{k: package["four_input_files_sha256"][v] for k, v in names.items()},
                            "evaluation_bars": package["frozen_inputs"]["bars_sha256"],
                            "calendar": package["frozen_inputs"]["calendar_sha256"],
                            "fixture_evidence": source_info["manifest_sha256"]}
                if (role not in bindings or source_info["package_id"] != "ledger-v2-first-cycle-reviewed-replay-20261130-v1"
                        or package_path.parent.name != source_info["package_id"]
                        or source_info["review_run_id"] != "chq-20261130T113853Z-68f617"
                        or package["run"]["run_id"] != source_info["review_run_id"]
                        or package["classification"] != "RESEARCH_ONLY_LEDGER_V2_DIAGNOSTIC_NOT_FORMAL_BASELINE"
                        or scope["evaluation_start"] != "2024-10-08" or scope["evaluation_end"] != "2024-12-04"
                        or manifest["window"]["start"] != scope["evaluation_start"]
                        or manifest["window"]["end"] != scope["evaluation_end"]
                        or manifest["window"]["warmup_start"] != scope["evaluation_start"]
                        or len(set(scope["symbols"])) != 4 or len(scope["symbols"]) != 4
                        or scope["open_sessions"] != 42 or scope["security_day_rows"] != 168
                        or package["event_coverage"]["typed_accounting_action_events"] != 0
                        or not package["event_coverage"]["empty_typed_table_reason"].strip()
                        or bindings[role] != entry["sha256"]):
                    raise ValueError("复核范围或文件绑定不符")
            except (KeyError, TypeError, AttributeError, ValueError) as exc:
                raise ValueError(f"dataset 复核来源内容无效：{role}: {exc}") from exc
        source = Path(entry["path"]).expanduser()
        if not source.is_absolute():
            source = root / source
        # Paths must be fixed canonical paths: do not let a new symlink redirect a source.
        if source.is_symlink() or source.absolute() != source.resolve():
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
        no_warmup = (isinstance(manifest.get("window"), dict)
                     and manifest["window"].get("warmup_start") == manifest["window"].get("start"))
        expected_warmup_status = "NOT_APPLICABLE" if no_warmup and manifest["schema_version"] == 2 else "VERIFIED"
        if quality.get("warmup_membership_status") != expected_warmup_status:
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
    review_sources = [entry["source"] for entry in entries.values() if isinstance(entry, dict)
                      and isinstance(entry.get("source"), dict) and entry["source"].get("kind") == "review_package"]
    if review_sources:
        package_paths = {source["source_manifest_path"] for source in review_sources}
        package_hashes = {source["manifest_sha256"] for source in review_sources}
        if len(package_paths) != 1 or len(package_hashes) != 1 or len(open_days) != 42:
            raise ValueError("BLOCKED: 复核包或开市日范围不一致")
        review_path = Path(next(iter(package_paths)))
        if not review_path.is_absolute():
            review_path = root / review_path
        review = json.loads(review_path.read_text(encoding="utf-8"))
        if (review["frozen_inputs"]["bars_sha256"] != hashes["bars"]
                or review["frozen_inputs"]["calendar_sha256"] != hashes["calendar"]):
            raise ValueError("BLOCKED: 复核行情或日历哈希不一致")
        with paths["bars"].open(encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        keys = {(row.get("trade_date"), row.get("symbol")) for row in rows}
        expected_keys = {(day.isoformat(), symbol) for day in open_days for symbol in review["scope"]["symbols"]}
        if len(rows) != 168 or keys != expected_keys:
            raise ValueError("BLOCKED: 复核证券日范围不一致")
    if any(phase != ("WARMUP" if day < start else "EVALUATION") for day, phase in phases.items()):
        raise ValueError("bar_phase 与评价窗口不一致")
    if sha256_file(manifest_file) != manifest_sha:
        raise ValueError("dataset manifest 在读取期间发生变化")
    dataset = VerifiedResearchDataset(root, manifest["dataset_id"], manifest_sha, paths, hashes,
                                      warmup_start, start, end, purpose, provenance_files)
    dataset.verify_unchanged()
    return dataset
