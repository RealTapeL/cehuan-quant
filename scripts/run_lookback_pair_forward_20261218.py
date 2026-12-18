"""在冻结日期自动执行 10 日/20 日配对纸面实验。

本脚本由一次性 systemd 用户定时器启动，只在 2026-12-18 15:06 后调用既有
BaoStock 采集器，按登记时间最多续跑两次，并且只有采集封存为 READY 后才调用
配对排名 CLI。失败时保留采集器的 NEEDS_DATA 产物，不补日期、不换源、不换股。
"""
from __future__ import annotations

from datetime import date, datetime, time
import json
from pathlib import Path
import subprocess
import sys
import time as sleep_time
from typing import Any
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
SHANGHAI = ZoneInfo("Asia/Shanghai")
EXPERIMENT = "lookback-10-vs-20-forward-20261218-v1"
FREEZE = ROOT / "data/private/experiments" / EXPERIMENT / "registration-freeze.json"
POOL = ROOT / "data/private/experiments/forward-small-20261106-akshare-v1/selected_pool.csv"
CONFIG = ROOT / "configs/default.toml"
IDENTITY = ROOT / "configs/security_identity_events.csv"
RUN_ROOT = ROOT / "data/private/experiments" / EXPERIMENT / "run-20261218-v1"
CAPTURE = RUN_ROOT / "capture"
RANKING = RUN_ROOT / "ranking"
UV = Path("/home/lsy/.local/bin/uv")


def _wait_until(at: time) -> None:
    """等到当日上海时间指定阶段；如果已经错过则立即返回，由采集器记录窗口失败。"""
    target = datetime.combine(date(2026, 12, 18), at, tzinfo=SHANGHAI)
    while datetime.now(SHANGHAI) < target:
        sleep_time.sleep(min(10.0, max(0.1, (target - datetime.now(SHANGHAI)).total_seconds())))


def _json_from_output(output: str) -> dict[str, Any] | None:
    """从 CLI 输出中提取其 JSON 对象；供应商登录提示可能出现在对象之前。"""
    decoder = json.JSONDecoder()
    for index, character in enumerate(output):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(output[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "status" in value:
            return value
    return None


def _run(command: list[str]) -> tuple[int, dict[str, Any] | None]:
    """运行一条既有 CLI 命令，并将输出保留在 systemd journal。"""
    result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, check=False)
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="")
    return result.returncode, _json_from_output(result.stdout)


def _capture(resume: bool) -> dict[str, Any] | None:
    command = [
        str(UV), "run", "cehuan", "lookback-pair-capture",
        "--signal-date", "2026-12-18",
        "--registration-freeze", str(FREEZE),
        "--config", str(CONFIG),
        "--pool", str(POOL),
        "--output-dir", str(CAPTURE),
    ]
    if resume:
        command.append("--resume")
    _, result = _run(command)
    return result


def _rank() -> int:
    command = [
        str(UV), "run", "cehuan", "lookback-pair-rank",
        "--data", str(CAPTURE / "bars.csv"),
        "--calendar", str(CAPTURE / "trading-calendar.csv"),
        "--universe", str(CAPTURE / "point-in-time-universe.csv"),
        "--pool", str(POOL),
        "--capture-manifest", str(CAPTURE / "capture-manifest.json"),
        "--registration-freeze", str(FREEZE),
        "--identity-events", str(IDENTITY),
        "--config", str(CONFIG),
        "--signal-date", "2026-12-18",
        "--output-dir", str(RANKING),
    ]
    code, result = _run(command)
    return 0 if code == 0 and result and result.get("status") == "CAPTURED_FORWARD_RANKING_ONLY" else 2


def main() -> int:
    """按冻结的首采、两次重试时点运行采集；成功封存后立即配对排名。"""
    if not UV.is_file():
        print(f"uv 不存在：{UV}", file=sys.stderr)
        return 2
    if not FREEZE.is_file():
        print(f"冻结登记不存在：{FREEZE}", file=sys.stderr)
        return 2
    if RUN_ROOT.exists():
        print(f"实验输出已存在，拒绝覆盖：{RUN_ROOT}", file=sys.stderr)
        return 2

    for index, attempt_time in enumerate((time(15, 6), time(15, 20), time(15, 35))):
        _wait_until(attempt_time)
        result = _capture(resume=index > 0)
        if result is None:
            print("采集 CLI 未返回可识别状态；保留已写入的审计文件，不运行排名。", file=sys.stderr)
            return 2
        status = result.get("status")
        if status == "CAPTURED_INPUTS_READY":
            return _rank()
        if not str(status).startswith("PARTIAL_CAPTURE_RETRY_"):
            print(f"采集未就绪（{status}）；不运行排名。", file=sys.stderr)
            return 2
    print("三次登记请求窗口后仍未封存为 READY；保留 NEEDS_DATA，不运行排名。", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
