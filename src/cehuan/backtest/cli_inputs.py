"""回测 CLI 的参数准入、输入读取与引擎输入组装。

本模块把命令行输入按三个责任阶段准备好：先检查运行模式契约并重建正式基线
readiness，再读取来源文件，最后验证并组装引擎可消费的输入。运行后的哈希复核
也由准备结果持有；实验产物仍交给 ``backtest.artifacts`` 发布。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from cehuan.accounting.snapshot_io import read_ledger_snapshot
from cehuan.backtest.checkpoint import read_backtest_checkpoint
from cehuan.config import load_config
from cehuan.data.accounting_event_csv import AccountingEventBundle, read_accounting_event_csv
from cehuan.data.canonical import read_bars
from cehuan.data.corporate_actions import DEFAULT_CORPORATE_ACTIONS, read_corporate_actions
from cehuan.data.security_identity import read_security_identity_events, sha256_file
from cehuan.data.security_master import apply_security_master
from cehuan.data.universe_snapshot import filter_bars_to_point_in_time_universe
from cehuan.research.baseline_readiness import readiness_input_hashes


@dataclass(frozen=True)
class InputFile:
    """实际输入文件及其字节摘要；未提供来源时使用 None。"""

    path: Path
    sha256: str


@dataclass(frozen=True)
class Dataset:
    """记录本次行情、资格和账务来源；不将缺失来源描述为已验证。"""

    bars: InputFile
    universe: InputFile | None
    quality: InputFile | None
    calendar: InputFile | None
    identity_events: InputFile | None
    corporate_actions: InputFile | None
    market_rules: InputFile | None
    fees: InputFile | None
    eligibility_source: str


@dataclass(frozen=True)
class StudySpec:
    """冻结评价日期及研究描述；诊断模式此批尚不应用窗口裁剪。"""

    hypothesis_id: str
    warmup_start: date
    start: date
    end: date
    primary_metric: str = "NOT_PROVIDED"
    criterion: str = "NOT_PROVIDED"

    def __post_init__(self) -> None:
        if not self.warmup_start <= self.start <= self.end:
            raise ValueError("评价窗口必须满足 warmup_start <= start <= end")


@dataclass
class FormalReadinessInputs:
    """正式模式复算 readiness 所需的报告、哈希和文件路径。

    实例只在 ``--formal`` 下生成。日期窗口及所有 readiness 输入路径与
    ``run_backtest`` 的二次审计上下文保持一致；报告未就绪时由引擎保留原阻断。
    """

    report: dict[str, Any] | None = None
    expected_hashes: dict[str, str] | None = None
    context: dict[str, Path] | None = None
    evaluation_start: str | None = None
    evaluation_end: str | None = None


@dataclass
class BacktestAccountingInputs:
    """先于正式 readiness 门控读取的身份、公司行动及续跑输入。

    旧 CLI 的顺序是在正式基线参数校验前读取这些基础账务来源；保留该顺序可
    维持文件缺失时的错误优先级。对象只承载读取结果，不代表适用性已经核验。
    """

    identity_path: Path | None
    identity_events: pd.DataFrame | None
    corporate_actions_path: Path
    corporate_actions: pd.DataFrame
    accounting_event_path: Path | None
    accounting_event_bundle: AccountingEventBundle | None
    opening_snapshot_path: Path | None
    opening_snapshot_sha256: str | None
    opening_snapshot: Any | None
    checkpoint_path: Path | None
    checkpoint_sha256: str | None
    checkpoint: Any | None
    trading_calendar_path: Path | None
    trading_calendar_sha256: str | None
    trading_calendar: pd.DataFrame | None


@dataclass
class BacktestInputFiles:
    """从命令行路径读取的原始输入及其文件位置。

    本对象尚不代表输入通过质量或点时对账；这些语义检查在
    ``assemble_backtest_inputs`` 中完成。
    """

    bars_path: Path
    bars: pd.DataFrame
    source_data_sha256: str
    prevalidated_quality: dict[str, Any] | None
    mutate_input: bool
    identity_path: Path | None
    identity_events: pd.DataFrame | None
    corporate_actions_path: Path
    corporate_actions: pd.DataFrame
    accounting_event_path: Path | None
    accounting_event_bundle: AccountingEventBundle | None
    opening_snapshot_path: Path | None
    opening_snapshot_sha256: str | None
    opening_snapshot: Any | None
    checkpoint_path: Path | None
    checkpoint_sha256: str | None
    checkpoint: Any | None
    trading_calendar_path: Path | None
    trading_calendar_sha256: str | None
    trading_calendar: pd.DataFrame | None
    benchmark: pd.DataFrame | None
    market_rules_path: Path | None
    market_rules_sha256: str | None
    market_rules: pd.DataFrame | None
    fees_path: Path | None
    fees_sha256: str | None
    fees: pd.DataFrame | None
    universe_path: Path | None
    membership: pd.DataFrame | None
    security_master_path: Path | None
    security_master: pd.DataFrame | None


@dataclass
class PreparedBacktestInputs:
    """已完成文件读取、质量核验和诊断输入装配的引擎输入。

    ``engine_kwargs`` 是保持 ``run_backtest`` 公共签名的参数映射。
    ``verify_after_run`` 在发布前再次检查运行期间受保护文件，发现变化时阻止
    产物发布；``artifact_inputs`` 供既有产物发布器复制本次实际输入。
    """

    dataset: Dataset
    study: StudySpec
    bars: pd.DataFrame
    engine_kwargs: dict[str, Any]
    bars_path: Path
    source_data_sha256: str
    tracked_hashes: dict[str, tuple[Path, str]]
    accounting_event_path: Path | None
    accounting_event_bundle: AccountingEventBundle | None
    opening_snapshot_path: Path | None
    checkpoint_path: Path | None
    trading_calendar_path: Path | None
    market_rules_path: Path | None
    fees_path: Path | None
    universe_summary: dict[str, Any] | None
    universe_discrepancies: pd.DataFrame | None
    market_rules_path_sha256: str | None
    fees_path_sha256: str | None

    def run(self, cash: float, config: dict[str, Any]) -> dict[str, Any]:
        """把集中组装的输入交给兼容引擎，保留其现有调用语义。"""
        from cehuan.backtest.engine import run_backtest

        return run_backtest(self.bars, cash, config, **self.engine_kwargs)

    @property
    def artifact_inputs(self) -> dict[str, Path | None]:
        """返回产物发布器应复制的输入文件；不复制未实际提供的可选输入。"""
        return {
            "accounting_events.csv": self.accounting_event_path,
            "accounting_opening_snapshot.json": self.opening_snapshot_path,
            "backtest_opening_checkpoint.json": self.checkpoint_path,
            "trading_calendar.csv": self.trading_calendar_path,
            "market_rule_schedule.csv": self.market_rules_path,
            "fee_schedule.csv": self.fees_path,
        }

    def verify_after_run(self, result: dict[str, Any]) -> None:
        """复核输入哈希并把已核验文件摘要写入结果指标。

        任何受跟踪文件在回测期间变化都会抛出与既有 CLI 相同的 ``ValueError``，
        从而不发布结果。此处只复核原有 CLI 追踪的文件集合。
        """
        error_messages = {
            "bars": "回测期间当前窗口行情文件发生变化；本次实验结果不予保存",
            "opening_snapshot": "回测期间期初账本快照文件发生变化；本次实验结果不予保存",
            "checkpoint": "回测期间 backtest checkpoint 文件发生变化；本次实验结果不予保存",
            "calendar": "回测期间交易日历文件发生变化；本次实验结果不予保存",
            "accounting_events": "回测期间公司行动事件 CSV 发生变化；本次实验结果不予保存",
            "market_rules": "回测期间市场规则文件发生变化；本次实验结果不予保存",
            "fees": "回测期间费率文件发生变化；本次实验结果不予保存",
        }
        for key, (path, expected) in self.tracked_hashes.items():
            if sha256_file(path) != expected:
                raise ValueError(error_messages[key])
        checkpoint = self.engine_kwargs.get("backtest_checkpoint")
        if (
            checkpoint is not None
            and checkpoint.source_data_path
            and sha256_file(checkpoint.source_data_path) != checkpoint.last_window_data_sha256
        ):
            raise ValueError("checkpoint 绑定的历史行情文件在回测期间发生变化；本次实验结果不予保存")
        metrics = result["metrics"]
        if self.opening_snapshot_path is not None:
            metrics["accounting_opening_snapshot_file_sha256"] = self.tracked_hashes["opening_snapshot"][1]
        if self.checkpoint_path is not None:
            metrics["backtest_checkpoint_input_file_sha256"] = self.tracked_hashes["checkpoint"][1]
        if self.trading_calendar_path is not None:
            metrics["trading_calendar_input_sha256"] = self.tracked_hashes["calendar"][1]
        if self.accounting_event_bundle is not None:
            bundle = self.accounting_event_bundle
            audit = bundle.source_audit
            metrics["accounting_event_csv_sha256"] = bundle.source_csv_sha256
            metrics["accounting_event_count"] = len(bundle.events)
            metrics["accounting_event_evidence"] = {
                "formal_evidence_declaration_complete": bundle.formal_evidence_declaration_complete,
                "review_basis_counts": {str(k): int(v) for k, v in audit["review_basis"].value_counts().items()},
                "time_evidence_basis_counts": {
                    str(k): int(v) for k, v in audit["time_evidence_basis"].value_counts().items()
                },
                "formal_evidence_blocked_event_ids": audit.loc[
                    ~audit["formal_evidence_declaration_complete"].astype(bool), "event_id"
                ].astype(str).tolist(),
            }
        if self.universe_summary is not None:
            metrics["point_in_time_universe_audit"] = self.universe_summary
        if self.market_rules_path_sha256 is not None and self.fees_path_sha256 is not None:
            metrics["market_rule_schedule_input_sha256"] = self.market_rules_path_sha256
            metrics["fee_schedule_input_sha256"] = self.fees_path_sha256


def _repo_path(value: str | Path, repo_root: Path) -> Path:
    """解析命令行路径；相对路径按原 CLI 语义相对仓库根目录。"""
    path = Path(value).expanduser()
    return (path if path.is_absolute() else repo_root / path).resolve()


def read_backtest_accounting_inputs(args: Any, config: Mapping[str, Any], repo_root: Path) -> BacktestAccountingInputs:
    """读取旧 CLI 在正式准入检查前解析的证券身份和账务输入。"""
    identity_value = args.identity_events or config.get("data", {}).get("security_identity_events_file")
    identity_path = _repo_path(identity_value, repo_root) if identity_value else None
    identity_events = read_security_identity_events(identity_path) if identity_path else None
    corporate_actions_path = _repo_path(args.corporate_actions or DEFAULT_CORPORATE_ACTIONS, repo_root)
    corporate_actions = read_corporate_actions(corporate_actions_path)

    accounting_event_path = _repo_path(args.accounting_events, repo_root) if args.accounting_events else None
    accounting_bundle = read_accounting_event_csv(accounting_event_path) if accounting_event_path else None
    opening_path = _repo_path(args.accounting_opening_snapshot, repo_root) if args.accounting_opening_snapshot else None
    opening_hash = sha256_file(opening_path) if opening_path else None
    opening_snapshot = read_ledger_snapshot(opening_path) if opening_path else None
    checkpoint_path = _repo_path(args.backtest_checkpoint, repo_root) if args.backtest_checkpoint else None
    checkpoint_hash = sha256_file(checkpoint_path) if checkpoint_path else None
    checkpoint = read_backtest_checkpoint(checkpoint_path) if checkpoint_path else None
    calendar_path = _repo_path(args.trading_calendar, repo_root) if args.trading_calendar else None
    calendar_hash = sha256_file(calendar_path) if calendar_path else None
    calendar = pd.read_csv(calendar_path, dtype=str, keep_default_na=False) if calendar_path else None
    return BacktestAccountingInputs(
        identity_path=identity_path, identity_events=identity_events,
        corporate_actions_path=corporate_actions_path, corporate_actions=corporate_actions,
        accounting_event_path=accounting_event_path, accounting_event_bundle=accounting_bundle,
        opening_snapshot_path=opening_path, opening_snapshot_sha256=opening_hash,
        opening_snapshot=opening_snapshot,
        checkpoint_path=checkpoint_path, checkpoint_sha256=checkpoint_hash, checkpoint=checkpoint,
        trading_calendar_path=calendar_path, trading_calendar_sha256=calendar_hash,
        trading_calendar=calendar,
    )


def validate_backtest_mode(args: Any) -> None:
    """检查正式/诊断模式与可选输入之间的使用契约，不读取文件。"""
    if args.formal and args.diagnostic:
        raise ValueError("--formal 与 --diagnostic 不能同时使用")
    if args.formal and args.universe:
        raise ValueError(
            "正式模式不接受 --universe；请先运行 universe-audit，并将其过滤后的 point_in_time_bars.csv "
            "与对应 --prevalidated-quality 一起传入"
        )
    if (args.universe or args.prevalidated_quality) and not (args.formal or args.diagnostic):
        raise ValueError("点时股票池/预验证行情必须显式选择 --formal 或 --diagnostic")
    if args.accounting_mode != "legacy" and not args.diagnostic:
        raise ValueError("ledger 账务模式仅供非正式研究，请显式附加 --diagnostic")
    if args.accounting_events and (args.formal or not args.diagnostic or args.accounting_mode != "ledger_v2"):
        raise ValueError("--accounting-events 仅支持 --diagnostic --accounting-mode ledger_v2，不能用于正式基线")
    if args.accounting_opening_snapshot and (
        args.formal or not args.diagnostic or args.accounting_mode != "ledger_v2"
    ):
        raise ValueError(
            "--accounting-opening-snapshot 仅支持 --diagnostic --accounting-mode ledger_v2，不能用于正式基线"
        )
    if args.backtest_checkpoint and (args.formal or not args.diagnostic or args.accounting_mode != "ledger_v2"):
        raise ValueError("--backtest-checkpoint 仅支持 --diagnostic --accounting-mode ledger_v2")
    if args.backtest_checkpoint and args.accounting_opening_snapshot:
        raise ValueError("完整策略 checkpoint 已包含账本快照，不能同时传 --accounting-opening-snapshot")
    if args.trading_calendar and (args.formal or not args.diagnostic or args.accounting_mode != "ledger_v2"):
        raise ValueError("--trading-calendar checkpoint 模式仅支持 --diagnostic --accounting-mode ledger_v2")
    if args.backtest_checkpoint and not args.trading_calendar:
        raise ValueError("--backtest-checkpoint 必须同时提供 --trading-calendar")
    if not args.formal and bool(args.market_rules) != bool(args.fees):
        raise ValueError("研究诊断的 --market-rules 与 --fees 必须成对提供")
    if not args.formal and (args.market_rules or args.fees) and not args.diagnostic:
        raise ValueError("有效日期规则/费率只允许用于显式 --diagnostic 研究")
    if not args.formal and (args.market_rules or args.fees) and args.accounting_mode != "ledger_v2":
        raise ValueError("研究诊断使用有效日期规则/费率时必须设置 --accounting-mode ledger_v2")
    if not args.formal and args.readiness:
        raise ValueError("--readiness 只能与 --formal 一起使用")


def rebuild_formal_readiness(
    args: Any, config: Mapping[str, Any], repo_root: Path, identity_path: Path | None,
) -> FormalReadinessInputs:
    """以实际 CLI 文件重新计算 readiness 输入哈希和评价窗口上下文。"""
    if not args.formal:
        return FormalReadinessInputs()
    evaluation_start, evaluation_end = args.evaluation_start, args.evaluation_end
    required = {
        "--readiness": args.readiness,
        "--readiness-universe": args.readiness_universe,
        "--out-date-evidence": args.out_date_evidence,
        "--unknown-type-review": args.unknown_type_review,
        "--unknown-type-bars": args.unknown_type_bars,
        "--corporate-actions": args.corporate_actions,
        "--corporate-action-coverage": args.corporate_action_coverage,
        "--market-rules": args.market_rules,
        "--fees": args.fees,
        "--benchmark-data": args.benchmark_data,
        "--evaluation-start": evaluation_start,
        "--evaluation-end": evaluation_end,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise ValueError("正式基线缺少参数：" + ", ".join(missing))
    if not args.prevalidated_quality:
        raise ValueError(
            "正式基线必须提供 --prevalidated-quality，且 --data 必须是同次 universe-audit 生成的过滤行情"
        )
    if not identity_path:
        raise ValueError("正式基线必须提供证券身份事件表")

    def formal_path(value: str) -> Path:
        return _repo_path(value, repo_root)

    quality_path = formal_path(args.prevalidated_quality)
    if args.readiness_quality and sha256_file(quality_path) != sha256_file(formal_path(args.readiness_quality)):
        raise ValueError("--readiness-quality 必须与 --prevalidated-quality 指向内容相同的点时质量报告")
    unknown_review = formal_path(args.unknown_type_review)
    paths = {
        "data": formal_path(args.data),
        "point_in_time_quality": quality_path,
        "universe": formal_path(args.readiness_universe),
        "identity_events": identity_path,
        "out_date_evidence": formal_path(args.out_date_evidence),
        "unknown_type_review": unknown_review,
        "unknown_type_summary": (
            formal_path(args.unknown_type_summary) if args.unknown_type_summary
            else unknown_review.with_suffix(unknown_review.suffix + ".summary.json")
        ),
        "unknown_type_bars": formal_path(args.unknown_type_bars),
        "corporate_actions": formal_path(args.corporate_actions),
        "corporate_action_coverage": formal_path(args.corporate_action_coverage),
        "market_rules": formal_path(args.market_rules),
        "fees": formal_path(args.fees),
        "benchmark": formal_path(args.benchmark_data),
        "config": formal_path(args.config) if args.config else repo_root / "configs" / "default.toml",
    }
    if not paths["universe"].is_dir():
        raise ValueError("--readiness-universe 必须是完整股票池快照目录")
    readiness_report_path = formal_path(args.readiness)
    return FormalReadinessInputs(
        report=json.loads(readiness_report_path.read_text(encoding="utf-8")),
        expected_hashes=readiness_input_hashes(**paths),
        context=paths,
        evaluation_start=evaluation_start,
        evaluation_end=evaluation_end,
    )


def read_backtest_input_files(
    args: Any, repo_root: Path, accounting: BacktestAccountingInputs,
) -> BacktestInputFiles:
    """按来源路径读取冻结输入；本阶段不应用市场或选股语义转换。"""
    quality_argument = args.prevalidated_quality or (args.readiness_quality if args.formal else None)
    mutate_input = False
    quality = None
    if quality_argument:
        if args.prevalidated_quality and (args.universe or args.security_master):
            raise ValueError("--prevalidated-quality 仅用于已完成点时股票池过滤与证券主数据校验的规范 CSV")
        quality_path = _repo_path(quality_argument, repo_root)
        quality = json.loads(quality_path.read_text(encoding="utf-8"))
        if not quality.get("healthy"):
            raise ValueError("提供的预验证质量报告未通过")
        bars_path = _repo_path(args.data, repo_root)
        bars = read_bars(bars_path, compact=True)
        source_hash = sha256_file(bars_path)
        if quality.get("data_sha256") != source_hash:
            raise ValueError("预验证报告与 --data 文件 SHA-256 不一致；请对该点时行情重新运行 universe-audit")
        mutate_input = True
    else:
        bars_path = _repo_path(args.data, repo_root)
        bars = read_bars(bars_path)
        source_hash = sha256_file(bars_path)

    benchmark = read_bars(_repo_path(args.benchmark_data, repo_root)) if args.benchmark_data else None
    universe_path = None
    membership = None
    if args.universe:
        universe_path = _repo_path(args.universe, repo_root)
        if universe_path.is_dir():
            universe_path = universe_path / "securities_by_date.csv"
        membership = pd.read_csv(universe_path, dtype=str, keep_default_na=False)
    security_master_path = _repo_path(args.security_master, repo_root) if args.security_master else None
    security_master = pd.read_csv(security_master_path) if security_master_path else None

    market_rules_path = _repo_path(args.market_rules, repo_root) if args.market_rules and not args.formal else None
    fees_path = _repo_path(args.fees, repo_root) if args.fees and not args.formal else None
    market_rules_hash = sha256_file(market_rules_path) if market_rules_path else None
    fees_hash = sha256_file(fees_path) if fees_path else None
    market_rules = (
        pd.read_csv(market_rules_path, dtype=str, keep_default_na=False) if market_rules_path else None
    )
    fees = pd.read_csv(fees_path, dtype=str, keep_default_na=False) if fees_path else None
    return BacktestInputFiles(
        bars_path=bars_path, bars=bars, source_data_sha256=source_hash,
        prevalidated_quality=quality, mutate_input=mutate_input,
        identity_path=accounting.identity_path, identity_events=accounting.identity_events,
        corporate_actions_path=accounting.corporate_actions_path,
        corporate_actions=accounting.corporate_actions,
        accounting_event_path=accounting.accounting_event_path,
        accounting_event_bundle=accounting.accounting_event_bundle,
        opening_snapshot_path=accounting.opening_snapshot_path,
        opening_snapshot_sha256=accounting.opening_snapshot_sha256,
        opening_snapshot=accounting.opening_snapshot,
        checkpoint_path=accounting.checkpoint_path, checkpoint_sha256=accounting.checkpoint_sha256,
        checkpoint=accounting.checkpoint,
        trading_calendar_path=accounting.trading_calendar_path,
        trading_calendar_sha256=accounting.trading_calendar_sha256,
        trading_calendar=accounting.trading_calendar, benchmark=benchmark,
        market_rules_path=market_rules_path, market_rules_sha256=market_rules_hash, market_rules=market_rules,
        fees_path=fees_path, fees_sha256=fees_hash, fees=fees,
        universe_path=universe_path, membership=membership,
        security_master_path=security_master_path, security_master=security_master,
    )


def assemble_backtest_inputs(
    args: Any, raw: BacktestInputFiles, formal: FormalReadinessInputs, repo_root: Path,
) -> PreparedBacktestInputs:
    """执行质量与股票池语义校验，组装回测引擎参数及发布所需输入。"""
    bars = raw.bars
    universe_summary = None
    universe_discrepancies = None
    if raw.membership is not None:
        bars, universe_summary, universe_discrepancies = filter_bars_to_point_in_time_universe(
            bars, raw.membership, security_identity_events=raw.identity_events,
        )
        reconciliation = universe_summary["reconciliation_quality"]
        if not reconciliation["healthy"]:
            raise ValueError(
                "点时股票池对账未通过，不能把该结果作为正式基线："
                + "; ".join(reconciliation["errors"])
                + "；请先运行 universe-audit 并核对逐条差异"
            )
        if bars.empty:
            raise ValueError("每日股票池与行情没有交集，无法回测")
    if raw.security_master is not None:
        bars = apply_security_master(bars, raw.security_master)

    def source(path: Path | None, known_hash: str | None = None) -> InputFile | None:
        """记录真实提供的文件；未提供的来源保持未知。"""
        if path is None:
            return None
        return InputFile(path=path, sha256=known_hash or sha256_file(path))

    quality_argument = args.prevalidated_quality or (args.readiness_quality if args.formal else None)
    quality_path = _repo_path(quality_argument, repo_root) if quality_argument else None
    dataset = Dataset(
        bars=InputFile(raw.bars_path, raw.source_data_sha256),
        universe=source(raw.universe_path), quality=source(quality_path),
        calendar=source(raw.trading_calendar_path, raw.trading_calendar_sha256),
        identity_events=source(raw.identity_path), corporate_actions=source(raw.corporate_actions_path),
        market_rules=source(raw.market_rules_path or (formal.context or {}).get("market_rules"),
                            raw.market_rules_sha256),
        fees=source(raw.fees_path or (formal.context or {}).get("fees"), raw.fees_sha256),
        eligibility_source=("runtime_universe_filter" if raw.membership is not None else
                            "prevalidated_quality" if raw.prevalidated_quality is not None else
                            "unverified_input"),
    )
    # 参数缺失时登记实际输入范围，不向诊断引擎注入新的评价窗口。
    if bars.empty:
        raise ValueError("行情为空，无法确定评价窗口")
    warmup_start = pd.Timestamp(bars["trade_date"].min()).date()
    data_end = pd.Timestamp(bars["trade_date"].max()).date()
    try:
        start = date.fromisoformat(args.evaluation_start) if args.evaluation_start else warmup_start
        end = date.fromisoformat(args.evaluation_end) if args.evaluation_end else data_end
    except ValueError as exc:
        raise ValueError("评价窗口日期必须为 YYYY-MM-DD") from exc
    study = StudySpec(hypothesis_id="NOT_PROVIDED", warmup_start=warmup_start, start=start, end=end)
    event_bundle = raw.accounting_event_bundle
    return PreparedBacktestInputs(
        dataset=dataset, study=study,
        bars=bars,
        engine_kwargs={
            "benchmark_frame": raw.benchmark,
            "prevalidated_quality": raw.prevalidated_quality,
            "source_data_sha256": raw.source_data_sha256,
            "security_identity_events": raw.identity_events,
            "corporate_actions": raw.corporate_actions,
            "mutate_input": raw.mutate_input,
            "formal": args.formal,
            "readiness_report": formal.report,
            "readiness_input_hashes": formal.expected_hashes,
            "evaluation_start": formal.evaluation_start,
            "evaluation_end": formal.evaluation_end,
            "readiness_context": formal.context,
            "accounting_mode": args.accounting_mode,
            "market_rule_schedule": raw.market_rules,
            "fee_schedule": raw.fees,
            "accounting_events": event_bundle.events if event_bundle else None,
            "dividend_tax_cny_by_event": event_bundle.dividend_tax_cny_by_event if event_bundle else None,
            "dividend_tax_treatment_by_event": event_bundle.dividend_tax_treatment_by_event if event_bundle else None,
            "dividend_payment_withholding_per_share_cny_by_event": (
                event_bundle.dividend_payment_withholding_per_share_cny_by_event if event_bundle else None
            ),
            "rights_offering_decisions_by_event": event_bundle.rights_offering_decisions_by_event
            if event_bundle else None,
            "opening_accounting_snapshot": raw.opening_snapshot,
            "backtest_checkpoint": raw.checkpoint,
            "trading_calendar": raw.trading_calendar,
            "source_data_path": raw.bars_path,
        },
        bars_path=raw.bars_path, source_data_sha256=raw.source_data_sha256,
        tracked_hashes={
            **{"bars": (raw.bars_path, raw.source_data_sha256)},
            **({"opening_snapshot": (raw.opening_snapshot_path, raw.opening_snapshot_sha256)}
               if raw.opening_snapshot_path else {}),
            **({"checkpoint": (raw.checkpoint_path, raw.checkpoint_sha256)} if raw.checkpoint_path else {}),
            **({"calendar": (raw.trading_calendar_path, raw.trading_calendar_sha256)}
               if raw.trading_calendar_path else {}),
            **({"accounting_events": (raw.accounting_event_path, event_bundle.source_csv_sha256)}
               if event_bundle and raw.accounting_event_path else {}),
            **({"market_rules": (raw.market_rules_path, raw.market_rules_sha256)} if raw.market_rules_path else {}),
            **({"fees": (raw.fees_path, raw.fees_sha256)} if raw.fees_path else {}),
        },
        accounting_event_path=raw.accounting_event_path,
        accounting_event_bundle=event_bundle,
        opening_snapshot_path=raw.opening_snapshot_path, checkpoint_path=raw.checkpoint_path,
        trading_calendar_path=raw.trading_calendar_path,
        market_rules_path=raw.market_rules_path, fees_path=raw.fees_path,
        universe_summary=universe_summary, universe_discrepancies=universe_discrepancies,
        market_rules_path_sha256=raw.market_rules_sha256, fees_path_sha256=raw.fees_sha256,
    )


def prepare_backtest_inputs(args: Any, config: Mapping[str, Any], repo_root: Path) -> PreparedBacktestInputs:
    """按准入、文件读取、语义组装顺序准备一次回测的全部引擎输入。"""
    validate_backtest_mode(args)
    accounting = read_backtest_accounting_inputs(args, config, repo_root)
    formal = rebuild_formal_readiness(args, config, repo_root, accounting.identity_path)
    raw = read_backtest_input_files(args, repo_root, accounting)
    return assemble_backtest_inputs(args, raw, formal, repo_root)
