"""每日小范围纸面采集与简报流程。模块按固定研究池串行抓取日历、成员、基础资料、原始/后复权行情及状态，先封存输入再调用现有排名和简报入口；门控失败时记录 NEEDS_DATA，不回填、不生成委托。"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
import uuid
from typing import Any, Callable

import pandas as pd

from cehuan.config import load_config
from cehuan.data.baostock_adapter import BaoStockSession, normalize_baostock_calendar
from cehuan.data.canonical import canonical_symbol, write_bars
from cehuan.data.security_identity import normalize_security_identity_events
from cehuan.research.daily_paper_capture import (
    SHANGHAI,
    DailyCaptureBlocked,
    adjusted_price_requests,
    clock_now_utc,
    build_daily_frames,
    build_signal_status,
    collect_daily_inputs,
    format_utc_timestamp,
    probe_daily_readiness,
    request_capture_data,
    seal_capture,
    sha256_path,
    sanitize_request_log,
    signal_status_requests,
)
from cehuan.research.daily_research_brief import run_daily_research_brief
from cehuan.research.forward_ranking import create_paper_ranking_artifact
from cehuan.research.lookback_pair import FIXED_SYMBOLS

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_POOL = REPO_ROOT / "data/private/experiments/forward-small-20261106-akshare-v1/selected_pool.csv"

def run_daily_paper_workflow(
    *,
    output_root: str | Path = "data/private/experiments/daily-paper-runs",
    pool_path: str | Path = DEFAULT_POOL,
    config_path: str | Path = "configs/default.toml",
    identity_events_path: str | Path | None = None,
    brief_output_root: str | Path = "outputs/daily-research-briefs",
    agent_config_path: str | Path | None = None,
    model_mode: str,
    now: datetime | None = None,
    clock_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    session_factory: Callable[..., Any] = BaoStockSession,
) -> Path:
    """执行一次固定池每日纸面流程：北京时间 18:30 后先探测当日成员表及一只证券的原始/后复权行情，探测通过后复用响应并采集完整 21 开市日输入，再封存、排名和生成简报。参数：output_root/pool/config/identity 指定输入与私有运行根目录，brief/agent 配置简报输出与模型配置，model_mode 必须显式选择；now/clock_fn 可注入时钟，session_factory 提供数据会话。返回：唯一运行目录。副作用：发起 BaoStock 请求并保存原始及规范输入；只有排名有效后模型选项才可能运行。异常/阻断：18:30 前、预探测缺项、完整数据缺口或哈希变化都会留存 NEEDS_DATA；不连券商。"""
    if model_mode not in {"stub", "llm"}:
        raise ValueError("model_mode 必须显式为 stub 或 llm")
    local_value = now or clock_fn()
    if local_value.tzinfo is None or local_value.utcoffset() is None:
        raise ValueError("now 必须带时区")
    local_now = local_value.astimezone(SHANGHAI)
    signal_day = local_now.date()
    root = Path(output_root).expanduser()
    if not root.is_absolute():
        root = REPO_ROOT / root
    root = root.resolve()
    private_root = (REPO_ROOT / "data/private").resolve()
    if private_root not in root.parents:
        raise ValueError("每日纸面采集产物必须位于 Git 忽略的 data/private/ 下")
    run_id = f"daily-paper-{signal_day:%Y%m%d}-{uuid.uuid4().hex[:8]}"
    run_dir = root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    raw_dir = run_dir / "raw" / "requests"
    raw_dir.mkdir(parents=True)
    started = local_now
    config_file = Path(config_path).expanduser()
    if not config_file.is_absolute():
        config_file = REPO_ROOT / config_file
    config_file = config_file.resolve()
    pool_file = Path(pool_path).expanduser()
    if not pool_file.is_absolute():
        pool_file = REPO_ROOT / pool_file
    pool_file = pool_file.resolve()
    blockers: list[str] = []
    config: dict[str, Any] = {}
    if not config_file.is_file():
        blockers.append(f"策略配置不存在：{config_file}")
    else:
        try:
            config = load_config(config_file)
        except Exception as exc:
            blockers.append(f"策略配置无法读取：{type(exc).__name__}")
    identity_file = Path(identity_events_path).expanduser() if identity_events_path else Path(
        config["data"].get("security_identity_events_file", "configs/security_identity_events.csv")
    )
    if not identity_file.is_absolute():
        identity_file = REPO_ROOT / identity_file
    identity_file = identity_file.resolve()
    pool_symbols: tuple[str, ...] = ()
    if not pool_file.is_file():
        blockers.append(f"固定研究池文件不存在：{pool_file}")
    else:
        try:
            pool_frame = pd.read_csv(pool_file, dtype=str, keep_default_na=False)
            if "symbol" not in pool_frame:
                blockers.append("固定研究池缺少 symbol 字段")
            else:
                pool_symbols = tuple(pool_frame["symbol"].map(canonical_symbol).astype(str))
                if pool_symbols != FIXED_SYMBOLS:
                    blockers.append("固定研究池证券或顺序不等于登记的 10 只流程试运行池")
        except (OSError, ValueError, pd.errors.ParserError):
            blockers.append("固定研究池文件无法解析")
    if not identity_file.is_file():
        blockers.append(f"证券身份事件文件不存在：{identity_file}")

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "classification": "DAILY_FIXED_POOL_PAPER_ONLY",
        "signal_date": signal_day.isoformat(),
        "started_at_asia_shanghai": started.isoformat(timespec="seconds"),
        "started_at_utc": format_utc_timestamp(started),
        "provider": "BaoStock",
        "provider_publication_evidence": "UNVERIFIED",
        "provider_published_at_utc": None,
        "capture_layer": "BaoStock SDK response DataFrames serialized to CSV; not wire bytes",
        "research_pool": {
            "path": str(pool_file),
            "sha256": sha256_path(pool_file) if pool_file.is_file() else None,
            "symbols": list(pool_symbols),
            "scope": "fixed 10-security process pilot only; not full-market selection",
        },
        "strategy_config": {
            "path": str(config_file),
            "sha256": sha256_path(config_file) if config_file.is_file() else None,
            "lookback_sessions": int(config.get("strategy", {}).get("lookback_sessions", 20)),
            "max_positions": int(config.get("strategy", {}).get("max_positions", 5)),
        },
        "identity_events": {
            "path": str(identity_file),
            "sha256": sha256_path(identity_file) if identity_file.is_file() else None,
            "coverage": "UNVERIFIED; an empty event file is not evidence that no event occurred",
        },
        "source_input_sha256_at_start": {
            "pool": sha256_path(pool_file) if pool_file.is_file() else None,
            "config": sha256_path(config_file) if config_file.is_file() else None,
            "identity_events": sha256_path(identity_file) if identity_file.is_file() else None,
        },
        "request_attempt_policy": "one initial attempt and at most one adapter retry for transport or expired sessions; successful responses are reused",
        "requests": {},
        "raw_responses": [],
        "required_sessions": [],
        "blocking_reasons": blockers.copy(),
        "status": "CAPTURE_IN_PROGRESS",
        "rankings_generated": False,
        "model_calls": 0,
        "returns_computed": False,
        "orders_generated": False,
        "broker_connected": False,
        "formal_baseline": "NOT_READY",
    }
    _write_json(manifest, run_dir / "daily-run-manifest.json")

    if local_now.time().replace(tzinfo=None) < time(18, 30):
        blockers.append("建议首跑时点为当日 18:30 Asia/Shanghai；等待时点尚未到，不抓取或回填上一交易日")
        manifest["capture_gate"] = "BLOCKED_BEFORE_18_30"
        return _finish_blocked(run_dir, manifest, blockers, "NEEDS_DATA")
    if blockers:
        return _finish_blocked(run_dir, manifest, blockers, "NEEDS_DATA_INVALID_FIXED_INPUT")

    bars_path = run_dir / "bars.csv"
    calendar_path = run_dir / "trading-calendar.csv"
    universe_path = run_dir / "point-in-time-universe.csv"
    status_path = run_dir / "vendor-status.csv"
    raw_frames: dict[str, pd.DataFrame] = {}
    request_reasons: list[str] = []
    full_capture_started = False
    session: Any | None = None
    try:
        session = session_factory(
            socket_timeout_seconds=20.0,
            minimum_interval_seconds=1.0,
            max_retries=1,
            retry_base_seconds=2.0,
        )
        with session:
            manifest["provider_package_version"] = getattr(session, "package_version", None)
            start_date = (signal_day - timedelta(days=120)).isoformat()
            calendar_raw = request_capture_data(
                session, manifest, raw_dir, raw_frames, "calendar",
                lambda: session.trade_calendar(start_date, signal_day.isoformat()), pool_symbols, clock_fn,
            )
            if calendar_raw is None or manifest["requests"]["calendar"]["status"] != "SUCCESS":
                request_reasons.append("当日日历请求失败或字段/日期校验不通过")
            else:
                retrieved = manifest["requests"]["calendar"]["completed_at_utc"]
                calendar = normalize_baostock_calendar(calendar_raw, retrieved)
                calendar.to_csv(calendar_path, index=False, lineterminator="\n")
                open_days = calendar["is_open"].fillna(False)
                opens = calendar.loc[open_days, "trade_date"].astype(str).tolist()
                manifest["calendar_range"] = {"start": start_date, "end": signal_day.isoformat()}
                if not opens or opens[-1] != signal_day.isoformat():
                    today = calendar["trade_date"].astype(str).eq(signal_day.isoformat())
                    closed_today = today & calendar["is_open"].eq(False).fillna(False)
                    if closed_today.any():
                        manifest["capture_gate"] = "BLOCKED_NON_TRADING_DAY"
                        request_reasons.append("BaoStock 日历确认当日休市；跳过成员与行情采集")
                    else:
                        request_reasons.append("BaoStock 日历未确认本机日期为当日开市日；禁止回退至上一日采集")
                else:
                    sessions = opens[-21:]
                    manifest["required_sessions"] = sessions
                    if len(sessions) != 21:
                        request_reasons.append(f"当日及此前 20 个开市日窗口不完整：取得 {len(sessions)} 个开市日")
                if not request_reasons:
                    preflight_reasons = probe_daily_readiness(
                        session=session,
                        manifest=manifest,
                        raw_dir=raw_dir,
                        raw_frames=raw_frames,
                        symbols=pool_symbols,
                        sessions=sessions,
                        signal_day=signal_day.isoformat(),
                        clock_fn=clock_fn,
                    )
                    if preflight_reasons:
                        request_reasons.extend(preflight_reasons)
                    else:
                        full_capture_started = True
                        collect_daily_inputs(
                            session=session,
                            manifest=manifest,
                            raw_dir=raw_dir,
                            raw_frames=raw_frames,
                            symbols=pool_symbols,
                            sessions=sessions,
                            signal_day=signal_day.isoformat(),
                            clock_fn=clock_fn,
                        )
    except Exception as exc:
        request_reasons.append(f"BaoStock 会话或采集流程失败：{type(exc).__name__}")
        manifest["session_failure_type"] = type(exc).__name__
        request_log = getattr(session, "request_log", []) if session is not None else []
        manifest["session_request_log"] = sanitize_request_log(request_log)

    blockers.extend(request_reasons)
    if full_capture_started:
        universe, bars, data_reasons = build_daily_frames(
            symbols=pool_symbols,
            sessions=manifest["required_sessions"],
            raw_frames=raw_frames,
            manifest=manifest,
            raw_dir=raw_dir,
        )
        blockers.extend(data_reasons)
        if universe is not None:
            universe.to_csv(universe_path, index=False, lineterminator="\n")
            signal_status = build_signal_status(
                universe=universe,
                symbols=pool_symbols,
                signal_day=signal_day.isoformat(),
                manifest=manifest,
            )
            signal_status.to_csv(status_path, index=False, lineterminator="\n")
        if bars is not None and not bars.empty:
            write_bars(bars, bars_path)
        status_frame = pd.read_csv(status_path, dtype=str, keep_default_na=False) if status_path.is_file() else pd.DataFrame()
        manifest["status_requests"] = signal_status_requests(
            pool_symbols, signal_day.isoformat(), manifest, status_frame,
        )
        manifest["price_requests"] = adjusted_price_requests(pool_symbols, manifest)
    seal_capture(
        run_dir=run_dir,
        manifest=manifest,
        blockers=blockers,
        bars_path=bars_path if bars_path.is_file() else None,
        calendar_path=calendar_path if calendar_path.is_file() else None,
        universe_path=universe_path if universe_path.is_file() else None,
        status_path=status_path if status_path.is_file() else None,
        pool_file=pool_file,
        config_file=config_file,
        identity_file=identity_file,
        raw_dir=raw_dir,
        completed_at=clock_now_utc(clock_fn, started),
    )
    if manifest["status"] != "CAPTURED_INPUTS_READY":
        return _write_needs_data_report(run_dir, manifest)

    try:
        identity_frame = pd.read_csv(identity_file, dtype=str, keep_default_na=False)
        identity_events = normalize_security_identity_events(identity_frame)
        window_dates = set(manifest.get("required_sessions", []))
        relevant = identity_events.loc[
            identity_events["effective_date"].astype(str).isin(window_dates)
            & (
                identity_events["old_symbol"].astype(str).isin(pool_symbols)
                | identity_events["new_symbol"].astype(str).isin(pool_symbols)
            )
        ]
        if not relevant.empty:
            return _write_needs_data_report(
                run_dir,
                _block_manifest(
                    manifest,
                    "21 日窗口存在证券身份变更；当前日常排名流程不自动拼接代码："
                    + ",".join(relevant["event_id"].astype(str)),
                ),
            )
        manifest["identity_event_window_check"] = "NO_REGISTERED_EVENT_IN_WINDOW; COVERAGE_UNVERIFIED"
    except Exception as exc:
        return _write_needs_data_report(
            run_dir,
            _block_manifest(manifest, f"证券身份事件输入无法规范化：{type(exc).__name__}"),
        )

    capture_manifest_path = run_dir / "capture-manifest.json"
    seal_path = run_dir / "capture-manifest.seal.json"
    if sha256_path(capture_manifest_path) != json.loads(seal_path.read_text(encoding="utf-8"))["capture_manifest_sha256"]:
        return _write_needs_data_report(run_dir, _block_manifest(manifest, "采集清单封存哈希不匹配"))
    rank_dir = run_dir / "ranking"
    try:
        ranking = create_paper_ranking_artifact(
            bars_path=bars_path,
            config_path=config_file,
            signal_date=signal_day.isoformat(),
            output_dir=rank_dir,
            classification="FORWARD_PAPER",
            source_capture_manifest_path=capture_manifest_path,
            trading_calendar_path=calendar_path,
            universe_path=universe_path,
            now_utc=clock_now_utc(clock_fn, started).astimezone(timezone.utc),
        )
        manifest["ranking_status"] = ranking["manifest"].get("status")
        manifest["ranking_manifest_path"] = str(rank_dir / "paper-ranking-manifest.json")
        manifest["ranking_manifest_sha256"] = sha256_path(rank_dir / "paper-ranking-manifest.json")
        if ranking["manifest"].get("status") not in {"CAPTURED", "CAPTURED_WITH_EXCLUSIONS"}:
            manifest["status"] = "NEEDS_DATA"
            manifest["blocking_reasons"].extend(ranking["manifest"].get("blocking_reasons", []))
            manifest["rankings_generated"] = False
            return _write_needs_data_report(run_dir, manifest)
        manifest["rankings_generated"] = True
        _write_post_rank_program_report(rank_dir)
        brief_dir = run_daily_research_brief(
            calendar_path=calendar_path,
            ranking_root=run_dir,
            output_root=brief_output_root,
            model_mode=model_mode,
            agent_config_path=agent_config_path,
            config_path=config_file,
            now=clock_now_utc(clock_fn, started).astimezone(SHANGHAI),
        )
        brief_manifest = json.loads((brief_dir / "brief-manifest.json").read_text(encoding="utf-8"))
        manifest["brief_path"] = str(brief_dir / "daily-brief.md")
        manifest["brief_status"] = brief_manifest.get("status")
        manifest["model_mode"] = model_mode
        manifest["model_calls"] = brief_manifest.get("model", {}).get("call_count", 0)
        manifest["llm_request_count"] = (
            brief_manifest.get("model", {}).get("call_count", 0) if model_mode == "llm" else 0
        )
        manifest["model_usage"] = brief_manifest.get("model", {}).get("usage")
        manifest["status"] = "COMPLETED_DAILY_PAPER_BRIEF" if brief_manifest.get("status", "").startswith("COMPLETED") else brief_manifest.get("status", "BRIEF_FAILED")
        manifest["output_sha256"] = {
            name: sha256_path(run_dir / name)
            for name in ("bars.csv", "trading-calendar.csv", "point-in-time-universe.csv", "vendor-status.csv", "capture-manifest.json", "capture-manifest.seal.json")
            if (run_dir / name).is_file()
        }
        manifest["ranking_output_sha256"] = {
            name: sha256_path(rank_dir / name)
            for name in (
                "ranking.csv", "h1-ranking.csv", "ranking-difference.csv",
                "window-audit.csv", "paper-ranking-manifest.json", "research-report.md",
            )
            if (rank_dir / name).is_file()
        }
        manifest["brief_manifest_sha256"] = sha256_path(brief_dir / "brief-manifest.json")
        _write_json(manifest, run_dir / "daily-run-manifest.json")
        _write_daily_run_report(run_dir, manifest)
        manifest["output_sha256"]["daily-run-report.md"] = sha256_path(run_dir / "daily-run-report.md")
        _write_json(manifest, run_dir / "daily-run-manifest.json")
        _write_manifest_seal(run_dir)
        return run_dir
    except Exception as exc:
        manifest["status"] = "DAILY_RANK_OR_BRIEF_FAILED"
        manifest["blocking_reasons"].append(f"排名或简报流程异常：{type(exc).__name__}")
        return _write_needs_data_report(run_dir, manifest)

def _finish_blocked(run_dir: Path, manifest: dict[str, Any], blockers: list[str], status: str) -> Path:
    """以指定阻断状态完成运行归档。参数：run_dir、manifest、blockers 和 status 描述本次结果。返回：运行目录。副作用：写报告与 manifest seal；不会调用排名或模型。"""
    manifest["status"] = status
    manifest["blocking_reasons"] = sorted(set(blockers))
    manifest["finished_at_utc"] = format_utc_timestamp(datetime.now(timezone.utc))
    manifest["finished_at_asia_shanghai"] = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    manifest["rankings_generated"] = False
    manifest["model_calls"] = 0
    _write_json(manifest, run_dir / "daily-run-manifest.json")
    _write_daily_run_report(run_dir, manifest)
    _write_manifest_seal(run_dir)
    return run_dir

def _write_needs_data_report(run_dir: Path, manifest: dict[str, Any]) -> Path:
    """保存当前 NEEDS_DATA manifest、中文运行报告和封条。参数：run_dir 为唯一运行目录，manifest 为状态事实。返回：运行目录。"""
    _write_json(manifest, run_dir / "daily-run-manifest.json")
    _write_daily_run_report(run_dir, manifest)
    _write_manifest_seal(run_dir)
    return run_dir

def _block_manifest(manifest: dict[str, Any], reason: str) -> dict[str, Any]:
    """将一个阻断原因追加到内存 manifest。参数：manifest 为运行状态，reason 为具体原因。返回：同一 manifest 对象；会将排名和模型调用标记为未发生。"""
    manifest["status"] = "NEEDS_DATA"
    manifest.setdefault("blocking_reasons", []).append(reason)
    manifest["rankings_generated"] = False
    manifest["model_calls"] = 0
    return manifest

def _write_daily_run_report(run_dir: Path, manifest: dict[str, Any]) -> None:
    """根据程序采集状态生成中文简报运行记录。参数：run_dir 为运行目录，manifest 为数据和门控事实。返回：None。副作用：写 Markdown；不从缺失记录推断正常状态。"""
    reasons = manifest.get("blocking_reasons", [])
    lines = [
        "# 每日小范围纸面研究运行记录", "",
        f"- 状态：`{manifest.get('status')}`", f"- 研究/尝试日期：`{manifest.get('signal_date')}`",
        f"- 本机启动时间：`{manifest.get('started_at_asia_shanghai')}`",
        f"- 本机抓取完成时间：`{manifest.get('finished_at_asia_shanghai', 'UNKNOWN')}`",
        f"- 建议首跑时点：北京时间 18:30；首轮数据探测：`{manifest.get('readiness_probe', {}).get('status', 'NOT_RUN')}`",
        f"- 来源：BaoStock；供应商发布时间：`{manifest.get('provider_publication_evidence', 'UNVERIFIED')}`",
        f"- 固定 10 只流程试运行池：`{', '.join(manifest.get('research_pool', {}).get('symbols', []))}`",
        f"- 21 开市日窗口：`{len(manifest.get('required_sessions', []))}` 日",
        f"- 研究排名已生成：`{manifest.get('rankings_generated', False)}`",
        f"- 研究 Agent 调用数（含 Stub）：`{manifest.get('model_calls', 0)}`",
        f"- LLM 请求数：`{manifest.get('llm_request_count', 0)}`",
        "- 收益计算：否；订单/可执行股数：否；券商连接：否；正式基线：`NOT_READY`。", "",
        "## 数据门控与限制", "",
    ]
    lines.extend([f"- {reason}" for reason in reasons] or ["- 必需采集输入完成初步校验。"])
    lines.extend([
        "", "排名只属于固定 10 只证券的研究流程候选，不代表全市场选择或可成交证明；"
        "BaoStock 本机抓取时间不等于供应商发布时间。空身份事件表也不证明不存在公司行动或身份变更。", "",
        "## 产物", "", f"- 运行清单：`{run_dir / 'daily-run-manifest.json'}`",
        f"- 采集清单：`{run_dir / 'capture-manifest.json' if (run_dir / 'capture-manifest.json').is_file() else 'NOT_CREATED'}`",
    ])
    (run_dir / "daily-run-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

def _write_post_rank_program_report(rank_dir: Path) -> None:
    """从已封存排名文件生成程序事实简报。参数：rank_dir 为排名归档目录。返回：None。副作用：写入研究报告；只复述 CSV 和 manifest，不把排名解释为收益或成交。"""
    ranking = pd.read_csv(rank_dir / "ranking.csv", dtype={"symbol": str})
    h1 = pd.read_csv(rank_dir / "h1-ranking.csv", dtype={"symbol": str})
    manifest = json.loads((rank_dir / "paper-ranking-manifest.json").read_text(encoding="utf-8"))
    original_top = ranking.loc[ranking["rank"].astype(int).le(5)]
    h1_unchanged = (
        ranking["symbol"].astype(str).tolist() == h1["symbol"].astype(str).tolist()
        and ranking["rank"].astype(int).tolist() == h1["rank"].astype(int).tolist()
        and ranking["momentum"].astype(float).tolist() == h1["momentum"].astype(float).tolist()
    )
    scope_count = int(manifest.get("window_scope", {}).get("point_in_time_universe_members", 0))
    lines = [
        "# 排名后程序事实记录", "",
        f"- 分类：`{manifest.get('classification')}`；信号日：`{manifest.get('signal_date')}`。",
        "- 以下表格由程序排名文件直接生成；不代表策略收益、成交或可执行交易建议。", "",
        f"- H1 排名与原排名{'一致' if h1_unchanged else '发生变化'}。",
        f"- {scope_count} 只研究证券通过窗口检查；这是研究池窗口核验数，不等同于排名条数。",
        "", "## 排名", "", "| 名次 | 证券 | 动量 |", "|---:|---|---:|",
    ]
    lines.extend(
        f"| {int(row.rank)} | {row.symbol} | {float(row.momentum) * 100:.6f}% |"
        for row in original_top.itertuples(index=False)
    )
    lines.extend([
        "", "## 输入", "",
        f"- H1 窗口检查规则：{manifest.get('h1_filter_rule', {}).get('rule', '按封存窗口审计规则筛选')}。",
        "这是固定 10 只证券的小范围研究候选。H1 是候选窗口筛选，不证明收益改善或可成交性。"
        "程序未计算收益/NAV/回撤（未计算收益），没有可执行股数或委托；正式基线 NOT_READY。", "",
    ])
    (rank_dir / "research-report.md").write_text("\n".join(lines), encoding="utf-8")

def _write_manifest_seal(run_dir: Path) -> None:
    """为每日运行 manifest 写入 SHA-256 封条。参数：run_dir 为运行目录。返回：None；manifest 需先完成写入。"""
    manifest_path = run_dir / "daily-run-manifest.json"
    (run_dir / "daily-run-manifest.sha256").write_text(
        f"{sha256_path(manifest_path)}  daily-run-manifest.json\n", encoding="ascii",
    )




def _write_json(value: Any, path: Path) -> None:
    """创建父目录并写入可读 JSON。参数：value 为 JSON 兼容对象，path 为目标文件。副作用：创建或覆盖目标路径；调用方负责运行目录唯一性。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
