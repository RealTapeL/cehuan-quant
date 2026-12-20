"""策环测试模块：验证信号、候选计划、回测约束、数据时间边界与研究安全门控。 测试均应使用受控夹具，不访问真实券商；涉及网络的分支由测试替身隔离。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from cehuan.backtest.engine import run_backtest
from cehuan.config import load_config
from cehuan.data.adjustment import select_signal_prices
from cehuan.data.akshare_adapter import normalize_akshare_history, normalize_tencent_history
from cehuan.data.calendar import next_open_session, validate_bars_against_calendar
from cehuan.data.canonical import canonical_symbol, read_bars
from cehuan.data.pool import fetch_pool_daily
from cehuan.data.quality import check_data_quality
from cehuan.data.security_identity import read_security_identity_events
from cehuan.review.reconcile import (
    compare_plan_and_fills,
    compare_positions_to_plan,
    read_fills,
    read_positions,
)
from cehuan.research.baseline_diagnostics import run_baseline_sensitivity
from cehuan.research.qlib_bridge import calculate_qlib_momentum
from cehuan.signals.plan import PlanReadinessError, generate_plan
from cehuan.signals.strategy import add_momentum


def bars(days: int = 16, locked_buy_day: int | None = None, st_unknown: bool = False) -> pd.DataFrame:
    """测试辅助函数，用于行情。 参数：`days`：日期场景输入；`locked_buy_day`：锁定买入日场景输入；`st_unknown`：ST状态未知场景输入。 返回：pd.DataFrame，供调用处构造夹具或断言复用。"""
    rows = []
    start = date(2025, 1, 1)
    for symbol, drift, initial in [("SIM001", 0.25, 10.0), ("SIM002", -0.05, 30.0)]:
        closes = [initial + drift * index for index in range(days)]
        for index, close in enumerate(closes):
            previous = closes[max(0, index - 1)]
            open_price = previous
            high = max(open_price, close) + 0.05
            low = min(open_price, close) - 0.05
            if symbol == "SIM001" and locked_buy_day == index:
                open_price = previous * 1.10
                close = open_price
                high = open_price
                low = open_price
            rows.append({
                "trade_date": (start + timedelta(days=index)).isoformat(),
                "symbol": symbol,
                "name": symbol,
                "open": round(open_price, 2),
                "high": round(high, 2),
                "low": round(low, 2),
                "close": round(close, 2),
                "adjusted_close": round(close, 4),
                "volume_shares": 100000,
                "amount_cny": close * 100000,
                "is_listed": True,
                "is_suspended": False,
                "is_st": pd.NA if st_unknown else False,
                "has_price_limit": True,
                "price_limit_pct": 0.10,
                "buy_min_shares": 100,
                "buy_step_shares": 100,
                "sell_min_shares": 100,
                "sell_step_shares": 100,
                "board": "synthetic_main_board_assumption",
                "market_rule_source": "synthetic_test_assumption",
                "market_rule_valid_from": "2025-01-01",
                "data_source": "synthetic_demo_generator",
            })
    return pd.DataFrame(rows)


def test_signal_is_executed_no_earlier_than_next_session_open() -> None:
    """验证收盘信号最早只能在下一交易日开盘执行。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    result = run_backtest(bars(), 100_000, config)
    trade_dates = result["trades"]["trade_date"].tolist()
    expected_first_order = (date(2025, 1, 1) + timedelta(days=4)).isoformat()
    assert trade_dates[0] == expected_first_order
    assert (result["trades"].loc[result["trades"]["side"] == "BUY", "quantity"] % 100 == 0).all()
    trust = result["metrics"]["research_trust"]
    assert trust["historical_availability_and_vendor_vintage"]["status"] == "UNVERIFIED"
    assert trust["market_rule_coverage"]["status"] == "FALLBACK_USED"
    assert trust["corporate_action_coverage"]["status"] == "UNVERIFIED_COVERAGE"
    assert trust["formal_baseline"]["status"] == "NOT_READY"
    candidate_pool = result["candidate_pool"]
    assert not candidate_pool.empty
    assert {"signal_date", "execution_date", "symbol", "momentum", "rank", "selected_target"}.issubset(candidate_pool.columns)
    assert candidate_pool["rank"].gt(0).all()
    assert (candidate_pool["selected_target"] == candidate_pool["rank"].le(1)).all()


