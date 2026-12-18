"""回测净值与时间切片统计。

本模块只接收回测已生成的净值、收益、成交和基准序列，计算摘要指标与
按时间顺序的开发/验证/测试切片；不读取原始行情、不执行交易，也不选择参数。
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def calculate_backtest_metrics(
    equity: pd.Series,
    returns: pd.Series,
    turnover: float,
    benchmark: pd.Series,
) -> dict[str, Any]:
    """根据净值、收益序列、换手和基准序列计算诊断指标。"""
    if equity.empty:
        return {}
    valid_returns = returns.dropna()
    total_return = float(equity.iloc[-1] / equity.iloc[0] - 1.0) if equity.iloc[0] else 0.0
    periods = max(1, len(equity) - 1)
    annual_return = float((equity.iloc[-1] / equity.iloc[0]) ** (252 / periods) - 1.0) if equity.iloc[0] else 0.0
    annual_vol = float(valid_returns.std(ddof=1) * np.sqrt(252)) if len(valid_returns) > 1 else 0.0
    sharpe = float(valid_returns.mean() / valid_returns.std(ddof=1) * np.sqrt(252)) if len(valid_returns) > 1 and valid_returns.std(ddof=1) else None
    drawdown = equity.div(equity.cummax()).sub(1.0)
    benchmark_return = float(benchmark.iloc[-1] / benchmark.iloc[0] - 1.0) if not benchmark.empty and benchmark.iloc[0] else None
    return {
        "total_return": total_return,
        "annualized_return": annual_return,
        "annualized_volatility": annual_vol,
        "max_drawdown": float(drawdown.min()),
        "daily_win_rate": float((valid_returns > 0).mean()) if len(valid_returns) else None,
        "turnover_over_average_equity": turnover,
        "sharpe_zero_risk_free": sharpe,
        "benchmark_return": benchmark_return,
        "excess_return_vs_benchmark": total_return - benchmark_return if benchmark_return is not None else None,
        # Legacy aliases retained for existing experiment consumers.
        "peer_benchmark_return": benchmark_return,
        "excess_return_vs_peer_benchmark": total_return - benchmark_return if benchmark_return is not None else None,
        "return_period_count": periods,
    }


def evaluate_chronological_periods(
    curve: pd.DataFrame,
    benchmark: pd.Series,
    trades: pd.DataFrame,
    development_fraction: float,
    validation_fraction: float,
    rolling_window_sessions: int,
    rolling_step_sessions: int,
) -> dict[str, Any]:
    """按时间顺序生成开发/验证/测试切片及固定规则滚动诊断摘要。"""
    count = len(curve)
    if not 0 < development_fraction < 1 or not 0 < validation_fraction < 1:
        raise ValueError("回测 development_fraction 与 validation_fraction 必须在 0 和 1 之间")
    if development_fraction + validation_fraction >= 1:
        raise ValueError("development_fraction 与 validation_fraction 之和必须小于 1")
    if rolling_window_sessions < 2:
        raise ValueError("rolling_window_sessions 必须至少为 2")
    if rolling_step_sessions < 1:
        raise ValueError("rolling_step_sessions 必须大于 0")
    if count < 5:
        return {"available": False, "reason": "少于 5 个日期点，无法形成三个非空时间区间"}

    development_end = min(count - 2, max(1, int(count * development_fraction)))
    validation_end = min(count - 1, max(development_end + 1, int(count * (development_fraction + validation_fraction))))
    boundaries = [
        ("development", 0, development_end, 0, development_end),
        ("validation", development_end, validation_end, development_end - 1, validation_end),
        ("test", validation_end, count, validation_end - 1, count),
    ]
    periods: dict[str, Any] = {}
    for label, trade_start, trade_end, equity_start, equity_end in boundaries:
        equity = curve["equity_cny"].iloc[equity_start:equity_end].reset_index(drop=True)
        returns = curve["return"].iloc[trade_start:trade_end].reset_index(drop=True)
        peer = benchmark.iloc[equity_start:equity_end].reset_index(drop=True)
        start_date = str(curve.iloc[trade_start]["trade_date"])
        end_date = str(curve.iloc[trade_end - 1]["trade_date"])
        period_trades = trades.loc[
            trades["trade_date"].astype(str).between(start_date, end_date, inclusive="both")
        ] if not trades.empty else trades
        turnover = float(period_trades["notional_cny"].sum()) / max(float(equity.mean()), 1.0) if not period_trades.empty else 0.0
        result = calculate_backtest_metrics(equity, returns, turnover, peer)
        result.update({"start": start_date, "end": end_date, "trade_count": int(len(period_trades))})
        periods[label] = result
    rolling: dict[str, Any] = {
        "available": False,
        "method": "fixed-rule continuous portfolio diagnostics; no parameter fitting or fold reset",
        "window_sessions": rolling_window_sessions,
        "step_sessions": rolling_step_sessions,
        "windows": [],
        "reason": (
            f"当前只有 {count} 个日期点，少于滚动窗口所需的 {rolling_window_sessions} 个日期点"
            if count < rolling_window_sessions else None
        ),
        "interpretation": "用于观察固定规则组合在连续时间窗中的表现稳定性；不属于模型训练、参数滚动选择或滚动样本外验证。",
    }
    if count >= rolling_window_sessions:
        rolling_windows: list[dict[str, Any]] = []
        trade_dates = trades["trade_date"].astype(str) if not trades.empty else pd.Series(dtype=str)
        for window_number, start in enumerate(
            range(0, count - rolling_window_sessions + 1, rolling_step_sessions),
            start=1,
        ):
            end = start + rolling_window_sessions
            window_curve = curve["equity_cny"].iloc[start:end].reset_index(drop=True)
            # The first point establishes the window's capital base. Subsequent
            # returns are aligned to the remaining equity observations.
            window_returns = curve["return"].iloc[start + 1:end].reset_index(drop=True)
            window_benchmark = benchmark.iloc[start:end].reset_index(drop=True)
            start_date = str(curve.iloc[start]["trade_date"])
            end_date = str(curve.iloc[end - 1]["trade_date"])
            window_trades = (
                trades.loc[trade_dates.gt(start_date) & trade_dates.le(end_date)]
                if not trades.empty else trades
            )
            turnover = (
                float(window_trades["notional_cny"].sum()) / max(float(window_curve.mean()), 1.0)
                if not window_trades.empty else 0.0
            )
            result = calculate_backtest_metrics(window_curve, window_returns, turnover, window_benchmark)
            result.update({
                "window": window_number,
                "start": start_date,
                "end": end_date,
                "start_session_index": start,
                "end_session_index_exclusive": end,
                "trade_count": int(len(window_trades)),
            })
            rolling_windows.append(result)
        rolling.update({"available": bool(rolling_windows), "windows": rolling_windows, "reason": None})
    return {
        "available": True,
        "method": "chronological development/validation/test slices of one fixed-rule simulation",
        "development_fraction": development_fraction,
        "validation_fraction": validation_fraction,
        "test_fraction": 1.0 - development_fraction - validation_fraction,
        "periods": periods,
        "rolling_fixed_rule_diagnostics": rolling,
        "interpretation": "固定规则基线无模型训练；时间留出指标不代表参数未被研究者事后选择，也不是滚动样本外验证。",
    }
