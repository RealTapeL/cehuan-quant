"""20 日与 10 日调仓间隔的配对纸面目标调度器。

模块消费已有封存排名，不重新抓取行情或重算动量；两组在相同信号日共享
同一份 20 日动量排名，只按登记的 D0/D20 与 D0/D10/D20/D30 节奏更新
各自目标集合。输出仅表示纸面目标状态，不表示成交、收益或账户持仓。
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping

import pandas as pd

from cehuan.config import load_config
from cehuan.research.paper_ranking_review import (
    read_sealed_ranking_artifact,
    sha256_file,
)


EXPERIMENT_ID = "rebalance-20-vs-10-forward-v1"
FROZEN_BASE_CONFIG_SHA256 = "f9acbd48df2f580bff52cc2aa2f16eefd2a89c029322431d24063978a46d0da4"
SESSION_COUNT = 40
MOMENTUM_LOOKBACK = 20
CADENCES = {20: 20, 10: 10}
SYNTHETIC_SYMBOLS = (
    "SH600000", "SH600004", "SH600006", "SH600007", "SH600008",
    "SZ000001", "SZ000002", "SZ000006", "SZ000007", "SZ000008",
)


def _canonical_sha(value: Any) -> str:
    """计算 JSON 兼容对象的稳定摘要，供续跑计划与 checkpoint 绑定。"""
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _write_json_atomic(value: Mapping[str, Any], path: Path) -> None:
    """以临时文件替换方式写入 JSON，避免留下半截 checkpoint。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _seal_checkpoint(payload: Mapping[str, Any]) -> dict[str, Any]:
    """添加由 checkpoint 状态重算的 SHA-256。"""
    sealed = dict(payload)
    sealed.pop("state_sha256", None)
    sealed["state_sha256"] = _canonical_sha(sealed)
    return sealed


def _read_checkpoint(path: Path, *, expected_plan_sha256: str) -> dict[str, Any]:
    """读取并验证续跑状态；缺哈希、哈希格式错误或输入计划变化均阻断。"""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise ValueError("调度 checkpoint 不可读") from None
    if not isinstance(value, dict):
        raise ValueError("调度 checkpoint 顶层必须是对象")
    recorded = value.get("state_sha256")
    if not isinstance(recorded, str) or re.fullmatch(r"[0-9a-f]{64}", recorded) is None:
        raise ValueError("调度 checkpoint 缺少有效 state_sha256")
    if _seal_checkpoint(value)["state_sha256"] != recorded:
        raise ValueError("调度 checkpoint 状态哈希不匹配")
    if value.get("schema_version") != 1 or value.get("experiment_id") != EXPERIMENT_ID:
        raise ValueError("调度 checkpoint 版本或实验编号不匹配")
    if value.get("input_plan_sha256") != expected_plan_sha256:
        raise ValueError("调度 checkpoint 绑定的输入计划已变化，拒绝续跑")
    rows = value.get("rows")
    next_index = value.get("next_session_index")
    if not isinstance(rows, list) or not isinstance(next_index, int) or next_index != len(rows):
        raise ValueError("调度 checkpoint 的逐日记录与续跑位置不一致")
    return value


def _encode_symbols(symbols: list[str] | None) -> str:
    """把已知证券集合编码成 CSV 单元格；None 保留为未知，空列表保留为空集合。"""
    return "" if symbols is None else json.dumps(symbols, ensure_ascii=False, separators=(",", ":"))


def _validate_sessions(sessions: list[str]) -> list[str]:
    """校验登记所需的 40 个连续观察日标签和日期顺序。"""
    if len(sessions) != SESSION_COUNT:
        raise ValueError(f"本实验要求恰好 {SESSION_COUNT} 个观察开市日")
    parsed = [date.fromisoformat(str(item)) for item in sessions]
    if any(left >= right for left, right in zip(parsed, parsed[1:])):
        raise ValueError("观察日必须唯一且按日期递增")
    return [item.isoformat() for item in parsed]