def test_h1_filter_changes_only_candidate_selection_and_does_not_lock_held_position_sells() -> None:
    """验证 H1 只改变新候选筛选；已有持仓卖出仍独立检查，不会被 H1 锁住。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    data = bars(18)
    suspension_day = sorted(data["trade_date"].unique())[5]
    data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] == suspension_day), "is_suspended"] = True
    calendar = pd.DataFrame({
        "trade_date": sorted(data["trade_date"].unique()),
        "is_open": True,
        "source": "synthetic_h1_test_calendar",
    })
    baseline = run_backtest(data, 100_000, config)
    unfiltered = run_backtest(data, 100_000, config, h1_calendar=calendar)
    filtered = run_backtest(
        data, 100_000, config,
        h1_suspension_filter=True,
        h1_calendar=calendar,
    )

    # Merely supplying a calendar or adding the opt-in API must not alter the
    # original strategy's fills, candidate rows, or NAV.
    assert baseline["trades"][["trade_date", "symbol", "side", "quantity"]].equals(
        unfiltered["trades"][["trade_date", "symbol", "side", "quantity"]]
    )
    assert baseline["candidate_pool"][["signal_date", "symbol", "rank", "selected_target"]].equals(
        unfiltered["candidate_pool"][["signal_date", "symbol", "rank", "selected_target"]]
    )
    assert baseline["equity_curve"]["equity_cny"].equals(unfiltered["equity_curve"]["equity_cny"])

    audit = filtered["h1_candidate_audit"]
    signal_after_suspension = sorted(audit["signal_date"].unique())[1]
    rejected = audit.loc[
        audit["signal_date"].eq(signal_after_suspension) & audit["symbol"].eq("SIM001")
    ].iloc[0]
    assert rejected["h1_status"] == "EXCLUDED"
    assert "SUSPENDED_IN_WINDOW" in rejected["h1_reasons"]
    baseline_target = baseline["candidate_pool"].loc[
        baseline["candidate_pool"]["signal_date"].eq(signal_after_suspension)
        & baseline["candidate_pool"]["symbol"].eq("SIM001")
    ].iloc[0]
    h1_target = filtered["candidate_pool"].loc[
        filtered["candidate_pool"]["signal_date"].eq(signal_after_suspension)
        & filtered["candidate_pool"]["symbol"].eq("SIM001")
    ].iloc[0]
    assert bool(baseline_target["selected_target"])
    assert not bool(h1_target["selected_target"])
    assert filtered["metrics"]["candidate_filter_mode"] == "H1_SUSPENSION_WINDOW"
    assert filtered["metrics"]["candidate_filter_calendar_sha256"]
    # SIM001 was bought before the later suspension entered the observation
    # window; H1 removes it from new targets, while the normal sell path exits
    # the existing holding once sell-side status permits.
    sells = filtered["trades"].loc[
        filtered["trades"]["symbol"].eq("SIM001") & filtered["trades"]["side"].eq("SELL")
    ]
    assert not sells.empty
    assert filtered["metrics"]["research_trust"]["formal_baseline"]["status"] == "NOT_READY"
    assert set(filtered["h1_candidate_audit"]["symbol"]).issubset(set(baseline["candidate_pool"]["symbol"]))

    with pytest.raises(ValueError, match="H1 停牌窗口过滤尚未通过正式 readiness"):
        run_backtest(
            data, 100_000, config,
            formal=True,
            h1_suspension_filter=True,
            h1_calendar=calendar,
        )


@pytest.mark.parametrize(
    ("sell_status", "expected_reason"),
    [(True, "停牌"), (pd.NA, "停牌状态未知")],
    ids=["currently-suspended", "current-suspension-unknown"],
)
def test_h1_excluded_existing_target_uses_independent_sell_status_gate(
    sell_status: object,
    expected_reason: str,
) -> None:
    """验证H1排除已有目标使用独立卖出状态门控。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`sell_status`：卖出状态场景输入；`expected_reason`：预期原因场景输入。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    data = bars(18)
    dates = sorted(data["trade_date"].unique())
    data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] == dates[5]), "is_suspended"] = True
    if pd.isna(sell_status):
        data["is_suspended"] = data["is_suspended"].astype("boolean")
    data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] == dates[7]), "is_suspended"] = sell_status
    calendar = pd.DataFrame({
        "trade_date": dates,
        "is_open": True,
        "source": "synthetic_h1_sell_gate_calendar",
    })

    result = run_backtest(
        data, 100_000, config,
        h1_suspension_filter=True,
        h1_calendar=calendar,
    )
    audit = result["h1_candidate_audit"]
    second_signal = sorted(audit["signal_date"].unique())[1]
    h1_row = result["candidate_pool"].loc[
        result["candidate_pool"]["signal_date"].eq(second_signal)
        & result["candidate_pool"]["symbol"].eq("SIM001")
    ].iloc[0]
    assert h1_row["h1_status"] == "EXCLUDED"
    assert not bool(h1_row["selected_target"])

    blocked = result["blocked_orders"]
    blocked_sell = blocked.loc[
        blocked["trade_date"].eq(dates[7])
        & blocked["symbol"].eq("SIM001")
        & blocked["side"].eq("SELL")
    ]
    assert not blocked_sell.empty
    assert expected_reason in blocked_sell.iloc[0]["reason"]
    assert not (
        result["trades"]["trade_date"].eq(dates[7])
        & result["trades"]["symbol"].eq("SIM001")
        & result["trades"]["side"].eq("SELL")
    ).any()


def test_h1_filter_excludes_unknown_suspension_without_treating_it_as_normal() -> None:
    """验证 H1 将停牌状态未知的证券排除在新买候选之外，不把未知当作未停牌。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    from cehuan.research.hypothesis_prototypes import filter_h1_candidate_pool

    data = bars(12)
    data["is_suspended"] = data["is_suspended"].astype("boolean")
    data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] == "2025-01-10"), "is_suspended"] = pd.NA
    signal_date = "2025-01-12"
    calendar = pd.DataFrame({
        "trade_date": sorted(data["trade_date"].unique()),
        "is_open": True,
        "source": "synthetic_h1_test_calendar",
    })
    baseline_candidates = pd.DataFrame([
        {"symbol": "SIM001", "momentum": 0.5, "rank": 1},
        {"symbol": "SIM002", "momentum": 0.4, "rank": 2},
    ])
    eligible, audit = filter_h1_candidate_pool(
        baseline_candidates, data, calendar,
        signal_date=signal_date, lookback_sessions=3,
    )
    sim001 = audit.loc[audit["symbol"].eq("SIM001")].iloc[0]
    assert sim001["h1_status"] == "EXCLUDED"
    assert "SUSPENSION_UNKNOWN" in sim001["h1_reasons"]
    assert "SIM001" not in set(eligible["symbol"])


def test_h1_filter_does_not_treat_missing_or_duplicate_bars_as_unsuspended() -> None:
    """验证行情缺失或重复时，H1 不把证券当作已确认未停牌。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    from cehuan.research.hypothesis_prototypes import filter_h1_candidate_pool

    data = bars(12)
    calendar = pd.DataFrame({
        "trade_date": sorted(data["trade_date"].unique()),
        "is_open": True,
        "source": "synthetic_h1_test_calendar",
    })
    baseline_candidates = pd.DataFrame([{"symbol": "SIM001", "momentum": 0.5, "rank": 1}])
    missing_date = "2025-01-10"
    missing_eligible, missing_audit = filter_h1_candidate_pool(
        baseline_candidates,
        data.loc[~((data["symbol"] == "SIM001") & (data["trade_date"] == missing_date))],
        calendar,
        signal_date="2025-01-12",
        lookback_sessions=3,
    )
    assert missing_eligible.empty
    assert "MISSING_SESSION" in missing_audit.iloc[0]["h1_reasons"]

    duplicated_data = pd.concat([data, data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] == missing_date)]])
    duplicate_eligible, duplicate_audit = filter_h1_candidate_pool(
        baseline_candidates,
        duplicated_data,
        calendar,
        signal_date="2025-01-12",
        lookback_sessions=3,
    )
    assert duplicate_eligible.empty
    assert "DUPLICATE_SESSION" in duplicate_audit.iloc[0]["h1_reasons"]


