# Phase 2B-3C-3 C3 因子质量评级引擎规格

- **状态：** C3-0 规则冻结；C3-1 已验收；C3-2-0 设计已验收；C3-2-1 已验收并独立提交；C3-2-2 已验收并独立提交；C3-2-3 已验收并独立提交；C3-2-4 已验收并独立提交；C3-3/C4/C5 未启动
- **评级规则版本：** `2.1.5`
- **兼容质量规则版本：** `2.1.4`（保持不变，不在 C3 升级）
- **权威规则文件：**
  [`rating_rules/factor_quality_rating_rules_v2_1_5.json`](rating_rules/factor_quality_rating_rules_v2_1_5.json)
  与运行副本 `portfolio_system/config/factor_quality_rating_rules_v2_1_5.json`
  （两份必须逐字节一致）
- **代码基线：** C3-0 `c479ffe` / `v2.1-phase2b3c3-0-accepted`；C3-1 标签 `v2.1-phase2b3c3-1-accepted`；C3-2-1 标签 `v2.1-phase2b3c3-2-1-accepted`；C3-2-2 标签 `v2.1-phase2b3c3-2-2-accepted`；C3-2-3 标签 `v2.1-phase2b3c3-2-3-accepted`；C3-2-4 标签 `v2.1-phase2b3c3-2-4-accepted`
- **代码 Schema：** 18（C3-2-1 已实现，C3-2-2 未改变）；**生产 Schema：** 15（C3-2 不迁移）
- **验收记录：** [`V2.1_PHASE2B3C3_0_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_0_ACCEPTANCE.md)、
  [`V2.1_PHASE2B3C3_1_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_1_ACCEPTANCE.md)、
  [`C3_2_0_SCHEMA18_REVIEW.md`](C3_2_0_SCHEMA18_REVIEW.md)（C3-2-0 设计评审与冻结决策）、
  [`V2.1_PHASE2B3C3_2_1_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_1_ACCEPTANCE.md)、
  [`V2.1_PHASE2B3C3_2_2_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_2_ACCEPTANCE.md)、
  [`V2.1_PHASE2B3C3_2_3_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_3_ACCEPTANCE.md)、
  [`V2.1_PHASE2B3C3_2_4_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_4_ACCEPTANCE.md)
- **C3-2-2 冻结指引：** [`C3_2_2_DEVELOPMENT_GUIDE.md`](C3_2_2_DEVELOPMENT_GUIDE.md)
- **C3-2-3 冻结指引：** [`C3_2_3_DEVELOPMENT_GUIDE.md`](C3_2_3_DEVELOPMENT_GUIDE.md)
- **C3-2-4 设计冻结：**
  [`C3_2_4_SCOPE_REVIEW.md`](C3_2_4_SCOPE_REVIEW.md)、
  [`C3_2_4_DEVELOPMENT_GUIDE.md`](C3_2_4_DEVELOPMENT_GUIDE.md)

C3-0 只交付规则、映射、状态设计、配置校验和修订后的验收资料；不实现评级引擎、
不新增评级表、不写入等级状态。

## 1. 范围与边界

### 1.1 目标

给定 `factor_id`、`as_of_date`、已存在的质量运行和检查结果，产生可审计的
`PASS` / `WARNING` / `FAIL` / `UNASSESSED` 评级，并保留：

- 硬性失败、证据缺口、普通警告和规则原因；
- 质量规则版本、评级规则版本、质量运行 ID 和输入摘要；
- 独立的历史可用性证据字段。

### 1.2 不做

- 不决定 C5 研究准入、`FORMAL` / `EXPLORATORY` 结论；
- 不修改因子收益、因子定义、质量检查、人工核验记录；
- 不修改 `factor_catalog.quality_status`；
- 不写 C4 质量快照；
- 不自动修复或替换原始数据；
- 不将 24 项检查或任意评分子项折算成一个总分。

### 1.3 输入分层

评级按以下独立层读取，不跨层合并：

1. 因子定义与来源治理：`factor_catalog`、质量运行对应的 `factor_data_runs`；
2. 序列质量检查：`factor_quality_checks` 的原始行；
3. 时间可用性证据：`ASOF001` / `ASOF002` 及其证据、修订证据；
4. 异常人工核验：`factor_quality_anomaly_reviews` 中在评级 as-of 截止时点前的最新有效记录；
5. 既有质量运行元数据和 `report_json`。

`factor_catalog.quality_status` 和 `availability_status` 不得作为评级输入，即使它们当前存在。

## 2. 版本与兼容性

| 项目 | 当前值 | 规则 |
|---|---|---|
| 质量规则版本 | `2.1.4` | 唯一兼容版本 |
| 评级规则版本 | `2.1.5` | 规则文件版本 |
| 评级状态 | `PASS` / `WARNING` / `FAIL` / `UNASSESSED` | 优先级为 `FAIL` > `UNASSESSED` > `WARNING` > `PASS` |
| 质量检查规则版本不匹配 | — | 已登记但不兼容 → `UNASSESSED`（`QF010`） |
| 未来不兼容质量规则版本 | — | 拒绝评级请求 |
| 规则文件缺失/不可读 | — | 不得返回 `PASS`；返回 `UNASSESSED`（`RATING_RULE_FILE_MISSING`） |

`known_quality_rule_versions` 当前为 `["2.1.4"]`。版本判定在 C3-1 实现中必须基于配置和语义，不得把版本字符串直接截断或忽略。

版本职责已冻结：

- 质量规则 `2.1.4` 定义原始数据如何检查、阈值和原始状态；C3-1 只消费它，不重新定义阈值或检查逻辑；
- 评级规则 `2.1.5` 定义检查、证据和人工核验如何解释为评级；
- C3-1 为 `ASOF002` 补出的 `source_asof_evidence_complete` 是独立证据字段的增量元数据，不构成质量规则版本升级；
- C3 不修改 Schema 17 的异常核验表；`CONFIRMED_VALID` / `UNKNOWN_CAUSE` 语义处理见第 6 节。

## 3. 检查标准化

### 3.1 检查目录

评级规则读取实际质量检查，而不是假定每个因子都有相同数量。当前基线为每因子
24 个检查码，共 120 条检查：

| 组 | 检查码 | 当前允许的原始状态 |
|---|---|---|
| 覆盖率 | COV001–COV006 | PASS / WARNING / FAIL / NA（按检查码不同） |
| 连续性 | CON001–CON006 | PASS / WARNING / FAIL / NA（按检查码不同） |
| 异常 | ANOM001–ANOM003 | PASS / WARNING / NA |
| 收益率复核 | VAL001–VAL003 | PASS / WARNING / FAIL / NA（按检查码不同） |
| 新鲜度 | FRESH001 | PASS / WARNING / FAIL / NA |
| 参考来源比较 | SRC001–SRC003 | PASS / WARNING / NA |
| 时间合规 | ASOF001 | PASS / FAIL |
| 时间证据 | ASOF002 | PASS / WARNING |

`check_catalog` 保存每个检查码的允许状态；C3-1 必须用实际质量检查码动态校验目录，不得仅在代码里硬编码数量。

### 3.2 标准化检查结果

每条检查至少包含以下字段。原始检查行始终保留，不能只保存聚合结果。

| 字段 | 说明 |
|---|---|
| `factor_id` | 与 `factor_catalog.factor_code` 相同 |
| `check_code` | 质量检查码 |
| `result_status` | 原始状态标准化：`PASS` / `WARNING` / `FAIL` / `NA` |
| `severity` | `INFO` / `LOW` / `MEDIUM` / `HIGH` / `CRITICAL` |
| `evidence_status` | `COMPLETE` / `PARTIAL` / `INSUFFICIENT` |
| `reason_code` | 具体检查/原因码；命中规则的动态原因字段优先 |
| `observed_value` | 原始 `actual_value` 的 JSON |
| `expected_value` | 原始 `expected_value` 的 JSON |
| `rule_version` | 检查行质量规则版本 |
| `as_of_date` | 质量运行/评级 as-of |
| `effective_status` | 规则解析后的有效状态：`PASS` / `WARNING` / `FAIL` / `UNASSESSED` / `NA` |
| `matched_rule_id` | 命中的规则 ID；必要时为 `ANOMALY_REVIEW_POLICY` |
| `evidence_condition` | 命中的证据条件名 |

