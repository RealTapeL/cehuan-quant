"""研究 CLI 参数契约的回归测试。

这些测试从正式命令树解析参数，确保研究服务移出 main.py 后命令名称、
默认值、必填项和显式模型模式要求保持稳定。
"""

from cehuan.cli.main import _parser
from cehuan.cli.research import (
    handle_paper_ranking_review,
    handle_real_summary_research,
    handle_research_cycle,
)


def test_research_cycle_cli_contract_is_registered() -> None:
    args = _parser().parse_args(["research-cycle", "--objective", "synthetic check"])

    assert args.output == "outputs/research-cycles"
    assert args.scenario == "partial_fill"
    assert args.model_mode is None
    assert args.command_handler is handle_research_cycle


def test_real_summary_research_requires_llm_mode_contract() -> None:
    args = _parser().parse_args(["real-summary-research"])

    assert args.model_mode == "llm"
    assert args.output == "outputs/real-market-research"
    assert args.summary is None
    assert args.command_handler is handle_real_summary_research


def test_paper_ranking_review_requires_explicit_llm_and_ranking_directory() -> None:
    args = _parser().parse_args([
        "paper-ranking-review",
        "--ranking-dir", "rankings/run-1",
        "--model-mode", "llm",
    ])

    assert args.ranking_dir == "rankings/run-1"
    assert args.output == "outputs/paper-ranking-reviews"
    assert args.command_handler is handle_paper_ranking_review
