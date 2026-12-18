"""回测执行规则共享函数的单元测试。"""

import pandas as pd

from cehuan.backtest.execution_rules import (
    calculate_configured_fee_components,
    price_limit_block,
)


def test_configured_fee_components_preserve_buy_sell_tax_treatment() -> None:
    costs = {
        "commission_rate": 0.0003,
        "minimum_commission_cny": 5.0,
        "stamp_duty_sell_rate": 0.001,
        "transfer_fee_rate": 0.00001,
    }

    assert calculate_configured_fee_components(10_000, "BUY", costs) == {
        "commission_cny": 5.0,
        "stamp_duty_cny": 0.0,
        "transfer_fee_cny": 0.1,
    }
    assert calculate_configured_fee_components(10_000, "SELL", costs) == {
        "commission_cny": 5.0,
        "stamp_duty_cny": 10.0,
        "transfer_fee_cny": 0.1,
    }


def test_price_limit_block_uses_unadjusted_open_and_previous_close() -> None:
    market = {
        "assume_price_limit_applies_when_unknown": True,
        "default_price_limit_pct": 0.1,
        "price_tick_cny": 0.01,
    }
    at_limit = pd.Series({"open": 11.0, "has_price_limit": True, "price_limit_pct": 0.1})
    below_limit = pd.Series({"open": 10.99, "has_price_limit": True, "price_limit_pct": 0.1})

    assert price_limit_block(at_limit, 10.0, "BUY", market) == "开盘价触及配置涨停阈值，按保守规则不模拟买入"
    assert price_limit_block(below_limit, 10.0, "BUY", market) is None