def _load_rank_inputs(
    sessions: list[str], ranking_dirs_by_session: Mapping[str, str | Path], *, allow_synthetic: bool,
) -> tuple[dict[str, dict[str, Any]], str, int, list[str]]:
    """读取各预定调仓日的封存排名并校验共享配置与固定研究池。"""
    due_indexes = {index for cadence in CADENCES for index in range(0, SESSION_COUNT, cadence)}
    due_dates = {sessions[index] for index in due_indexes}
    unexpected = set(ranking_dirs_by_session) - due_dates
    if unexpected:
        raise ValueError(f"排名输入包含非预定调仓日：{sorted(unexpected)}")
    if sessions[0] not in ranking_dirs_by_session:
        raise ValueError("D0 缺少共同基准封存排名，无法建立两组初始目标")

    loaded: dict[str, dict[str, Any]] = {}
    config_hash: str | None = None
    target_limit: int | None = None
    pool_symbols: list[str] | None = None
    classification: str | None = None
    for signal_date, ranking_dir in ranking_dirs_by_session.items():
        ranking_path = Path(ranking_dir).expanduser().resolve()
        if not ranking_path.is_dir() or not (ranking_path / "paper-ranking-manifest.json").is_file():
            # 预定日期未封存排名属于数据缺口；有 manifest 但校验失败则继续抛错，不降级为缺失。
            continue
        artifact = read_sealed_ranking_artifact(ranking_dir=ranking_path, allow_synthetic=allow_synthetic)
        manifest = artifact["manifest"]
        if artifact["signal_date"] != signal_date:
            raise ValueError(f"封存排名信号日与映射日期不一致：{signal_date}")
        if artifact["lookback_sessions"] != MOMENTUM_LOOKBACK:
            raise ValueError(f"{signal_date} 排名不是冻结的 20 日动量窗口")
        current_classification = str(manifest.get("classification"))
        if classification is None:
            classification = current_classification
        elif current_classification != classification:
            raise ValueError("不得混用合成排名与真实前瞻排名")

        current_config_hash = str(manifest.get("config_sha256", ""))
        if config_hash is None:
            config_hash = current_config_hash
        elif current_config_hash != config_hash:
            raise ValueError("不同信号日的封存排名配置散列不一致")
        if current_classification == "FORWARD_PAPER" and current_config_hash != FROZEN_BASE_CONFIG_SHA256:
            raise ValueError("真实前瞻排名配置与登记冻结的 default.toml SHA-256 不一致")

        config_path_value = (manifest.get("input_paths") or {}).get("config")
        if not config_path_value:
            raise ValueError(f"{signal_date} 排名缺少绑定配置路径")
        config = load_config(config_path_value)
        strategy = config.get("strategy", {})
        if int(strategy.get("lookback_sessions", -1)) != MOMENTUM_LOOKBACK:
            raise ValueError(f"{signal_date} 配置不是 20 日动量")
        if int(strategy.get("rebalance_sessions", -1)) != CADENCES[20]:
            raise ValueError(f"{signal_date} 的冻结基线调仓配置不是 20 个开市日")
        if int(strategy.get("max_positions", -1)) != artifact["max_positions"]:
            raise ValueError(f"{signal_date} manifest 与实际配置的 max_positions 不一致")
        if target_limit is None:
            target_limit = artifact["max_positions"]
        elif artifact["max_positions"] != target_limit:
            raise ValueError("不同信号日的目标上限不一致")

        current_pool = artifact["window_symbols"]
        if current_classification == "FORWARD_PAPER" and not current_pool:
            raise ValueError(f"{signal_date} 前瞻排名缺少固定池窗口证券清单")
        if current_pool:
            if pool_symbols is None:
                pool_symbols = current_pool
            elif current_pool != pool_symbols:
                raise ValueError("不同信号日的封存排名研究池证券集合不一致")

        loaded[signal_date] = {
            "target_symbols": list(artifact["target_symbols"]),
            "candidate_count": len(artifact["ranking"]),
            "classification": current_classification,
            "manifest_path": artifact["manifest_path"],
            "manifest_sha256": artifact["manifest_sha256"],
            "ranking_path": artifact["ranking_path"],
            "ranking_sha256": artifact["ranking_sha256"],
            "config_sha256": current_config_hash,
            "input_hashes": artifact["verified_input_hashes"],
            "pool_symbols": current_pool,
        }

    if sessions[0] not in loaded:
        raise ValueError("D0 缺少有效共同基准排名，无法建立两组初始目标")
    assert config_hash is not None and target_limit is not None
    return loaded, config_hash, target_limit, pool_symbols or []


