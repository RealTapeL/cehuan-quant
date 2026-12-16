# Python 内部接口审查与整治顺序（2026-12-15）

## 范围与判断方法

本次静态盘点覆盖 `src/cehuan/` 70 个、`scripts/` 15 个、`tests/` 46 个和 `examples/` 2 个 Python 文件，共 133 个；其中有 498 个以单下划线开头的函数或方法。检查了模块导入、函数调用、`pyproject.toml` 与 `src/cehuan/cli/main.py` 的 CLI 注册，以及脚本的 `main()` 入口。单下划线本身不是问题；以下只列具体维护成本。静态调用计数不能判定死代码，回调、测试夹具及动态调用仍需逐项核对。

主仓库审查起点是 `develop@3be110f`，工作区已有每日简报的 3 个未提交文件，本次不丢弃。12 月 17 日实验另有兼容 worktree；其登记绑定 `baostock_adapter.py`、`forward_ranking.py`、`strategy.py`、配置、日历及来源文件的 SHA-256。本批不改这些文件、兼容 worktree 或私有冻结输入。

## 按影响排序

| 顺序 | 文件、函数及真实调用方 | 维护成本与处置 |
|---|---|---|
| 1（本批） | `src/cehuan/research/real_summary_research.py::_proposal_review()` 由同模块的真实摘要运行入口与 `daily_research_brief.py::run_daily_research_brief()` 调用；它又跨模块调用 `controlled_experiments.py::_apply_one_change()`。 | 提案准入规则的解释在摘要入口，而参数白名单、类型/范围及配置映射在实验器；改一个准入规则要读两个业务模块，简报还依赖摘要入口私有实现。将审查函数移到实验器，公开稳定的 `review_research_proposal()`；`_apply_one_change()` 仍留作实验器内部细节。更新两入口和测试。 |
| 2 | `research_cycle.py::_read_settings()` 被 `research_cycle.py::run_research_cycle()`、`real_summary_research.py::run_real_summary_research()`、`paper_ranking_review.py::run_paper_ranking_review()`、`h1_model_review.py` 和 `daily_research_brief.py::run_daily_research_brief()` 调用。 | 配置读取归研究周期编排器所有，四个独立入口依赖其私有函数。下一批移至模型设置模块并公开读取接口；保留 TOML 校验和默认路径行为。该函数封装了真实的文件解析与校验，不应简单删除。 |
| 3（冻结实验后） | `data/baostock_adapter.py::_canonical_vendor_symbol()` 被 `universe_snapshot.py` 和 `universe_import.py` 跨模块导入，适配器内部也调用；`universe_snapshot.py` 还导入同适配器的 `_parse_date()`；`daily_paper_run.py::_canonical_vendor_symbol()` 由本模块采集验证调用，语义相近但实现范围不同。 | 证券代码规范化改动可能影响快照、导入、每日采集三处，且 SH 指数/BJ/反向点号的处理存在差别。先以现有案例明确兼容语义，再提炼公共供应商代码和日期解析接口；冻结适配器源码哈希解除约束前不改。不能机械地把两个函数合并。 |
| 4 | `daily_research_brief.py::_fixed_pool_daily_rows()` 由 `run_daily_research_brief()` 调用，重算 `signals/strategy.py::add_momentum()` 与 `rank_precomputed_day()`；`forward_ranking.py::create_paper_ranking_artifact()` 已生成封存排名。 | 每日解释表与排名器分别执行候选准入，未来状态、阈值或排序规则变化时可能出现报告与封存排名不一致。后续让排名产物提供逐股原因或在排名模块提供稳定的解释接口，简报只消费经哈希验证的结果；需先固定输出契约和对照测试。 |
| 5 | `signals/plan.py` 导入 `baseline_readiness.py::_git_state()`；由计划生成入口间接调用。 | 计划模块依赖审计模块的私有 Git 元数据采集方式。可在非冻结批次提炼版本信息公共接口；当前函数包含环境失败时的降级语义，保留该语义。 |
| 6（低优先级） | `backtest/engine.py::_normalized_event_table_digest()` / `_normalized_table_digest()` 调用同模块导入的规范摘要函数；`market_rules.py::_clean_text()` 与 `fee_schedule.py::_clean_text()` 各自被本模块规范化器调用。 | 前者是薄透传层，后者是两处完全相同的文本清理。仅在相关口径要修改时合并；摘要函数虽薄但命名标示事件与普通表的不同契约，先核对 checkpoint 兼容性。不要为减少下划线而改冻结摘要算法。 |
| 保留 | `forward_ranking.py::_build_h1_ranking_comparison()` 由 `create_paper_ranking_artifact()` 调用，测试直接验证；`signals/plan.py::_confirmed_stock_members()` 由计划入口调用；`scripts/` 中审计和运行脚本的 `_...` 辅助函数由各脚本 `main()`/`build_*()` 调用；`tests/` 内 `_...` 多为夹具构造器。 | 这些函数封装窗口检查、点时成员或脚本内部细节，有明确所属模块。测试对白盒边界的直接导入可留，逐步增加正常 CLI 路径的回归验证；不据单下划线或静态“未调用”结果删除。`examples/` 两个入口均为 `main()`，无跨模块私有依赖。 |

