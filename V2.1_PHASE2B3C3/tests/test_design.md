# Phase 2B-3C-3 测试设计

- **适用阶段：** C3-1 至 C3-3
- **C3-0 已实现的配置校验：** `portfolio_system/tests/test_factor_quality_rating_rules.py`（14 项）
- **测试基线：** 原有 199 项（`portfolio_system/tests` 193 + 根目录 `tests` 6）
- **总目标：** C3 结束前新增不少于 35 项测试；覆盖 T301–T335、所有硬性规则分支、
  证据/状态矩阵、历史人工核验 as-of、历史不可变、多因子隔离、API/DB 一致性和前端展示
- **C3-1 强制新增：** T358–T365 历史人工核验 as-of 过滤测试，不得推迟到 C5
- **C3-2-1 已实现：** 持久化服务 13 项、Schema 17→18 迁移 3 项，共 16 项；
  当前 `portfolio_system/tests` 300 项、根目录 `tests` 6 项，合计 306 项
- **C3-2-2 已验收：** 故障恢复 12 项、不可变性 4 项、一致性 6 项，共 22 项；
  当前 `portfolio_system/tests` 322 项、根目录 `tests` 6 项，合计 328 项；
  验收记录见 [`V2.1_PHASE2B3C3_2_2_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_2_ACCEPTANCE.md)
- **C3-2-3 已验收：** API 契约已冻结；T419–T431 共 13 项已实现并通过；
  当前 `portfolio_system/tests` 335 项、根目录 `tests` 6 项，合计 341 项；
  详见 [`C3_2_3_DEVELOPMENT_GUIDE.md`](../C3_2_3_DEVELOPMENT_GUIDE.md)；
  验收记录见 [`V2.1_PHASE2B3C3_2_3_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_3_ACCEPTANCE.md)