def _advance_group(
    state: dict[str, Any], *, due: bool, rank: dict[str, Any] | None, session_date: str,
) -> dict[str, Any]:
    """推进单组纸面目标；缺排名进入 UNKNOWN，恢复时与最近已知目标比较。"""
    if not due:
        return {
            "due": False,
            "updated": False,
            "status": "CARRIED_KNOWN" if state["known"] else "UNKNOWN",
            "targets": list(state["targets"]) if state["known"] else None,
            "entered": [],
            "exited": [],
            "delta_basis": "NO_UPDATE",
            "source_signal_date": state["last_update_date"] if state["known"] else None,
        }
    if rank is None:
        state["known"] = False
        state["targets"] = None
        state["unknown_since"] = session_date
        return {
            "due": True,
            "updated": False,
            "status": "UNKNOWN_MISSING_SEALED_RANKING",
            "targets": None,
            "entered": None,
            "exited": None,
            "delta_basis": "UNKNOWN",
            "source_signal_date": None,
        }

    new_targets = list(rank["target_symbols"])
    previous = state["last_known_targets"]
    entered = [symbol for symbol in new_targets if previous is None or symbol not in previous]
    exited = [symbol for symbol in (previous or []) if symbol not in new_targets]
    delta_basis = "INITIAL_EMPTY_SET" if previous is None else (
        "LAST_KNOWN_ACROSS_UNKNOWN_GAP" if not state["known"] else "PREVIOUS_TARGET_SET"
    )
    state["known"] = True
    state["targets"] = new_targets
    state["last_known_targets"] = new_targets
    state["last_update_date"] = session_date
    state["unknown_since"] = None
    return {
        "due": True,
        "updated": True,
        "status": "UPDATED_EMPTY_TARGET" if not new_targets else "UPDATED",
        "targets": new_targets,
        "entered": entered,
        "exited": exited,
        "delta_basis": delta_basis,
        "source_signal_date": session_date,
    }


def _materialize_row(
    *, index: int, session_date: str, state20: dict[str, Any], state10: dict[str, Any],
    group20: dict[str, Any], group10: dict[str, Any], incomplete_dates: list[str],
) -> dict[str, Any]:
    """生成一条 CSV 安全的逐日配对目标记录。"""
    if (group20["due"] and not group20["updated"]) or (group10["due"] and not group10["updated"]):
        if session_date not in incomplete_dates:
            incomplete_dates.append(session_date)
    return {
        "session_index": index,
        "session_label": f"D{index}",
        "session_date": session_date,
        "group20_due": group20["due"],
        "group20_updated": group20["updated"],
        "group20_status": group20["status"],
        "group20_targets": _encode_symbols(group20["targets"]),
        "group20_entered": _encode_symbols(group20["entered"]),
        "group20_exited": _encode_symbols(group20["exited"]),
        "group20_delta_basis": group20["delta_basis"],
        "group20_source_signal_date": group20["source_signal_date"] or "",
        "group10_due": group10["due"],
        "group10_updated": group10["updated"],
        "group10_status": group10["status"],
        "group10_targets": _encode_symbols(group10["targets"]),
        "group10_entered": _encode_symbols(group10["entered"]),
        "group10_exited": _encode_symbols(group10["exited"]),
        "group10_delta_basis": group10["delta_basis"],
        "group10_source_signal_date": group10["source_signal_date"] or "",
        "period_status": "INCOMPLETE" if incomplete_dates else "RUNNING",
    }