def test_ledger_shadow_matches_legacy_cash_shares_and_daily_nav_without_events():
    """验证没有公司行动时，影子账本的现金、股数和逐日净值与旧账务路径一致。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    data = bars()
    data["symbol"] = data["symbol"].replace({"SIM001": "SZ000001", "SIM002": "SZ000002"})
    result = run_backtest(
        data, 100_000, config,
        security_identity_events=pd.DataFrame(),
        corporate_actions=pd.DataFrame(),
        accounting_mode="ledger_shadow",
    )

    shadow = result["accounting_shadow"]
    assert shadow["status"] == "MATCHED"
    assert shadow["fills_replayed"] == result["metrics"]["trade_count"]
    assert result["metrics"]["accounting_mode"] == "ledger_shadow"
    assert set(result["accounting_daily_comparison"]["status"]) == {"MATCHED"}
    assert result["accounting_daily_comparison"]["cash_delta_cny"].abs().max() <= 0.01
    assert result["accounting_daily_comparison"]["equity_delta_cny"].abs().max() <= 0.01
    assert len(result["accounting_journal"]) == shadow["fills_replayed"]


def test_ledger_shadow_rejects_events_and_formal_mode():
    """验证账本影子拒绝事件与正式模式。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    events = read_security_identity_events()

    with pytest.raises(ValueError, match="无身份变更、无公司行动"):
        run_backtest(
            _code_change_bars(), 100_000, config,
            security_identity_events=events,
            corporate_actions=pd.DataFrame(),
            accounting_mode="ledger_shadow",
        )
    with pytest.raises(ValueError, match="不能用于 formal"):
        run_backtest(
            bars(), 100_000, config,
            security_identity_events=pd.DataFrame(),
            corporate_actions=pd.DataFrame(),
            accounting_mode="ledger_shadow",
            formal=True,
        )


def test_ledger_v2_uses_accounting_ledger_as_state_source_for_research_fills():
    """验证账本v2使用账务账本为状态来源针对研究成交。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    data = bars()
    data["symbol"] = data["symbol"].replace({"SIM001": "SZ000001", "SIM002": "SZ000002"})
    legacy = run_backtest(
        data, 100_000, config,
        security_identity_events=pd.DataFrame(),
        corporate_actions=pd.DataFrame(),
    )
    ledger_result = run_backtest(
        data, 100_000, config,
        security_identity_events=pd.DataFrame(),
        corporate_actions=pd.DataFrame(),
        accounting_mode="ledger_v2",
    )

    assert ledger_result["metrics"]["accounting_mode"] == "ledger_v2"
    assert ledger_result["metrics"]["result_type"] == "research_backtest_not_simulated_or_real_account"
    assert ledger_result["trades"][['trade_date', 'symbol', 'side', 'quantity']].equals(
        legacy["trades"][['trade_date', 'symbol', 'side', 'quantity']]
    )
    assert (ledger_result["equity_curve"]["equity_cny"] - legacy["equity_curve"]["equity_cny"]).abs().max() <= 0.01
    assert (ledger_result["equity_curve"]["cash_cny"] - legacy["equity_curve"]["cash_cny"]).abs().max() <= 0.01
    assert len(ledger_result["accounting_journal"]) == len(ledger_result["trades"])
    assert sum(lot.total_shares for lot in ledger_result["accounting_snapshot"].positions) == int(
        ledger_result["open_positions"]["shares"].sum()
    )


def test_ledger_v2_stops_on_missing_held_price_unless_stale_age_is_configured():
    """验证账本v2停止在缺失已持有价格除非过期时长已配置。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    data = bars()
    data["symbol"] = data["symbol"].replace({"SIM001": "SZ000001", "SIM002": "SZ000002"})
    missing_day = sorted(data["trade_date"].unique())[8]
    data = data.loc[~((data["symbol"] == "SZ000001") & (data["trade_date"] == missing_day))].copy()
    kwargs = {
        "security_identity_events": pd.DataFrame(),
        "corporate_actions": pd.DataFrame(),
        "accounting_mode": "ledger_v2",
    }

    with pytest.raises(ValueError, match="无法计算可信 NAV"):
        run_backtest(data, 100_000, config, **kwargs)

    config["backtest"]["max_stale_price_age_sessions"] = 1
    result = run_backtest(data, 100_000, config, **kwargs)
    assert result["metrics"]["valuation_max_stale_age_sessions"] == 1


def test_backtest_reports_ordered_development_validation_test_periods() -> None:
    """验证回测报告有序开发校验区间。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    result = run_backtest(bars(40), 100_000, config)
    evaluation = result["metrics"]["chronological_evaluation"]
    periods = evaluation["periods"]
    assert evaluation["available"] is True
    assert periods["development"]["end"] < periods["validation"]["start"]
    assert periods["validation"]["end"] < periods["test"]["start"]
    assert periods["test"]["trade_count"] >= 0


def test_backtest_uses_independent_configured_index_benchmark():
    """验证回测使用独立已配置索引基准。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["benchmark"]["symbol"] = "SH000300"
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    stock_data = bars(16)
    index_data = stock_data.drop_duplicates("trade_date").copy().sort_values("trade_date")
    index_data["symbol"] = "SH000300"
    index_data["name"] = "CSI 300"
    index_data["open"] = 100.0
    index_data["high"] = [100 + i for i in range(len(index_data))]
    index_data["low"] = 100.0
    index_data["close"] = [100 + i for i in range(len(index_data))]
    index_data["adjusted_close"] = index_data["close"]
    index_data["is_listed"] = False
    index_data["is_suspended"] = False
    index_data["is_st"] = False
    index_data["has_price_limit"] = False
    index_data["data_source"] = "synthetic_index_test"

    result = run_backtest(stock_data, 100_000, config, benchmark_frame=index_data)

    expected_return = float(index_data["adjusted_close"].iloc[-1] / index_data["adjusted_close"].iloc[0] - 1)
    assert result["metrics"]["benchmark_method"] == "configured_index_close_return:SH000300"
    assert abs(result["metrics"]["peer_benchmark_return"] - expected_return) < 1e-12
    assert abs(result["metrics"]["benchmark_return"] - expected_return) < 1e-12
    assert "SH000300" not in result["metrics"]["universe_symbols"]
    assert result["metrics"]["benchmark_data_version_sha256"]
    assert any("价格指数" in item for item in result["metrics"]["limitations"])
    assert not any("输入股票池等权" in item for item in result["metrics"]["limitations"])


def test_equal_weight_benchmark_uses_adjusted_close_across_ex_dividend_gap():
    """除息日原始收盘跳空不应被误算成等权基准亏损。"""
    from cehuan.backtest.benchmark import build_benchmark_curves

    data = bars(2)
    first_date, ex_date = sorted(data["trade_date"].unique())
    data.loc[data["trade_date"] == first_date, ["close", "adjusted_close"]] = [100.0, 100.0]
    data.loc[data["trade_date"] == ex_date, ["close", "adjusted_close"]] = [90.0, 100.0]
    result = build_benchmark_curves(
        curve=pd.DataFrame({"trade_date": [ex_date], "equity_cny": [100_000.0]}),
        data=data,
        config={"benchmark": {"symbol": ""}},
        market=load_config()["market"],
        checkpoint=None,
        benchmark_frame=None,
    )

    assert result.method.startswith("equal-weight eligible input symbols adjusted_close")
    assert result.values.tolist() == [100_000.0]


