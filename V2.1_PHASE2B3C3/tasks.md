# Phase 2B-3C-3 任务清单

## C3-0 验收修订清单（12/12）

2026-12-17 用户原则性验收通过，7 项正式决策按下述 12 项修订后冻结：

- [x] 新增 QF011，明确 COV001/003/004/005 硬失败触发条件；带完整证据才 QF011，缺失/部分参考或输入不完整走 QF007
- [x] 修订 QF006：CON001 只有 `duplicate_groups` 等确定性证据确认时才升级 FAIL；证据不足走 QF007
- [x] 明确 COV006 缺参考日历/部分参考日历返回 UNASSESSED
- [x] 明确 FRESH001 证据不足的 WARNING 返回 UNASSESSED；当前五个因子的 FAIL 保持 FAIL
- [x] 增加异常核验统一语义映射，不修改 Schema 17，不伪造 CONFIRMED_VALID/UNKNOWN_CAUSE 数据库状态
- [x] 增加异常核验 `reviewed_at` 的 as-of 约束：先过滤截止时点，再选最新 eligible 记录
- [x] 补充 QF005 8 项结构化核验证据字段及字段来源
- [x] 确认 C3-1 独立维护 `system_replay_available` 与 `source_asof_evidence_complete`
- [x] 确认质量规则版本保持 `2.1.4`，评级规则版本 `2.1.5`
- [x] 确认 `quality_run_id` 使用现有整数主键，禁止虚拟 ID、跨因子借用和混用检查版本
- [x] 确认 `rating_reasons` 采用 `{reason_code, message}` 对象
- [x] 补充规则配置校验和单元测试（C3-0 配置测试 14 项），两份 JSON 逐字节一致

## C3-0 规则冻结与提交

- [x] 质量规则 `2.1.4`、评级规则 `2.1.5`、代码 Schema 17 / 生产 Schema 15 基线
- [x] 固定 5 个生成因子、13 个因子定义、真实 24 检查码/120 条检查
- [x] 完整检查目录、标准化字段、原始/有效状态、严重度和证据状态设计
- [x] 定义 QF001–QF011、证据规则、NA 政策、异常语义/as-of、版本和摘要契约
- [x] 定义状态聚合矩阵、状态转换语义、计数语义、输出契约
- [x] 设计 C3-2 追加式 Schema 18 持久化、只读 API 和 C3-3 前端
- [x] 编写开发指引、spec、tasks、架构图、规则 JSON、测试设计、评审记录
- [x] 全量回归：原有 199 项 + C3-0 新增 14 项全部通过；生产未迁移/未重启
- [x] 记录验收意见；提交 C3-0 独立 commit 并创建 `v2.1-phase2b3c3-0-accepted` 标签
- [x] 不把腾元整合改动纳入 C3-0 提交

## C3-1 评级引擎（已验收）

2026-12-17 用户原则性验收通过，并确认提交前三项细节核对：
`reviewed_at` 完整自然日截止、历史核验关联完整性、摘要确定性。

- [x] 读取并校验运行时评级规则文件，拒绝未知/不兼容版本，实现 fail-closed
- [x] C3-1 为 `ASOF002` 增加独立 `source_asof_evidence_complete` 输出并保存 `system_replay_available`；质量规则保持 `2.1.4`
- [x] 实现原始检查加载、实际检查码目录校验、标准化、原始/有效状态和证据条件解析
- [x] 实现 QF001–QF011、W-*、PASS/NA 规则；实现覆盖率/连续性条件判定
- [x] 实现 `resolve_anomaly_review(fingerprint: str, as_of_date: date)`，按 `reviewed_at` 截止时点筛选、排序、关联校验、无效证据 fail-closed
- [x] 实现 QF005 8 项结构化核验证据与原始检测结果分离；PENDING/UNRESOLVED/UNKNOWN_CAUSE 计数
- [x] 实现质量运行真实整数 ID、因子范围、批量多因子运行、检查规则版本一致性校验
- [x] 实现状态聚合、硬失败优先、证据缺口降级、普通警告保留
- [x] 实现 data_digest / input_digest，包含因子/构建版本和本次采用的人工核验证据；实现 QF010
- [x] 实现：
  - `calculate_factor_quality_rating(factor_id, as_of_date, quality_run_id, rating_rule_version="2.1.5")`
  - `calculate_all_factor_quality_ratings(as_of_date, quality_run_id, rating_rule_version="2.1.5")`
