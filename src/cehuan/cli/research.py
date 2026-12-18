"""研究类命令的参数注册与 CLI 编排。

本模块把 research-cycle、真实摘要研究和封存排名复盘交给各自研究服务，
负责维持命令行参数、产物清单读取、简洁运行摘要和原有退出码；不实现模型调用或研究校验。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from cehuan.research.paper_ranking_review import run_paper_ranking_review
from cehuan.research.real_summary_research import run_real_summary_research
from cehuan.research.research_cycle import run_research_cycle


def register_research_commands(add_parser) -> None:
    """向 CLI 子命令注册表添加研究命令。

    参数：`add_parser` 是 argparse 子解析器的注册方法。
    返回：无。副作用：向解析器注册三个命令，并绑定本模块的命令处理器。
    """
    research_cycle = add_parser(
        "research-cycle", help="运行结构化研究 Agent、受控合成对照、合成复盘和下一轮假设",
    )
    research_cycle.add_argument("--objective", required=True, help="本周期研究目标，不要包含账户凭据或原始账户记录")
    research_cycle.add_argument("--output", default="outputs/research-cycles", help="私有研究产物根目录")
    research_cycle.add_argument("--scenario", choices=[
        "partial_fill", "no_fill", "duplicate_import", "partial_fill_cancelled", "modified_plan", "missing_positions",
    ], default="partial_fill")
    research_cycle.add_argument("--agent-config", help="研究 Agent 模型与预算配置 TOML")
    research_cycle.add_argument("--model-mode", choices=["auto", "stub", "llm"], help="覆盖模型模式；auto 仅在凭据齐全时调用配置模型")
    research_cycle.set_defaults(command_handler=handle_research_cycle)

    real_summary = add_parser(
        "real-summary-research",
        help="从已有 BaoStock 审计摘要生成一份真实行情研究假设；只允许显式 LLM 模式，不运行回测",
    )
    real_summary.add_argument(
        "--model-mode", choices=["llm"], default="llm", help="真实摘要研究要求显式 LLM 模式，不会回退 stub",
    )
    real_summary.add_argument(
        "--output", default="outputs/real-market-research", help="Git 忽略的私有研究产物根目录",
    )
    real_summary.add_argument(
        "--summary", help="可选：复用已冻结的 outputs/market_summary.json，并复核其全部来源哈希",
    )
    real_summary.add_argument("--agent-config", help="研究 Agent 模型与预算配置 TOML")
    real_summary.set_defaults(command_handler=handle_real_summary_research)

    paper_review = add_parser(
        "paper-ranking-review",
        help="复核已封存纸面排名并生成每日中文报告；仅显式 LLM，不抓行情或重跑排名",
    )
    paper_review.add_argument("--ranking-dir", required=True, help="已封存 FORWARD_PAPER 排名目录")
    paper_review.add_argument("--capture-manifest", help="对应输入抓取清单；默认读取排名运行清单记录的路径")
    paper_review.add_argument("--output", default="outputs/paper-ranking-reviews", help="Git 忽略的独立复盘产物根目录")
    paper_review.add_argument("--agent-config", help="研究 Agent 模型与预算配置 TOML")
    paper_review.add_argument("--model-mode", choices=["llm"], required=True, help="必须显式指定 llm；不会回退 stub")
    paper_review.set_defaults(command_handler=handle_paper_ranking_review)


def handle_research_cycle(args: argparse.Namespace, repo_root: Path) -> int:
    """运行合成研究周期并打印稳定的 CLI 摘要。

    `output` 相对路径按仓库根目录解释，与旧 CLI 一致。模型模式、场景和
    产物字段由研究服务与其 manifest 决定；本处理器只汇总结果，不推断策略效果。
    可能抛出研究服务的输入、模型或产物读取异常，由 CLI 顶层统一转为原有错误输出。
    """
    output_root = Path(args.output).expanduser()
    if not output_root.is_absolute():
        output_root = repo_root / output_root
    run_dir = run_research_cycle(
        output_root=output_root,
        objective=args.objective,
        scenario=args.scenario,
        agent_config_path=args.agent_config,
        model_mode=args.model_mode,
    )
    manifest = json.loads((run_dir / "research_cycle_manifest.json").read_text(encoding="utf-8"))
    print(json.dumps({
        "research_cycle_id": manifest["research_cycle_id"],
        "output_dir": str(run_dir),
        "classification": manifest["classification"],
        "model_mode": manifest["model"]["selected_mode"],
        "model": manifest["model"]["model"],
        "model_calls": manifest["model"]["call_count"],
        "candidate_experiment_status": manifest["candidate_experiment_status"],
        "formal_baseline": manifest["formal_baseline"],
        "broker_connected": manifest["broker_connected"],
        "orders_generated": manifest["orders_generated"],
    }, ensure_ascii=False, indent=2))
    return 0


def handle_real_summary_research(args: argparse.Namespace, repo_root: Path) -> int:
    """调用真实行情摘要研究服务并打印其审计状态。

    输出和摘要路径的解析口径由 `run_real_summary_research` 保持原样；
    这里不将其改写为仓库相对路径，避免改变历史 CLI 的路径语义。
    缺失配置、来源校验失败或模型响应拒绝时，服务返回的状态决定退出码。
    """
    run_dir = run_real_summary_research(
        output_root=args.output,
        agent_config_path=args.agent_config,
        summary_path=args.summary,
    )
    manifest = json.loads((run_dir / "research_manifest.json").read_text(encoding="utf-8"))
    print(json.dumps({
        "research_id": manifest["research_id"],
        "output_dir": str(run_dir),
        "classification": manifest["classification"],
        "status": manifest["status"],
        "model_mode": manifest["model"]["selected_mode"],
        "provider": manifest["model"].get("provider"),
        "model": manifest["model"].get("model"),
        "model_calls": manifest["model"].get("call_count", 0),
        "token_usage": manifest["model"].get("usage"),
        "token_usage_total": manifest["model"].get("usage_total"),
        "token_usage_by_attempt": manifest["model"].get("usage_by_attempt"),
        "cost_status": manifest["model"].get("cost_status"),
        "formal_baseline": manifest["formal_baseline"],
        "backtest_run": manifest["backtest_run"],
        "broker_connected": manifest["broker_connected"],
        "orders_generated": manifest["orders_generated"],
    }, ensure_ascii=False, indent=2))
    return 0 if str(manifest["status"]).startswith("COMPLETED_REAL_LLM") else 2


def handle_paper_ranking_review(args: argparse.Namespace, repo_root: Path) -> int:
    """复盘既有封存排名并按 manifest 状态返回 CLI 退出码。

    此入口只调用研究复盘服务，不抓行情、不重算排名。摘要保留 provider、
    模型、请求次数、重试、usage 和正式基线门控字段；审计正文继续由服务写入独立目录。
    """
    run_dir = run_paper_ranking_review(
        ranking_dir=args.ranking_dir,
        capture_manifest_path=args.capture_manifest,
        output_root=args.output,
        agent_config_path=args.agent_config,
    )
    manifest = json.loads((run_dir / "review-manifest.json").read_text(encoding="utf-8"))
    model = manifest["model"]
    print(json.dumps({
        "review_id": manifest["review_id"],
        "output_dir": str(run_dir),
        "report": str(run_dir / "research-report.md"),
        "status": manifest["status"],
        "model_mode": model["requested_mode"],
        "provider": model.get("provider"),
        "model": model.get("model"),
        "model_calls": model.get("call_count", 0),
        "retry_count": model.get("retry_count", 0),
        "token_usage": model.get("usage"),
        "cost_status": model.get("cost_status"),
        "formal_baseline": manifest["formal_baseline"],
        "broker_connected": manifest["broker_connected"],
        "orders_generated": manifest["orders_generated"],
    }, ensure_ascii=False, indent=2))
    return 0 if manifest["status"] == "COMPLETED_REAL_LLM_REVIEW" else 2
