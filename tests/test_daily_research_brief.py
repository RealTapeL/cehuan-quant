"""策环测试模块：验证每日研究简报的交易日选择、来源时间、哈希和无数据状态。 测试均应使用受控夹具，不访问真实券商；涉及网络的分支由测试替身隔离。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from cehuan.config import load_config
from cehuan.data.calendar import normalize_trading_calendar
from cehuan.research.controlled_experiments import build_experiment_capabilities
from cehuan.research.daily_research_brief import (
    _fixed_pool_daily_rows,
    _report_markdown,
    _rejected_hypothesis_audit,
    _scan_incomplete_ranking_statuses,
    latest_completed_session,
    run_daily_research_brief,
)
from cehuan.research.research_agent import (
    ModelReply, ResearchHypothesisRejected, ResearchModelRequestError,
    StubResearchModel, generate_validated_hypothesis,
)
from cehuan.signals.strategy import add_momentum, build_candidate_audit, rank_precomputed_day


SHANGHAI = ZoneInfo("Asia/Shanghai")
SYNTHETIC_INPUT = Path(__file__).resolve().parents[1] / "examples" / "strategy-research-agent-input.synthetic.json"


@pytest.mark.parametrize("request_failure", [True, False])
def test_rejected_audit_distinguishes_request_from_response(request_failure: bool) -> None:
    """合成模型覆盖请求失败、非法响应及安全审计字段。"""
    class SyntheticModel:
        provider = "synthetic-provider"
        model = "synthetic-model"
        safe_endpoint = None

        def generate(self, **kwargs):
            if request_failure:
                raise ResearchModelRequestError("LLM 请求失败：TimeoutError")
            return ModelReply('{"private_response":"sk-secret-should-not-appear"}', self.provider, self.model,
                              usage={"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10})

    payload = json.loads(SYNTHETIC_INPUT.read_text(encoding="utf-8"))
    with pytest.raises(ResearchHypothesisRejected) as rejected:
        generate_validated_hypothesis(SyntheticModel(), input_payload=payload, phase="initial",
                                      input_data_digest="a" * 64, experiment_id="synthetic", max_retries=0)
    mapped = _rejected_hypothesis_audit(rejected.value.audit)
    assert mapped["provider"] == "synthetic-provider"
    assert mapped["model"] == "synthetic-model"
    assert mapped["call_count"] == 1 and mapped["retry_count"] == 0
    assert len(mapped["prompt_sha256"]) == 64
    assert mapped["status"] == ("MODEL_REQUEST_FAILED" if request_failure else "MODEL_REVIEW_REJECTED")
    assert mapped["attempts"][0]["status"] == ("REQUEST_FAILED" if request_failure else "REJECTED")
    assert mapped["usage"] == (None if request_failure else {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10})
    assert "sk-secret" not in json.dumps(mapped)


def test_rejected_audit_missing_metadata_is_unknown_and_redacted() -> None:
    """缺失元数据和不可信原因不会被补造，也不会泄露任意文本。"""
    mapped = _rejected_hypothesis_audit({
        "provider": "sk-secret-should-not-appear", "response_classification": "MODEL_REQUEST_FAILED",
        "attempts": [{"attempt": 1, "status": "REQUEST_FAILED", "reason": "secret response body"}],
    })
    assert mapped["provider"] is None and mapped["model"] is None
    assert mapped["usage"] is None and mapped["prompt_sha256"] is None
    assert "secret" not in json.dumps(mapped)


def test_rejected_audit_redacts_unprefixed_key_from_model(monkeypatch) -> None:
    """无常见前缀的密钥误作模型名时不进入审计。"""
    monkeypatch.setenv("CEHUAN_LLM_API_KEY", "examplecredential123456")
    mapped = _rejected_hypothesis_audit({
        "model": "examplecredential123456", "provider": "openai-compatible-chat-completions",
        "response_classification": "MODEL_REQUEST_FAILED",
        "attempts": [{"attempt": 1, "status": "REQUEST_FAILED", "reason": "LLM 请求失败：TimeoutError"}],
    })
    assert mapped["model"] is None
    assert mapped["provider"] == "openai-compatible-chat-completions"
    assert "examplecredential123456" not in json.dumps(mapped)


def _sha(path: Path) -> str:
    """私有测试辅助函数，用于SHA。 参数：`path`：路径场景输入。 返回：str，供调用处构造夹具或断言复用。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_calendar(path: Path) -> None:
    """私有测试辅助函数，用于写入日历。 参数：`path`：路径场景输入。 返回：None，供调用处构造夹具或断言复用。"""
    frame = pd.DataFrame([
        {"trade_date": "2026-11-20", "is_open": True, "previous_trade_date": "", "source": "synthetic.calendar", "retrieved_at_utc": "2026-11-21T00:00:00Z"},
        {"trade_date": "2026-11-21", "is_open": False, "previous_trade_date": "", "source": "synthetic.calendar", "retrieved_at_utc": "2026-11-21T00:00:00Z"},
        {"trade_date": "2026-11-23", "is_open": True, "previous_trade_date": "2026-11-20", "source": "synthetic.calendar", "retrieved_at_utc": "2026-11-21T00:00:00Z"},
    ])
    frame = normalize_trading_calendar(frame)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False)
    capture = {
        "status": "SUCCESS",
        "normalized_sha256": _sha(path),
        "provider_publication_evidence": "UNVERIFIED",
        "capture_finished_at_asia_shanghai": "2026-11-21T08:00:00+08:00",
    }
    (path.parent / "capture-manifest.json").write_text(json.dumps(capture), encoding="utf-8")


