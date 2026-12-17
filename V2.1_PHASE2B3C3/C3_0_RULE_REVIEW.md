# Phase 2B-3C-3 C3-0 规则设计交付与验收说明

- **日期：** 2026-12-17
- **阶段：** C3-0 规则映射与状态转换设计
- **状态：** 已按用户 2026-12-17 验收意见完成 12 项修订并冻结；未开始 C3-1
- **评级规则版本：** `2.1.5`
- **质量规则版本：** `2.1.4`（保持不变）
- **代码基线：** `ac499e6` / `v2.1-phase2b3c2-accepted`
- **代码 Schema / 生产 Schema：** 17 / 15
- **验收决策：** [spec.md 第 15 节](spec.md#15-c3-0-验收决策已冻结)

## 1. 交付物

1. [开发指引](V2.1_PHASE2B3C3_DEVELOPMENT_GUIDE.md)
2. [C3-0 规格、规则映射与状态转换](spec.md)
3. [任务清单](tasks.md)
4. [架构图](architecture.svg)
5. [评级规则 JSON](rating_rules/factor_quality_rating_rules_v2_1_5.json)
6. [测试设计](tests/test_design.md)
7. 运行配置副本：`portfolio_system/config/factor_quality_rating_rules_v2_1_5.json`
8. C3-0 配置校验测试：`portfolio_system/tests/test_factor_quality_rating_rules.py`

C3-0 未新增评级引擎、未新增 Schema 18 迁移、未修改任何既有质量规则或生产数据。

## 2. 冻结规则摘要

- 五层输入保持独立：定义/来源治理、序列检查、时间证据、评级引擎、评级结果；
- 状态优先级冻结为 `FAIL` > `UNASSESSED` > `WARNING` > `PASS`；
- 24 个检查码逐项映射原始状态到有效状态；原始检查状态和明细保留；
- `QF011` 已批准：覆盖率硬失败只有在参考日历、观测和阈值计算证据完整、且真实违反
  质量规则 `2.1.4` 硬阈值时生效；证据不足、缺/部分参考日历走 `QF007`；
  `COV006` 缺参考日历是 `UNASSESSED`，只有参考日历完整且真实覆盖违反硬阈值时才进入 `QF011`；
- `QF006` 按原因码、状态、证据条件触发；`CON001` 在质量规则 `2.1.4` 中只对重复观测日期输出
  WARNING，没有“轻微缺口”WARNING 分支。重复日期以 `duplicate_groups` 明细完整确认后才
  `FAIL`；证据不足走 `QF007`；轻微缺失周期由 `COV003` / `W-COV003` 处理；
- `FRESH001=FAIL` 保持 `FAIL`，不重定义阈值；证据不足的 `FRESH001` WARNING 走 `QF007/UNASSESSED`；
- 异常核验使用统一语义层，不修改 Schema 17，不伪造 `CONFIRMED_VALID` / `UNKNOWN_CAUSE` 数据库状态；
- C3-1 必须以 `reviewed_at <= as_of_date` 截止时点过滤核验，再按 `reviewed_at DESC, id DESC`
  取最新 eligible 记录；未来核验不得污染历史评级；
- `QF005` 使用 8 项结构化核验证据；必要字段缺失或关联无效走 `QF007/UNASSESSED`；
- `ASOF002` 的 `system_replay_available` 与 `source_asof_evidence_complete` 必须独立保存；
- 规则文件结构化并冻结；`quality_run_id` 使用整数真实主键，`rating_reasons` 使用对象列表；
- C3 不写 `factor_catalog.quality_status`、C4 快照或因子收益序列；研究准入仍属 C5。

## 3. 验证结果

### 3.1 测试

- `portfolio_system/tests`：207 项通过（原有 193 项 + C3-0 配置校验 14 项）
- 根目录 `tests`：6 项通过
- 合计：**213 项通过**
- 质量夹具实际发现 5 个生成因子、24 个检查码、120 条检查；规则目录和状态矩阵逐码一致；
- 两份规则 JSON 逐字节一致；
- 原有 199 项基线无不稳定或回归；
- C3-0 新增配置校验覆盖：覆盖率/连续性证据条件、冻结的版本职责、异常语义/as-of 契约、
  QF005 字段、质量运行范围和版本混用策略、摘要中的核验输入等。

### 3.2 生产与数据检查

- 生产库 `data/portfolio_system/private_fund_analysis.db` 保持 Schema 15；
- 健康检查：`app_version=2.1.0-dev.3`，`schema_version=15`；
- `factor_return_series` 仍为 3,147 行；`factor_catalog.quality_status` 仍全部为 `UNASSESSED`；
- 生产库无 `factor_quality_*` 表、无评级表；
- 未迁移生产库、未重启服务、未执行因子回归、未修改 C4 快照。

### 3.3 Git 与节点

- 修订后的 C3-0 文件作为独立提交，占用标签 `v2.1-phase2b3c3-0-accepted`；
- `portfolio_system/integrate.py` 与 `tenyuan/` 的既有腾元整合改动不属于 C3-0，未纳入提交；
- C3-1 尚未开始；后续 C3-1 必须先完成历史人工核验 as-of 测试。

## 4. 验收决策落实

用户正式决策及 12 项修订清单已全部落实，规则冻结；完整对照见
[spec.md 第 15 节](spec.md#15-c3-0-验收决策已冻结) 和 [tasks.md](tasks.md)。

需特别记录的代码事实是：质量规则 `2.1.4` 的 `CON001` WARNING 只来自重复观测日期，
不存在用户原先设想的“轻微缺口”CON001 WARNING 分支。因此 C3 按实际原因和证据条件触发
`QF006`，并把轻微缺失周期明确交给 `COV003` / `W-COV003`；没有在评级引擎中重新定义阈值，
也没有让 `CON001` 仅凭检查码/WARNING 自动升级。
