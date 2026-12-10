# Phase 3D 相关性结构变化实施记录

实施日期：2026-12-10  
指标版本：`1.5.0`  
数据库 schema：`5`

## 目标

在 Phase 3B 的全样本、滚动和独立市场压力相关基础上，识别：

- 产品对相关性近期是否上升或下降；
- 压力期相关性是否高于正常时期；
- 26 周滚动相关是否出现突然跳变；
- 产品对独立市场指数的暴露是否正在变化。

## 新增计算

### 产品对结构变化

`correlation_engine.py` 新增：

| 指标 | 定义 |
| --- | --- |
| `current_52w` | 最近 52 周 Pearson 相关 |
| `prior_52w` | 前一个 52 周 Pearson 相关 |
| `delta_52w` | 最近 52 周减前 52 周 |
| `ewma_26w` | 26 半衰期 EWMA 相关 |
| `stress_minus_normal` | 独立市场压力周相关减正常周相关 |
| `max_rolling_26w_change` | 26 周滚动相关的最大单周跳变 |
| `jump_date` | 最大跳变发生日期 |
| `change_flag` | 结构变化警示 |
| `samples` | 有效配对观测数 |

警示条件，满足任一即 `change_flag=1`：

- 近 52 周相关变化绝对值达到 0.25；
- 压力期与正常期相关差绝对值达到 0.25；
- 26 周滚动相关单次跳变达到 0.35。

所有计算只使用当前及过去数据，不使用未来观测。

### 产品-市场暴露变化

每只产品对每条独立市场指数新增：

- 最近 52 周相关；
- 前一个 52 周相关；
- 近 52 周变化；
- 压力相关减正常相关；
- 暴露变化警示；
- 压力配对样本数。

## API

组合分析结果新增矩阵：

```text
correlation.rolling_52w
correlation.prior_52w
correlation.delta_52w
correlation.ewma_26w
correlation.stress_gap
correlation.max_rolling_change
correlation.change_flag
correlation.change_samples
```

新增摘要：

```text
correlation_diagnostics.parameters
correlation_diagnostics.top_changes
```

`top_changes` 按变化或突变幅度排序，返回产品对、变化方向、压力差、
突变日期和警示状态。

## 页面

相关性矩阵新增：

- 最近 52 周；
- 近52周减前52周；
- 压力相关减正常相关；
- 最大26周相关突变；
- 结构变化警示。

新增“相关性结构变化”表，展示最高风险产品对。

独立市场暴露表新增“近52周变化”列。

## 实测结果

示例三产品组合：

```text
一对产品近52周相关：0.144
较前52周变化：+0.332
压力相关减正常相关：+0.208
最大26周突变：0.285
```

该产品对因相关性上升和压力差被标记为需关注。

页面已验证：

- 差值矩阵正常渲染；
- 红色表示相关性或压力共振上升；
- 蓝色表示下降或分散增强；
- 结构变化表显示突变日期；
- 无 JavaScript 页面错误。

截图：

```text
data/portfolio_system/phase3d_correlation_changes.png
```

## 测试

新增：

- 近52周相关明显上升触发警示；
- 压力期相关明显高于正常期触发警示；
- 样本不足返回 NA，不伪造零相关。

完整工程测试：

```text
Ran 45 tests
OK
```

## 当前限制

- 变化阈值 0.25 和突变阈值 0.35 是首版研究规则；
- 产品对矩阵只针对当前选中的组合，不预先计算全市场数百万对；
- 当前使用线性相关和简单滚动窗口，尚未引入状态切换模型；
- 历史相关性突变是风险提示，不是对未来的确定预测。

