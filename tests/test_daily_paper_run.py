"""策环测试模块：验证每日纸面流程的合成采集、排名、简报及缺数据阻断。 测试均应使用受控夹具，不访问真实券商；涉及网络的分支由测试替身隔离。"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from cehuan.cli import daily_research as daily_cli
from cehuan.cli import main as cli
from cehuan.data.security_identity import IDENTITY_EVENT_COLUMNS
from cehuan.research import daily_paper_capture
from cehuan.research import daily_paper_run
from cehuan.research import daily_research_brief
from cehuan.research.lookback_pair import FIXED_SYMBOLS
from cehuan.research.research_agent import ModelReply, ResearchModelRequestError


SHANGHAI = ZoneInfo("Asia/Shanghai")
SIGNAL_DATE = "2026-11-20"


def _inputs(root: Path) -> tuple[Path, Path, Path]:
    """私有测试辅助函数，用于输入。 参数：`root`：代码标识“root”（含义待核实）场景输入。 返回：tuple[Path, Path, Path]，供调用处构造夹具或断言复用。"""
    pool = root / "selected_pool.csv"
    pool.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"symbol": FIXED_SYMBOLS}).to_csv(pool, index=False)
    config = Path(__file__).resolve().parents[1] / "configs" / "default.toml"
    identity = root / "security-identity-events.csv"
    pd.DataFrame(columns=IDENTITY_EVENT_COLUMNS).to_csv(identity, index=False)
    return pool, config, identity


class _SyntheticBaoStock:
    """测试辅助类“_SyntheticBaoStock”，用于承载合成BaoStock股票相关的合成状态或模拟行为；对象仅在当前测试过程中使用，不代表真实供应商或账户对象。"""
    package_version = "synthetic-test-only"

    def __init__(
        self, *, dates: list[str], omit_signal_member: bool = False,
        call_log: list[tuple[Any, ...]] | None = None, **kwargs: Any,
    ) -> None:
        """初始化测试辅助对象`_SyntheticBaoStock`的状态；参数提供模拟响应或夹具字段，不触发真实外部操作。"""
        self.dates = dates
        self.omit_signal_member = omit_signal_member
        self.request_log: list[dict[str, Any]] = []
        self.call_log = call_log if call_log is not None else []

    def __enter__(self) -> "_SyntheticBaoStock":
        """实现测试替身_SyntheticBaoStock的进入行为；用于控制被测代码与断言，不访问真实服务。 返回：'_SyntheticBaoStock'，供调用处构造夹具或断言复用。"""
        return self

    def __exit__(self, *args: Any) -> None:
        """实现测试替身_SyntheticBaoStock的退出行为；用于控制被测代码与断言，不访问真实服务。 参数：`*args`：参数场景输入。 返回：None，供调用处构造夹具或断言复用。"""
        return None

    def trade_calendar(self, start_date: str, end_date: str) -> pd.DataFrame:
        """实现测试替身_SyntheticBaoStock的交易日历行为；用于控制被测代码与断言，不访问真实服务。 参数：`start_date`：代码标识“start”（含义待核实）日期场景输入；`end_date`：结束日期场景输入。 返回：pd.DataFrame，供调用处构造夹具或断言复用。"""
        self.call_log.append(("calendar", start_date, end_date))
        return pd.DataFrame({"calendar_date": self.dates, "is_trading_day": ["1"] * len(self.dates)})

    def stock_basic(self, symbol: str) -> pd.DataFrame:
        """实现测试替身_SyntheticBaoStock的股票基础资料行为；用于控制被测代码与断言，不访问真实服务。 参数：`symbol`：证券代码场景输入。 返回：pd.DataFrame，供调用处构造夹具或断言复用。"""
        self.call_log.append(("basic", symbol))
        code = f"{symbol[:2].lower()}.{symbol[2:]}"
        return pd.DataFrame([{
            "code": code, "code_name": symbol, "ipoDate": "2010-01-01", "outDate": "", "type": "1",
        }])

    def all_stocks(self, day: str) -> pd.DataFrame:
        """实现测试替身_SyntheticBaoStock的全部股票行为；用于控制被测代码与断言，不访问真实服务。 参数：`day`：日场景输入。 返回：pd.DataFrame，供调用处构造夹具或断言复用。"""
        self.call_log.append(("membership", day))
        symbols = list(FIXED_SYMBOLS)
        if self.omit_signal_member and day == SIGNAL_DATE:
            symbols = symbols[:-1]
        rows = []
        for symbol in symbols:
            status = "0" if symbol == FIXED_SYMBOLS[0] and day == self.dates[5] else "1"
            rows.append({"code": f"{symbol[:2].lower()}.{symbol[2:]}", "tradeStatus": status})
        return pd.DataFrame(rows)

    def history(
        self, symbol: str, start_date: str, end_date: str, adjustflag: str, fields: str,
    ) -> pd.DataFrame:
        """实现测试替身_SyntheticBaoStock的历史行为；用于控制被测代码与断言，不访问真实服务。 参数：`symbol`：证券代码场景输入；`start_date`：代码标识“start”（含义待核实）日期场景输入；`end_date`：结束日期场景输入；`adjustflag`：代码标识“adjustflag”（含义待核实）场景输入；`fields`：字段场景输入。 返回：pd.DataFrame，供调用处构造夹具或断言复用。"""
        self.call_log.append(("history", symbol, start_date, end_date, adjustflag))
        code = f"{symbol[:2].lower()}.{symbol[2:]}"
        slope = 0.08 + 0.005 * FIXED_SYMBOLS.index(symbol)
        rows = []
        prior_close = 10.0
        for index, day in enumerate(self.dates):
            close = 10.0 + slope * index
            suspended = symbol == FIXED_SYMBOLS[0] and day == self.dates[5]
            if suspended:
                close = prior_close
            status = "0" if suspended else "1"
            rows.append({
                "date": day, "code": code, "open": str(close), "high": str(close + 0.1),
                "low": str(close - 0.1), "close": str(close), "preclose": str(prior_close),
                "volume": "0" if suspended else "1000", "amount": "0" if suspended else "10000",
                "adjustflag": adjustflag, "turn": "0.1", "tradestatus": status,
                "pctChg": "0" if suspended else "1", "isST": "0",
            })
            prior_close = close
        return pd.DataFrame(rows)


def _clock(start: datetime):
    """私有测试辅助函数，用于时钟。 参数：`start`：代码标识“start”（含义待核实）场景输入。 返回值供调用处构造夹具或断言复用。"""
    tick = [0]

    def now() -> datetime:
        """实现测试替身_clock的当前行为；用于控制被测代码与断言，不访问真实服务。 返回：datetime，供调用处构造夹具或断言复用。"""
        value = start + timedelta(seconds=tick[0])
        tick[0] += 1
        return value

    return now


def _run(
    root: Path, monkeypatch, *, omit_signal_member: bool = False, model_mode: str | None = None,
) -> tuple[Path, list[dict[str, Any]]]:
    """私有测试辅助函数，用于运行。 参数：`root`：代码标识“root”（含义待核实）场景输入；`monkeypatch`：pytest 提供的环境/属性替换工具；`omit_signal_member`：代码标识“omit”（含义待核实）信号成员场景输入。 返回：tuple[Path, list[dict[str, Any]]]，供调用处构造夹具或断言复用。"""
    monkeypatch.setattr(daily_paper_run, "REPO_ROOT", root)
    pool, config, identity = _inputs(root / "inputs")
    dates = pd.bdate_range(end=SIGNAL_DATE, periods=21).strftime("%Y-%m-%d").tolist()
    factory_arguments: list[dict[str, Any]] = []
    call_log: list[tuple[Any, ...]] = []

    def factory(**kwargs: Any) -> _SyntheticBaoStock:
        """实现测试替身_run的工厂行为；用于控制被测代码与断言，不访问真实服务。 参数：`**kwargs`：代码标识“kwargs”（含义待核实）场景输入。 返回：_SyntheticBaoStock，供调用处构造夹具或断言复用。"""
        factory_arguments.append(kwargs)
        return _SyntheticBaoStock(dates=dates, omit_signal_member=omit_signal_member, call_log=call_log, **kwargs)

    start = datetime(2026, 11, 20, 18, 30, tzinfo=SHANGHAI)
    run_dir = daily_paper_run.run_daily_paper_workflow(
        output_root=root / "data" / "private" / "daily-paper-runs",
        pool_path=pool,
        config_path=config,
        identity_events_path=identity,
        brief_output_root=root / "outputs" / "daily-briefs",
        model_mode=model_mode or ("llm" if omit_signal_member else "stub"),
        now=start,
        clock_fn=_clock(start),
        session_factory=factory,
    )
    factory_arguments[0]["call_log"] = call_log
    return run_dir, factory_arguments


@pytest.mark.parametrize("request_failure", [True, False])
def test_daily_brief_persists_safe_failure_audit(tmp_path: Path, monkeypatch, request_failure: bool) -> None:
    """合成采集与模型失败贯穿每日简报，核对清单中实际保存的审计。"""
    class FailureModel:
        provider = "synthetic-provider"
        model = "synthetic-model"
        safe_endpoint = None

        def generate(self, **kwargs):
            if request_failure:
                raise ResearchModelRequestError("LLM 请求失败：TimeoutError")
            return ModelReply('{"leaked":"sk-sensitive-response"}', self.provider, self.model,
                              usage={"prompt_tokens": 4, "total_tokens": 4})

    monkeypatch.setattr(daily_research_brief, "resolve_research_model", lambda *args: (FailureModel(), {}))
    run_dir, _ = _run(tmp_path, monkeypatch, model_mode="llm")
    daily = json.loads((run_dir / "daily-run-manifest.json").read_text(encoding="utf-8"))
    brief_dir = Path(daily["brief_path"]).parent
    audit = json.loads((brief_dir / "model-audit.json").read_text(encoding="utf-8"))
    brief = json.loads((brief_dir / "brief-manifest.json").read_text(encoding="utf-8"))
    expected = "MODEL_REQUEST_FAILED" if request_failure else "MODEL_REVIEW_REJECTED"
    assert daily["status"] == brief["status"] == audit["status"] == expected
    assert audit["provider"] == "synthetic-provider" and audit["model"] == "synthetic-model"
    assert audit["usage"] == (None if request_failure else {"prompt_tokens": 4, "total_tokens": 4})
    assert audit["cost_status"] == "UNKNOWN_NO_RELIABLE_RATE"
    assert "sk-sensitive-response" not in (brief_dir / "model-audit.json").read_text(encoding="utf-8")


def test_daily_paper_workflow_synthetic_capture_rank_and_brief(tmp_path: Path, monkeypatch) -> None:
    """验证每日纸面流程合成采集排序与简报。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录；`monkeypatch`：pytest 提供的环境/属性替换工具。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    run_dir, factory_arguments = _run(tmp_path, monkeypatch)

    manifest = json.loads((run_dir / "daily-run-manifest.json").read_text(encoding="utf-8"))
    capture = json.loads((run_dir / "capture-manifest.json").read_text(encoding="utf-8"))
    ranking_manifest = json.loads((run_dir / "ranking" / "paper-ranking-manifest.json").read_text(encoding="utf-8"))
    brief_manifest = json.loads((Path(manifest["brief_path"]).parent / "brief-manifest.json").read_text(encoding="utf-8"))
    report_text = (run_dir / "daily-run-report.md").read_text(encoding="utf-8")

    assert factory_arguments[0]["max_retries"] == 1
    assert factory_arguments[0]["retry_base_seconds"] == 2.0
    assert manifest["status"] == "COMPLETED_DAILY_PAPER_BRIEF"
    assert manifest["rankings_generated"] is True
    assert manifest["model_calls"] == 1
    assert manifest["llm_request_count"] == 0
    assert "研究 Agent 调用数（含 Stub）：`1`" in report_text
    assert "LLM 请求数：`0`" in report_text
    assert manifest["returns_computed"] is False
    assert manifest["orders_generated"] is False
    assert manifest["broker_connected"] is False
    assert manifest["formal_baseline"] == "NOT_READY"
    assert capture["state_window_row_count"] == len(FIXED_SYMBOLS) * 21
    assert capture["readiness_probe"]["status"] == "READY"
    assert capture["readiness_probe"]["request_count"] == 3
    assert set(capture["readiness_probe"]["responses_reused_for_full_capture"]) == {
        f"membership:{SIGNAL_DATE}",
        f"bars_raw:{FIXED_SYMBOLS[0]}",
        f"bars_adjusted:{FIXED_SYMBOLS[0]}",
    }
    assert len(capture["requests"]) == 52  # 三项探测响应被完整采集复用，没有重复请求。
    call_log = factory_arguments[0]["call_log"]
    assert sum(call[:2] == ("membership", SIGNAL_DATE) for call in call_log) == 1
    assert sum(call[0] == "history" and call[1] == FIXED_SYMBOLS[0] and call[4] == "3" for call in call_log) == 1
    assert sum(call[0] == "history" and call[1] == FIXED_SYMBOLS[0] and call[4] == "1" for call in call_log) == 1
    assert len(capture["status_requests"]) == len(FIXED_SYMBOLS)
    assert len(capture["price_requests"]) == len(FIXED_SYMBOLS)
    assert ranking_manifest["status"] in {"CAPTURED", "CAPTURED_WITH_EXCLUSIONS"}
    assert ranking_manifest["window_scope"]["suspended_window_symbols"] == 1
    assert brief_manifest["model"]["selected_mode"] == "stub"
    assert brief_manifest["model"]["call_count"] == 1
    assert (run_dir / "capture-manifest.seal.json").is_file()
    assert (run_dir / "vendor-status.csv").is_file()


