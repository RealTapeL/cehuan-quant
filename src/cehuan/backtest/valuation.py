"""逐日组合估值与行情标记更新。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable

import pandas as pd

from cehuan.accounting import PortfolioLedger, PriceMark


@dataclass(frozen=True)
class DailyValuation:
    """单个收盘日的组合估值及分红税务范围状态。"""

    cash_cny: float
    equity_cny: float
    tax_review_status: str
    valuation_tax_scope: str
    unresolved_dividend_tax_count: int


def value_portfolio_at_close(
    day: pd.DataFrame,
    day_date: str,
    global_index: int,
    cash_cny: float,
    holdings: dict[str, int],
    last_prices: dict[str, float],
    last_price_dates: dict[str, str],
    last_price_sources: dict[str, str],
    last_price_global_indices: dict[str, int],
    ledger: PortfolioLedger | None,
    max_stale_price_age: int,
    sync_ledger_projection: Callable[[], float],
) -> DailyValuation:
    """更新收盘价标记并计算净值或诊断权益。

    `day` 按证券代码索引。持仓没有当日有效收盘价时，沿用此前已记录价格并由
    `max_stale_price_age` 限制陈旧度；ledger_v2 的未估值状态会抛错，不能以零值继续。
    返回现金、权益及递延分红税务范围，调用方负责写入每日曲线。
    """
    for symbol in holdings:
        row = day.loc[symbol] if symbol in day.index else None
        if row is not None and pd.notna(row["close"]) and float(row["close"]) > 0:
            last_prices[symbol] = float(row["close"])
            last_price_dates[symbol] = day_date
            last_price_sources[symbol] = str(row.get("data_source", "normalized_input_bars"))
            last_price_global_indices[symbol] = global_index

    if ledger is None:
        equity = cash_cny + sum(shares * last_prices.get(symbol, 0.0) for symbol, shares in holdings.items())
        return DailyValuation(
            cash_cny=cash_cny,
            equity_cny=equity,
            tax_review_status="NOT_APPLICABLE",
            valuation_tax_scope="NOT_APPLICABLE",
            unresolved_dividend_tax_count=0,
        )

    prices: dict[str, PriceMark] = {}
    for symbol in {lot.symbol for lot in ledger.positions}:
        if symbol not in last_prices or symbol not in last_price_dates:
            continue
        prices[symbol] = PriceMark(
            price_cny=Decimal(str(last_prices[symbol])),
            price_date=last_price_dates[symbol],
            source=last_price_sources.get(symbol, "normalized_input_bars"),
            age_sessions=max(0, global_index - last_price_global_indices.get(symbol, global_index)),
        )
    nav = ledger.mark_to_market(
        day_date,
        prices,
        max_stale_age_sessions=max_stale_price_age,
    )
    if nav.status == "UNVALUED" or nav.nav_cny is None:
        raise ValueError(f"ledger_v2 在 {day_date} 无法计算可信 NAV：" + "；".join(nav.reasons))
    return DailyValuation(
        cash_cny=sync_ledger_projection(),
        equity_cny=float(nav.nav_cny),
        tax_review_status=nav.status,
        valuation_tax_scope=nav.valuation_tax_scope,
        unresolved_dividend_tax_count=nav.unresolved_dividend_tax_count,
    )
