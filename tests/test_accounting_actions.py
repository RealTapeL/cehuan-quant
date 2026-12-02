"""策环测试模块：验证分红、送转、配股、换股和退市等公司行动的账本状态、时间顺序及未决阻断。 测试均应使用受控夹具，不访问真实券商；涉及网络的分支由测试替身隔离。"""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from cehuan.accounting import (
    ActionSource,
    CashDividendEvent,
    CodeChangeEvent,
    DelistingEvent,
    PortfolioLedger,
    PriceMark,
    RightsOfferingEvent,
    ShareDistributionEvent,
    ShareSwapMergerEvent,
    TradeFill,
    PositionLot,
)


def _source() -> ActionSource:
    """私有测试辅助函数，用于来源。 返回：ActionSource，供调用处构造夹具或断言复用。"""
    return ActionSource(
        source_id="synthetic-notice-1",
        url="https://example.invalid/notice.pdf",
        sha256="a" * 64,
        title="Synthetic corporate action notice",
        page_reference="p.1",
        reviewed_by="synthetic reviewer",
        reviewed_at="2026-11-02",
    )


def _lot(lot_id: str = "lot-1", *, shares: int = 100, basis: str = "1000") -> PositionLot:
    """私有测试辅助函数，用于批次。 参数：`lot_id`：批次编号场景输入；`shares`：股份场景输入；`basis`：口径场景输入。 返回：PositionLot，供调用处构造夹具或断言复用。"""
    return PositionLot(
        lot_id=lot_id,
        symbol="SH600000",
        total_shares=shares,
        sellable_shares=shares,
        cost_basis_cny=Decimal(basis),
        acquired_on=date(2026, 1, 5),
        sellable_from=date(2026, 1, 5),
    )


def _price(price: str, day: str) -> PriceMark:
    """私有测试辅助函数，用于价格。 参数：`price`：价格场景输入；`day`：日场景输入。 返回：PriceMark，供调用处构造夹具或断言复用。"""
    return PriceMark(Decimal(price), date.fromisoformat(day), "synthetic fixture", 0)


def _dividend() -> CashDividendEvent:
    """私有测试辅助函数，用于分红。 返回：CashDividendEvent，供调用处构造夹具或断言复用。"""
    return CashDividendEvent(
        event_id="div-1",
        symbol="SH600000",
        record_date="2026-10-29",
        ex_date="2026-10-30",
        payable_date="2026-11-10",
        gross_per_share_cny=Decimal("0.50"),
        known_at_utc="2026-10-20T08:00:00Z",
        source=_source(),
    )


def _distribution(
    *, ratio: str = "0.3", effective_date: str = "2026-10-30",
    registration_date: str | None = None, tradable_date: str = "2026-11-05",
) -> ShareDistributionEvent:
    """私有测试辅助函数，用于送转。 参数：`ratio`：比例场景输入；`effective_date`：生效日期场景输入；`registration_date`：登记日期场景输入；`tradable_date`：可交易日期场景输入。 返回：ShareDistributionEvent，供调用处构造夹具或断言复用。"""
    return ShareDistributionEvent(
        event_id="dist-1",
        symbol="SH600000",
        record_date="2026-10-29",
        effective_date=effective_date,
        registration_date=registration_date,
        tradable_date=tradable_date,
        shares_per_old_share=Decimal(ratio),
        known_at_utc="2026-10-20T08:00:00Z",
        source=_source(),
    )


def _rights() -> RightsOfferingEvent:
    """私有测试辅助函数，用于配股权利。 返回：RightsOfferingEvent，供调用处构造夹具或断言复用。"""
    return RightsOfferingEvent(
        event_id="rights-1",
        symbol="SH600000",
        record_date="2026-10-29",
        subscription_start_date="2026-10-30",
        subscription_end_date="2026-11-03",
        tradable_date="2026-11-10",
        rights_per_old_share=Decimal("0.2"),
        subscription_price_cny=Decimal("5"),
        known_at_utc="2026-10-20T08:00:00Z",
        source=_source(),
    )


def _share_swap() -> ShareSwapMergerEvent:
    """私有测试辅助函数，用于股份换股。 返回：ShareSwapMergerEvent，供调用处构造夹具或断言复用。"""
    return ShareSwapMergerEvent(
        event_id="swap-1",
        old_symbol="SH601989",
        new_symbol="SH600150",
        old_last_trade_date="2025-08-12",
        record_date="2025-09-04",
        old_delisting_date="2025-09-05",
        new_share_registration_date="2025-09-11",
        new_shares_tradable_date="2025-09-16",
        allocation_result_announcement_date="2025-09-12",
        share_ratio=Decimal("0.1339"),
        integer_allocation_method="FRACTIONAL_REMAINDER_RANKING_RANDOM_TIEBREAK",
        known_at_utc="2025-08-10T08:00:00Z",
        implementation_source=_source(),
        old_last_trade_source=_source(),
        allocation_source=_source(),
    )