def test_equal_weight_benchmark_blocks_comparison_when_adjusted_close_is_missing():
    """合格证券缺少复权价时保留交易结果，但阻断基准比较且不缩小分母。"""
    from cehuan.backtest.benchmark import build_benchmark_curves

    data = bars(2)
    first_date, ex_date = sorted(data["trade_date"].unique())
    data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] == first_date), "adjusted_close"] = pd.NA
    result = build_benchmark_curves(
        curve=pd.DataFrame({"trade_date": [ex_date], "equity_cny": [100_000.0]}),
        data=data,
        config={"benchmark": {"symbol": ""}},
        market=load_config()["market"],
        checkpoint=None,
        benchmark_frame=None,
    )

    assert result.values.empty
    assert result.gaps == ("SIM001 2025-01-02: 缺少当日或前一开市日 adjusted_close",)


@pytest.mark.parametrize("drop_position", [5, -1], ids=["middle-session", "last-session"])
def test_backtest_rejects_missing_configured_benchmark_session(drop_position):
    """验证回测拒绝缺失已配置基准交易日。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`drop_position`：代码标识“drop”（含义待核实）持仓场景输入。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["benchmark"]["symbol"] = "SH000300"
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    stock_data = bars(16)
    index_data = stock_data.drop_duplicates("trade_date").copy().sort_values("trade_date")
    missing_date = index_data.iloc[drop_position]["trade_date"]
    index_data = index_data.loc[index_data["trade_date"] != missing_date].copy()
    index_data["symbol"] = "SH000300"
    index_data["name"] = "CSI 300"
    index_data["is_listed"] = False
    index_data["is_st"] = False
    index_data["has_price_limit"] = False
    index_data["data_source"] = "synthetic_index_test"

    with pytest.raises(ValueError, match=f"基准数据缺少评价区间交易日：{missing_date}"):
        run_backtest(stock_data, 100_000, config, benchmark_frame=index_data)


def test_existing_st_position_can_be_exited_but_is_not_a_new_buy_candidate():
    """验证已有ST状态持仓可以退出但不新买入候选。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    data = bars(16)
    data["is_st"] = False
    last_day = data["trade_date"].max()
    data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] == last_day), "is_st"] = True
    data["buy_min_shares"] = pd.NA
    data["buy_step_shares"] = pd.NA
    positions = pd.DataFrame([{
        "symbol": "SIM001", "shares": 500, "available_to_sell": 500, "average_cost": 10.0,
    }])

    plan = generate_plan(data, 100_000, config, positions=positions, purpose="SYNTHETIC_DIAGNOSTIC")

    held = plan.loc[plan["symbol"] == "SIM001"].iloc[0]
    assert held["action"] == "SELL"
    assert held["planned_shares"] == 500
    assert "ST 等状态可按卖出规则退出" in held["major_risks"]


def test_backtest_sells_existing_holding_after_it_becomes_st():
    """验证回测卖出已有持仓之后其变为ST状态。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    data = bars(16)
    data["is_st"] = False
    st_start_date = data.loc[data["trade_date"] == data["trade_date"].drop_duplicates().iloc[6], "trade_date"].iloc[0]
    data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] >= st_start_date), "is_st"] = True

    result = run_backtest(data, 100_000, config)

    sim001_trades = result["trades"].loc[result["trades"]["symbol"] == "SIM001"]
    assert "BUY" in sim001_trades["side"].tolist()
    assert "SELL" in sim001_trades["side"].tolist()
    assert sim001_trades.loc[sim001_trades["side"] == "SELL", "trade_date"].min() > st_start_date


def _code_change_bars(days: int = 20, event_index: int = 6) -> pd.DataFrame:
    """私有测试辅助函数，用于代码变更行情。 参数：`days`：日期场景输入；`event_index`：事件索引场景输入。 返回：pd.DataFrame，供调用处构造夹具或断言复用。"""
    data = bars(days)
    rows = data.loc[data["symbol"] == "SIM001"].copy().sort_values("trade_date")
    dates = rows["trade_date"].tolist()
    rows.loc[rows.index[:event_index], "symbol"] = "SZ300114"
    rows.loc[rows.index[event_index:], "symbol"] = "SZ302132"
    # The successor starts with its own price history and turns down, so the
    # first fresh signal can later request an exit without splicing old prices.
    successor_indices = rows.index[event_index:]
    start_price = float(rows.loc[successor_indices[0], "close"])
    for offset, row_index in enumerate(successor_indices):
        close = round(start_price - 0.25 * offset, 2)
        open_price = close if offset == 0 else round(start_price - 0.25 * (offset - 1), 2)
        rows.loc[row_index, ["open", "high", "low", "close", "adjusted_close"]] = [
            open_price, max(open_price, close) + 0.05, min(open_price, close) - 0.05, close, close,
        ]
    data = data.loc[data["symbol"] != "SIM001"].copy()
    return pd.concat([data, rows], ignore_index=True).sort_values(["trade_date", "symbol"]).reset_index(drop=True)


def test_backtest_migrates_holding_without_trade_or_fee_and_sells_successor_after_fresh_signal():
    """验证回测迁移持仓缺少交易或费用与卖出承继代码之后新鲜信号。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({
        "lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1,
        "max_position_weight": 0.8, "max_total_exposure": 0.8,
    })
    data = _code_change_bars()
    signalled = add_momentum(data, 3)
    successor_signal = signalled.loc[signalled["symbol"] == "SZ302132", "momentum"]
    assert successor_signal.iloc[:3].isna().all()
    assert pd.notna(successor_signal.iloc[3])
    events = read_security_identity_events()
    events["effective_date"] = "2025-01-07"
    result = run_backtest(data, 100_000, config, security_identity_events=events)

    migration = result["security_events"].loc[
        result["security_events"]["event_type"] == "MIGRATE_POSITION"
    ].iloc[0]
    event_day = migration["trade_date"]
    assert migration["old_symbol"] == "SZ300114"
    assert migration["new_symbol"] == "SZ302132"
    assert migration["old_shares"] == migration["new_shares"]
    assert migration["cost_basis_before_cny"] == migration["cost_basis_after_cny"]
    assert migration["cash_before_cny"] == migration["cash_after_cny"]
    assert migration["trade_count_before"] == migration["trade_count_after"]
    assert not result["trades"].loc[result["trades"]["trade_date"] == event_day, "symbol"].eq("SZ302132").any()
    assert not (
        result["trades"]["symbol"].eq("SZ300114")
        & result["trades"]["trade_date"].ge(event_day)
    ).any()

    successor_trades = result["trades"].loc[result["trades"]["symbol"] == "SZ302132"]
    assert successor_trades["side"].tolist() == ["SELL"]
    assert successor_trades.iloc[0]["quantity"] == migration["new_shares"]
    assert successor_trades.iloc[0]["allocated_cost_basis_cny"] == migration["cost_basis_after_cny"]
    dates = sorted(data["trade_date"].unique().tolist())
    assert dates.index(successor_trades.iloc[0]["trade_date"]) > dates.index(event_day) + config["strategy"]["lookback_sessions"]
    assert successor_trades.iloc[0]["holding_since"] < event_day
    assert pd.notna(successor_trades.iloc[0]["realized_pnl_cny"])


