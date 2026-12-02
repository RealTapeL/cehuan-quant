"""将经人工复核的公司行动 CSV 转为账本事件。

适配范围限于当前账本已支持的分红、1:1 代码变更、送转和配股事件；逐行校验
事件键、来源原件哈希和审核信息。哈希只证明字节匹配，不证明公告解读正确。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import hashlib
from io import BytesIO
from pathlib import Path

import pandas as pd

from cehuan.accounting.events import (
    ActionSource, CashDividendEvent, CodeChangeEvent, RightsOfferingDecision,
    RightsOfferingEvent, ShareDistributionEvent,
)
from cehuan.accounting.models import decimal_value


ACCOUNTING_EVENT_CSV_COLUMNS = [
    "event_id", "event_type", "known_at_utc", "symbol", "record_date", "ex_date",
    "payable_date", "gross_per_share_cny", "old_symbol", "new_symbol", "effective_date",
    "registration_date", "tradable_date", "security_identity", "share_ratio",
    "fractional_share_method", "tax_cny", "source_id", "source_url",
    "source_sha256", "source_title", "source_page_reference", "source_archive_file",
    "review_status", "reviewed_by", "reviewed_at", "tax_treatment",
    "payment_withholding_per_share_cny",
    "subscription_start_date", "subscription_end_date", "subscription_price_cny",
    "decision_policy", "decision_date", "subscription_fee_cny", "allocated_rights_shares",
    "allocation_evidence",
    "review_basis", "review_evidence_reference", "time_evidence_basis", "time_evidence_reference",
]
OPTIONAL_COMPATIBILITY_COLUMNS = (
    "tax_treatment", "payment_withholding_per_share_cny", "subscription_start_date",
    "subscription_end_date", "subscription_price_cny", "decision_policy", "decision_date",
    "subscription_fee_cny", "allocated_rights_shares", "allocation_evidence",
    "review_basis", "review_evidence_reference", "time_evidence_basis", "time_evidence_reference",
)
ACCOUNTING_EVENT_TYPES = {"CASH_DIVIDEND", "CODE_CHANGE_1_TO_1", "SHARE_DISTRIBUTION", "RIGHTS_OFFERING"}
SOURCE_REVIEW_COLUMNS = (
    "source_id", "source_url", "source_sha256", "source_title", "source_page_reference",
    "source_archive_file", "review_status", "reviewed_by", "reviewed_at",
)


@dataclass(frozen=True)
class AccountingEventBundle:
    """一次事件 CSV 解析得到的不可变输入集合。

    ``events`` 是类型化事件，税额与配股决策映射供账本调度读取，
    ``source_audit`` 记录来源核验，``source_csv_sha256`` 绑定输入 CSV 字节。
    """

    events: tuple[CashDividendEvent | CodeChangeEvent | ShareDistributionEvent | RightsOfferingEvent, ...]
    dividend_tax_cny_by_event: dict[str, Decimal | None]
    dividend_tax_treatment_by_event: dict[str, str]
    dividend_payment_withholding_per_share_cny_by_event: dict[str, Decimal]
    rights_offering_decisions_by_event: dict[str, RightsOfferingDecision]
    source_audit: pd.DataFrame
    source_csv_sha256: str

    @property
    def formal_evidence_declaration_complete(self) -> bool:
        """仅当每条事件均登记人工来源签认及已证实发布时间依据时返回 True。

        该属性核验输入中登记的证据等级和引用，不验证审核人身份或引用材料内容；
        正式回测当前仍由 CLI 单独禁止传入账务事件 CSV。
        """
        return bool(
            not self.source_audit.empty
            and self.source_audit["formal_evidence_declaration_complete"].astype(bool).all()
        )


def require_formal_accounting_event_evidence(bundle: AccountingEventBundle) -> None:
    """拒绝证据等级不足的事件包用于正式路径。

    参数：``bundle`` 为解析后的账务事件集合。
    返回：全部事件达到登记的正式证据等级时返回 None。
    异常：任一事件为旧格式、仅字段转录复核、仅公告日期时间上界或时点未知时抛出 ValueError。
    """
    if not bundle.formal_evidence_declaration_complete:
        unready = []
        if not bundle.source_audit.empty:
            unready = bundle.source_audit.loc[
                ~bundle.source_audit["formal_evidence_declaration_complete"].astype(bool), "event_id"
            ].astype(str).tolist()
        raise ValueError(
            "公司行动事件未满足正式证据要求；需人工来源签认和已证实发布时间证据："
            + (", ".join(unready) if unready else "无事件或缺少证据审计")
        )


def _text(value: object) -> str:
    """把缺值规整为空字符串，其他来源字段去除首尾空白。"""
    return "" if pd.isna(value) else str(value).strip()


def read_accounting_event_csv(path: str | Path) -> AccountingEventBundle:
    """读取支持的公司行动事件并核验每行对应的原件。

    ``path`` 为事件 CSV。返回类型化事件、税务/配股处理映射、来源审计表和
    CSV 哈希。缺列、重复事件键、未知事件类型、未审核来源、原件缺失或
    SHA-256 不符时抛出异常；不判断公告解释是否正确，也不推断账户实际结果。
    """
    source_path = Path(path).expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"公司行动事件 CSV 不存在：{source_path}")
    raw_bytes = source_path.read_bytes()
    frame = pd.read_csv(BytesIO(raw_bytes), dtype=str, keep_default_na=False)
    for column in OPTIONAL_COMPATIBILITY_COLUMNS:
        if column not in frame:
            frame[column] = ""
    missing = sorted(set(ACCOUNTING_EVENT_CSV_COLUMNS).difference(frame.columns))
    if missing:
        raise ValueError("公司行动事件 CSV 缺少字段：" + ", ".join(missing))
    frame = frame[ACCOUNTING_EVENT_CSV_COLUMNS].copy()
    for column in frame.columns:
        frame[column] = frame[column].map(_text)
    if frame.empty:
        return AccountingEventBundle((), {}, {}, {}, {}, pd.DataFrame(columns=[
            "event_id", "event_type", "source_id", "source_archive_file",
            "declared_sha256", "observed_sha256", "review_status", "reviewed_by", "reviewed_at",
            "review_basis", "review_evidence_reference", "time_evidence_basis",
            "time_evidence_reference", "formal_evidence_declaration_complete",
        ]), hashlib.sha256(raw_bytes).hexdigest())
    if frame["event_id"].eq("").any():
        raise ValueError("公司行动事件 event_id 不能为空")
    duplicate_ids = sorted(frame.loc[frame["event_id"].duplicated(keep=False), "event_id"].unique())
    if duplicate_ids:
        raise ValueError("公司行动事件 event_id 必须唯一：" + ", ".join(duplicate_ids))
    unknown_types = sorted(set(frame["event_type"]).difference(ACCOUNTING_EVENT_TYPES))
    if unknown_types:
        raise ValueError(
            "当前 CSV 适配器只支持 CASH_DIVIDEND/CODE_CHANGE_1_TO_1/SHARE_DISTRIBUTION/RIGHTS_OFFERING："
            + ", ".join(unknown_types)
        )

    events: list[CashDividendEvent | CodeChangeEvent | ShareDistributionEvent | RightsOfferingEvent] = []
    taxes: dict[str, Decimal | None] = {}
    treatments: dict[str, str] = {}
    payment_withholdings: dict[str, Decimal] = {}
    rights_decisions: dict[str, RightsOfferingDecision] = {}
    audits: list[dict[str, object]] = []
    for row in frame.to_dict(orient="records"):
        event_id = row["event_id"]
        # 旧输入仍可用于研究诊断，但不能从历史 review_status 推导证据等级。
        review_basis = row["review_basis"].upper() or "UNVERIFIED_LEGACY"
        time_evidence_basis = row["time_evidence_basis"].upper() or "UNVERIFIED_LEGACY"
        allowed_review_bases = {"FIELD_TRANSCRIPTION_REVIEW", "HUMAN_SOURCE_SIGNOFF", "UNVERIFIED_LEGACY"}
        allowed_time_bases = {
            "ANNOUNCEMENT_DATE_UPPER_BOUND", "VERIFIED_PUBLICATION_TIMESTAMP", "UNKNOWN", "UNVERIFIED_LEGACY",
        }
        if review_basis not in allowed_review_bases:
            raise ValueError(f"{event_id} 的 review_basis 未知：{review_basis}")
        if time_evidence_basis not in allowed_time_bases:
            raise ValueError(f"{event_id} 的 time_evidence_basis 未知：{time_evidence_basis}")
        review_reference = row["review_evidence_reference"]
        time_reference = row["time_evidence_reference"]
        if review_basis == "HUMAN_SOURCE_SIGNOFF" and not review_reference:
            raise ValueError(f"{event_id} HUMAN_SOURCE_SIGNOFF 必须提供 review_evidence_reference")
        if time_evidence_basis == "VERIFIED_PUBLICATION_TIMESTAMP" and not time_reference:
            raise ValueError(f"{event_id} 已证实发布时间必须提供 time_evidence_reference")
        missing_source = [column for column in SOURCE_REVIEW_COLUMNS if not row[column]]
        if missing_source:
            raise ValueError(f"{event_id} 缺少来源/复核字段：" + ", ".join(missing_source))
        if row["review_status"] != "REVIEWED":
            raise ValueError(f"{event_id} 来源复核状态必须为 REVIEWED")

        archive_path = Path(row["source_archive_file"]).expanduser()
        if not archive_path.is_absolute():
            archive_path = source_path.parent / archive_path
        archive_path = archive_path.resolve()
        if not archive_path.is_file():
            raise FileNotFoundError(f"{event_id} 来源原件不存在：{archive_path}")
        observed_sha256 = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        declared_sha256 = row["source_sha256"].lower()
        if observed_sha256 != declared_sha256:
            raise ValueError(
                f"{event_id} 的事件键与来源原件 SHA-256 不匹配："
                f"declared={declared_sha256}, observed={observed_sha256}"
            )
        action_source = ActionSource(
            source_id=row["source_id"],
            url=row["source_url"],
            sha256=declared_sha256,
            title=row["source_title"],
            page_reference=row["source_page_reference"],
            reviewed_by=row["reviewed_by"],
            reviewed_at=row["reviewed_at"],
        )
        if row["event_type"] == "CASH_DIVIDEND":
            if any(row[column] for column in (
                "old_symbol", "new_symbol", "effective_date", "registration_date", "tradable_date",
                "security_identity", "share_ratio", "fractional_share_method",
                "subscription_start_date", "subscription_end_date", "subscription_price_cny",
                "decision_policy", "decision_date", "subscription_fee_cny", "allocated_rights_shares",
                "allocation_evidence",
            )):
                raise ValueError(f"{event_id} 分红行包含代码变更专属字段")
            for column in ("symbol", "record_date", "ex_date", "payable_date", "gross_per_share_cny"):
                if not row[column]:
                    raise ValueError(f"{event_id} 分红行缺少 {column}")
            event = CashDividendEvent(
                event_id=event_id,
                symbol=row["symbol"],
                record_date=row["record_date"],
                ex_date=row["ex_date"],
                payable_date=row["payable_date"],
                gross_per_share_cny=Decimal(row["gross_per_share_cny"]),
                known_at_utc=row["known_at_utc"],
                source=action_source,
            )
            taxes[event_id] = (
                None if not row["tax_cny"]
                else decimal_value(row["tax_cny"], f"{event_id}.tax_cny", nonnegative=True)
            )
            treatment = row["tax_treatment"].upper()
            payment_withholding = row["payment_withholding_per_share_cny"]
            if treatment and treatment not in {
                "FINAL_TAX_KNOWN", "DEFERRED_BY_HOLDING_PERIOD", "ACCOUNT_EVIDENCE_REQUIRED",
            }:
                raise ValueError(f"{event_id} 的 tax_treatment 未知：{treatment}")
            if treatment == "FINAL_TAX_KNOWN" and taxes[event_id] is None:
                raise ValueError(f"{event_id} FINAL_TAX_KNOWN 必须提供 tax_cny")
            if treatment == "DEFERRED_BY_HOLDING_PERIOD":
                if taxes[event_id] is not None or not payment_withholding:
                    raise ValueError(
                        f"{event_id} DEFERRED_BY_HOLDING_PERIOD 要求 tax_cny 留空并提供发放日每股预扣金额"
                    )
                payment_withholdings[event_id] = decimal_value(
                    payment_withholding, f"{event_id}.payment_withholding_per_share_cny", nonnegative=True
                )
            elif payment_withholding:
                raise ValueError(
                    f"{event_id} 只有 DEFERRED_BY_HOLDING_PERIOD 可以提供发放日每股预扣金额"
                )
            if treatment == "ACCOUNT_EVIDENCE_REQUIRED" and taxes[event_id] is not None:
                raise ValueError(f"{event_id} ACCOUNT_EVIDENCE_REQUIRED 不能同时提供最终 tax_cny")
            if treatment:
                treatments[event_id] = treatment
        elif row["event_type"] == "CODE_CHANGE_1_TO_1":
            if any(row[column] for column in (
                "symbol", "record_date", "ex_date", "payable_date", "gross_per_share_cny", "tax_cny",
                "tax_treatment", "payment_withholding_per_share_cny",
                "subscription_start_date", "subscription_end_date", "subscription_price_cny",
                "decision_policy", "decision_date", "subscription_fee_cny", "allocated_rights_shares",
                "allocation_evidence",
            )):
                raise ValueError(f"{event_id} 代码变更行包含非代码变更字段")
            for column in ("old_symbol", "new_symbol", "effective_date", "security_identity", "share_ratio"):
                if not row[column]:
                    raise ValueError(f"{event_id} 代码变更行缺少 {column}")
            if any(row[column] for column in ("registration_date", "tradable_date", "fractional_share_method")):
                raise ValueError(f"{event_id} 代码变更行包含送转专属字段")
            event = CodeChangeEvent(
                event_id=event_id,
                old_symbol=row["old_symbol"],
                new_symbol=row["new_symbol"],
                effective_date=row["effective_date"],
                security_identity=row["security_identity"],
                share_ratio=Decimal(row["share_ratio"]),
                known_at_utc=row["known_at_utc"],
                source=action_source,
            )
        elif row["event_type"] == "SHARE_DISTRIBUTION":
            if any(row[column] for column in (
                "ex_date", "payable_date", "gross_per_share_cny", "old_symbol", "new_symbol",
                "security_identity", "tax_cny",
                "tax_treatment", "payment_withholding_per_share_cny",
                "subscription_start_date", "subscription_end_date", "subscription_price_cny",
                "decision_policy", "decision_date", "subscription_fee_cny", "allocated_rights_shares",
                "allocation_evidence",
            )):
                raise ValueError(f"{event_id} 送转行包含分红或代码变更专属字段")
            for column in (
                "symbol", "record_date", "effective_date", "registration_date", "tradable_date",
                "share_ratio", "fractional_share_method",
            ):
                if not row[column]:
                    raise ValueError(f"{event_id} 送转行缺少 {column}")
            event = ShareDistributionEvent(
                event_id=event_id,
                symbol=row["symbol"],
                record_date=row["record_date"],
                effective_date=row["effective_date"],
                registration_date=row["registration_date"],
                tradable_date=row["tradable_date"],
                shares_per_old_share=Decimal(row["share_ratio"]),
                fractional_share_method=row["fractional_share_method"],
                known_at_utc=row["known_at_utc"],
                source=action_source,
            )
        else:
            if any(row[column] for column in (
                "ex_date", "payable_date", "gross_per_share_cny", "old_symbol", "new_symbol",
                "effective_date", "security_identity", "fractional_share_method", "tax_cny",
                "tax_treatment", "payment_withholding_per_share_cny",
            )):
                raise ValueError(f"{event_id} 配股行包含分红、送转或代码变更专属字段")
            for column in (
                "symbol", "record_date", "subscription_start_date", "subscription_end_date",
                "registration_date", "tradable_date", "share_ratio", "subscription_price_cny",
            ):
                if not row[column]:
                    raise ValueError(f"{event_id} 配股行缺少 {column}")
            event = RightsOfferingEvent(
                event_id=event_id,
                symbol=row["symbol"],
                record_date=row["record_date"],
                subscription_start_date=row["subscription_start_date"],
                subscription_end_date=row["subscription_end_date"],
                registration_date=row["registration_date"],
                tradable_date=row["tradable_date"],
                rights_per_old_share=Decimal(row["share_ratio"]),
                subscription_price_cny=Decimal(row["subscription_price_cny"]),
                known_at_utc=row["known_at_utc"],
                source=action_source,
            )
            policy = row["decision_policy"].upper()
            if policy:
                if policy not in {"SUBSCRIBE", "DECLINE", "MANUAL_REVIEW"}:
                    raise ValueError(f"{event_id} decision_policy 未知：{policy}")
                rights_decisions[event_id] = RightsOfferingDecision(
                    event_id=event_id,
                    disposition=policy,
                    decision_date=row["decision_date"] or None,
                    subscription_fee_cny=(Decimal(row["subscription_fee_cny"]) if row["subscription_fee_cny"] else None),
                    allocated_rights_shares=(int(row["allocated_rights_shares"]) if row["allocated_rights_shares"] else None),
                    allocation_evidence=row["allocation_evidence"] or None,
                )
            elif any(row[column] for column in (
                "decision_date", "subscription_fee_cny", "allocated_rights_shares", "allocation_evidence",
            )):
                raise ValueError(f"{event_id} 配股决策字段有值但 decision_policy 为空")
        events.append(event)
        audits.append({
            "event_id": event_id,
            "event_type": row["event_type"],
            "source_id": action_source.source_id,
            "source_url": action_source.url,
            "source_archive_file": str(archive_path),
            "declared_sha256": declared_sha256,
            "observed_sha256": observed_sha256,
            "source_hash_matches": True,
            "review_status": row["review_status"],
            "reviewed_by": action_source.reviewed_by,
            "reviewed_at": action_source.reviewed_at.isoformat(),
            "review_basis": review_basis,
            "review_evidence_reference": review_reference or None,
            "time_evidence_basis": time_evidence_basis,
            "time_evidence_reference": time_reference or None,
            "formal_evidence_declaration_complete": (
                review_basis == "HUMAN_SOURCE_SIGNOFF"
                and bool(review_reference)
                and time_evidence_basis == "VERIFIED_PUBLICATION_TIMESTAMP"
                and bool(time_reference)
            ),
        })

    return AccountingEventBundle(
        events=tuple(events),
        dividend_tax_cny_by_event=taxes,
        dividend_tax_treatment_by_event=treatments,
        dividend_payment_withholding_per_share_cny_by_event=payment_withholdings,
        rights_offering_decisions_by_event=rights_decisions,
        source_audit=pd.DataFrame(audits),
        source_csv_sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )
