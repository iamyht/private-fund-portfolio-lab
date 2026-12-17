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

## C3-2 持久化与 API（C3-1 已验收，尚未开始）

- [ ] 提出并实现 Schema 18：`factor_quality_rating_runs`、`factor_quality_rating_results`（字段见 spec 第 12 节）
- [ ] 结果表保存本次采用的 `review_evidence_json`；人工核验和原始检测证据分表保留
- [ ] 运行/结果表阻断 UPDATE/DELETE 的触发器；验证历史追加式
- [ ] 同一事务写入运行和结果；失败运行/部分失败明确记录，不能产生部分成功假象
- [ ] 持久化独立证据字段、版本来源和 data_digest
- [ ] 保存前校验摘要；读取/解释时复算，QF010 不一致不返回 PASS
- [ ] 实现只读 API：
  - `/api/v5/factors/quality-ratings`
  - `/api/v5/factors/{factor_id}/quality-rating`
  - `/api/v5/factors/quality-ratings/runs`
  - `/api/v5/factors/quality-ratings/runs/{run_id}`
  - `/api/v5/factors/{factor_id}/quality-rating/explain`
- [ ] 提供后台服务/明确授权的管理触发方式（不得通过 GET 隐式写入）
- [ ] 实现 T401–T405 持久化、不可变性、隔离、API/DB 一致性测试
- [ ] 验证不改变 `factor_catalog.quality_status`、C4 快照、收益序列
- [ ] 全量回归并提交 C3-2（Schema 18 只进入代码/测试，不迁移生产）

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
