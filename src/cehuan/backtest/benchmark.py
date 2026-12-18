"""构造回测评价使用的基准曲线。

本模块负责将独立指数行情或输入股票池等权收益对齐到组合评价日期；
它不决定策略目标、模拟成交或正式基线准入。基准缺少评价日数据时会明确拒绝计算。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np
import pandas as pd

from cehuan.backtest.checkpoint import BacktestCheckpoint
from cehuan.data.canonical import BAR_COLUMNS, normalize_bar_frame
from cehuan.data.quality import check_data_quality
from cehuan.signals.strategy import status_is_buy_eligible


@dataclass(frozen=True)
class BenchmarkCurves:
    """已对齐的基准及组合权益序列和基准来源信息。"""

    data: pd.DataFrame | None
    rows: pd.DataFrame
    method: str
    values: pd.Series
    base_equity_cny: float
    equity_values: pd.Series


def build_benchmark_curves(
    *,
    curve: pd.DataFrame,
    data: pd.DataFrame,
    config: Mapping[str, Any],
    market: Mapping[str, Any],
    checkpoint: BacktestCheckpoint | None,
    benchmark_frame: pd.DataFrame | None,
) -> BenchmarkCurves:
    """根据独立指数或股票池等权回报构造基准曲线。

    `curve` 是回测逐日组合权益；`data` 是已规范行情，且包含 `previous_close`。
    `benchmark_frame` 如提供，必须包含配置基准的完整评价窗口。checkpoint 续跑时，
    首日基准收益衔接 checkpoint 保存的上一窗口指数收盘价。
    返回值供指标、审计摘要和 checkpoint 构造共同使用。缺数据、坏质量或 checkpoint
    基准不一致时抛出 `ValueError`。
    """
    benchmark_symbol = str(config.get("benchmark", {}).get("symbol", ""))
    benchmark_data: pd.DataFrame | None = None
    if benchmark_frame is not None:
        benchmark_data = normalize_bar_frame(benchmark_frame)
        benchmark_quality = check_data_quality(
            benchmark_data,
            large_change_warning=float(config.get("data", {}).get("large_daily_price_change_warning", 0.50)),
        )
        if not benchmark_quality["healthy"]:
            raise ValueError("基准数据质量检查未通过：" + "；".join(benchmark_quality["errors"]))
        benchmark_rows = benchmark_data.loc[benchmark_data["symbol"] == benchmark_symbol]
        if benchmark_rows.empty:
            raise ValueError(f"独立基准数据不包含配置标的 {benchmark_symbol}")
        benchmark_rows = benchmark_rows.sort_values("trade_date").copy()
        benchmark_method = f"configured_index_close_return:{benchmark_symbol}"
    else:
        benchmark_rows = data.loc[data["symbol"] == benchmark_symbol] if benchmark_symbol else pd.DataFrame()

    if benchmark_frame is None and not benchmark_rows.empty:
        benchmark_rows = benchmark_rows.sort_values("trade_date").copy()
        benchmark_method = f"configured_index_close_return:{benchmark_symbol}"
    elif benchmark_frame is None:
        peer_data = data.copy()
        peer_data["raw_close_return"] = peer_data["close"].div(peer_data["previous_close"]).sub(1.0)
        allowed = peer_data.apply(
            lambda row: status_is_buy_eligible(row, market, require_order_rules=False)[0], axis=1
        )
        peer_data["peer_return_eligible"] = allowed & peer_data["raw_close_return"].notna()
        peer_returns = peer_data.loc[peer_data["peer_return_eligible"]].assign(
            trade_date_key=lambda table: pd.to_datetime(table["trade_date"]).dt.strftime("%Y-%m-%d")
        ).groupby("trade_date_key")["raw_close_return"].mean()
        benchmark_method = "equal-weight daily returns of status-known eligible input symbols; not an index benchmark"

    if benchmark_method.startswith("configured_index_close_return:"):
        benchmark_rows["trade_date_key"] = pd.to_datetime(benchmark_rows["trade_date"]).dt.strftime("%Y-%m-%d")
        benchmark_close = benchmark_rows.set_index("trade_date_key")["close"]
        evaluation_dates = curve["trade_date"].astype(str).tolist()
        missing_dates = sorted(set(evaluation_dates) - set(benchmark_close.index.astype(str)))
        if missing_dates:
            raise ValueError("基准数据缺少评价区间交易日：" + ", ".join(missing_dates))
        aligned_close = benchmark_close.reindex(evaluation_dates)
        close_values = aligned_close.astype(float)
        invalid_closes = aligned_close.isna() | ~np.isfinite(close_values) | close_values.le(0)
        if invalid_closes.any():
            invalid_dates = curve.loc[invalid_closes.to_numpy(), "trade_date"].astype(str).tolist()
            raise ValueError("基准数据评价区间收盘价无效：" + ", ".join(invalid_dates))
        peer_curve = close_values.pct_change(fill_method=None).fillna(0.0).reset_index(drop=True)
        if checkpoint is not None:
            if checkpoint.benchmark_symbol != benchmark_symbol:
                raise ValueError("checkpoint 基准标的与本次运行配置不同")
            if checkpoint.benchmark_previous_close_cny is None:
                raise ValueError("checkpoint 缺少上一窗口基准收盘价，无法衔接基准日收益")
            peer_curve.iloc[0] = (
                float(aligned_close.iloc[0]) / float(checkpoint.benchmark_previous_close_cny) - 1.0
            )
    else:
        peer_curve = pd.Series(
            [float(peer_returns.get(day, 0.0)) for day in curve["trade_date"]],
            index=curve.index,
            dtype=float,
        )

    base_equity = (
        float(checkpoint.previous_equity_cny)
        if checkpoint is not None else float(curve["equity_cny"].iloc[0])
    )
    daily_values = pd.Series(
        base_equity * (1.0 + peer_curve.fillna(0.0)).cumprod().to_numpy()
    )
    benchmark_values = (
        pd.concat([pd.Series([base_equity]), daily_values], ignore_index=True)
        if checkpoint is not None else daily_values
    )
    equity_values = (
        pd.concat(
            [pd.Series([float(checkpoint.previous_equity_cny)]), curve["equity_cny"]],
            ignore_index=True,
        )
        if checkpoint is not None else curve["equity_cny"]
    )
    return BenchmarkCurves(
        data=benchmark_data,
        rows=benchmark_rows,
        method=benchmark_method,
        values=benchmark_values,
        base_equity_cny=base_equity,
        equity_values=equity_values,
    )
