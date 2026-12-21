"""数据集构建的合成输入边界；不访问真实行情。"""

import hashlib
import json
import subprocess
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from cehuan.data.dataset_builder import build_dataset
from cehuan.data.research_dataset import load_research_dataset


def sources(tmp_path: Path):
    """创建三天两证券的已审计合成来源。"""
    bars = tmp_path / "source-bars.csv"
    bars.write_text("trade_date,symbol,open,high,low,close,adjusted_close,volume_shares,amount_cny,is_listed,is_suspended,is_st,data_source\n"
                    "2024-01-03,SH600000,10,10,10,10,10,100,1000,True,False,False,fixture\n"
                    "2024-01-04,SH600000,11,11,11,11,11,100,1100,True,False,False,fixture\n")
    bars_snapshot = tmp_path / "bars-snapshot"
    universe_snapshot = tmp_path / "universe-snapshot"
    bars_snapshot.mkdir(exist_ok=True)
    universe_snapshot.mkdir(exist_ok=True)
    (bars_snapshot / "bars.csv").write_bytes(bars.read_bytes())
    membership = universe_snapshot / "securities_by_date.csv"
    membership.write_text("trade_date,symbol,pool_status\n2024-01-03,SH600000,STOCK_MEMBER\n2024-01-04,SH600000,STOCK_MEMBER\n")
    calendar = bars_snapshot / "trading_calendar.csv"
    calendar.write_text("trade_date,is_open\n2024-01-02,True\n2024-01-03,True\n2024-01-04,True\n2024-01-05,True\n")
    identity = tmp_path / "identity.csv"
    identity.write_text("event_id\n")
    actions = tmp_path / "actions.csv"
    actions.write_text("event_id\n")
    if not (tmp_path / ".git").exists():
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "add", "identity.csv", "actions.csv"], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "synthetic inputs"], check=True)
    quality = tmp_path / "audit.json"
    bars_manifest = bars_snapshot / "manifest.json"
    universe_manifest = universe_snapshot / "manifest.json"
    bars_sha = hashlib.sha256(bars.read_bytes()).hexdigest()
    membership_sha = hashlib.sha256(membership.read_bytes()).hexdigest()
    bars_manifest.write_text(json.dumps({"snapshot_id": "bars-synthetic", "file_sha256": {
        "bars.csv": bars_sha, "trading_calendar.csv": hashlib.sha256(calendar.read_bytes()).hexdigest()}}))
    universe_manifest.write_text(json.dumps({"snapshot_id": "universe-synthetic", "files_sha256": {"securities_by_date.csv": membership_sha}}))
    quality.write_text(json.dumps({"healthy": True, "data_sha256": hashlib.sha256(bars.read_bytes()).hexdigest(),
                                   "source_bars_sha256": bars_sha, "universe_snapshot_id": "universe-synthetic",
                                   "raw_bar_quality": {"source_manifest_file": str(bars_manifest)},
                                   "universe_reconciliation_quality": {"healthy": True,
                                      "source_artifact_sha256": hashlib.sha256(membership.read_bytes()).hexdigest(),
                                      "unresolved_missing_bar_rows": 0}}))
    return dict(evaluation_bars=bars, audit_quality=quality, membership=membership, calendar=calendar,
                identity_events=identity, corporate_actions=actions, warmup_start="2024-01-03",
                start="2024-01-03", end="2024-01-04", snapshot_id="synthetic-v1",
                bars_manifest=bars_manifest, universe_manifest=universe_manifest)


def test_builder_seals_verified_input_and_rejects_existing_destination(tmp_path):
    """逐日成员对齐后封存目录，已有目录不会被覆盖。"""
    src = sources(tmp_path)
    out = tmp_path / "dataset"
    build_dataset(output=out, **src)
    ds = load_research_dataset(out)
    assert ds.purpose == "RESEARCH"
    assert ds.files["membership"] == src["membership"]
    assert (out / "bars.csv").read_bytes() == src["evaluation_bars"].read_bytes()
    with pytest.raises(FileExistsError):
        build_dataset(output=out, **src)


def test_no_warmup_does_not_claim_warmup_verified(tmp_path):
    src = sources(tmp_path)
    out = tmp_path / "no-warmup"
    build_dataset(output=out, **src)
    quality = json.loads((out / "quality.json").read_text())
    assert quality["warmup_membership_status"] == "NOT_APPLICABLE"
    assert quality["membership_verification"]["warmup"]["member_rows"] == 0