def test_backtest_records_no_position_for_registered_event_without_fake_order():
    """验证回测记录没有持仓针对已登记事件缺少模拟订单。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 20, "max_positions": 1})
    events = pd.DataFrame([{
        "event_id": "TEST-1", "event_type": "CODE_CHANGE_1_TO_1",
        "old_symbol": "SZ300114", "new_symbol": "SZ302132",
        "effective_date": "2025-01-07", "share_ratio": "1.0",
        "ratio_basis": "old_shares_to_new_shares", "security_identity": "test issuer",
        "event_status": "CONFIRMED", "evidence_type": "test_fixture",
        "evidence_url": "https://example.invalid/test", "evidence_summary": "test event",
    }])
    data = _code_change_bars()
    # Start the backtest after the old-code history so there is no old holding.
    data = data.loc[data["trade_date"] >= "2025-01-07"].copy()
    data.loc[data["symbol"] == "SZ300114", "symbol"] = "SZ302132"
    result = run_backtest(data, 100_000, config, security_identity_events=events)
    event = result["security_events"].iloc[0]
    assert event["event_type"] == "NO_POSITION"
    assert event["old_shares"] == event["new_shares"] == 0
    assert not ((result["trades"]["trade_date"] == "2025-01-07") & result["trades"]["symbol"].isin(["SZ300114", "SZ302132"])).any()


def test_backtest_reports_fixed_rule_rolling_window_diagnostics() -> None:
    """验证回测报告固定规则滚动窗口诊断。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 3, "max_positions": 1})
    config["backtest"].update({"rolling_window_sessions": 10, "rolling_step_sessions": 5})
    result = run_backtest(bars(40), 100_000, config)
    rolling = result["metrics"]["chronological_evaluation"]["rolling_fixed_rule_diagnostics"]
    assert rolling["available"] is True
    assert rolling["method"].startswith("fixed-rule continuous")
    assert len(rolling["windows"]) == 7
    assert rolling["windows"][0]["start"] < rolling["windows"][0]["end"]
    assert rolling["windows"][0]["end"] > rolling["windows"][1]["start"]
    assert "不属于" in rolling["interpretation"]


def test_locked_limit_up_open_blocks_buy() -> None:
    """验证锁定涨跌停上涨开盘阻断买入。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "rebalance_sessions": 20, "max_positions": 1})
    result = run_backtest(bars(locked_buy_day=4), 100_000, config)
    assert result["trades"].empty
    assert not result["blocked_orders"].empty
    assert "涨停阈值" in result["blocked_orders"].iloc[0]["reason"]


def test_unknown_st_status_requires_manual_verification() -> None:
    """验证未知ST状态状态要求人工核验。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    plan = generate_plan(bars(st_unknown=True), 100_000, config, purpose="SYNTHETIC_DIAGNOSTIC")
    assert not plan.empty
    assert set(plan["action"]) == {"VERIFY"}
    assert (plan["planned_shares"] == 0).all()


def test_unknown_market_order_rules_require_manual_verification() -> None:
    """验证未知市场订单规则要求人工核验。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    data = bars()
    data["buy_step_shares"] = pd.NA
    plan = generate_plan(data, 100_000, config, purpose="SYNTHETIC_DIAGNOSTIC")
    assert not plan.empty
    assert set(plan["action"]) == {"VERIFY"}
    assert plan["planned_shares"].eq(0).all()
    assert plan["major_risks"].str.contains("买入数量增量未知").all()


def test_plan_cannot_disable_point_in_time_rule_checks() -> None:
    """验证计划不能禁用时点在时间规则检查。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    config["market"]["require_point_in_time_status"] = False
    try:
        generate_plan(bars(), 100_000, config, purpose="SYNTHETIC_DIAGNOSTIC")
    except ValueError as exc:
        assert "不能关闭点时" in str(exc)
    else:
        raise AssertionError("personal plan generation must retain strict point-in-time checks")


def test_plan_respects_board_specific_minimum_and_increment() -> None:
    """验证计划遵守板块特定最小与增量。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    data = bars()
    data["board"] = "STAR"
    data["buy_min_shares"] = 200
    data["buy_step_shares"] = 1
    data["sell_min_shares"] = 200
    data["sell_step_shares"] = 1
    plan = generate_plan(data, 100_000, config, purpose="SYNTHETIC_DIAGNOSTIC")
    buys = plan.loc[plan["action"] == "BUY"]
    assert not buys.empty
    assert (buys["planned_shares"] >= 200).all()


def test_qlib_momentum_feature_uses_instrument_history_and_date_rank() -> None:
    """验证Qlib动量特征使用证券历史与日期排序。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    dates = pd.date_range("2025-01-01", periods=3)
    index = pd.MultiIndex.from_product(
        [dates, ["SH600001", "SZ000001"]], names=["datetime", "instrument"]
    )
    loaded = pd.DataFrame({"close": [10, 20, 11, 18, 12, 22]}, index=index)
    result = calculate_qlib_momentum(loaded, 1)
    third_day = result.xs(dates[2], level="datetime")
    assert third_day.loc["SH600001", "momentum"] == 12 / 11 - 1
    assert third_day.loc["SZ000001", "rank"] == 1