`severity` 和 `evidence_status` 以命中规则为准，原始 `severity` 必须保留。规则中没有单独列出的原始严重度按
`INFO→INFO`、`WARNING→MEDIUM`、`ERROR→HIGH` 的标准映射保存。

### 3.3 原始状态与有效状态

- 原始 `PASS` 在证据充分时仍为 `PASS`；
- 原始 `WARNING` 只有在证据充分、原因可解释且规则允许时才保持 `WARNING`；
- 原始 `WARNING` 被更严格规则命中时可以成为 `FAIL`（例如 `CON001` 命中 `QF006`）；
- 原始 `FAIL` 只有确认的确定性硬错误才保持 `FAIL`，否则可能成为 `UNASSESSED`；
- 原始 `NA` 只有在合法不适用且理由非空时才保持 `NA`；否则为 `UNASSESSED`；
- 缺失检查、未知检查码和无法关联的检查不得被当成 `PASS`。

### 3.4 NA 政策

合法 NA 仅限 `SRC001`、`SRC002`、`SRC003`：

- `result_status=NA`；
- `comparison_type=REFERENCE_COMPARISON`；
- `reason` 非空；
- B4 参考比较无法执行时可以 NA，但必须披露。

其余检查的 NA 一律为证据不足（`QF007`、`UNASSESSED`）。`NA` 没有理由时也不能保持 NA；标准化的 `result_status` 可为 `NA`，但有效状态和评级必须为 `UNASSESSED`。

## 4. 完整检查映射

以下表按原始状态列给出规则解析结果。括号内为规则或策略；`—` 表示该状态不由检查码输出，若出现则按 `QF010 / UNEXPECTED_CHECK_STATUS` 处理为 `UNASSESSED`。`U` 表示 `UNASSESSED`。

| 检查 | 维度 | PASS | WARNING | FAIL | NA |
|---|---|---|---|---|---|
| COV001 | 覆盖率 | PASS | WARNING / W-COV001；证据不足时 U / QF007 | FAIL / QF011；证据不足时 U / QF007 | U / QF007 |
| COV002 | 覆盖率 | PASS | WARNING / W-COV002；证据不足时 U / QF007 | — | U / QF007 |
| COV003 | 覆盖率 | PASS | WARNING / W-COV003；证据不足时 U / QF007 | FAIL / QF011；证据不足时 U / QF007 | U / QF007 |
| COV004 | 覆盖率 | PASS | WARNING / W-COV004；证据不足时 U / QF007 | FAIL / QF011；证据不足时 U / QF007 | U / QF007 |
| COV005 | 覆盖率 | PASS | — | FAIL / QF011；证据不足时 U / QF007 | U / QF007 |
| COV006 | 覆盖率 | PASS | WARNING / W-COV006；证据不足时 U / QF007 | FAIL / QF011（参考日历完整）；缺参考日历/部分或证据不足时 U / QF007 | U / QF007 |
| CON001 | 连续性 | PASS | QF006（重复日期明细完整确认）；证据不足时 U / QF007 | — | U / QF007 |
| CON002 | 连续性 | PASS | — | FAIL / QF006；证据不足时 U / QF007 | U / QF007 |
| CON003 | 连续性 | PASS | — | FAIL / QF006；证据不足时 U / QF007 | U / QF007 |
| CON004 | 连续性 | PASS | — | FAIL / QF006；证据不足时 U / QF007 | U / QF007 |
| CON005 | 连续性 | PASS | — | FAIL / QF006；证据不足时 U / QF007 | U / QF007 |
| CON006 | 连续性 | PASS | — | FAIL / QF006；证据不足时 U / QF007 | U / QF007 |
| ANOM001 | 异常 | PASS | ANOMALY_REVIEW_POLICY | — | U / QF007 |
| ANOM002 | 异常 | PASS | ANOMALY_REVIEW_POLICY | — | U / QF007 |
| ANOM003 | 异常 | PASS | ANOMALY_REVIEW_POLICY | — | U / QF007 |
| VAL001 | 收益率复核 | PASS | — | FAIL / QF003；证据不足时 U / QF007 | U / QF007 |
| VAL002 | 收益率复核 | PASS | — | FAIL / QF003；证据不足时 U / QF007 | U / QF007 |
| VAL003 | 收益率复核 | PASS | WARNING / W-VAL003；证据不足时 U / QF007 | — | U / QF007 |
| FRESH001 | 新鲜度 | PASS | WARNING / W-FRESH001；证据不足时 U / QF007 | FAIL / QF002；失败证据不完整时 U / QF007 | U / QF007 |
| SRC001 | 参考来源比较 | PASS | WARNING / W-SRC001；证据不足时 U / QF007 | — | NA / NA_LEGAL_REFERENCE；无理由时 U / QF007 |
| SRC002 | 参考来源比较 | PASS | WARNING / W-SRC002；证据不足时 U / QF007 | — | NA / NA_LEGAL_REFERENCE；无理由时 U / QF007 |
| SRC003 | 参考来源比较 | PASS | WARNING / W-SRC003；证据不足时 U / QF007 | — | NA / NA_LEGAL_REFERENCE；无理由时 U / QF007 |
| ASOF001 | 时间合规 | PASS | — | FAIL / QF001；证据不足时 U / QF007 | — |
| ASOF002 | 时间证据 | PASS；否则 U / QF008 | U / QF008 | — | — |

规则列表按顺序评估，首个证据条件成立的规则生效。`ANOMALY_REVIEW_POLICY` 不是普通检查规则，而是异常核验解析器（见第 5 节）。

补充回退语义：如果原始状态和检查码存在映射，但所有证据条件都不成立，则有效状态为 `UNASSESSED`（`QF007`，`CHECK_EVIDENCE_INSUFFICIENT`）；如果检查码未知，按 `QF009 / UNKNOWN_CHECK_RULE`；如果原始状态不在该检查码允许集合中，按 `QF010 / UNEXPECTED_CHECK_STATUS`。不得退回 PASS。

当前质量规则 `2.1.4` 的语义边界：

- `COV001/003/004/005` 的 FAIL 必须同时具有完整预期参考日历、观测数据和阈值计算证据才升级为 `QF011`；否则为 `QF007`。
- `COV006` 在当前代码中只有“存在观测但缺少参考日历”这类 FAIL；该情形为 `QF007/UNASSESSED`。只有在参考日历完整且真实尾部覆盖违反硬阈值时才进入 `QF011`（作为规则兼容保留）。
- `CON001` 在当前质量代码中只对重复观测日期输出 WARNING，**没有“轻微缺口”WARNING 分支**。重复日期是确定性唯一性错误，因此只有在 `duplicate_groups` 明细完整时命中 `QF006`；明细不足走 `QF007`。轻微缺失周期由 `COV003` / `W-COV003` 承担，评级引擎不得自行虚构 CON001 轻微缺口阈值。
- 覆盖率、连续性阈值完全沿用质量规则 `2.1.4`，评级引擎不得重设。

## 5. 规则完整定义

完整字段以 JSON 为权威；本节列出评审所需的语义、严重度、证据条件和原因码。

### 5.1 硬性失败规则

| 规则 | 触发 | 结果 | 严重度 | 原因/说明 |
|---|---|---|---|---|
| QF001 | `ASOF001=FAIL` | FAIL | CRITICAL | `AS_OF_FILTER_VIOLATION` |
| QF002 | `FRESH001=FAIL` | FAIL | HIGH | `FRESHNESS_HARD_FAIL`；项目原因码可由 `freshness_cause_code` 给出，如 `SOURCE_NOT_UPDATED` |
| QF003 | `VAL001` 或 `VAL002=FAIL` | FAIL | HIGH | `RETURN_RECONSTRUCTION_MISMATCH` / `RETURN_BASIS_MISMATCH` |
| QF004 | 截至评级 as-of 的最新**有效**异常核验语义为 `CONFIRMED_DATA_ERROR` | FAIL | CRITICAL | `CONFIRMED_DATA_ERROR` |
| QF005 | `CONFIRMED_DATA_ERROR` 且结构化核验证据确认关键来源缺失/不可验证 | FAIL | CRITICAL | `CRITICAL_SOURCE_GAP_CONFIRMED_DATA_ERROR` |
| QF006 | `CON001` 重复日期明细完整确认，或 `CON002–CON006` 确定性失败 | FAIL | CRITICAL | 重复、顺序、频率、日期、周期映射原因码 |
| QF011（已批准） | `COV001/COV003/COV004/COV005=FAIL` 且证据完整；`COV006=FAIL` 且参考日历完整、真实覆盖违反硬阈值 | FAIL | HIGH | 覆盖率、缺失周期、样本长度、覆盖边界、参考覆盖硬失败 |