- [x] batch 覆盖 factor_catalog 全部因子；无序列/检查因子为 UNASSESSED；单因子隔离；计算异常标记 PARTIAL
- [x] 实现 T301–T368 的 C3-1 测试，强制包含 T358–T365 历史人工核验 as-of 测试
- [x] 实现 T368 当前五个因子规则推导复现；只使用独立/临时环境，不修改生产
- [x] 确认评级不读取 `factor_catalog.quality_status`，不修改因子序列/检查/核验/快照/状态
- [x] 复核规则配置与代码行为一致；全量回归并提交 C3-1

## C3-2 持久化与只读 API（C3-2-0、C3-2-1、C3-2-2、C3-2-3、C3-2-4 已验收）

C3-2-0 于 2026-12-17 原则性验收通过，六项冻结决策全部同意，第 5 项按故障边界修订；
详见 [`C3_2_0_SCHEMA18_REVIEW.md`](C3_2_0_SCHEMA18_REVIEW.md)。

### C3-2-0 Schema 18 设计（已验收）

- [x] 冻结 Schema 18：`factor_quality_rating_runs`、`factor_quality_rating_results` 分表、一对多
- [x] 冻结字段归属：运行级字段只存运行表，结果保存五类计数、JSON 证据、独立证据字段和 `data_digest`
- [x] 冻结新增 `factor_series_status`，保证 C3-1 `data_digest` 历史可复核
- [x] 冻结完整保存 `review_evidence_json`，不保存独立 `checks_json`；原始检查继续由质量运行提供
- [x] 冻结持久化范围为质量运行范围：多因子保存 13 个结果，单因子保存 1 个结果
- [x] 冻结不按 `input_digest` 去重；每次管理触发形成独立运行
- [x] 冻结数据库/API 使用 `rating` 命名
- [x] 冻结失败类型：`RATING_COMPUTATION_FAILED`、`RATING_PERSISTENCE_FAILED`、`RATING_AUDIT_PERSISTENCE_FAILED`
- [x] 写入四项数据库约束：组合外键、`FAILED` 零结果、`SUCCESS`/`PARTIAL` 完整结果集、两表不可变与间接路径
- [x] 冻结迁移前备份、迁移后核验、只数据前允许回滚、产生评级数据后禁止破坏性回滚

### C3-2-1 持久化服务（已验收，独立提交标签 `v2.1-phase2b3c3-2-1-accepted`）

- [x] 实现 Schema 18 迁移：两表、索引、触发器、版本记录；Schema 17→18 增量、幂等
- [x] 实现评级运行和结果写入服务，范围由质量运行 `factor_code` 确定
- [x] 正常运行及全部结果同一事务提交；任一结果插入失败完整回滚
- [x] 实现失败类型和独立 `FAILED` 审计；审计成功/失败两条路径均可区分
- [x] 实现运行范围、结果集合、五类计数、版本、JSON 和摘要的保存前校验
- [x] 保存前复核 `data_digest` / `input_digest`；读取复核使用存储的完整核验证据
- [x] 实现最小读取/校验服务，支持旧评级读取不依赖当前人工核验表状态
- [x] 实现数据库级不可变：UPDATE/DELETE 阻断、`INSERT OR REPLACE` 防护、组合外键和零结果保护
- [x] 专项测试：同摘要双运行、13 因子单因子失败、结果写入失败回滚、审计成功/失败、外键拒绝、
  UPDATE/DELETE/REPLACE/外键路径、旧评级读取隔离、Schema 17→18 保留 3,147 条收益数据及摘要
- [x] 全量回归并汇报 C3-2-1；Schema 18 只进入代码/测试，不迁移生产