def test_dividend_accrual_and_payment_do_not_double_count_nav():
    """验证分红应计与发放不重复计算净值。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(),))
    event = _dividend()

    with pytest.raises(ValueError, match="登记日收盘"):
        ledger.record_cash_dividend(event, as_of="2026-10-28")
    ledger.record_cash_dividend(event, as_of="2026-10-29")
    assert ledger.mark_to_market(
        "2026-10-29", {"SH600000": _price("10", "2026-10-29")}
    ).nav_cny == Decimal("1500")

    accrual = ledger.accrue_cash_dividend(event, as_of="2026-10-30", tax_cny=Decimal("0"))
    assert accrual[0].cash_delta_cny == Decimal("0")
    ex_date_nav = ledger.mark_to_market(
        "2026-10-30", {"SH600000": _price("9.50", "2026-10-30")}
    )
    assert ex_date_nav.nav_cny == Decimal("1500.00")
    with pytest.raises(ValueError, match="尚未到可确认到账日"):
        ledger.settle_receivable("dividend:div-1", settled_on="2026-11-09")

    first = ledger.settle_receivable("dividend:div-1", settled_on="2026-11-10")
    second = ledger.settle_receivable("dividend:div-1", settled_on="2026-11-10")
    assert first == second
    assert ledger.cash_cny == Decimal("550.00")
    assert ledger.mark_to_market(
        "2026-11-10", {"SH600000": _price("9.50", "2026-11-10")}
    ).nav_cny == Decimal("1500.00")


def test_unknown_dividend_tax_blocks_nav_and_cash_settlement():
    """验证未知分红税款阻断净值与现金结算。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(),))
    event = _dividend()
    ledger.record_cash_dividend(event, as_of=event.record_date)
    ledger.accrue_cash_dividend(event, as_of=event.ex_date, tax_cny=None)

    nav = ledger.mark_to_market(
        event.ex_date, {"SH600000": _price("9.50", event.ex_date.isoformat())}
    )
    assert nav.status == "UNVALUED" and nav.nav_cny is None
    with pytest.raises(ValueError, match="税费未知"):
        ledger.settle_receivable("dividend:div-1", settled_on="2026-11-10")


def test_deferred_dividend_tax_tracks_lots_payment_cash_sales_and_account_reconciliation():
    """验证递延分红税款跟踪批次发放现金卖出与账户对账。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    first_lot = _lot("lot-early", shares=100, basis="800")
    second_lot = PositionLot(
        lot_id="lot-late", symbol="SH600000", total_shares=100, sellable_shares=100,
        cost_basis_cny=Decimal("900"), acquired_on="2026-06-01", sellable_from="2026-06-02",
    )
    ledger = PortfolioLedger(Decimal("0"), positions=(first_lot, second_lot))
    event = _dividend()
    ledger.record_cash_dividend(event, as_of=event.record_date)
    ledger.accrue_cash_dividend(
        event,
        as_of=event.ex_date,
        tax_cny=None,
        tax_treatment="DEFERRED_BY_HOLDING_PERIOD",
        payment_withholding_per_share_cny=Decimal("0"),
    )

    before_payment = ledger.mark_to_market(
        event.ex_date, {event.symbol: _price("9.50", event.ex_date.isoformat())}
    )
    assert before_payment.status == "VALUED_WITH_UNRESOLVED_DIVIDEND_TAX"
    assert before_payment.nav_cny == Decimal("2000.00")
    assert before_payment.valuation_tax_scope == "GROSS_CASH_EXCLUDING_UNRESOLVED_FUTURE_DIVIDEND_TAX"
    assert before_payment.unresolved_dividend_tax_count == 2

    payment_entries = ledger.settle_receivable(
        "dividend:div-1",
        settled_on="2026-11-10",
        actual_withheld_tax_cny=Decimal("0.50"),
        payment_evidence_id="statement-line-1",
        payment_evidence_sha256="e" * 64,
    )
    assert ledger.cash_cny == Decimal("99.50")
    settled = next(item for item in ledger.receivables if item.event_id == event.event_id)
    assert settled.payment_withheld_tax_cny == Decimal("0.50")
    assert settled.payment_withholding_is_account_evidence
    payment_details = dict(payment_entries[0].details)
    assert payment_details["payment_withholding_policy_estimate_cny"] == "0.00"
    assert payment_details["payment_withholding_actual_vs_policy_delta_cny"] == "0.50"
    assert all(item.tax_status == "RECEIVED_TAX_PENDING" for item in ledger.dividend_tax_records)

    code_change = CodeChangeEvent(
        event_id="code-change-after-dividend",
        old_symbol="SH600000",
        new_symbol="SH600001",
        effective_date="2026-11-11",
        security_identity="synthetic same issuer",
        share_ratio=Decimal("1"),
        known_at_utc="2026-11-01T08:00:00Z",
        source=_source(),
    )
    ledger.apply_code_change(code_change, as_of=code_change.effective_date)
    assert {item.symbol for item in ledger.dividend_tax_records} == {"SH600001"}
    ledger.apply_fill(TradeFill(
        fill_id="sell-after-code-change",
        trade_date="2026-11-11",
        symbol="SH600001",
        side="SELL",
        quantity=50,
        price_cny=Decimal("10"),
    ))
    first_record = next(item for item in ledger.dividend_tax_records if item.lot_id == "lot-early")
    assert (first_record.entitled_shares, first_record.remaining_shares, first_record.sold_shares) == (100, 50, 50)
    assert first_record.tax_status == "PARTIALLY_SOLD_TAX_PENDING"

    evidence = {"id": "tax-settlement-1", "sha": "f" * 64}
    entries = ledger.reconcile_dividend_tax(
        first_record.record_id,
        reconciled_sold_shares=50,
        tax_cny=Decimal("3.25"),
        settled_on="2026-11-12",
        account_evidence_id=evidence["id"],
        account_evidence_sha256=evidence["sha"],
    )
    cash_after_reconciliation = ledger.cash_cny
    assert cash_after_reconciliation == Decimal("596.25")
    assert ledger.reconcile_dividend_tax(
        first_record.record_id,
        reconciled_sold_shares=50,
        tax_cny=Decimal("3.25"),
        settled_on="2026-11-12",
        account_evidence_id=evidence["id"],
        account_evidence_sha256=evidence["sha"],
    ) == entries
    assert ledger.cash_cny == cash_after_reconciliation
    updated = next(item for item in ledger.dividend_tax_records if item.lot_id == "lot-early")
    assert updated.tax_reconciled_shares == 50
    assert updated.final_tax_cny == Decimal("3.25")
    assert updated.account_evidence_id == evidence["id"]
    nav = ledger.mark_to_market(
        "2026-11-12", {"SH600001": _price("10", "2026-11-12")}
    )
    assert nav.status == "VALUED_WITH_UNRESOLVED_DIVIDEND_TAX"
    assert nav.unresolved_dividend_tax_count == 2


def test_1000_share_dividend_settles_once_with_eighty_cny_and_future_tax_pending():
    """1000 股分红只结算一次，现金增加 80 元、股份守恒且未来税待核。"""
    holding = _lot("dividend-entitlement", shares=1000, basis="10000")
    ledger = PortfolioLedger(Decimal("0"), positions=(holding,))
    event = replace(
        _dividend(), event_id="div-80", gross_per_share_cny=Decimal("0.08")
    )
    shares_before = sum(lot.total_shares for lot in ledger.positions)

    ledger.record_cash_dividend(event, as_of=event.record_date)
    ledger.accrue_cash_dividend(
        event,
        as_of=event.ex_date,
        tax_cny=None,
        tax_treatment="DEFERRED_BY_HOLDING_PERIOD",
        payment_withholding_per_share_cny=Decimal("0"),
    )
    first = ledger.settle_receivable("dividend:div-80", settled_on=event.payable_date)
    repeated = ledger.settle_receivable("dividend:div-80", settled_on=event.payable_date)

    assert first == repeated
    assert ledger.cash_cny == Decimal("80.00")
    assert sum(lot.total_shares for lot in ledger.positions) == shares_before == 1000
    receivable = next(item for item in ledger.receivables if item.event_id == event.event_id)
    assert receivable.status == "SETTLED"
    assert receivable.gross_cny == Decimal("80.00")
    assert receivable.payment_withheld_tax_cny == Decimal("0.00")
    tax_records = [item for item in ledger.dividend_tax_records if item.event_id == event.event_id]
    assert len(tax_records) == 1
    assert all(item.tax_status == "RECEIVED_TAX_PENDING" for item in tax_records)
    assert all(item.final_tax_cny is None for item in tax_records)


def test_no_holder_dividend_with_deferred_policy_creates_no_phantom_tax_state():
    """验证没有持有人分红带有递延政策创建没有虚假税款状态。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    ledger = PortfolioLedger(Decimal("100"))
    event = _dividend()
    ledger.record_cash_dividend(event, as_of=event.record_date)
    ledger.accrue_cash_dividend(
        event,
        as_of=event.ex_date,
        tax_cny=None,
        tax_treatment="DEFERRED_BY_HOLDING_PERIOD",
        payment_withholding_per_share_cny=Decimal("0"),
    )

    nav = ledger.mark_to_market(event.ex_date, {})
    assert nav.status == "VALUED"
    assert nav.nav_cny == Decimal("100")
    assert ledger.dividend_tax_records == ()
    ledger.settle_receivable("dividend:div-1", settled_on=event.payable_date)
    assert ledger.cash_cny == Decimal("100")