def test_qlib_momentum_rejects_price_basis_mixing_inside_lookback_window() -> None:
    """验证Qlib动量拒绝价格口径混用范围内回看窗口窗口。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    dates = pd.date_range("2025-01-01", periods=4)
    index = pd.MultiIndex.from_product([dates, ["SH600001"]], names=["datetime", "instrument"])
    loaded = pd.DataFrame({
        "close": [10.0, 11.0, 12.0, 13.0],
        "price_source_code": [1, 1, 2, 1],
    }, index=index)
    result = calculate_qlib_momentum(loaded, 2)
    assert pd.isna(result.loc[(dates[2], "SH600001"), "momentum"])
    assert pd.isna(result.loc[(dates[3], "SH600001"), "momentum"])


def test_fill_reconciliation_reports_unfilled_and_vwap_gap() -> None:
    """验证成交对账报告未成交与成交均价缺口。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    plan = pd.DataFrame([{
        "symbol": "SIM001", "action": "BUY", "planned_shares": 200, "reference_price": 10.0,
    }])
    fills = pd.DataFrame([{
        "symbol": "SIM001", "side": "BUY", "quantity": 100, "price": 10.1,
        "fees_cny": 5.01, "cost_basis_per_share": pd.NA,
    }])
    report = compare_plan_and_fills(plan, fills)
    row = report.iloc[0]
    assert row["unfilled_quantity"] == 100
    assert row["reconciliation_status"] == "PARTIAL_FILL"
    assert abs(float(row["price_difference_pct"]) - 0.01) < 1e-10


def test_akshare_volume_units_and_unknown_history_flags_are_preserved() -> None:
    """验证AKShare成交量单位与未知历史标记保留。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    raw = pd.DataFrame([{
        "日期": "2026-09-01", "股票代码": "600519", "开盘": 1295.0,
        "收盘": 1299.56, "最高": 1305.0, "最低": 1290.0,
        "成交量": 32664, "成交额": 4242440861.0,
    }])
    adjusted = pd.DataFrame([{"日期": "2026-09-01", "收盘": 8135.66}])
    result = normalize_akshare_history(
        raw, adjusted, "600519", "贵州茅台", "2026-10-25T12:00:00+00:00"
    )
    row = result.iloc[0]
    assert row["volume_shares"] == 3_266_400
    assert row["adjusted_close"] == 8135.66
    assert pd.isna(row["is_st"])
    assert pd.isna(row["is_suspended"])
    assert "15:00:00" in row["available_at"]
    assert row["symbol"] == "SH600519"


def test_tencent_history_normalizes_share_volume_and_distinct_column_names() -> None:
    """验证腾讯历史规范化股份成交量与不同列名称。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    raw = pd.DataFrame([{
        "date": "2026-10-23", "open": 1311.84, "high": 1343.88,
        "low": 1310.0, "close": 1335.0, "volume": 5_768_600,
        "turnover": 0.0046, "amount": 7_677_216_283.0,
    }])
    adjusted = pd.DataFrame([{"date": "2026-10-23", "close": 9316.38}])
    result = normalize_tencent_history(
        raw, adjusted, "sh600519", "贵州茅台", "2026-10-27T02:00:00+00:00"
    )
    row = result.iloc[0]
    assert row["symbol"] == "SH600519"
    assert row["volume_shares"] == 5_768_600
    assert row["amount_cny"] == 7_677_216_283.0
    assert row["adjusted_close"] == 9316.38
    assert row["data_source"] == "akshare.stock_zh_a_hist_tx"


def test_partial_adjusted_prices_do_not_mix_with_raw_prices_for_signals() -> None:
    """验证部分复权价格不混用带有原始价格针对信号。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    data = bars(16)
    data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] == "2025-01-08"), "adjusted_close"] = pd.NA
    selected, modes = select_signal_prices(data)
    assert modes["SIM001"] == "point_in_time_mixed_adjustment"
    assert selected.loc[data["symbol"] == "SIM001"].notna().all()
    signalled = add_momentum(data, 3)
    first_symbol = signalled.loc[signalled["symbol"] == "SIM001"]
    signal_days = first_symbol.trade_date.astype(str)
    assert first_symbol.loc[signal_days < "2025-01-08", "momentum"].notna().any()
    assert first_symbol.loc[signal_days.between("2025-01-08", "2025-01-11"), "momentum"].isna().all()
    assert first_symbol.loc[signal_days > "2025-01-11", "momentum"].notna().any()
    assert signalled.loc[signalled["symbol"] == "SIM002", "momentum"].notna().any()


def test_nonempty_malformed_adjusted_price_is_not_treated_as_missing() -> None:
    """验证非空格式错误复权价格不视为为缺失。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    data = bars(4)
    target = data.index[(data["symbol"] == "SIM001") & (data["trade_date"] == "2025-01-03")][0]
    data["adjusted_close"] = data["adjusted_close"].astype("object")
    data.loc[target, "adjusted_close"] = "bad-value"
    selected, modes = select_signal_prices(data)
    assert pd.isna(selected.loc[target])
    assert modes["SIM001"] == "unusable_mixed_or_nonpositive_adjustment"


def test_future_adjustment_missing_row_does_not_change_prior_momentum() -> None:
    """验证未来复权缺失行不变更之前动量。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    original = bars(16)
    with_momentum = add_momentum(original, 3)
    future = original.iloc[[-2, -1]].copy()
    original["adjusted_close"] = original["adjusted_close"].astype("Float64")
    future["adjusted_close"] = future["adjusted_close"].astype("Float64")
    future["trade_date"] = "2025-01-17"
    future["close"] = future["close"] + 1
    future["adjusted_close"] = pd.NA
    joined = pd.DataFrame([*original.to_dict("records"), *future.to_dict("records")])
    extended = add_momentum(joined, 3)
    before = with_momentum.loc[with_momentum.trade_date.eq("2025-01-16"), ["symbol", "momentum"]].reset_index(drop=True)
    after = extended.loc[extended.trade_date.eq("2025-01-16"), ["symbol", "momentum"]].reset_index(drop=True)
    pd.testing.assert_frame_equal(before, after)
    assert extended.loc[extended.trade_date.eq("2025-01-17"), "momentum"].isna().all()


def test_data_quality_rejects_mixed_price_sources_for_one_security() -> None:
    """验证数据质量拒绝混用价格来源针对一项证券。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    data = bars(4)
    data.loc[data["symbol"] == "SIM001", "data_source"] = "synthetic_source_a"
    data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] == "2025-01-04"), "data_source"] = "synthetic_source_b"
    from cehuan.data.quality import check_data_quality

    quality = check_data_quality(data)
    assert quality["healthy"] is False
    assert any("混用了多个行情来源" in message for message in quality["errors"])


