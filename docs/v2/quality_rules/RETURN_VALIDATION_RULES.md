# 因子质量规则：收益率独立复核（Phase 2B-3B，B2）

- **规则版本：** 2.1.2
- **检查类别：** `RETURN_VALIDATION`
- **独立实现：** 读取 `market_series` 原始治理收盘价，使用 `factor_quality_specs` 中的公式、方向与输入序列独立重采样；不调用 `factor_series` 构建函数。

## VAL001 收益率重算差异

- 以 W-FRI 周期对齐，对每个因子独立重建周频收益。
- 将已存 `factor_return_series.return_value` 与独立重建结果按周期标签比较。
- 绝对差大于 `1e-8`：FAIL。
- 差异记录包括观测日期、周期标签、已存值、重算值、绝对差、周期边界以及当周/前一周原始收盘价。
- 若原始数据不足而无法重算，返回 NOT_APPLICABLE，并由 VAL003 报告核查缺口。

## VAL002 收益口径、公式和频率

核对因子目录公式、`return_basis`、因子序列 `return_type`、`frequency`、`source_db`、`source_series_id`，以及每个原始输入的 `market_series_catalog.return_type`。

- 现有五个输入必须是总收益口径；微盘股 8841431 的 `TR_WIND_EQUAL` 是等权总收益口径，允许用于微盘股等权代理，但不与标准 TR 等同。
- 因子收益必须是 `TOTAL_RETURN` 或 `TOTAL_RETURN_SPREAD_PROXY`，频率必须是 `weekly`，来源必须是 `portfolio_system.market_series`。
- 任一公式/口径/类型/来源/频率不一致：FAIL。

## VAL003 独立重算的数据覆盖

- 检查每个因子观测是否都能在原始输入独立重建中找到对应 W-FRI 周期。
- 原始输入缺失或某些周期无法覆盖：WARNING，并列出受影响日期；不把不能计算的周期当作通过。
- 所有行都可重建：PASS。

## 公式清单

| 因子 | 独立复核公式 |
|---|---|
| MARKET | `R_t(WIND::H00985.CSI)` |
| BOND | `R_t(NEODATA::CBA00201.CS)` |
| SIZE | `R_t(WIND::H00852.SH) - R_t(WIND::H00985.CSI)` |
| MICROCAP | `R_t(WIND::8841431.WI) - R_t(WIND::H00985.CSI)` |
| LOW_VOL | `R_t(WIND::H20955.CSI) - R_t(WIND::H00985.CSI)` |

原始收盘价在因子行存储的周期边界上交叉核对；公式和输入方向与 `FACTOR_DEFINITIONS` 的一致性由测试固定。