def test_share_distribution_preserves_cost_and_blocks_trading_new_shares_until_date():
    """验证股份送转保留费用与阻断交易新股份直到日期。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(),))
    event = _distribution()
    ledger.record_share_distribution(event, as_of=event.record_date)
    (entry,) = ledger.apply_share_distribution(event, as_of=event.effective_date)
    assert ledger.apply_share_distribution(event, as_of=event.effective_date) == (entry,)

    assert entry.cash_delta_cny == Decimal("0")
    assert sum(lot.total_shares for lot in ledger.positions) == 130
    assert sum((lot.cost_basis_cny for lot in ledger.positions), Decimal("0")) == Decimal("1000")
    new_lot = next(lot for lot in ledger.positions if lot.source_event_id == event.event_id)
    assert new_lot.total_shares == 30
    assert new_lot.sellable_on(date(2026, 11, 4)) == 0
    assert new_lot.sellable_on(date(2026, 11, 5)) == 30

    with pytest.raises(ValueError, match="可卖股数不足"):
        ledger.apply_fill(TradeFill(
            fill_id="too-early-distribution-sale",
            trade_date="2026-11-04",
            symbol="SH600000",
            side="SELL",
            quantity=101,
            price_cny=Decimal("8"),
        ))
    assert ledger.cash_cny == Decimal("500")
    assert len(ledger.journal) == 2


def test_share_distribution_preserves_separate_existing_lots_and_total_basis():
    """验证股份送转保留分开已有批次与总额口径。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    first = _lot("lot-a", shares=50, basis="450")
    second = PositionLot(
        lot_id="lot-b", symbol="SH600000", total_shares=50, sellable_shares=50,
        cost_basis_cny=Decimal("550"), acquired_on="2026-02-01", sellable_from="2026-02-02",
    )
    ledger = PortfolioLedger(Decimal("0"), positions=(first, second))
    event = _distribution()
    ledger.record_share_distribution(event, as_of=event.record_date)
    ledger.apply_share_distribution(event, as_of=event.effective_date)

    assert {lot.lot_id for lot in ledger.positions} == {
        "lot-a", "lot-b", "action:dist-1:lot-a", "action:dist-1:lot-b"
    }
    assert sum(lot.total_shares for lot in ledger.positions) == 130
    assert sum((lot.cost_basis_cny for lot in ledger.positions), Decimal("0")) == Decimal("1000")