def test_no_warmup_dataset_does_not_hardlink_mutable_source(tmp_path):
    src = sources(tmp_path)
    out = tmp_path / "no-hardlink"
    original = src["evaluation_bars"].read_bytes()
    build_dataset(output=out, **src)
    (out / "bars.csv").write_text("changed")
    assert src["evaluation_bars"].read_bytes() == original


def test_no_warmup_large_bars_are_referenced_not_copied(tmp_path):
    src = sources(tmp_path)
    with src["evaluation_bars"].open("ab") as f:
        for _ in range(17):
            f.write(b"\n" * (1024 * 1024))
    audit = json.loads(src["audit_quality"].read_text())
    audit["data_sha256"] = hashlib.sha256(src["evaluation_bars"].read_bytes()).hexdigest()
    src["audit_quality"].write_text(json.dumps(audit))
    out = tmp_path / "large-reference"
    build_dataset(output=out, **src)
    assert load_research_dataset(out).files["bars"] == src["evaluation_bars"]
    assert not (out / "bars.csv").exists()


def test_builder_rejects_missing_members_and_duplicate_bars(tmp_path):
    """逐证券日核验缺行与重复，不以假健康状态覆盖。"""
    src = sources(tmp_path)
    src["membership"].write_text(src["membership"].read_text() + "2024-01-04,SZ000001,STOCK_MEMBER\n")
    audit = json.loads(src["audit_quality"].read_text())
    audit["universe_reconciliation_quality"]["source_artifact_sha256"] = hashlib.sha256(src["membership"].read_bytes()).hexdigest()
    src["audit_quality"].write_text(json.dumps(audit))
    manifest = json.loads(src["universe_manifest"].read_text())
    manifest["files_sha256"]["securities_by_date.csv"] = audit["universe_reconciliation_quality"]["source_artifact_sha256"]
    src["universe_manifest"].write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="成员.*缺少行情"):
        build_dataset(output=tmp_path / "missing", **src)
    src = sources(tmp_path)
    src["evaluation_bars"].write_text(src["evaluation_bars"].read_text() + src["evaluation_bars"].read_text().splitlines()[1] + "\n")
    audit = json.loads(src["audit_quality"].read_text())
    audit["data_sha256"] = hashlib.sha256(src["evaluation_bars"].read_bytes()).hexdigest()
    audit["source_bars_sha256"] = audit["data_sha256"]
    src["audit_quality"].write_text(json.dumps(audit))
    manifest = json.loads(src["bars_manifest"].read_text())
    manifest["file_sha256"]["bars.csv"] = audit["data_sha256"]
    src["bars_manifest"].write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="重复"):
        build_dataset(output=tmp_path / "duplicate", **src)
    assert not (tmp_path / "missing").exists()
    assert not (tmp_path / "duplicate").exists()


def test_builder_blocks_missing_warmup_membership_before_publication(tmp_path):
    """有预热但名单不覆盖时不生成伪造 VERIFIED 的目录。"""
    src = sources(tmp_path)
    src["warmup_start"] = "2024-01-02"
    src["raw_bars"] = src["evaluation_bars"]
    with pytest.raises(ValueError, match="预热.*成员"):
        build_dataset(output=tmp_path / "blocked", **src)
    assert not (tmp_path / "blocked").exists()


def test_builder_rejects_bad_hash_and_window(tmp_path):
    """源散列或窗口不符必须拒绝。"""
    src = sources(tmp_path)
    src["evaluation_bars"].write_text(src["evaluation_bars"].read_text() + "\n")
    with pytest.raises(ValueError, match="哈希"):
        build_dataset(output=tmp_path / "bad-hash", **src)
    src = sources(tmp_path)
    src["end"] = "2024-01-02"
    with pytest.raises(ValueError, match="窗口"):
        build_dataset(output=tmp_path / "bad-window", **src)


def test_backtest_dataset_rejects_warmup_before_engine(tmp_path, capsys):
    """尚未实现预热不交易时，dataset 入口必须先拒绝。"""
    from cehuan.cli import main as cli_main
    from test_research_dataset import make_dataset

    make_dataset(tmp_path)
    result = cli_main.main(["backtest", "--dataset", str(tmp_path), "--cash", "1000", "--diagnostic"])
    assert result == 1
    assert "WARMUP" in capsys.readouterr().err