## 本批完成判据

两条研究入口通过同一公开提案审查接口；已支持、过时参数与不支持规则的返回状态不变。运行相关测试、全量测试和 CLI `--help` 入口检查。提交只包含该调用链与本审查文档；已有每日简报未提交内容保持原状。没有新增数据请求、模型调用或券商功能。

## 代码格式核对：重构前记录（2026-12-16）

本节只记录核对结果，不改转换函数。对照的实现为 `data/canonical.py::canonical_symbol()`、`data/baostock_adapter.py::_canonical_vendor_symbol()` 和 `research/daily_paper_run.py::_canonical_vendor_symbol()`；调用关系为 `universe_snapshot.py`/`universe_import.py` 调用 BaoStock 私有实现，每日采集调用其本地副本，其他规范行情入口调用通用函数。

| 输入格式 | 通用 `canonical_symbol` | BaoStock 规范器 | 每日采集规范器 | 现有测试 |
|---|---|---|---|---|
| `600519`、`SH600519`、`600519.SH`、`sh.600519` | 均为 `SH600519` | 均为 `SH600519` | 均为 `SH600519` | 仅 BaoStock 测试覆盖 `sh.600519`；核心测试覆盖纯码、前缀和后缀 |
| `000001`、`SZ000001`、`000001.SZ` | 均为 `SZ000001` | 均为 `SZ000001` | 均为 `SZ000001` | 核心测试覆盖后缀；BaoStock 测试覆盖 `sz.000001` |
| `SH.000001` | 保持 `SH.000001`（未识别前缀点号） | `SH000001` | `SH000001` | BaoStock 测试目前未覆盖该指数冲突形式 |
| `000001.SH` | `000001`（显式 SH 后缀因代码推断冲突而丢失交易所） | `SH000001` | `000001` | 未覆盖；与 `SH000001` 的明确指数形式结果不一致 |
| `sh.000300` / `000300.SH` | 前者保留 `SH.000300`，后者变成 `000300` | 两者均为 `SH000300` | 前者为 `SH000300`，后者为 `000300` | BaoStock 测试仅覆盖前者；其他两种没有覆盖 |
| `830799.BJ` | `BJ830799` | `BJ830799` | `BJ830799` | 核心测试覆盖通用函数 |
| `bj.830799` | 保持 `BJ.830799` | `BJ830799` | 保持 `BJ.830799` | 没有覆盖 |

主要维护风险是带市场后缀的显式代码与带点号的供应商前缀目前不对称；沪市指数 `SH000001`、`SH000300` 又必须区别于深市同号普通代码。项目数据契约说明六位码与 `.SH/.SS/.SZ/.BJ` 会统一，但未说明 `SH.000xxx`、`000xxx.SH` 的指数语义。因而不能直接把三实现机械替换成单个函数。现有 `tests/test_baostock_adapter.py`、`tests/test_core_workflow.py`、`tests/test_universe_import.py` 是主要回归入口，尚缺显式指数冲突、BJ 点号前缀、SS 别名、错误格式和三实现交叉一致性矩阵。

lookback 兼容 worktree 当前为 `experiment/lookback-registered-adapter@95e7cb5`，干净；其冻结登记仍绑定适配器源码。2026-12-17 观察运行及结果封存后，重构应在主 `develop` 单独批次实施，并先增加上述格式矩阵测试；兼容 worktree 中的旧适配器与登记输入保持原样。
