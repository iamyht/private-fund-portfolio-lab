# 因子数据质量规则：连续性与重复（Phase 2B-3A）

- **规则版本：** 2.1.4
- **适用：** factor_return_series 中 `is_primary=1` 的周频观测
- **输入顺序：** 引擎按原始 `rowid` 顺序读取，用于检查存储顺序异常

## 1. 周频标签

周频标签使用 pandas `W-FRI` 规则，不采用 ISO 自然周。原因：中国节假日或调休时，周最后交易日可能是周日；例如周五和周日在 ISO 周上相同，但可以属于不同的 W-FRI 收益期间。因子观测的 `period_start` 应等于其所在周在参考日历中的前一周日期。当前 `factor_return_series` 没有独立 `period_label` 列，质量引擎从 `observation_date` 推导标签，并在质量摘要中同时给出实际观测日与周标签。

标签生成统一使用 `portfolio_system.time_availability.weekly_period_label` / `weekly_period_labels`；因子构建、连续性检查和质量引擎共用同一实现。

## 2. 规则

| 代码 | 检查 | 判定 |
|---|---|---|
| CON001 | 同一观测日期存在多条主记录 | 重复日期 WARNING（不删除） |
| CON002 | 同一观测日期存在不同收益值 | FAIL（冲突，必须人工核实） |
| CON003 | 日期顺序、period_start/period_end 起止关系、observation_date==period_end | 任一异常 FAIL |
| CON004 | 周频唯一性；period_start 必须匹配标签对应的上一参考周；同一 W-FRI 标签不能有多个观测日期 | 任一异常 FAIL |
| CON005 | observation_date 不在参考序列的日频交易日集合中（未提供日频日历时回退为参考周日期） | FAIL（非交易日/无效观测日） |
| CON006 | 早于 history_start、晚于参考日历或 as_of_date 的观测 | FAIL |

严重度按结果映射：PASS=INFO，WARNING=WARNING，FAIL=ERROR，NOT_APPLICABLE=INFO。重复与冲突分别记录；异常收益不会被删除或覆盖。没有可靠参考日历时，CON004–006 返回 NOT_APPLICABLE，理由写入 details。