def test_backtest_dataset_rejects_conflicting_evaluation_window(tmp_path, capsys, monkeypatch):
    from types import SimpleNamespace
    from cehuan.cli import main as cli_main
    from cehuan.cli import backtest

    dataset = SimpleNamespace(warmup_start=date(2024, 1, 3), evaluation_start=date(2024, 1, 3),
                              evaluation_end=date(2024, 1, 4), purpose="RESEARCH")
    monkeypatch.setattr(backtest, "load_research_dataset", lambda _: dataset)
    result = cli_main.main(["backtest", "--dataset", str(tmp_path), "--cash", "1000", "--diagnostic",
                            "--evaluation-start", "2024-01-04"])
    assert result == 1
    assert "窗口" in capsys.readouterr().err


def test_backtest_dataset_rejects_extra_security_master(tmp_path, capsys):
    from cehuan.cli import main as cli_main

    result = cli_main.main(["backtest", "--dataset", str(tmp_path), "--cash", "1000", "--diagnostic",
                            "--security-master", "extra.csv"])
    assert result == 1
    assert "不能" in capsys.readouterr().err


def test_backtest_dataset_blocks_missing_rule_and_fee_sources(tmp_path, capsys, monkeypatch):
    from types import SimpleNamespace
    from cehuan.cli import backtest
    from cehuan.cli import main as cli_main

    dataset = SimpleNamespace(warmup_start=date(2024, 1, 3), evaluation_start=date(2024, 1, 3),
                              evaluation_end=date(2024, 1, 4), purpose="RESEARCH",
                              files={"bars": tmp_path / "bars.csv", "identity_events": tmp_path / "identity.csv",
                                     "corporate_actions": tmp_path / "actions.csv", "calendar": tmp_path / "calendar.csv"})
    monkeypatch.setattr(backtest, "load_research_dataset", lambda _: dataset)
    result = cli_main.main(["backtest", "--dataset", str(tmp_path), "--cash", "1000", "--diagnostic",
                            "--accounting-mode", "ledger_v2"])
    assert result == 1
    error = capsys.readouterr().err
    assert "BLOCKED" in error and "market_rules" in error and "fees" in error


def test_builder_blocks_unbound_upstream_manifests(tmp_path):
    """健康标志和一致的文件哈希不能代替上游快照清单。"""
    src = sources(tmp_path)
    src.pop("bars_manifest")
    src.pop("universe_manifest")
    with pytest.raises(ValueError, match="BLOCKED.*manifest"):
        build_dataset(output=tmp_path / "unbound", **src)
    assert not (tmp_path / "unbound").exists()


def test_builder_rejects_symlinked_source_before_publication(tmp_path):
    src = sources(tmp_path)
    alias = tmp_path / "linked-bars.csv"
    alias.symlink_to(src["evaluation_bars"])
    src["evaluation_bars"] = alias
    with pytest.raises(ValueError, match="符号链接"):
        build_dataset(output=tmp_path / "linked-dataset", **src)
    assert not (tmp_path / "linked-dataset").exists()


def test_builder_blocks_arbitrary_fixture_evidence(tmp_path):
    """任意文件不能充当有界窗口事件复核包。"""
    src = sources(tmp_path)
    evidence = tmp_path / "not-a-review-package.json"
    evidence.write_text("{}")
    with pytest.raises(ValueError, match="BLOCKED.*复核"):
        build_dataset(output=tmp_path / "fixture", **src,
                      compatibility_fixture=True, fixture_evidence=evidence)
    assert not (tmp_path / "fixture").exists()