def test_distribution_record_date_snapshot_uses_close_holdings_after_same_day_sale():
    """验证送转登记日期快照使用收盘持仓之后相同日卖出。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    ledger = PortfolioLedger(Decimal("0"), positions=(_lot(shares=200, basis="2000"),))
    event = _distribution()
    ledger.apply_fill(TradeFill(
        fill_id="record-date-sale",
        trade_date=event.record_date,
        symbol=event.symbol,
        side="SELL",
        quantity=100,
        price_cny=Decimal("10"),
    ))

    ledger.record_share_distribution(event, as_of=event.record_date)

    snapshot = next(item for item in ledger.snapshot().entitlements if item.event_id == event.event_id)
    claim = next(item for item in ledger.claims if item.event_id == event.event_id)
    assert snapshot.total_shares == 100
    assert claim.final_allocated_shares == 30
    assert ledger.cash_cny == Decimal("1000")


@pytest.mark.parametrize("event_factory", [_dividend, _distribution, _rights])
@pytest.mark.parametrize(
    ("case", "opening_shares", "fills", "expected_entitled", "post_capture_fills"),
    [
        ("opening_holding", 100, (), 100, ()),
        ("record_date_buy", 0, (("BUY", 100),), 100, ()),
        ("record_date_partial_sale", 100, (("SELL", 40),), 60, ()),
        ("record_date_full_sale", 100, (("SELL", 100),), 0, ()),
        ("next_day_sale", 100, (), 100, (("SELL", 100),)),
        ("multiple_fills", 100, (("BUY", 50), ("BUY", 50), ("SELL", 40)), 160, ()),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_record_date_entitlement_uses_end_of_day_shares_and_survives_restore(
    event_factory, case, opening_shares, fills, expected_entitled, post_capture_fills,
):
    """验证登记日期权益资格使用结束的日股份与仍保留恢复。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`event_factory`：事件工厂场景输入；`case`：代码标识“case”（含义待核实）场景输入；`opening_shares`：开盘股份场景输入；`fills`：成交场景输入；`expected_entitled`：预期代码标识“entitled”（含义待核实）场景输入；`post_capture_fills`：POST采集成交场景输入。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    event = event_factory()
    positions = (_lot(shares=opening_shares),) if opening_shares else ()
    ledger = PortfolioLedger(Decimal("100000"), positions=positions)

    for index, (side, quantity) in enumerate(fills):
        ledger.apply_fill(TradeFill(
            fill_id=f"{case}-record-{index}",
            trade_date=event.record_date,
            symbol=event.symbol,
            side=side,
            quantity=quantity,
            price_cny=Decimal("10"),
            sellable_from=date(2026, 10, 30) if side == "BUY" else None,
        ))

    cash_before_action = ledger.cash_cny
    journal_count_before_action = len(ledger.snapshot().journal)
    if isinstance(event, CashDividendEvent):
        ledger.record_cash_dividend(event, as_of=event.record_date)
    elif isinstance(event, ShareDistributionEvent):
        ledger.record_share_distribution(event, as_of=event.record_date)
    else:
        ledger.record_rights_offering(event, as_of=event.record_date)

    entitlement = next(
        item for item in ledger.snapshot().entitlements if item.event_id == event.event_id
    )
    assert entitlement.total_shares == expected_entitled, case
    assert ledger.cash_cny == cash_before_action, "登记日只锁定权益，不得提前记分红到账或配股缴款"
    assert len(ledger.snapshot().journal) > journal_count_before_action
    if isinstance(event, CashDividendEvent):
        tax_lots = [
            item for item in ledger.snapshot().dividend_tax_records
            if item.event_id == event.event_id
        ]
        assert sum((item.gross_dividend_cny for item in tax_lots), Decimal("0")) == Decimal("0.50") * expected_entitled
    elif isinstance(event, ShareDistributionEvent):
        claim = next(item for item in ledger.snapshot().claims if item.event_id == event.event_id)
        assert claim.exact_entitlement == Decimal("0.3") * expected_entitled
        assert claim.final_allocated_shares == expected_entitled * 3 // 10
    else:
        claim = next(item for item in ledger.snapshot().claims if item.event_id == event.event_id)
        assert claim.exact_entitlement == Decimal("0.2") * expected_entitled

    # Backtest checkpoints carry the LedgerSnapshot, including entitlement lots.
    resumed = PortfolioLedger.from_snapshot(ledger.snapshot())
    for index, (side, quantity) in enumerate(post_capture_fills):
        resumed.apply_fill(TradeFill(
            fill_id=f"{case}-after-record-{index}",
            trade_date=date(2026, 10, 30),
            symbol=event.symbol,
            side=side,
            quantity=quantity,
            price_cny=Decimal("10"),
        ))
    resumed_entitlement = next(
        item for item in resumed.snapshot().entitlements if item.event_id == event.event_id
    )
    assert resumed_entitlement.total_shares == expected_entitled, case
    assert resumed_entitlement == entitlement


def test_distribution_without_record_date_holding_creates_no_trade_or_phantom_position():
    """验证送转缺少登记日期持仓创建没有交易或虚假持仓。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    ledger = PortfolioLedger(Decimal("500"))
    event = _distribution()

    ledger.record_share_distribution(event, as_of=event.record_date)
    (entry,) = ledger.apply_share_distribution(event, as_of=event.effective_date)

    assert entry.entry_type == "SHARE_DISTRIBUTION_NO_ELIGIBLE_HOLDING"
    assert ledger.cash_cny == Decimal("500")
    assert ledger.positions == ()
    assert next(item for item in ledger.claims if item.event_id == event.event_id).status == "CANCELLED"


def test_fractional_share_distribution_requires_account_result_and_evidence():
    """验证小数股份送转要求账户结果与证据。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(),))
    event = _distribution(ratio="0.1339")
    with pytest.raises(ValueError, match="账户层最终获配股数"):
        ledger.record_share_distribution(event, as_of=event.record_date)
    with pytest.raises(ValueError, match="整数边界"):
        ledger.record_share_distribution(
            event, as_of=event.record_date, allocated_new_shares=12,
            allocation_evidence="synthetic final allocation",
        )
    with pytest.raises(ValueError, match="分配依据"):
        ledger.record_share_distribution(event, as_of=event.record_date, allocated_new_shares=13)
    ledger.record_share_distribution(
        event, as_of=event.record_date, allocated_new_shares=13,
        allocation_evidence="synthetic account allocation record",
    )
    ledger.apply_share_distribution(event, as_of=event.effective_date)
    assert sum(lot.total_shares for lot in ledger.positions) == 113


