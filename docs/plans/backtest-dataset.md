# 回测 canonical dataset 设计

状态：已评审的实施方案；本批先迁移 `backtest`。`baseline_diagnostics` 与 readiness 暂不改代码；后续从同一 dataset 加载及复核。数据和结果留在本机，不改变冻结快照或旧实验。

## 数据集目录与寻址

默认不复制大文件。dataset 目录只放 `manifest.json`、`quality.json`、`bar_phase.csv` 等新派生的小文件；manifest 的 `files` 逐项记录冻结源文件或派生文件的路径、SHA-256、角色、上游 `snapshot_id`、行数、日期范围和证据状态。大文件引用已有冻结路径；同文件系统允许 hardlink，但原文件及链接均须受只读约束并在使用前后验证哈希，不能因为链接而修改源文件。外部路径必须解析为经登记的冻结源，防止路径替换、符号链接逃逸和误读不相关文件。

来源包括规范行情、逐日 membership、交易日历、身份事件、公司行动、规则、费率和各源 manifest；缺失项明确记 `NOT_PROVIDED` 及阻断原因，不能用空表代替覆盖证明。membership 仅是构建与审计时的证据：资格由 builder 核验一次，loader 运行时不加载 membership、不再次过滤。逐行状态仍按既有 `status_is_buy_eligible(..., require_order_rules=False)` 判定。

manifest 含 `schema_version`、生成器版本、各文件摘要与快照 ID、来源口径、日期范围、检查结果、未解决缺口和 `dataset_id`。`dataset_id` 为 manifest 规范 JSON 内容（排序键、UTF-8、无无关空白）去除 `dataset_id` 字段后 SHA-256；校验时重算。不得以自引用或可变的外部 StudySpec 做 ID 输入。StudySpec 放在目录外，绑定 manifest 文件字节 SHA-256 和 dataset_id。输出目录存在时拒绝覆盖，先在同级临时目录完成校验，再原子发布。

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