def test_builder_verifies_separate_warmup_membership(tmp_path):
    """预热名单使用自己的快照清单，并记录实际核对的计数。"""
    src = sources(tmp_path)
    raw = tmp_path / "bars-snapshot" / "bars.csv"
    raw.write_text(src["evaluation_bars"].read_text().splitlines()[0] + "\n"
                   "2024-01-02,SH600000,9,9,9,9,9,100,900,True,False,False,fixture\n")
    warmup_dir = tmp_path / "warmup-snapshot"
    warmup_dir.mkdir()
    warmup = warmup_dir / "securities_by_date.csv"
    warmup.write_text("trade_date,symbol,pool_status\n2024-01-02,SH600000,STOCK_MEMBER\n")
    warmup_manifest = warmup_dir / "manifest.json"
    warmup_manifest.write_text(json.dumps({"snapshot_id": "warmup-synthetic", "date_range": {
        "start": "2024-01-02", "end": "2024-01-02"}, "files_sha256": {
        "securities_by_date.csv": hashlib.sha256(warmup.read_bytes()).hexdigest()}}))
    raw_sha = hashlib.sha256(raw.read_bytes()).hexdigest()
    src["bars_manifest"].write_text(json.dumps({"snapshot_id": "bars-synthetic", "file_sha256": {
        "bars.csv": raw_sha, "trading_calendar.csv": hashlib.sha256(src["calendar"].read_bytes()).hexdigest()}}))
    audit = json.loads(src["audit_quality"].read_text())
    audit["source_bars_sha256"] = raw_sha
    src["audit_quality"].write_text(json.dumps(audit))
    src.update(warmup_start="2024-01-02", raw_bars=raw, warmup_membership=warmup,
               warmup_universe_manifest=warmup_manifest)
    out = tmp_path / "with-warmup"
    build_dataset(output=out, **src)
    quality = json.loads((out / "quality.json").read_text())
    proof = quality["membership_verification"]["warmup"]
    assert proof["member_rows"] == proof["bar_rows"] == 1
    assert proof["unresolved"] == 0 and all(proof["checks"].values())
    assert proof["source_manifest_sha256"] == hashlib.sha256(warmup_manifest.read_bytes()).hexdigest()
    assert quality["warmup_membership_status"] == "VERIFIED"
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["files"]["warmup_membership"]["source_snapshot_id"] == "warmup-synthetic"
    assert manifest["files"]["warmup_membership"]["source_manifest_sha256"] == proof["source_manifest_sha256"]
    assert manifest["files"]["membership"]["source_snapshot_id"] == "universe-synthetic"
    assert manifest["files"]["membership"]["source_manifest_sha256"] == hashlib.sha256(src["universe_manifest"].read_bytes()).hexdigest()
    assert manifest["files"]["raw_bars"]["source_snapshot_id"] == "bars-synthetic"
    assert manifest["files"]["raw_bars"]["source_manifest_sha256"] == hashlib.sha256(src["bars_manifest"].read_bytes()).hexdigest()
    assert all("source" in entry for entry in manifest["files"].values())
    assert manifest["files"]["evaluation_bars"]["source"]["kind"] == "audit_artifact"
    assert manifest["files"]["calendar"]["source"]["kind"] == "snapshot"
    assert manifest["files"]["identity_events"]["source"]["kind"] == "repo_file"
    assert manifest["files"]["fees"]["source"]["kind"] == "not_provided"


def test_builder_rejects_mixed_provider_across_warmup_boundary(tmp_path):
    src = sources(tmp_path)
    raw = tmp_path / "bars-snapshot" / "bars.csv"
    raw.write_text(src["evaluation_bars"].read_text().splitlines()[0] + "\n"
                   "2024-01-02,SH600000,9,9,9,9,9,100,900,True,False,False,other-provider\n")
    warmup_dir = tmp_path / "warmup-snapshot"
    warmup_dir.mkdir()
    warmup = warmup_dir / "securities_by_date.csv"
    warmup.write_text("trade_date,symbol,pool_status\n2024-01-02,SH600000,STOCK_MEMBER\n")
    warmup_manifest = warmup_dir / "manifest.json"
    warmup_manifest.write_text(json.dumps({"snapshot_id": "warmup-synthetic", "date_range": {
        "start": "2024-01-02", "end": "2024-01-02"}, "files_sha256": {
        "securities_by_date.csv": hashlib.sha256(warmup.read_bytes()).hexdigest()}}))
    raw_sha = hashlib.sha256(raw.read_bytes()).hexdigest()
    bars_meta = json.loads(src["bars_manifest"].read_text())
    bars_meta["file_sha256"]["bars.csv"] = raw_sha
    src["bars_manifest"].write_text(json.dumps(bars_meta))
    audit = json.loads(src["audit_quality"].read_text())
    audit["source_bars_sha256"] = raw_sha
    src["audit_quality"].write_text(json.dumps(audit))
    src.update(warmup_start="2024-01-02", raw_bars=raw, warmup_membership=warmup,
               warmup_universe_manifest=warmup_manifest)
    with pytest.raises(ValueError, match="混用.*行情来源"):
        build_dataset(output=tmp_path / "mixed-provider", **src)


