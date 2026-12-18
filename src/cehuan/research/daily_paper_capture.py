"""每日纸面流程的 BaoStock 采集、规范化、状态校验与输入封存。

该模块实现每日固定池采集边界：请求响应先留原件，再按请求类型校验，随后生成规范行情、
成员与状态视图并封存所有来源哈希。缺字段或不完整成员响应保留为未知并阻断排名。
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Callable
from zoneinfo import ZoneInfo

import pandas as pd

from cehuan.data.baostock_adapter import normalize_baostock_calendar, normalize_baostock_history
from cehuan.data.canonical import canonical_symbol, normalize_bar_frame, write_bars
from cehuan.data.security_identity import normalize_security_identity_events
from cehuan.data.symbols import canonical_daily_capture_symbol

SHANGHAI = ZoneInfo("Asia/Shanghai")
RAW_HISTORY_FIELDS = "date,code,open,high,low,close,preclose,volume,amount,adjustflag,turn,tradestatus,pctChg,isST"
REQUIRED_RAW_FIELDS = set(RAW_HISTORY_FIELDS.split(","))


def _write_json(value: Any, path: Path) -> None:
    """写入采集 manifest、请求日志和 seal 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")


class DailyCaptureBlocked(ValueError):
    """每日采集关键输入不完整时使用的流程阻断异常。调用层将其转成带原因的 NEEDS_DATA 产物，避免缺失输入进入排名。"""
    pass

