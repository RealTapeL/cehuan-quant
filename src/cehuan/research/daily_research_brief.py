"""每日研究简报生成器。它从本地交易日历识别最近已完成交易日，扫描封存纸面排名并调用现有研究 Agent 生成辅助假设；门控信息和程序事实与模型解释分开保存。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import pandas as pd

from cehuan.config import load_config
from cehuan.data.canonical import parse_optional_bool, read_bars
from cehuan.data.calendar import normalize_trading_calendar
from cehuan.research.controlled_experiments import build_experiment_capabilities, review_research_proposal
from cehuan.research.paper_ranking_review import build_paper_ranking_facts
from cehuan.research.agent_settings import read_agent_settings
from cehuan.research.research_agent import (
    ModelReply,
    ResearchHypothesisRejected,
    ResearchModel,
    generate_validated_hypothesis,
    resolve_research_model,
)
from cehuan.research.real_market_summary import REPO_ROOT, sha256_file
from cehuan.signals.strategy import add_momentum, rank_precomputed_day, status_is_buy_eligible


SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_AGENT_CONFIG = REPO_ROOT / "configs" / "research_agent.toml"
DEFAULT_CONFIG = REPO_ROOT / "configs" / "default.toml"
REAL_CLASSIFICATION = "REAL_MARKET_DAILY_RESEARCH_BRIEF"


def _rejected_hypothesis_audit(audit: Mapping[str, Any]) -> dict[str, Any]:
    """将内部失败审计压缩为可公开保存的状态、有限原因和调用统计。"""
    def identifier(value: Any) -> str | None:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value):
            return None
        if re.search(r"(?i)(?:^sk-|api.?key|token|secret|password)", value):
            return None
        if any(secret and secret in value for name, secret in os.environ.items()
               if re.search(r"(?i)(?:api.?key|token|secret|password)", name)):
            return None
        return value

    def safe_reason(value: Any) -> str:
        # 校验器的未知字段可能由模型控制，故只输出固定原因，不复制自由文本。
        text = str(value)
        categories = (
            ("LLM 请求失败", "LLM 请求失败"),
            ("研究假设缺少字段", "研究假设缺少必需字段"),
            ("schema 未支持字段", "存在 schema 未支持字段或动作"),
            ("真实行情摘要 evidence 校验失败", "真实行情摘要 evidence 校验失败"),
            ("input_data_digest", "input_data_digest 不符合要求"),
            ("experiment_id", "experiment_id 不符合要求"),
            ("status 必须", "status 不符合要求"),
            ("LLM 响应缺少 choices", "LLM 响应缺少消息内容"),
        )
        if re.match(r"(?:Expecting|Extra data|Unterminated string|Invalid control character|Invalid \\\\escape)", text):
            return "JSON 解析失败"
        return next((label for marker, label in categories if marker in text), "其他校验或响应错误（详细内容已脱敏）")[:160]

    raw_attempts = audit.get("attempts")
    attempts = []
    for item in raw_attempts if isinstance(raw_attempts, list) else []:
        if not isinstance(item, Mapping):
            continue
        number = item.get("attempt")
        state = item.get("status")
        attempts.append({
            "attempt": number if isinstance(number, int) and not isinstance(number, bool) and number > 0 else None,
            "status": state if state in {"REQUEST_FAILED", "REJECTED", "VALIDATED"} else "UNKNOWN",
            "reason": safe_reason(item.get("reason", "")),
        })
    classification = audit.get("response_classification")
    last_status = attempts[-1]["status"] if attempts else None
    if classification == "MODEL_REQUEST_FAILED" and last_status == "REQUEST_FAILED":
        status, failure = "MODEL_REQUEST_FAILED", "MODEL_REQUEST_FAILED"
    elif classification == "REJECTED_STRUCTURED_HYPOTHESIS" and last_status == "REJECTED":
        status, failure = "MODEL_REVIEW_REJECTED", "STRUCTURED_OUTPUT_VALIDATION_FAILED"
    else:
        status, failure = "MODEL_AUDIT_UNCLASSIFIED", "INCONSISTENT_OR_MISSING_FAILURE_AUDIT"
    raw_usage = audit.get("response_usage")
    usage = {key: raw_usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
             if isinstance(raw_usage, Mapping) and isinstance(raw_usage.get(key), int)
             and not isinstance(raw_usage[key], bool) and raw_usage[key] >= 0}
    prompt_hash = audit.get("prompt_sha256")
    return {
        "status": status, "failure_category": failure,
        "provider": identifier(audit.get("provider")), "model": identifier(audit.get("model")),
        "call_count": len(attempts), "retry_count": max(0, len(attempts) - 1),
        "attempts": attempts, "usage": usage or None,
        "prompt_sha256": prompt_hash if isinstance(prompt_hash, str) and re.fullmatch(r"[a-fA-F0-9]{64}", prompt_hash) else None,
        "response_classification": classification if classification in {"MODEL_REQUEST_FAILED", "REJECTED_STRUCTURED_HYPOTHESIS"} else "UNKNOWN",
    }


def _repo_path(value: str | Path) -> Path:
    """将配置路径解析到仓库根目录或保留绝对路径。参数：value 为路径。返回：解析后的绝对 Path。"""
    path = Path(value).expanduser()
    return (path if path.is_absolute() else REPO_ROOT / path).resolve()


def _local_timestamp(value: Any) -> str | None:
    """将可解析时间转换为上海本地时间字符串。参数：value 为 ISO 时间文本。返回：秒精度本地时间；非字符串/空值时返回 None。无时区值当前按 UTC 解释。"""
    if not isinstance(value, str) or not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(SHANGHAI).isoformat(timespec="seconds")


def _write_json(value: Any, path: Path) -> None:
    """以排序键和 UTF-8 编码写入 JSON。参数：value 为可序列化对象，path 为目标文件。副作用：覆盖指定输出文件。"""
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )


def latest_completed_session(calendar: pd.DataFrame, now: datetime | None = None) -> str:
    """从交易日历选择收盘等待时间已过的最近开市日。参数：calendar 为规范或可规范化日历，now 为可选本机带时区时间。返回：YYYY-MM-DD 日期。限制：15:05 前将日期上限回退一天；这只是日历与本机时间判断，不证明行情已到达。异常：日历没有可确认完成日期时抛出 ValueError。"""
    local_now = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    normalized = normalize_trading_calendar(calendar)
    cutoff = local_now.date()
    if local_now.time().replace(tzinfo=None) < time(15, 5):
        from datetime import timedelta

        cutoff -= timedelta(days=1)
    completed = normalized.loc[
        normalized["is_open"].fillna(False)
        & normalized["trade_date"].map(lambda day: day <= cutoff)
    ]
    if completed.empty:
        raise ValueError("交易日历中没有可确认的已完成交易日")
    return completed["trade_date"].max().isoformat()


def _load_calendar(path: Path, now: datetime | None) -> tuple[pd.DataFrame, dict[str, Any]]:
    """读取并核对日历文件及同目录采集清单。参数：path 为日历文件，now 用于判断最近完成日。返回：规范日历和来源/哈希/覆盖信息。副作用：只读 CSV/JSON 并计算哈希。异常：文件损坏或清单规范哈希不匹配时阻断；供应商发布时间缺证仍标 UNVERIFIED。"""
    if not path.is_file():
        raise FileNotFoundError(f"交易日历不存在：{path}")
    raw = pd.read_csv(path, low_memory=False)
    normalized = normalize_trading_calendar(raw)
    source_values = sorted(set(normalized["source"].astype(str)))
    retrieved_values = sorted(set(normalized["retrieved_at_utc"].dropna().astype(str)))
    info: dict[str, Any] = {
        "path": str(path),
        "sha256": sha256_file(path),
        "source": source_values,
        "retrieved_at_utc": retrieved_values,
        "calendar_start": normalized["trade_date"].min().isoformat() if not normalized.empty else None,
        "calendar_end": normalized["trade_date"].max().isoformat() if not normalized.empty else None,
        "provider_publication_time": "UNVERIFIED",
    }
    capture_path = path.parent / "capture-manifest.json"
    if capture_path.is_file():
        capture = json.loads(capture_path.read_text(encoding="utf-8"))
        recorded = capture.get("normalized_sha256")
        info["capture_manifest"] = {"path": str(capture_path), "sha256": sha256_file(capture_path)}
        info["capture_status"] = capture.get("status", "UNKNOWN")
        info["capture_finished_at_local"] = capture.get("capture_finished_at_asia_shanghai")
        info["provider_publication_time"] = capture.get("provider_publication_evidence", "UNVERIFIED")
        info["normalized_hash_binding"] = "VERIFIED" if recorded == info["sha256"] else "FAILED"
        if recorded != info["sha256"]:
            raise ValueError("交易日历与同目录 capture-manifest 的规范文件 SHA-256 不匹配")
    else:
        info["capture_manifest"] = None
        info["capture_status"] = "NOT_PROVIDED"
        info["normalized_hash_binding"] = "UNVERIFIED"
    info["latest_completed_session"] = latest_completed_session(normalized, now)
    return normalized, info


def _scan_rank_manifests(root: Path) -> list[dict[str, Any]]:
    """递归发现符合前瞻纸面类型的排名 manifest。参数：root 为扫描目录。返回：有效清单及其哈希、信号日、状态和来源抓取摘要；坏文件跳过，不执行排名。"""
    if not root.exists():
        return []
    results: list[dict[str, Any]] = []
    for manifest_path in root.rglob("paper-ranking-manifest.json"):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if manifest.get("record_type") != "PAPER_RANKING_RUN" or manifest.get("classification") != "FORWARD_PAPER":
            continue
        source_capture_path = (manifest.get("input_paths") or {}).get("source_capture_manifest")
        source_capture = None
        if source_capture_path:
            try:
                source_capture = json.loads(Path(source_capture_path).expanduser().read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                source_capture = None
        results.append({
            "path": str(manifest_path.parent),
            "manifest_path": str(manifest_path),
            "manifest_sha256": sha256_file(manifest_path),
            "signal_date": manifest.get("signal_date"),
            "status": manifest.get("status", "UNKNOWN"),
            "finished_at_utc": manifest.get("finished_at_utc") or manifest.get("ranking_generated_at_utc"),
            "source_capture_manifest": source_capture_path,
            "source_capture_sha256": sha256_file(Path(source_capture_path).expanduser()) if source_capture_path and Path(source_capture_path).expanduser().is_file() else None,
            "source_capture_started_local": _local_timestamp((source_capture or {}).get("capture_started_at_utc")),
            "source_capture_finished_local": _local_timestamp((source_capture or {}).get("capture_finished_at_utc") or (source_capture or {}).get("captured_at_utc")),
            "blocking_reasons": manifest.get("blocking_reasons") or manifest.get("reasons") or [],
        })
    return results


def _scan_incomplete_ranking_statuses(root: Path) -> list[dict[str, Any]]:
    """发现历史 NEEDS_DATA 排名状态及已有行情覆盖摘要。参数：root 为私有实验根目录。返回：不完整运行和当前文件覆盖信息；不会把缺失转换为通过。"""
    if not root.exists():
        return []
    results: list[dict[str, Any]] = []
    for status_path in root.rglob("ranking-status.json"):
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if status.get("status") != "NEEDS_DATA" or not status.get("signal_date"):
            continue
        capture_path = status_path.parent / "capture-manifest.json"
        try:
            capture = json.loads(capture_path.read_text(encoding="utf-8")) if capture_path.is_file() else {}
        except (OSError, json.JSONDecodeError):
            capture = {}
        bars_path = status_path.parent / "normalized" / "bars.csv"
        bars_coverage: dict[str, Any] = {"path": str(bars_path) if bars_path.is_file() else None}
        if bars_path.is_file():
            try:
                bars = pd.read_csv(bars_path, usecols=lambda column: column in {"trade_date", "symbol"}, dtype=str)
                bars_coverage.update({
                    "sha256": sha256_file(bars_path),
                    "row_count": int(len(bars)),
                    "latest_trade_date": str(bars["trade_date"].max()) if "trade_date" in bars and not bars.empty else None,
                    "signal_date_row_count": int(bars["trade_date"].astype(str).eq(str(status["signal_date"])).sum()) if "trade_date" in bars else None,
                })
            except (OSError, ValueError, pd.errors.ParserError):
                bars_coverage["read_status"] = "UNVERIFIED"
        else:
            bars_coverage["read_status"] = "NOT_PRESENT"
        results.append({
            "path": str(status_path.parent),
            "status_path": str(status_path),
            "sha256": sha256_file(status_path),
            "signal_date": status.get("signal_date"),
            "status": status.get("status"),
            "blocking_reasons": status.get("blocking_reasons") or [],
            "rankings_generated": status.get("rankings_generated"),
            "capture_manifest_path": str(capture_path) if capture_path.is_file() else None,
            "capture_manifest_sha256": sha256_file(capture_path) if capture_path.is_file() else None,
            "capture_started_at_local": capture.get("created_at_asia_shanghai"),
            "capture_finished_at_local": _local_timestamp(capture.get("capture_finished_at_utc")),
            "bars_coverage": bars_coverage,
        })
    return sorted(results, key=lambda item: (str(item["signal_date"]), str(item["path"])))


def _previous_valid_brief_ranks(
    output_root: Path, *, before_date: str, symbols: list[str], config_sha256: str,
) -> dict[str, Any] | None:
    """读取最近一份更早且输入可重建的同池日报名次；无效/缺失日报不作比较。"""
    allowed_status = {"COMPLETED_REAL_LLM_NEEDS_DATA", "COMPLETED_STUB_NOT_LLM"}
    candidates: list[tuple[str, str, Path, dict[str, Any]]] = []
    if not output_root.is_dir():
        return None
    for manifest_path in output_root.glob("daily-brief-*/brief-manifest.json"):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            signal_date = str(manifest.get("signal_date", ""))
            if signal_date < before_date and manifest.get("status") in allowed_status:
                candidates.append((signal_date, str(manifest.get("generated_at_local", "")), manifest_path, manifest))
        except (OSError, json.JSONDecodeError):
            continue
    for signal_date, generated, manifest_path, manifest in sorted(candidates, reverse=True):
        report_path = manifest_path.parent / "daily-brief.md"
        expected_report_hash = (manifest.get("files") or {}).get("daily-brief.md")
        if not report_path.is_file() or not expected_report_hash or sha256_file(report_path) != expected_report_hash:
            continue
        ranking_dir = manifest.get("ranking_dir")
        if not ranking_dir:
            continue
        try:
            prior_facts = build_paper_ranking_facts(ranking_dir=ranking_dir)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if sorted(prior_facts["scope"]["symbols"]) != sorted(symbols):
            continue
        if prior_facts["sources"]["files"].get("config") != config_sha256:
            continue
        rank_path = Path(prior_facts["sources"]["paths"]["ranking.csv"])
        prior_frame = pd.read_csv(rank_path, dtype={"symbol": str})
        return {
            "signal_date": signal_date,
            "report_path": str(report_path),
            "report_sha256": expected_report_hash,
            "ranking_manifest_path": prior_facts["sources"]["ranking_run_manifest"]["path"],
            "ranking_manifest_sha256": prior_facts["sources"]["ranking_run_manifest"]["sha256"],
            "rank_by_symbol": {
                str(row.symbol): int(row.rank) for row in prior_frame.itertuples(index=False)
            },
        }
    return None


def _fixed_pool_daily_rows(
    *, bars: pd.DataFrame, universe: pd.DataFrame, window_audit: pd.DataFrame,
    sealed_ranking: pd.DataFrame, config: Mapping[str, Any], signal_date: str,
    previous_rank_by_symbol: Mapping[str, int] | None,
) -> list[dict[str, Any]]:
    """按排名器同一动量与资格逻辑，为固定池每只证券生成事实行。"""
    required_universe = {"trade_date", "symbol", "pool_status", "is_listed", "is_suspended", "is_st"}
    if not required_universe.issubset(universe.columns):
        raise ValueError("固定池逐股表缺少点时成员或状态字段")
    signal_universe = universe.loc[universe["trade_date"].astype(str).eq(signal_date)].copy()
    if signal_universe.empty or signal_universe["symbol"].astype(str).duplicated().any():
        raise ValueError("固定池逐股表的信号日成员为空或重复")
    signal_bars = bars.loc[bars["trade_date"].astype(str).eq(signal_date)].copy()
    if signal_bars.empty or signal_bars["symbol"].astype(str).duplicated().any():
        raise ValueError("固定池逐股表的信号日行情为空或重复")
    symbols = set(signal_universe["symbol"].astype(str))
    if set(signal_bars["symbol"].astype(str)) != symbols:
        raise ValueError("信号日行情证券集合与点时固定池不一致")
    if "symbol" not in window_audit or window_audit["symbol"].astype(str).duplicated().any():
        raise ValueError("固定池逐股表的窗口审计证券字段缺失或重复")
    if set(window_audit["symbol"].astype(str)) != symbols:
        raise ValueError("窗口审计证券集合与点时固定池不一致")

    strategy = config["strategy"]
    market = config["market"]
    lookback = int(strategy["lookback_sessions"])
    threshold = float(strategy.get("min_momentum", 0.0))
    max_positions = int(strategy["max_positions"])
    featured = add_momentum(bars, lookback, normalized=True)
    day = featured.loc[featured["trade_date"].astype(str).eq(signal_date)].copy()
    ranked = rank_precomputed_day(day, strategy, market, require_order_rules=False)
    rank_by_symbol = {str(row.symbol): int(row.rank) for row in ranked.itertuples(index=False)}
    momentum_by_symbol = {str(row.symbol): float(row.momentum) for row in day.itertuples(index=False)}
    if not {"symbol", "momentum", "rank"}.issubset(sealed_ranking.columns):
        raise ValueError("封存排名缺少证券、动量或名次字段")
    sealed = sealed_ranking.copy()
    sealed["symbol"] = sealed["symbol"].astype(str)
    sealed["rank"] = pd.to_numeric(sealed["rank"], errors="coerce")
    sealed["momentum"] = pd.to_numeric(sealed["momentum"], errors="coerce")
    if sealed["symbol"].duplicated().any() or sealed[["rank", "momentum"]].isna().any().any():
        raise ValueError("封存排名存在重复证券或无效动量/名次")
    sealed_rank_by_symbol = {str(row.symbol): int(row.rank) for row in sealed.itertuples(index=False)}
    if set(sealed_rank_by_symbol) != set(rank_by_symbol):
        raise ValueError("逐股表重算候选集合与封存排名不一致")
    for row in sealed.itertuples(index=False):
        if rank_by_symbol[str(row.symbol)] != int(row.rank) or abs(momentum_by_symbol[str(row.symbol)] - float(row.momentum)) > 1e-12:
            raise ValueError(f"逐股表重算动量/名次与封存排名不一致：{row.symbol}")
    bars_by_symbol = {str(row.symbol): row for row in day.itertuples(index=False)}
    universe_by_symbol = signal_universe.set_index(signal_universe["symbol"].astype(str)).to_dict(orient="index")
    window_by_symbol = window_audit.set_index(window_audit["symbol"].astype(str)).to_dict(orient="index")
    previous_rank_by_symbol = previous_rank_by_symbol or {}
    rows: list[dict[str, Any]] = []
    for symbol in sorted(symbols):
        security = bars_by_symbol[symbol]
        member = universe_by_symbol[symbol]
        window = window_by_symbol[symbol]
        member_status = str(member.get("pool_status", "UNKNOWN"))
        state_values: dict[str, Any] = {}
        for field in ("is_listed", "is_suspended", "is_st"):
            pool_value = parse_optional_bool(pd.Series([member.get(field, pd.NA)])).iloc[0]
            bar_value = parse_optional_bool(pd.Series([getattr(security, field, pd.NA)])).iloc[0]
            if pd.isna(pool_value) != pd.isna(bar_value) or (
                not pd.isna(pool_value) and not pd.isna(bar_value) and bool(pool_value) != bool(bar_value)
            ):
                raise ValueError(f"固定池逐股表中点时成员与行情状态不一致：{symbol} {field}")
            state_values[field] = pool_value
        listed = state_values["is_listed"]
        suspended = state_values["is_suspended"]
        st_flag = state_values["is_st"]
        window_status = str(window.get("window_status", "UNKNOWN"))
        can_buy, status_reason = status_is_buy_eligible(pd.Series(security._asdict()), market, require_order_rules=False)
        momentum = momentum_by_symbol.get(symbol)
        rank = rank_by_symbol.get(symbol)
        if member_status != "STOCK_MEMBER":
            selection_reason = f"当日成员状态为 {member_status}，不进入买入候选"
        elif not can_buy:
            selection_reason = status_reason or "当日买入资格未通过"
        elif momentum is None or not pd.notna(momentum):
            selection_reason = f"{lookback} 日动量不可用（窗口或价格口径无效）"
        elif momentum < threshold:
            selection_reason = f"{lookback} 日动量 {momentum:.4%} 低于阈值 {threshold:.4%}"
        elif rank is not None and rank <= max_positions:
            selection_reason = f"通过状态与动量筛选，名次 {rank} 在前 {max_positions} 名内"
        elif rank is not None:
            selection_reason = f"通过状态与动量筛选，但名次 {rank} 超过持仓上限 {max_positions}"
        else:
            selection_reason = "未进入排名；程序原因待核"
        if window_status == "COMPLETE":
            h1_reason = "H1 窗口通过"
        elif window_status == "COMPLETE_WITH_SUSPENSION":
            h1_reason = "H1 排除：21 开市日窗口含停牌记录"
        else:
            h1_reason = f"H1 不准入：窗口状态 {window_status}"
        prior_rank = previous_rank_by_symbol.get(symbol)
        if previous_rank_by_symbol:
            previous_label = f"#{prior_rank}" if prior_rank is not None else "未入候选"
            current_label = f"#{rank}" if rank is not None else "未入候选"
            rank_change = f"{previous_label} → {current_label}"
            if prior_rank is not None and rank is not None:
                rank_change += f"（名次变化 {prior_rank - rank:+d}）"
        else:
            rank_change = "无可比的上一份有效同池日报"

        def state_label(value: Any) -> str:
            return "UNKNOWN" if pd.isna(value) else ("是" if bool(value) else "否")

        rows.append({
            "symbol": symbol,
            "pool_status": member_status,
            "listed": state_label(listed),
            "st": state_label(st_flag),
            "suspended": state_label(suspended),
            "window_status": window_status,
            "window_suspended_sessions": str(window.get("suspended_sessions", "") or "无"),
            "momentum_20d": momentum if momentum is not None and pd.notna(momentum) else None,
            "momentum_lookback_sessions": lookback,
            "min_momentum_threshold": threshold,
            "baseline_rank": rank,
            "baseline_selection": "入选" if rank is not None and rank <= max_positions else "落选",
            "baseline_reason": selection_reason,
            "h1_reason": h1_reason,
            "previous_rank": prior_rank,
            "rank_change": rank_change,
        })
    return rows


def _daily_rows_from_sealed_candidate_audit(
    *, candidate_audit: pd.DataFrame, sealed_ranking: pd.DataFrame, bars: pd.DataFrame,
    universe: pd.DataFrame, window_audit: pd.DataFrame, config: Mapping[str, Any],
    signal_date: str, previous_rank_by_symbol: Mapping[str, int] | None,
) -> list[dict[str, Any]]:
    """校验并消费排名器封存的逐股资格说明；不重算动量或名次。"""
    required = {
        "signal_date", "symbol", "pool_status", "momentum_lookback_sessions", "momentum",
        "min_momentum_threshold", "buy_eligible", "eligibility_reason", "rank",
        "selected_target", "selection_reason",
    }
    if not required.issubset(candidate_audit.columns):
        raise ValueError("封存逐股审计缺少必需字段")
    if candidate_audit["symbol"].astype(str).duplicated().any():
        raise ValueError("封存逐股审计证券重复")
    expected_symbols = set(universe.loc[
        universe["trade_date"].astype(str).eq(signal_date), "symbol",
    ].astype(str))
    audit_symbols = set(candidate_audit["symbol"].astype(str))
    if not expected_symbols or audit_symbols != expected_symbols:
        raise ValueError("封存逐股审计与信号日点时股票池证券集合不一致")
    if set(window_audit["symbol"].astype(str)) != expected_symbols:
        raise ValueError("封存逐股审计与窗口审计证券集合不一致")

    lookback = int(config["strategy"]["lookback_sessions"])
    threshold = float(config["strategy"].get("min_momentum", 0.0))
    max_positions = int(config["strategy"]["max_positions"])
    audit = candidate_audit.copy()
    audit["symbol"] = audit["symbol"].astype(str)
    audit["momentum"] = pd.to_numeric(audit["momentum"], errors="coerce")
    audit["rank"] = pd.to_numeric(audit["rank"], errors="coerce")
    audit["momentum_lookback_sessions"] = pd.to_numeric(audit["momentum_lookback_sessions"], errors="coerce")
    audit["min_momentum_threshold"] = pd.to_numeric(audit["min_momentum_threshold"], errors="coerce")
    if audit["momentum_lookback_sessions"].isna().any() or not audit["momentum_lookback_sessions"].eq(lookback).all():
        raise ValueError("封存逐股审计动量周期与配置不一致")
    if audit["min_momentum_threshold"].isna().any() or not audit["min_momentum_threshold"].eq(threshold).all():
        raise ValueError("封存逐股审计阈值与配置不一致")
    if not audit["signal_date"].astype(str).eq(signal_date).all():
        raise ValueError("封存逐股审计信号日期不一致")

    ranking = sealed_ranking.copy()
    ranking["symbol"] = ranking["symbol"].astype(str)
    ranking["rank"] = pd.to_numeric(ranking["rank"], errors="coerce")
    ranking["momentum"] = pd.to_numeric(ranking["momentum"], errors="coerce")
    ranked_audit = audit.loc[audit["rank"].notna()].copy()
    if set(ranked_audit["symbol"]) != set(ranking["symbol"]):
        raise ValueError("封存逐股审计候选集合与 ranking.csv 不一致")
    ranking_by_symbol = ranking.set_index("symbol")
    for row in ranked_audit.itertuples(index=False):
        actual = ranking_by_symbol.loc[str(row.symbol)]
        if int(row.rank) != int(actual["rank"]) or abs(float(row.momentum) - float(actual["momentum"])) > 1e-12:
            raise ValueError(f"封存逐股审计动量/名次与 ranking.csv 不一致：{row.symbol}")
        if bool(row.selected_target) != (int(row.rank) <= max_positions):
            raise ValueError(f"封存逐股审计目标标记与持仓上限不一致：{row.symbol}")

    signal_universe = universe.loc[universe["trade_date"].astype(str).eq(signal_date)].copy()
    signal_bars = bars.loc[bars["trade_date"].astype(str).eq(signal_date)].copy()
    if signal_bars["symbol"].astype(str).duplicated().any() or set(signal_bars["symbol"].astype(str)) != expected_symbols:
        raise ValueError("封存逐股审计的信号日行情缺失或重复")
    member_by_symbol = signal_universe.set_index(signal_universe["symbol"].astype(str)).to_dict(orient="index")
    bar_by_symbol = signal_bars.set_index(signal_bars["symbol"].astype(str)).to_dict(orient="index")
    window_by_symbol = window_audit.set_index(window_audit["symbol"].astype(str)).to_dict(orient="index")
    audit_by_symbol = audit.set_index("symbol").to_dict(orient="index")
    previous_rank_by_symbol = previous_rank_by_symbol or {}
    rows: list[dict[str, Any]] = []
    for symbol in sorted(expected_symbols):
        item, member, bar, window = audit_by_symbol[symbol], member_by_symbol[symbol], bar_by_symbol[symbol], window_by_symbol[symbol]
        for field in ("is_listed", "is_suspended", "is_st"):
            left = parse_optional_bool(pd.Series([member.get(field, pd.NA)])).iloc[0]
            right = parse_optional_bool(pd.Series([bar.get(field, pd.NA)])).iloc[0]
            if pd.isna(left) != pd.isna(right) or (not pd.isna(left) and not pd.isna(right) and bool(left) != bool(right)):
                raise ValueError(f"封存逐股审计状态与点时行情不一致：{symbol} {field}")
        rank = None if pd.isna(item["rank"]) else int(item["rank"])
        prior_rank = previous_rank_by_symbol.get(symbol)
        previous_label = f"#{prior_rank}" if prior_rank is not None else "未入候选"
        current_label = f"#{rank}" if rank is not None else "未入候选"
        rank_change = f"{previous_label} → {current_label}"
        if prior_rank is not None and rank is not None:
            rank_change += f"（名次变化 {prior_rank - rank:+d}）"
        status_labels = {
            field: "UNKNOWN" if pd.isna(parse_optional_bool(pd.Series([member.get(field, pd.NA)])).iloc[0])
            else ("是" if bool(parse_optional_bool(pd.Series([member.get(field, pd.NA)])).iloc[0]) else "否")
            for field in ("is_listed", "is_st", "is_suspended")
        }
        window_status = str(window.get("window_status", "UNKNOWN"))
        if window_status == "COMPLETE":
            h1_reason = "H1 窗口通过"
        elif window_status == "COMPLETE_WITH_SUSPENSION":
            h1_reason = "H1 排除：21 开市日窗口含停牌记录"
        else:
            h1_reason = f"H1 不准入：窗口状态 {window_status}"
        momentum = None if pd.isna(item["momentum"]) else float(item["momentum"])
        rows.append({
            "symbol": symbol,
            "pool_status": str(member.get("pool_status", "UNKNOWN")),
            "listed": status_labels["is_listed"],
            "st": status_labels["is_st"],
            "suspended": status_labels["is_suspended"],
            "window_status": window_status,
            "window_suspended_sessions": str(window.get("suspended_sessions", "") or "无"),
            "momentum_20d": momentum,
            "momentum_lookback_sessions": lookback,
            "min_momentum_threshold": threshold,
            "baseline_rank": rank,
            "baseline_selection": "入选" if bool(item["selected_target"]) else "落选",
            "baseline_reason": str(item["selection_reason"]),
            "h1_reason": h1_reason,
            "previous_rank": prior_rank,
            "rank_change": rank_change if previous_rank_by_symbol else "无可比的上一份有效同池日报",
        })
    return rows


def _make_agent_input(
    facts: Mapping[str, Any], *, run_id: str, config_path: Path, summary_path: Path,
) -> dict[str, Any]:
    """从纸面排名事实构造受控研究 Agent 输入。参数：facts 为程序重建事实，run_id 标识本次简报，config_path/summary_path 绑定策略与摘要。返回：经过 schema 验证的输入字典；不含账户成交持仓。"""
    config = load_config(config_path)
    strategy = config.get("strategy", {})
    summary_facts = {
        "signal_date": facts["signal_date"],
        "scope": facts["scope"],
        "window_gate": facts["window_gate"],
        "ranking": facts["ranking"],
        "data_capture": facts["data_capture"],
        "limitations": facts["limitations"],
        "execution_boundaries": facts["execution_boundaries"],
    }
    evidence_statuses = {
        "DATA_CAPTURE": "RECORDED",
        "LIMITATIONS": "UNVERIFIED",
    }
    evidence_catalog = [
        {
            "fact_id": fact_id,
            "statement": item["claim"],
            "artifact_sha256": item["sha256"],
            "evidence_status": evidence_statuses.get(fact_id, "RECONSTRUCTED"),
        }
        for fact_id, item in sorted(facts["evidence_catalog"].items())
    ]
    summary_doc = {
        "schema": "cehuan.daily_research_summary.v1",
        "summary_id": run_id,
        "facts": summary_facts,
        "evidence_catalog": evidence_catalog,
    }
    summary_digest = hashlib.sha256(
        (json.dumps(summary_doc, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
    ).hexdigest()
    capability = build_experiment_capabilities(config)
    return {
        "schema_version": 1,
        "research_id": run_id,
        "objective": "基于最近已完成交易日的程序事实提出一条待研究、需人工审核的结构化假设；不得形成策略结论或交易指令。",
        "scope": {
            "market": "CN_A_SHARE",
            "start_date": facts["signal_date"],
            "end_date": facts["signal_date"],
            "universe_id": "small-scope-" + hashlib.sha256(",".join(facts["scope"]["symbols"]).encode()).hexdigest()[:16],
        },
        "data_trust": {
            "input_file_integrity": {"status": "RECONSTRUCTED", "scope": "排名运行清单及输入文件哈希复核"},
            "canonical_data_quality": {"status": "RECONSTRUCTED", "scope": "冻结排名和 21 日窗口审计"},
            "checkpoint_binding": {"status": "NOT_USED", "scope": "每日纸面候选简报不使用回测 checkpoint"},
            "historical_availability_and_vendor_vintage": {"status": "UNVERIFIED", "scope": "供应商发布时间未核实"},
            "market_rule_coverage": {"status": "FALLBACK_USED", "scope": "未完成全市场有效日期规则核验"},
            "fee_coverage": {"status": "UNVERIFIED", "scope": "不计算收益或费用"},
            "corporate_action_coverage": {"status": "INCOMPLETE_UNVERIFIED", "scope": "不完整；无记录不等于无事件"},
            "formal_baseline": {"status": "NOT_READY"},
            "overall": "REAL_MARKET_DATA_RESEARCH_SUMMARY_NOT_FORMAL_BACKTEST",
        },
        "frozen_strategy": {
            "strategy_id": str(strategy.get("name", "UNKNOWN")),
            "config_sha256": sha256_file(config_path),
            "parameters": {
                key: strategy.get(key)
                for key in ("lookback_sessions", "rebalance_sessions", "max_positions", "max_position_weight", "max_total_exposure", "min_momentum")
            },
        },
        "prior_experiments": [],
        "known_data_gaps": list(facts["limitations"]),
        "allowed_actions": ["PROPOSE_HYPOTHESIS", "EXPLAIN_EVIDENCE", "DESIGN_VALIDATION"],
        "forbidden_actions": [
            "MODIFY_ACTIVE_STRATEGY", "EXECUTE_BACKTEST_WITHOUT_APPROVAL",
            "GENERATE_BROKER_ORDER", "CONNECT_BROKER_ACCOUNT",
        ],
        "experiment_capabilities": capability,
        "market_research_summary": {
            "schema": "cehuan.real_market_research_summary_input.v1",
            "summary_id": run_id,
            "summary_sha256": summary_digest,
            "classification": "REAL_MARKET_DATA_RESEARCH_SUMMARY_NOT_FORMAL_BACKTEST",
            "facts": summary_facts,
            "evidence_catalog": evidence_catalog,
        },
        "_summary_document": summary_doc,
        "_summary_path": str(summary_path),
    }


class _DailyBriefStubModel:
    """本地流程验证用的确定性 Stub 适配器。其文本不是 LLM 结论，也不表示真实市场研究。"""

    provider = "stub"
    model = "cehuan-daily-brief-stub-v1"

    def generate(self, *, phase: str, prompt: str, context: Mapping[str, Any]) -> ModelReply:
        """为每日简报生成假设响应。参数：phase 为阶段，prompt/context 为受控输入。返回：结构化 ModelReply；Stub 模式不会访问外部服务。"""
        payload = context["research_input"]
        summary = payload["market_research_summary"]
        evidence = summary["evidence_catalog"][0]
        capabilities = payload["experiment_capabilities"]["supported_parameters"][0]
        current = capabilities["current_value"]
        minimum, maximum = capabilities["minimum_inclusive"], capabilities["maximum_inclusive"]
        next_value = current + 1 if current < maximum else current - 1
        proposal = {
            "schema_version": 1,
            "hypothesis_id": f"{payload['research_id']}-{phase}-hypothesis",
            "experiment_id": context["experiment_id"],
            "input_data_digest": context["input_data_digest"],
            "problem_observed": "Stub 仅验证每日简报的结构化输入与证据绑定，不是市场研究结论。",
            "proposed_changes": [{"config_path": capabilities["config_path"], "current_value": current, "proposed_value": next_value, "reason": "合成流程验证；没有应用。"}],
            "rationale": "仅用于检查格式、哈希和安全边界。",
            "evidence": [{
                "description": evidence["statement"],
                "artifact_sha256": evidence["artifact_sha256"],
                "evidence_status": evidence["evidence_status"],
                "source_fact_id": evidence["fact_id"],
            }],
            "required_data": ["新鲜且冻结的交易日数据", "逐证券状态与来源时点证据"],
            "known_limitations": ["Stub 输出不代表真实模型解释。", "正式基线 NOT_READY。"],
            "validation_plan": "不执行任何实验；仅验证本地简报格式。",
            "status": "NEEDS_DATA",
            "human_review_required": True,
            "may_modify_active_strategy": False,
            "may_generate_orders": False,
        }
        return ModelReply(json.dumps(proposal, ensure_ascii=False), self.provider, self.model)


def _report_markdown(
    *, status: str, target_date: str, run_time: str, calendar_info: Mapping[str, Any],
    facts: Mapping[str, Any] | None, hypothesis: Mapping[str, Any] | None,
    proposal_review: Mapping[str, Any] | None, model_audit: Mapping[str, Any],
    blocking_reasons: list[str], latest_ranking: Mapping[str, Any] | None,
) -> str:
    """生成面向用户的中文每日研究报告。参数：状态、目标日期、运行时间、日历信息、程序事实、可选模型假设/审查、模型审计、阻断原因和最近排名共同决定内容。返回：Markdown 文本，清楚区分事实与建议。"""
    lines = [
        f"# {target_date} 策环每日人工研究简报",
        "",
        f"- 简报状态：`{status}`；最近已完成交易日：`{target_date}`；本机生成时间：`{run_time}`（Asia/Shanghai）。",
        f"- 交易日历来源：`{', '.join(calendar_info.get('source', [])) or 'UNKNOWN'}`；日历字段抓取时间（UTC）：`{', '.join(calendar_info.get('retrieved_at_utc', [])) or 'UNKNOWN'}`；抓取清单记录的本机完成时间：`{calendar_info.get('capture_finished_at_local') or 'UNKNOWN'}`；供应商发布时间：`{calendar_info.get('provider_publication_time', 'UNVERIFIED')}`。",
        "- 性质：研究候选简报，不是个人交易建议，不生成可执行股数或委托。正式基线 `NOT_READY`。",
        "",
        "## 程序核实的事实",
        "",
    ]
    if facts is None:
        lines.extend([
            "- 目前没有与最近已完成交易日匹配、且状态为 CAPTURED 的封存 FORWARD_PAPER 排名；因此本简报没有排名事实，也没有请求模型。",
            f"- 最近发现的已封存排名：`{latest_ranking.get('signal_date') if latest_ranking else 'NONE'}`，状态 `{latest_ranking.get('status') if latest_ranking else 'NONE'}`；运行目录 `{latest_ranking.get('path') if latest_ranking else 'NONE'}`；排名生成时间 UTC `{latest_ranking.get('finished_at_utc') if latest_ranking else 'UNKNOWN'}`；行情本机抓取区间 `{latest_ranking.get('source_capture_started_local') if latest_ranking else 'UNKNOWN'}` 至 `{latest_ranking.get('source_capture_finished_local') if latest_ranking else 'UNKNOWN'}`。该旧结果不用于代表当前交易日。",
            "- 当前日期尚未在已登记、带来源清单的输入链中核验到当天行情、对应点时成员、逐日上市/ST/停牌状态、完整 21 个开市日规范价格窗口及通过门控的排名；未登记的原始文件不据此推断为存在或不存在。",
        ])
    else:
        ranking = facts["ranking"]
        lines.extend([
            f"- 排名数据日期：`{facts['signal_date']}`；研究池 `{facts['scope']['label']}`，共 {facts['scope']['symbol_count']} 只；原候选 {ranking['original_count']} 条，H1 候选 {ranking['h1_count']} 条。",
            f"- 原 Top 5：{', '.join(row['symbol'] for row in ranking['original_top5']) or '无'}。",
            f"- H1 Top 5：{', '.join(row['symbol'] for row in ranking['h1_top5']) or '无'}。",
            f"- H1 窗口检查通过 {facts['window_gate']['passed_symbol_count']}/{facts['scope']['symbol_count']}；直接差异：{ranking['direct_reason']}",
            f"- 行情来源：{', '.join(facts['data_capture']['price_sources']) or 'UNKNOWN'}；状态来源：{facts['data_capture']['status_source']}；本机行情抓取区间：{facts['data_capture']['local_capture_interval']}；供应商发布时间：{facts['data_capture']['provider_publication_time']}。",
        ])
        fixed_table = facts.get("fixed_pool_daily_table") or {}
        table_rows = fixed_table.get("rows") or []
        if table_rows:
            previous = fixed_table.get("previous_valid_brief") or {}
            previous_label = (
                f"{previous.get('signal_date')}（{previous.get('report_path')}）"
                if previous else "无可用上一份有效同池日报"
            )
            lines.extend([
                "",
                "## 固定池逐股检查",
                "",
                f"名次变化对照：{previous_label}。新排名读取排名器封存的动量周期与资格解释；旧排名通过原输入重算核对。名次只表示候选排序，不表示收益或可成交性。",
                "",
                "| 证券 | 点时成员 | 上市 | ST | 当日停牌 | 21 日窗口 | 动量周期 | 动量 | 阈值 | 基线结果/原因 | H1 窗口 | 上次名次 → 本次名次 |",
                "|---|---|---|---|---|---|---:|---:|---|---|---|",
            ])
            for row in table_rows:
                lookback = int(row["momentum_lookback_sessions"])
                momentum = row.get("momentum_20d")
                momentum_text = "UNKNOWN" if momentum is None else f"{float(momentum):.3%}"
                threshold_text = f"{float(row['min_momentum_threshold']):.3%}"
                baseline_text = f"{row['baseline_selection']}：{row['baseline_reason']}"
                window_text = str(row["window_status"])
                if row.get("window_suspended_sessions") not in {None, "", "无", "nan"}:
                    window_text += f"（停牌日 {row['window_suspended_sessions']}）"
                cells = [
                    row["symbol"], row["pool_status"], row["listed"], row["st"], row["suspended"],
                    window_text, f"{lookback} 日", momentum_text, threshold_text, baseline_text,
                    row["h1_reason"], row["rank_change"],
                ]
                lines.append("| " + " | ".join(str(value).replace("|", "\\|") for value in cells) + " |")
    lines.extend(["", "## 模型研究假设（仅建议，不是策略结论）", ""])
    if hypothesis is None:
        lines.append(f"- 未生成假设：`{model_audit.get('status', status)}`。本次模型请求数 {model_audit.get('call_count', 0)}；费用状态 `{model_audit.get('cost_status', 'UNKNOWN')}`。")
    else:
        lines.extend([
            f"- 模型路径：`{model_audit.get('selected_mode')}`；provider/model：`{model_audit.get('provider') or 'UNKNOWN'}` / `{model_audit.get('model') or 'UNKNOWN'}`；调用次数 {model_audit.get('call_count', 0)}；usage `{json.dumps(model_audit.get('usage'), ensure_ascii=False, sort_keys=True) if model_audit.get('usage') else 'UNKNOWN'}`；费用 `{model_audit.get('cost_status', 'UNKNOWN_NO_RELIABLE_RATE')}`。",
            "- 本地产生的 Stub 内容仅用于流程测试，不是 LLM 输出。" if model_audit.get("selected_mode") == "stub" else "- 以下文字是模型建议，不能视为程序事实或已验证策略结论。",
            f"- 状态：`{hypothesis['status']}`；待研究问题：{hypothesis['problem_observed']}",
            f"- 假设理由：{hypothesis['rationale']}",
            f"- 拟研究的单变量：{json.dumps(hypothesis['proposed_changes'], ensure_ascii=False)}；程序审核：`{proposal_review.get('status') if proposal_review else 'NOT_REVIEWED'}`。没有应用到有效策略。",
            f"- 验证计划：{hypothesis['validation_plan']}",
            f"- 所引证据：{json.dumps(hypothesis['evidence'], ensure_ascii=False)}",
        ])
    lines.extend([
        "",
        "## 未核实项",
        "",
        *(f"- {reason}" for reason in (blocking_reasons if facts is None else facts["limitations"])),
        "",
        "## 需要人工检查的风险",
        "",
        "- 确认数据日期与本机抓取时间；检查 ST/停牌/上市状态是否有来源及时间证据；核对窗口缺日、复权口径和代码身份；不得把 H1 排名差异解释成收益或可成交性改善。",
        "- 不计算收益、NAV 或回撤；不修改当前策略；不连接华泰；不生成订单。",
        "",
        "## 输入与产物哈希",
        "",
        f"- 交易日历：`{calendar_info['path']}`；SHA-256 `{calendar_info['sha256']}`。",
    ])
    if calendar_info.get("capture_manifest"):
        lines.append(
            f"- 交易日历抓取清单：`{calendar_info['capture_manifest']['path']}`；SHA-256 `{calendar_info['capture_manifest']['sha256']}`。"
        )
    if facts is not None and isinstance(facts.get("sources"), Mapping):
        lines.extend([
            f"- 排名运行清单：`{facts['sources']['ranking_run_manifest']['path']}`；SHA-256 `{facts['sources']['ranking_run_manifest']['sha256']}`。",
            f"- 抓取清单：`{facts['sources']['input_capture_manifest']['path']}`；SHA-256 `{facts['sources']['input_capture_manifest']['sha256']}`。",
            *[
                f"- `{name}`：SHA-256 `{digest}`。"
                for name, digest in sorted(facts["sources"]["files"].items())
            ],
        ])
    return "\n".join(lines) + "\n"


def run_daily_research_brief(
    *, calendar_path: str | Path, ranking_root: str | Path = "data/private/experiments",
    output_root: str | Path = "outputs/daily-research-briefs", model_mode: str,
    agent_config_path: str | Path | None = None, config_path: str | Path = DEFAULT_CONFIG,
    now: datetime | None = None,
) -> Path:
    """基于最近已完成交易日和封存排名生成每日研究简报。参数：calendar_path 为日历，ranking_root 为排名归档根目录，output_root 为新报告目录，model_mode 显式选择模型方式，agent/config 路径提供设置，now 可固定运行时点。返回：运行 ID、状态和报告路径。副作用：写运行产物；llm 模式可能发送脱敏研究输入并计费。若排名或数据新鲜度门控未通过，则不生成排名事实/模型调用。"""
    local_now = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    started = local_now.isoformat(timespec="seconds")
    calendar_file = _repo_path(calendar_path)
    rank_root = _repo_path(ranking_root)
    root = _repo_path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    if model_mode not in {"stub", "llm"}:
        raise ValueError("model_mode 必须显式为 stub 或 llm")
    _, calendar_info = _load_calendar(calendar_file, local_now)
    target_date = str(calendar_info["latest_completed_session"])
    manifests = _scan_rank_manifests(rank_root)
    incomplete_statuses = _scan_incomplete_ranking_statuses(rank_root)
    latest_captured = sorted(
        (item for item in manifests if item["status"] in {"CAPTURED", "CAPTURED_WITH_EXCLUSIONS"}),
        key=lambda item: (str(item.get("signal_date") or ""), str(item.get("finished_at_utc") or "")),
    )
    latest_ranking = latest_captured[-1] if latest_captured else None
    matching = [
        item for item in manifests
        if item.get("signal_date") == target_date and item["status"] in {"CAPTURED", "CAPTURED_WITH_EXCLUSIONS"}
    ]
    matching.sort(key=lambda item: str(item.get("finished_at_utc") or ""))
    facts: dict[str, Any] | None = None
    blocking_reasons: list[str] = []
    model_audit: dict[str, Any] = {
        "requested_mode": model_mode,
        "selected_mode": None,
        "provider": None,
        "model": None,
        "call_count": 0,
        "retry_count": 0,
        "usage": None,
        "cost_status": "UNKNOWN_NO_RELIABLE_RATE",
        "api_key_logged": False,
        "account_data_sent": False,
        "broker_data_sent": False,
    }
    hypothesis: dict[str, Any] | None = None
    proposal_review: dict[str, Any] | None = None
    status = "NEEDS_DATA"
    if not matching:
        same_day = [item for item in manifests if item.get("signal_date") == target_date]
        blocking_reasons.append(f"最近已完成交易日 {target_date} 没有 CAPTURED 的 FORWARD_PAPER 排名。")
        if same_day:
            blocking_reasons.extend(
                f"{item['status']} 产物 {item['path']}：{item['blocking_reasons'] or ['清单未记录具体原因']}"
                for item in same_day
            )
        blocking_reasons.extend([
            "需要新鲜的研究日行情、与固定研究池匹配的点时成员、逐日上市/ST/停牌状态、完整 21 个开市日的价格窗口及绑定这些输入的 capture manifest。",
            "供应商发布时间必须单独记录；没有证据时保持 UNVERIFIED。",
        ])
        if incomplete_statuses:
            latest_incomplete = incomplete_statuses[-1]
            reason_labels = {
                "signal-date membership does not confirm all ten frozen securities": "信号日名单没有确认冻结的全部 10 只证券",
                "10 security-session rows have unknown listing/ST/suspension state": "10 个证券-交易日的上市/ST/停牌状态未知",
            }
            reasons = [reason_labels.get(str(reason), str(reason)) for reason in latest_incomplete["blocking_reasons"]]
            bars_coverage = latest_incomplete.get("bars_coverage", {})
            bars_summary = (
                f"该次尝试的规范行情 {bars_coverage.get('row_count')} 行，最新日期 {bars_coverage.get('latest_trade_date')}，"
                f"信号日行情行数 {bars_coverage.get('signal_date_row_count')}，行情文件 SHA-256 {bars_coverage.get('sha256')}。"
                if bars_coverage.get("sha256") else "该次尝试未提供可核验的规范行情文件。"
            )
            blocking_reasons.append(
                "最近一次有界纸面采集尝试："
                f"{latest_incomplete['signal_date']} {latest_incomplete['status']}；"
                f"本机采集时间 {latest_incomplete['capture_started_at_local'] or 'UNKNOWN'} 至 {latest_incomplete['capture_finished_at_local'] or 'UNKNOWN'}；"
                f"原因：{'；'.join(reasons) if reasons else '未记录具体原因'}；"
                f"{bars_summary}产物 {latest_incomplete['path']}，状态文件 SHA-256 {latest_incomplete['sha256']}，"
                f"采集清单 SHA-256 {latest_incomplete['capture_manifest_sha256'] or 'UNKNOWN'}。"
            )
    else:
        selected = matching[-1]
        try:
            facts = build_paper_ranking_facts(ranking_dir=selected["path"])
            if facts["signal_date"] != target_date:
                raise ValueError("排名日期与最近已完成交易日不一致")
            generated_local = datetime.fromisoformat(facts["ranking_generated_at_local"])
            capture_start_local = facts["data_capture"]["local_capture_interval"][0]
            capture_end_local = facts["data_capture"]["local_capture_interval"][1]
            if generated_local.date().isoformat() != target_date:
                raise ValueError("排名生成发生在信号日之后；历史回填不能用作当日前瞻简报")
            if not capture_start_local or not capture_end_local or any(
                datetime.fromisoformat(value).date().isoformat() != target_date
                for value in (capture_start_local, capture_end_local)
            ):
                raise ValueError("行情抓取时间未能证明来自信号日当天；历史回填不能用作当日前瞻简报")
        except Exception as exc:
            blocking_reasons.append(f"当日排名存在但无法通过封存输入重建：{type(exc).__name__}: {str(exc)[:200]}；没有发起模型请求。")
            facts = None
        if facts is not None:
            run_id = f"daily-brief-{target_date.replace('-', '')}-{uuid.uuid4().hex[:8]}"
            config_file = _repo_path(config_path)
            ranking_manifest = json.loads((Path(selected["path"]) / "paper-ranking-manifest.json").read_text(encoding="utf-8"))
            input_paths = ranking_manifest.get("input_paths") or {}
            table_bars = read_bars(_repo_path(input_paths["bars"]))
            table_universe = pd.read_csv(_repo_path(input_paths["point_in_time_universe"]), low_memory=False)
            table_window = pd.read_csv(Path(selected["path"]) / "window-audit.csv", low_memory=False)
            previous_brief = _previous_valid_brief_ranks(
                root,
                before_date=target_date,
                symbols=list(facts["scope"]["symbols"]),
                config_sha256=facts["sources"]["files"]["config"],
            )
            sealed_ranking = pd.read_csv(Path(selected["path"]) / "ranking.csv", low_memory=False)
            effective_config = load_config(config_file)
            candidate_audit_name = ranking_manifest.get("candidate_audit_file")
            if candidate_audit_name:
                candidate_audit_path = Path(selected["path"]) / str(candidate_audit_name)
                expected_candidate_audit_sha = ranking_manifest.get("candidate_audit_file_sha256")
                if not candidate_audit_path.is_file() or not expected_candidate_audit_sha:
                    raise ValueError("排名清单声明了逐股审计文件，但文件或 SHA-256 缺失")
                actual_candidate_audit_sha = sha256_file(candidate_audit_path)
                if actual_candidate_audit_sha != expected_candidate_audit_sha:
                    raise ValueError("逐股审计文件 SHA-256 与排名清单不一致")
                candidate_audit = pd.read_csv(candidate_audit_path, low_memory=False)
                daily_rows = _daily_rows_from_sealed_candidate_audit(
                    candidate_audit=candidate_audit,
                    sealed_ranking=sealed_ranking,
                    bars=table_bars,
                    universe=table_universe,
                    window_audit=table_window,
                    config=effective_config,
                    signal_date=target_date,
                    previous_rank_by_symbol=(previous_brief or {}).get("rank_by_symbol"),
                )
                audit_path_for_report = str(candidate_audit_path)
                audit_sha_for_report = actual_candidate_audit_sha
                ranking_logic = "排名器封存逐股审计；日报校验其哈希、配置周期/阈值、状态与 ranking.csv"
            else:
                daily_rows = _fixed_pool_daily_rows(
                    bars=table_bars,
                    universe=table_universe,
                    window_audit=table_window,
                    sealed_ranking=sealed_ranking,
                    config=effective_config,
                    signal_date=target_date,
                    previous_rank_by_symbol=(previous_brief or {}).get("rank_by_symbol"),
                )
                audit_path_for_report = None
                audit_sha_for_report = None
                ranking_logic = "旧排名兼容路径：从封存行情、点时成员、窗口审计与配置重算并核对 ranking.csv"
            facts["fixed_pool_daily_table"] = {
                "previous_valid_brief": previous_brief,
                "rows": daily_rows,
                "ranking_logic": ranking_logic,
                "ranking_candidate_audit_path": audit_path_for_report,
                "ranking_candidate_audit_sha256": audit_sha_for_report,
            }
            summary_path = root / run_id / "daily-research-summary.json"
            agent_input = _make_agent_input(facts, run_id=run_id, config_path=config_file, summary_path=summary_path)
            run_dir = root / run_id
            run_dir.mkdir(parents=True, exist_ok=False)
            _write_json(agent_input.pop("_summary_document"), summary_path)
            agent_input.pop("_summary_path", None)
            input_path = run_dir / "agent-input.json"
            _write_json(agent_input, input_path)
            input_digest = sha256_file(input_path)
            _write_json(facts, run_dir / "program-facts.json")
            fixed_table_path = run_dir / "fixed-pool-daily-table.csv"
            pd.DataFrame(daily_rows).to_csv(fixed_table_path, index=False)
            model_audit["selected_mode"] = model_mode
            model_audit["input_sha256"] = input_digest
            model: ResearchModel | None = None
            try:
                settings = read_agent_settings(agent_config_path or DEFAULT_AGENT_CONFIG)
                if model_mode == "stub":
                    model = _DailyBriefStubModel()
                else:
                    try:
                        model, resolved = resolve_research_model(settings, "llm")
                    except ValueError:
                        model_audit["failure_category"] = "MISSING_OR_INVALID_LLM_CONFIGURATION"
                        model_audit["api_key_logged"] = False
                        model_audit["account_data_sent"] = False
                        model_audit["status"] = "BLOCKED_CONFIGURATION_MISSING_NO_REQUEST"
                        model = None
                    if model is not None:
                        model_audit.update({
                            "provider": resolved.get("provider"),
                            "model": resolved.get("model"),
                        })
                if model is None:
                    status = "BLOCKED_CONFIGURATION_MISSING_NO_REQUEST"
                else:
                    # No automatic retry in the daily brief: one run means at most one request.
                    hypothesis, hypothesis_audit = generate_validated_hypothesis(
                        model,
                        input_payload=agent_input,
                        phase="initial",
                        input_data_digest=input_digest,
                        experiment_id=f"{run_id}-human-review-only",
                        max_retries=0,
                    )
                    model_audit.update({
                        "provider": hypothesis_audit.get("provider"),
                        "model": hypothesis_audit.get("model"),
                        "call_count": hypothesis_audit.get("attempt_count", 0),
                        "usage": hypothesis_audit.get("response_usage"),
                        "prompt_sha256": hypothesis_audit.get("prompt_sha256"),
                        "status": "HYPOTHESIS_VALIDATED",
                    })
                    if model_mode == "llm":
                        proposal_review = review_research_proposal(hypothesis, load_config(config_file))
                        status = "COMPLETED_REAL_LLM_NEEDS_DATA"
                    else:
                        proposal_review = {"status": "STUB_FLOW_ONLY_NOT_LLM", "items": []}
                        status = "COMPLETED_STUB_NOT_LLM"
                    _write_json(hypothesis, run_dir / "research-hypothesis.json")
                    _write_json(proposal_review, run_dir / "proposal-review.json")
                    model_audit["research_summary_sha256"] = sha256_file(summary_path)
            except ResearchHypothesisRejected as exc:
                model_audit.update(_rejected_hypothesis_audit(exc.audit))
                status = model_audit["status"]
            except Exception as exc:
                model_audit["status"] = "MODEL_REQUEST_FAILED"
                model_audit["failure_type"] = type(exc).__name__
                model_audit["failure_category"] = "CONFIGURATION_OR_REQUEST_FAILED"
                status = "MODEL_REQUEST_FAILED"
            if model_audit.get("call_count", 0) == 0:
                model_audit["call_count"] = 0
            model_audit["cost_status"] = "UNKNOWN_NO_RELIABLE_RATE"
            _write_json(model_audit, run_dir / "model-audit.json")
            facts_output_path = run_dir / "program-facts.json"
            output_paths = [summary_path, input_path, facts_output_path, fixed_table_path, run_dir / "model-audit.json"]
            if (run_dir / "research-hypothesis.json").exists():
                output_paths.extend([run_dir / "research-hypothesis.json", run_dir / "proposal-review.json"])
            report_path = run_dir / "daily-brief.md"
            report_path.write_text(_report_markdown(
                status=status,
                target_date=target_date,
                run_time=started,
                calendar_info=calendar_info,
                facts=facts,
                hypothesis=hypothesis,
                proposal_review=proposal_review,
                model_audit=model_audit,
                blocking_reasons=blocking_reasons,
                latest_ranking=selected,
            ), encoding="utf-8")
            output_paths.append(report_path)
            manifest = {
                "schema": "cehuan.daily_research_brief.v1",
                "run_id": run_id,
                "status": status,
                "classification": REAL_CLASSIFICATION if model_mode == "llm" else "STUB_PATH_VALIDATION_NOT_LLM",
                "signal_date": target_date,
                "generated_at_local": started,
                "calendar": calendar_info,
                "ranking_dir": selected["path"],
                "ranking_manifest_sha256": selected["manifest_sha256"],
                "model": model_audit,
                "files": {path.name: sha256_file(path) for path in output_paths},
                "formal_baseline": "NOT_READY",
                "returns_computed": False,
                "strategy_modified": False,
                "broker_connected": False,
                "orders_generated": False,
            }
            _write_json(manifest, run_dir / "brief-manifest.json")
            return run_dir

    run_id = f"daily-brief-{target_date.replace('-', '')}-{uuid.uuid4().hex[:8]}"
    run_dir = root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    (run_dir / "model-audit.json").write_text(json.dumps({"status": "NOT_CALLED_NO_FRESH_RANKING", **model_audit}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report_path = run_dir / "daily-brief.md"
    report_path.write_text(_report_markdown(
        status=status,
        target_date=target_date,
        run_time=started,
        calendar_info=calendar_info,
        facts=None,
        hypothesis=None,
        proposal_review=None,
        model_audit={"status": status, **model_audit},
        blocking_reasons=blocking_reasons,
        latest_ranking=latest_ranking,
    ), encoding="utf-8")
    manifest = {
        "schema": "cehuan.daily_research_brief.v1",
        "run_id": run_id,
        "status": status,
        "classification": REAL_CLASSIFICATION,
        "signal_date": target_date,
        "generated_at_local": started,
        "calendar": calendar_info,
        "latest_available_ranking": latest_ranking,
        "latest_available_ranking_manifest_sha256": latest_ranking.get("manifest_sha256") if latest_ranking else None,
        "latest_incomplete_ranking_status": incomplete_statuses[-1] if incomplete_statuses else None,
        "matching_rank_count": len(matching),
        "blocking_reasons": blocking_reasons,
        "model": model_audit,
        "files": {
            "model-audit.json": sha256_file(run_dir / "model-audit.json"),
            "daily-brief.md": sha256_file(report_path),
        },
        "formal_baseline": "NOT_READY",
        "returns_computed": False,
        "strategy_modified": False,
        "broker_connected": False,
        "orders_generated": False,
    }
    _write_json(manifest, run_dir / "brief-manifest.json")
    return run_dir
