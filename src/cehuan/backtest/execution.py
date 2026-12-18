"""次日开盘的目标持仓模拟执行。

本模块接收信号阶段生成的目标权重，负责换算目标股数、先卖后买、应用可卖数量、
状态、涨跌停、费用与现金约束，并记录模拟成交或阻断尝试。它不生成券商委托。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Mapping

import pandas as pd

from cehuan.accounting import FeeItem, PortfolioLedger, TradeFill
from cehuan.data.fee_schedule import scheduled_fee_components
from cehuan.signals.strategy import (
    order_constraints,
    round_order_quantity,
    status_is_buy_eligible,
    status_is_sell_eligible,
)
from cehuan.backtest.execution_rules import calculate_configured_fee_components, price_limit_block


@dataclass
class TargetExecutionContext:
    """模拟执行所需的组合状态和冻结规则。"""

    cash_cny: float
    holdings: dict[str, int]
    cost_basis_cny: dict[str, float]
    holding_since: dict[str, str]
    last_prices: Mapping[str, float]
    transition_signal_ready_index: Mapping[str, int]
    ledger: PortfolioLedger | None
    market: dict[str, Any]
    use_effective_schedules: bool
    slippage: float
    costs: dict[str, Any]
    scheduled_fees_by_date: Mapping[str, pd.Series]
    next_open_session_by_date: Mapping[str, Any]
    global_index: int
    trade_sequence_start: int
    trades: list[dict[str, Any]]
    blocked_orders: list[dict[str, Any]]
    sync_ledger_projection: Callable[[], float]


def execute_target_weights(
    context: TargetExecutionContext,
    day: pd.DataFrame,
    trade_date: Any,
    day_date: str,
    target_weights: Mapping[str, float],
) -> tuple[float, float]:
    """按目标权重执行一次开盘调仓，返回最新现金和累计成交额。

    `day` 按证券代码索引；目标权重来自既有排名，不在这里重新选择股票。
    先用当日开盘估算组合价值并约束代码变更保护期，然后处理卖出和买入。
    缺行情、交易状态或可用规则时按既有分支记录阻断或抛出；账本模式的现金、
    股数和成本由账本更新后同步到投影状态。
    """
    cash = context.cash_cny
    estimate_equity = cash
    for symbol, shares in context.holdings.items():
        row = day.loc[symbol] if symbol in day.index else None
        mark = float(row["open"]) if row is not None and pd.notna(row["open"]) else context.last_prices.get(symbol, 0.0)
        estimate_equity += shares * mark

    target_shares: dict[str, int] = {}
    for symbol, weight in target_weights.items():
        row = day.loc[symbol] if symbol in day.index else None
        if row is None or pd.isna(row["open"]) or float(row["open"]) <= 0:
            continue
        target_amount = estimate_equity * weight
        minimum, step = order_constraints(
            row, "BUY", context.market,
            allow_fallback=not context.use_effective_schedules,
        )
        raw_target = int(target_amount / float(row["open"]))
        target_shares[symbol] = round_order_quantity(raw_target, minimum, step)

    # 迁移后的新代码需重新积累动量窗口；保护期间保留旧仓目标。
    protected_symbols = {
        symbol for symbol, ready_index in context.transition_signal_ready_index.items()
        if symbol in context.holdings and context.global_index <= ready_index
    }
    for symbol in protected_symbols:
        target_shares[symbol] = context.holdings[symbol]

    turnover = 0.0
    for symbol in list(context.holdings):
        current = context.holdings.get(symbol, 0)
        desired = target_shares.get(symbol, 0)
        quantity = max(0, current - desired)
        if quantity and context.ledger is not None:
            execution_date = pd.Timestamp(trade_date).date()
            available = sum(
                lot.sellable_on(execution_date)
                for lot in context.ledger.positions
                if lot.symbol == symbol
            )
            unavailable = max(0, quantity - available)
            if unavailable:
                context.blocked_orders.append({
                    "trade_date": day_date,
                    "symbol": symbol,
                    "side": "SELL",
                    "quantity": unavailable,
                    "reason": "送转或新买入股份尚未到可卖日期；按 T+1/可流通日约束保留持仓",
                })
            quantity = min(quantity, available)
        row = day.loc[symbol] if symbol in day.index else None
        if row is None:
            if quantity:
                context.blocked_orders.append({
                    "trade_date": day_date,
                    "symbol": symbol,
                    "side": "SELL",
                    "quantity": quantity,
                    "reason": "當日無行情行，交易狀態無法確認",
                })
            continue
        minimum, step = order_constraints(
            row, "SELL", context.market,
            allow_fallback=not context.use_effective_schedules,
        )
        quantity = round_order_quantity(
            quantity, minimum, step,
            allow_full_liquidation=True, full_position_shares=current,
        )
        if quantity <= 0:
            continue
        eligible, reason = status_is_sell_eligible(
            row, context.market, require_order_rules=context.use_effective_schedules,
        )
        if not eligible:
            context.blocked_orders.append({
                "trade_date": day_date, "symbol": symbol, "side": "SELL", "quantity": quantity, "reason": reason,
            })
            continue
        limit_reason = price_limit_block(
            row, row.get("previous_close"), "SELL", context.market,
            require_quote_bounds=context.use_effective_schedules,
        )
        if limit_reason:
            context.blocked_orders.append({
                "trade_date": day_date, "symbol": symbol, "side": "SELL", "quantity": quantity,
                "reason": limit_reason,
            })
            continue
        reference = float(row["open"])
        fill_price = reference * (1.0 - context.slippage)
        notional = quantity * fill_price
        fee_row = context.scheduled_fees_by_date.get(day_date)
        fee_components = _fee_components(notional, "SELL", fee_row, context.costs)
        fees = sum(fee_components.values())
        acquisition_date = context.holding_since.get(symbol, "")
        if context.ledger is None:
            allocated_basis = context.cost_basis_cny.get(symbol, 0.0) * quantity / current if current else 0.0
            realized_pnl = notional - fees - allocated_basis
            cash += notional - fees
            context.holdings[symbol] = current - quantity
            context.cost_basis_cny[symbol] = max(
                0.0, context.cost_basis_cny.get(symbol, 0.0) - allocated_basis,
            )
        else:
            (entry,) = context.ledger.apply_fill(TradeFill(
                fill_id=f"bt-{day_date}-{symbol}-SELL-{context.trade_sequence_start + len(context.trades):08d}",
                trade_date=day_date,
                symbol=symbol,
                side="SELL",
                quantity=quantity,
                price_cny=Decimal(str(fill_price)),
                fees=tuple(FeeItem(name, Decimal(str(amount))) for name, amount in fee_components.items()),
            ))
            details = dict(entry.details)
            allocated_basis = float(Decimal(details["allocated_cost_basis_cny"]))
            realized_pnl = float(Decimal(details["realized_pnl_cny"]))
            cash = context.sync_ledger_projection()
        turnover += notional
        _append_trade(
            context, day_date, symbol, "SELL", quantity, reference, fill_price, notional,
            fees, fee_components, allocated_basis, realized_pnl, acquisition_date, fee_row, row,
        )
        if context.holdings.get(symbol, 0) <= 0:
            context.holdings.pop(symbol, None)
            context.cost_basis_cny.pop(symbol, None)
            context.holding_since.pop(symbol, None)

    for symbol, desired in target_shares.items():
        current = context.holdings.get(symbol, 0)
        quantity = desired - current
        row = day.loc[symbol] if symbol in day.index else None
        if row is None:
            if quantity > 0:
                context.blocked_orders.append({
                    "trade_date": day_date, "symbol": symbol, "side": "BUY", "quantity": quantity,
                    "reason": "當日無行情行，交易狀態無法確認",
                })
            continue
        minimum, step = order_constraints(
            row, "BUY", context.market,
            allow_fallback=not context.use_effective_schedules,
        )
        quantity = round_order_quantity(quantity, minimum, step)
        if quantity < minimum:
            continue
        eligible, reason = status_is_buy_eligible(
            row, context.market, require_order_rules=context.use_effective_schedules,
        )
        if not eligible:
            context.blocked_orders.append({
                "trade_date": day_date, "symbol": symbol, "side": "BUY", "quantity": quantity, "reason": reason,
            })
            continue
        limit_reason = price_limit_block(
            row, row.get("previous_close"), "BUY", context.market,
            require_quote_bounds=context.use_effective_schedules,
        )
        if limit_reason:
            context.blocked_orders.append({
                "trade_date": day_date, "symbol": symbol, "side": "BUY", "quantity": quantity,
                "reason": limit_reason,
            })
            continue
        reference = float(row["open"])
        fill_price = reference * (1.0 + context.slippage)
        while quantity >= minimum:
            notional = quantity * fill_price
            fee_row = context.scheduled_fees_by_date.get(day_date)
            fee_components = _fee_components(notional, "BUY", fee_row, context.costs)
            fees = sum(fee_components.values())
            if context.ledger is None:
                cash_sufficient = notional + fees <= cash
            else:
                cash_sufficient = Decimal(str(fill_price)) * quantity + Decimal(str(fees)) <= context.ledger.cash_cny
            if cash_sufficient:
                break
            quantity -= step
        if quantity < minimum:
            context.blocked_orders.append({
                "trade_date": day_date, "symbol": symbol, "side": "BUY", "quantity": desired - current,
                "reason": "可用現金不足，按買入單位縮減後仍無法成交",
            })
            continue
        notional = quantity * fill_price
        fee_row = context.scheduled_fees_by_date.get(day_date)
        fee_components = _fee_components(notional, "BUY", fee_row, context.costs)
        fees = sum(fee_components.values())
        if context.ledger is None:
            cash -= notional + fees
            context.holdings[symbol] = current + quantity
            context.cost_basis_cny[symbol] = context.cost_basis_cny.get(symbol, 0.0) + notional + fees
            context.holding_since.setdefault(symbol, day_date)
        else:
            sellable_from = context.next_open_session_by_date.get(day_date)
            if sellable_from is None:
                raise ValueError(f"{day_date} 买入成交缺少下一交易日历，无法确定 T+1 可卖日期")
            context.ledger.apply_fill(TradeFill(
                fill_id=f"bt-{day_date}-{symbol}-BUY-{context.trade_sequence_start + len(context.trades):08d}",
                trade_date=day_date,
                symbol=symbol,
                side="BUY",
                quantity=quantity,
                price_cny=Decimal(str(fill_price)),
                fees=tuple(FeeItem(name, Decimal(str(amount))) for name, amount in fee_components.items()),
                sellable_from=sellable_from,
            ))
            cash = context.sync_ledger_projection()
        turnover += notional
        _append_trade(
            context, day_date, symbol, "BUY", quantity, reference, fill_price, notional,
            fees, fee_components, 0.0, pd.NA, context.holding_since[symbol], fee_row, row,
        )

    return cash, turnover


def _fee_components(
    notional: float,
    side: str,
    fee_row: pd.Series | None,
    costs: dict[str, Any],
) -> dict[str, float]:
    """优先按有效日期费率计费；缺排期行时复用诊断配置费率。"""
    return (
        scheduled_fee_components(notional, side, fee_row)
        if fee_row is not None else calculate_configured_fee_components(notional, side, costs)
    )


def _append_trade(
    context: TargetExecutionContext,
    day_date: str,
    symbol: str,
    side: str,
    quantity: int,
    reference: float,
    fill_price: float,
    notional: float,
    fees: float,
    fee_components: Mapping[str, float],
    allocated_basis: float,
    realized_pnl: Any,
    acquisition_date: str,
    fee_row: pd.Series | None,
    market_row: pd.Series,
) -> None:
    """写入与原引擎同字段的模拟成交行和规则/费率来源。"""
    impact = quantity * (reference - fill_price) if side == "SELL" else quantity * (fill_price - reference)
    context.trades.append({
        "trade_date": day_date,
        "symbol": symbol,
        "side": side,
        "quantity": quantity,
        "reference_price": reference,
        "estimated_fill_price": fill_price,
        "notional_cny": notional,
        "fees_cny": fees,
        "commission_cny": fee_components["commission_cny"],
        "stamp_duty_cny": fee_components["stamp_duty_cny"],
        "transfer_fee_cny": fee_components["transfer_fee_cny"],
        "execution_impact_vs_reference_cny": impact,
        "allocated_cost_basis_cny": allocated_basis,
        "realized_pnl_cny": realized_pnl,
        "holding_since": acquisition_date,
        "reason": "目标排名/权重调整；次交易日开盘模拟" if side == "SELL" else "收盘排名入选；次交易日开盘模拟",
    })
    trade = context.trades[-1]
    if fee_row is not None:
        trade.update({"fee_source": fee_row["source"], "fee_valid_from": fee_row["valid_from"].date().isoformat()})
    if context.use_effective_schedules:
        trade.update({
            "market_rule_source": market_row["market_rule_source"],
            "market_rule_source_sha256": market_row["market_rule_source_sha256"],
            "market_rule_valid_from": pd.Timestamp(market_row["market_rule_valid_from"]).date().isoformat(),
        })
