# V2.1 时间可用性数据合同（Phase 0.5）

- **合同版本：** `v21-time-availability-1.0`
- **实施日期：** 2026-12-17
- **状态：** Phase 0.5 已实施，等待验收确认

**范围：** 公募/私募 NAV、独立市场指数、周频收益及 as-of 过滤。本阶段不开发因子归因、策略分类、策略评分或组合优化新逻辑。

## 1. 核心原则

1. 历史研究只能使用分析截止日当时已经可获得的数据。
2. `as_of_date` 过滤必须使用 `available_at`，不得使用周频周期标签、数据截止列之外的日期或合成日期。
3. 原始公募库、私募库、NAV 表和指标定义不被重写；可用性只存在于只读适配层或后续新增的分析表中。
4. 缺失可用时间的数据不得默认为“完全前视安全”；必须带显式 `availability_policy`、可信度标记和警告。
5. 缺失观测不得填充为零收益；截止日前不可用的观测不得进入收益计算。
6. 日期粒度为日：`as_of_date` 包含当天，比较规则为 `observation_date <= as_of_date` 且 `available_at <= as_of_date`。

## 2. 统一数据合同

### 2.1 观测级字段

每个适配后的观测至少包含：

| 字段 | 含义 |
|---|---|
| `observation_date` | NAV 或指数观测对应的日期 |
| `value` | 该观测的复权净值或指数收盘值 |
| `available_at` | 该观测可被研究使用的最早日期 |
| `availability_source` | 可用时间来源，例如 `fund_nav.information_date`、`availability_policy`、`market_series_catalog` |
| `availability_policy` | 本观测采用的可用性策略标识 |
| `availability_confidence` | `HIGH` / `MEDIUM` / `LOW` / `INSUFFICIENT` |
| `lookahead_safe` | 是否具备来源确认的可用时间；私募默认 `false` |

周收益结果额外包含：

- `period_start`：构成该收益的起始观测日期；
- `period_end`：构成该收益的结束观测日期；
- `available_at_start` / `available_at_end`；
- `available_at = max(available_at_start, available_at_end)`；
- `availability_confidence = min(confidence_start, confidence_end)`；
- `lookahead_safe = safe_start AND safe_end`。

### 2.2 运行与结果级字段

后续新增的运行表应记录：

```text
run_id
as_of_date
analysis_start / analysis_end
frequency
data_cutoff
availability_policy_version
model_version / metric_version / factor_version / regime_version
config_hash
input_data_hash
created_at / status / warnings_json
```

结果中必须保留 `as_of_date`、采用的数据可用性策略和可信度信息，不能静默返回旧版本结果。

### 2.3 不可用状态

- `INSUFFICIENT`：没有足够可用时间信息，不能用于正式历史回测；
- `LOW`：采用默认/回退策略（包括私募无真实发布时间、市场指数缺发布日）；
- `HIGH`：来源提供明确可用时间（公募 `information_date`、市场指数 `publish_date`）；
- 不存在的因子或模块必须返回 `NOT_AVAILABLE` / `INSUFFICIENT_DATA`，不能用其他指数或估计值冒充。

## 3. 来源适配规则

### 3.1 公募基金 NAV

来源：公募只读库 `fund_nav`。

- `observation_date` = `fund_nav.date`
- `available_at` = `fund_nav.information_date`
- 可用时间来源 = `fund_nav.information_date`
- 若 `information_date` 缺失，回退为 `observation_date`，标记 `LOW`、`lookahead_safe=false`，并保留警告；
- 若 `information_date` 早于 `observation_date`，按 `observation_date` 截断并标记 `LOW`；
- 原有 `adj_nav/nav` 选择口径和正净值过滤保持不变。

适配函数：`unified_universe.load_raw_series_with_availability()`、`load_raw_series()`、`load_weekly_returns()`。

### 3.2 私募基金 NAV

来源：私募统一库 `nav_history`。当前没有真实 NAV 发布时间/入库时间。

默认策略：

```python
AvailabilityPolicy(
    private_policy="observation_date",
    private_lag_days=0,
)
```

即 `available_at = observation_date + private_lag_days`，并统一标记：

- `availability_source = "availability_policy"`
- `availability_confidence = "LOW"`
- `lookahead_safe = False`
- 警告：`private_availability_from_policy_not_publication_confirmed`

`private_lag_days` 可按来源输入显式配置；没有配置时采用 0 天，但这只是策略假设，不代表真实发布时间。后续取得真实披露时间/入库时间后，应使用显式 `available_at` 来源替代该默认策略。

### 3.3 独立市场指数

来源：`market_series` + `market_series_catalog`。

- 可用起点：`publish_date` 与 `first_available_date` 同时存在时取较晚者；
- 仅有 `publish_date` 时取 `publish_date`；
- 仅有 `first_available_date`（例如沪深300全收益缺发布日）时使用它，但标记 `LOW`、`lookahead_safe=false` 和 `publish_date_missing` 警告；
- 两者均缺失且无目录行时，使用首个观测日并标记 `INSUFFICIENT`；
- 正式发布日之前的历史回溯段从历史研究样本中移除；
- 所有市场周收益同样支持 `as_of_date` 过滤。