def test_distribution_claim_survives_record_date_sale_and_settles_on_registration():
    """验证送转声明仍保留登记日期卖出与结算在登记。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(),))
    event = _distribution(
        effective_date="2026-11-02", registration_date="2026-11-03", tradable_date="2026-11-04",
    )
    ledger.record_share_distribution(event, as_of=event.record_date)
    basis_after_record = sum((lot.cost_basis_cny for lot in ledger.positions), Decimal("0"))
    record_claim = next(item for item in ledger.claims if item.claim_id == "distribution:dist-1")
    assert basis_after_record + record_claim.cost_basis_cny == Decimal("1000")

    ledger.apply_fill(TradeFill(
        fill_id="sell-after-record",
        trade_date="2026-10-30",
        symbol="SH600000",
        side="SELL",
        quantity=100,
        price_cny=Decimal("9"),
    ))
    ledger.apply_share_distribution(event, as_of=event.effective_date)
    claim = next(item for item in ledger.claims if item.claim_id == "distribution:dist-1")
    assert claim.status == "DISTRIBUTION_PENDING_REGISTRATION"
    assert claim.final_allocated_shares == 30
    assert sum(lot.total_shares for lot in ledger.positions) == 0

    ledger.mark_share_distribution_claim(
        event,
        as_of=event.effective_date,
        underlying_close_cny=Decimal("7.7"),
        price_source="synthetic_underlying_close",
        price_source_sha256="d" * 64,
        price_date=event.effective_date,
        is_suspended=False,
    )
    valued = ledger.mark_to_market(
        event.effective_date,
        {},
    )
    assert valued.status == "VALUED"
    assert valued.claims_value_cny == Decimal("231.0")

    ledger.register_share_distribution(event, as_of=event.registration_date)
    ledger.register_share_distribution(event, as_of=event.registration_date)
    new_lot = next(lot for lot in ledger.positions if lot.source_event_id == event.event_id)
    assert new_lot.total_shares == 30
    assert new_lot.sellable_on(date(2026, 11, 3)) == 0
    assert new_lot.sellable_on(date(2026, 11, 4)) == 30
    assert sum((lot.cost_basis_cny for lot in ledger.positions), Decimal("0")) == Decimal("230.7692307692307692307692308")
    assert ledger.cash_cny == Decimal("1400")


def test_rights_must_be_explicitly_subscribed_or_declined():
    """验证配股权利必须明确地认购或放弃。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    event = _rights()
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(),))
    ledger.record_rights_offering(event, as_of=event.record_date)
    assert ledger.mark_to_market(
        event.record_date, {"SH600000": _price("10", event.record_date.isoformat())}
    ).status == "UNVALUED"

    with pytest.raises(ValueError, match="认购期间"):
        ledger.decide_rights_offering(
            event, disposition="SUBSCRIBE", as_of="2026-11-04",
            subscription_fee_cny=Decimal("0"),
        )
    with pytest.raises(ValueError, match="期限结束"):
        ledger.decide_rights_offering(
            event, disposition="DECLINE", as_of="2026-10-30",
            subscription_fee_cny=Decimal("0"),
        )

    ledger.decide_rights_offering(
        event, disposition="DECLINE", as_of="2026-11-03",
        subscription_fee_cny=Decimal("0"),
    )
    assert ledger.mark_to_market(
        "2026-11-03", {"SH600000": _price("10", "2026-11-03")}
    ).nav_cny == Decimal("1500")


def test_rights_subscription_is_cash_out_then_separate_untradable_claim_then_lot():
    """验证配股权利认购现金退出随后分开不可交易声明随后批次。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    event = _rights()
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(),))
    ledger.record_rights_offering(event, as_of=event.record_date)
    ledger.decide_rights_offering(
        event, disposition="SUBSCRIBE", as_of=event.subscription_start_date,
        subscription_fee_cny=Decimal("0.25"),
    )
    assert ledger.cash_cny == Decimal("399.75")
    assert ledger.claims[0].status == "SUBSCRIBED_PENDING_ALLOTMENT"
    assert ledger.mark_to_market(
        event.subscription_start_date,
        {"SH600000": _price("9.1666667", event.subscription_start_date.isoformat())},
    ).status == "UNVALUED"

    allotment = ledger.allot_rights_shares(event, as_of=event.tradable_date)
    assert ledger.allot_rights_shares(event, as_of=event.tradable_date) == allotment
    lot = next(item for item in ledger.positions if item.source_event_id == event.event_id)
    assert lot.total_shares == 20
    assert lot.cost_basis_cny == Decimal("100.25")
    assert lot.sellable_on(date(2026, 11, 9)) == 0
    assert lot.sellable_on(date(2026, 11, 10)) == 20
    nav = ledger.mark_to_market(
        event.tradable_date,
        {"SH600000": _price("9.1666667", event.tradable_date.isoformat())},
    )
    assert nav.status == "VALUED"


def test_rights_subscription_with_insufficient_cash_is_atomic_and_remains_unresolved():
    """验证配股权利认购带有不足现金原子与仍为未解决。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    event = _rights()
    ledger = PortfolioLedger(Decimal("100"), positions=(_lot(),))
    ledger.record_rights_offering(event, as_of=event.record_date)
    before_journal = ledger.journal

    with pytest.raises(ValueError, match="配股认购后现金不足"):
        ledger.decide_rights_offering(
            event,
            disposition="SUBSCRIBE",
            as_of=event.subscription_start_date,
            subscription_fee_cny=Decimal("0.25"),
        )

    assert ledger.cash_cny == Decimal("100")
    assert ledger.journal == before_journal
    claim = next(item for item in ledger.claims if item.event_id == event.event_id)
    assert claim.status == "RIGHTS_DISPOSITION_REQUIRED"
    assert claim.final_allocated_shares is None


