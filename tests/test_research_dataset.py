"""使用合成文件核验 dataset 散列、阶段及失败路径。"""

import hashlib
import json
import subprocess
from unittest.mock import patch
from datetime import date, timedelta

import pytest

from cehuan.data.research_dataset import dataset_id_from_manifest, load_research_dataset, validate_repo_file


def make_dataset(root):
    """构建带一个预热日及两个评价日的合成 dataset。"""
    values = {
        "bars": "trade_date,symbol\n2024-01-02,SH600000\n",
        "membership": "trade_date,symbol,pool_status\n2024-01-02,SH600000,STOCK_MEMBER\n",
        "calendar": "trade_date,is_open\n2024-01-02,True\n2024-01-03,True\n2024-01-04,True\n",
        "bar_phase": "trade_date,phase\n2024-01-02,WARMUP\n2024-01-03,EVALUATION\n2024-01-04,EVALUATION\n",
        "identity_events": "event_id\n", "corporate_actions": "event_id\n",
    }
    entries = {}
    for role, contents in values.items():
        path = root / f"{role}.csv"
        path.write_text(contents)
        entries[role] = {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                         "snapshot_id": "synthetic"}
    quality = root / "quality.json"
    quality.write_text(json.dumps({"healthy": True, "data_sha256": entries["bars"]["sha256"],
                                   "warmup_membership_status": "VERIFIED",
                                   "evaluation_membership_status": "VERIFIED",
                                   **{f"{role}_sha256": entries[role]["sha256"] for role in
                                      ("membership", "calendar", "bar_phase", "identity_events")}}))
    entries["quality"] = {"path": quality.name, "sha256": hashlib.sha256(quality.read_bytes()).hexdigest(),
                          "snapshot_id": "synthetic"}
    provenance = root / "synthetic-source-manifest.json"
    provenance.write_text(json.dumps({"snapshot_id": "synthetic", "files_sha256": {
        entries[role]["path"]: entries[role]["sha256"] for role in ("identity_events", "corporate_actions", "membership")}}))
    provenance_sha = hashlib.sha256(provenance.read_bytes()).hexdigest()
    for role in ("identity_events", "corporate_actions", "membership"):
        entries[role]["source"] = {"kind": "snapshot", "snapshot_id": "synthetic", "manifest_path": str(provenance),
                                   "manifest_sha256": provenance_sha, "file_name": entries[role]["path"]}
    for role in ("bars", "bar_phase", "calendar", "quality"):
        entries[role]["source"] = {"kind": "derived", "generator": "synthetic test fixture", "code_commit": "synthetic",
                                   "parents": {"identity_events": entries["identity_events"]["sha256"]}}
    manifest = {"schema_version": 1, "window": {"warmup_start": "2024-01-02", "start": "2024-01-03",
                                                   "end": "2024-01-04"}, "files": entries}
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (root / "manifest.json").write_text(json.dumps(manifest))
    return manifest


def test_loader_binds_sources_and_detects_later_changes(tmp_path):
    """文件哈希在读取及运行后复核。"""
    manifest = make_dataset(tmp_path)
    dataset = load_research_dataset(tmp_path)
    assert dataset.dataset_id == manifest["dataset_id"]
    dataset.verify_unchanged()
    (tmp_path / "bars.csv").write_text("changed")
    with pytest.raises(ValueError, match="bars"):
        dataset.verify_unchanged()
    with pytest.raises(ValueError, match="bars"):
        load_research_dataset(tmp_path)


def test_verify_unchanged_rechecks_external_source_manifests(tmp_path):
    make_dataset(tmp_path)
    dataset = load_research_dataset(tmp_path)
    (tmp_path / "synthetic-source-manifest.json").write_text("changed")
    with pytest.raises(ValueError, match="来源.*变化"):
        dataset.verify_unchanged()


def test_loader_rejects_unbound_or_missing_warmup_proof(tmp_path):
    """缺预热证明必须阻断，即使其他文件哈希相符。"""
    manifest = make_dataset(tmp_path)
    path = tmp_path / "quality.json"
    quality = json.loads(path.read_text())
    quality["warmup_membership_status"] = "UNVERIFIED"
    path.write_text(json.dumps(quality))
    manifest["files"]["quality"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="预热成员证据"):
        load_research_dataset(tmp_path)


def test_loader_rejects_phase_and_manifest_tampering(tmp_path):
    """窗口阶段不匹配或 manifest 修改不能通过绑定。"""
    manifest = make_dataset(tmp_path)
    path = tmp_path / "bar_phase.csv"
    path.write_text("trade_date,phase\n2024-01-02,EVALUATION\n2024-01-03,EVALUATION\n2024-01-04,EVALUATION\n")
    manifest["files"]["bar_phase"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    quality_path = tmp_path / "quality.json"
    quality = json.loads(quality_path.read_text())
    quality["bar_phase_sha256"] = manifest["files"]["bar_phase"]["sha256"]
    quality_path.write_text(json.dumps(quality))
    manifest["files"]["quality"]["sha256"] = hashlib.sha256(quality_path.read_bytes()).hexdigest()
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="评价窗口不一致"):
        load_research_dataset(tmp_path)
    manifest["window"]["end"] = "2024-01-03"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="dataset_id"):
        load_research_dataset(tmp_path)


