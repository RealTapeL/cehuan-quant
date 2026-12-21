"""从冻结审计产物逐日核验并原子封存研究数据集。"""
from __future__ import annotations

import csv
import ctypes
import errno
import json
import math
import os
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from cehuan.data.research_dataset import dataset_id_from_manifest, load_research_dataset, validate_repo_file
from cehuan.data.security_identity import sha256_file


def _publish_noreplace(source: Path, destination: Path) -> None:
    """Linux 原子发布目录，拒绝覆盖并发创建的目标。"""
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError("当前系统不支持无覆盖原子目录发布")
    rc = renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    if rc:
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError(f"dataset 目标已存在：{destination}")
        raise OSError(code, os.strerror(code))


def repository_file_source(path: Path, digest: str) -> dict[str, str]:
    """绑定已提交的仓库文件；无法证明时阻断。"""
    try:
        root = Path(subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"],
                                   check=True, capture_output=True, text=True).stdout.strip()).resolve()
        commit = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        source = {"kind": "repo_file", "repo_root": str(root), "repo_path": path.relative_to(root).as_posix(), "commit": commit}
        validate_repo_file(source, digest)
        return source
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"BLOCKED: 无法绑定仓库文件来源：{path}: {exc}") from exc


def build_dataset(*, output: Path, evaluation_bars: Path, calendar: Path,
                  identity_events: Path, corporate_actions: Path,
                  warmup_start: str, start: str, end: str, snapshot_id: str | None = None,
                  audit_quality: Path | None = None, membership: Path | None = None,
                  raw_bars: Path | None = None, market_rules: Path | None = None,
                  fees: Path | None = None, compatibility_fixture: bool = False,
                  fixture_evidence: Path | None = None, bars_manifest: Path | None = None,
                  universe_manifest: Path | None = None, warmup_membership: Path | None = None,
                  warmup_universe_manifest: Path | None = None) -> Path:
    """校验原始来源，逐证券日对账后封存；不可覆盖已存在目录。"""
    output = Path(output).expanduser().absolute()
    if output.exists():
        raise FileExistsError(f"dataset 目标已存在：{output}")
    try:
        warmup_date, start_date, end_date = (date.fromisoformat(x) for x in (warmup_start, start, end))
    except ValueError as exc:
        raise ValueError("dataset 窗口日期无效") from exc
    if not warmup_date <= start_date <= end_date:
        raise ValueError("dataset 窗口顺序无效")
    if bool(market_rules) != bool(fees):
        raise ValueError("市场规则与费用必须成对提供")
    source_paths = {"evaluation_bars": evaluation_bars, "calendar": calendar,
                    "identity_events": identity_events, "corporate_actions": corporate_actions,
                    "audit_quality": audit_quality, "membership": membership,
                    "raw_bars": raw_bars, "market_rules": market_rules, "fees": fees,
                    "fixture_evidence": fixture_evidence, "bars_manifest": bars_manifest,
                    "universe_manifest": universe_manifest, "warmup_membership": warmup_membership,
                    "warmup_universe_manifest": warmup_universe_manifest}
    source_paths = {key: Path(value).expanduser().absolute() for key, value in source_paths.items() if value is not None}
    for role, path in source_paths.items():
        if path != path.resolve():
            raise ValueError(f"BLOCKED: 来源路径含符号链接：{role}")
    source_hashes = {key: sha256_file(path) for key, path in source_paths.items()}
    if compatibility_fixture and warmup_date != start_date:
        raise ValueError("兼容夹具不支持预热期")
    if compatibility_fixture and fixture_evidence is None:
        raise ValueError("BLOCKED: 兼容夹具需要有界窗口事件复核证据")
    if compatibility_fixture:
        try:
            review = json.loads(source_paths["fixture_evidence"].read_text(encoding="utf-8"))
            scope = review["scope"]
            coverage = review["event_coverage"]
            hashes = review["four_input_files_sha256"]
            if (review["classification"] != "RESEARCH_ONLY_LEDGER_V2_DIAGNOSTIC_NOT_FORMAL_BASELINE"
                    or scope["evaluation_start"] != "2024-10-08" or scope["evaluation_end"] != "2024-12-04"
                    or scope["evaluation_start"] != start or scope["evaluation_end"] != end
                    or not isinstance(scope["symbols"], list) or len(set(scope["symbols"])) != 4
                    or len(scope["symbols"]) != 4 or scope["open_sessions"] != 42
                    or scope["security_day_rows"] != 168
                    or review["run"]["run_id"] != "chq-20261130T113853Z-68f617"
                    or source_paths["fixture_evidence"].parent.name != "ledger-v2-first-cycle-reviewed-replay-20261130-v1"
                    or coverage["typed_accounting_action_events"] != 0
                    or not isinstance(coverage["empty_typed_table_reason"], str)
                    or not coverage["empty_typed_table_reason"].strip()):
                raise ValueError("复核范围或事件覆盖不符")
            for role, name in (("identity_events", "identity-events-reviewed.csv"),
                               ("corporate_actions", "corporate-actions-reviewed.csv"),
                               ("market_rules", "market-rules-reviewed.csv"),
                               ("fees", "fee-schedule-reviewed.csv")):
                if role not in source_hashes or hashes[name] != source_hashes[role]:
                    raise ValueError(f"复核输入摘要不符：{role}")
            if (review["frozen_inputs"]["bars_sha256"] != source_hashes["evaluation_bars"]
                    or review["frozen_inputs"]["calendar_sha256"] != source_hashes["calendar"]):
                raise ValueError("复核行情或日历摘要不符")
            with source_paths["evaluation_bars"].open(encoding="utf-8", newline="") as f:
                symbols = {row["symbol"] for row in csv.DictReader(f)}
            if symbols != set(scope["symbols"]):
                raise ValueError("复核证券范围不符")
        except (KeyError, TypeError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"BLOCKED: 复核包无效：{exc}") from exc
        for role in ("identity_events", "corporate_actions"):
            with source_paths[role].open(encoding="utf-8", newline="") as f:
                if next(csv.DictReader(f), None) is not None:
                    raise ValueError(f"兼容夹具的零行证据与事件文件不一致：{role}")
    if not compatibility_fixture:
        if not membership or not audit_quality:
            raise ValueError("BLOCKED: 缺少点时成员及预验证审计")
        if not bars_manifest or not universe_manifest:
            raise ValueError("BLOCKED: 缺少上游 snapshot manifest")
        audit = json.loads(source_paths["audit_quality"].read_text(encoding="utf-8"))
        if not audit.get("healthy") or audit.get("data_sha256") != source_hashes["evaluation_bars"]:
            raise ValueError("评价行情质量报告未通过或哈希不一致")
        reconciliation = audit.get("universe_reconciliation_quality") or {}
        if not reconciliation.get("healthy") or reconciliation.get("source_artifact_sha256") != source_hashes["membership"]:
            raise ValueError("成员审计未通过或哈希不一致")
        if reconciliation.get("unresolved_missing_bar_rows") != 0:
            raise ValueError("评价成员存在未解决的行情缺口")
        try:
            bars_meta = json.loads(source_paths["bars_manifest"].read_text(encoding="utf-8"))
            universe_meta = json.loads(source_paths["universe_manifest"].read_text(encoding="utf-8"))
            if (not bars_meta["snapshot_id"] or not universe_meta["snapshot_id"]
                    or bars_meta["file_sha256"]["bars.csv"] != audit["source_bars_sha256"]
                    or bars_meta["file_sha256"]["trading_calendar.csv"] != source_hashes["calendar"]
                    or universe_meta["files_sha256"]["securities_by_date.csv"] != source_hashes["membership"]
                    or universe_meta["snapshot_id"] != audit["universe_snapshot_id"]
                    or Path(audit["raw_bar_quality"]["source_manifest_file"]).resolve() != source_paths["bars_manifest"]
                    or ("raw_bars" in source_hashes and source_hashes["raw_bars"] != audit["source_bars_sha256"])):
                raise ValueError("上游 manifest 字段或哈希不一致")
        except (KeyError, TypeError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"BLOCKED: 上游 manifest 校验失败：{exc}") from exc
    with source_paths["calendar"].open(encoding="utf-8", newline="") as f:
        sessions = []
        seen_dates = set()
        for row in csv.DictReader(f):
            day = date.fromisoformat(row["trade_date"])
            if day in seen_dates:
                raise ValueError("日历日期重复")
            seen_dates.add(day)
            if row["is_open"].lower() == "true" and warmup_date <= day <= end_date:
                sessions.append(day)
    if not sessions or any(day not in sessions for day in (warmup_date, start_date, end_date)):
        raise ValueError("dataset 窗口不在开市日历内")
    sessions.sort()
    if compatibility_fixture and len(sessions) != review["scope"]["open_sessions"]:
        raise ValueError("BLOCKED: 复核开市日数量不匹配")
    if warmup_date < start_date and not raw_bars:
        raise ValueError("BLOCKED: 缺少预热行情与成员证据")
    if not compatibility_fixture and warmup_date < start_date:
        if not warmup_membership or not warmup_universe_manifest:
            raise ValueError("BLOCKED: 缺少预热成员及其 snapshot manifest")
        try:
            warmup_meta = json.loads(source_paths["warmup_universe_manifest"].read_text(encoding="utf-8"))
            if (not warmup_meta["snapshot_id"]
                    or warmup_meta["files_sha256"]["securities_by_date.csv"] != source_hashes["warmup_membership"]
                    or warmup_meta["date_range"]["start"] > warmup_start
                    or warmup_meta["date_range"]["end"] < warmup_start
                    or warmup_meta["date_range"]["end"] < max(day.isoformat() for day in sessions if day < start_date)):
                raise ValueError("预热成员 manifest 不匹配")
        except (KeyError, TypeError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"BLOCKED: 预热成员 manifest 校验失败：{exc}") from exc
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{output.name}.", dir=output.parent) as temp:
        work = Path(temp)
        db_path = work / "verification.sqlite"
        db = sqlite3.connect(db_path)
        try:
            db.execute("CREATE TABLE members (day TEXT, symbol TEXT, seen INTEGER DEFAULT 0, PRIMARY KEY(day,symbol)) WITHOUT ROWID")
            db.execute("CREATE TABLE bars (day TEXT, symbol TEXT, PRIMARY KEY(day,symbol)) WITHOUT ROWID")
            if not compatibility_fixture:
                assert membership is not None
                membership_inputs = [(source_paths["membership"], start, end)]
                if warmup_date < start_date:
                    membership_inputs.insert(0, (source_paths["warmup_membership"], warmup_start,
                                                  max(day.isoformat() for day in sessions if day < start_date)))
                for member_path, first, last in membership_inputs:
                    with member_path.open(encoding="utf-8", newline="") as f:
                        reader = csv.DictReader(f)
                        if not {"trade_date", "symbol", "pool_status"}.issubset(reader.fieldnames or []):
                            raise ValueError("成员文件缺少字段")
                        try:
                            for row in reader:
                                if first <= row["trade_date"] <= last and row["pool_status"] == "STOCK_MEMBER":
                                    db.execute("INSERT INTO members(day,symbol) VALUES(?,?)", (row["trade_date"], row["symbol"]))
                        except sqlite3.IntegrityError as exc:
                            raise ValueError("成员证券日重复") from exc
                db.commit()
                present = {row[0] for row in db.execute("SELECT DISTINCT day FROM members")}
                missing_days = [day.isoformat() for day in sessions if day.isoformat() not in present]
                if missing_days:
                    raise ValueError("BLOCKED: 缺少预热逐日成员证据：" + ",".join(missing_days[:5]))
            bars_output = work / "bars.csv"
            inputs = ([source_paths["raw_bars"]] if warmup_date < start_date else []) + [source_paths["evaluation_bars"]]
            row_count = 0
            warmup_row_count = 0
            sources_by_symbol: dict[str, str] = {}
            symbols_seen: set[str] = set()
            warmup_last: dict[str, tuple[str, float]] = {}
            evaluation_first: dict[str, tuple[str, float]] = {}
            adjustment_states: dict[str, set[str]] = {}
            sink_path = bars_output if warmup_date < start_date else Path(os.devnull)
            with sink_path.open("w", encoding="utf-8", newline="") as out:
                writer = None
                header = None
                for path in inputs:
                    with path.open(encoding="utf-8", newline="") as f:
                        reader = csv.DictReader(f)
                        if not {"trade_date", "symbol"}.issubset(reader.fieldnames or []):
                            raise ValueError("行情缺少证券日字段")
                        if header is None:
                            header = reader.fieldnames
                            writer = csv.DictWriter(out, fieldnames=header, lineterminator="\n")
                            writer.writeheader()
                        elif reader.fieldnames != header:
                            raise ValueError("预热与评价行情字段不一致")
                        for row in reader:
                            day, symbol = row["trade_date"], row["symbol"]
                            provider = row.get("data_source", "").strip()
                            is_warmup_input = len(inputs) == 2 and path == inputs[0]
                            if is_warmup_input and not (warmup_start <= day < start):
                                continue
                            if not is_warmup_input and not (start <= day <= end):
                                raise ValueError("评价行情存在窗口外日期")
                            symbols_seen.add(symbol)
                            try:
                                adjusted = float(row.get("adjusted_close", ""))
                                adjustment_state = "valid" if math.isfinite(adjusted) and adjusted > 0 else "invalid"
                            except (TypeError, ValueError):
                                adjustment_state = "invalid"
                            adjustment_states.setdefault(symbol, set()).add(adjustment_state)
                            try:
                                close = float(row.get("close", ""))
                                boundary = warmup_last if is_warmup_input else evaluation_first
                                previous = boundary.get(symbol)
                                if math.isfinite(close) and (previous is None or (day > previous[0] if is_warmup_input else day < previous[0])):
                                    boundary[symbol] = (day, close)
                            except (TypeError, ValueError):
                                pass  # 分段质量检查负责报告无效价格。
                            if provider:
                                previous_provider = sources_by_symbol.setdefault(symbol, provider)
                                if previous_provider != provider:
                                    raise ValueError(f"BLOCKED: 同一证券混用多个行情来源：{symbol}")
                            try:
                                db.execute("INSERT INTO bars(day,symbol) VALUES(?,?)", (day, symbol))
                            except sqlite3.IntegrityError as exc:
                                raise ValueError(f"行情证券日重复：{day} {symbol}") from exc
                            if not compatibility_fixture:
                                updated = db.execute("UPDATE members SET seen=1 WHERE day=? AND symbol=?", (day, symbol))
                                if updated.rowcount != 1:
                                    raise ValueError(f"行情缺少对应成员：{day} {symbol}")
                            writer.writerow(row)
                            row_count += 1
                            if is_warmup_input:
                                warmup_row_count += 1
            if not row_count:
                raise ValueError("行情为空")
            if compatibility_fixture and row_count != review["scope"]["security_day_rows"]:
                raise ValueError("BLOCKED: 复核证券日行数不匹配")
            if not compatibility_fixture:
                # 审计已解释的 1:1 代码变更仍须与事件和新代码当日行情逐项吻合。
                from cehuan.data.security_identity import read_security_identity_events

                audit_identity_hash = audit.get("security_identity_events_sha256")
                missing_members = db.execute("SELECT day,symbol FROM members WHERE seen=0").fetchall()
                event_index = {}
                if missing_members and audit_identity_hash == source_hashes["identity_events"]:
                    events = read_security_identity_events(source_paths["identity_events"])
                    event_index = {(str(row.effective_date)[:10], row.old_symbol): row
                                   for row in events.itertuples(index=False)}
                for day, symbol in missing_members:
                    event = event_index.get((day, symbol))
                    explained = (day >= start and event is not None and audit_identity_hash == source_hashes["identity_events"]
                                 and float(event.share_ratio) == 1.0
                                 and db.execute("SELECT 1 FROM members WHERE day=? AND symbol=? AND seen=1",
                                                (day, event.new_symbol)).fetchone() is not None
                                 and db.execute("SELECT 1 FROM bars WHERE day=? AND symbol=?",
                                                (day, event.new_symbol)).fetchone() is not None)
                    if not explained:
                        raise ValueError(f"成员缺少行情：{day} {symbol}")
                verification = {}
                for phase, op, manifest_role in (("warmup", "<", "warmup_universe_manifest"),
                                                 ("evaluation", ">=", "universe_manifest")):
                    member_count = db.execute(f"SELECT COUNT(*) FROM members WHERE day {op} ?", (start,)).fetchone()[0]
                    bar_count = db.execute(f"SELECT COUNT(*) FROM bars WHERE day {op} ?", (start,)).fetchone()[0]
                    explained_count = sum(1 for day, _ in missing_members if (day < start) == (phase == "warmup"))
                    missing_count = db.execute(f"SELECT COUNT(*) FROM members WHERE seen=0 AND day {op} ?", (start,)).fetchone()[0]
                    unmatched_bars = db.execute(f"SELECT COUNT(*) FROM bars b LEFT JOIN members m ON m.day=b.day AND m.symbol=b.symbol "
                                                f"WHERE m.symbol IS NULL AND b.day {op} ?", (start,)).fetchone()[0]
                    phase_days = {day.isoformat() for day in sessions if (day < start_date) == (phase == "warmup")}
                    present_days = {row[0] for row in db.execute(f"SELECT DISTINCT day FROM members WHERE day {op} ?", (start,))}
                    verification[phase] = {"member_rows": member_count, "bar_rows": bar_count,
                        "explained_missing_rows": explained_count, "unresolved": missing_count - explained_count,
                        "checks": {"member_days_present": phase_days == present_days,
                                   "unique_keys": member_count == db.execute(f"SELECT COUNT(*) FROM (SELECT DISTINCT day,symbol FROM members WHERE day {op} ?)", (start,)).fetchone()[0],
                                   "bars_match_members": unmatched_bars == 0,
                                   "missing_members_explained": missing_count == explained_count},
                        "source_manifest_sha256": source_hashes.get(manifest_role)}
        finally:
            db.close()
        db_path.unlink()
        if warmup_date == start_date:
            # 小文件独立复制；大文件只引用冻结来源，避免可写硬链接修改源文件。
            if source_paths["evaluation_bars"].stat().st_size <= 16 * 1024 * 1024:
                shutil.copyfile(source_paths["evaluation_bars"], bars_output)
                if sha256_file(bars_output) != source_hashes["evaluation_bars"]:
                    raise ValueError("BLOCKED: 复制的行情哈希不一致")
            else:
                bars_output = source_paths["evaluation_bars"]
        phase = work / "bar_phase.csv"
        with phase.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(["trade_date", "phase"])
            writer.writerows((day.isoformat(), "WARMUP" if day < start_date else "EVALUATION") for day in sessions)
        for key, path in source_paths.items():
            if sha256_file(path) != source_hashes[key]:
                raise ValueError(f"构建期间来源文件哈希变化：{key}")
        roles = {"calendar": source_paths["calendar"], "identity_events": source_paths["identity_events"],
                 "corporate_actions": source_paths["corporate_actions"], "bar_phase": phase, "bars": bars_output}
        for key in ("evaluation_bars", "membership", "warmup_membership", "market_rules", "fees", "audit_quality", "raw_bars", "fixture_evidence", "bars_manifest", "universe_manifest", "warmup_universe_manifest"):
            if key in source_paths:
                roles[key] = source_paths[key]
        entries = {role: {"path": path.name if path.parent == work else str(path), "sha256": sha256_file(path)}
                   for role, path in roles.items()}
        if compatibility_fixture:
            for role in ("identity_events", "corporate_actions", "market_rules", "fees",
                         "evaluation_bars", "calendar", "fixture_evidence"):
                entries[role].pop("snapshot_id", None)
                entries[role]["source"] = {"kind": "review_package",
                    "package_id": source_paths["fixture_evidence"].parent.name,
                    "source_manifest_path": str(source_paths["fixture_evidence"]),
                    "manifest_sha256": source_hashes["fixture_evidence"],
                    "review_run_id": review["run"]["run_id"]}
        if not compatibility_fixture:
            for manifest_role, meta in (("bars_manifest", bars_meta), ("universe_manifest", universe_meta)):
                entries[manifest_role].pop("snapshot_id", None)
                entries[manifest_role]["source"] = {"kind": "snapshot", "snapshot_id": meta["snapshot_id"],
                    "manifest_path": str(source_paths[manifest_role]), "manifest_sha256": source_hashes[manifest_role]}
            if "warmup_universe_manifest" in entries:
                entries["warmup_universe_manifest"].pop("snapshot_id", None)
                entries["warmup_universe_manifest"]["source"] = {"kind": "snapshot", "snapshot_id": warmup_meta["snapshot_id"],
                    "manifest_path": str(source_paths["warmup_universe_manifest"]),
                    "manifest_sha256": source_hashes["warmup_universe_manifest"]}
            for role in ("identity_events", "corporate_actions", "market_rules", "fees"):
                if role in entries:
                    entries[role].pop("snapshot_id", None)
                    entries[role]["source"] = repository_file_source(source_paths[role], source_hashes[role])
            for role in ("evaluation_bars", "audit_quality"):
                entries[role].pop("snapshot_id", None)
                entries[role]["source"] = {"kind": "audit_artifact", "audit_path": str(source_paths["audit_quality"]),
                    "audit_sha256": source_hashes["audit_quality"], "bars_manifest_path": str(source_paths["bars_manifest"]),
                    "bars_manifest_sha256": source_hashes["bars_manifest"],
                    "universe_manifest_path": str(source_paths["universe_manifest"]),
                    "universe_manifest_sha256": source_hashes["universe_manifest"]}
            for role, meta, manifest_role, file_name in (("membership", universe_meta, "universe_manifest", "securities_by_date.csv"),
                                               ("raw_bars", bars_meta, "bars_manifest", "bars.csv"),
                                               ("calendar", bars_meta, "bars_manifest", "trading_calendar.csv")):
                if role in entries:
                    entries[role].update({"snapshot_id": meta["snapshot_id"],
                                          "source_snapshot_id": meta["snapshot_id"],
                                          "source_manifest_sha256": source_hashes[manifest_role],
                                          "source": {"kind": "snapshot", "snapshot_id": meta["snapshot_id"],
                                              "manifest_path": str(source_paths[manifest_role]),
                                              "manifest_sha256": source_hashes[manifest_role], "file_name": file_name}})
            if "warmup_membership" in entries:
                entries["warmup_membership"].update({"snapshot_id": warmup_meta["snapshot_id"],
                    "source_snapshot_id": warmup_meta["snapshot_id"],
                    "source_manifest_sha256": source_hashes["warmup_universe_manifest"],
                    "source": {"kind": "snapshot", "snapshot_id": warmup_meta["snapshot_id"],
                        "manifest_path": str(source_paths["warmup_universe_manifest"]),
                        "manifest_sha256": source_hashes["warmup_universe_manifest"], "file_name": "securities_by_date.csv"}})
        if compatibility_fixture:
            # 夹具检查真实行情结构；不把不适用的成员证据标为 VERIFIED。
            import pandas as pd
            from cehuan.data.canonical import read_bars
            from cehuan.data.market_rules import attach_market_rule_schedule
            from cehuan.data.quality import check_data_quality

            fixture_bars = read_bars(source_paths["evaluation_bars"])
            if "market_rules" in source_paths:
                rule_frame = pd.read_csv(source_paths["market_rules"], dtype=str, keep_default_na=False)
                fixture_bars = attach_market_rule_schedule(fixture_bars, rule_frame)
            quality = check_data_quality(fixture_bars)
        else:
            quality = dict(audit)
            if warmup_date < start_date:
                # 只载入预热行；评价段复用已绑定散列的审计，避免三年全量读入。
                import pandas as pd
                from cehuan.data.quality import check_data_quality

                warmup_rows = pd.read_csv(bars_output, nrows=warmup_row_count)
                warmup_quality = check_data_quality(warmup_rows)
                if not warmup_quality.get("healthy"):
                    raise ValueError("预热行情质量检查未通过：" + "; ".join(warmup_quality.get("errors", [])))
                quality["warnings"] = sorted(set(quality.get("warnings", [])) | set(warmup_quality.get("warnings", [])))
                quality["warmup_quality"] = warmup_quality
                cross_changes = sum(1 for symbol in warmup_last.keys() & evaluation_first.keys()
                                    if warmup_last[symbol][1] > 0
                                    and abs(evaluation_first[symbol][1] / warmup_last[symbol][1] - 1) > 0.5)
                if cross_changes:
                    quality["warnings"].append(f"预热边界有 {cross_changes} 个证券的单日原始收盘价变化超过 50%；请核对复权、公司行动和源数据")
                mixed_adjustments = sorted(symbol for symbol, states in adjustment_states.items() if len(states) > 1)
                if mixed_adjustments:
                    quality["warnings"].append("部分证券跨预热边界的后复权价格不完整，信号须核对：" + ",".join(mixed_adjustments[:10]))
        quality["row_count"] = row_count
        quality["symbol_count"] = len(symbols_seen)
        if not quality.get("healthy"):
            raise ValueError("dataset 行情质量检查未通过")
        if not compatibility_fixture:
            quality["membership_verification"] = verification
        quality.update({"data_sha256": entries["bars"]["sha256"],
                   **{f"{phase}_membership_status": ("NOT_APPLICABLE" if compatibility_fixture or (phase == "warmup" and warmup_date == start_date) else
                       "VERIFIED" if verification[phase]["unresolved"] == 0 and all(verification[phase]["checks"].values()) else "BLOCKED")
                      for phase in ("warmup", "evaluation")},
                   **{f"{key}_sha256": entries[key]["sha256"] for key in ("calendar", "bar_phase", "identity_events")}})
        if "membership" in entries:
            quality["membership_sha256"] = entries["membership"]["sha256"]
        quality_path = work / "quality.json"
        quality_path.write_text(json.dumps(quality, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        entries["quality"] = {"path": "quality.json", "sha256": sha256_file(quality_path)}
        for role in ("market_rules", "fees"):
            if role not in entries:
                entries[role] = {"source": {"kind": "not_provided", "reason": "未提供来源文件"}}
        code_dir = Path(__file__).resolve().parent
        code_commit = subprocess.run(["git", "-C", str(code_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        generator_dirty = bool(subprocess.run(["git", "-C", str(code_dir), "status", "--porcelain", "--", str(Path(__file__).resolve())],
                                              check=True, capture_output=True, text=True).stdout.strip())
        for role, parents in (("bars", ["evaluation_bars"] + (["raw_bars"] if "raw_bars" in entries else [])),
                              ("bar_phase", ["calendar"]),
                              ("quality", ["bars", "bar_phase", "calendar", "identity_events"]
                               + (["audit_quality"] if "audit_quality" in entries and not compatibility_fixture else [])
                               + [parent for parent in ("membership", "warmup_membership", "market_rules")
                                  if parent in entries and "sha256" in entries[parent]])):
            entries[role].pop("snapshot_id", None)
            entries[role]["source"] = {"kind": "derived", "generator": "cehuan.data.dataset_builder.build_dataset",
                "code_commit": code_commit, "generator_sha256": sha256_file(Path(__file__)),
                "generator_dirty": generator_dirty,
                "parents": {parent: entries[parent]["sha256"] for parent in parents}}
        manifest: dict[str, Any] = {"schema_version": 2, "purpose": "COMPATIBILITY_FIXTURE" if compatibility_fixture else "RESEARCH",
             "window": {"warmup_start": warmup_start, "start": start, "end": end}, "files": entries,
             "not_provided": {key: "NOT_PROVIDED" for key in ("market_rules", "fees") if entries[key]["source"]["kind"] == "not_provided"},
             "fixture_event_evidence": "bounded_window_reviewed_zero_rows" if compatibility_fixture else "NOT_APPLICABLE"}
        manifest["dataset_id"] = dataset_id_from_manifest(manifest)
        (work / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        load_research_dataset(work)
        _publish_noreplace(work, output)
    return output