def test_rights_partial_subscription_is_rejected_without_mutating_ledger():
    """验证配股权利部分认购拒绝缺少改变账本。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    event = _rights()
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(),))
    ledger.record_rights_offering(event, as_of=event.record_date)
    before_cash = ledger.cash_cny
    before_journal = ledger.journal

    with pytest.raises(ValueError, match="有效整数分配"):
        ledger.decide_rights_offering(
            event,
            disposition="SUBSCRIBE",
            as_of=event.subscription_start_date,
            allocated_rights_shares=10,
            allocation_evidence="synthetic partial subscription request",
            subscription_fee_cny=Decimal("0.25"),
        )

    assert ledger.cash_cny == before_cash
    assert ledger.journal == before_journal
    assert ledger.claims[0].status == "RIGHTS_DISPOSITION_REQUIRED"


def test_fractional_rights_require_evidenced_integer_allocation():
    """验证小数配股权利要求有证据整数分配。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    event = replace(_rights(), rights_per_old_share=Decimal("0.15"))
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(shares=10, basis="100"),))
    ledger.record_rights_offering(event, as_of=event.record_date)

    with pytest.raises(ValueError, match="非整数时必须提供已核实的账户层股数"):
        ledger.decide_rights_offering(
            event, disposition="SUBSCRIBE", as_of=event.subscription_start_date,
            subscription_fee_cny=Decimal("0.25"),
        )

    ledger.decide_rights_offering(
        event,
        disposition="SUBSCRIBE",
        as_of=event.subscription_start_date,
        allocated_rights_shares=1,
        allocation_evidence="synthetic verified allocation fixture",
        subscription_fee_cny=Decimal("0.25"),
    )
    claim = next(item for item in ledger.claims if item.event_id == event.event_id)
    assert claim.exact_entitlement == Decimal("1.50")
    assert claim.final_allocated_shares == 1
    assert claim.cost_basis_cny == Decimal("5.25")
    assert ledger.cash_cny == Decimal("494.75")


def test_rights_claim_proxy_and_ledger_snapshot_resume_distinguish_registration_from_tradability():
    """验证配股权利声明代理与账本快照续跑区分登记从可交易状态。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    event = replace(_rights(), registration_date="2026-11-07")
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(),))
    ledger.record_rights_offering(event, as_of=event.record_date)
    ledger.mark_rights_offering_claim(
        event,
        as_of=event.record_date,
        underlying_close_cny=Decimal("10"),
        price_source="synthetic close",
        price_source_sha256="d" * 64,
        price_date=event.record_date,
        is_suspended=False,
    )
    claim = ledger.claims[0]
    assert claim.valuation_cny == Decimal("100.0")
    assert claim.valuation_source.startswith("RIGHTS_INTRINSIC_CLOSE_PROXY:")
    assert ledger.mark_to_market(
        event.record_date, {"SH600000": _price("10", event.record_date.isoformat())}
    ).claims_value_cny == Decimal("100.0")

    ledger.decide_rights_offering(
        event, disposition="SUBSCRIBE", as_of=event.subscription_start_date,
        subscription_fee_cny=Decimal("0.25"),
    )
    ledger.mark_rights_offering_claim(
        event,
        as_of=event.subscription_start_date,
        underlying_close_cny=Decimal("11"),
        price_source="synthetic close",
        price_source_sha256="d" * 64,
        price_date=event.subscription_start_date,
        is_suspended=False,
    )
    snapshot = ledger.snapshot(as_of_date=event.subscription_start_date)
    restored = PortfolioLedger.from_snapshot(snapshot)
    assert restored.cash_cny == Decimal("399.75")
    assert restored.claims[0].status == "SUBSCRIBED_PENDING_ALLOTMENT"
    assert restored.claims[0].next_phase_date == event.registration_date

    restored.allot_rights_shares(event, as_of=event.registration_date)
    new_lot = next(item for item in restored.positions if item.source_event_id == event.event_id)
    assert new_lot.total_shares == 20
    assert new_lot.acquired_on == event.registration_date
    assert new_lot.sellable_on(date(2026, 11, 9)) == 0
    assert new_lot.sellable_on(event.tradable_date) == 20


def test_rights_close_proxy_refuses_unknown_or_suspended_market_state():
    """验证配股权利收盘代理拒绝未知或停牌市场状态。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    event = _rights()
    ledger = PortfolioLedger(Decimal("500"), positions=(_lot(),))
    ledger.record_rights_offering(event, as_of=event.record_date)
    for suspended in (None, True):
        with pytest.raises(ValueError, match="停牌状态未知或已停牌"):
            ledger.mark_rights_offering_claim(
                event,
                as_of=event.record_date,
                underlying_close_cny=Decimal("10"),
                price_source="synthetic close",
                price_source_sha256="d" * 64,
                price_date=event.record_date,
                is_suspended=suspended,
            )


def test_code_change_migrates_each_lot_without_cash_or_trade_and_rejects_merger_ratio():
    """验证代码变更迁移每项批次缺少现金或交易与拒绝合并比例。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    source = _source()
    event = CodeChangeEvent(
        event_id="code-change-1",
        old_symbol="SZ300114",
        new_symbol="SZ302132",
        effective_date="2025-02-17",
        security_identity="synthetic same issuer",
        share_ratio=Decimal("1"),
        known_at_utc="2025-02-14T08:00:00Z",
        source=source,
    )
    old_lot = PositionLot(
        lot_id="old-security-lot", symbol="SZ300114", total_shares=200,
        sellable_shares=200, cost_basis_cny=Decimal("3000"),
        acquired_on="2025-01-01", sellable_from="2025-01-02",
    )
    ledger = PortfolioLedger(Decimal("1000"), positions=(old_lot,))
    ledger.apply_code_change(event, as_of=event.effective_date)
    ledger.apply_code_change(event, as_of=event.effective_date)

    assert ledger.cash_cny == Decimal("1000")
    assert len(ledger.journal) == 1
    assert ledger.journal[0].entry_type == "CODE_CHANGE_1_TO_1"
    assert ledger.positions[0].symbol == "SZ302132"
    assert ledger.positions[0].cost_basis_cny == Decimal("3000")

    with pytest.raises(ValueError, match="必须严格等于 1"):
        CodeChangeEvent(
            event_id="merger-misclassified-as-identity",
            old_symbol="SH601989",
            new_symbol="SH600150",
            effective_date="2025-09-16",
            security_identity="different issuer",
            share_ratio=Decimal("0.1339"),
            known_at_utc="2025-09-12T08:00:00Z",
            source=source,
        )

    with pytest.raises(ValueError, match="本地允许时点"):
        CodeChangeEvent(
            event_id="too-late-known-time",
            old_symbol="SZ300114", new_symbol="SZ302132", effective_date="2025-02-17",
            security_identity="synthetic same issuer", share_ratio=Decimal("1"),
            known_at_utc="2025-02-17T01:16:00Z", source=source,
        )


def test_event_id_cannot_be_reused_for_a_different_event_family():
    """验证事件编号不能重复使用针对不同事件类型。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    ledger = PortfolioLedger(Decimal("2000"))
    ledger.apply_fill(TradeFill(
        fill_id="shared-event-id", trade_date="2026-11-02", symbol="SH600000",
        side="BUY", quantity=100, price_cny=Decimal("10"), sellable_from="2026-11-03",
    ))
    event = CodeChangeEvent(
        event_id="shared-event-id", old_symbol="SZ300114", new_symbol="SZ302132",
        effective_date="2025-02-17", security_identity="synthetic identity",
        share_ratio=Decimal("1"), known_at_utc="2025-02-14T08:00:00Z", source=_source(),
    )
    with pytest.raises(ValueError, match="已用于其他事件类型"):
        ledger.apply_code_change(event, as_of=event.effective_date)


