# Phase 3B 独立市场压力与条件相关性实施记录

实施日期：2026-12-10  
指标版本：`1.4.0`  
数据库 schema：`5`

## 目标

使用 Phase 3A 导入的独立市场指数，建立真实市场压力状态，并将它与原产品池
压力代理明确区分。

本批实现：

- 中证全指全收益滚动压力状态；
- 产品组合在独立市场下跌周的条件相关矩阵；
- 10 条独立指数的产品全样本和压力相关暴露；
- API 和页面中的压力来源标识。

## 压力状态定义

主压力序列：

```text
WIND::H00985.CSI / 中证全指全收益
```

方法：

```text
method = independent_all_share_trailing_104w_q20
```

计算步骤：

1. 将独立指数日频收盘转换为周频；
2. 计算周收益；
3. 每周只使用此前 104 周、最少 52 周的历史；
4. 取历史收益的 20% 分位作为压力阈值；
5. 当周收益不高于此前阈值时标记为 `stress`；
6. 前 52 周标记为 warmup，不进入压力相关计算。

这样做避免了用全历史分位数反向标记早期数据所造成的未来信息泄漏。

当前结果：

```text
市场状态周：1,086
压力周：210
```

## 双压力体系

系统现在同时返回两套压力来源：

| 压力来源 | API 字段 | 是否独立指数 |
| --- | --- | --- |
| 产品池横截面 20% 分位 | `correlation.crisis_proxy` | 否 |
| 中证全指全收益滚动下跌周 | `correlation.market_stress` | 是 |

`data_quality` 中明确返回：

```text
market_proxy_is_independent_index = false
market_stress_is_independent_index = true
market_stress_method = independent_all_share_trailing_104w_q20
market_stress_source_series = WIND::H00985.CSI
```

页面中的“产品池压力代理周”和“独立市场下跌周”也已分开显示。

## 市场暴露

组合分析对每只已选产品计算与 10 条独立市场的：

- 全样本相关系数；
- 独立市场下跌周相关；
- 全样本有效配对观测数；
- 压力周有效配对观测数。

API 新增：

```text
market_exposure
market_catalog
```

页面新增“独立市场压力与暴露”表，展示每个市场角色的平均全样本相关、
平均压力相关和压力配对观测数。

## 自动重算

`portfolio_system.analytics compute` 现在会自动：

1. 构建原产品池压力代理；
2. 刷新独立市场压力状态；
3. 原子切换产品指标；
4. 保留两套压力来源及其 `is_proxy` 标记。

## 自动测试

新增：

- 滚动历史分位压力状态测试；
- 压力状态 `is_proxy=0` 测试；
- 独立市场压力矩阵与产品池代理矩阵分离测试。

完整工程测试：

```text
Ran 42 tests
OK
```

## API 实测

三产品组合：

```text
market_stress_method = independent_all_share_trailing_104w_q20
market_stress_observations = 210
market_catalog = 10
market_exposure products = 3
```

示例产品对在中证全指下跌周的相关为 `0.1427`；市场暴露接口返回全部
10 条独立指数，并正确提供全样本和压力相关观测。

浏览器页面验证无 JavaScript 错误，截图：

```text
data/portfolio_system/phase3b_market_stress.png
```

## 当前限制

- 主压力状态选择中证全指全收益作为全市场代理；
- 创业板仍为价格指数；
- 尚未加入相关性结构变点检测，属于 Phase 3D；
- 相关性是历史统计关系，不是未来危机风险的保证。

