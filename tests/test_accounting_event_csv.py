"""策环测试模块：验证公司行动 CSV 的字段解析、来源哈希、审核状态和事件日期约束。 测试均应使用受控夹具，不访问真实券商；涉及网络的分支由测试替身隔离。"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from cehuan.data.accounting_event_csv import (
    ACCOUNTING_EVENT_CSV_COLUMNS,
    read_accounting_event_csv,
    require_formal_accounting_event_evidence,
)


def _event_row(archive: Path) -> dict[str, str]:
    """私有测试辅助函数，用于事件行。 参数：`archive`：归档场景输入。 返回：dict[str, str]，供调用处构造夹具或断言复用。"""
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    return {
        "event_id": "div-001", "event_type": "CASH_DIVIDEND", "known_at_utc": "2025-01-02T07:00:00+00:00",
        "symbol": "SH600000", "record_date": "2025-01-02", "ex_date": "2025-01-03",
        "payable_date": "2025-01-06", "gross_per_share_cny": "0.1", "old_symbol": "", "new_symbol": "",
        "effective_date": "", "security_identity": "", "share_ratio": "", "tax_cny": "0.02",
        "source_id": "notice-001", "source_url": "https://example.com/notice/1", "source_sha256": digest,
        "source_title": "Synthetic dividend notice", "source_page_reference": "p. 1",
        "source_archive_file": archive.name, "review_status": "REVIEWED", "reviewed_by": "test reviewer",
        "reviewed_at": "2026-11-03",
        "tax_treatment": "", "payment_withholding_per_share_cny": "",
    }


def test_accounting_event_csv_binds_each_event_to_archived_source_bytes(tmp_path):
    """验证账务事件CSV绑定每项事件到已归档来源字节。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    archive = tmp_path / "notice.pdf"
    archive.write_bytes(b"synthetic source bytes")
    event_csv = tmp_path / "events.csv"
    pd.DataFrame([_event_row(archive)], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)

    bundle = read_accounting_event_csv(event_csv)

    assert len(bundle.events) == 1
    assert bundle.events[0].event_id == "div-001"
    assert bundle.dividend_tax_cny_by_event["div-001"] == Decimal("0.02")
    assert bundle.dividend_tax_treatment_by_event == {}
    assert bundle.dividend_payment_withholding_per_share_cny_by_event == {}
    assert bundle.source_audit.iloc[0]["event_id"] == "div-001"
    assert bundle.source_audit.iloc[0]["source_hash_matches"]
    assert len(bundle.source_csv_sha256) == 64


def test_accounting_event_csv_rejects_source_hash_mismatch(tmp_path):
    """验证账务事件CSV拒绝来源哈希不符。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    archive = tmp_path / "notice.pdf"
    archive.write_bytes(b"original")
    row = _event_row(archive)
    archive.write_bytes(b"changed after registration")
    event_csv = tmp_path / "events.csv"
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)

    with pytest.raises(ValueError, match="事件键与来源原件 SHA-256 不匹配"):
        read_accounting_event_csv(event_csv)


def test_accounting_event_csv_rejects_rewritten_declared_source_hash(tmp_path):
    """拒绝事件 CSV 中被改写的来源哈希，即使归档文件本身未变化。"""
    archive = tmp_path / "notice.pdf"
    archive.write_bytes(b"original")
    row = _event_row(archive)
    row["source_sha256"] = "0" * 64
    event_csv = tmp_path / "events.csv"
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)

    with pytest.raises(ValueError, match="事件键与来源原件 SHA-256 不匹配"):
        read_accounting_event_csv(event_csv)


def test_accounting_event_csv_rejects_unreviewed_source(tmp_path):
    """验证账务事件CSV拒绝未复核来源。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    archive = tmp_path / "notice.pdf"
    archive.write_bytes(b"source")
    row = _event_row(archive)
    row["review_status"] = "PENDING"
    event_csv = tmp_path / "events.csv"
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)

    with pytest.raises(ValueError, match="必须为 REVIEWED"):
        read_accounting_event_csv(event_csv)


