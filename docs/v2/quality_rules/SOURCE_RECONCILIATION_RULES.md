# 因子质量规则：跨来源一致性（Phase 2B-3B，B4）

- **规则版本：** 2.1.4
- **检查类别：** `SOURCE_RECONCILIATION`
- **治理来源：** `portfolio_system.market_series`
- **参考来源：** `D:\mysw\基准指数数据库\data\benchmark_indices.db`（候选来源，不作为正式因子输入）

参考来源缺失或不可读时，三项检查均返回 NOT_APPLICABLE，原因写入 details；不会因此将因子判为 PASS 或 FAIL。

## SRC001 原始指数跨来源核对

在每个因子行的活动窗口内，对原始输入序列比较治理来源与候选基准库：

- 日期交集、治理来源有而参考库缺失的日期、参考库额外日期（含更晚日期）；
- 重叠日期收盘价差异；
- 日收益差异；
- 重叠区间累计收益差异。

若两个来源的收益定义或 `return_type` 不一致，输出 `comparison_type=REFERENCE_COMPARISON` 且结果为 NOT_APPLICABLE，不判定数据错误。定义相同但存在数值/日期交集差异时结果为 WARNING。

## SRC002 因子序列与第二来源重建

- 从候选基准库的原始日线独立重建每个因子的周频收益；
- 与已存因子序列按 W-FRI 周期比较；
- 记录共同周期、候选来源额外更晚周期、差异和累计收益差；
- 存在差异或候选来源缺少已存周期时 WARNING，定义不同时为 NOT_APPLICABLE。

候选来源没有发布日适配层，因此本项只作参考比较，不用于正式构建、可用时间判定或补写因子。

## SRC003 原始观测与历史修订扫描

对候选基准库的因子输入检查：

- 原始观测来源数量与重复日期；
- 同一日期是否存在冲突收盘价；
- 原始观测与合并日线是否一致；
- 原始观测日期是否在合并日线中缺失。

发现冲突或缺失差异时 WARNING，否则 PASS。当前参考库可扫描当前快照，但没有时间戳级历史版本；治理来源也没有可用的历史修订快照，因此“历史修订”只能做到当前快照的原始/合并一致性和跨来源重叠一致性，不能还原过去各版本的修订轨迹。

## 差异原因码（3C-0）

SRC001/002/003 的差异详情新增：

- `difference_reason_code`（主因）；
- `related_difference_codes`；
- `difference_evidence`。

码值：`SOURCE_COVERAGE_MISMATCH`、`PERIOD_BOUNDARY_MISMATCH`、`RETURN_DEFINITION_MISMATCH`、`PRICE_REVISION`、`UNEXPLAINED_DIFFERENCE`。优先级为：定义不同 → 价格修订 → 周期边界 → 来源覆盖 → 未解释。定义不同的 B4 结果仍只作 `REFERENCE_COMPARISON`，不判数据质量失败。

当前 MICROCAP 的 2026-10-30 差异预期标记为主因 `PERIOD_BOUNDARY_MISMATCH`、相关 `SOURCE_COVERAGE_MISMATCH`；候选来源结果不得覆盖正式序列。

## 定义与限制

- `8841431.WI` 的 `TR_WIND_EQUAL` 是微盘股等权总收益口径，与等权定义匹配；不能与标准 TR 混同。
- 参考库额外历史（如 8841431 的更长历史）不自动视为数据质量失败。
- 任何来源差异都只写质量审计表，不修改因子收益序列，不更新因子质量状态。