适配函数：`market_data_engine.market_weekly_frame()`、`refresh_independent_market_regimes()`；纯数据函数：`time_availability.market_series_availability()`、`market_series_observations()`。

`market_series_catalog` 每个序列的可用性信息出现在 `market_summary()` 和 `market_series_observations()` 的元数据中。

### 3.4 压力状态

`market_regimes` 的独立市场状态和产品池横截面状态必须使用只看过去数据的滚动阈值：

```text
threshold(t) = quantile(weekly_return, 20%, 过去 104 周，至少 52 周)
regime(t) = stress if weekly_return(t) <= threshold(t) else normal
```

`trailing_stress_labels()` 已统一独立市场与产品池横截面状态的构造方式。历史状态只依赖截至当前日期已知的收益，未来数据追加不应改变过去状态。

### 3.5 ETF 的边界

ETF 模块已有 `information_date -> observed_at` 的导入路径，但 ETF 组合、轮动和 ETF Walk-Forward 的查询尚未在本阶段统一接入 `as_of_date`。ETF 仍是 `adjusted_nav_proxy` 研究口径，且流动性快照 `lookahead_safe=0`；在 ETF 自身完成 as-of 接入前，不得把它们用于真实成交或容量回测。

## 4. 周频时间标签规则

周频周期标签继续使用 **W-FRI** 作为跨产品、跨市场的对齐键，兼容现有指标和组合算法。该标签只是周期标识，**不是可用时间**。

规则：

1. 每个观测按观测日期归入对应的 W-FRI 周期；周六/周日观测不属于更早结束的周期。
2. 每周取该周期最后一个已观测净值/收盘值；没有观测的周不生成收益。
3. 周收益的 `period_start` / `period_end` 记录实际被使用的观测日期。
4. 周收益的 `as_of` 过滤在原始观测层执行：只有 `observation_date <= as_of_date` 且 `available_at <= as_of_date` 的观测才参与计算；周收益层还会记录两端可用时间的最大值。
5. 一个周五净值只要 `information_date` 是周六，在周五截止日不可见；在周六截止日才可见。
6. 周末披露不会因为 W-FRI 周期标签或历史截止日而被提前纳入。

示例：

```text
观测：2025-01-03(周五) NAV=110，information_date=2025-01-04(周六)
as_of=2025-01-03：该观测不可见，不能进入 2025-01-03 周收益
as_of=2025-01-04：该观测可见
周收益记录：period_end=2025-01-03，available_at=2025-01-04
```

周收益函数：`time_availability.weekly_return_frame()`。

统一读取入口：`unified_universe.load_weekly_returns(..., as_of_date=...)`、`analytics.primary_weekly_returns(..., as_of_date=...)`。

## 5. 调用方式

```python
from portfolio_system.unified_universe import (
    load_raw_series_with_availability,
    load_weekly_returns,
)
from portfolio_system.market_data_engine import market_weekly_frame

# 单产品：返回值、可用性观测和运行元数据
payload = load_raw_series_with_availability(
    "OF:000001",
    as_of_date="2025-03-21",
)
series = payload["series"]
metadata = payload["metadata"]

# 多产品周收益
returns = load_weekly_returns(
    ["OF:000001", "PF000001"],
    as_of_date="2025-03-21",
)

# 私募显式滞后假设
payload = load_raw_series_with_availability(
    "PF000001",
    as_of_date="2025-03-21",
    availability_policy={"private_lag_days": 7},
)

# 市场指数
market = market_weekly_frame(
    series_ids=["WIND::H00985.CSI"],
    as_of_date="2025-03-21",
)
```

`as_of_date=None` 表示取当前数据库中的最新数据，适用于展示或当前快照研究；任何历史研究必须显式传入 `as_of_date`。

## 6. 持久化与 Phase 1 迁移约束

Phase 0.5 不新增数据库表，schema 仍为 12。Phase 1 新增策略分类/画像表时：

- 使用 schema v13 增量迁移并在 `migrations.ensure_schema()` 注册；
- 新表全部加入 `integrate.PRESERVED_EXTENSION_TABLES`；
- `preserve_extension_tables()` 现在同时保留表结构、索引、触发器和数据；
- 新增结果表必须保存 `as_of_date`、`availability_policy_version` 等字段，而不是只写 `created_at`；
- 因子、状态、稳定性、尾部、容量和验证表必须引用明确的数据截止日期、可用性策略和版本；
- 后续新增表应纳入 `test_time_availability` 的重建保留测试。

## 7. 本阶段未覆盖和已知限制

- 私募 NAV 当前没有真实发布时间/入库时间，默认策略仍是低可信度假设；
- 现有 `analytics.weekly_returns_with_quality()` 的旧指标计算路径和已保存指标快照保持不变，使用 Metric Version `1.5.0`；
- ETF 的 as-of 接入和真实场内价格仍待后续阶段；
- 现有组合优化、候选池构建、等权搜索和 Walk-Forward 的入口未在本阶段全部强制要求 `as_of_date`；它们将在对应阶段逐 Fold / 逐运行接入本数据合同；
- 本阶段不重算正式库中的派生表（`market_proxy`、`market_regimes`、历史指标快照），代码在下一次计算/重建后生效。正式发布前需要明确一次派生数据重建窗口；
- 因子目录、因子收益、策略分类、统计显著性和容量数据不在本阶段范围。
