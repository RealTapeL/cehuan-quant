# 回测 canonical dataset 设计

## 1b 当前阻断（2026-12-21）

`BLOCKED(PROVENANCE)`：工作区中的 builder 对预热名单、评价名单和原始行情已开始绑定各自快照清单，四股复核包也已开始使用 `review_package` 来源类型；但其余部分文件及派生产物仍沿用调用方传入的同一个 `snapshot_id`，不能证明它们各自的真实来源。来源绑定尚未完成；当前代码不可用于封存 dataset，未进入 dataset 构建及 golden 对照。测试通过不代表本项证据完整。正式基线仍为 `NOT_READY`。

2026-12-21 补充：开发者指定逐文件 `source.kind` 为 `snapshot`、`review_package`、`audit_artifact`、`derived`、`repo_file` 或 `not_provided`；只有快照来源记录其实际 `snapshot_id` 与 manifest SHA-256，派生产物记录生成器、父项角色及散列和代码提交。loader 必须按来源类型核验并拒绝未知类型，无真实来源时阻断。四股兼容样本的行情及日历散列与三年审计行情及行情快照日历不一致；开发者已确认这两个文件作为例外标记为 `review_package` 并核对复核包的 `frozen_inputs`，研究 dataset 仍按对应审计和快照来源登记。来源类型的实现及验证完成后才能运行该 golden。

| 接口边界 | 本批约束 |
|---|---|
| 输入与校验 | 用户提供的路径及 JSON 均不可信；检查来源类型、快照或复核清单哈希、成员和窗口，缺失或不符则 `BLOCKED`。 |
| 大文件 | 行情和成员逐行处理，以磁盘 SQLite 核对；不复制 1.5GB 成员文件，不同时将完整行情和成员表载入内存。规模和峰值内存须另行实测。 |
| 输出 | 仅新目录；已有目标拒绝，临时目录完成检查后原子发布。符号链接与来源路径不符应拒绝。 |
| 外部服务 | 本批构建和测试不联网、不调用 LLM；仅用户明确要求的 Git push 联网。 |
| guard 与失败退路 | 不改事件、断言或 readiness；保留现有 ledger guard，来源不足、预热不交易未实现或对照不符时停止并记录。 |

状态：已评审的实施方案；本批先迁移 `backtest`。`baseline_diagnostics` 与 readiness 暂不改代码；后续从同一 dataset 加载及复核。数据和结果留在本机，不改变冻结快照或旧实验。

## 数据集目录与寻址

默认不复制大文件。dataset 目录只放 `manifest.json`、`quality.json`、`bar_phase.csv` 等新派生的小文件；manifest 的 `files` 逐项记录路径、SHA-256、角色、按类型描述的真实来源、行数、日期范围和证据状态。快照来源记录实际 `snapshot_id` 和来源 manifest 散列；复核包、审计产物、派生产物、仓库文件和未提供项使用各自的来源类型，不伪造快照 ID。大文件引用已有冻结路径；同文件系统允许 hardlink，但原文件及链接均须受只读约束并在使用前后验证哈希，不能因为链接而修改源文件。外部路径必须解析为经登记的冻结源，防止路径替换、符号链接逃逸和误读不相关文件。

来源包括规范行情、逐日 membership、交易日历、身份事件、公司行动、规则、费率和各源 manifest；缺失项明确记 `NOT_PROVIDED` 及阻断原因，不能用空表代替覆盖证明。membership 仅是构建与审计时的证据：资格由 builder 核验一次，loader 运行时不加载 membership、不再次过滤。逐行状态仍按既有 `status_is_buy_eligible(..., require_order_rules=False)` 判定。

manifest 含 `schema_version`、生成器版本、各文件摘要与按类型记录的来源、来源口径、日期范围、检查结果、未解决缺口和 `dataset_id`。`dataset_id` 为 manifest 规范 JSON 内容（排序键、UTF-8、无无关空白）去除 `dataset_id` 字段后 SHA-256；校验时重算。不得以自引用或可变的外部 StudySpec 做 ID 输入。StudySpec 放在目录外，绑定 manifest 文件字节 SHA-256 和 dataset_id。输出目录存在时拒绝覆盖，先在同级临时目录完成校验，再原子发布。