- **C3-2-4 已验收：** 选项 B；CLI 独立模块；T432–T436 共 5 项已实现；
  T401–T405 全链路及 remigration 保护共 6 项已实现；总测试 352 项；
  详见 [`C3_2_4_DEVELOPMENT_GUIDE.md`](../C3_2_4_DEVELOPMENT_GUIDE.md)；
  验收记录见 [`V2.1_PHASE2B3C3_2_4_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_4_ACCEPTANCE.md)

## 1. 测试分层和文件规划

实际可运行的 Python 测试放在 `portfolio_system/tests/`，以便统一由
`python -m unittest discover -s portfolio_system\tests -t .` 发现。阶段目录保留设计映射。

| 测试文件 | 内容 |
|---|---|
| `test_factor_quality_rating_rules.py` | C3-0 已存在（14 项）：24 检查码动态校验、规则字段、状态矩阵、异常语义/as-of 契约、NA/证据策略 |
| `test_factor_quality_rating_basic.py` | T301–T310、T352–T356、T368 |
| `test_factor_quality_rating_hard_fail.py` | T311–T317、T336–T343、T366 |
| `test_factor_quality_rating_evidence.py` | T318–T328、T344–T351、T358–T365、T367 |
| `test_factor_quality_rating_state_transitions.py` | T329–T335、T357 |
| `test_factor_quality_rating_persistence.py` | C3-2-1 已实现（13 项）：写入服务、范围/结果完整性、摘要校验、失败类型、审计、数据库约束、连接 FK 配置 |
| `test_factor_quality_rating_migration.py` | C3-2-1 已实现（3 项）：Schema 17→18、3,147 条因子收益数据与摘要保持、失败回滚、结构清单/幂等 |
| `test_factor_quality_rating_fault_recovery.py` | C3-2-2 已实现（12 项）：T406–T412、T415、T418；进程崩溃、锁、COMMIT 三态、G1/G2、审计/重试/DB 不可用 |
| `test_factor_quality_rating_immutability.py` | C3-2-2 已实现（4 项）：T413、T417；直接追加、REPLACE/UPSERT/递归触发器最终状态、ignore_check_constraints、FK-off |
| `test_factor_quality_rating_consistency.py` | C3-2-2 已实现（6 项）：T414、T416；只读一致性、状态/结果/范围、目录漂移 |
| `factor_rating_fault_support.py` | C3-2-2 测试辅助：连接代理、最终状态快照、目录漂移构造 |
| `test_factor_quality_rating_isolation.py` | 计划用于 C3-2-4 的历史隔离/无外部副作用回归 |
| `test_factor_quality_rating_api.py` | C3-2-3 已实现（13 项）：T419–T431；T404 为总体验收 |
| `test_factor_quality_rating_cli.py` | C3-2-4 已实现（5 项）：T432–T436 CLI 专项 |
| `test_factor_quality_rating_c3_2_acceptance.py` | C3-2-4 已实现（6 项）：T401–T405 全链路 + Schema18 remigration 保护 |
| C3-3 前端/API 测试 | T501–T503 |

## 2. 测试数据与环境原则

- 每个用例使用独立的临时数据库；复制 fixture，不在原 fixture 上修改；
- 评级测试使用合成质量运行：每个已生成因子 24 条检查行，允许通过测试辅助器修改原始状态、
  details、report_json、质量规则版本和人工核验记录；
- fixture 的质量运行必须能被实际质量检查码清单校验，不能只按“24 条”假设；
- 所有测试检查原始检查行未被评级过程重写/删除；
- ASOF002 严格历史证据使用显式
  `system_replay_available` 与 `source_asof_evidence_complete`；
- T327 优先复用 C2 的未来修订扰动基础设施，在独立副本中产生未来修订数据后执行评级；
- 人工核验测试在临时数据库中显式设置 `reviewed_at`（Asia/Shanghai 时区语义），
  固定 as-of 日期，不依赖当前时间；
- 不得向 `factor_quality_anomaly_reviews` 插入 Schema 17 不存在的 `CONFIRMED_VALID` /
  `UNKNOWN_CAUSE` review_status；这些只能通过语义层验证，不修改数据库 CHECK 枚举；
- T327/T328 等用独立副本；测试不触发生产迁移、服务重启或因子回归；
- 测试辅助器和用例不得写入 `tenyuan/` 或 `portfolio_system/integrate.py` 的腾元整合改动。

## 3. 核心测试 T301–T335

### 3.1 基础与完整性

| ID | 场景 | 关键输入 | 期望 |
|---|---|---|---|
| T301 | 所有适用检查 PASS | 24 条检查均 PASS；ASOF002 两项严格证据为 true；无异常候选 | `PASS`；无 hard failure / evidence gap / warning |
| T302 | 普通 WARNING | 单个覆盖率 WARNING，其余通过；证据完整 | `WARNING`；命中对应 W-* 规则 |
| T303 | 任一硬失败 | 单个确定性硬失败（如 CON002/QF006），其余通过 | `FAIL` |
| T304 | 关键证据不足 | 检查无法验证（如参考缺失导致非合法 NA），无硬失败 | `UNASSESSED`，`QF007` |
| T305 | 缺失关键检查 | 缺少一个必需检查码 | `UNASSESSED`，`QF009` / `MISSING_REQUIRED_CHECK` |
| T306 | NA 无理由 | SRC001 为 NA 且 details.reason 为空 | `UNASSESSED`，`QF007` / `NA_REASON_MISSING` |
| T307 | 合法 NA 且其余通过 | SRC001–003 为 NA，理由完整；其余 21 条 PASS | `PASS`，`na_checks=3` |
| T308 | 未知适用检查 | 额外插入未知检查码；其余通过 | `UNASSESSED`，`QF009` / `UNKNOWN_CHECK_RULE` |
| T309 | 无检查记录 | 因子存在但没有检查行，例如未生成收益序列 | `UNASSESSED`，`QF009` |
| T310 | 质量运行不存在 | 请求任意不存在的 quality_run_id，或构造虚拟 ID | 拒绝评级请求；不产生可追溯的成功评级 |

### 3.2 硬性失败分支

| ID | 场景 | 关键输入 | 期望 |
|---|---|---|---|
| T311 | ASOF001 FAIL | ASOF001 原始 FAIL 且明细完整 | `FAIL`，`QF001` |
| T312 | FRESH001 FAIL | FRESH001 原始 FAIL，沿用现有阈值 | `FAIL`，`QF002` |
| T313 | VAL001 FAIL | VAL001 原始 FAIL | `FAIL`，`QF003` / `RETURN_RECONSTRUCTION_MISMATCH` |
| T314 | VAL002 FAIL | VAL002 原始 FAIL | `FAIL`，`QF003` / `RETURN_BASIS_MISMATCH` |
| T315 | CONFIRMED_DATA_ERROR | 截至 as-of 的有效核验为 `CONFIRMED_DATA_ERROR`，结构字段完整 | `FAIL`，`QF004` |
| T316 | 其余 PASS + 硬失败 | 23 条 PASS 加一个硬失败 | `FAIL`；硬失败不得被 PASS 多数抵消 |
| T317 | 硬失败 + 证据不足 | 一个硬失败同时 ASOF002 证据不足 | `FAIL`；证据不足不得掩盖硬失败 |

### 3.3 证据、异常与 as-of

| ID | 场景 | 关键输入 | 期望 |
|---|---|---|---|
| T318 | 仅待核验异常 | ANOM001 原始 WARNING，截至 as-of 最新核验 PENDING_REVIEW；其余通过 | `WARNING`；包含待核验数量 |
| T319 | 仅有效市场事件异常 | ANOM001 原始 WARNING，核验为 `CONFIRMED_MARKET_EVENT`（语义别名 `CONFIRMED_VALID`）；其余通过 | `PASS`；该异常不降级 |
| T320 | 未知原因异常 | ANOM001 原始 WARNING，候选预分类 UNCLASSIFIED 且无核验；其余通过 | `WARNING`，`ANOMALY_UNKNOWN_CAUSE` |
| T321 | ASOF002 证据不足 | ASOF002 WARNING，无硬失败 | `UNASSESSED`，`QF008` |
| T322 | 系统重放可用、来源不完整 | `system_replay_available=true`、`source_asof_evidence_complete=false` 或缺失 | `UNASSESSED`，`QF008` |
| T323 | 来源完整、系统重放不可用 | `source_asof_evidence_complete=true`、`system_replay_available=false` | `UNASSESSED`，`QF008` |
| T324 | 两项严格证据均完整 | 两项均为 true，其余检查通过 | 允许继续评级；无其他问题时 `PASS` |
| T325 | 缺少 available_at | 因子行缺少显式 available_at | 不得 `PASS`；ASOF002 证据不足 → `UNASSESSED`（`QF008`） |
| T326 | 缺少历史修订证据 | ASOF002 报告缺失修订历史/版本证据 | `UNASSESSED`，`QF008` |
| T327 | 未来修订进入输入 | 在独立副本中设置 T 之后修订；重新执行 as-of 评级 | 时间合规/证据检查触发；不得 `PASS`（按实际检查为 `QF001` 或 `QF008`） |
| T328 | 摘要/质量运行不一致 | 质量报告/摘要与检查行或重算摘要不一致 | `UNASSESSED`，`QF010` |

### 3.4 评级状态转换

| ID | 转换 | 构造方法 | 期望 |
|---|---|---|---|
| T329 | UNASSESSED → PASS | 先缺证据，再在新运行中补齐证据/检查 | 新结果 `PASS`；旧结果保留 |
| T330 | PASS → FAIL | 在新运行中引入确定性硬失败 | 新结果 `FAIL` |
| T331 | PASS → WARNING | 在新运行中引入普通 WARNING | 新结果 `WARNING` |
| T332 | WARNING → PASS | 移除 WARNING 后新建运行 | 新结果 `PASS` |
| T333 | FAIL → PASS | 移除硬失败且其余通过 | 新结果 `PASS` |
| T334 | FAIL → UNASSESSED | 移除硬失败，但保留 ASOF 证据缺口 | 新结果 `UNASSESSED` |
| T335 | 规则版本变化 | 使用新的评级规则版本创建新运行 | 产生新运行；旧运行/旧结果不可变 |

## 4. C3-1 扩展分支测试

| ID | 场景 | 期望 |
|---|---|---|
| T336 | QF005：有效 `CONFIRMED_DATA_ERROR` + 完整结构化核验证据 + `reason_code=CRITICAL_SOURCE_MISSING`（及 `CRITICAL_SOURCE_UNVERIFIABLE` 变体） | `FAIL`；保留 QF004/QF005 证据；缺失或无效字段不自动升级 QF005 |
| T337 | QF006：CON001 重复日期明细完整，原始 WARNING；另测明细缺失 | 完整：`FAIL`，QF006；不完整：`UNASSESSED`，QF007；不存在 CON001 轻微缺口 WARNING 分支 |
| T338 | QF006：CON002–CON006 各类确定性失败（冲突、顺序、频率/周期、日期、范围） | 全部 `FAIL`；原因码逐项正确 |
| T339 | QF011：COV001 FAIL 且证据完整 | `FAIL` |
| T340 | QF011：COV003 FAIL 且证据完整 | `FAIL` |
| T341 | QF011：COV004 FAIL 且证据完整 | `FAIL` |
| T342 | QF011：COV005 FAIL 且证据完整 | `FAIL` |
| T343 | COV006：缺/部分参考日历导致 FAIL；另测参考日历完整、真实覆盖违反硬阈值 | 缺/部分 → `UNASSESSED`（QF007）；完整 → `FAIL`（QF011） |
| T344 | QF007：ANOM002/ANOM003 因历史/波动证据不足为 NA | `UNASSESSED`（QF007） |
| T345 | QF007：VAL003 来源缺失或空重建导致证据不足 | `UNASSESSED`，不用普通 VAL003 WARNING |
| T346 | QF007/QF008：FRESH001 WARNING 但原因证据不完整或 UNKNOWN_CAUSE | `UNASSESSED`（QF007），不是 WARNING |
| T347 | QF010：检查行 rule_version 与质量运行不一致 | `UNASSESSED`，QF010 / `CHECK_RULE_VERSION_MISMATCH` |
| T348 | QF010：report_json 汇总与检查行计数不一致 | `UNASSESSED`，`QUALITY_RUN_REPORT_CHECK_MISMATCH` |
| T349 | QF010：因子定义版本/构建版本来源缺失 | `UNASSESSED`，QF010 |
| T350 | 质量规则版本未知/未来不兼容 | 未知 → `UNASSESSED`；未来不兼容 → 拒绝请求 |
| T351 | 评级规则文件缺失/不可读 | 不得 `PASS`；`UNASSESSED`，`RATING_RULE_FILE_MISSING` |
| T352 | 全部 13 个因子目录识别 | 5 个生成因子可评级；8 个无序列因子为 `UNASSESSED`，无默认 PASS |
| T353 | 多因子隔离 | 修改/破坏一个因子的质量证据不改变其他因子结果 |
| T354 | 批量部分失败记录 | 单因子计算异常产生 `UNASSESSED` 结果，运行 `PARTIAL`，不得伪装全量成功 |
| T355 | 计数语义 | 五类计数只统计实际检查行；缺失检查仅进入 evidence_gaps |
| T356 | 无副作用 | 评级前后 factor_return_series、factor_catalog.quality_status、质量快照和原检查行保持不变 |
| T357 | 确定性重跑 | 相同输入、相同规则版本重跑的 data_digest 和原因码一致 |

## 5. C3-1 历史人工核验 as-of 测试（必须）

| ID | 场景 | 期望 |
|---|---|---|
| T358 | 12月10日质量检查只有12月15日核验，查询 T=12月10日 | 未来核验被忽略；候选保持 `PENDING_REVIEW`，不得体现12月15日结论 |
| T359 | `reviewed_at` 在 T 当天或之前（含 T 当天结束边界） | 该核验在 as-of T 查询中可见；记录/时间边界确定 |
| T360 | 多个 eligible 记录，按 `reviewed_at DESC, id DESC`；另存在 reviewed_at>T 的更新记录 | 选择最新 eligible 记录；未来记录完全不影响结果 |
| T361 | 先有 T 的历史评级，再追加晚于 T 的核验；重新查询/重算历史 | 旧历史评级结果不变；新评级运行才可使用新核验 |
| T362 | 最新 eligible 记录缺 reviewer/证据/review_version 等必要字段 | 该异常 `UNASSESSED`（QF007 / ANOMALY_REVIEW_EVIDENCE_INCOMPLETE）；不得回退旧记录 |
| T363 | 核验指纹、因子、质量运行关联或 previous_review_id 链无效 | `UNASSESSED`；未来无效记录不污染 as-of T |
| T364 | QF005 的 8 项结构化核验证据正反例；含 PENDING 允许 reviewer 缺失 | 完整且来源原因匹配 → QF005；缺字段/无效 → 不自动 QF005，按 QF007/UNASSESSED |
| T365 | 直接调用 `resolve_anomaly_review(fingerprint, as_of_date)` 的边界/排序/无写入测试 | 结果确定、只读、与 4 节筛选一致；不伪造 CONFIRMED_VALID/UNKNOWN_CAUSE 数据库状态 |

## 6. 其他 C3-1 冻结规则与基线测试

| ID | 场景 | 期望 |
|---|---|---|
| T366 | 质量运行引用/范围：缺失运行、虚拟 ID、其他因子单因子运行、批量用单因子运行、混用检查规则版本 | 缺失/错因子/批量单因子 → 拒绝；混用版本 → QF010/UNASSESSED；不得借用其他因子检查 |
| T367 | 独立历史证据字段：C3-1 输出/持久化同时保留 replay 与 source，不互相推断；质量规则版本保持 2.1.4 | 两个字段独立保存；质量规则版本仍为 2.1.4；ASOF002 源证据不完整时 QF008 |
| T368 | 当前五个因子规则推导复现 | 使用 C2 生产副本或等价夹具中的五个因子（FRESH001 FAIL、ASOF002 证据不足）推导均为 `FAIL`；只做临时/独立环境验证，不修改生产 |

## 7. C3-2 持久化、不可变性与 API 测试

| ID | 场景 | 期望 |
|---|---|---|
| T401 | 追加式历史/触发器 | 对评级运行和结果执行 UPDATE/DELETE 被数据库拒绝；旧历史保留 |
| T402 | 新核验/新运行兼容 | 新核验、新质量运行或新规则版本只新增评级运行；旧运行结果不被重写 |
| T403 | 事务与失败记录 | 结果写入失败时无部分成功；失败/部分失败运行明确记录，查询不伪造成功 |
| T404 | API/DB 一致性 | GET 列表、单因子、运行列表、运行详情、解释端点与数据库一致；只读、不改写 |
| T405 | 无外部副作用 | 评级写入不改变 factor_catalog.quality_status、C4 快照、收益序列、现有质量运行/检查/核验 |

### 7.1 C3-2-1 已实现的持久化测试

`test_factor_quality_rating_persistence.py`（13 项）：

- 相同 `input_digest` 连续两次形成两条独立运行；
- 13 因子批次中单因子计算异常仍保存 13 条结果，异常因子 `UNASSESSED`、运行 `PARTIAL`；
- 结果插入失败时主事务完全回滚，独立写入零结果 `FAILED` 审计；
- 独立审计写入也失败时返回 `RATING_AUDIT_PERSISTENCE_FAILED`，不伪称审计已形成；
- 父运行与子结果的 `quality_run_id` 不一致时数据库拒绝；组合外键/因子关联保护存在；
- 运行/结果 UPDATE、DELETE、`INSERT OR REPLACE`、父级删除和外键间接路径均被拒绝；
- 旧评级读取/摘要复核不依赖当前人工核验表状态；
- 单因子质量运行只保存 1 条结果，并拒绝其他因子结果；
- 计算级 `FAILED` 运行零结果、失败摘要带 `RATING_COMPUTATION_FAILED`；
- 保存前 `data_digest` 不一致时拒绝成功结果并进入失败审计；
- Schema 17 下写入服务拒绝运行，不自动迁移；
- 评级写入不改变因子收益、质量运行/检查/核验/快照和目录质量状态；
- C3-2 写入/读取、C3-1 引擎/评级读取和核验解析连接均启用 `PRAGMA foreign_keys=ON`。

`test_factor_quality_rating_migration.py`（3 项）：

- Schema 17→18 升级前后保留 3,147 条因子收益数据及其确定性摘要，既有目录状态不变；
- v18 DDL 中途失败时表、触发器、版本行和 `user_version` 全部回滚；
- Schema 18 字段、约束、10 个触发器、6 个索引、外键和重复迁移幂等与冻结结构一致。

T401–T405 的端到端与 API 一致性仍由 C3-2-4 继续完成；C3-2-1 覆盖持久化、失败恢复、
数据库约束和旧历史读取，C3-2-2 进一步覆盖故障恢复、间接路径和只读一致性。

### 7.2 C3-2-2 已实现的故障恢复与完整性测试

`test_factor_quality_rating_fault_recovery.py`（12 项）：

- T406/T407：commit 前/后子进程崩溃；
- T408：SQLite 写锁竞争与短超时；
- T409（3 项）：COMMIT 异常但实际已提交、确认未提交、结果无法确认；
- T410：COMMIT/rollback/close 同时失败（G1），主错误、清理错误和独立审计保留；
- T411：COMMIT 前响应构造失败（G2），不得形成“成功运行 + 虚假 FAILED”；
- T412（2 项）：审计 COMMIT 成功后异常核查、审计 COMMIT 结果未知；
- T415：失败后重试形成新运行，不覆盖旧审计/旧结果；
- T418：数据库缺失/不可用等边界失败无部分行。

`test_factor_quality_rating_immutability.py`（4 项）：

- T413：直接追加结果后由 input digest/一致性复核检测，且复核不写数据库；
- T417（3 项）：REPLACE/UPSERT/递归触发器最终状态、`ignore_check_constraints`
  非法状态识别、`foreign_keys=OFF` 父级删除后历史行保留但被复核发现。

`test_factor_quality_rating_consistency.py`（6 项）：

- T414（4 项）：有效运行、SUCCESS 零结果、FAILED 有结果、质量运行范围不一致；
- T416（2 项）：当前因子目录新增因子、series_status 变化分别返回
  `FACTOR_CATALOG_DRIFT`，不误判历史损坏。

C3-2-2 最终 22 项测试全部通过；全量 `portfolio_system/tests` 322 项、根目录 `tests`
6 项，合计 328 项通过。

### 7.3 C3-2-3 已验收测试（T419–T431）

文件：`test_factor_quality_rating_api.py`，共 13 项 T419–T431；T404 保留为总体
API/DB 一致性验收。

| 范围 | 验收重点 |
|---|---|
| T419–T421 | 当前评级选择、`FAILED` 不遮蔽旧评级、`PARTIAL`/`UNASSESSED`、`has_persisted_rating` |
| T422–T424 | as-of 的 `as_of_date` + `generated_at` 截断、精确运行、无结果 HTTP 语义 |
| T425–T427 | 目录成员/`RETIRED` 历史因子、目录漂移、`integrity_status` 及运行级/单因子降级范围 |
| T428–T429 | 运行列表分页/`NOT_CHECKED`、运行详情轻量摘要和完整性状态 |
| T430–T431 | explain 完整证据/原始检查、只读约束、Schema 15/缺表 503、不自动迁移 |

已断言：GET 不计算评级、不修改数据库；历史解释不读取当前人工核验表；原始检查来自
对应 `quality_run_id`；`stored_rating`、`effective_rating`、`run_status` 三者不混淆；
不复用 QF010；生产库不迁移。C3-2-3 全量 341 项通过。

### 7.4 C3-2-4 CLI 专项测试（已实现）

文件：`test_factor_quality_rating_cli.py`，共 5 项 T432–T436，全部通过。

| ID | 场景 | 验收重点 |
|---|---|---|
| T432 | CLI 参数解析 | 必填参数、非法参数、帮助信息 |
| T433 | CLI 正常调用写入服务 | 成功返回运行 ID 和结果摘要 |
| T434 | 计算失败/持久化失败/审计失败 | 错误传递；审计失败不伪装成正常失败运行 |
| T435 | 不直接写表、不独立计算落库、不自动迁移 | 只委托 C3-2-1 写入服务 |
| T436 | 重复执行 | 形成独立运行；不自动去重、不自动重试 |

T401–T405 继续作为 C3-2 全链路总体验收，不能用 CLI 专项替代。
CLI 模块为 `portfolio_system/factor_quality_rating_cli.py`，不把 `main()` 放进
`factor_quality_rating_store.py`。

### 7.5 C3-2-4 全链路验收测试（已实现）

文件：`test_factor_quality_rating_c3_2_acceptance.py`，共 6 项：

- T401 追加式历史/不可变保护端到端；
- T402 新核验/新运行不重写旧运行；
- T403 失败审计、无部分成功；
- T404 API/数据库端到端一致；
- T405 评级写入不改变非评级数据；
- Schema18 remigration 保留评级历史（配合既有迁移测试覆盖 Schema17→18、
  v18 失败回滚和 3,147 条收益保持）。

最终全量：`portfolio_system/tests` 346 项 + 根目录 `tests` 6 项，合计 352 项通过。

## 8. C3-3 前端与回归

| ID | 场景 | 期望 |
|---|---|---|
| T501 | 前端评级展示 | 展示当前评级、规则版本、as-of、质量运行 ID、证据、硬失败/缺口/警告原因、严格历史标记 |
| T502 | 前端历史与一致性 | 历史评级可切换/查看；与 API 返回一致；不展示或推断 C5 研究准入 |
| T503 | 全量回归与生产保持 | 原有 199 项全部通过；新增测试统计达标；生产仍为 Schema 15、未被迁移；服务未重启 |

## 9. 硬性规则覆盖映射

| 规则 | 必测用例 |
|---|---|
| QF001 | T311 |
| QF002 | T312 |
| QF003 | T313、T314 |
| QF004 | T315、T336 |
| QF005 | T336、T364 |
| QF006 | T303、T337、T338 |
| QF007 | T304、T306、T337、T343、T344、T345、T346、T362、T363 |
| QF008 | T321、T322、T323、T324、T325、T326、T327、T367 |
| QF009 | T305、T308、T309、T352、T354 |
| QF010 | T328、T347、T348、T349、T350、T351、T366 |
| QF011（已批准） | T339、T340、T341、T342、T343 |

## 10. 验收门槛

1. 原有 199 项测试全部通过；
2. C3 新增测试不少于 35 项，且 T301–T335 全部实现；
3. 所有硬性/证据规则分支有直接测试，覆盖率 100%（分支覆盖或等价逐分支测试）；
4. T358–T365 历史人工核验 as-of 测试全部在 C3-1 完成；
5. 状态矩阵的最高优先级在 T316/T317/T329–T335 得到验证；
6. 历史追加式、不可修改/删除和多因子隔离由 C3-2 自动测试证明；
7. API/DB/前端一致性由 C3-2/C3-3 测试证明；
8. 生产库仍为 Schema 15，`factor_catalog.quality_status`、因子收益和 C4 快照未被 C3 修改。