def test_share_swap_keeps_claim_untradable_then_creates_separate_new_lot():
    """验证股份换股保持声明不可交易随后创建分开新批次。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    old_lot = PositionLot(
        lot_id="old-china-shipbuilding-lot", symbol="SH601989", total_shares=1000,
        sellable_shares=0, cost_basis_cny=Decimal("12000"),
        acquired_on="2024-01-03", sellable_from="2024-01-04",
    )
    preexisting_new_lot = PositionLot(
        lot_id="existing-new-code-lot", symbol="SH600150", total_shares=50,
        sellable_shares=50, cost_basis_cny=Decimal("5000"),
        acquired_on="2024-04-01", sellable_from="2024-04-02",
    )
    ledger = PortfolioLedger(Decimal("1000"), positions=(old_lot, preexisting_new_lot))
    event = _share_swap()
    ledger.record_share_swap(event, as_of=event.record_date)
    ledger.begin_share_swap(event, as_of=event.old_delisting_date)

    assert ledger.cash_cny == Decimal("1000")
    assert {lot.symbol for lot in ledger.positions} == {"SH600150"}
    assert len(ledger.positions) == 1
    assert ledger.claims[0].status == "ALLOCATION_UNRESOLVED"
    assert ledger.mark_to_market(
        event.old_delisting_date,
        {"SH600150": _price("20", event.old_delisting_date.isoformat())},
    ).status == "UNVALUED"

    with pytest.raises(ValueError, match="未确认"):
        ledger.settle_share_swap(event, as_of=event.new_shares_tradable_date)
    with pytest.raises(ValueError, match="整数边界"):
        ledger.confirm_share_swap_allocation(
            event, as_of=event.allocation_result_announcement_date,
            final_allocated_new_shares=132, allocation_evidence="synthetic allocation result",
            account_allocation_source=_source(),
        )
    with pytest.raises(ValueError, match="独立证据"):
        ledger.confirm_share_swap_allocation(
            event, as_of=event.allocation_result_announcement_date,
            final_allocated_new_shares=134, allocation_evidence="",
            account_allocation_source=_source(),
        )
    ledger.confirm_share_swap_allocation(
        event, as_of=event.allocation_result_announcement_date,
        final_allocated_new_shares=134,
        allocation_evidence="synthetic account-level allocation confirmation",
        account_allocation_source=_source(),
    )

    with pytest.raises(ValueError, match="可卖股数不足"):
        ledger.apply_fill(TradeFill(
            fill_id="sell-unlisted-swap-shares", trade_date="2025-09-15",
            symbol="SH600150", side="SELL", quantity=51, price_cny=Decimal("20"),
        ))
    allotment = ledger.settle_share_swap(event, as_of=event.new_shares_tradable_date)
    assert ledger.settle_share_swap(event, as_of=event.new_shares_tradable_date) == allotment
    swap_lot = next(lot for lot in ledger.positions if lot.source_event_id == event.event_id)
    existing_lot = next(lot for lot in ledger.positions if lot.lot_id == "existing-new-code-lot")
    assert swap_lot.total_shares == 134
    assert swap_lot.cost_basis_cny == Decimal("12000")
    assert swap_lot.acquired_on == date(2024, 1, 3)
    assert existing_lot.total_shares == 50
    assert existing_lot.cost_basis_cny == Decimal("5000")
    assert existing_lot.acquired_on == date(2024, 4, 1)
    assert swap_lot.sellable_on(date(2025, 9, 15)) == 0
    assert swap_lot.sellable_on(date(2025, 9, 16)) == 134
    assert ledger.cash_cny == Decimal("1000")
    assert all(entry.entry_type not in {"BUY", "SELL"} for entry in ledger.journal)


def test_share_swap_claim_valuation_is_for_one_date_only():
    """验证股份换股声明估值针对一项日期仅。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    old_lot = PositionLot(
        lot_id="old", symbol="SH601989", total_shares=1000, sellable_shares=0,
        cost_basis_cny=Decimal("12000"), acquired_on="2024-01-03", sellable_from="2024-01-04",
    )
    ledger = PortfolioLedger(Decimal("1000"), positions=(old_lot,))
    event = _share_swap()
    ledger.record_share_swap(event, as_of=event.record_date)
    ledger.begin_share_swap(event, as_of=event.old_delisting_date)
    ledger.confirm_share_swap_allocation(
        event, as_of=event.allocation_result_announcement_date,
        final_allocated_new_shares=134,
        allocation_evidence="synthetic allocation confirmation",
        account_allocation_source=_source(),
        valuation_cny=Decimal("2500"), valuation_source="synthetic same-day valuation fixture",
    )

    valued = ledger.mark_to_market(
        event.allocation_result_announcement_date,
        {"SH600150": _price("20", event.allocation_result_announcement_date.isoformat())},
    )
    stale = ledger.mark_to_market(
        "2025-09-15", {"SH600150": _price("20", "2025-09-15")}
    )
    assert valued.status == "VALUED"
    assert stale.status == "UNVALUED"
    assert any("估值日期" in reason for reason in stale.reasons)