def test_incomplete_member_response_blocks_ranking_and_model(tmp_path: Path, monkeypatch) -> None:
    """验证不完整成员响应阻断排名与模型。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录；`monkeypatch`：pytest 提供的环境/属性替换工具。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    run_dir, _ = _run(tmp_path, monkeypatch, omit_signal_member=True)

    manifest = json.loads((run_dir / "daily-run-manifest.json").read_text(encoding="utf-8"))
    capture = json.loads((run_dir / "capture-manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "NEEDS_DATA"
    assert manifest["rankings_generated"] is False
    assert manifest["model_calls"] == 0
    assert manifest["orders_generated"] is False
    assert capture["status"] == "NEEDS_DATA"
    assert capture["requests"][f"membership:{SIGNAL_DATE}"]["status"] == "FAILED_VALIDATION"
    assert "INCOMPLETE_MEMBER_RESPONSE_UNKNOWN" in capture["requests"][f"membership:{SIGNAL_DATE}"]["error_category"]
    assert capture["readiness_probe"]["status"] == "NEEDS_DATA"
    assert len(capture["requests"]) == 4  # 日历加三项探测；没有开始全量采集。
    assert not any(request_id.startswith("basic:") for request_id in capture["requests"])
    assert not any(request_id.startswith("membership:") and request_id != f"membership:{SIGNAL_DATE}" for request_id in capture["requests"])
    assert any("当日固定池成员表" in reason for reason in capture["blocking_reasons"])
    assert not (run_dir / "ranking" / "paper-ranking-manifest.json").exists()
    assert not list((tmp_path / "outputs" / "daily-briefs").glob("*/brief-manifest.json"))


def test_empty_history_responses_are_sealed_as_needs_data(tmp_path: Path, monkeypatch) -> None:
    """验证所有行情响应为空时正常封存 NEEDS_DATA，且不进入排名或模型。"""
    monkeypatch.setattr(daily_paper_run, "REPO_ROOT", tmp_path)
    pool, config, identity = _inputs(tmp_path / "inputs")
    dates = pd.bdate_range(end=SIGNAL_DATE, periods=21).strftime("%Y-%m-%d").tolist()

    class EmptyHistoryBaoStock(_SyntheticBaoStock):
        """只返回带正确字段名的空行情响应，不模拟真实价格。"""

        def history(
            self, symbol: str, start_date: str, end_date: str, adjustflag: str, fields: str,
        ) -> pd.DataFrame:
            return pd.DataFrame(columns=fields.split(","))

    start = datetime(2026, 11, 20, 18, 30, tzinfo=SHANGHAI)
    run_dir = daily_paper_run.run_daily_paper_workflow(
        output_root=tmp_path / "data" / "private" / "daily-paper-runs",
        pool_path=pool,
        config_path=config,
        identity_events_path=identity,
        brief_output_root=tmp_path / "outputs" / "daily-briefs",
        model_mode="llm",
        now=start,
        clock_fn=_clock(start),
        session_factory=lambda **kwargs: EmptyHistoryBaoStock(dates=dates, **kwargs),
    )

    manifest_path = run_dir / "daily-run-manifest.json"
    capture_path = run_dir / "capture-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    capture = json.loads(capture_path.read_text(encoding="utf-8"))
    capture_seal = json.loads((run_dir / "capture-manifest.seal.json").read_text(encoding="utf-8"))
    response_paths = [run_dir / item["path"] for item in capture["raw_responses"]]

    assert manifest["status"] == capture["status"] == capture["capture_manifest_status"] == "NEEDS_DATA"
    assert manifest["finished_at_utc"] == capture["finished_at_utc"]
    assert any("当日未复权日线" in item or "当日后复权日线" in item for item in manifest["blocking_reasons"])
    assert capture["readiness_probe"]["status"] == "NEEDS_DATA"
    assert len(capture["requests"]) == 4  # 两条行情探测为空后封存，不抓其余 9 只证券。
    assert capture["readiness_probe"]["responses_reused_for_full_capture"] == []
    assert any(item["status"] == "FAILED_VALIDATION" for item in capture["requests"].values())
    assert capture_seal["capture_manifest_sha256"] == daily_paper_capture.sha256_path(capture_path)
    assert capture["raw_response_sha256"] == {
        item["path"]: item["sha256"] for item in capture["raw_responses"]
    }
    assert all(path.is_file() for path in response_paths)
    assert all(daily_paper_capture.sha256_path(path) == capture["raw_response_sha256"][str(path.relative_to(run_dir))] for path in response_paths)
    assert not (run_dir / "bars.csv").exists()
    assert not (run_dir / "ranking" / "paper-ranking-manifest.json").exists()
    assert manifest["rankings_generated"] is False
    assert manifest["model_calls"] == 0
    assert not list((tmp_path / "outputs" / "daily-briefs").glob("*/brief-manifest.json"))


def test_before_1830_is_needs_data_without_provider_or_model_request(tmp_path: Path, monkeypatch) -> None:
    """验证建议首跑时点之前不发起供应商或模型请求。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录；`monkeypatch`：pytest 提供的环境/属性替换工具。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    monkeypatch.setattr(daily_paper_run, "REPO_ROOT", tmp_path)
    pool, config, identity = _inputs(tmp_path / "inputs")
    called = []

    def forbidden_session(**kwargs: Any):
        """实现测试替身test_before_1830_is_needs_data_without_provider_or_model_request的禁止交易日行为；用于控制被测代码与断言，不访问真实服务。 参数：`**kwargs`：代码标识“kwargs”（含义待核实）场景输入。 返回值供调用处构造夹具或断言复用。"""
        called.append(kwargs)
        raise AssertionError("pre-18:30 gate must not open BaoStock")

    now = datetime(2026, 11, 20, 18, 29, tzinfo=SHANGHAI)
    run_dir = daily_paper_run.run_daily_paper_workflow(
        output_root=tmp_path / "data" / "private" / "daily-paper-runs",
        pool_path=pool,
        config_path=config,
        identity_events_path=identity,
        brief_output_root=tmp_path / "outputs" / "daily-briefs",
        model_mode="llm",
        now=now,
        session_factory=forbidden_session,
    )
    manifest = json.loads((run_dir / "daily-run-manifest.json").read_text(encoding="utf-8"))

    assert manifest["status"] == "NEEDS_DATA"
    assert manifest["capture_gate"] == "BLOCKED_BEFORE_18_30"
    assert manifest["requests"] == {}
    assert manifest["rankings_generated"] is False
    assert manifest["model_calls"] == 0
    assert not called