def test_calendar_validates_bar_dates_and_resolves_next_open_session() -> None:
    """验证日历校验行情行日期与解析下一条开盘交易日。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    data = bars(3)
    calendar = pd.DataFrame({
        "cal_date": [20250101, 20250102, 20250103, 20250104, 20250106],
        "is_open": [1, 1, 1, 0, 1],
        "pretrade_date": [pd.NA, 20250101, 20250102, 20250103, 20250103],
        "source": ["synthetic_calendar"] * 5,
    })
    result = validate_bars_against_calendar(data, calendar)
    assert result["healthy"] is True
    assert result["bar_date_count"] == 3
    assert next_open_session(calendar, "2025-01-03") == ("2025-01-06", "synthetic_calendar")


def test_plan_records_next_open_day_and_calendar_source() -> None:
    """验证计划记录下一条开盘日与日历来源。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    data = bars(16)
    dates = pd.date_range("2025-01-01", periods=17, freq="D")
    calendar = pd.DataFrame({
        "trade_date": dates.strftime("%Y-%m-%d"),
        "is_open": True,
        "source": "synthetic_calendar",
    })
    plan = generate_plan(data, 100_000, config, calendar=calendar, purpose="SYNTHETIC_DIAGNOSTIC")
    assert not plan.empty
    assert plan["effective_time"].str.contains("2025-01-17").all()
    assert plan["calendar_source"].eq("synthetic_calendar").all()


def test_default_plan_is_research_only_and_has_no_executable_quantity() -> None:
    """验证默认计划研究仅与有没有可执行数量。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    plan = generate_plan(bars(), 100_000, config)
    assert not plan.empty
    assert set(plan["plan_purpose"]) == {"RESEARCH_ONLY"}
    assert not plan["executable_quantity_permitted"].any()
    assert plan["planned_shares"].eq(0).all()
    assert plan["target_shares"].isna().all()
    assert not plan["action"].isin(["BUY", "SELL"]).any()


def test_synthetic_diagnostic_plan_rejects_non_synthetic_data() -> None:
    """验证合成诊断计划拒绝非合成数据。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    data = bars()
    data["data_source"] = "BaoStock"
    with pytest.raises(ValueError, match="只接受明确标记为 synthetic"):
        generate_plan(data, 100_000, config, purpose="SYNTHETIC_DIAGNOSTIC")