def test_legacy_event_csv_remains_readable_but_formal_evidence_is_unverified(tmp_path):
    """旧事件 CSV 可读取，但旧 review_status 不能满足正式证据门槛。"""
    archive = tmp_path / "notice.pdf"
    archive.write_bytes(b"legacy source")
    row = _event_row(archive)
    legacy_columns = [
        column for column in ACCOUNTING_EVENT_CSV_COLUMNS
        if column not in {"review_basis", "review_evidence_reference", "time_evidence_basis", "time_evidence_reference"}
    ]
    event_csv = tmp_path / "legacy-events.csv"
    pd.DataFrame([row], columns=legacy_columns).to_csv(event_csv, index=False)

    bundle = read_accounting_event_csv(event_csv)

    assert len(bundle.events) == 1
    audit = bundle.source_audit.iloc[0]
    assert audit["review_status"] == "REVIEWED"
    assert audit["review_basis"] == "UNVERIFIED_LEGACY"
    assert audit["time_evidence_basis"] == "UNVERIFIED_LEGACY"
    assert not audit["formal_evidence_declaration_complete"]
    with pytest.raises(ValueError, match="未满足正式证据要求"):
        require_formal_accounting_event_evidence(bundle)


@pytest.mark.parametrize(
    ("review_basis", "time_basis"),
    [
        ("FIELD_TRANSCRIPTION_REVIEW", "VERIFIED_PUBLICATION_TIMESTAMP"),
        ("HUMAN_SOURCE_SIGNOFF", "ANNOUNCEMENT_DATE_UPPER_BOUND"),
        ("HUMAN_SOURCE_SIGNOFF", "UNKNOWN"),
    ],
)
def test_transcription_or_time_proxy_never_meets_formal_event_evidence(
    tmp_path, review_basis, time_basis,
):
    """字段转录核对与公告日时间上界不能替代正式证据要求。"""
    archive = tmp_path / "notice.pdf"
    archive.write_bytes(b"dated source")
    row = _event_row(archive)
    row.update({
        "review_basis": review_basis,
        "review_evidence_reference": "synthetic review reference",
        "time_evidence_basis": time_basis,
        "time_evidence_reference": "synthetic time reference",
    })
    event_csv = tmp_path / "events.csv"
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)

    bundle = read_accounting_event_csv(event_csv)

    assert not bundle.formal_evidence_declaration_complete
    with pytest.raises(ValueError, match="未满足正式证据要求"):
        require_formal_accounting_event_evidence(bundle)


def test_human_review_and_verified_publication_time_are_independent_evidence_axes(tmp_path):
    """人工来源签认与已证实发布时间必须分别登记。"""
    archive = tmp_path / "notice.pdf"
    archive.write_bytes(b"fully evidenced source")
    row = _event_row(archive)
    row.update({
        "review_basis": "HUMAN_SOURCE_SIGNOFF",
        "review_evidence_reference": "review-record-001",
        "time_evidence_basis": "VERIFIED_PUBLICATION_TIMESTAMP",
        "time_evidence_reference": "publisher-time-record-001",
    })
    event_csv = tmp_path / "events.csv"
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)

    bundle = read_accounting_event_csv(event_csv)

    assert bundle.formal_evidence_declaration_complete
    require_formal_accounting_event_evidence(bundle)