说明：

- `QF002` 必须复用现有 `FRESH001` 的阈值和周期计算，不在评级引擎里重新定义；当前五个因子的 `FRESH001=FAIL` 必须保留为 `FAIL`；
- `QF003` 只处理确定性独立复核不一致，来源定义不同仍由 B4 参考比较和 NA 机制处理；
- `QF004` 与 `CONFIRMED_MARKET_EVENT` / `PENDING_REVIEW` 严格区分；
- `QF004`/`QF005` 只接受通过审核的 eligible 核验记录；必要字段缺失或关联无效时按 `QF007/UNASSESSED`，不能凭原始异常检查或猜测升级；
- `QF005` 要求第 6.4 节的完整结构化核验证据，`reason_code` 必须为关键来源原因；
- `QF006` 必须按原因码/证据条件判断，不能只因 `check_code=CON001` 和原始 WARNING 自动升级；`QF011` 同样只在证据完整时触发；
- `QF011` 的覆盖阈值完全来自质量规则 `2.1.4`；证据不足、缺少/部分缺失参考日历、计算失败不升级。

### 5.2 证据不足规则

| 规则 | 触发 | 结果 | 严重度 | 原因/说明 |
|---|---|---|---|---|
| QF007 | 检查无法计算/验证；非合法 NA；覆盖率缺参考日历/证据不完整；连续性警告证据不足；VAL003/FRESH 证据不足；异常核验必要字段或关联无效 | UNASSESSED | HIGH | `CHECK_UNVERIFIABLE` |
| QF008 | `ASOF002` 警告，或任一严格历史证据字段缺失/为 false | UNASSESSED | HIGH | `INSUFFICIENT_ASOF_EVIDENCE` |
| QF009 | 必需检查缺失、未执行、无法关联、未知检查码、无检查记录、无收益序列 | UNASSESSED | HIGH | 原因码区分 `MISSING_REQUIRED_CHECK` / `UNKNOWN_CHECK_RULE` / `NO_QUALITY_CHECKS` / `NO_GENERATED_SERIES` |
| QF010 | 规则版本、数据摘要、报告/检查计数、检查行版本或因子版本来源不一致 | UNASSESSED | HIGH | 原因码区分版本、重复、未匹配规则、摘要等；含 `CHECK_RULE_VERSION_MISMATCH` |

`QF009` / `QF010` 是运行检查和输入一致性规则，不一定对应单条质量检查行，因此在配置中使用全局通配符。

### 5.3 警告规则

| 规则 | 触发 | 结果 | 严重度 | 评级原因码 |
|---|---|---|---|---|
| W-COV001 | 覆盖率警告且覆盖证据完整 | WARNING | MEDIUM | `COVERAGE_WARNING` |
| W-COV002 | 年度覆盖率警告且覆盖证据完整 | WARNING | MEDIUM | `ANNUAL_COVERAGE_WARNING` |
| W-COV003 | 连续缺失警告且覆盖证据完整 | WARNING | MEDIUM | `MISSING_PERIOD_RUN_WARNING` |
| W-COV004 | 样本长度警告且覆盖证据完整 | WARNING | MEDIUM | `SHORT_SAMPLE_WARNING` |
| W-COV006 | 参考覆盖不足且覆盖证据完整 | WARNING | MEDIUM | `REFERENCE_COVERAGE_WARNING` |
| W-VAL003 | 少量已识别重建缺口且输入可用 | WARNING | LOW | `RETURN_RECONSTRUCTION_COVERAGE_WARNING` |
| W-FRESH001 | 新鲜度警告且原因证据完整、原因可解释 | WARNING | HIGH | `FRESHNESS_WARNING` |
| W-SRC001–003 | B4 参考比较差异且证据完整 | WARNING | LOW | `CROSS_SOURCE_REFERENCE_WARNING` |

条件警告必须满足“证据充分、问题边界明确、原因可解释”。`W-FRESH001` 仅在
`cause_evidence_completeness=COMPLETE`、原因置信度为 `HIGH`/`MEDIUM` 且不是
`UNKNOWN_CAUSE` 时保留为 `WARNING`；否则走 `QF007`。`VAL003` 缺少原始重建输入或重建为空时也走 `QF007`。
`W-COV*` / `W-SRC*` / `W-VAL003` 等普通 WARNING 如果证据条件不成立，均由 `QF007` 降为 `UNASSESSED`；
`WARNING` 不得成为绕过 `FAIL` 或证据不足的通道。

### 5.4 通过和合法 NA

- `PASS_DEFAULT`：普通检查 PASS，有效状态 `PASS`，无评级影响；
- `PASS_ASOF002_STRICT`：`ASOF002=PASS` 且两项严格历史证据字段均为真；
- `NA_LEGAL_REFERENCE`：`SRC001–003` 的合法参考比较 NA，需要理由。

### 5.5 覆盖率与连续性证据条件（实现口径）

评级引擎必须根据原始检查明细判定证据完整性，不重新计算或修改质量阈值：

| 检查 | 证据完整（COMPLETE）的判定 | 证据不足（INSUFFICIENT） |
|---|---|---|
| `COV001/003/004/005` | 预期参考日历存在；观测/阈值计算字段完整；FAIL 来自质量规则 `2.1.4` 的真实覆盖率、缺失周期、样本长度或边界失败 | 无参考日历、部分/缺失预期日期、必要字段缺失、检查无法计算 |
| `COV006` | 参考日历完整，真实尾部覆盖检查执行并按 2.1.4 得到状态 | 存在观测但缺少参考日历；部分参考日历；无法核验尾部覆盖 |
| 覆盖率 WARNING/PASS | 上述预期日历和计算证据完整 | 缺少参考/输入或不完整 |
| `CON001` | 重复观测日期明细 `duplicate_groups` 完整（日期、行数、值可追溯），才能确认唯一性硬错误 | 明细缺失、无法确认重复组或输入不完整 |
| `CON002–CON006` | 确定性失败明细完整 | 明细缺失、无法验证 |

质量规则 `2.1.4` 下：

- `CON001` 的 WARNING 只表示重复观测日期，没有“轻微缺失不超过硬阈值”的 CON001 WARNING 分支；
  因此 C3 不创建独立 `W-CON001` 规则。轻微缺失周期由 `COV003`（`max_consecutive_missing_periods`）
  及其 `W-COV003` 规则承担，并沿用 2.1.4 阈值。
- `COV006` 目前只在“存在观测而缺少参考日历”时产生 FAIL，这属于 `QF007` 证据不足；
  配置保留“参考日历完整且真实覆盖违反硬阈值”的 `QF011` 条件，但不改变当前检查结果。
- 只有当检查结果、阈值来源和证据链都完整时，才能由 `QF006` / `QF011` 得出 `FAIL`；
  不得因检查码、原始 WARNING 或存在缺失值而绕过 `QF007`。

## 6. 异常人工核验

### 6.1 统一语义层

Schema 17 实际持久化的 review status 只有 `PENDING_REVIEW`、`CONFIRMED_MARKET_EVENT`、
`CONFIRMED_DATA_ERROR`、`UNRESOLVED`。C3-0 不修改 Schema 17，也不得将这些值伪造成数据库状态。

| 底层来源 | 统一语义 | 评级效果 | 持久化说明 |
|---|---|---|---|
| `PENDING_REVIEW` | `PENDING_REVIEW` | WARNING | Schema 17 实际状态 |
| `UNRESOLVED` | `UNRESOLVED` | WARNING | Schema 17 实际状态 |
| `CONFIRMED_DATA_ERROR` | `CONFIRMED_DATA_ERROR` | FAIL | Schema 17 实际状态 |
| `CONFIRMED_MARKET_EVENT` | `CONFIRMED_MARKET_EVENT`（语义别名 `CONFIRMED_VALID`） | 不因该异常本身降级 | Schema 17 实际状态；不写入 `CONFIRMED_VALID` |
| `CONFIRMED_VALID`（外部/语义输入） | `CONFIRMED_MARKET_EVENT` | 不因该异常本身降级 | 仅语义别名，不持久化 |
| `UNKNOWN_CAUSE` | `UNKNOWN_CAUSE` | WARNING | Schema 17 无此 review_status；由未分类候选或明确证据推导，不写入数据库 |

- 没有 at-or-before-as-of 的有效记录时，使用 `PENDING_REVIEW` 默认；
  候选预分类为 `UNCLASSIFIED` / `UNCLASSIFIED_EVIDENCE_ERROR` 时用 `UNKNOWN_CAUSE` 语义。
- 评级引擎不得用人工核验覆盖原始异常检测结果；候选、检测参数、raw_evidence、原始
  检查码和状态始终保留在检查记录中。
- C3-2 如需原生持久化 `CONFIRMED_VALID` 或 `UNKNOWN_CAUSE`，必须单独提出兼容迁移，
  不在 C3-1 静默扩展枚举。

### 6.2 异常核验的 as-of 约束

C3-1 必须提供以下语义函数（只读数据库上下文可由评级服务注入）：

```text
resolve_anomaly_review(fingerprint: str, as_of_date: date) -> AnomalyReviewResult
```

查询日期为 `T = as_of_date` 时：

1. 只允许 `reviewed_at` 不晚于 `T` 的记录；按本仓库日期语义，`T` 覆盖
   Asia/Shanghai 当天的结束时刻，即 `reviewed_at < (T + 1 day) 00:00 Asia/Shanghai`。
2. 先按截止时点过滤，再按 `reviewed_at DESC, id DESC` 选择最新 eligible 记录；
   不得先取数据库“当前最新”再过滤。`reviewed_at > T` 的未来核验必须被忽略，而不是让
   历史 `PENDING_REVIEW` 变成未来结论。
3. 无 eligible 记录时回到默认 `PENDING_REVIEW`（或候选预分类 `UNKNOWN_CAUSE`）。
4. 若存在 eligible 记录但最新一条缺少必要字段、`reviewed_at` 无法解析、关联关系无效，
   返回 `UNASSESSED`（`QF007` / `ANOMALY_REVIEW_EVIDENCE_INCOMPLETE`），不得静默回退到
   更早记录。异常核验证据链不能部分生效。
5. 记录关联必须有效：fingerprint 与候选匹配、因子匹配、`quality_run_id` 指向真实且
   因子范围相符的质量运行、`previous_review_id` 若存在则指向同因子同指纹的更早记录。
   `quality_run_id` 保留为检测来源，不把跨质量运行的相同指纹记录排除在外。
6. `reviewer` 和完整结论字段对非 pending 状态必填；`PENDING_REVIEW` 记录可以尚无
   reviewer/结论文档，但其基础记录和 as-of 关联必须有效。
7. 检测结果与人工核验结果分别保存；人工核验不覆盖检测记录。
8. C3-1 测试必须覆盖历史人工核验的 as-of 过滤；不能留到 C5 才处理。

### 6.3 QF005 结构化核验证据

评级引擎消费的有效核验记录必须暴露以下结构化证据。Schema 17 没有这些独立列，
字段从现有列和 `evidence_json` 规范化得到；不需要修改 Schema 17：

| QF005 字段 | 来源 |
|---|---|
| `fingerprint` | `factor_quality_anomaly_reviews.anomaly_fingerprint` |
| `review_id` | `factor_quality_anomaly_reviews.id` |
| `review_status` | `factor_quality_anomaly_reviews.review_status` |
| `reviewer` | `factor_quality_anomaly_reviews.reviewer` |
| `reviewed_at` | `factor_quality_anomaly_reviews.reviewed_at` |
| `evidence_reference` | `evidence_json.evidence_reference` |
| `reason_code` | `evidence_json.reason_code` |
| `review_version` | `evidence_json.review_version` |

规则：

- 所有 eligible 核验还需通过 `quality_run_id` 关联和 `previous_review_id` 链验证；
- `PENDING_REVIEW` 允许尚无 `reviewer`、`evidence_reference`、`reason_code`、`review_version`；
- 非 pending 的 `UNRESOLVED` / `CONFIRMED_DATA_ERROR` / `CONFIRMED_MARKET_EVENT`
  必须具有 reviewer 和完整证据字段；缺失字段或无效记录按 `QF007/UNASSESSED`；
- `QF005` 触发条件为：语义 `CONFIRMED_DATA_ERROR` 且有效结构化证据的
  `reason_code` 是 `CRITICAL_SOURCE_MISSING` 或 `CRITICAL_SOURCE_UNVERIFIABLE`；
  `QF004` 仍表示已确认数据错误；
- 原始异常检测结果和人工核验结论必须分别保留，输出中的人工核验证据不覆盖原始检测记录。

### 6.4 候选解析和混合状态

1. 对每个异常候选使用 approved stable fingerprint：
   `factor_code`、`construction_version`、`factor_definition_version`、`rule_version`、
   `check_code`、`detection_method`、`observation_date`、`period_label`、
   `original_return`、`metric_name`、`metric_value`、`detection_parameters`、`raw_evidence`。
2. 对每个候选按 6.2 解析核验结果；同一检查存在多个候选时，按以下优先级聚合：
   `CONFIRMED_DATA_ERROR` → `ANOMALY_REVIEW_EVIDENCE_INVALID` → `UNKNOWN_CAUSE` →
   `UNRESOLVED` → `PENDING_REVIEW` → `CONFIRMED_MARKET_EVENT`。
   任一硬性数据错误优先；任何无效核验证据产生 `UNASSESSED`；否则任一未知/未解决/待核验
   产生 `WARNING`；只有全部候选均有效确认市场事件才不因异常本身降级。
3. 异常检查为 WARNING 但候选明细/指纹缺失 → `QF007/UNASSESSED`；
   原始 PASS 却存在候选 → `QF010/UNASSESSED`。
4. 未核验极端收益不得被自动归类为数据错误或正常市场事件。

## 7. 独立的历史可用性与系统重放证据

评级结果和持久化结构必须独立保存：

- `system_replay_available`（布尔/null）；
- `source_asof_evidence_complete`（布尔/null）；
- 严格历史证据 = 两者同时为 `true`。

缺失、`null` 或任一项为 `false` → `QF008 / UNASSESSED`，即使 `ASOF002` 原始状态为
`PASS`。

严格历史证据矩阵：

| `system_replay_available` | `source_asof_evidence_complete` | 严格历史证据 |
|---|---|---|
| true | true | COMPLETE |
| true | false | INSUFFICIENT |
| false | true | INSUFFICIENT |
| false | false | INSUFFICIENT |
| 缺失/null | 任意 | INSUFFICIENT |
| 任意 | 缺失/null | INSUFFICIENT |

`COMPLETE` 仅表示两项证据满足规则，不代表 C5 正式研究准入。

当前 `ASOF002` 仅可靠输出 `system_replay_available`，尚无独立的
`source_asof_evidence_complete` 字段。C3-1 必须先把它作为 ASOF002 的独立证据字段
补出并保存；不得用系统重放字段推断，也不得把两个字段合成一个布尔值。

已冻结：质量规则保持 `2.1.4`，该独立字段作为 C3-1 的增量证据元数据处理，不升级质量规则版本、
不改变检查阈值或原始检查逻辑。C3 只负责识别并保留两项证据，C5 最终准入负责使用它们。

`available_at` 不能默认等于观测日期；历史修订缺少修订证据时不得声明严格历史结果可复现。

## 8. 状态聚合与转换

### 8.1 聚合矩阵

| 硬性失败 | 证据缺口 | 普通警告 | 最终评级 |
|---|---|---|---|
| 有 | 任意 | 任意 | FAIL |
| 无 | 有 | 任意 | UNASSESSED |
| 无 | 无 | 有 | WARNING |
| 无 | 无 | 无 | PASS |

只有没有硬性失败时才考虑证据缺口；只有没有硬性失败和证据缺口时才考虑普通警告。任何一步都不允许硬性失败被证据不足或普通警告掩盖。

### 8.2 状态转换语义

评级状态不是对旧结果的就地修改；每次输入变化产生新的评级运行和结果。预期转换示例：

| 示例 | 转换前 | 输入变化 | 转换后 |
|---|---|---|---|
| T329 | UNASSESSED | 补齐证据/检查，且无硬性失败 | PASS |
| T330 | PASS | 新增确定性硬性失败 | FAIL |
| T331 | PASS | 新增普通 WARNING | WARNING |
| T332 | WARNING | 移除普通 WARNING | PASS |
| T333 | FAIL | 移除硬性失败、其余检查通过 | PASS |
| T334 | FAIL | 移除硬性失败但证据仍不足 | UNASSESSED |
| T335 | 任一状态 | 评级规则版本变化 | 新运行；旧运行和旧结果不变 |

### 8.3 计数语义

- 五类计数基于该因子**实际存在的检查行**；
- 已由规则解析为有效状态的计数：`passed_checks` / `warning_checks` /
  `failed_checks` / `unassessed_checks` / `na_checks`；
- 缺失检查、未知检查和输入不一致不伪造检查行，记录为 `evidence_gaps`；
- 非收益序列因子没有检查行时五类计数为 0，评级仍为 `UNASSESSED`；
- `no applicable checks` 不得返回 PASS。

### 8.4 当前五个因子的规则推导

基于已验收的 C2 质量检查结果（不是 C3-1 实际执行结果）：

| 因子 | `FRESH001` | `ASOF002` | 按冻结规则推导的评级 |
|---|---|---|---|
| MARKET | FAIL | 证据不足 | FAIL |
| BOND | FAIL | 证据不足 | FAIL |
| SIZE | FAIL | 证据不足 | FAIL |
| LOW_VOL | FAIL | 证据不足 | FAIL |
| MICROCAP | FAIL | 证据不足 | FAIL |

推导依据：`FRESH001=FAIL` 是完整阈值证据下的 `QF002` 硬性失败；`ASOF002` 证据不足是
`QF008/UNASSESSED`，但硬性失败优先。C3-1 不能用让结果“更好看”的规则把上述 FAIL 降级为
PASS 或 UNASSESSED；C3-1 首次运行后必须用真实检查结果验证该推导。

## 9. 数据摘要与 QF010

### 9.1 摘要定义

- 因子级 `data_digest`：SHA-256，格式 `sha256:<hex>`，规范化 JSON 输入；
- 输入包括质量运行 ID、as-of、评级规则版本、质量规则版本、因子定义版本、构建版本，
  以及按检查码排序的全部规范化检查（状态、严重度、证据状态、原因、actual/expected、
  受影响日期、完整 details、检查规则版本）；
- 输入还必须包括截至评级 as-of 的有效异常核验证据（fingerprint、review_id 链、
  review_status、reviewer、reviewed_at、evidence_reference、reason_code、
  review_version、as-of 截止时点信息和候选预分类路径）；人工核验影响评级，不能只存在摘要之外；
- 排除运行时字段：检查行 ID、检查创建时间、临时数据库路径、生成时间；
- 运行级 `input_digest`：质量运行/评级规则版本、as-of、排序后的各因子数据摘要。

因子定义版本和构建版本必须来自该质量运行的构建来源
（`factor_data_runs.catalog_version` / `construction_version`）；来源缺失时 `QF010 /
UNASSESSED`。这确保定义版本变化进入评级输入摘要，且旧质量运行不会静默冒充新定义版本。

人工核验的 as-of 解析也是评级输入的一部分：未来核验不得进入历史评级的 data_digest。
C3-2 的结果持久化应保留本次使用的核验证据，供解释和历史复现。

### 9.2 QF010 触发

1. 质量规则版本未知或不兼容；
2. 检查行 `rule_version` 与质量运行版本不一致；
3. `report_json` 的因子/总数与检查行计数或 as-of 不一致；
4. 重复检查码、检查无法关联到因子或质量运行；
5. 因子定义/构建版本来源缺失或自相矛盾；
6. 已记录的摘要与重算摘要不一致（C3-2 读取/校验时也必须复算）；
7. 检查状态不在配置允许集合中，或没有任何规则匹配该结果（未知检查码按 QF009 处理）。

计算前和验证时的摘要不一致均不得返回 PASS；已持久化结果不得原地改写，只能通过新评级运行记录不一致或新结果。

当前质量运行没有独立存储 `data_digest`；C3-1 计算并写入评级结果，C3-2 在历史查询/校验时重算并与存储结果比较。C3-1/C3-2 的测试必须覆盖 T328 的“摘要/质量运行不一致”场景，并验证后加入的核验记录只在新评级运行中生效。

## 10. 评级结果输出契约

因子评级对象至少包含：

`factor_id, rating, as_of_date, rating_rule_version, quality_rule_version, quality_run_id, data_digest, hard_failures, evidence_gaps, warnings, passed_checks, warning_checks, failed_checks, unassessed_checks, na_checks, rating_reasons, generated_at`

并增加：

- `system_replay_available`、`source_asof_evidence_complete`；
- `factor_definition_version`、`construction_version`；
- 可选 `rating_run_id`、`calculation_status`（C3-1/C3-2 阶段实现时确定）。

约定：

- `factor_id` 使用 `factor_catalog.factor_code` 的值；
- `quality_run_id` 使用现有 `factor_quality_runs.id` 整数 ID（不是示例字符串 id）；
- `as_of_date` 与质量运行/评级请求一致；不一致走 `QF010`；
- `hard_failures` / `evidence_gaps` / `warnings` 为原因对象列表，至少包含
  `rule_id`、`check_code`（可为空）、`reason_code`、`severity`、`message`；警告还需要
  `count`（如有多个候选）；
- 异常相关的 hard_failures / warnings / explain 条目必须附 `review_evidence`
  （第 6.3 节的 8 个字段），并保留原始质量检查/异常候选作为独立检测证据；
- 有效人工核验缺少必要字段、关联无效或未通过 as-of 截止时，不能作为通过依据；
  对应的证据缺口使用 `QF007` / `ANOMALY_REVIEW_EVIDENCE_INCOMPLETE`；
- `rating_reasons` 为 `{reason_code, message}` 对象列表，去重并按固定顺序排序；
- 原始检查状态保留在检查证据/查询中，不得因标准化丢失；
- 聚合规则输出的 `rating` 是最终状态，列表顺序不得改变其含义。

示例（示意，实际值随输入变化）：

```json
{
  "factor_id": "MARKET",
  "rating": "FAIL",
  "as_of_date": "2026-12-17",
  "rating_rule_version": "2.1.5",
  "quality_rule_version": "2.1.4",
  "quality_run_id": 1,
  "data_digest": "sha256:...",
  "hard_failures": [
    {
      "rule_id": "QF002",
      "check_code": "FRESH001",
      "reason_code": "SOURCE_NOT_UPDATED",
      "severity": "HIGH",
      "message": "因子数据新鲜度未达到既定要求。"
    }
  ],
  "evidence_gaps": [],
  "warnings": [],
  "passed_checks": 0,
  "warning_checks": 0,
  "failed_checks": 1,
  "unassessed_checks": 0,
  "na_checks": 0,
  "rating_reasons": [
    {"reason_code": "FRESHNESS_HARD_FAIL", "message": "因子数据新鲜度未达到既定要求。"}
  ],
  "generated_at": "2026-12-17T17:00:00+08:00",
  "system_replay_available": true,
  "source_asof_evidence_complete": false,
  "factor_definition_version": "v2.1-factor-catalog-1.1",
  "construction_version": "v2.1-factor-series-1.0"
}
```

## 11. 批量与 13 因子

- 批量入口识别 `factor_catalog` 的全部因子，不能只看质量检查中出现的 5 个因子；
- 没有生成收益序列、没有检查记录的因子返回 `UNASSESSED`，原因分别为
  `NO_GENERATED_SERIES` / `NO_QUALITY_CHECKS`（`QF009`）；
- 有收益序列但质量运行未覆盖的因子，不得 `PASS`；
- `quality_run_id` 使用真实存在的整数主键，不允许虚拟运行 ID；不存在时拒绝评级请求（不产生评级结果）；
- 单因子请求必须使用覆盖该因子的质量运行；若质量运行的 `factor_code` 非空且不是请求因子，
  拒绝请求（`QUALITY_RUN_FACTOR_MISMATCH`），不得借用其他因子的检查；
- 全目录批量请求必须使用多因子质量运行（`factor_code IS NULL`）；单因子质量运行只能用于
  明确的单因子评级，不能拿来做 13 因子批量；
- 有效多因子质量运行缺少某个因子时，该因子可以是 `UNASSESSED` 结果，而不是请求错误；
- 同一质量运行内所有检查记录的 `rule_version` 必须与运行版本一致；不一致走 `QF010 /
  UNASSESSED`，不得混用不同规则版本的检查记录；
- 批量中单个因子计算异常必须记录为 `UNASSESSED` 结果并标记运行 `PARTIAL`；不得将失败因子伪装为成功或全部成功；
- 不同因子的检查/证据/规则边界完全隔离，一个因子的 FAIL 不得改变另一个因子的评级。

## 12. 持久化设计（C3-2；C3-2-0 设计已冻结）

C3-2-0 设计于 2026-12-17 原则性验收通过，冻结决策见
[`C3_2_0_SCHEMA18_REVIEW.md`](C3_2_0_SCHEMA18_REVIEW.md)。C3-2-1 已在代码与测试中
实现 Schema 18；生产库仍未迁移。C3-1 的 Schema 17 没有评级表，C3-2 代码升级到
Schema 18：

### 12.1 `factor_quality_rating_runs`

`rating_run_id`（PK）、`as_of_date`、`quality_run_id`、`rating_rule_version`、
`quality_rule_version`、`generated_at`、`input_digest`、`run_status`、`error_summary`。

`run_status ∈ {SUCCESS, PARTIAL, FAILED}`。一次评分运行只绑定一个质量运行。
运行级字段不复制到结果行；结果通过 `rating_run_id` 连接运行取得。`FAILED` 运行必须
零结果，`SUCCESS`/`PARTIAL` 必须保存质量运行范围内全部因子结果；精确集合完整性由唯一
写入服务校验，数据库约束防止缺失父运行、重复结果和向 `FAILED` 写入结果。

### 12.2 `factor_quality_rating_results`

`rating_run_id`（FK）、`factor_id`（FK `factor_catalog.factor_code`）、
`quality_run_id`、`rating`、五类计数、
`hard_failures_json`、`evidence_gaps_json`、`warnings_json`、`rating_reasons_json`、
`review_evidence_json`（本次评级采用的异常核验证据，至少含 QF005 的 8 个字段）、
`data_digest`、`factor_definition_version`、`construction_version`、
`factor_series_status`、`system_replay_available`、
`source_asof_evidence_complete`。

主键为 `(rating_run_id, factor_id)`。每行结果在该运行内不可修改。
`factor_series_status` 是 C3-1 `data_digest` 的实际输入，必须保存评级时值。
`review_evidence_json` 保存 C3-1 完整核验证据列表（含 PENDING/默认/无效候选），
不能只筛选 QF005 的 8 个有效字段；否则历史摘要无法复算。不新增独立 `checks_json`，
原始检查继续由质量运行记录提供。

### 12.3 历史与事务

- 两个表均追加写入；数据库触发器阻止 UPDATE/DELETE；重复键 BEFORE INSERT 保护阻止
  `INSERT OR REPLACE` 等间接改写；
- 结果表通过组合外键 `(rating_run_id, quality_run_id)` 绑定父运行，不能只在 Python 层校验；
- `FAILED` 运行必须零结果；`SUCCESS`/`PARTIAL` 必须保存完整范围结果，批量中单因子
  计算异常必须保存该因子的 `UNASSESSED` 回退结果；
- 一次正常运行必须将其全部结果与运行在同一事务中提交；任一结果插入失败，主事务完全回滚；
- 主事务回滚后可在独立事务尝试写入零结果 `FAILED` 审计；该记录必须标识失败发生在
  持久化阶段而不是计算阶段；独立审计写入失败时必须返回
  `RATING_AUDIT_PERSISTENCE_FAILED`，不得伪称审计已形成；
- 失败类型不得混淆：`RATING_COMPUTATION_FAILED`（计算阶段）、
  `RATING_PERSISTENCE_FAILED`（首次持久化事务）、
  `RATING_AUDIT_PERSISTENCE_FAILED`（独立失败审计写入）。数据库整体不可用或磁盘
  不可写时，不能保证失败审计一定写得进去；
- 新核验记录、新检查运行或新规则版本只能生成新的评级运行，不修改旧评级结果；
- 持久化范围等于质量运行范围：多因子运行保存 13 个结果，单因子运行保存 1 个结果；
- 不按 `input_digest` 去重；每次管理触发均形成独立历史运行；
- 人工核验记录与原始异常检测记录分表保存；评级结果保存本次采用的核验证据，
  不覆盖/删除原始检测候选、raw_evidence 或检查行；
- 评级不写 `factor_quality_snapshots`，不更新 `factor_catalog.quality_status`；
- 历史读取/解释使用已保存的 `review_evidence_json` 和原始检查，不依赖当前人工核验表状态，
  不原地重算覆盖；摘要复核不一致不得返回 PASS。

## 13. API 与前端（C3-2 / C3-3）

目标只读接口：

- `GET /api/v5/factors/quality-ratings`
- `GET /api/v5/factors/{factor_id}/quality-rating`
- `GET /api/v5/factors/quality-ratings/runs`
- `GET /api/v5/factors/quality-ratings/runs/{run_id}`
- `GET /api/v5/factors/{factor_id}/quality-rating/explain`

约定：

- 评级计算由后台服务或明确授权的管理操作触发；HTTP API 不提供隐式写入升级；
- 查询接口不得即时修改质量检查、状态或评级历史；
- `runs/{run_id}` 返回运行级摘要和该运行的因子结果；
- `explain` 返回该因子命中的规则、原始检查、证据字段、硬性失败/缺口/警告原因；
- C3-3 前端显示当前评级、证据、原因、历史版本和严格历史标记，不展示 C5 准入结论。

## 14. 测试设计与验收

完整测试设计见 [`tests/test_design.md`](tests/test_design.md)。C3-0 已新增 14 项配置校验：

- 实际质量运行动态发现 24 个检查码 → 与规则目录/矩阵一致；
- 24 个检查码的全部允许状态都有明确规则；
- 规则字段和证据条件引用完整；
- 硬性/证据规则、异常核验映射、NA、版本、摘要、批量和 13 因子策略检查；
- 覆盖率/连续性证据条件、QF005 结构化核验字段、异常核验 `reviewed_at` as-of 契约、
  质量运行范围和规则版本混用策略；
- 运行配置副本与阶段配置逐字节一致。

C3-1 必须覆盖 T301–T368（包括 T358–T365 的历史人工核验 as-of 过滤测试），C3-2
覆盖 T401–T405，C3-3 覆盖 T501–T503，以及 C3-0 扩展的规则分支、不可变性、隔离性、
API 和界面测试。C3-2-1 最终新增 16 项持久化/迁移/提交前守护测试；C3-2-2 又新增 22 项
故障恢复/不可变完整性/一致性测试（322 项 portfolio_system + 6 项根目录，合计 328 项
通过）。最终 C3 验收要求：

- 原有 199 项测试全部通过；
- 新增不少于 35 项，并覆盖所有硬性规则分支；
- 历史人工核验的 `reviewed_at` as-of 过滤测试必须在 C3-1 完成，不得推迟到 C5；
- 跨状态矩阵、历史不可变、批量隔离、13 因子识别；
- 前端展示与 API/DB 一致；
- C3 不改变收益序列、因子状态、快照和生产库。

## 15. C3-0 验收决策（已冻结）

2026-12-17 用户正式验收意见：原则性通过，以下 7 项按决策修订后冻结。

