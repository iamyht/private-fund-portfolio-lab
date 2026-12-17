# 因子质量规则：异常收益检测（Phase 2B-3B，B1）

- **规则版本：** 2.1.3
- **检查类别：** `ANOMALY`
- **数据政策：** 仅标记，不修改、不删除、不补零、不插值。

所有阈值集中在 `factor_quality_common.QualityThresholds` 中，是工程默认值，不是统计显著性标准。异常结果均为待核验候选。

## ANOM001 固定绝对收益阈值

- `|r_t| > 0.20`：WARNING。
- `|r_t| > 0.35`：ERROR 候选，记录在 `candidate_severity`/`candidate_error_count` 中。
- 汇总状态为 WARNING（存在异常）或 PASS；不直接丢弃异常收益。

## ANOM002 滚动 MAD 稳健异常

- 窗口 52 个观测，最少历史样本 26 个。
- 对第 t 个观测，只使用 t 之前的观测计算中位数与 MAD；当前周不进入历史窗口，不使用未来数据。
- `z = 0.6745 * (r_t - median) / MAD`；`|z| > 5` 为 WARNING，`|z| > 8` 为 ERROR 候选。
- 历史样本不足不计为异常；MAD 小于 `1e-15` 视为零，不除零、不计算 Z，并记录原因。
- 若没有任何可计算 Z 的观测，结果为 NOT_APPLICABLE。

## ANOM003 波动率突变

- 短窗口为最近 13 个观测，长窗口为最近 52 个观测，两个窗口均在当前观测结束，不使用未来数据。
- 短窗口标准差 / 长窗口标准差 > 2.0 为 WARNING，> 3.0 为 ERROR 候选。
- 长期波动率为零（容差 `1e-15`）时跳过，不除零；无可计算观测时为 NOT_APPLICABLE。

## 原始观测追溯与初步区分

质量引擎对每个候选异常回溯因子行的 `period_start`、`period_end` 和各输入序列原始收盘价。候选异常详情包含：

- 观测日期与 W-FRI 标签；
- 因子收益、检测指标值、候选严重度；
- 输入序列和边界收盘价；
- 边界收盘价的公式重算差异；
- `preliminary_classification`：`EXTREME_MOVE_CANDIDATE`、`FACTOR_ARITHMETIC_ERROR_CANDIDATE` 或 `UNCLASSIFIED`。

边界算术一致只能说明因子公式没有算错，**不能单独证明不是源数据错误**；需要结合独立收益率复核和跨来源一致性检查。异常候选最终仍应由人工结合市场事件和数据源头判断，不自动改变因子质量状态。
