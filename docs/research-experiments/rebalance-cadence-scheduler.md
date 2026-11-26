# 20 日与 10 日调仓间隔：纸面目标调度器

此入口只消费已经封存的逐日排名，不抓取行情、不重新计算动量、不模拟成交，也不计算收益。两组在共同的预定信号日使用同一份 20 日动量排名：20 日组在 D0/D20 更新；10 日组在 D0/D10/D20/D30 更新。非更新日沿用各自最近一次已知目标。

## 合成验收

在项目根目录运行：

```bash
RUN_ID="$(date +%Y%m%d-%H%M%S)"
uv run python -m cehuan.research.rebalance_cadence_paper \
  --synthetic-demo \
  --output-dir "outputs/research-experiments/rebalance-20-vs-10-forward-v1-synthetic-${RUN_ID}"
```

命令只写新的输出目录；目标目录已存在时拒绝覆盖。运行会生成：

- `continuous/daily-comparison.csv`：40 行 D0–D39 主对照表；
- `continuous/schedule-manifest.json`：数据类别、排名/配置散列、完成状态及安全边界；
- `continuous/schedule-checkpoint.json`：可校验的逐日续跑状态；
- `resumed/`：在 D14 后中断并恢复的结果；
- `empty-target-check/`：D10 有效空排名时保留空集合的边界验证；
- `missing-d10-check/`：D10 缺排名后 10 日组进入 UNKNOWN、D20 恢复，而整期保持 INCOMPLETE 的边界验证；
- `synthetic-acceptance.json`：对照、边界和恢复一致性检查汇总。

合成排名文件是调度器夹具，不是行情或策略研究结果。正常运行会拒绝覆盖目标目录，也要求完整的 40 个递增日期及每个排名的封存 SHA-256。真实 `FORWARD_PAPER` 排名还必须绑定登记冻结的 `configs/default.toml`（SHA-256 `f9acbd48df2f580bff52cc2aa2f16eefd2a89c029322431d24063978a46d0da4`）、20 日动量、20 日基线调仓设置和一致的窗口证券集合。预定日缺少排名时按 UNKNOWN 处理并令整期 INCOMPLETE；不填补、不缩池。

目标集合变化仅是调仓目标变化代理，不等于模拟订单、成交、换手率或收益。实验仍为小范围流程研究；正式基线 `NOT_READY`，有效策略与登记均不变。