@pytest.mark.parametrize("explicitly_closed", [False, True])
def test_calendar_not_confirming_signal_day_blocks_before_price_capture(
    tmp_path: Path, monkeypatch, explicitly_closed: bool,
) -> None:
    """日历未确认开市时只封存日历，即使此前已有完整的 21 个开市日。"""
    monkeypatch.setattr(daily_paper_run, "REPO_ROOT", tmp_path)
    pool, config, identity = _inputs(tmp_path / "inputs")
    sessions = pd.bdate_range(end=SIGNAL_DATE, periods=22).strftime("%Y-%m-%d").tolist()[:-1]
    calls: list[tuple[Any, ...]] = []

    class ClosedCalendarBaoStock(_SyntheticBaoStock):
        def trade_calendar(self, start_date: str, end_date: str) -> pd.DataFrame:
            frame = super().trade_calendar(start_date, end_date)
            if explicitly_closed:
                frame.loc[len(frame)] = [SIGNAL_DATE, "0"]
            return frame

    start = datetime(2026, 11, 20, 18, 30, tzinfo=SHANGHAI)
    run_dir = daily_paper_run.run_daily_paper_workflow(
        output_root=tmp_path / "data" / "private" / "daily-paper-runs",
        pool_path=pool,
        config_path=config,
        identity_events_path=identity,
        brief_output_root=tmp_path / "outputs" / "daily-briefs",
        model_mode="llm",
        now=start,
        clock_fn=_clock(start),
        session_factory=lambda **kwargs: ClosedCalendarBaoStock(dates=sessions, call_log=calls, **kwargs),
    )
    manifest = json.loads((run_dir / "daily-run-manifest.json").read_text(encoding="utf-8"))
    capture_path = run_dir / "capture-manifest.json"
    capture = json.loads(capture_path.read_text(encoding="utf-8"))

    assert manifest["status"] == capture["capture_manifest_status"] == "NEEDS_DATA"
    assert list(manifest["requests"]) == ["calendar"]
    assert [call[0] for call in calls] == ["calendar"]
    assert not manifest["required_sessions"]
    assert "readiness_probe" not in manifest
    assert not (run_dir / "point-in-time-universe.csv").exists()
    assert not (run_dir / "vendor-status.csv").exists()
    assert manifest["rankings_generated"] is False
    assert manifest["model_calls"] == 0
    assert set(capture["file_sha256"]) == {"calendar"}
    reason = (
        "BaoStock 日历确认当日休市；跳过成员与行情采集" if explicitly_closed
        else "BaoStock 日历未确认本机日期为当日开市日；禁止回退至上一日采集"
    )
    assert manifest["blocking_reasons"] == capture["blocking_reasons"] == [reason]
    if explicitly_closed:
        assert manifest["capture_gate"] == "BLOCKED_NON_TRADING_DAY"


