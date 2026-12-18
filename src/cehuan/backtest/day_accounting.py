"""回测每日收盘/开盘边界上的公司行动与证券身份记账。

处理顺序与 `run_backtest` 中的日内执行顺序一致：代码身份迁移、送转阶段、
配股股份登记、分红应收支付、未完成合并阻断，最后应用兼容旧输入的身份事件。
本模块不生成普通买卖成交；账本快照同步由回测引擎提供回调完成。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Mapping, Sequence

import pandas as pd

from cehuan.accounting import PortfolioLedger, ShareDistributionEvent
from cehuan.backtest.event_scheduler import AccountingEventSchedule
from cehuan.backtest.execution_rules import require_code_change_open_eligibility


@dataclass
class DailyAccountingContext:
    """每日账务处理依赖的引擎状态引用。

    可变映射与列表由回测引擎持有，本对象只在事件生效时更新它们；`cash_value`
    和 `sync_ledger_projection` 回调保持账本为现金及持仓的唯一来源。
    """

    event_schedule: AccountingEventSchedule
    action_events: pd.DataFrame
    identity_events_by_date: Mapping[str, Sequence[Mapping[str, Any]]]
    ledger: PortfolioLedger | None
    holdings: dict[str, int]
    cost_basis_cny: dict[str, float]
    holding_since: dict[str, str]
    trades: list[dict[str, Any]]
    pending_targets: dict[str, float] | None
    transition_signal_ready_index: dict[str, int]
    last_prices: dict[str, float]
    last_price_dates: dict[str, str]
    last_price_sources: dict[str, str]
    last_price_global_indices: dict[str, int]
    active_distribution_claims: dict[str, ShareDistributionEvent]
    cash_value: Callable[[], float]
    sync_ledger_projection: Callable[[], None]
    lookback_sessions: int


class DailyAccountingEventProcessor:
    """按交易日阶段处理公司行动、代码变更与身份事件。"""

    def __init__(self, context: DailyAccountingContext) -> None:
        """绑定本次回测的事件表与可变账本投影。"""
        self.context = context

    def apply_session(
        self,
        trade_date: date,
        day: pd.DataFrame,
        day_date: str,
        global_index: int,
    ) -> list[dict[str, Any]]:
        """处理指定交易日进入模拟订单阶段前应结算的事件。

        返回按原顺序生成的证券事件流水；缺少生效日行情、事件权益或账本时抛错，
        让回测停止在不能解释的账务状态。
        """
        records: list[dict[str, Any]] = []
        self._apply_typed_code_changes(trade_date, day, day_date, global_index, records)
        self._apply_share_distribution_phases(trade_date, day_date, records)
        self._apply_rights_phases(trade_date, day_date, records)
        self._settle_dividends(trade_date)
        self._require_resolved_mergers(day_date)
        self._apply_legacy_identity_events(day, day_date, global_index, records)
        return records

    def _apply_typed_code_changes(
        self,
        trade_date: date,
        day: pd.DataFrame,
        day_date: str,
        global_index: int,
        records: list[dict[str, Any]],
    ) -> None:
        """将经核验的 1:1 代码变更作为账本事件迁移，不记普通成交。"""
        context = self.context
        for event in context.event_schedule.code_changes.get(trade_date, ()):
            if context.ledger is None:
                raise ValueError("代码变更账务事件仅支持 ledger_v2")
            old_symbol, new_symbol = event.old_symbol, event.new_symbol
            new_row = self._unique_row(day, new_symbol, day_date)
            if new_row is None:
                raise ValueError(f"{day_date} {new_symbol} 缺少代码变更生效日行情，不能验证身份迁移")
            require_code_change_open_eligibility(new_row, day_date, new_symbol)
            if old_symbol in day.index:
                raise ValueError(f"{day_date} 旧代码 {old_symbol} 与新代码行情同时存在，身份事件需人工核验")
            cash_before = context.cash_value()
            shares_before = context.holdings.get(old_symbol, 0)
            basis_before = context.cost_basis_cny.get(old_symbol, 0.0)
            trade_count_before = len(context.trades)
            context.ledger.apply_code_change(event, as_of=event.effective_date)
            context.sync_ledger_projection()
            if context.pending_targets is not None:
                context.pending_targets.pop(old_symbol, None)
                context.pending_targets.pop(new_symbol, None)
            if shares_before:
                context.transition_signal_ready_index[new_symbol] = global_index + context.lookback_sessions
            self._clear_last_price(old_symbol)
            records.append({
                "trade_date": day_date,
                "event_id": event.event_id,
                "event_type": "MIGRATE_POSITION" if shares_before else "NO_POSITION",
                "old_symbol": old_symbol,
                "new_symbol": new_symbol,
                "share_ratio": "1:1",
                "old_shares": shares_before,
                "new_shares": shares_before,
                "cost_basis_before_cny": basis_before,
                "cost_basis_after_cny": basis_before,
                "cash_before_cny": cash_before,
                "cash_after_cny": context.cash_value(),
                "trade_count_before": trade_count_before,
                "trade_count_after": len(context.trades),
                "signal_policy": f"new code starts a fresh {context.lookback_sessions}-session momentum window",
                "accounting_source": "typed_accounting_event_ledger_v2",
            })

    def _apply_share_distribution_phases(
        self,
        trade_date: date,
        day_date: str,
        records: list[dict[str, Any]],
    ) -> None:
        """依次过账送转生效、登记与可流通阶段。"""
        context = self.context
        schedule = context.event_schedule
        for event in schedule.distribution_effective.get(trade_date, ()):
            if context.ledger is None:
                raise ValueError("送转账务事件仅支持 ledger_v2")
            context.ledger.apply_share_distribution(event, as_of=event.effective_date)
            context.sync_ledger_projection()
            updated_claim = next(
                (item for item in context.ledger.claims if item.claim_id == f"distribution:{event.event_id}"),
                None,
            )
            if updated_claim is not None and updated_claim.status == "DISTRIBUTION_PENDING_REGISTRATION":
                context.active_distribution_claims[event.event_id] = event
            records.append({
                "trade_date": day_date,
                "event_id": event.event_id,
                "event_type": "SHARE_DISTRIBUTION_EFFECTIVE",
                "symbol": event.symbol,
                "registration_date": event.registration_date.isoformat(),
                "tradable_date": event.tradable_date.isoformat(),
                "cash_delta_cny": 0,
                "trade_or_commission_created": False,
                "accounting_source": "typed_accounting_event_ledger_v2",
            })

        for event in schedule.distribution_registrations.get(trade_date, ()):
            if event.registration_date == event.effective_date:
                continue
            if context.ledger is None:
                raise ValueError("送转账务事件仅支持 ledger_v2")
            claim = next(
                (item for item in context.ledger.claims if item.claim_id == f"distribution:{event.event_id}"),
                None,
            )
            if claim is None or claim.status == "CANCELLED":
                continue
            context.ledger.register_share_distribution(event, as_of=event.registration_date)
            context.active_distribution_claims.pop(event.event_id, None)
            context.sync_ledger_projection()
            records.append({
                "trade_date": day_date,
                "event_id": event.event_id,
                "event_type": "SHARE_DISTRIBUTION_REGISTRATION",
                "symbol": event.symbol,
                "registration_date": event.registration_date.isoformat(),
                "tradable_date": event.tradable_date.isoformat(),
                "cash_delta_cny": 0,
                "trade_or_commission_created": False,
                "accounting_source": "typed_accounting_event_ledger_v2",
            })

        for event in schedule.distribution_tradabilities.get(trade_date, ()):
            if context.ledger is None:
                raise ValueError("送转可流通阶段仅支持 ledger_v2")
            claim = next(
                (item for item in context.ledger.claims if item.claim_id == f"distribution:{event.event_id}"),
                None,
            )
            if claim is None or claim.status in {"CANCELLED", "DISTRIBUTION_NOT_YET_EFFECTIVE"}:
                continue
            context.ledger.mark_share_distribution_tradable(event, as_of=event.tradable_date)
            records.append({
                "trade_date": day_date,
                "event_id": event.event_id,
                "event_type": "SHARE_DISTRIBUTION_TRADABLE",
                "symbol": event.symbol,
                "tradable_date": event.tradable_date.isoformat(),
                "accounting_source": "typed_accounting_event_ledger_v2",
            })

    def _apply_rights_phases(self, trade_date: date, day_date: str, records: list[dict[str, Any]]) -> None:
        """登记配股股份并记录进入可交易阶段的事件。"""
        context = self.context
        for event in context.event_schedule.rights_registrations.get(trade_date, ()):
            if context.ledger is None:
                raise ValueError("配股股份登记仅支持 ledger_v2")
            claim = next(
                (item for item in context.ledger.claims if item.claim_id == f"rights:{event.event_id}"),
                None,
            )
            if claim is None or claim.status in {"CANCELLED", "RIGHTS_DISPOSITION_REQUIRED"}:
                continue
            context.ledger.allot_rights_shares(event, as_of=event.registration_date)
            context.sync_ledger_projection()
            records.append({
                "trade_date": day_date,
                "event_id": event.event_id,
                "event_type": "RIGHTS_SHARES_REGISTERED",
                "symbol": event.symbol,
                "registration_date": event.registration_date.isoformat(),
                "tradable_date": event.tradable_date.isoformat(),
                "accounting_source": "typed_accounting_event_ledger_v2",
            })

        for event in context.event_schedule.rights_tradabilities.get(trade_date, ()):
            records.append({
                "trade_date": day_date,
                "event_id": event.event_id,
                "event_type": "RIGHTS_SHARES_TRADABLE",
                "symbol": event.symbol,
                "tradable_date": event.tradable_date.isoformat(),
                "accounting_source": "typed_accounting_event_ledger_v2",
            })

    def _settle_dividends(self, trade_date: date) -> None:
        """在模拟订单前结算当日到期且已经登记的现金分红应收。"""
        context = self.context
        for event in context.event_schedule.dividend_payments.get(trade_date, ()):
            receivable_id = f"dividend:{event.event_id}"
            if context.ledger is None or event.payable_date == event.ex_date:
                continue
            if any(item.receivable_id == receivable_id for item in context.ledger.snapshot().receivables):
                context.ledger.settle_receivable(receivable_id, settled_on=event.payable_date)
                context.sync_ledger_projection()

    def _require_resolved_mergers(self, day_date: str) -> None:
        """对最后交易日后仍有旧股持仓的未完成合并停止净值计算。"""
        for action in self.context.action_events.to_dict(orient="records"):
            old_symbol = str(action["old_symbol"])
            shares = self.context.holdings.get(old_symbol, 0)
            if day_date > str(action["old_last_trade_date"]) and shares > 0:
                raise ValueError(
                    f"正式/研究净值中止：{old_symbol} 在 {day_date} 仍有 {shares} 股，"
                    f"涉及未完成公司行动 {action['event_id']}；个人最终获配数与可估值权益未核实，"
                    "不得沿用旧股收盘价或按现金补尾继续计算"
                )

    def _apply_legacy_identity_events(
        self,
        day: pd.DataFrame,
        day_date: str,
        global_index: int,
        records: list[dict[str, Any]],
    ) -> None:
        """应用兼容旧身份事件表中的代码迁移记录。"""
        context = self.context
        for event in context.identity_events_by_date.get(day_date, ()):
            old_symbol = str(event["old_symbol"])
            new_symbol = str(event["new_symbol"])
            cash_before = context.cash_value()
            trade_count_before = len(context.trades)
            new_row = self._unique_row(day, new_symbol, day_date)
            if new_row is None:
                raise ValueError(f"{day_date} {new_symbol} 缺少代码变更生效日行情，不能验证身份迁移")
            require_code_change_open_eligibility(new_row, day_date, new_symbol)
            if old_symbol in day.index:
                raise ValueError(f"{day_date} 旧代码 {old_symbol} 与新代码行情同时存在，身份事件需人工核验")

            old_shares = int(context.holdings.pop(old_symbol, 0))
            old_basis = float(context.cost_basis_cny.pop(old_symbol, 0.0))
            old_holding_since = context.holding_since.pop(old_symbol, "")
            ratio = float(event["share_ratio"])
            raw_new_shares = old_shares * ratio
            new_shares = int(round(raw_new_shares))
            if not math.isclose(raw_new_shares, new_shares, rel_tol=0.0, abs_tol=1e-9):
                raise ValueError(
                    f"{day_date} {old_symbol}->{new_symbol} 转换后产生非整数股；需先实现公司行动尾差记账"
                )
            if new_shares:
                context.holdings[new_symbol] = context.holdings.get(new_symbol, 0) + new_shares
                context.cost_basis_cny[new_symbol] = context.cost_basis_cny.get(new_symbol, 0.0) + old_basis
                existing_since = context.holding_since.get(new_symbol, "")
                candidates = [value for value in (existing_since, old_holding_since) if value]
                context.holding_since[new_symbol] = min(candidates) if candidates else day_date
                context.transition_signal_ready_index[new_symbol] = global_index + context.lookback_sessions
            self._clear_last_price(old_symbol)
            records.append({
                "trade_date": day_date,
                "event_id": str(event["event_id"]),
                "event_type": "MIGRATE_POSITION" if old_shares else "NO_POSITION",
                "old_symbol": old_symbol,
                "new_symbol": new_symbol,
                "share_ratio": ratio,
                "old_shares": old_shares,
                "new_shares": new_shares,
                "cost_basis_before_cny": old_basis,
                "cost_basis_after_cny": context.cost_basis_cny.get(new_symbol, 0.0) if new_shares else 0.0,
                "holding_since": context.holding_since.get(new_symbol, "") if new_shares else "",
                "cash_before_cny": cash_before,
                "cash_after_cny": context.cash_value(),
                "trade_count_before": trade_count_before,
                "trade_count_after": len(context.trades),
                "signal_policy": f"new code starts a fresh {context.lookback_sessions}-session momentum window",
            })

    def _clear_last_price(self, symbol: str) -> None:
        """移除旧身份的延迟估值，避免迁移后沿用旧代码行情。"""
        context = self.context
        context.last_prices.pop(symbol, None)
        context.last_price_dates.pop(symbol, None)
        context.last_price_sources.pop(symbol, None)
        context.last_price_global_indices.pop(symbol, None)

    @staticmethod
    def _unique_row(day: pd.DataFrame, symbol: str, day_date: str) -> pd.Series | None:
        """取得当日唯一行情行；重复行触发身份事件时必须停止。"""
        row = day.loc[symbol] if symbol in day.index else None
        if isinstance(row, pd.DataFrame):
            raise ValueError(f"{day_date} {symbol} 的日线不唯一，不能执行身份迁移")
        return row
