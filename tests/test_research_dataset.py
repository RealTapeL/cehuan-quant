"""使用合成文件核验 dataset 散列、阶段及失败路径。"""

import hashlib
import json

import pytest

from cehuan.data.research_dataset import dataset_id_from_manifest, load_research_dataset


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