def test_accounting_event_csv_reads_share_distribution_and_requires_all_event_dates(tmp_path):
    """验证账务事件CSV读取股份送转与要求全部事件日期。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    archive = tmp_path / "distribution-notice.pdf"
    archive.write_bytes(b"synthetic distribution source bytes")
    row = _event_row(archive)
    row.update({
        "event_id": "dist-001",
        "event_type": "SHARE_DISTRIBUTION",
        "symbol": "SH600000",
        "record_date": "2025-01-02",
        "effective_date": "2025-01-03",
        "registration_date": "2025-01-06",
        "tradable_date": "2025-01-07",
        "share_ratio": "0.3",
        "fractional_share_method": "ACCOUNT_RESULT_REQUIRED",
        "ex_date": "",
        "payable_date": "",
        "gross_per_share_cny": "",
        "old_symbol": "",
        "new_symbol": "",
        "security_identity": "",
        "tax_cny": "",
    })
    event_csv = tmp_path / "events.csv"
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)

    bundle = read_accounting_event_csv(event_csv)

    event = bundle.events[0]
    assert event.event_id == "dist-001"
    assert event.registration_date.isoformat() == "2025-01-06"
    assert event.tradable_date.isoformat() == "2025-01-07"
    assert event.shares_per_old_share == Decimal("0.3")

    row["registration_date"] = ""
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)
    with pytest.raises(ValueError, match="缺少 registration_date"):
        read_accounting_event_csv(event_csv)


def test_accounting_event_csv_reads_deferred_dividend_payment_withholding_policy(tmp_path):
    """验证账务事件CSV读取递延分红发放预扣政策。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    archive = tmp_path / "notice.pdf"
    archive.write_bytes(b"synthetic source")
    row = _event_row(archive)
    row.update({
        "tax_cny": "",
        "tax_treatment": "DEFERRED_BY_HOLDING_PERIOD",
        "payment_withholding_per_share_cny": "0",
    })
    event_csv = tmp_path / "events.csv"
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)

    bundle = read_accounting_event_csv(event_csv)

    assert bundle.dividend_tax_cny_by_event["div-001"] is None
    assert bundle.dividend_tax_treatment_by_event["div-001"] == "DEFERRED_BY_HOLDING_PERIOD"
    assert bundle.dividend_payment_withholding_per_share_cny_by_event["div-001"] == Decimal("0")

    row["tax_cny"] = "0.02"
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)
    with pytest.raises(ValueError, match="要求 tax_cny 留空"):
        read_accounting_event_csv(event_csv)


def test_accounting_event_csv_reads_rights_offering_and_frozen_disposition(tmp_path):
    """验证账务事件CSV读取配股权利配股与冻结处理方式。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    archive = tmp_path / "rights-notice.pdf"
    archive.write_bytes(b"synthetic rights notice")
    row = _event_row(archive)
    row.update({
        "event_id": "rights-001",
        "event_type": "RIGHTS_OFFERING",
        "symbol": "SH600000",
        "record_date": "2025-01-02",
        "registration_date": "2025-01-08",
        "tradable_date": "2025-01-10",
        "share_ratio": "0.2",
        "subscription_start_date": "2025-01-03",
        "subscription_end_date": "2025-01-06",
        "subscription_price_cny": "5.00",
        "decision_policy": "SUBSCRIBE",
        "decision_date": "2025-01-03",
        "subscription_fee_cny": "0.25",
        "allocated_rights_shares": "",
        "allocation_evidence": "",
        "ex_date": "",
        "payable_date": "",
        "gross_per_share_cny": "",
        "old_symbol": "",
        "new_symbol": "",
        "effective_date": "",
        "security_identity": "",
        "fractional_share_method": "",
        "tax_cny": "",
        "tax_treatment": "",
        "payment_withholding_per_share_cny": "",
    })
    event_csv = tmp_path / "events.csv"
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)

    bundle = read_accounting_event_csv(event_csv)

    event = bundle.events[0]
    assert event.event_id == "rights-001"
    assert event.registration_date.isoformat() == "2025-01-08"
    assert event.tradable_date.isoformat() == "2025-01-10"
    assert event.rights_per_old_share == Decimal("0.2")
    decision = bundle.rights_offering_decisions_by_event["rights-001"]
    assert decision.disposition == "SUBSCRIBE"
    assert decision.decision_date.isoformat() == "2025-01-03"
    assert decision.subscription_fee_cny == Decimal("0.25")

    row["subscription_fee_cny"] = ""
    pd.DataFrame([row], columns=ACCOUNTING_EVENT_CSV_COLUMNS).to_csv(event_csv, index=False)
    with pytest.raises(ValueError, match="必须提供 decision_date 和已明确的 subscription_fee_cny"):
        read_accounting_event_csv(event_csv)