def _write_run_files(output_dir: Path, payload: dict[str, Any], rankings: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """从 checkpoint 重写逐日 CSV 和运行 manifest，并记录产物散列。"""
    rows = payload["rows"]
    table_path = output_dir / "daily-comparison.csv"
    columns = [
        "session_index", "session_label", "session_date",
        "group20_due", "group20_updated", "group20_status", "group20_targets", "group20_entered", "group20_exited", "group20_delta_basis", "group20_source_signal_date",
        "group10_due", "group10_updated", "group10_status", "group10_targets", "group10_entered", "group10_exited", "group10_delta_basis", "group10_source_signal_date",
        "period_status",
    ]
    pd.DataFrame(rows, columns=columns).to_csv(table_path, index=False)
    next_index = payload["next_session_index"]
    complete = next_index == SESSION_COUNT
    if not complete:
        status = "INTERRUPTED" if payload.get("interrupted") else "RUNNING"
    else:
        status = "INCOMPLETE" if payload["incomplete_signal_dates"] else "COMPLETED_SYNTHETIC_PAPER_TARGET_SCHEDULE"
    run_manifest = {
        "schema_version": 1,
        "record_type": "PAIRED_REBALANCE_CADENCE_PAPER_SCHEDULE",
        "experiment_id": EXPERIMENT_ID,
        "classification": payload["classification"],
        "status": status,
        "period_status": "INCOMPLETE" if payload["incomplete_signal_dates"] else ("COMPLETE" if complete else "RUNNING"),
        "session_count_expected": SESSION_COUNT,
        "session_count_written": len(rows),
        "session_dates": payload["sessions"],
        "signal_indexes": {"20": [0, 20], "10": [0, 10, 20, 30]},
        "cadences_open_sessions": {"20": 20, "10": 10},
        "shared_momentum_lookback_sessions": MOMENTUM_LOOKBACK,
        "max_positions": payload["max_positions"],
        "base_config_sha256": payload["config_sha256"],
        "study_pool_symbols": payload["pool_symbols"],
        "study_pool_scope": "合成验收" if payload["classification"] == "SYNTHETIC" else "来自封存排名窗口审计；需与固定池冻结清单另行对照",
        "rank_artifacts": rankings,
        "missing_scheduled_rank_dates": payload["incomplete_signal_dates"],
        "input_plan_sha256": payload["input_plan_sha256"],
        "checkpoint_sha256": sha256_file(output_dir / "schedule-checkpoint.json"),
        "daily_comparison_file": table_path.name,
        "daily_comparison_sha256": sha256_file(table_path),
        "target_changes_are_not_trades": True,
        "returns_computed": False,
        "nav_computed": False,
        "orders_generated": False,
        "broker_connected": False,
        "formal_baseline": "NOT_READY",
    }
    (output_dir / "schedule-manifest.json").write_text(
        json.dumps(run_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    return run_manifest


def run_paired_rebalance_schedule(
    *, sessions: list[str], ranking_dirs_by_session: Mapping[str, str | Path], output_dir: str | Path,
    allow_synthetic: bool = False, resume: bool = False, stop_after_index: int | None = None,
) -> dict[str, Any]:
    """运行登记的 20/10 日纸面目标状态对照，可用经过哈希校验的 checkpoint 续跑。

    参数：`sessions` 是 D0…D39 的连续开市日期；`ranking_dirs_by_session` 是预定信号日到封存排名目录的映射；
    `output_dir` 必须是新目录，只有 `resume=True` 才可复用已有目录；`allow_synthetic` 仅用于合成验收；
    `stop_after_index` 用于有意模拟中断，按含端点的 D 索引停止。
    返回：逐日对照文件、运行 manifest 路径及最终状态。
    副作用：创建或续写本实验专属输出目录。异常：日历、排名封条、配置、checkpoint 不一致时拒绝。
    """
    session_list = _validate_sessions(sessions)
    target = Path(output_dir).expanduser().resolve()
    if not resume:
        if target.exists():
            raise FileExistsError(f"拒绝覆盖已有调度目录：{target}")
        target.mkdir(parents=True)
    elif not target.is_dir():
        raise FileNotFoundError("续跑目录不存在")

    ranks, config_hash, max_positions, pool_symbols = _load_rank_inputs(
        session_list, ranking_dirs_by_session, allow_synthetic=allow_synthetic,
    )
    missing_dates = sorted({
        session_list[index]
        for interval in CADENCES.values()
        for index in range(0, SESSION_COUNT, interval)
        if session_list[index] not in ranks
    })
    rank_plan = {
        day: {
            "manifest_sha256": item["manifest_sha256"],
            "ranking_sha256": item["ranking_sha256"],
            "config_sha256": item["config_sha256"],
            "input_hashes": item["input_hashes"],
            "ranking_dir": str(Path(ranking_dirs_by_session[day]).expanduser().resolve()),
        }
        for day, item in sorted(ranks.items())
    }
    plan = {
        "experiment_id": EXPERIMENT_ID,
        "classification": "SYNTHETIC" if allow_synthetic else "FORWARD_PAPER",
        "sessions": session_list,
        "cadences": CADENCES,
        "lookback_sessions": MOMENTUM_LOOKBACK,
        "config_sha256": config_hash,
        "max_positions": max_positions,
        "pool_symbols": pool_symbols,
        "rank_artifacts": rank_plan,
        "missing_scheduled_rank_dates": missing_dates,
    }
    plan_sha = _canonical_sha(plan)
    checkpoint_path = target / "schedule-checkpoint.json"
    if resume:
        checkpoint = _read_checkpoint(checkpoint_path, expected_plan_sha256=plan_sha)
        if checkpoint.get("sessions") != session_list:
            raise ValueError("checkpoint 交易日列表与当前输入不一致")
    else:
        checkpoint = _seal_checkpoint({
            "schema_version": 1,
            "experiment_id": EXPERIMENT_ID,
            "classification": plan["classification"],
            "sessions": session_list,
            "input_plan_sha256": plan_sha,
            "next_session_index": 0,
            "rows": [],
            "incomplete_signal_dates": [],
            "max_positions": max_positions,
            "config_sha256": config_hash,
            "pool_symbols": pool_symbols,
            "state20": {"known": False, "targets": None, "last_known_targets": None, "last_update_date": None, "unknown_since": None},
            "state10": {"known": False, "targets": None, "last_known_targets": None, "last_update_date": None, "unknown_since": None},
        })

    checkpoint.pop("state_sha256", None)
    start_index = checkpoint["next_session_index"]
    end_index = SESSION_COUNT - 1 if stop_after_index is None else min(int(stop_after_index), SESSION_COUNT - 1)
    if end_index < start_index - 1:
        raise ValueError("stop_after_index 早于 checkpoint 当前进度")
    checkpoint["interrupted"] = False
    for index in range(start_index, end_index + 1):
        day = session_list[index]
        rank = ranks.get(day)
        due20 = index % CADENCES[20] == 0
        due10 = index % CADENCES[10] == 0
        group20 = _advance_group(checkpoint["state20"], due=due20, rank=rank if due20 else None, session_date=day)
        group10 = _advance_group(checkpoint["state10"], due=due10, rank=rank if due10 else None, session_date=day)
        row = _materialize_row(
            index=index, session_date=day, state20=checkpoint["state20"], state10=checkpoint["state10"],
            group20=group20, group10=group10, incomplete_dates=checkpoint["incomplete_signal_dates"],
        )
        checkpoint["rows"].append(row)
        checkpoint["next_session_index"] = index + 1
        checkpoint = _seal_checkpoint(checkpoint)
        _write_json_atomic(checkpoint, checkpoint_path)
        checkpoint.pop("state_sha256", None)
        _write_run_files(target, checkpoint, ranks)

    if checkpoint["next_session_index"] < SESSION_COUNT:
        checkpoint["interrupted"] = True
        checkpoint = _seal_checkpoint(checkpoint)
        _write_json_atomic(checkpoint, checkpoint_path)
    else:
        if checkpoint["rows"]:
            checkpoint["rows"][-1]["period_status"] = (
                "INCOMPLETE" if checkpoint["incomplete_signal_dates"] else "COMPLETE"
            )
        checkpoint["interrupted"] = False
        checkpoint = _seal_checkpoint(checkpoint)
        _write_json_atomic(checkpoint, checkpoint_path)
    manifest = _write_run_files(target, checkpoint, ranks)
    return {
        "status": manifest["status"],
        "period_status": manifest["period_status"],
        "output_dir": str(target),
        "daily_comparison": str(target / "daily-comparison.csv"),
        "schedule_manifest": str(target / "schedule-manifest.json"),
        "checkpoint": str(checkpoint_path),
        "rows_written": len(checkpoint["rows"]),
        "input_plan_sha256": plan_sha,
        "missing_scheduled_rank_dates": missing_dates,
    }


def _write_synthetic_rank(
    *, rank_dir: Path, signal_date: str, ordered_symbols: list[str], all_symbols: list[str],
    config_path: Path, bars_path: Path, calendar_path: Path, universe_path: Path,
) -> None:
    """写入用于调度器验收的最小、带输入与排名散列的合成封存排名。"""
    rank_dir.mkdir(parents=True)
    rows = [
        {
            "signal_date": signal_date,
            "symbol": symbol,
            "momentum": round((len(all_symbols) - index) / 100.0, 6),
            "rank": index,
            "selected_target": index <= 5,
        }
        for index, symbol in enumerate(ordered_symbols, start=1)
    ]
    ranking_path = rank_dir / "ranking.csv"
    pd.DataFrame(rows, columns=["signal_date", "symbol", "momentum", "rank", "selected_target"]).to_csv(ranking_path, index=False)
    window_path = rank_dir / "window-audit.csv"
    pd.DataFrame({"symbol": all_symbols, "window_status": ["COMPLETE"] * len(all_symbols)}).to_csv(window_path, index=False)
    manifest = {
        "schema_version": 1,
        "record_type": "PAPER_RANKING_RUN",
        "classification": "SYNTHETIC",
        "status": "CAPTURED",
        "signal_date": signal_date,
        "ranking_file": "ranking.csv",
        "ranking_file_sha256": sha256_file(ranking_path),
        "candidate_count": len(rows),
        "input_data_sha256": sha256_file(bars_path),
        "config_sha256": sha256_file(config_path),
        "trading_calendar_sha256": sha256_file(calendar_path),
        "universe_sha256": sha256_file(universe_path),
        "window_audit_sha256": sha256_file(window_path),
        "input_paths": {
            "bars": str(bars_path),
            "config": str(config_path),
            "trading_calendar": str(calendar_path),
            "point_in_time_universe": str(universe_path),
        },
        "strategy_config": {"lookback_sessions": 20, "max_positions": 5},
        "window_scope": {"point_in_time_universe_members": len(all_symbols)},
        "orders_generated": False,
        "strategy_returns_computed": False,
        "formal_baseline": "NOT_READY",
    }
    (rank_dir / "paper-ranking-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )


def run_synthetic_acceptance(output_dir: str | Path) -> dict[str, Any]:
    """构造 D10 换股的 40 日合成运行，并验收空目标、缺排名恢复与断点续跑。"""
    root = Path(output_dir).expanduser().resolve()
    if root.exists():
        raise FileExistsError(f"拒绝覆盖已有合成验收目录：{root}")
    root.mkdir(parents=True)
    input_dir = root / "synthetic-inputs"
    input_dir.mkdir()
    dates = [item.strftime("%Y-%m-%d") for item in pd.bdate_range("2030-01-02", periods=SESSION_COUNT)]
    pd.DataFrame({"session_date": dates, "is_open": True, "source": "SYNTHETIC_FIXTURE"}).to_csv(input_dir / "sessions.csv", index=False)
    symbols = list(SYNTHETIC_SYMBOLS)
    pd.DataFrame([{"symbol": item, "membership_status": "SYNTHETIC_STOCK_MEMBER"} for item in symbols]).to_csv(input_dir / "fixed-pool.csv", index=False)
    (input_dir / "config.toml").write_text(
        "[strategy]\nlookback_sessions = 20\nrebalance_sessions = 20\nmax_positions = 5\nmin_momentum = 0.0\n",
        encoding="utf-8",
    )
    pd.DataFrame([{"trade_date": dates[0], "symbol": symbols[0], "adjusted_close": 100.0, "data_source": "SYNTHETIC_ONLY"}]).to_csv(input_dir / "bars.csv", index=False)
    ordered_targets = {
        0: symbols[:5],
        10: [*symbols[:4], symbols[5]],
        20: [*symbols[1:5], symbols[5]],
        30: [*symbols[2:5], symbols[5], symbols[6]],
    }
    rank_dirs: dict[str, Path] = {}
    for index, targets in ordered_targets.items():
        day = dates[index]
        ordered = targets + [item for item in symbols if item not in targets]
        rank_dir = input_dir / f"rank-{index:02d}"
        _write_synthetic_rank(
            rank_dir=rank_dir,
            signal_date=day,
            ordered_symbols=ordered,
            all_symbols=symbols,
            config_path=input_dir / "config.toml",
            bars_path=input_dir / "bars.csv",
            calendar_path=input_dir / "sessions.csv",
            universe_path=input_dir / "fixed-pool.csv",
        )
        rank_dirs[day] = rank_dir

    continuous = run_paired_rebalance_schedule(
        sessions=dates,
        ranking_dirs_by_session=rank_dirs,
        output_dir=root / "continuous",
        allow_synthetic=True,
    )
    resumed_dir = root / "resumed"
    run_paired_rebalance_schedule(
        sessions=dates,
        ranking_dirs_by_session=rank_dirs,
        output_dir=resumed_dir,
        allow_synthetic=True,
        stop_after_index=14,
    )
    resumed = run_paired_rebalance_schedule(
        sessions=dates,
        ranking_dirs_by_session=rank_dirs,
        output_dir=resumed_dir,
        allow_synthetic=True,
        resume=True,
    )
    resume_equal = (Path(continuous["daily_comparison"]).read_bytes() == Path(resumed["daily_comparison"]).read_bytes())
    if not resume_equal:
        raise AssertionError("中断恢复与连续运行的逐日对照不一致")

    empty_date = dates[10]
    empty_dir = input_dir / "rank-empty-d10"
    _write_synthetic_rank(
        rank_dir=empty_dir,
        signal_date=empty_date,
        ordered_symbols=[],
        all_symbols=symbols,
        config_path=input_dir / "config.toml",
        bars_path=input_dir / "bars.csv",
        calendar_path=input_dir / "sessions.csv",
        universe_path=input_dir / "fixed-pool.csv",
    )
    empty_ranks = dict(rank_dirs)
    empty_ranks[empty_date] = empty_dir
    empty_result = run_paired_rebalance_schedule(
        sessions=dates,
        ranking_dirs_by_session=empty_ranks,
        output_dir=root / "empty-target-check",
        allow_synthetic=True,
    )
    empty_rows = pd.read_csv(empty_result["daily_comparison"], dtype=str, keep_default_na=False)
    if empty_rows.loc[10, "group10_targets"] != "[]" or empty_rows.loc[11, "group10_targets"] != "[]":
        raise AssertionError("有效空排名没有保留为空目标")

    missing_ranks = dict(rank_dirs)
    missing_ranks[dates[10]] = input_dir / "rank-missing-d10"
    missing_result = run_paired_rebalance_schedule(
        sessions=dates,
        ranking_dirs_by_session=missing_ranks,
        output_dir=root / "missing-d10-check",
        allow_synthetic=True,
    )
    missing_rows = pd.read_csv(missing_result["daily_comparison"], dtype=str, keep_default_na=False)
    d10 = missing_rows.iloc[10]
    d19 = missing_rows.iloc[19]
    d20 = missing_rows.iloc[20]
    if d10["group10_status"] != "UNKNOWN_MISSING_SEALED_RANKING" or d10["group10_targets"] != "":
        raise AssertionError("D10 缺排名未使 10 日组进入 UNKNOWN")
    if d10["group20_targets"] != _encode_symbols(ordered_targets[0]):
        raise AssertionError("D10 缺排名不应清除 20 日组的 D0 目标")
    if d19["group10_status"] != "UNKNOWN" or d20["group10_status"] != "UPDATED":
        raise AssertionError("缺排名后的未知状态或 D20 恢复状态错误")
    if d20["group20_targets"] != _encode_symbols(ordered_targets[20]) or d20["group10_targets"] != _encode_symbols(ordered_targets[20]):
        raise AssertionError("D20 新封存排名没有同时恢复两组目标")
    if missing_result["status"] != "INCOMPLETE":
        raise AssertionError("D10 缺排名但整期没有保持 INCOMPLETE")

    report = {
        "status": continuous["status"],
        "output_dir": str(root),
        "daily_comparison": continuous["daily_comparison"],
        "daily_comparison_sha256": sha256_file(Path(continuous["daily_comparison"])),
        "resume_comparison": resumed["daily_comparison"],
        "resume_equal_to_continuous": resume_equal,
        "empty_target_check": "PASSED",
        "missing_d10_recovery_check": "PASSED",
        "missing_d10_period_status": missing_result["status"],
        "synthetic_sessions": dates,
        "synthetic_only": True,
        "formal_baseline": "NOT_READY",
        "returns_computed": False,
        "orders_generated": False,
        "broker_connected": False,
    }
    (root / "synthetic-acceptance.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    return report


def _read_sessions_csv(path: str | Path) -> list[str]:
    """读取真实运行准备的 40 日列表，不推导或补造交易日。"""
    frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    if "session_date" not in frame:
        raise ValueError("sessions CSV 缺少 session_date")
    return _validate_sessions(frame["session_date"].astype(str).tolist())


def main() -> int:
    """命令行入口：运行合成验收，或消费调用者显式提供的日历与排名归档。"""
    parser = argparse.ArgumentParser(description="20 日与 10 日调仓间隔纸面目标状态对照")
    parser.add_argument("--synthetic-demo", action="store_true", help="构造并运行隔离的合成验收，不读取市场数据")
    parser.add_argument("--sessions-csv", help="冻结的 40 个观察开市日 CSV，必须含 session_date")
    parser.add_argument("--ranking", action="append", default=[], metavar="DATE=DIR", help="预定信号日与封存排名目录，可重复传入")
    parser.add_argument("--output-dir", required=True, help="新运行目录；续跑时与 --resume 一起指向既有目录")
    parser.add_argument("--resume", action="store_true", help="从已封存的逐日 checkpoint 继续")
    parser.add_argument("--stop-after-index", type=int, help="只用于合成中断验收，执行到包含该 D 索引为止")
    parser.add_argument("--allow-synthetic", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.synthetic_demo:
        if args.sessions_csv or args.ranking or args.resume or args.stop_after_index is not None or args.allow_synthetic:
            parser.error("--synthetic-demo 不与其他运行参数混用")
        print(json.dumps(run_synthetic_acceptance(args.output_dir), ensure_ascii=False, indent=2))
        return 0
    if not args.sessions_csv:
        parser.error("非合成运行必须提供 --sessions-csv")
    rank_map: dict[str, str] = {}
    for item in args.ranking:
        if "=" not in item:
            parser.error("--ranking 格式必须是 DATE=DIR")
        day, path = item.split("=", 1)
        if day in rank_map:
            parser.error(f"重复 --ranking 日期：{day}")
        rank_map[day] = path
    result = run_paired_rebalance_schedule(
        sessions=_read_sessions_csv(args.sessions_csv),
        ranking_dirs_by_session=rank_map,
        output_dir=args.output_dir,
        allow_synthetic=args.allow_synthetic,
        resume=args.resume,
        stop_after_index=args.stop_after_index,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
