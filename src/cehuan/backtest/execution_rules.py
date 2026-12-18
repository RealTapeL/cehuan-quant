"""模拟执行阶段共用的价格、费用和开盘资格规则。

这些函数只判断一条证券日行情能否按当前研究假设模拟执行，并计算配置回退费用；
它们不决定目标权重，也不代替有效日期交易规则或历史费率的证据校验。
"""
from __future__ import annotations

import math
from typing import Any

import pandas as pd


def calculate_configured_fee_components(
    notional: float,
    side: str,
    costs: dict[str, Any],
) -> dict[str, float]:
    """按回退配置拆分佣金、卖出印花税和过户费。

    `notional` 的单位为人民币元；费率及最低佣金来自回测配置，不代表核验后的历史制度
    或用户账户费率。买入不计印花税，其他费用项依配置计算。
    """
    commission = max(
        float(costs.get("minimum_commission_cny", 0.0)),
        notional * float(costs.get("commission_rate", 0.0)),
    )
    stamp = notional * float(costs.get("stamp_duty_sell_rate", 0.0)) if side == "SELL" else 0.0
    transfer = notional * float(costs.get("transfer_fee_rate", 0.0))
    return {
        "commission_cny": commission,
        "stamp_duty_cny": stamp,
        "transfer_fee_cny": transfer,
    }


def price_limit_block(
    row: pd.Series,
    previous_close: float | None,
    side: str,
    market: dict[str, Any],
    *,
    require_quote_bounds: bool = False,
) -> str | None:
    """根据前收盘、开盘价和适用涨跌幅阈值返回模拟交易阻断原因。

    `previous_close` 与 `row.open` 都是未复权价格。未知是否限价时沿用配置回退；
    调用方要求精确报价边界但关键数据缺失时，按保守策略返回阻断文本。
    """
    if previous_close is None or pd.isna(previous_close) or not math.isfinite(float(previous_close)) or float(previous_close) <= 0:
        if require_quote_bounds:
            return "计算价格约束缺少有效前收盘，按保守规则阻断"
        return None
    previous_close = float(previous_close)
    has_limit = row.get("has_price_limit", pd.NA)
    if pd.isna(has_limit):
        has_limit = bool(market.get("assume_price_limit_applies_when_unknown", True))
    if not bool(has_limit):
        if require_quote_bounds:
            return "当日无涨跌幅限制，但缺少适用的开盘报价边界数据，按保守规则阻断"
        return None
    pct_value = row.get("price_limit_pct", pd.NA)
    limit_pct = float(pct_value) if not pd.isna(pct_value) else float(market["default_price_limit_pct"])
    tick = float(market.get("price_tick_cny", 0.01))
    if side == "BUY" and float(row["open"]) >= previous_close * (1.0 + limit_pct) - tick / 2:
        return "开盘价触及配置涨停阈值，按保守规则不模拟买入"
    if side == "SELL" and float(row["open"]) <= previous_close * (1.0 - limit_pct) + tick / 2:
        return "开盘价触及配置跌停阈值，按保守规则不模拟卖出"
    return None


def require_code_change_open_eligibility(row: pd.Series, day_date: str, symbol: str) -> None:
    """核验代码变更迁移时可在开盘使用的报价和点时证券状态。

    只要求有效开盘价、已上市且非停牌；日线的完整 OHLC 质量由输入审计负责。
    状态未知时抛出 `ValueError`，避免在缺少身份事件执行条件时迁移持仓。
    """
    open_value = row.get("open")
    if pd.isna(open_value) or not math.isfinite(float(open_value)) or float(open_value) <= 0:
        raise ValueError(f"{day_date} {symbol} 生效日开盘价无效，不能迁移持仓")
    if pd.isna(row.get("is_suspended")) or bool(row["is_suspended"]):
        raise ValueError(f"{day_date} {symbol} 生效日停牌状态未知或为停牌，不能迁移持仓")
    if pd.isna(row.get("is_listed")) or not bool(row["is_listed"]):
        raise ValueError(f"{day_date} {symbol} 生效日上市状态未知或未上市，不能迁移持仓")
