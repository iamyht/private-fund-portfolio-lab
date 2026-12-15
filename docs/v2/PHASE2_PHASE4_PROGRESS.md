# V2.0 Phase 2 / Phase 4 增量实施记录

更新时间：2026-12-16

## Phase 2：指标定义注册表与 Golden Master

- 新增 `portfolio_system/metric_definitions.py`。
- 注册 11 类核心指标和 5 类关键约束，记录公式、单位、方向、频率策略和风险提示。
- 明确当前算法版本：核心指标 `1.5.0`、ETF 指标 `etf-1.0.0`、等权搜索 `equal-weight-search-1.0`。
- 新增只读接口：`GET /api/v4/metric-definitions`。
- 新增固定输入/固定输出的 `metric_golden_master.json`。
- 回归测试锁定 CAGR、年化波动、Sharpe、MDD、ES95/ES99、偏度、峰度、最差 4/12 周、频率和样本数。
- 本轮没有修改原指标公式，也没有静默改变历史指标版本。

## Phase 4：候选池版本差异

- 新增 `diff_candidate_pools(base_run_id, compare_run_id)`，只读比较两份冻结候选池。
- 新增接口：`GET /api/candidate-pools/{base_run_id}/diff/{compare_run_id}`。
- 候选池页面新增“版本差异”区域，可选择两个快照生成差异。
- 支持识别：
  - 新增与移除入选产品；
  - 保留产品排名变化；
  - 波动层、策略、决策阶段和数据质量变化；
  - CAGR、波动、Sharpe、MDD、ES95 变化；
  - 参数/阈值变化、数据快照变化、指标版本变化归因。

真实库对照结果：

- 基准候选池：120 只；
- 高波收紧对照池：100 只；
- 新增 3 只、移除 23 只、保留 97 只；
- 28 只保留产品发生排名变化；
- 差异归因为“筛选参数或阈值发生变化”。

## 兼容性

- V1.3 候选池表和 `run_id` 不变。
- V1.4 等权搜索继续只引用冻结候选池。
- 新指标注册表和差异分析不修改原 NAV、不覆盖历史快照。
- 应用版本更新为 `2.0.0-dev.3`，数据库 schema 仍为 `12`。