| # | 决策 | 冻结结果 |
|---|---|---|
| 1 | 新增 QF011 覆盖率硬失败 | 批准；仅在覆盖率/缺失周期/样本/边界证据完整且真实违反质量规则 2.1.4 阈值时 FAIL；证据不足走 QF007/UNASSESSED；阈值不重设 |
| 2 | CON001 WARNING 升级 FAIL | 有条件批准；QF006 按原因码、状态、证据条件触发，不能仅凭检查码和原始 WARNING 升级 |
| 3 | COV006 缺参考日历 → UNASSESSED | 批准；缺/部分参考日历或证据不足走 QF007；参考日历完整且真实覆盖违反硬阈值时可进入 QF011 |
| 4 | FRESH001 证据不足 WARNING → UNASSESSED | 批准；只允许证据完整、可解释的警告；当前五个因子 FRESH001 FAIL 保持 FAIL；不重新定义阈值 |
| 5 | 异常语义与时间证据 | 批准统一语义层；不修改 Schema 17；`system_replay_available` 与 `source_asof_evidence_complete` 在 C3-1 独立维护；质量规则保持 2.1.4，评级规则 2.1.5 |
| 6 | 跨质量运行核验与 QF005 | 有条件批准；增加 `reviewed_at` 的 as-of 约束和 QF005 结构化核验证据；不得把未来人工判断带入历史 |
| 7 | quality_run_id、rating_reasons、缺失运行 | 批准；整数真实质量运行 ID，缺失/错因子/混用规则版本不得通过；rating_reasons 为对象 |

按实际代码落实的补充说明：

- **CON001 的当前语义**：质量规则 `2.1.4` 的 `CON001` WARNING 仅由重复观测日期产生，
  不存在“轻微缺失但未触及硬阈值”的 CON001 WARNING 分支。重复观测日期作为确定性唯一性
  硬错误，只有在 `duplicate_groups` 明细完整时进入 `QF006`；证据不完整走 `QF007`。
  轻微缺失周期由 `COV003` / `W-COV003` 承担；C3 不新造 CON001 阈值。
- **COV006 的当前语义**：`COV006` 当前 FAIL 仅来自缺少参考日历，故按 `QF007/UNASSESSED`；
  配置同时保留参考日历完整时的 `QF011` 条件以满足第 3 项原则。
- **QF005 证据**：使用第 6.3 节的 8 字段结构；非 pending 状态缺失必要字段或关联无效时
  `QF007/UNASSESSED`，不把人工核验不完整当成普通警告。
- **历史人工核验**：C3-1 必须实现 `resolve_anomaly_review(fingerprint, as_of_date)`，
  先按 `reviewed_at ≤ as_of_date` 截止时点过滤，再取最新 eligible 记录；未来记录不得
  改变历史评级。对应测试必须纳入 C3-1。
- **质量运行**：结果必须引用真实存在的整数质量运行；单因子运行不得借用给其他因子，
  全目录批量必须使用多因子运行；同一运行内检查规则版本必须一致。

上述规则已冻结；C3-1 若发现必须偏离，应先提交规则变更评审，不得自行写死在引擎中。

## 16. C3-0 交付与验证边界

- 阶段目录：`V2.1_PHASE2B3C3/`
- 权威 JSON：阶段目录与运行目录两份，修订后逐字节一致；
- 规则配置校验测试：`portfolio_system/tests/test_factor_quality_rating_rules.py`；
- 本阶段未新增评级引擎、未迁移数据库、未修改生产状态、未进行因子回归；
- C3-0 修订完成后按用户授权独立提交，并创建标签
  `v2.1-phase2b3c3-0-accepted`；C3-1 交付见下一节。
- C3-1 已用真实评级引擎验证当前五个因子的推导结果，并已覆盖历史人工核验 as-of 测试。

## 17. C3-1 交付与验证边界

- C3-1 已于 2026-12-17 通过原则性验收；交付与核对细节见
  [`V2.1_PHASE2B3C3_1_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_1_ACCEPTANCE.md)；
- 新增纯计算引擎 `portfolio_system/factor_quality_rating.py` 和只读历史核验解析模块
  `portfolio_system/factor_quality_rating_reviews.py`；
- 新增 77 项 C3-1 测试，覆盖 T301–T368，其中 T358–T365 历史人工核验 as-of 测试全部完成；
  全量回归 `portfolio_system/tests` 284 项、根目录 `tests` 6 项，合计 290 项通过；
- 提交前三项核对已完成：`reviewed_at` 按 Asia/Shanghai 完整自然日截止、历史核验关联完整性、
  `data_digest` / `input_digest` 不包含运行时间、内部检查 ID 和临时数据库路径；
- C3-1 不包含 Schema 18、评级运行/结果持久化、只读 API 或前端；这些由后续 C3-2 交付；
- 生产库保持 Schema 15，`factor_return_series` 3,147 行，`factor_catalog.quality_status`
  全部 13 个为 `UNASSESSED`，无评级/核验持久化表；未迁移、未重启、未执行生产因子回归；
- C3-1 的独立提交标签：`v2.1-phase2b3c3-1-accepted`。

## 18. C3-2-0 设计与 C3-2-1 验收边界

- C3-2-0 设计于 2026-12-17 原则性验收通过；六项冻结决策和四项数据库约束见
  [`C3_2_0_SCHEMA18_REVIEW.md`](C3_2_0_SCHEMA18_REVIEW.md)；第 5 项按
  `RATING_COMPUTATION_FAILED`、`RATING_PERSISTENCE_FAILED`、
  `RATING_AUDIT_PERSISTENCE_FAILED` 三个故障层次执行，独立 FAILED 审计写入
  不被视为绝对保证；
- C3-2-1 已于 2026-12-17 通过原则性验收；验收记录见
  [`V2.1_PHASE2B3C3_2_1_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_1_ACCEPTANCE.md)；
  代码/测试实现：
  - `portfolio_system/migrations.py` 的 Schema 18（两表、索引、不可变/范围/失败审计
    触发器、`INSERT OR REPLACE` 防护）；
  - `portfolio_system/factor_quality_rating_store.py` 的写入服务、运行范围判定、
    结果完整性校验、保存前摘要校验、独立 FAILED 审计、只读读取和摘要复核；
  - C3-1 `factor_quality_rating.py` 暴露的纯摘要 helper，供 C3-2 按同一算法复核，
    不改变评级结果；
  - 新增 `test_factor_quality_rating_persistence.py`（13 项）和
    `test_factor_quality_rating_migration.py`（3 项），共 16 项；
- C3-2-1 验证覆盖：同摘要双运行、13 因子单因子异常保留 13 结果、结果写入失败回滚、
  独立审计成功/失败、父/子质量运行不一致拒绝、UPDATE/DELETE/REPLACE/父级删除路径、
  旧评级读取不依赖当前人工核验、单因子范围、计算级 FAILED、保存前摘要不一致、
  Schema 17→18 保留 3,147 条因子收益数据及其摘要、v18 迁移失败回滚；
- 提交收尾三项核对已通过：C3 评级相关读/写连接均启用 `PRAGMA foreign_keys=ON`；
  Schema 18 版本、字段、约束、10 个触发器、6 个索引和迁移幂等由清单测试验证；
  FAILED 审计使用主事务回滚后的独立连接和新事务；
- 全量回归：`portfolio_system/tests` 300 项、根目录 `tests` 6 项，合计 306 项通过；
- C3-2-1 已独立提交并打标签 `v2.1-phase2b3c3-2-1-accepted`；代码版本与生产数据库
  版本独立管理。C3-2-1 收尾时 C3-2-2/3/4 未启动；后续 C3-2-2 冻结与实现见第 19 节；
  C3-2-3（只读 API）、C3-2-4（端到端测试、历史追溯、全量回归与验收）未启动；
  C3-3/C4/C5 未启动；
- 生产库保持 Schema 15，`factor_return_series` 3,147 行，`factor_catalog.quality_status`
  全部 13 个为 `UNASSESSED`，无评级持久化表；未迁移、未重启、未执行生产因子回归。

## 19. C3-2-2 冻结指引与实现结果（已验收）

- C3-2-2 指引于 2026-12-17 原则性通过并按六项裁决最终冻结：
  [`C3_2_2_DEVELOPMENT_GUIDE.md`](C3_2_2_DEVELOPMENT_GUIDE.md)；
