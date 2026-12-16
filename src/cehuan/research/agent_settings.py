"""研究 Agent 的共享设置读取。

本模块负责定位并解析研究 Agent 的 TOML 配置，供研究周期、排名复盘和
每日简报入口共用；模型选择和请求审计仍由 ``research_agent`` 负责。
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any


DEFAULT_AGENT_CONFIG = Path(__file__).resolve().parents[3] / "configs" / "research_agent.toml"


def read_agent_settings(path: str | Path | None = None) -> dict[str, Any]:
    """读取 Agent 设置文件并返回 ``[agent]`` 表。

    ``path`` 为空时使用项目默认配置；缺少文件、TOML 无效或没有
    ``[agent]`` 表时保留底层异常或抛出 ``ValueError``。
    """
    config_path = Path(path).expanduser().resolve() if path else DEFAULT_AGENT_CONFIG
    with config_path.open("rb") as handle:
        settings = tomllib.load(handle)
    agent = settings.get("agent")
    if not isinstance(agent, dict):
        raise ValueError("research agent TOML 必须包含 [agent]")
    return agent
