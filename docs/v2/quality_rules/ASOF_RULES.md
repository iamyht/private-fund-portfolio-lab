# 因子质量规则：严格历史 as-of（Phase 2B-3C-1）

- **规则版本：** 2.1.4
- **检查类别：** `AS_OF`
- **检查码：** `ASOF001`（过滤合规）、`ASOF002`（证据完整度）

## 时间字段

| 字段 | 含义 |
|---|---|
| `observation_date` / `trade_date` | 数据对应的实际日期 |
| `available_at` | 数据实际可获得日期/时间 |
| `ingested_at` | 数据进入本系统的时间 |
| `revision_at` | 历史修订时间（有修订时） |

## ASOF001 过滤合规

- 因子行必须满足 `observation_date <= as_of`、`available_at <= as_of`；
- 因子和参考周频周期标签必须满足 `period_label <= as_of`，当前未完成 W-FRI 周期不参与；
- 参考日历先按 as_of 截断原始市场观测，再构造周频周期；
- 治理原始输入通过统一 adapter 使用 as_of 过滤；
- 候选基准日线按 as_of 过滤，周频重建只使用截至最后一个完整 W-FRI 周期的数据；
- 发现未来观测、未来可用时间或未来周期标签即 FAIL。

## ASOF002 证据完整度

逐项记录并分开展示：

- 因子行字段：`available_at`、`ingested_at`、`revision_at`；
- 因子行是否存在晚于 as_of 的 `ingested_at`；
- 治理原始来源 `market_series` 是否存储每观测的 `available_at`、`ingested_at`、`revision_at`；
- 来源目录 `market_series_catalog.imported_at`、`publish_date`；
- 参考日历继承的原始来源限制；
- 候选基准库发布时间、`built_at`、原始导入时间、是否有修订历史。

状态：

- `VERIFIED`：所需字段和版本历史均可用；
- `INSUFFICIENT_ASOF_EVIDENCE`：缺少必要时间字段、缺修订历史或系统重放证据不足；
- 证据不足时 `ASOF002` 为 WARNING，`reason_codes` 含 `INSUFFICIENT_ASOF_EVIDENCE`，独立阻断 FORMAL。

当前数据中：

- `factor_return_series` 有 `available_at`、`ingested_at`，没有 `revision_at`/历史修订版本；
- `market_series` 没有逐观测 `available_at`、`ingested_at`、`revision_at`，当前可用时间由目录发布日/交易日适配器推导；
- 候选基准库缺少可作为严格历史证明的发布、入库和修订字段，只作 reference-only 比较。

因此当前五因子 `ASOF002` 均为 `INSUFFICIENT_ASOF_EVIDENCE` WARNING。该结论不修改原始因子序列、不替代 FRESH001，也不自动改变质量状态。

## 可选历史修订保护（3C-2 防未来数据泄漏）

当前 Schema 17 没有历史修订字段；为了验证未来修订不会泄漏，3C-2 测试副本可在
`factor_return_series` 和 `market_series` 增加可选的 `revision_at` 列。质量引擎
检测到该列时，会在 as_of 查询中排除 `revision_at > as_of` 的行；若没有修订前
版本存储，不会用当前修订值冒充历史值，`ASOF002` 仍返回证据不足。候选来源仍只作
reference-only，不用于严格修订重建。

## 与白名单的关系

`ASOF002` 的 WARNING 不在初始 RESTRICTED 证据条件白名单中。as-of 证据不足首先是 FORMAL 的独立阻断条件；在没有另行批准的证据条件前，EXPLORATORY 也不得因其他 PASS 而放行。C2 未来数据扰动测试必须验证本规则在 as_of=T 时不因 T 之后的数据变化。
