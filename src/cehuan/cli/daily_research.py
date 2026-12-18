"""注册每日纸面采集和研究简报命令，处理各自的路径与终端输出。"""

from __future__ import annotations

from argparse import ArgumentParser, Namespace
from collections.abc import Callable
import json
from pathlib import Path

from cehuan.research.daily_paper_run import run_daily_paper_workflow
from cehuan.research.daily_research_brief import run_daily_research_brief


def register_daily_research_commands(add_parser: Callable[..., ArgumentParser]) -> None:
    """在主命令行注册每日研究命令及对应处理函数。"""
    daily_brief = add_parser(
        "daily-research-brief",
        help="从最近已完成交易日的封存纸面排名生成研究简报；不采集行情、不回测、不下单",
    )
    daily_brief.add_argument("--calendar", required=True, help="当前交易日历 CSV；优先使用带同目录 capture-manifest 的冻结文件")
    daily_brief.add_argument("--ranking-root", default="data/private/experiments", help="搜索封存 FORWARD_PAPER 排名的私有目录")
    daily_brief.add_argument("--output", default="outputs/daily-research-briefs", help="Git 忽略的每日简报产物目录")
    daily_brief.add_argument("--config", default="configs/default.toml", help="只读的基线配置")
    daily_brief.add_argument("--agent-config", help="研究 Agent 模型配置 TOML")
    daily_brief.add_argument("--model-mode", choices=["stub", "llm"], required=True, help="显式选择流程 Stub 或真实 LLM；数据不新鲜时不会请求模型")

    daily_paper = add_parser(
        "daily-paper-run",
        help="北京时间 18:30 后先探测当日输入，再为固定 10 只研究池采集 21 日数据并生成纸面排名",
    )
    daily_paper.add_argument("--pool", default="data/private/experiments/forward-small-20261106-akshare-v1/selected_pool.csv", help="固定 10 只流程试运行池；代码和顺序必须匹配已登记名单")
    daily_paper.add_argument("--config", default="configs/default.toml", help="只读当前基线配置；本命令不修改")
    daily_paper.add_argument("--identity-events", help="默认读取配置中的证券身份事件文件")
    daily_paper.add_argument("--output-root", default="data/private/experiments/daily-paper-runs", help="每次写入新的 Git 忽略私有目录")
    daily_paper.add_argument("--brief-output", default="outputs/daily-research-briefs", help="每日简报写入 Git 忽略的 outputs/ 目录")
    daily_paper.add_argument("--agent-config", help="研究 Agent 模型配置 TOML")
    daily_paper.add_argument("--model-mode", choices=["stub", "llm"], required=True, help="显式选择；只在采集、窗口、状态、来源哈希和排名全部通过后才可能调用")
    daily_brief.set_defaults(command_handler=_run_daily_brief)
    daily_paper.set_defaults(command_handler=_run_daily_paper)


def _repo_path(value: str, repo_root: Path) -> Path:
    path = Path(value).expanduser()
    return (path if path.is_absolute() else repo_root / path).resolve()


def _run_daily_brief(args: Namespace, repo_root: Path) -> int:
    brief_output = _repo_path(args.output, repo_root)
    if not brief_output.is_relative_to((repo_root / "outputs").resolve()):
        raise ValueError("每日研究简报必须写入 Git 忽略的 outputs/ 目录")
    run_dir = run_daily_research_brief(
        calendar_path=args.calendar,
        ranking_root=args.ranking_root,
        output_root=brief_output,
        model_mode=args.model_mode,
        agent_config_path=args.agent_config,
        config_path=args.config,
    )
    manifest = json.loads((run_dir / "brief-manifest.json").read_text(encoding="utf-8"))
    print(json.dumps({
        "run_id": manifest["run_id"],
        "output_dir": str(run_dir),
        "report": str(run_dir / "daily-brief.md"),
        "status": manifest["status"],
        "signal_date": manifest["signal_date"],
        "model_mode": manifest["model"].get("selected_mode"),
        "model": manifest["model"].get("model"),
        "model_calls": manifest["model"].get("call_count", 0),
        "token_usage": manifest["model"].get("usage"),
        "formal_baseline": manifest["formal_baseline"],
        "broker_connected": manifest["broker_connected"],
        "orders_generated": manifest["orders_generated"],
    }, ensure_ascii=False, indent=2))
    return 0 if manifest["status"].startswith("COMPLETED") else 2


def _run_daily_paper(args: Namespace, repo_root: Path) -> int:
    output_root = _repo_path(args.output_root, repo_root)
    private_root = (repo_root / "data" / "private").resolve()
    if private_root not in output_root.parents:
        raise ValueError("daily-paper-run 的 output-root 必须位于 Git 忽略的 data/private/ 下")
    brief_root = _repo_path(args.brief_output, repo_root)
    ignored_output_root = (repo_root / "outputs").resolve()
    if ignored_output_root not in brief_root.parents:
        raise ValueError("daily-paper-run 的 brief-output 必须位于 Git 忽略的 outputs/ 下")
    run_dir = run_daily_paper_workflow(
        output_root=output_root,
        pool_path=_repo_path(args.pool, repo_root),
        config_path=_repo_path(args.config, repo_root),
        identity_events_path=_repo_path(args.identity_events, repo_root) if args.identity_events else None,
        brief_output_root=brief_root,
        agent_config_path=_repo_path(args.agent_config, repo_root) if args.agent_config else None,
        model_mode=args.model_mode,
    )
    manifest_path = run_dir / "daily-run-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    print(json.dumps({
        "run_id": manifest["run_id"],
        "output_dir": str(run_dir),
        "report": str(run_dir / "daily-run-report.md"),
        "status": manifest["status"],
        "signal_date": manifest["signal_date"],
        "capture_status": manifest.get("capture_manifest_status", manifest.get("status")),
        "ranking_generated": manifest.get("rankings_generated", False),
        "ranking_path": manifest.get("ranking_manifest_path"),
        "brief_path": manifest.get("brief_path"),
        "model_mode": manifest.get("model_mode"),
        "model_calls": manifest.get("model_calls", 0),
        "llm_request_count": manifest.get("llm_request_count", 0),
        "token_usage": manifest.get("model_usage"),
        "formal_baseline": manifest.get("formal_baseline", "NOT_READY"),
        "broker_connected": manifest.get("broker_connected", False),
        "orders_generated": manifest.get("orders_generated", False),
        "blocking_reasons": manifest.get("blocking_reasons", []),
    }, ensure_ascii=False, indent=2))
    return 0 if str(manifest["status"]).startswith("COMPLETED") else 2