def test_delisting_cash_settlement_moves_to_receivable_and_never_reuses_old_price():
    """验证退市现金结算移动到应收款与不会复用旧价格。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    lot = PositionLot(
        lot_id="delisted-lot", symbol="SH600000", total_shares=100, sellable_shares=100,
        cost_basis_cny=Decimal("5000"), acquired_on="2024-01-03", sellable_from="2024-01-04",
    )
    event = DelistingEvent(
        event_id="delisting-cash", symbol="SH600000", last_trade_date="2026-10-30",
        delisting_date="2026-11-02", known_at_utc="2026-10-20T08:00:00Z", source=_source(),
        cash_settlement_per_share_cny=Decimal("30"), payable_date="2026-11-10",
        settlement_known_at_utc="2026-10-30T06:00:00Z", settlement_source=_source(),
    )
    ledger = PortfolioLedger(Decimal("500"), positions=(lot,))
    ledger.record_delisting(event, as_of=event.last_trade_date)
    ledger.apply_delisting(event, as_of=event.delisting_date, tax_cny=Decimal("0"))

    assert ledger.positions == ()
    before_payment = ledger.mark_to_market(event.delisting_date, {})
    assert before_payment.status == "VALUED"
    assert before_payment.nav_cny == Decimal("3500.00")
    assert ledger.cash_cny == Decimal("500")
    assert ledger.settle_receivable("delisting:delisting-cash", settled_on="2026-11-10")
    after_payment = ledger.mark_to_market("2026-11-10", {})
    assert ledger.cash_cny == Decimal("3500.00")
    assert after_payment.nav_cny == Decimal("3500.00")
    assert all(entry.entry_type not in {"BUY", "SELL"} for entry in ledger.journal)


def test_delisting_cash_amount_announced_after_close_cannot_backfill_delisting_nav():
    """验证退市现金金额公告公布之后收盘不能回填退市净值。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    lot = PositionLot(
        lot_id="delisted-lot", symbol="SH600000", total_shares=100, sellable_shares=100,
        cost_basis_cny=Decimal("5000"), acquired_on="2024-01-03", sellable_from="2024-01-04",
    )
    event = DelistingEvent(
        event_id="late-delisting-cash", symbol="SH600000", last_trade_date="2026-10-30",
        delisting_date="2026-11-02", known_at_utc="2026-10-20T08:00:00Z", source=_source(),
        cash_settlement_per_share_cny=Decimal("30"), payable_date="2026-11-10",
        settlement_known_at_utc="2026-11-02T08:30:00Z", settlement_source=_source(),
    )
    ledger = PortfolioLedger(Decimal("500"), positions=(lot,))
    ledger.record_delisting(event, as_of=event.last_trade_date)
    ledger.apply_delisting(event, as_of=event.delisting_date, tax_cny=None)
    assert ledger.mark_to_market(event.delisting_date, {}).status == "UNVALUED"

    with pytest.raises(ValueError, match="尚不可得"):
        ledger.resolve_delisted_cash_settlement(event, as_of=event.delisting_date, tax_cny=Decimal("0"))
    ledger.resolve_delisted_cash_settlement(event, as_of="2026-11-03", tax_cny=Decimal("0"))
    with pytest.raises(ValueError, match="早于账本最新过账日"):
        ledger.mark_to_market("2026-11-02", {})
    assert ledger.mark_to_market("2026-11-03", {}).nav_cny == Decimal("3500.00")


def test_delisting_without_settlement_stays_unvalued_until_same_day_claim_mark():
    """验证退市缺少结算保持未估值直到相同日声明估值标记。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    lot = PositionLot(
        lot_id="delisted-lot", symbol="SZ000001", total_shares=100, sellable_shares=0,
        cost_basis_cny=Decimal("5000"), acquired_on="2024-01-03", sellable_from="2024-01-04",
    )
    event = DelistingEvent(
        event_id="delisting-unresolved", symbol="SZ000001", last_trade_date="2026-10-30",
        delisting_date="2026-11-02", known_at_utc="2026-10-20T08:00:00Z", source=_source(),
    )
    ledger = PortfolioLedger(Decimal("500"), positions=(lot,))
    ledger.record_delisting(event, as_of=event.last_trade_date)
    ledger.apply_delisting(event, as_of=event.delisting_date, tax_cny=None)
    assert ledger.positions == ()
    assert ledger.mark_to_market(event.delisting_date, {}).status == "UNVALUED"

    ledger.resolve_delisted_claim(
        event, as_of="2026-11-03", valuation_cny=Decimal("3000"),
        valuation_source="synthetic reviewed transfer-right valuation",
    )
    valued = ledger.mark_to_market("2026-11-03", {})
    next_day = ledger.mark_to_market("2026-11-04", {})
    assert valued.status == "VALUED" and valued.nav_cny == Decimal("3500")
    assert next_day.status == "UNVALUED"
    assert any("估值日期" in reason for reason in next_day.reasons)


def test_action_event_requires_timestamped_source_and_explicit_booking_date():
    """验证行动事件要求记录时间来源与明确入账日期。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    with pytest.raises(ValueError, match="必须包含时区"):
        CashDividendEvent(
            event_id="bad-time", symbol="SH600000", record_date="2026-10-29",
            ex_date="2026-10-30", payable_date="2026-11-10",
            gross_per_share_cny=Decimal("0.5"), known_at_utc="2026-10-20T08:00:00",
            source=_source(),
        )
    with pytest.raises(ValueError, match="SHA-256"):
        ActionSource(
            source_id="bad", url="https://example.invalid/a.pdf", sha256="deadbeef",
            title="title", page_reference="p.1", reviewed_by="reviewer", reviewed_at="2026-11-02",
        )