def test_latest_completed_session_respects_close_and_excludes_future_calendar_days() -> None:
    """验证最新完成交易日遵守收盘与排除未来日历日期。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 无显式参数。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    frame = normalize_trading_calendar(pd.DataFrame([
        {"trade_date": "2026-11-20", "is_open": True, "source": "test"},
        {"trade_date": "2026-11-23", "is_open": True, "source": "test"},
    ]))
    before_close = datetime(2026, 11, 23, 15, 4, tzinfo=SHANGHAI)
    after_close = datetime(2026, 11, 23, 15, 5, tzinfo=SHANGHAI)
    assert latest_completed_session(frame, before_close) == "2026-11-20"
    assert latest_completed_session(frame, after_close) == "2026-11-23"


def test_incomplete_daily_capture_is_reported_with_hash_and_local_times(tmp_path: Path) -> None:
    """验证不完整每日采集报告带有哈希与本地时间。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    observation = tmp_path / "observation"
    observation.mkdir()
    (observation / "ranking-status.json").write_text(json.dumps({
        "signal_date": "2026-11-19",
        "status": "NEEDS_DATA",
        "blocking_reasons": ["10 security-session rows have unknown listing/ST/suspension state"],
    }), encoding="utf-8")
    (observation / "capture-manifest.json").write_text(json.dumps({
        "capture_started_at_utc": "2026-11-19T07:06:42Z",
        "capture_finished_at_utc": "2026-11-19T07:11:07Z",
    }), encoding="utf-8")

    result = _scan_incomplete_ranking_statuses(tmp_path)

    assert len(result) == 1
    assert result[0]["signal_date"] == "2026-11-19"
    assert result[0]["capture_finished_at_local"] == "2026-11-19T15:11:07+08:00"
    assert result[0]["sha256"] == _sha(observation / "ranking-status.json")
    assert result[0]["capture_manifest_sha256"] == _sha(observation / "capture-manifest.json")


