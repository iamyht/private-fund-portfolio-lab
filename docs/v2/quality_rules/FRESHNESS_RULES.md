# 因子质量规则：数据新鲜度（Phase 2B-3C-0）

- **规则版本：** 2.1.3
- **检查类别：** `FRESHNESS`
- **周期口径：** 周频因子的预期观测周期使用统一 W-FRI 标签函数。

## FRESH001 周频滞后

对周频因子：

- `natural_day_lag = as_of_date - latest_observation_date`，按自然日记录，仅作展示。
- **预期观测周期滞后**以最后一个已完成的 W-FRI 周期为基准，与因子最后一个周期标签比较。
- 超过 2 个预期周期：WARNING；超过 4 个预期周期：FAIL。

新增字段（保留旧 `lag_classification` 作兼容）：

- `freshness_cause_code`
- `cause_confidence`：HIGH / MEDIUM / LOW
- `cause_evidence_completeness`：COMPLETE / PARTIAL / INSUFFICIENT
- `current_period_incomplete`
- `freshness_cause_evidence`

## 原因码

| 原因码 | 含义 |
|---|---|
| SOURCE_NOT_UPDATED | 已知来源均没有更晚数据，当前完成周期仍落后 |
| INGESTION_LAG | 候选参考来源有更晚数据，治理输入没有 |
| TRANSFORM_LAG | 治理原始输入最新周期晚于因子最新周期 |
| SOURCE_UNAVAILABLE | 必需输入、目录、参考日历或观测缺失/不可读 |
| INCOMPLETE_PERIOD | 当前预期周期尚未结束；不计入已完成周期缺失 |
| UNKNOWN_CAUSE | 证据不足，保守标记未知 |

判定采用保守顺序：数据不可用 → 因子未重建 → 候选来源有更晚数据 → 仅当前周期未完成 → 已知来源均未更新 → 未知。未完成的当前周期不作缺失；只有已完成周期存在滞后时才报告滞后原因。

`cause_confidence` 与原因码分开：直接候选证据可提高置信度，缺少候选参考时不得把推断当作确定事实。`cause_evidence_completeness` 单独披露因子、输入、参考日历和候选来源的证据完整程度。

2026-12-17 的预期结果：MICROCAP 为 `INGESTION_LAG`；MARKET/BOND/SIZE/LOW_VOL 为 `SOURCE_NOT_UPDATED`；查询周 2026-12-18 未完整，`current_period_incomplete=true`。B3 仍为 FAIL，不自动更新数据。

## 数据政策

- 不使用未来交易日，不补零、不插值、不复制前期收益。
- 新鲜度 FAIL 不自动修正，不在 3C-0 更新 `factor_catalog.quality_status`。
- 候选基准来源只作证据，不自动进入因子构建。
