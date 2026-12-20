# AGENTS.md

本文件约束所有在本仓库工作的编码 Agent。开始前先读：
docs/research-protocol.md、docs/experiments-index.md、docs/architecture.md。
有冲突时，以本文件为准。

## 项目是什么
策环（cehuan-quant）：本地 A 股日频量化研究。链路是
冻结数据 → 登记假设 → 一次实验 → 三关判定 → 人工交易 → 复盘。
目前没有通过验证的策略。任何“有效/可交易”的说法必须对应
docs/experiments-index.md 中的一条记录。

## 硬边界（不许做）
- 不接券商、不自动下单、不生成真实委托；华泰只由用户手动操作。
- 不提交密钥、账户、cookie、私有行情/快照；data/private/** 与 outputs/** 不进 Git。
- 不改冻结快照、股票池、交易日历、旧实验目录；不覆盖旧 run。
- 不重跑已关闭或 MISSED_NOT_EXECUTED 的实验；历史不得补成前瞻。
- 不通过删事件、传空表、改配置、删成员来绕过校验（包括 ledger 的
  identity_events / corporate_actions guard）。
- 用户没明确要求时，不调用真实 LLM、不抓行情、不跑付费任务。
- --diagnostic / --formal / 模拟 / 真实 / 目标变化不得混写；
  没有 readiness 就写 NOT_READY。
- 不把 outputs 里旧 run 的指标说成本次结果。

## 唯一的研究逻辑（三关）
1. 写死假设：机制、信号、可执行的多头组合、一个主指标、判据、停止规则。
2. 第 1 关：横截面有信号（IC / 十分位）——只算“值得再测”。
3. 第 2 关：可执行多头、扣成本、对同池等权基准有正超额。
4. 第 3 关：未来数据的预先登记确认。
5. 任一关不过 = rejected，关掉这条线：不改窗口、不改分组、不改测量再救。
6. 所有尝试都进 docs/experiments-index.md；禁止无登记的多假设搜索。
   已关闭的候选见 experiments-index（20 日动量 Top5、R5 短期反转 Top5）。
7. IC 高、多空差好、没扣费、没跑赢基准 —— 都不算有策略。

## 代码边界（重构目标）
- 一份数据：只从带哈希的 Dataset 读；引擎不准直接 pd.read_csv 原始文件。
- 一个窗口：evaluation window 是 Dataset/StudySpec 的字段，只定义一次，所有模式一致。
- 一个资格：点时 status_is_buy_eligible(..., require_order_rules=False)；
  不再出现第二套资格/过滤。
- 一个账本：ledger_v2 是唯一账本；legacy / ledger_shadow 是待删除历史路径，
  不要再给它们加功能。
- 一个入口：StudySpec → run → Result 一条路；旧的 per-experiment CLI 不再扩大。
- 一个结果状态：PASS / REJECTED / INCONCLUSIVE / BLOCKED(reason)；
  缺数据必须显式 BLOCKED，不能静默。
- 跨模块不 import _private；不复制粘贴同一段逻辑。

## 改动流程
1. 改之前先说清：改什么、不改什么、怎么证明没改坏。
2. 行为等价重构：改前存 golden 产物（含 SHA-256），改后逐字节对比；
   一阶段一 commit。
3. 每批都跑 uv run pytest -q，报告通过数；git diff --check。
4. 新行为先写测试；新实验状态写进 docs/experiments-index.md。
5. 大改前写一页 plan 回报；没确认不要重写全部。
6. 一次 commit 只做一件事：重构和功能不能混。
7. 不许为了让测试变绿而改弱、删除既有断言；新行为另加测试。
8. 不 force push、不改写已推送历史。

## 常用
- 测试：uv run pytest -q（Python 3.11，uv）
- CLI：uv run cehuan <command>
- 数据不提交；口径见 docs/data-contract.md、docs/architecture.md