def test_not_applicable_membership_requires_explicit_fixture_purpose(tmp_path):
    """成员不适用只可用于明确标识的兼容夹具，不能当成研究证据。"""
    manifest = make_dataset(tmp_path)
    del manifest["files"]["membership"]
    quality_path = tmp_path / "quality.json"
    quality = json.loads(quality_path.read_text())
    quality["warmup_membership_status"] = "NOT_APPLICABLE"
    quality["evaluation_membership_status"] = "NOT_APPLICABLE"
    quality.pop("membership_sha256")
    quality_path.write_text(json.dumps(quality))
    manifest["files"]["quality"]["sha256"] = hashlib.sha256(quality_path.read_bytes()).hexdigest()
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="membership"):
        load_research_dataset(tmp_path)
    manifest["purpose"] = "COMPATIBILITY_FIXTURE"
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert load_research_dataset(tmp_path).purpose == "COMPATIBILITY_FIXTURE"


def test_review_package_source_is_not_a_snapshot(tmp_path):
    """有界复核包按自身类别和清单哈希登记，不伪造 snapshot ID。"""
    manifest = make_dataset(tmp_path)
    package_dir = tmp_path / "ledger-v2-first-cycle-reviewed-replay-20261130-v1"
    package_dir.mkdir()
    package = package_dir / "review-package-manifest.json"
    event_sha = manifest["files"]["identity_events"]["sha256"]
    package.write_text(json.dumps({"classification": "RESEARCH_ONLY_LEDGER_V2_DIAGNOSTIC_NOT_FORMAL_BASELINE",
        "scope": {"symbols": ["A", "B", "C", "D"], "evaluation_start": "2024-10-08",
                  "evaluation_end": "2024-12-04", "open_sessions": 42, "security_day_rows": 168},
        "event_coverage": {"typed_accounting_action_events": 0, "empty_typed_table_reason": "synthetic"},
        "four_input_files_sha256": {name: event_sha for name in ("identity-events-reviewed.csv",
            "corporate-actions-reviewed.csv", "fee-schedule-reviewed.csv", "market-rules-reviewed.csv")},
        "frozen_inputs": {"bars_sha256": event_sha, "calendar_sha256": event_sha},
        "run": {"run_id": "chq-20261130T113853Z-68f617"}}))
    entry = manifest["files"]["identity_events"]
    del entry["snapshot_id"]
    entry["source"] = {"kind": "review_package", "package_id": package_dir.name,
                       "source_manifest_path": str(package),
                       "manifest_sha256": hashlib.sha256(package.read_bytes()).hexdigest(),
                       "review_run_id": "chq-20261130T113853Z-68f617"}
    manifest["purpose"] = "COMPATIBILITY_FIXTURE"
    quality_path = tmp_path / "quality.json"
    quality = json.loads(quality_path.read_text())
    manifest["window"] = {"warmup_start": "2024-10-08", "start": "2024-10-08", "end": "2024-12-04"}
    first, last = date(2024, 10, 8), date(2024, 12, 4)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)
            if (first + timedelta(days=i)).weekday() < 5]
    bars_path = tmp_path / "bars.csv"
    bars_path.write_text("trade_date,symbol\n" + "".join(f"{day},{symbol}\n" for day in days for symbol in "ABCD"))
    manifest["files"]["bars"]["sha256"] = hashlib.sha256(bars_path.read_bytes()).hexdigest()
    quality["data_sha256"] = manifest["files"]["bars"]["sha256"]
    for role, contents in (("calendar", "trade_date,is_open\n" + "".join(f"{day},True\n" for day in days)),
                           ("bar_phase", "trade_date,phase\n" + "".join(f"{day},EVALUATION\n" for day in days))):
        path = tmp_path / f"{role}.csv"
        path.write_text(contents)
        manifest["files"][role]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        quality[f"{role}_sha256"] = manifest["files"][role]["sha256"]
    package_contents = json.loads(package.read_text())
    package_contents["frozen_inputs"] = {"bars_sha256": manifest["files"]["bars"]["sha256"],
                                         "calendar_sha256": manifest["files"]["calendar"]["sha256"]}
    package.write_text(json.dumps(package_contents))
    entry["source"]["manifest_sha256"] = hashlib.sha256(package.read_bytes()).hexdigest()
    quality["warmup_membership_status"] = "NOT_APPLICABLE"
    quality["evaluation_membership_status"] = "NOT_APPLICABLE"
    quality_path.write_text(json.dumps(quality))
    manifest["files"]["quality"]["sha256"] = hashlib.sha256(quality_path.read_bytes()).hexdigest()
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert load_research_dataset(tmp_path).files["identity_events"].exists()
    package.write_text("changed")
    with pytest.raises(ValueError, match="复核.*哈希"):
        load_research_dataset(tmp_path)

    package.write_text('{"classification":"synthetic"}')
    entry["source"]["manifest_sha256"] = hashlib.sha256(package.read_bytes()).hexdigest()
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="复核.*内容"):
        load_research_dataset(tmp_path)