def sha256_path(path: Path) -> str:
    """流式计算文件 SHA-256。参数：path 为待封存文件。返回：小写十六进制摘要；文件不可读时抛出文件系统异常。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()

def format_utc_timestamp(value: datetime) -> str:
    """把带时区时间规范为 UTC 字符串。参数：value 为采集时点。返回：秒精度 ISO 8601 字符串。异常：时间无时区时抛出 ValueError。"""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("每日采集时间必须带时区")
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

def _vendor_code(symbol: str) -> str:
    """把项目证券代码转成 BaoStock 的市场前缀格式。参数：symbol 为 SH/SZ 规范代码。返回：小写市场前缀加点号的代码字符串。"""
    return f"{symbol[:2].lower()}.{symbol[2:]}"

def _listed(basic: pd.Series | None, day: str) -> Any:
    """用基础资料的 IPO/退市日期判断目标日是否处于上市区间。参数：basic 为单证券基础资料，day 为目标日期。返回：布尔值；无基础资料或上市日期时返回 pandas 缺失值。"""
    if basic is None:
        return pd.NA
    ipo = pd.to_datetime(basic.get("ipoDate", ""), errors="coerce")
    out_date = pd.to_datetime(basic.get("outDate", ""), errors="coerce")
    target = pd.to_datetime(day)
    if pd.isna(ipo):
        return pd.NA
    return bool(target >= ipo and (pd.isna(out_date) or target <= out_date))

def _status_flag(value: Any) -> Any:
    """解析 BaoStock 0/1 状态字段。参数：value 为供应商状态。返回：0→False、1→True，其他值保持缺失/未知。"""
    text = str(value).strip()
    return {"0": False, "1": True}.get(text, pd.NA)

def _suspension(list_status: Any, raw_status: Any, adjusted_status: Any) -> Any:
    """对照成员表及原始/复权日线的交易状态推导停牌标记。参数：三项均为来源状态值。返回：一致且明确时返回是否停牌；缺失或冲突时返回未知。"""
    values = [str(value).strip() for value in (list_status, raw_status, adjusted_status) if str(value).strip() in {"0", "1"}]
    if not values or len(set(values)) != 1:
        return pd.NA
    return values[0] == "0"

def _st(raw_row: pd.Series | None, adjusted_row: pd.Series | None) -> Any:
    """对照原始与复权日线的 isST 字段。参数：raw_row/adjusted_row 为对应日期行情行。返回：两来源一致时返回 ST 布尔值，否则返回未知。"""
    values = []
    for row in (raw_row, adjusted_row):
        if row is None:
            continue
        value = str(row.get("isST", "")).strip()
        if value in {"0", "1"}:
            values.append(value)
    if not values or len(set(values)) != 1:
        return pd.NA
    return values[0] == "1"

def _row_for_day(frame: pd.DataFrame | None, day: str) -> pd.Series | None:
    """从单证券行情中取唯一指定日期记录。参数：frame 为行情表，day 为 YYYY-MM-DD。返回：唯一行 Series；缺失、空表或重复时返回 None。"""
    if frame is None or frame.empty or "date" not in frame:
        return None
    rows = frame.loc[frame["date"].astype(str).eq(day)]
    return rows.iloc[0] if len(rows) == 1 else None

def _request_validation(request_id: str, frame: pd.DataFrame, symbols: tuple[str, ...]) -> str | None:
    """验证一次 BaoStock 请求响应的字段、固定证券范围及关键唯一性。参数：request_id 标识请求类型/证券，frame 为响应 DataFrame，symbols 为冻结池。返回：通过时 None，否则返回安全错误类别字符串；不推断非空响应必然完整。"""
    if request_id == "calendar":
        needed = {"calendar_date", "is_trading_day"}
    elif request_id.startswith("membership:"):
        needed = {"code", "tradeStatus"}
    elif request_id.startswith("basic:"):
        needed = {"code", "ipoDate", "outDate", "type"}
    elif request_id.startswith("bars_raw:"):
        needed = REQUIRED_RAW_FIELDS
    elif request_id.startswith("bars_adjusted:"):
        needed = {"date", "code", "close", "adjustflag"}
    else:
        return "UNKNOWN_REQUEST_TYPE"
    missing = needed.difference(frame.columns)
    if missing:
        return "MISSING_FIELDS:" + ",".join(sorted(missing))
    if frame.empty:
        return "EMPTY_RESPONSE"
    if request_id.startswith("membership:"):
        try:
            codes = frame["code"].map(canonical_daily_capture_symbol)
        except (TypeError, ValueError):
            return "INVALID_SECURITY_CODE"
        if codes.duplicated().any():
            return "DUPLICATE_SECURITY_CODE"
        missing_symbols = sorted(set(symbols).difference(set(codes.astype(str))))
        if missing_symbols:
            return "INCOMPLETE_MEMBER_RESPONSE_UNKNOWN:" + ",".join(missing_symbols)
        if not frame["tradeStatus"].astype(str).str.strip().isin({"0", "1"}).all():
            return "UNKNOWN_TRADE_STATUS"
    if request_id.startswith("basic:"):
        codes = frame["code"].map(canonical_daily_capture_symbol)
        expected = request_id.split(":", 1)[1]
        if len(frame) != 1 or codes.tolist() != [expected] or str(frame.iloc[0]["type"]).strip() != "1":
            return "SECURITY_BASIC_MISMATCH_OR_NOT_EQUITY"
    if request_id.startswith(("bars_raw:", "bars_adjusted:")):
        expected = request_id.split(":", 1)[1]
        if frame["date"].astype(str).duplicated().any():
            return "DUPLICATE_HISTORY_DATE"
        if set(frame["code"].map(canonical_daily_capture_symbol).astype(str)) != {expected}:
            return "HISTORY_SECURITY_MISMATCH"
        expected_flag = "3" if request_id.startswith("bars_raw:") else "1"
        if not frame["adjustflag"].astype(str).str.strip().eq(expected_flag).all():
            return "ADJUSTFLAG_MISMATCH"
    if request_id == "calendar":
        parsed = pd.to_datetime(frame["calendar_date"], errors="coerce")
        flags = frame["is_trading_day"].astype(str).str.strip()
        if parsed.isna().any() or parsed.dt.strftime("%Y-%m-%d").duplicated().any():
            return "INVALID_OR_DUPLICATE_CALENDAR_DATE"
        if not flags.isin({"0", "1"}).all():
            return "UNKNOWN_CALENDAR_OPEN_STATE"
    return None

def collect_daily_inputs(
    *, session: Any, manifest: dict[str, Any], raw_dir: Path,
    raw_frames: dict[str, pd.DataFrame], symbols: tuple[str, ...],
    sessions: list[str], signal_day: str, clock_fn: Callable[[], datetime],
) -> None:
    """按固定顺序为所有证券和窗口日期串行发起数据请求。参数：session 为 BaoStock 会话，manifest/raw_dir/raw_frames 保存审计和响应，symbols/sessions/signal_day 定义冻结范围，clock_fn 提供请求时钟。返回：None；副作用：写入每个请求的原始响应与状态。请求失败会记录而继续其余已登记请求，不扩展股票池。"""
    for symbol in symbols:
        request_capture_data(session, manifest, raw_dir, raw_frames, f"basic:{symbol}", lambda symbol=symbol: session.stock_basic(symbol), symbols, clock_fn)
    for day in sessions:
        request_id = f"membership:{day}"
        if request_id not in raw_frames:
            request_capture_data(session, manifest, raw_dir, raw_frames, request_id, lambda day=day: session.all_stocks(day), symbols, clock_fn)
    start, end = sessions[0], sessions[-1]
    for symbol in symbols:
        raw_id = f"bars_raw:{symbol}"
        if raw_id not in raw_frames:
            request_capture_data(session, manifest, raw_dir, raw_frames, raw_id, lambda symbol=symbol: session.history(symbol, start, end, adjustflag="3", fields=RAW_HISTORY_FIELDS), symbols, clock_fn)
        adjusted_id = f"bars_adjusted:{symbol}"
        if adjusted_id not in raw_frames:
            request_capture_data(session, manifest, raw_dir, raw_frames, adjusted_id, lambda symbol=symbol: session.history(symbol, start, end, adjustflag="1", fields=RAW_HISTORY_FIELDS), symbols, clock_fn)
    manifest["signal_date"] = signal_day

def probe_daily_readiness(
    *, session: Any, manifest: dict[str, Any], raw_dir: Path,
    raw_frames: dict[str, pd.DataFrame], symbols: tuple[str, ...],
    sessions: list[str], signal_day: str, clock_fn: Callable[[], datetime],
) -> list[str]:
    """在全量采集前用三项请求检查当日数据是否已就绪。

    成员响应覆盖整个固定池；原始与后复权行情查询固定池首证券的 21 日窗口，
    并分别检查信号日记录及正数收盘价。通过的原始响应留在 ``raw_frames``，
    后续完整采集直接复用。返回逐项缺失原因；任一项不合格时调用方停止全量采集。
    """
    probe_symbol = symbols[0]
    membership_id = f"membership:{signal_day}"
    raw_id = f"bars_raw:{probe_symbol}"
    adjusted_id = f"bars_adjusted:{probe_symbol}"
    request_capture_data(
        session, manifest, raw_dir, raw_frames, membership_id,
        lambda: session.all_stocks(signal_day), symbols, clock_fn,
    )
    start, end = sessions[0], sessions[-1]
    request_capture_data(
        session, manifest, raw_dir, raw_frames, raw_id,
        lambda: session.history(probe_symbol, start, end, adjustflag="3", fields=RAW_HISTORY_FIELDS),
        symbols, clock_fn,
    )
    request_capture_data(
        session, manifest, raw_dir, raw_frames, adjusted_id,
        lambda: session.history(probe_symbol, start, end, adjustflag="1", fields=RAW_HISTORY_FIELDS),
        symbols, clock_fn,
    )

    checks: list[dict[str, str]] = []
    reasons: list[str] = []
    for request_id, label in (
        (membership_id, "当日固定池成员表"),
        (raw_id, f"{probe_symbol} 当日未复权日线"),
        (adjusted_id, f"{probe_symbol} 当日后复权日线"),
    ):
        info = manifest.get("requests", {}).get(request_id, {})
        frame = raw_frames.get(request_id)
        status = info.get("status", "MISSING_REQUEST")
        reason = str(info.get("error_category") or status)
        if status == "SUCCESS" and request_id.startswith("bars_"):
            rows = frame.loc[frame["date"].astype(str).eq(signal_day)] if frame is not None else pd.DataFrame()
            if len(rows) != 1:
                status, reason = "MISSING_SIGNAL_DATE", f"信号日记录数为 {len(rows)}"
            else:
                close = pd.to_numeric(rows.iloc[0].get("close"), errors="coerce")
                if pd.isna(close) or not math.isfinite(float(close)) or float(close) <= 0:
                    status, reason = "INVALID_SIGNAL_CLOSE", "信号日收盘价缺失、非有限或非正数"
        checks.append({"request_id": request_id, "item": label, "status": status, "reason": reason})
        if status != "SUCCESS":
            reasons.append(f"首轮数据探测缺少或无法确认{label}：{reason}")

    manifest["readiness_probe"] = {
        "status": "READY" if not reasons else "NEEDS_DATA",
        "probe_symbol": probe_symbol,
        "request_count": len(checks),
        "checks": checks,
        "responses_reused_for_full_capture": [] if reasons else [item["request_id"] for item in checks],
        "policy": "先检查当日固定池成员表及固定池首只证券的 21 开市日未复权/后复权行情；三项全部通过后才开始完整采集。",
    }
    _write_json(manifest, raw_dir.parent.parent / "daily-run-manifest.json")
    return reasons

def request_capture_data(
    session: Any, manifest: dict[str, Any], raw_dir: Path,
    raw_frames: dict[str, pd.DataFrame], request_id: str,
    call: Callable[[], pd.DataFrame], symbols: tuple[str, ...],
    clock_fn: Callable[[], datetime],
) -> pd.DataFrame | None:
    """执行并记录单次数据请求及响应校验。参数：session/manifest/raw_dir/raw_frames 为采集状态，request_id 标识任务，call 为供应商调用，symbols 为固定证券集合，clock_fn 记录本机时点。返回：响应 DataFrame 或 None。副作用：保存原始响应文件、行数/字段、哈希和脱敏请求日志；适配器最多重试一次传输或会话过期错误，响应校验失败仍保留为失败。"""
    started = clock_now_utc(clock_fn, None)
    log_start = len(getattr(session, "request_log", []))
    frame: pd.DataFrame | None = None
    error_type: str | None = None
    try:
        frame = call()
        if not isinstance(frame, pd.DataFrame):
            raise TypeError("BaoStock response is not a DataFrame")
        relative = Path("raw") / "requests" / f"{_safe_name(request_id)}.csv"
        path = raw_dir / relative.name
        if path.exists():
            raise FileExistsError(f"拒绝覆盖原始响应：{path.name}")
        frame.to_csv(path, index=False, lineterminator="\n")
        raw_hash = sha256_path(path)
        raw_frames[request_id] = frame.copy()
        validation = _request_validation(request_id, frame, symbols)
        status = "SUCCESS" if validation is None else "FAILED_VALIDATION"
        error_type = validation
    except Exception as exc:
        status = "FAILED_REQUEST"
        error_type = type(exc).__name__
        raw_hash = None
        relative = None
    completed = clock_now_utc(clock_fn, started)
    request_log = sanitize_request_log(getattr(session, "request_log", [])[log_start:])
    query_attempts = sum(
        item.get("endpoint") not in {"login", "logout"} for item in request_log
    )
    requests = manifest.setdefault("requests", {})
    requests[request_id] = {
        "status": status,
        "attempt_count": max(1, query_attempts),
        "started_at_utc": format_utc_timestamp(started),
        "completed_at_utc": format_utc_timestamp(completed),
        "response_rows": int(len(frame)) if frame is not None else None,
        "response_fields": list(frame.columns) if frame is not None else None,
        "raw_response_path": str(relative) if relative else None,
        "raw_response_sha256": raw_hash,
        "error_category": error_type,
        "request_log": request_log,
    }
    manifest.setdefault("raw_responses", [])
    if relative:
        manifest["raw_responses"].append({
            "request_id": request_id,
            "path": str(relative),
            "sha256": raw_hash,
            "rows": int(len(frame)),
            "fields": list(frame.columns),
        })
    _write_json(manifest, raw_dir.parent.parent / "daily-run-manifest.json")
    return frame

def build_daily_frames(
    *, symbols: tuple[str, ...], sessions: list[str], raw_frames: dict[str, pd.DataFrame],
    manifest: dict[str, Any], raw_dir: Path,
) -> tuple[pd.DataFrame | None, pd.DataFrame | None, list[str]]:
    """把已校验原始响应组装为行情、逐日成员状态及阻断原因。参数：symbols/sessions 为冻结范围，raw_frames/manifest 保存请求结果，raw_dir 提供原件位置。返回：状态表、规范行情（缺失时为 None）和原因列表。限制：窗口必须是完整 21 开市日；成员缺失或来源状态冲突保持未知并阻断。"""
    reasons: list[str] = []
    if len(sessions) != 21:
        return None, None, ["21 个开市日窗口不可用"]
    basics: dict[str, pd.Series] = {}
    for symbol in symbols:
        frame = raw_frames.get(f"basic:{symbol}")
        if frame is not None and manifest["requests"].get(f"basic:{symbol}", {}).get("status") == "SUCCESS" and len(frame) == 1:
            basics[symbol] = frame.iloc[0]
        else:
            reasons.append(f"{symbol}: 上市日期/type 基础资料缺失或未验证")

    memberships: dict[str, dict[str, Any]] = {}
    for day in sessions:
        frame = raw_frames.get(f"membership:{day}")
        req = manifest["requests"].get(f"membership:{day}", {})
        if frame is None or req.get("status") != "SUCCESS":
            reasons.append(f"{day}: 固定池成员清单未完整验证；缺席代码状态保持 UNKNOWN")
            continue
        code_map = {canonical_daily_capture_symbol(row["code"]): row for _, row in frame.iterrows()}
        memberships[day] = code_map

    bars: list[pd.DataFrame] = []
    universe_rows: list[dict[str, Any]] = []
    for symbol in symbols:
        raw = raw_frames.get(f"bars_raw:{symbol}")
        adjusted = raw_frames.get(f"bars_adjusted:{symbol}")
        raw_request = manifest["requests"].get(f"bars_raw:{symbol}", {})
        adjusted_request = manifest["requests"].get(f"bars_adjusted:{symbol}", {})
        basic = basics.get(symbol)
        normalized: pd.DataFrame | None = None
        if raw is None or adjusted is None or raw_request.get("status") != "SUCCESS" or adjusted_request.get("status") != "SUCCESS" or basic is None:
            reasons.append(f"{symbol}: 原始/后复权 21 日行情或证券基础资料缺失")
        else:
            raw_dates = pd.to_datetime(raw["date"], errors="coerce").dt.strftime("%Y-%m-%d")
            adjusted_dates = pd.to_datetime(adjusted["date"], errors="coerce").dt.strftime("%Y-%m-%d")
            expected_dates = set(sessions)
            if set(raw_dates) != expected_dates or set(adjusted_dates) != expected_dates or set(raw_dates) != set(adjusted_dates):
                reasons.append(f"{symbol}: 原始/后复权价格窗口与 21 个开市日不完全一致")
            else:
                retrieved = max(raw_request["completed_at_utc"], adjusted_request["completed_at_utc"])
                try:
                    normalized, skipped = normalize_baostock_history(raw, adjusted, basic, retrieved)
                    normalized = normalized.loc[normalized["trade_date"].astype(str).isin(expected_dates)].copy()
                    numeric = normalized[["open", "high", "low", "close", "adjusted_close"]].apply(pd.to_numeric, errors="coerce")
                    invalid = numeric.isna().any(axis=1) | ~numeric.map(
                        lambda value: math.isfinite(float(value)) and float(value) > 0 if pd.notna(value) else False,
                    ).all(axis=1)
                    invalid |= numeric["low"].gt(numeric[["open", "close"]].min(axis=1))
                    invalid |= numeric["high"].lt(numeric[["open", "close"]].max(axis=1))
                    if skipped or invalid.any() or len(normalized) != 21:
                        reasons.append(f"{symbol}: 无效价格/过滤行或规范行情不足 21 行")
                except Exception as exc:
                    reasons.append(f"{symbol}: BaoStock 行情规范化失败：{type(exc).__name__}")
                    normalized = None
        if normalized is not None and len(normalized):
            bars.append(normalized)

        for day in sessions:
            membership = memberships.get(day, {}).get(symbol)
            pool_status = "STOCK_MEMBER" if membership is not None else "UNKNOWN"
            basic = basics.get(symbol)
            is_listed = _listed(basic, day)
            raw_row = _row_for_day(raw, day)
            adjusted_row = _row_for_day(adjusted, day)
            member_trade = membership.get("tradeStatus") if membership is not None else None
            raw_trade = raw_row.get("tradestatus") if raw_row is not None else None
            adjusted_trade = adjusted_row.get("tradestatus") if adjusted_row is not None else None
            is_suspended = _suspension(member_trade, raw_trade, adjusted_trade)
            is_st = _st(raw_row, adjusted_row)
            missing_status = [
                field for field, value in (
                    ("membership", pool_status), ("is_listed", is_listed),
                    ("is_suspended", is_suspended), ("is_st", is_st),
                ) if pd.isna(value) or value == "UNKNOWN"
            ]
            if pool_status != "STOCK_MEMBER":
                reasons.append(f"{day} {symbol}: 点时成员状态 UNKNOWN")
            if pd.isna(is_listed) or not bool(is_listed):
                reasons.append(f"{day} {symbol}: 上市状态未知或与固定股票池不一致")
            if pd.isna(is_suspended):
                reasons.append(f"{day} {symbol}: 停牌状态 UNKNOWN/来源冲突")
            if pd.isna(is_st):
                reasons.append(f"{day} {symbol}: ST 状态 UNKNOWN/来源冲突")
            if missing_status:
                status = "UNKNOWN"
            else:
                status = "VERIFIED"
            universe_rows.append({
                "trade_date": day,
                "symbol": symbol,
                "pool_status": pool_status,
                "is_listed": is_listed,
                "is_suspended": is_suspended,
                "is_st": is_st,
                "daily_trade_status": str(member_trade) if member_trade is not None else "UNKNOWN",
                "status_source": "BaoStock.query_all_stock+query_stock_basic+query_history_k_data_plus",
                "membership_request_id": f"membership:{day}",
                "membership_received_at_utc": manifest["requests"].get(f"membership:{day}", {}).get("completed_at_utc"),
                "listing_request_id": f"basic:{symbol}",
                "listing_received_at_utc": manifest["requests"].get(f"basic:{symbol}", {}).get("completed_at_utc"),
                "raw_bar_request_id": f"bars_raw:{symbol}",
                "raw_bar_received_at_utc": manifest["requests"].get(f"bars_raw:{symbol}", {}).get("completed_at_utc"),
                "adjusted_bar_request_id": f"bars_adjusted:{symbol}",
                "adjusted_bar_received_at_utc": manifest["requests"].get(f"bars_adjusted:{symbol}", {}).get("completed_at_utc"),
                "status_validation": status,
                "status_evidence": json.dumps({
                    "member_trade_status": str(member_trade) if member_trade is not None else None,
                    "raw_trade_status": str(raw_trade) if raw_trade is not None else None,
                    "adjusted_trade_status": str(adjusted_trade) if adjusted_trade is not None else None,
                    "missing_status_fields": missing_status,
                }, ensure_ascii=False, sort_keys=True),
            })

    universe = pd.DataFrame(universe_rows)
    if bars:
        bar_frame = normalize_bar_frame(pd.concat(bars, ignore_index=True))
    else:
        # 无任何证券通过行情窗口校验时保留“无行情”状态；不能用空表补字段伪造可排名输入。
        bar_frame = pd.DataFrame()
        reasons.append("未形成任何有效规范行情；所有证券行情缺失或未通过窗口校验")
    return universe, bar_frame, sorted(set(reasons))

def build_signal_status(
    *, universe: pd.DataFrame, symbols: tuple[str, ...], signal_day: str,
    manifest: dict[str, Any],
) -> pd.DataFrame:
    """将规范状态表投影成简报验证器需要的信号日逐证券字段。参数：universe 为逐日状态，symbols 为固定池，signal_day 为目标日期，manifest 保存统计。返回：每只证券的交易状态和 ST 状态；记录不唯一时明确标 UNKNOWN。"""
    rows = universe.loc[
        universe["trade_date"].astype(str).eq(signal_day)
        & universe["symbol"].astype(str).isin(symbols)
    ]
    records: list[dict[str, str]] = []
    for symbol in symbols:
        match = rows.loc[rows["symbol"].astype(str).eq(symbol)]
        if len(match) != 1:
            records.append({"trade_date": signal_day, "symbol": symbol, "tradestatus": "UNKNOWN", "isST": "UNKNOWN"})
            continue
        row = match.iloc[0]
        status = str(row.get("daily_trade_status", "UNKNOWN"))
        st_value = row.get("is_st", pd.NA)
        st = "UNKNOWN" if pd.isna(st_value) else ("1" if bool(st_value) else "0")
        records.append({"trade_date": signal_day, "symbol": symbol, "tradestatus": status, "isST": st})
    result = pd.DataFrame(records, columns=["trade_date", "symbol", "tradestatus", "isST"])
    manifest["signal_status_row_count"] = len(result)
    return result

def signal_status_requests(
    symbols: tuple[str, ...], signal_day: str, manifest: dict[str, Any],
    status_frame: pd.DataFrame,
) -> list[dict[str, Any]]:
    """把信号日状态值与实际来源请求和本机请求时间关联。参数：symbols/signal_day 定义范围，manifest 保存请求证据，status_frame 为状态投影。返回：逐证券来源、请求起止时间和状态记录；不声称这些时间是供应商发布时间。"""
    requests = manifest.get("requests", {})
    membership = requests.get(f"membership:{signal_day}", {})
    records = []
    for symbol in symbols:
        status_rows = status_frame.loc[
            status_frame.get("symbol", pd.Series(dtype=str)).astype(str).eq(symbol)
            & status_frame.get("trade_date", pd.Series(dtype=str)).astype(str).eq(signal_day)
        ] if not status_frame.empty else pd.DataFrame()
        source_requests = [
            membership,
            requests.get(f"bars_raw:{symbol}", {}),
            requests.get(f"bars_adjusted:{symbol}", {}),
        ]
        starts = [item.get("started_at_utc") for item in source_requests if item.get("started_at_utc")]
        finishes = [item.get("completed_at_utc") for item in source_requests if item.get("completed_at_utc")]
        records.append({
            "trade_date": signal_day,
            "symbol": symbol,
            "tradestatus": str(status_rows.iloc[0]["tradestatus"]) if len(status_rows) == 1 else "UNKNOWN",
            "isST": str(status_rows.iloc[0]["isST"]) if len(status_rows) == 1 else "UNKNOWN",
            "source": "BaoStock.query_all_stock+query_history_k_data_plus",
            "requested_at_utc": min(starts) if starts else None,
            "received_at_utc": max(finishes) if finishes else None,
        })
    return records

def adjusted_price_requests(
    symbols: tuple[str, ...], manifest: dict[str, Any],
) -> list[dict[str, Any]]:
    """生成后复权价格请求的来源索引。参数：symbols 为固定池，manifest 含请求及原始响应记录。返回：逐证券复权方式、接口、文件路径和本机请求时间；没有成功封存原件的项不输出。"""
    requests = manifest.get("requests", {})
    response_by_id = {
        item.get("request_id"): item
        for item in manifest.get("raw_responses", [])
        if isinstance(item, dict)
    }
    result = []
    for symbol in symbols:
        request_id = f"bars_adjusted:{symbol}"
        request = requests.get(request_id, {})
        response = response_by_id.get(request_id, {})
        if not response.get("path"):
            continue
        result.append({
            "symbol": symbol,
            "source": "BaoStock.query_history_k_data_plus",
            "adjust": "hfq",
            "adjustflag": "1",
            "file": response["path"],
            "requested_at_utc": request.get("started_at_utc"),
            "received_at_utc": request.get("completed_at_utc"),
        })
    return result

def seal_capture(
    *, run_dir: Path, manifest: dict[str, Any], blockers: list[str],
    bars_path: Path | None, calendar_path: Path | None, universe_path: Path | None,
    status_path: Path | None,
    pool_file: Path, config_file: Path, identity_file: Path, raw_dir: Path,
    completed_at: datetime,
) -> None:
    """复核采集期间输入未变并封存原始/规范产物哈希。参数：run_dir/manifest 为本次运行状态，blockers 为阻断列表，各输出路径为规范文件，pool/config/identity 为冻结输入，raw_dir 为原始响应目录，completed_at 为封存时点。返回：None。副作用：更新 manifest 和 seal 文件。异常条件以 NEEDS_DATA 阻断；供应商发布时间仍标未验证。"""
    current_sources = {
        "pool": sha256_path(pool_file), "config": sha256_path(config_file), "identity_events": sha256_path(identity_file),
    }
    if current_sources != manifest.get("source_input_sha256_at_start"):
        blockers.append("采集期间固定池、配置或身份事件输入发生变化")
    files = {
        name: path for name, path in (
            ("bars", bars_path), ("calendar", calendar_path), ("universe", universe_path),
            ("vendor_status", status_path),
        ) if path is not None and path.is_file()
    }
    raw_hashes = {}
    for item in manifest.get("raw_responses", []):
        candidate = run_dir / item["path"]
        if not candidate.is_file() or sha256_path(candidate) != item["sha256"]:
            blockers.append(f"原始响应缺失或哈希错误：{item['path']}")
        else:
            raw_hashes[item["path"]] = item["sha256"]
    for request_id, info in manifest.get("requests", {}).items():
        if info.get("status") != "SUCCESS":
            blockers.append(f"{request_id}: {info.get('error_category') or info.get('status')}")
    manifest["finished_at_utc"] = format_utc_timestamp(completed_at)
    manifest["finished_at_asia_shanghai"] = completed_at.astimezone(SHANGHAI).isoformat(timespec="seconds")
    manifest["file_sha256"] = {name: sha256_path(path) for name, path in files.items()}
    manifest["raw_response_sha256"] = raw_hashes
    manifest["source_input_sha256"] = {
        "pool": sha256_path(pool_file), "config": sha256_path(config_file), "identity_events": sha256_path(identity_file),
    }
    if "calendar" in files:
        manifest["normalized_sha256"] = sha256_path(files["calendar"])
        manifest["calendar_source"] = "BaoStock.query_trade_dates"
    manifest["data_file_sha256"] = manifest["file_sha256"].get("bars")
    manifest["status_file_sha256"] = manifest["file_sha256"].get("vendor_status")
    manifest["price_files_sha256"] = {
        item["path"]: item["sha256"] for item in manifest.get("raw_responses", [])
        if item["request_id"].startswith("bars_adjusted:")
    }
    manifest["source_id"] = "BaoStock"
    manifest["capture_started_at_utc"] = manifest["started_at_utc"]
    manifest["capture_finished_at_utc"] = manifest["finished_at_utc"]
    manifest["captured_at_utc"] = manifest["finished_at_utc"]
    manifest["capture_finished_at_asia_shanghai"] = manifest["finished_at_asia_shanghai"]
    manifest["signal_day_capture_interval"] = "SAME_DAY_AFTER_18_30_REQUIRED"
    manifest["provider_published_at_utc"] = None
    manifest["provider_publication_evidence"] = "UNVERIFIED"
    manifest["trusted_external_timestamp"] = "UNVERIFIED"
    manifest["state_window_row_count"] = 0
    if universe_path is not None and universe_path.is_file():
        try:
            manifest["state_window_row_count"] = int(len(pd.read_csv(universe_path, usecols=["trade_date", "symbol"])))
        except (OSError, ValueError, pd.errors.ParserError):
            blockers.append("逐日状态窗口文件无法复核")
    manifest["status"] = "CAPTURED_INPUTS_READY" if not blockers else "NEEDS_DATA"
    manifest["capture_manifest_status"] = manifest["status"]
    manifest["blocking_reasons"] = sorted(set(blockers))
    manifest["rankings_generated"] = False
    manifest["returns_computed"] = False
    manifest["orders_generated"] = False
    manifest["broker_connected"] = False
    manifest["formal_baseline"] = "NOT_READY"
    manifest_path = run_dir / "capture-manifest.json"
    _write_json(manifest, manifest_path)
    seal_path = run_dir / "capture-manifest.seal.json"
    _write_json({"capture_manifest_sha256": sha256_path(manifest_path), "sealed_at_utc": format_utc_timestamp(completed_at)}, seal_path)


def sanitize_request_log(items: Any) -> list[dict[str, Any]]:
    """从供应商请求日志中剔除凭据类字段。参数：items 为原始日志列表。返回：保留非密钥字段的字典列表；不写入环境变量或 API Key。"""
    result = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        result.append({key: value for key, value in item.items() if key.lower() not in {"api_key", "authorization", "token"}})
    return result

def _safe_name(value: str) -> str:
    """把请求标识转换为适合文件名的字符集。参数：value 为逻辑请求名。返回：仅由安全文件名字符构成的字符串。"""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)

def clock_now_utc(clock_fn: Callable[[], datetime], fallback: datetime | None) -> datetime:
    """通过注入时钟取得 UTC 时间并校验时区。参数：clock_fn 为时钟函数，fallback 为兼容参数。返回：UTC datetime。异常：时钟返回无时区值时抛出 ValueError。当前实现两条分支都调用 clock_fn，fallback 不提供备用时间，语义待核实。"""
    value = clock_fn() if fallback is None else clock_fn()
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("clock_fn 必须返回带时区的时间")
    return value.astimezone(timezone.utc)