- 冻结边界：不改变 Schema 18；G1/G2 为必修项；不新增 finalization 表/列；
  `COMMIT_OUTCOME_UNKNOWN` 是返回层错误类型；当前 `factor_catalog` 作为多因子预期集合，
  目录差异使用独立 `FACTOR_CATALOG_DRIFT`，不能直接判定历史损坏；无运行级元数据时不
  强行写 FAILED；不启动 C3-2-3/C3-2-4、C3-3、C4/C5；
- G1 已实现：主错误、rollback/close 错误、审计错误分层保留；rollback 失败后仍通过新连接、
  新事务尝试独立 FAILED 审计；审计也失败时返回 `RATING_AUDIT_PERSISTENCE_FAILED`；
- G2 已实现：完整响应在 COMMIT 前构造；COMMIT 成功后的返回阶段不再写 FAILED 审计；
  COMMIT 抛异常时先关闭/释放主连接，再用新连接核查运行及完整结果；无法确认时返回
  `COMMIT_OUTCOME_UNKNOWN`，不写虚假 FAILED、不自动重复运行；审计自身 COMMIT 也按
  成功/失败/不确定语义处理；
- 新增只读 `verify_factor_quality_rating_run_consistency`，返回 `integrity_ok`、
  `catalog_drift`、`quality_run_scope_mismatch`、结果集合、摘要和编号化问题；
  `FACTOR_CATALOG_DRIFT` 独立报告；
- 新增 22 项测试：故障恢复 12、不可变 4、一致性 6；覆盖 T406–T418，包括 COMMIT 不确定、
  rollback+close 同时失败、目录漂移、`ignore_check_constraints`、REPLACE/UPSERT/递归
  触发器最终状态和审计 COMMIT 不确定；
- 全量回归：`portfolio_system/tests` 322 项、根目录 `tests` 6 项，合计 328 项通过；
- 未修改 Schema 18、C3-1 评级规则、生产数据库；生产仍为 Schema 15、3,147 条因子收益、
  13 个 `UNASSESSED` 质量状态；未迁移、未重启、未执行因子回归；
- C3-2-2 已验收并独立提交、推送，标签 `v2.1-phase2b3c3-2-2-accepted`；
  C3-2-3 API 契约随后冻结（见第 20 节）；C3-2-4、C3-3、C4/C5 未启动。

## 20. C3-2-3 只读 API 设计冻结与实现结果（2026-12-18，已验收）

- 设计冻结指引：[`C3_2_3_DEVELOPMENT_GUIDE.md`](C3_2_3_DEVELOPMENT_GUIDE.md)；
- 状态：API 契约设计冻结，**已验收并独立提交**；基线为 C3-2-2 `c3f3a6d`；
- 范围：五个 GET 端点、读取服务、完整性/证据解释、HTTP 路由和 T419–T431；
- 三个严格分离的概念：
  - `stored_rating`：数据库实际保存的因子评级，永不改写；
  - `effective_rating`：读取完整性复核后允许展示的评级，仅为 API 派生值；
  - `run_status`：运行级 `SUCCESS`/`PARTIAL`/`FAILED`；
- 当前评级选择：按因子结果 `as_of_date DESC, rating_run_id DESC`；`SUCCESS`/`PARTIAL`
  参与，`FAILED` 零结果不遮蔽旧结果；`PARTIAL` 的 `UNASSESSED` 不回退旧 `PASS`；
- 当前列表只返回有持久化结果的因子，返回 `has_persisted_rating` 和
  `factor_catalog_status`；`RETIRED` 历史结果不静默丢弃；
- as-of 查询同时按 `run.as_of_date <= D` 和 `run.generated_at < D 次日
  Asia/Shanghai 00:00` 截断，防止未来创建的评级污染历史查询；
- 读取完整性使用独立 `integrity_status`（`VALID`/`WARNING`/`ERROR`/
  `INSUFFICIENT_EVIDENCE`；运行列表默认 `NOT_CHECKED`），**不复用 QF010**；
- 运行级完整性错误使该运行全部结果有效评级降为 `UNASSESSED`；单因子局部错误只降级
  该因子；目录漂移警告不降级；`stored_rating` 保留；
- `ERROR`/`INSUFFICIENT_EVIDENCE` 结果的有效评级不得为 `PASS`；读取时完整性原因不追加
  到持久化 `rating_reasons`；
- 历史解释只使用持久化 `rating_reasons`/`review_evidence` 和对应 `quality_run_id`
  的原始检查，不读取当前人工核验表、不重算评级；
- 运行列表按 `rating_run_id DESC`，使用 `limit`/`offset`/`total`/`has_more`，默认
  `integrity_status=NOT_CHECKED`；运行详情返回轻量摘要和完整完整性；
- 不新增独立完整性端点；GET 不写入、不计算、不迁移；Schema 15/缺表返回 503；
- 生产仍为 Schema 15；未修改 Schema 18、C3-1 规则或 C3-2-2 语义；C3-2-4 设计随后
  冻结（见第 21 节）；C3-3、C4/C5 未启动。
- 实现文件：新增 `portfolio_system/factor_quality_rating_api.py`；在 `server.py`
  增加五个 GET 路由；在 `factor_quality_rating_store.py` 增加向后兼容的逐结果
  JSON 容错读取选项；新增 `test_factor_quality_rating_api.py`（13 项，T419–T431）；
- 实现结果支持 `stored_rating`/`effective_rating`/`run_status` 三分离、运行级与
  单因子局部完整性降级、as-of 的 `as_of_date` + `generated_at` 截断、
  `has_persisted_rating`、`factor_catalog_status`、运行列表 `limit`/`offset`/
  `total`/`has_more`、运行详情摘要和 explain；
- 全量回归：`portfolio_system/tests` 335 项 + 根目录 `tests` 6 项，合计 341 项通过；
- C3-2-3 已验收并独立提交、推送，标签 `v2.1-phase2b3c3-2-3-accepted`；
  生产仍为 Schema 15。C3-2-4 已验收并独立提交；C3-3、C4/C5 未启动。

## 21. C3-2-4 范围、设计与实现结果（2026-12-18，已验收）

- 范围评审：[`C3_2_4_SCOPE_REVIEW.md`](C3_2_4_SCOPE_REVIEW.md)；
- 开发指引：[`C3_2_4_DEVELOPMENT_GUIDE.md`](C3_2_4_DEVELOPMENT_GUIDE.md)；
- 实施报告：[`C3_2_4_IMPLEMENTATION_REPORT.md`](C3_2_4_IMPLEMENTATION_REPORT.md)；
- 验收记录：[`V2.1_PHASE2B3C3_2_4_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_4_ACCEPTANCE.md)；
- 状态：已验收并独立提交；基线为 C3-2-3 `b173906`；标签
  `v2.1-phase2b3c3-2-4-accepted`；
- 方案：选项 B，C3-2 最终验收 + 最小显式管理 CLI；
- CLI：独立模块 `portfolio_system/factor_quality_rating_cli.py`，只调用
  `create_factor_quality_rating_run`；不直接写评级表、不独立调用 C3-1 落库、
  不自动迁移、不自动重试、不自动去重、不提供 HTTP 写路由、无后台调度；
- 每次显式触发形成独立运行；审计失败必须明确报告，不伪装成正常失败运行；
- 测试：`T432–T436` 为 CLI 专项测试；`T401–T405` 为 C3-2 全链路总体验收；
- C3-2-4 同时完成迁移/回滚、历史隔离、全量回归、C3-2 最终验收；
- 生产仍为 Schema 15；不迁移、不重启、不执行生产因子回归；C3-3/C4/C5 未启动；
- 实现：新增独立 CLI `portfolio_system/factor_quality_rating_cli.py`；
  新增 `test_factor_quality_rating_cli.py`（5 项 T432–T436）和
  `test_factor_quality_rating_c3_2_acceptance.py`（6 项，T401–T405 全链路 +
  Schema18 remigration 保留评级历史）；
- 全量回归：`portfolio_system/tests` 346 项 + 根目录 `tests` 6 项，合计 352 项通过；
- Schema 17→18 迁移、v18 失败回滚和 3,147 条收益保持由既有迁移测试继续覆盖；
- C3-2-4 已验收并独立提交、推送，标签 `v2.1-phase2b3c3-2-4-accepted`；
  C3-3、C4、C5 未启动；生产仍为 Schema 15。