def test_modified_raw_response_hash_blocks_ranking_and_model(tmp_path: Path, monkeypatch) -> None:
    """验证修改原始响应哈希阻断排名与模型。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录；`monkeypatch`：pytest 提供的环境/属性替换工具。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    pool, config, identity = _inputs(tmp_path / "inputs")
    monkeypatch.setattr(daily_paper_run, "REPO_ROOT", tmp_path)
    original_request = daily_paper_capture.request_capture_data
    mutated = False

    def mutate_sealed_source(*args: Any, **kwargs: Any):
        """实现测试替身test_modified_raw_response_hash_blocks_ranking_and_model的修改已封存来源行为；用于控制被测代码与断言，不访问真实服务。 参数：`*args`：参数场景输入；`**kwargs`：代码标识“kwargs”（含义待核实）场景输入。 返回值供调用处构造夹具或断言复用。"""
        nonlocal mutated
        result = original_request(*args, **kwargs)
        request_id = args[4]
        if request_id == f"basic:{FIXED_SYMBOLS[0]}" and not mutated:
            raw_dir = args[2]
            (raw_dir / f"{request_id.replace(':', '_')}.csv").write_text("tampered\n", encoding="utf-8")
            mutated = True
        return result

    monkeypatch.setattr(daily_paper_capture, "request_capture_data", mutate_sealed_source)
    dates = pd.bdate_range(end=SIGNAL_DATE, periods=21).strftime("%Y-%m-%d").tolist()
    start = datetime(2026, 11, 20, 18, 30, tzinfo=SHANGHAI)
    run_dir = daily_paper_run.run_daily_paper_workflow(
        output_root=tmp_path / "data" / "private" / "daily-paper-runs",
        pool_path=pool,
        config_path=config,
        identity_events_path=identity,
        brief_output_root=tmp_path / "outputs" / "daily-briefs",
        model_mode="llm",
        now=start,
        clock_fn=_clock(start),
        session_factory=lambda **kwargs: _SyntheticBaoStock(dates=dates, **kwargs),
    )
    manifest = json.loads((run_dir / "daily-run-manifest.json").read_text(encoding="utf-8"))
    capture = json.loads((run_dir / "capture-manifest.json").read_text(encoding="utf-8"))

    assert mutated
    assert manifest["status"] == "NEEDS_DATA"
    assert manifest["rankings_generated"] is False
    assert manifest["model_calls"] == 0
    assert capture["status"] == "NEEDS_DATA"
    assert any("原始响应缺失或哈希错误" in reason for reason in capture["blocking_reasons"])
    assert not (run_dir / "ranking" / "paper-ranking-manifest.json").exists()
    assert not list((tmp_path / "outputs" / "daily-briefs").glob("*/brief-manifest.json"))


@pytest.mark.parametrize("omit_signal_member", [False, True], ids=["ready", "needs-data"])
def test_daily_commands_keep_exit_codes_and_artifacts(tmp_path, monkeypatch, capsys, omit_signal_member):
    """实际 CLI 调度两条日报命令，仅替换时钟和供应商会话。"""
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(daily_paper_run, "REPO_ROOT", tmp_path)
    pool, config, identity = _inputs(tmp_path / "inputs")
    start = datetime.fromisoformat(f"{SIGNAL_DATE}T18:30:00+08:00")
    dates = pd.bdate_range(end=SIGNAL_DATE, periods=21).strftime("%Y-%m-%d").tolist()

    def workflow(**kwargs):
        return daily_paper_run.run_daily_paper_workflow(
            **kwargs, now=start, clock_fn=_clock(start),
            session_factory=lambda **opts: _SyntheticBaoStock(dates=dates, omit_signal_member=omit_signal_member, **opts),
        )

    def brief(**kwargs):
        return daily_research_brief.run_daily_research_brief(**kwargs, now=start + timedelta(minutes=5))

    monkeypatch.setattr(daily_cli, "run_daily_paper_workflow", workflow)
    monkeypatch.setattr(daily_cli, "run_daily_research_brief", brief)
    expected_code = 2 if omit_signal_member else 0
    paper_code = cli.main([
        "daily-paper-run", "--pool", str(pool.relative_to(tmp_path)), "--config", str(config),
        "--identity-events", str(identity.relative_to(tmp_path)), "--model-mode", "stub",
    ])
    output = capsys.readouterr()
    assert paper_code == expected_code, output.err
    summary = json.loads(output.out)
    assert summary["status"] == ("NEEDS_DATA" if omit_signal_member else "COMPLETED_DAILY_PAPER_BRIEF")
    assert summary["llm_request_count"] == 0
    assert summary["ranking_generated"] is not omit_signal_member
    assert Path(summary["report"]).is_file()

    capture_dir = Path(summary["output_dir"])
    brief_code = cli.main([
        "daily-research-brief", "--calendar", str(capture_dir / "trading-calendar.csv"),
        "--ranking-root", str(capture_dir), "--config", str(config), "--model-mode", "stub",
    ])
    output = capsys.readouterr()
    assert brief_code == expected_code, output.err
    summary = json.loads(output.out)
    assert summary["status"] == ("NEEDS_DATA" if omit_signal_member else "COMPLETED_STUB_NOT_LLM")
    assert summary["model_calls"] == (0 if omit_signal_member else 1)
    assert summary["signal_date"] == SIGNAL_DATE
    assert Path(summary["report"]).is_file()


@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_daily_membership_transport_retry_audit(tmp_path, monkeypatch, retry_succeeds):
    """验证适配器重试历史成员请求后，日报保留尝试次数并按最终响应决定是否排名。"""
    from cehuan.data.baostock_adapter import BaoStockError

    monkeypatch.setattr(daily_paper_run, "REPO_ROOT", tmp_path)
    pool, config, identity = _inputs(tmp_path / "inputs")
    dates = pd.bdate_range(end=SIGNAL_DATE, periods=21).strftime("%Y-%m-%d").tolist()
    retry_day = dates[4]
    call_log = []

    class RetryingMembershipBaoStock(_SyntheticBaoStock):
        def __init__(self, *, max_retries, **kwargs):
            super().__init__(**kwargs)
            assert max_retries == 1

        def all_stocks(self, day):
            if day != retry_day:
                return super().all_stocks(day)

            endpoint = f"query_all_stock({day})"
            self.call_log.append(("membership", day))
            self.request_log.extend([
                {"endpoint": endpoint, "status": "failed", "category": "transport", "attempt": 1},
                {"endpoint": "login", "status": "success", "category": "success"},
            ])
            if retry_succeeds:
                frame = super().all_stocks(day)
                self.request_log.append({"endpoint": endpoint, "status": "success", "category": "success"})
                return frame

            self.call_log.append(("membership", day))
            self.request_log.append({
                "endpoint": endpoint, "status": "failed", "category": "transport", "attempt": 2,
            })
            raise BaoStockError("synthetic timeout", category="transport", endpoint=endpoint)

    start = datetime(2026, 11, 20, 18, 30, tzinfo=SHANGHAI)
    run_dir = daily_paper_run.run_daily_paper_workflow(
        output_root=tmp_path / "data/private/daily-paper-runs",
        pool_path=pool, config_path=config, identity_events_path=identity,
        brief_output_root=tmp_path / "outputs/daily-briefs",
        model_mode="stub", now=start, clock_fn=_clock(start),
        session_factory=lambda **kwargs: RetryingMembershipBaoStock(
            dates=dates, call_log=call_log, **kwargs,
        ),
    )
    capture = json.loads((run_dir / "capture-manifest.json").read_text())
    manifest = json.loads((run_dir / "daily-run-manifest.json").read_text())
    entry = capture["requests"][f"membership:{retry_day}"]
    assert entry["attempt_count"] == 2
    assert len(entry["request_log"]) == 3  # 两次查询和一次重新登录。
    assert len(capture["requests"]) == 52
    assert all(
        item["attempt_count"] == 1
        for request_id, item in capture["requests"].items()
        if request_id != f"membership:{retry_day}"
    )
    assert call_log.count(("membership", retry_day)) == 2
    assert all(call_log.count(("membership", day)) == 1 for day in dates if day != retry_day)
    if retry_succeeds:
        assert entry["status"] == "SUCCESS"
        assert capture["status"] == "CAPTURED_INPUTS_READY"
        assert manifest["status"] == "COMPLETED_DAILY_PAPER_BRIEF"
        assert manifest["rankings_generated"] is True
        assert (run_dir / entry["raw_response_path"]).is_file()
    else:
        assert entry["status"] == "FAILED_REQUEST"
        assert capture["status"] == manifest["status"] == "NEEDS_DATA"
        assert manifest["rankings_generated"] is False
        assert manifest["model_calls"] == 0
        assert entry["raw_response_path"] is None
