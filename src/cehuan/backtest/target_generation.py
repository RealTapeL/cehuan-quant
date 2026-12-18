"""生成一个调仓信号对应的候选审计与下一期目标集合。

本模块只负责收盘排名、可选 H1 候选过滤和目标权重映射；次日是否成交由回测
执行器决定。H1 作用于完整候选池后重新排名，因而也可能使已有持仓退出目标集合。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from cehuan.research.hypothesis_prototypes import filter_h1_candidate_pool
from cehuan.signals.strategy import rank_precomputed_day


@dataclass(frozen=True)
class RankedTargetUpdate:
    """单个信号日生成的程序事实与目标权重。"""

    candidate_rows: list[dict[str, Any]]
    h1_audit_rows: list[dict[str, Any]]
    target_weights: dict[str, float]


def build_ranked_target_update(
    day: pd.DataFrame,
    history: pd.DataFrame,
    strategy: dict[str, Any],
    market: dict[str, Any],
    *,
    signal_date: str,
    execution_date: str | None,
    h1_suspension_filter: bool,
    h1_calendar: pd.DataFrame | None,
    require_order_rules: bool,
) -> RankedTargetUpdate:
    """计算冻结信号日的基线排名、H1 差异审计和目标权重。

    `day` 是信号日的规范行情切片，`history` 是该回测可用行情范围；若启用 H1，
    `h1_calendar` 必须覆盖筛选窗口。返回完整候选审计、H1 逐证券原因及按原策略
    仓位上限计算的目标权重；本函数不模拟成交、费用或资金约束。
    """
    ranked = rank_precomputed_day(
        day,
        strategy,
        market,
        require_order_rules=require_order_rules,
    )
    effective_ranked = ranked
    h1_audit = pd.DataFrame()
    if h1_suspension_filter:
        if h1_calendar is None:
            raise ValueError("H1 停牌窗口过滤必须提供独立的 h1_calendar")
        effective_ranked, h1_audit = filter_h1_candidate_pool(
            ranked,
            history,
            h1_calendar,
            signal_date=signal_date,
            lookback_sessions=int(strategy["lookback_sessions"]),
        )
        h1_audit["signal_date"] = signal_date
        h1_audit["execution_date"] = execution_date or ""

    baseline_rank_by_symbol = {
        str(row.symbol): int(row.rank) for row in ranked.itertuples(index=False)
    }
    audit_by_symbol = h1_audit.set_index("symbol").to_dict(orient="index") if not h1_audit.empty else {}
    effective_rank_by_symbol = {
        str(row.symbol): int(row.h1_rank) for row in effective_ranked.itertuples(index=False)
    } if h1_suspension_filter else baseline_rank_by_symbol

    candidate_rows: list[dict[str, Any]] = []
    for candidate in ranked.itertuples(index=False):
        symbol = str(candidate.symbol)
        baseline_rank = int(candidate.rank)
        effective_rank = effective_rank_by_symbol.get(symbol)
        audit = audit_by_symbol.get(symbol, {})
        candidate_rows.append({
            "signal_date": signal_date,
            "execution_date": execution_date or "",
            "symbol": symbol,
            "momentum": float(candidate.momentum),
            "rank": baseline_rank,
            "baseline_rank": baseline_rank,
            "h1_rank": effective_rank if h1_suspension_filter else pd.NA,
            "effective_rank": effective_rank if effective_rank is not None else pd.NA,
            "selected_target": effective_rank is not None and effective_rank <= int(strategy["max_positions"]),
            "h1_status": str(audit.get("h1_status", "NOT_APPLIED")),
            "h1_reasons": str(audit.get("h1_reasons", "")),
            "is_listed": getattr(candidate, "is_listed", pd.NA),
            "is_suspended": getattr(candidate, "is_suspended", pd.NA),
            "is_st": getattr(candidate, "is_st", pd.NA),
        })

    selected = effective_ranked.head(int(strategy["max_positions"]))
    if selected.empty:
        targets: dict[str, float] = {}
    else:
        target_weight = min(
            float(strategy["max_position_weight"]),
            float(strategy["max_total_exposure"]) / len(selected),
        )
        targets = {str(row["symbol"]): target_weight for _, row in selected.iterrows()}

    return RankedTargetUpdate(
        candidate_rows=candidate_rows,
        h1_audit_rows=h1_audit.to_dict(orient="records"),
        target_weights=targets,
    )