def test_manual_review_blocks_when_formal_readiness_is_missing() -> None:
    """验证人工复核阻断当正式就绪门控缺失。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    with pytest.raises(PlanReadinessError, match="缺少正式基线 readiness"):
        generate_plan(bars(), 100_000, config, purpose="MANUAL_REVIEW")


def test_manual_review_rejects_self_consistent_forged_ready_report_without_real_audit_inputs() -> None:
    """验证人工复核拒绝自身一致伪造就绪报告缺少真实审计输入。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    import hashlib
    import json

    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    data = bars()
    last_day = data["trade_date"].max()
    data.loc[(data["symbol"] == "SIM001") & (data["trade_date"] == last_day), "close"] = pd.NA
    data["available_at"] = data["trade_date"].map(lambda value: f"{value}T15:00:00+08:00")
    data["retrieved_at_utc"] = data["trade_date"].map(lambda value: f"{value}T07:01:00Z")
    calendar = pd.DataFrame({
        "trade_date": pd.date_range("2025-01-01", "2025-01-17").date,
        "is_open": True, "source": "synthetic_calendar",
    })
    universe = pd.DataFrame({
        "trade_date": [last_day, last_day], "symbol": ["SIM001", "SIM002"],
        "pool_status": ["STOCK_MEMBER", "STOCK_MEMBER"],
    })
    formal_readiness = {
        "schema": "cehuan.baseline_readiness.v1", "schema_version": 1,
        "audit_program_git_commit": "synthetic-forgery", "audit_program_worktree_clean": True,
        "ready": True, "decision": "READY", "blockers": [],
        "checks": {
            "point_in_time_quality": {"healthy": True, "data_sha256_matches": True,
                "universe_sha256_matches": True, "identity_events_sha256_matches": True},
            "point_in_time_recomputation": {"complete": True},
            "out_date_evidence": {"healthy": True},
            "unknown_types": {"complete_for_current_universe": True},
            "corporate_actions": {"coverage": {"complete": True}, "evidence": {"complete": True}},
            "market_rules": {"complete": True}, "fees": {"complete": True},
            "benchmark": {"complete": True}, "execution_engine": {"complete": True},
        },
        "input_hashes": {"data": "a" * 64},
        "evaluation_window": {"start": "2025-01-01", "end": "2025-01-16"},
    }
    formal_readiness["report_sha256"] = hashlib.sha256(
        json.dumps(formal_readiness, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    positions = pd.DataFrame([{
        "symbol": "SIM001", "shares": 1000, "available_to_sell": 1000, "average_cost": 10.0,
    }])
    with pytest.raises(PlanReadinessError, match="缺少实际历史 readiness 输入清单"):
        generate_plan(
            bars(), 100_000, config, positions=positions,
            now=datetime(2025, 1, 16, 15, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
            calendar=calendar, purpose="MANUAL_REVIEW",
            universe=universe,
            positions_as_of=datetime(2025, 1, 16, 15, 10, tzinfo=ZoneInfo("Asia/Shanghai")),
            formal_readiness=formal_readiness,
        )


def test_plan_rejects_snapshot_fetched_before_close_even_if_plan_runs_after_close() -> None:
    """验证计划拒绝快照已抓取之前收盘即使若计划运行之后收盘。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    data = bars()
    data["available_at"] = data["trade_date"].map(lambda value: f"{value}T15:00:00+08:00")
    data["retrieved_at_utc"] = "2025-01-16T06:00:00+00:00"
    after_close = datetime(2025, 1, 16, 15, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    try:
        generate_plan(data, 100_000, config, now=after_close)
    except ValueError as exc:
        assert "收盘可用时间前获取" in str(exc)
    else:
        raise AssertionError("a pre-close snapshot must not be used after the close without refetching")


def test_a_share_code_forms_are_normalized() -> None:
    """验证股份代码构成规范化。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    assert canonical_symbol("600519") == "SH600519"
    assert canonical_symbol("000001.SZ") == "SZ000001"
    assert canonical_symbol("830799.BJ") == "BJ830799"
    assert canonical_symbol("SH000300") == "SH000300"
    assert canonical_symbol("900001") == "900001"  # Shanghai B share: do not mislabel as Beijing A share.
    assert canonical_symbol("200001.SZ") == "200001"  # Shenzhen B share: outside this A-share adapter.


def test_huatai_column_alias_mapping_reads_fill_and_position_templates(tmp_path) -> None:
    """验证华泰列别名映射读取成交与持仓模板。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    fills_path = tmp_path / "fills.csv"
    fills_path.write_text(
        "成交日期,成交编号,证券代码,买卖方向,成交数量,成交价格,手续费,成本价\n"
        "2025-01-02,ORD-1,600519,买入,100,10.5,5.01,\n",
        encoding="utf-8",
    )
    fill = read_fills(fills_path).iloc[0]
    assert fill["symbol"] == "SH600519"
    assert fill["side"] == "BUY"
    assert fill["quantity"] == 100

    positions_path = tmp_path / "positions.csv"
    positions_path.write_text(
        "证券代码,持仓数量,可用数量,成本价\n600519,300,200,9.5\n",
        encoding="utf-8",
    )
    position = read_positions(positions_path).iloc[0]
    assert position["symbol"] == "SH600519"
    assert position["shares"] == 300
    assert position["available_to_sell"] == 200


def test_position_snapshot_reconciles_target_and_open_pnl() -> None:
    """验证持仓快照对账目标与开盘盈亏。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    plan = pd.DataFrame([{
        "symbol": "SH600519", "action": "BUY", "target_shares": 200,
    }])
    positions = pd.DataFrame([{
        "symbol": "600519", "shares": 100, "available_to_sell": 0,
        "average_cost": 10.0, "last_price": 11.0,
    }])
    result = compare_positions_to_plan(plan, positions).iloc[0]
    assert result["position_status"] == "BELOW_TARGET"
    assert result["shares_deviation"] == -100
    assert result["unrealized_pnl_cny"] == 100


def test_pool_fetch_does_not_return_partial_data() -> None:
    """验证股票池获取不收益部分数据。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    class Provider:
        """测试辅助类“Provider”，用于承载供应商相关的合成状态或模拟行为；对象仅在当前测试过程中使用，不代表真实供应商或账户对象。"""
        def fetch_daily(self, symbol, start, end, name=None):
            """实现测试替身Provider的获取每日行为；用于控制被测代码与断言，不访问真实服务。 参数：`symbol`：证券代码场景输入；`start`：代码标识“start”（含义待核实）场景输入；`end`：结束场景输入；`name`：名称场景输入。 返回值供调用处构造夹具或断言复用。"""
            if symbol == "000001":
                raise RuntimeError("source unavailable")
            return pd.DataFrame([{"trade_date": "2025-01-02", "symbol": f"SH{symbol}"}])

    universe = pd.DataFrame([{"symbol": "600519"}, {"symbol": "000001"}])
    try:
        fetch_pool_daily(Provider(), universe, "20250101", "20250103", delay_seconds=0)
    except RuntimeError as exc:
        assert "未生成新数据文件" in str(exc)
        assert "SZ000001" in str(exc)
    else:
        raise AssertionError("pool fetch must fail when any requested symbol fails")


def test_plan_does_not_sell_more_than_t_plus_one_available_quantity() -> None:
    """验证计划不卖出更多而非T加上一项可用数量。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    positions = pd.DataFrame([{
        "symbol": "SIM002", "shares": 100, "available_to_sell": 0, "average_cost": 30.0,
    }])
    plan = generate_plan(bars(), 100_000, config, positions, purpose="SYNTHETIC_DIAGNOSTIC")
    held = plan.loc[plan["symbol"] == "SIM002"].iloc[0]
    assert held["action"] == "HOLD"
    assert held["planned_shares"] == 0
    assert "可卖数量" in held["major_risks"]


def test_plan_refuses_daily_bar_before_its_available_time() -> None:
    """验证计划拒绝每日行情行之前其可用时间。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 3, "max_positions": 1})
    data = bars()
    data["available_at"] = data["trade_date"].map(lambda value: f"{value}T15:00:00+08:00")
    before_close = datetime(2025, 1, 16, 14, 59, tzinfo=ZoneInfo("Asia/Shanghai"))
    try:
        generate_plan(data, 100_000, config, now=before_close)
    except ValueError as exc:
        assert "尚不能生成计划" in str(exc)
    else:
        raise AssertionError("plan should reject a daily bar before its availability time")


def test_compact_prevalidated_backtest_matches_standard_run(tmp_path) -> None:
    """验证紧凑预回测匹配标准运行。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    frame = bars(days=50)
    path = tmp_path / "bars.csv"
    frame.to_csv(path, index=False)
    config = load_config()
    standard = run_backtest(frame, 100_000, config)
    compact = read_bars(path, compact=True)
    compact_quality = check_data_quality(frame)
    compact_result = run_backtest(
        compact,
        100_000,
        config,
        prevalidated_quality=compact_quality,
        source_data_sha256="test-file-hash",
        mutate_input=True,
    )

    assert compact["symbol"].dtype.name == "category"
    assert compact["trade_date"].dtype.name == "category"
    assert compact_result["metrics"]["total_return"] == standard["metrics"]["total_return"]
    assert compact_result["metrics"]["max_drawdown"] == standard["metrics"]["max_drawdown"]
    pd.testing.assert_frame_equal(compact_result["trades"], standard["trades"])


def test_direct_formal_backtest_requires_the_same_readiness_gate():
    """验证直接正式回测要求相同就绪门控门控。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    with pytest.raises(ValueError, match="formal=True 必须提供就绪报告、全部审计输入路径"):
        run_backtest(bars(30), 100_000, config, formal=True)


def test_unresolved_absorption_merger_blocks_return_when_old_security_remains_held():
    """验证未解决吸收合并阻断收益当旧证券仍为已持有。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    config["strategy"].update({"lookback_sessions": 2, "rebalance_sessions": 1, "max_positions": 1})
    dates = pd.bdate_range("2025-07-28", "2025-08-14")
    rows = []
    for i, day in enumerate(dates):
        for symbol in ("SH601989", "SH600000"):
            if symbol == "SH601989" and day > pd.Timestamp("2025-08-12"):
                continue
            close = 8.0 + i * 0.05 if symbol == "SH601989" else 8.0
            rows.append({
                "trade_date": day.strftime("%Y-%m-%d"), "symbol": symbol,
                "open": close, "high": close, "low": close, "close": close,
                "adjusted_close": close, "volume_shares": 100000, "is_listed": True,
                "is_suspended": False, "is_st": False, "data_source": "synthetic_merger_test",
            })
    with pytest.raises(ValueError, match="个人最终获配数与可估值权益未核实"):
        run_backtest(pd.DataFrame(rows), 100_000, config)


def test_baseline_diagnostics_function_requires_explicit_diagnostic_opt_in(tmp_path):
    """验证基线诊断函数要求明确诊断选项在。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    with pytest.raises(ValueError, match="必须显式设置 diagnostic=True"):
        run_baseline_sensitivity(
            bars(16), pd.DataFrame(), bars(16), 100_000, config, tmp_path / "baseline",
        )