## 预热和质量

`bar_phase.csv` schema 固定为 `trade_date,phase`；`trade_date` 是 YYYY-MM-DD 开市日，每日唯一，`phase` 只能为 `WARMUP` 或 `EVALUATION`，与冻结日历及 StudySpec 的 `warmup_start/start/end` 一致。manifest 登记文件路径、行数和 SHA-256。拼好的唯一行情文件作为 dataset 的 bars，`quality.json` 的 `data_sha256` 必须绑定其完整字节；另保留预热与评价期的质量、成员证据和来源散列。

预热只计算信号，不交易、不纳入基准或评价指标；缺预热逐日成员证据、身份连续性或必要价格则 `BLOCKED`，不能使用评价日名单倒填。2022-12 原始行必须先与同期名单逐键核对后进入行情，不得把未核实行声明为成员。评价段使用已审计的过滤行情；若质量报告未绑定最终拼接文件，重算并绑定拼接文件的质量报告，不能沿用旧散列。历史可得时间、公告覆盖、税费及规则各自保持既有未核实状态。

## 第一版构建

`dataset-build` 第一版消费 `universe-audit-v3` 的已过滤行情、质量和来源 manifest，加原始行情快照 2022-12 的行与同期点时名单和冻结日历。以 CSV 分块读取与逐日期对账，记录每个源 SHA-256 和快照 ID；不把三年原始行情和完整成员表同时加载，也不重跑三年全量成员过滤。验证已有审计报告、过滤行情及来源快照间的哈希绑定；逐块检查重复键、缺失成员及预热证据。审计缺失、源哈希不符或同期名单不足即 BLOCKED；不得猜测或缩小样本。拼接会产生新行情大文件，作为明确登记的一次性派生文件，可放在冻结数据目录后由 manifest 引用；其余大文件不复制。分块过程必须保留原始列和稳定排序，并对输入/输出行数及散列对账。

## backtest 与 readiness

目标入口：`cehuan backtest --dataset <dir> ...`，或由绑定该 dataset 的 StudySpec 引用。loader 检查 dataset_id、manifest、各文件与 quality 的哈希、phase/window 和状态；不读取 membership 数据、不执行第二次成员过滤。本批 `backtest` 暂时保留旧数据 flags 并提示废弃，dataset 是新增入口；后续单独迁移旧调用方及测试后，再让旧 flags 报错并提示先构建 dataset。不得将旧参数悄悄转成未经证明的数据集。`baseline_diagnostics` 和 readiness 本轮不改，后续迁移时从相同 dataset 与 StudySpec 引用运行，readiness 验证同一 manifest、全部源文件和 quality 的绑定及对应证据，不建立另一套资格；hash 通过不代表公告内容或历史可得性已验证。继续保留 formal readiness、ledger 公司行动及身份事件 guard，不以数据封存替代正式资格。

## 迁移与验收

1. 先为 `backtest` 实现 builder、loader 和 CLI，不改账务/信号；报错明确且不修改任何源文件。测试涵盖哈希不符、遗漏成员、重复、缺预热证据、目标已存在和窗口边界。
2. 用证据完备的兼容 dataset 执行四股 ledger_v2 replay，对照预先封存的 9 项 golden 摘要（指标只排除预先指定的运行 ID、时间、耗时及 Git 元数据）；如果预热交易语义与旧 golden 冲突，明确阻断，不能伪造 phase 或修改基线。
3. 既有 534 项测试及断言不得削弱，新测试通过；`uv run pytest -q` 与 `git diff --check` 通过。旧 CLI 测试与立即废弃旧 flags 如有冲突，必须先明确兼容迁移方案，不能删除断言。
4. 后续依次迁移 `baseline_diagnostics` 和 readiness，使它们绑定同一 dataset 和 StudySpec，保留原有严谨证据校验；待新旧流程对照通过后再移除各自旧入口。正式基线保持 NOT_READY。