def test_builder_quality_includes_warmup_boundary_price_change(tmp_path):
    src = sources(tmp_path)
    raw = tmp_path / "bars-snapshot" / "bars.csv"
    raw.write_text(src["evaluation_bars"].read_text().splitlines()[0] + "\n"
                   "2024-01-02,SH600000,4,4,4,4,4,100,400,True,False,False,fixture\n")
    warmup_dir = tmp_path / "warmup-snapshot"
    warmup_dir.mkdir()
    warmup = warmup_dir / "securities_by_date.csv"
    warmup.write_text("trade_date,symbol,pool_status\n2024-01-02,SH600000,STOCK_MEMBER\n")
    warmup_manifest = warmup_dir / "manifest.json"
    warmup_manifest.write_text(json.dumps({"snapshot_id": "warmup-synthetic", "date_range": {
        "start": "2024-01-02", "end": "2024-01-02"}, "files_sha256": {
        "securities_by_date.csv": hashlib.sha256(warmup.read_bytes()).hexdigest()}}))
    raw_sha = hashlib.sha256(raw.read_bytes()).hexdigest()
    bars_meta = json.loads(src["bars_manifest"].read_text())
    bars_meta["file_sha256"]["bars.csv"] = raw_sha
    src["bars_manifest"].write_text(json.dumps(bars_meta))
    audit = json.loads(src["audit_quality"].read_text())
    audit["source_bars_sha256"] = raw_sha
    src["audit_quality"].write_text(json.dumps(audit))
    src.update(warmup_start="2024-01-02", raw_bars=raw, warmup_membership=warmup,
               warmup_universe_manifest=warmup_manifest)
    out = tmp_path / "boundary-quality"
    build_dataset(output=out, **src)
    quality = json.loads((out / "quality.json").read_text())
    assert quality["row_count"] == 3
    assert any("预热边界" in warning for warning in quality["warnings"])


def test_fixture_blocks_incorrect_review_scope_before_publication(tmp_path):
    """复核包的交易日和证券日计数不可用其他证据替代。"""
    src = sources(tmp_path)
    src.update(warmup_start="2024-01-03", start="2024-01-03", end="2024-01-04")
    rules, fees = tmp_path / "rules.csv", tmp_path / "fees.csv"
    rules.write_text("column\n")
    fees.write_text("column\n")
    evidence = tmp_path / "review-package-manifest.json"
    evidence.write_text(json.dumps({
        "classification": "RESEARCH_ONLY_LEDGER_V2_DIAGNOSTIC_NOT_FORMAL_BASELINE",
        "scope": {"evaluation_start": "2024-01-03", "evaluation_end": "2024-01-04",
                  "symbols": ["SH600000"], "open_sessions": 41, "security_day_rows": 168},
        "event_coverage": {"typed_accounting_action_events": 0, "empty_typed_table_reason": "synthetic test"},
        "four_input_files_sha256": {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in (
            ("identity-events-reviewed.csv", src["identity_events"]),
            ("corporate-actions-reviewed.csv", src["corporate_actions"]),
            ("market-rules-reviewed.csv", rules), ("fee-schedule-reviewed.csv", fees))},
        "frozen_inputs": {"bars_sha256": hashlib.sha256(src["evaluation_bars"].read_bytes()).hexdigest(),
                          "calendar_sha256": hashlib.sha256(src["calendar"].read_bytes()).hexdigest()},
    }))
    with pytest.raises(ValueError, match="BLOCKED.*复核"):
        build_dataset(output=tmp_path / "bad-review-scope", **src, compatibility_fixture=True,
                      fixture_evidence=evidence, market_rules=rules, fees=fees)
    assert not (tmp_path / "bad-review-scope").exists()