C3-2-1 验收阶段为 14 项测试（持久化 12、迁移 2），全量 304 项；提交收尾三项核对
追加 2 项基线守护测试（C3 连接 foreign_keys、Schema 18 结构清单），最终 16 项
（持久化 13、迁移 3）；全量回归 `portfolio_system/tests` 300 项、根目录 `tests` 6 项，
合计 306 项通过。C3-2-1 验收时 C3-2-2/3/4 未启动；C3-2-2 随后按下节推进。

### C3-2-2 不可变与异常恢复（验收通过；独立提交并打标签）

C3-2-2 冻结指引见 [`C3_2_2_DEVELOPMENT_GUIDE.md`](C3_2_2_DEVELOPMENT_GUIDE.md)。
验收记录见 [`V2.1_PHASE2B3C3_2_2_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_2_ACCEPTANCE.md)。

- [x] 故障恢复专项加固：SQLite 锁、连接失效、数据库不可用、崩溃边界、
  主事务/独立审计事务隔离和审计可见性
- [x] 不可变完整性测试深化：在 C3-2-1 已实现的触发器、`INSERT OR REPLACE` 防护、
  组合外键和 FAILED 零结果基础上，验证级联/外键/间接路径不能绕过保护；不重复实现触发器
- [x] 并发写入、边界场景、异常路径和事务失败后的恢复行为测试
- [x] G1：主错误/rollback/close 错误分层保留；rollback 失败后用新连接尝试独立审计
- [x] G2：响应在 COMMIT 前构造；COMMIT 异常后关闭原连接并用新连接核查运行与完整结果；
  结果不确定时返回 `COMMIT_OUTCOME_UNKNOWN`，不写虚假 FAILED、不自动重复运行
- [x] 审计自身 COMMIT 成功/失败/不确定语义核查
- [x] 只读一致性复核、`FACTOR_CATALOG_DRIFT`、结果集合/状态/FK/CHECK 边界识别
- [x] T406–T418 专项测试（22 项），含 REPLACE/UPSERT/递归触发器最终状态、
  `ignore_check_constraints`、COMMIT 不确定、rollback+close 同时失败、目录漂移
- [x] 不修改 Schema 18，不修改评级规则，不迁移生产，不重写 C3-2-1 正常成功路径

C3-2-2 新增 22 项测试（故障恢复 12、不可变 4、一致性 6）；全量回归
`portfolio_system/tests` 322 项、根目录 `tests` 6 项，合计 328 项通过。C3-2-2 已
验收并独立提交、推送，标签 `v2.1-phase2b3c3-2-2-accepted`；C3-2-3/C3-2-4 未启动。

### C3-2-3 只读 API（验收通过；独立提交并打标签）

设计冻结指引见 [`C3_2_3_DEVELOPMENT_GUIDE.md`](C3_2_3_DEVELOPMENT_GUIDE.md)。
验收记录见 [`V2.1_PHASE2B3C3_2_3_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_3_ACCEPTANCE.md)。

C3-2-3 API 按 2026-12-18 用户决定使用显式 `stored_rating` / `effective_rating` 字段；
数据库列仍为 `rating`。这是对 C3-2-0 “API 使用 `rating`”命名在 API 层的细化。

- [x] 实现只读 API：
  - `/api/v5/factors/quality-ratings`
  - `/api/v5/factors/{factor_id}/quality-rating`
  - `/api/v5/factors/quality-ratings/runs`
  - `/api/v5/factors/quality-ratings/runs/{run_id}`
  - `/api/v5/factors/{factor_id}/quality-rating/explain`
- [x] 本阶段不新增后台触发/管理写入入口；沿用 C3-2-1 显式写入服务，GET 全程只读
- [x] 读取时完整性复核使用独立 `integrity_status`；不复用 QF010；
  `ERROR`/`INSUFFICIENT_EVIDENCE` 结果的有效评级不得为 PASS
