# Phase 2C 收益质量筛选器实施记录

实施日期：2026-12-10  
指标版本：`1.3.0`  
数据库 schema：`4`

## 本批目标

把 Phase 2A 的收益集中度和 Phase 2B 的数据质量评级接入产品筛选页面，
让用户能够：

- 默认只查看 A/B 正式候选；
- 单独查看 C/D 谨慎池；
- 排除收益集中度警示产品；
- 增加最低有效分析观测数；
- 直接查看剔除最佳 1 期后的 CAGR；
- 在概览页查看 A/B、C/D 和集中度警示数量。

## API 筛选参数

`GET /api/products` 新增：

| 参数 | 含义 | 示例 |
| --- | --- | --- |
| `grades` | 数据质量等级，逗号分隔 | `A,B` |
| `exclude_concentration` | 为 1 时排除集中度警示 | `1` |
| `min_analysis_obs` | 最低有效分析观测数 | `12` |
| `min_ex_best_1` | 剔除最佳 1 期后的最低 CAGR | `0` |
| `max_best_1_share` | 最佳 1 期贡献上限 | `0.50` |

新增排序字段：

- `cagr_ex_best_1`
- `best_1w_share`
- `analysis_obs`
- `long_gap_rate`

非法质量等级会被忽略，不进入 SQL 条件。

## 默认页面

默认筛选条件：

```text
数据质量：A/B
最低分析观测：12
排除平滑风险：开启
排除集中度警示：开启
```

页面同时支持：

- 仅 A；
- 不限质量；
- C/D 谨慎池。

结果表新增：

- 剔除最佳 1 期 CAGR；
- 收益集中度；
- A/B/C/D 数据质量；
- 平滑风险辅助提示。

## 质量概览

数据总览新增“A/B 优质样本”卡片，显示：

- A/B 产品数量；
- C/D 产品数量；
- 集中度警示产品数量。

## API 实测

正式候选查询：

```text
grades=A,B
exclude_concentration=1
min_analysis_obs=12
min_years=3
min_obs=156
min_sharpe=0.8
min_vol=0.05
max_vol=0.20
max_dd=-0.20
exclude_smoothing=1
```

结果：

```text
符合条件：418 只
当前页 C/D：0
当前页集中度警示：0
```

C/D 谨慎池：

```text
符合条件：1,284 只
当前页非 C/D：0
```

默认分散候选：

```text
候选：10 只
非 A/B：0
集中度警示：0
```

## 自动测试

新增两项 API 筛选测试：

- A/B 条件必须排除 C/D 和集中度警示；
- C/D 条件必须只返回谨慎池。

完整工程测试：

```text
Ran 38 tests
OK
```

## 浏览器验证

已通过真实无头 Chrome 加载产品筛选页：

- 默认质量条件为 `A,B`；
- 默认排除集中度警示；
- 结果表加载正常；
- 无 JavaScript 页面错误；
- 截图：
  `data/portfolio_system/phase2c_screener.png`

## 当前限制

- 质量阈值仍是首版研究规则；
- 页面暂未提供原因码分布图；
- 独立市场指数和真实市场压力相关性仍未实施，属于 Phase 3A/3B。