def test_fixture_builds_with_typed_review_and_derived_sources(tmp_path):
    """合成复核包覆盖四股 42 日，并为每个产物记录来源类型。"""
    symbols = ["SH600000", "SH600001", "SZ000001", "SZ000002"]
    first, last = date(2024, 10, 8), date(2024, 12, 4)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)
            if (first + timedelta(days=i)).weekday() < 5]
    bars = tmp_path / "bars.csv"
    bars.write_text("trade_date,symbol,open,high,low,close,adjusted_close,volume_shares,amount_cny,is_listed,is_suspended,is_st,data_source\n" +
                    "".join(f"{day},{sym},10,10,10,10,10,100,1000,True,False,False,synthetic\n" for day in days for sym in symbols))
    calendar = tmp_path / "calendar.csv"
    calendar.write_text("trade_date,is_open\n" + "".join(f"{day},True\n" for day in days))
    package_dir = tmp_path / "ledger-v2-first-cycle-reviewed-replay-20261130-v1"
    package_dir.mkdir()
    files = {}
    for name in ("identity-events-reviewed.csv", "corporate-actions-reviewed.csv", "fee-schedule-reviewed.csv"):
        files[name] = package_dir / name
        files[name].write_text("event_id\n")
    rules = package_dir / "market-rules-reviewed.csv"
    rules.write_text("symbol,board,valid_from,valid_to,is_listed,is_suspended,is_st,has_price_limit,price_limit_pct,buy_min_shares,buy_step_shares,sell_min_shares,sell_step_shares,source,source_sha256,review_status,reviewed_by,reviewed_at\n" +
                     "".join(f"{s},MAIN,2024-10-08,2024-12-04,true,false,false,true,0.1,100,100,100,100,synthetic,{'a' * 64},REVIEWED,test,2026-01-01\n" for s in symbols))
    files[rules.name] = rules
    evidence = package_dir / "review-package-manifest.json"
    evidence.write_text(json.dumps({"classification": "RESEARCH_ONLY_LEDGER_V2_DIAGNOSTIC_NOT_FORMAL_BASELINE",
        "scope": {"symbols": symbols, "evaluation_start": str(first), "evaluation_end": str(last),
                  "open_sessions": 42, "security_day_rows": 168},
        "event_coverage": {"typed_accounting_action_events": 0, "empty_typed_table_reason": "synthetic only"},
        "four_input_files_sha256": {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()},
        "frozen_inputs": {"bars_sha256": hashlib.sha256(bars.read_bytes()).hexdigest(),
                          "calendar_sha256": hashlib.sha256(calendar.read_bytes()).hexdigest()},
        "run": {"run_id": "chq-20261130T113853Z-68f617"}}))
    out = tmp_path / "dataset"
    build_dataset(output=out, evaluation_bars=bars, calendar=calendar,
                  identity_events=files["identity-events-reviewed.csv"], corporate_actions=files["corporate-actions-reviewed.csv"],
                  fees=files["fee-schedule-reviewed.csv"], market_rules=rules, fixture_evidence=evidence,
                  warmup_start=str(first), start=str(first), end=str(last),
                  compatibility_fixture=True)
    manifest = json.loads((out / "manifest.json").read_text())
    for role in ("identity_events", "corporate_actions", "market_rules", "fees", "evaluation_bars", "calendar", "fixture_evidence"):
        assert manifest["files"][role]["source"]["kind"] == "review_package"
        assert "snapshot_id" not in manifest["files"][role]
    for role in ("bars", "quality", "bar_phase"):
        assert manifest["files"][role]["source"]["kind"] == "derived"
        assert isinstance(manifest["files"][role]["source"]["generator_dirty"], bool)
    assert manifest["files"]["quality"]["source"]["parents"]["market_rules"] == hashlib.sha256(rules.read_bytes()).hexdigest()
    assert load_research_dataset(out).purpose == "COMPATIBILITY_FIXTURE"


def test_dataset_build_cli_does_not_require_synthetic_snapshot_id(tmp_path, monkeypatch):
    from cehuan.cli import dataset as dataset_cli
    from cehuan.cli import main as cli_main

    builder = Mock(return_value=tmp_path / "output")
    monkeypatch.setattr(dataset_cli, "build_dataset", builder)
    result = cli_main.main(["dataset-build", "--output", str(tmp_path / "output"), "--evaluation-bars", "bars.csv",
        "--calendar", "calendar.csv", "--identity-events", "identity.csv", "--corporate-actions", "actions.csv",
        "--warmup-start", "2024-10-08", "--start", "2024-10-08", "--end", "2024-12-04",
        "--compatibility-fixture", "--fixture-evidence", "review-package-manifest.json"])
    assert result == 0
    assert builder.call_args.kwargs["snapshot_id"] is None