- [x] 实现 T404 及 C3-2-3 细化测试 T419–T431
- [x] 区分 `stored_rating`、`effective_rating` 与 `run_status`，支持运行级/单因子局部降级
- [x] as-of 查询同时按 `as_of_date` 和 `generated_at` 截断
- [x] 支持 `has_persisted_rating`、`factor_catalog_status`、`RETIRED` 历史因子

C3-2-3 实现文件：`factor_quality_rating_api.py`、`server.py`（五个 GET 路由）、
`factor_quality_rating_store.py`（向后兼容的逐结果 JSON 容错读取）、
`test_factor_quality_rating_api.py`（13 项，T419–T431）。全量
`portfolio_system/tests` 335 项 + 根目录 `tests` 6 项，合计 341 项通过。
C3-2-3 已验收并独立提交、推送，标签 `v2.1-phase2b3c3-2-3-accepted`；
C3-2-4 未启动。

### C3-2-4 完整回归与验收（验收通过；独立提交并打标签）

范围评审见 [`C3_2_4_SCOPE_REVIEW.md`](C3_2_4_SCOPE_REVIEW.md)；
开发指引见 [`C3_2_4_DEVELOPMENT_GUIDE.md`](C3_2_4_DEVELOPMENT_GUIDE.md)。
实施报告见 [`C3_2_4_IMPLEMENTATION_REPORT.md`](C3_2_4_IMPLEMENTATION_REPORT.md)。
验收记录见 [`V2.1_PHASE2B3C3_2_4_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_4_ACCEPTANCE.md)。

- [x] 实现独立 CLI 模块 `portfolio_system/factor_quality_rating_cli.py`；
  只调用 `create_factor_quality_rating_run`，不直接写表、不独立计算落库、不自动迁移
- [x] 实现 CLI 专项测试 T432–T436（参数/成功/失败/绕过保护/重复执行）
- [x] 实现 T401–T405 完整测试、端到端测试、迁移与回滚测试、历史追溯与隔离回归；
  CLI 专项不能替代总体验收
- [x] 验证不改变 `factor_catalog.quality_status`、C4 快照、收益序列
- [x] 全量回归已完成；最终验收、独立提交（Schema 18 只进入代码/测试，不迁移生产）

C3-2-4 实现 5 项 CLI 测试和 6 项 C3-2 验收测试；全量
`portfolio_system/tests` 346 项 + 根目录 `tests` 6 项，合计 352 项通过。
C3-2-4 已验收并独立提交、推送，标签 `v2.1-phase2b3c3-2-4-accepted`；
C3-3、C4、C5 未启动。

### C3-2 约束

- [x] 生产库保持 Schema 15；本阶段不迁移、不重启、不执行生产因子回归
- [x] C3-2-1 之后才进入 C3-2-2/C3-2-3/C3-2-4；不启动 C3-3、C4、C5

## C3-3 前端与验收（C3-2 验收后开始）

- [ ] 前端展示当前评级、规则版本、as-of、证据、原因、人工核验证据和严格历史标记
- [ ] 前端展示评级历史和解释，不展示或推断 C5 准入
- [ ] 实现 T501–T503；API/DB/UI 一致性
- [ ] 全量 C3 验收：原有 199 项 + C3 新增测试全部通过，硬性规则分支覆盖 100%
- [ ] 确认 13 个因子全部可识别，无序列因子不默认 PASS
- [ ] 确认生产仍为 Schema 15、无迁移/重启/因子回归；汇报 Git diff

## 不可突破的约束

- 规则不能散落在代码里；检查映射必须来自权威 JSON；
- 不在评级引擎里重定义 FRESH001、覆盖率、连续性阈值、因子定义或质量规则；
- 不把未核验异常自动认定为数据错误或正常；
- 不把证据不足伪装成普通 WARNING 或 PASS；
- 未来人工核验不得进入历史 as-of 评级；
- 不修改历史评级，不覆盖旧质量运行、检查或核验；
- 不修改 `factor_sequence`、C4 快照或 `factor_catalog.quality_status`；
- 不迁移/重启生产，不运行因子回归；
- `tenyuan/`、`portfolio_system/integrate.py` 的腾元整合不进入本阶段提交。