def test_synthetic_agent_and_brief_renderer_are_explicitly_stubbed(tmp_path: Path) -> None:
    """验证合成Agent与简报渲染器明确地使用stub。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    config = load_config()
    payload = json.loads(SYNTHETIC_INPUT.read_text(encoding="utf-8"))
    payload["frozen_strategy"]["config_sha256"] = "a" * 64
    payload["frozen_strategy"]["parameters"] = {
        key: config["strategy"][key]
        for key in ("lookback_sessions", "rebalance_sessions", "min_momentum")
    }
    payload["experiment_capabilities"] = build_experiment_capabilities(config)
    payload_path = tmp_path / "synthetic-agent-input.json"
    payload_path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    digest = _sha(payload_path)
    hypothesis, audit = generate_validated_hypothesis(
        StubResearchModel(),
        input_payload=payload,
        phase="initial",
        input_data_digest=digest,
        experiment_id="synthetic-daily-brief-test",
        max_retries=0,
    )
    assert hypothesis["status"] == "PROPOSED"
    assert hypothesis["evidence"][0]["evidence_status"] == "SYNTHETIC"
    assert audit["provider"] == "stub"
    assert audit["attempt_count"] == 1

    synthetic_facts = {
        "signal_date": "2026-11-20",
        "scope": {"label": "合成小范围测试池", "symbol_count": 2, "symbols": ["SH600000", "SZ000001"]},
        "window_gate": {"passed_symbol_count": 2},
        "ranking": {"max_positions": 2, "original_count": 2, "h1_count": 2, "original_top5": [], "h1_top5": [], "direct_reason": "合成测试", "excluded_candidates": []},
        "data_capture": {"price_sources": ["synthetic"], "status_source": "synthetic", "local_capture_interval": ["UNKNOWN", "UNKNOWN"], "provider_publication_time": "UNVERIFIED"},
        "limitations": ["仅为合成流程验证，不代表真实行情或策略结论。"],
        "evidence_catalog": {},
        "fixed_pool_daily_table": {
            "previous_valid_brief": {"signal_date": "2026-11-19", "report_path": "previous.md"},
            "rows": [{
                "symbol": "SH600000", "pool_status": "STOCK_MEMBER", "listed": "是", "st": "否",
                "suspended": "否", "window_status": "COMPLETE", "window_suspended_sessions": "无",
                "momentum_20d": 0.1, "momentum_lookback_sessions": 20,
                "min_momentum_threshold": 0.0, "baseline_selection": "入选",
                "baseline_reason": "通过筛选", "h1_reason": "H1 窗口通过", "rank_change": "#2 → #1（名次变化 +1）",
            }],
        },
    }
    calendar_info = {
        "path": "synthetic-calendar.csv", "sha256": "b" * 64,
        "source": ["synthetic.calendar"], "retrieved_at_utc": ["2026-11-21T00:00:00Z"],
        "provider_publication_time": "UNVERIFIED",
    }
    audit_view = {"selected_mode": "stub", "provider": "stub", "model": audit["model"], "call_count": 0, "cost_status": "NOT_APPLICABLE_STUB"}
    report = _report_markdown(
        status="SYNTHETIC_TEST_ONLY", target_date="2026-11-20", run_time="2026-11-21T09:00:00+08:00",
        calendar_info=calendar_info, facts=synthetic_facts, hypothesis=hypothesis,
        proposal_review={"status": "STUB_FLOW_ONLY_NOT_LLM"}, model_audit=audit_view,
        blocking_reasons=[], latest_ranking=None,
    )
    assert "研究候选简报" in report
    assert "Stub" in report or "stub" in report
    assert "不修改当前策略" in report
    assert "## 固定池逐股检查" in report
    assert "SH600000" in report and "#2 → #1" in report
    report_path = tmp_path / "synthetic-daily-brief.md"
    report_path.write_text(report, encoding="utf-8")
    assert _sha(report_path) == hashlib.sha256(report.encode("utf-8")).hexdigest()


def test_missing_fresh_rank_writes_needs_data_without_model_request(tmp_path: Path) -> None:
    """验证缺失新鲜排序写入需要数据缺少模型请求。本用例通过断言确认该边界；失败时由 pytest 报告具体断言位置。 参数：`tmp_path`：pytest 提供的临时目录。无业务返回值；涉及文件写入时限定在测试夹具目录。"""
    calendar_path = tmp_path / "calendar" / "trading-calendar.csv"
    _write_calendar(calendar_path)
    now = datetime(2026, 11, 21, 10, 0, tzinfo=SHANGHAI)
    run_dir = run_daily_research_brief(
        calendar_path=calendar_path,
        ranking_root=tmp_path / "no-rankings",
        output_root=tmp_path / "briefs",
        model_mode="llm",
        config_path=Path(__file__).resolve().parents[1] / "configs" / "default.toml",
        now=now,
    )
    manifest = json.loads((run_dir / "brief-manifest.json").read_text(encoding="utf-8"))
    report = (run_dir / "daily-brief.md").read_text(encoding="utf-8")
    assert manifest["signal_date"] == "2026-11-20"
    assert manifest["status"] == "NEEDS_DATA"
    assert manifest["model"]["call_count"] == 0
    assert manifest["orders_generated"] is False
    assert "没有 CAPTURED 的 FORWARD_PAPER 排名" in report
    assert "NEEDS_DATA" in report


def test_fixed_pool_table_reuses_momentum_status_and_threshold_logic() -> None:
    """固定池表应复用正式排名筛选，保留负动量落选原因和前次名次。"""
    dates = pd.bdate_range("2026-11-10", periods=21).strftime("%Y-%m-%d")
    records = []
    for symbol, start, end in (("SH600000", 100.0, 120.0), ("SZ000001", 100.0, 80.0)):
        prices = pd.Series([start + (end - start) * index / 20 for index in range(21)])
        for day, price in zip(dates, prices):
            records.append({
                "trade_date": day, "symbol": symbol, "close": price,
                "adjusted_close": price, "is_listed": True,
                "is_suspended": False, "is_st": False,
            })
    bars = pd.DataFrame(records)
    universe = pd.DataFrame([
        {"trade_date": dates[-1], "symbol": symbol, "pool_status": "STOCK_MEMBER",
         "is_listed": True, "is_suspended": False, "is_st": False}
        for symbol in ("SH600000", "SZ000001")
    ])
    window = pd.DataFrame([
        {"symbol": symbol, "window_status": "COMPLETE", "suspended_sessions": ""}
        for symbol in ("SH600000", "SZ000001")
    ])
    sealed_ranking = pd.DataFrame([{
        "signal_date": dates[-1], "symbol": "SH600000", "momentum": 0.2,
        "rank": 1, "selected_target": True,
    }])
    config = {
        "strategy": {"lookback_sessions": 20, "min_momentum": 0.0, "max_positions": 5},
        "market": {"require_point_in_time_status": True, "exclude_st": True},
    }

    rows = _fixed_pool_daily_rows(
        bars=bars, universe=universe, window_audit=window, sealed_ranking=sealed_ranking, config=config,
        signal_date=dates[-1], previous_rank_by_symbol={"SH600000": 2},
    )
    by_symbol = {row["symbol"]: row for row in rows}
    assert len(rows) == 2
    assert by_symbol["SH600000"]["baseline_rank"] == 1
    assert by_symbol["SH600000"]["rank_change"] == "#2 → #1（名次变化 +1）"
    assert by_symbol["SH600000"]["baseline_selection"] == "入选"
    assert by_symbol["SZ000001"]["baseline_rank"] is None
    assert by_symbol["SZ000001"]["baseline_selection"] == "落选"
    assert "低于阈值" in by_symbol["SZ000001"]["baseline_reason"]
    assert by_symbol["SZ000001"]["h1_reason"] == "H1 窗口通过"

    conflicting_universe = universe.copy()
    conflicting_universe.loc[conflicting_universe["symbol"].eq("SZ000001"), "is_st"] = True
    with pytest.raises(ValueError, match="点时成员与行情状态不一致"):
        _fixed_pool_daily_rows(
            bars=bars, universe=conflicting_universe, window_audit=window, sealed_ranking=sealed_ranking, config=config,
            signal_date=dates[-1], previous_rank_by_symbol=None,
        )
    altered_ranking = sealed_ranking.copy()
    altered_ranking.loc[0, "momentum"] = 0.21
    with pytest.raises(ValueError, match="与封存排名不一致"):
        _fixed_pool_daily_rows(
            bars=bars, universe=universe, window_audit=window, sealed_ranking=altered_ranking, config=config,
            signal_date=dates[-1], previous_rank_by_symbol=None,
        )


def test_sealed_candidate_audit_uses_non_twenty_day_config_and_matches_ranking() -> None:
    """新排名解释采用封存的 10 日周期和阈值，配置不符或排名篡改时拒绝。"""
    dates = pd.bdate_range("2026-11-10", periods=11).strftime("%Y-%m-%d")
    records = []
    for symbol, finish in (("SH600000", 120.0), ("SZ000001", 80.0)):
        for index, day in enumerate(dates):
            price = 100 + (finish - 100) * index / 10
            records.append({
                "trade_date": day, "symbol": symbol, "close": price, "adjusted_close": price,
                "is_listed": True, "is_suspended": False, "is_st": False,
            })
    bars = pd.DataFrame(records)
    signal_date = dates[-1]
    config = {
        "strategy": {"lookback_sessions": 10, "min_momentum": 0.1, "max_positions": 1},
        "market": {"require_point_in_time_status": True, "exclude_st": True},
    }
    featured = add_momentum(bars, 10, normalized=True)
    day = featured.loc[featured["trade_date"].eq(signal_date)].copy()
    ranking = rank_precomputed_day(day, config["strategy"], config["market"], require_order_rules=False)
    ranking["signal_date"] = signal_date
    ranking["selected_target"] = ranking["rank"].le(1)
    ranking = ranking[["signal_date", "symbol", "momentum", "rank", "selected_target"]]
    audit = build_candidate_audit(
        day, config["strategy"], config["market"], lookback_sessions=10, max_positions=1,
        require_order_rules=False,
    )
    universe = pd.DataFrame([
        {"trade_date": signal_date, "symbol": symbol, "pool_status": "STOCK_MEMBER",
         "is_listed": True, "is_suspended": False, "is_st": False}
        for symbol in ("SH600000", "SZ000001")
    ])
    window = pd.DataFrame([
        {"symbol": symbol, "window_status": "COMPLETE", "suspended_sessions": ""}
        for symbol in ("SH600000", "SZ000001")
    ])
    rows = _fixed_pool_daily_rows(
        candidate_audit=audit, sealed_ranking=ranking, bars=bars, universe=universe,
        window_audit=window, config=config, signal_date=signal_date, previous_rank_by_symbol=None,
    )
    by_symbol = {row["symbol"]: row for row in rows}
    assert by_symbol["SH600000"]["momentum_lookback_sessions"] == 10
    assert by_symbol["SH600000"]["baseline_selection"] == "入选"
    assert by_symbol["SZ000001"]["baseline_selection"] == "落选"
    assert "10 日动量" in by_symbol["SZ000001"]["baseline_reason"]

    assert rows == _fixed_pool_daily_rows(
        bars=bars, universe=universe, window_audit=window, sealed_ranking=ranking,
        config=config, signal_date=signal_date, previous_rank_by_symbol=None,
    )
    assert by_symbol["SH600000"]["rank_change"] == "无可比的上一份有效同池日报"
    after_empty_ranking = _fixed_pool_daily_rows(
        candidate_audit=audit, bars=bars, universe=universe, window_audit=window,
        sealed_ranking=ranking, config=config, signal_date=signal_date, previous_rank_by_symbol={},
    )
    assert after_empty_ranking[0]["rank_change"] == "未入候选 → #1"

    changed_membership = audit.copy()
    changed_membership.loc[changed_membership["symbol"].eq("SH600000"), "pool_status"] = "UNKNOWN"
    with pytest.raises(ValueError, match="与点时成员状态不一致"):
        _fixed_pool_daily_rows(
            candidate_audit=changed_membership, sealed_ranking=ranking, bars=bars, universe=universe,
            window_audit=window, config=config, signal_date=signal_date, previous_rank_by_symbol=None,
        )

    wrong_period = config | {"strategy": config["strategy"] | {"lookback_sessions": 20}}
    with pytest.raises(ValueError, match="动量周期与配置不一致"):
        _fixed_pool_daily_rows(
            candidate_audit=audit, sealed_ranking=ranking, bars=bars, universe=universe,
            window_audit=window, config=wrong_period, signal_date=signal_date, previous_rank_by_symbol=None,
        )

    changed_ranking = ranking.copy()
    changed_ranking.loc[0, "rank"] = 2
    with pytest.raises(ValueError, match="与封存排名不一致"):
        _fixed_pool_daily_rows(
            candidate_audit=audit, sealed_ranking=changed_ranking, bars=bars, universe=universe,
            window_audit=window, config=config, signal_date=signal_date, previous_rank_by_symbol=None,
        )