def test_loader_rejects_unknown_source_kind_even_with_snapshot_id(tmp_path):
    manifest = make_dataset(tmp_path)
    manifest["files"]["bars"]["source"] = {"kind": "not_a_real_kind"}
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="来源.*类型"):
        load_research_dataset(tmp_path)


def test_loader_blocks_legacy_file_without_source_evidence(tmp_path):
    manifest = make_dataset(tmp_path)
    del manifest["files"]["bars"]["source"]
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="来源类型"):
        load_research_dataset(tmp_path)


def test_loader_rejects_derived_parent_hash_mismatch(tmp_path):
    manifest = make_dataset(tmp_path)
    manifest["files"]["bar_phase"]["source"] = {"kind": "derived", "generator": "test",
        "code_commit": "test-commit", "parents": {"calendar": "0" * 64}}
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="父.*哈希"):
        load_research_dataset(tmp_path)


def test_loader_rejects_cyclic_derived_sources(tmp_path):
    manifest = make_dataset(tmp_path)
    for role, parent in (("bars", "bar_phase"), ("bar_phase", "bars")):
        manifest["files"][role]["source"] = {"kind": "derived", "generator": "test", "code_commit": "test",
            "parents": {parent: manifest["files"][parent]["sha256"]}}
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="循环"):
        load_research_dataset(tmp_path)


def test_loader_rejects_invalid_derived_code_commit(tmp_path):
    manifest = make_dataset(tmp_path)
    manifest["schema_version"] = 2
    manifest["files"]["bars"]["source"]["code_commit"] = "not-a-commit"
    manifest["files"]["bars"]["source"]["generator_sha256"] = "a" * 64
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="派生.*提交"):
        load_research_dataset(tmp_path)


def test_loader_checks_repo_file_at_recorded_commit(tmp_path):
    manifest = make_dataset(tmp_path)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "identity_events.csv"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "synthetic"], check=True)
    commit = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], check=True,
                            capture_output=True, text=True).stdout.strip()
    entry = manifest["files"]["identity_events"]
    entry["source"] = {"kind": "repo_file", "repo_root": str(tmp_path), "repo_path": "identity_events.csv", "commit": commit}
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert load_research_dataset(tmp_path).files["identity_events"].exists()
    copy = tmp_path / "identity-copy.csv"
    copy.write_bytes((tmp_path / "identity_events.csv").read_bytes())
    entry["path"] = copy.name
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="仓库文件路径"):
        load_research_dataset(tmp_path)
    entry["path"] = "identity_events.csv"
    entry["source"]["repo_path"] = "does-not-exist.csv"
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="BLOCKED.*仓库"):
        load_research_dataset(tmp_path)


def test_repo_file_source_rejects_large_blob_before_loading(tmp_path):
    source = {"repo_root": str(tmp_path), "repo_path": "huge.csv", "commit": "a" * 40}
    with patch("cehuan.data.research_dataset.subprocess.run",
               return_value=subprocess.CompletedProcess([], 0, stdout=b"16777217\n")) as command:
        with pytest.raises(ValueError, match="BLOCKED.*过大"):
            validate_repo_file(source, "b" * 64)
    assert command.call_count == 1


def test_loader_rejects_source_parent_symlink(tmp_path):
    manifest = make_dataset(tmp_path)
    folder = tmp_path / "alias"
    folder.symlink_to(tmp_path, target_is_directory=True)
    manifest["files"]["bars"]["path"] = "alias/bars.csv"
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="符号链接"):
        load_research_dataset(tmp_path)


def test_loader_rejects_snapshot_file_outside_registered_manifest(tmp_path):
    manifest = make_dataset(tmp_path)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "bars.csv").write_bytes((tmp_path / "bars.csv").read_bytes())
    source_manifest = snapshot / "manifest.json"
    source_manifest.write_text(json.dumps({"snapshot_id": "synthetic", "file_sha256": {"bars.csv": manifest["files"]["bars"]["sha256"]}}))
    manifest["files"]["bars"]["source"] = {"kind": "snapshot", "snapshot_id": "synthetic",
        "manifest_path": str(source_manifest), "manifest_sha256": hashlib.sha256(source_manifest.read_bytes()).hexdigest(),
        "file_name": "bars.csv"}
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="快照.*路径"):
        load_research_dataset(tmp_path)


def test_loader_rejects_snapshot_manifest_path_traversal(tmp_path):
    manifest = make_dataset(tmp_path)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    source_manifest = snapshot / "manifest.json"
    source_manifest.write_text(json.dumps({"snapshot_id": "synthetic", "file_sha256": {"../bars.csv": manifest["files"]["bars"]["sha256"]}}))
    manifest["files"]["bars"]["source"] = {"kind": "snapshot", "snapshot_id": "synthetic",
        "manifest_path": str(source_manifest), "manifest_sha256": hashlib.sha256(source_manifest.read_bytes()).hexdigest(),
        "file_name": "../bars.csv"}
    manifest["dataset_id"] = dataset_id_from_manifest(manifest)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="快照.*路径"):
        load_research_dataset(tmp_path)
