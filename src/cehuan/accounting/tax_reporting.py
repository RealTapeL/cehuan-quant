"""生成分红税务状态的研究报告摘要。"""

from __future__ import annotations

from typing import Any

import pandas as pd

from cehuan.accounting.ledger import PortfolioLedger


def build_dividend_tax_review(curve: pd.DataFrame, ledger: PortfolioLedger | None) -> dict[str, Any]:
    """从期末估值曲线和账本生成未决分红税摘要。

    摘要只说明账本当前记录的状态，不估算未知税款。没有 ledger 时状态为
    `NOT_APPLICABLE`；账本仍有未核实批次时，明确报告 NAV 未扣除未来税款。
    """
    valuation_tax_scope = (
        str(curve["valuation_tax_scope"].iloc[-1])
        if "valuation_tax_scope" in curve else "NOT_APPLICABLE"
    )
    tax_records = ledger.dividend_tax_records if ledger is not None else ()
    unresolved_records = [
        record for record in tax_records
        if record.tax_status not in {"FINAL_TAX_MODELED", "RECONCILED"}
    ]
    return {
        "status": (
            "UNRESOLVED_FUTURE_DIVIDEND_TAX" if unresolved_records
            else "NO_UNRESOLVED_DIVIDEND_TAX" if ledger is not None
            else "NOT_APPLICABLE"
        ),
        "valuation_tax_scope": valuation_tax_scope,
        "nav_includes_unresolved_future_tax": False if unresolved_records else None,
        "unresolved_record_count": len(unresolved_records),
        "unresolved_records": [
            {
                "event_id": record.event_id,
                "symbol": record.symbol,
                "lot_id": record.lot_id,
                "acquired_on": record.acquired_on.isoformat(),
                "entitled_shares": record.entitled_shares,
                "remaining_shares": record.remaining_shares,
                "sold_shares": record.sold_shares,
                "gross_dividend_cny": str(record.gross_dividend_cny),
                "payment_withheld_tax_cny": (
                    None if record.payment_withheld_tax_cny is None else str(record.payment_withheld_tax_cny)
                ),
                "payment_withholding_is_account_evidence": record.payment_withholding_is_account_evidence,
                "tax_treatment": record.tax_treatment,
                "tax_status": record.tax_status,
                "account_evidence_id": record.account_evidence_id,
                "account_evidence_sha256": record.account_evidence_sha256,
            }
            for record in unresolved_records
        ],
        "interpretation": (
            "NAV 使用已到账现金/已知发放日预扣口径；未核实的未来分红税不从 NAV 扣除。"
            "发放日预扣为零不代表后续转让税款为零。"
            if unresolved_records else "当前回测末日没有未决分红税批次。"
        ),
    }
