# V2.1 Phase 1 策略分类与基础画像

**实施日期：** 2026-12-17

**应用版本：** `2.1.0-dev.1`

**数据库 schema：** 13

**范围：** 策略分类体系、自动来源种子、人工审核与历史版本、策略基础画像、策略画像运行快照、`/api/v5/strategies/*` 接口和“量化策略研究”前端入口。

**不在范围：** 因子归因、Alpha/Beta、市场状态分析、稳定性/衰减、扩展尾部风险、容量、样本外验证、策略综合评分或自动产品优选。

## 1. 分类体系

`strategy_taxonomy` 保存以下 10 个一级分类（`taxonomy_version = v2.1-strategy-taxonomy-1.0`）：

| 代码 | 中文名 | 说明 |
|---|---|---|
| `QUANT_LONG` | 量化多头 | 量化选股、指数增强、多头 |
| `MARKET_NEUTRAL` | 量化市场中性 | 股票多空、市场中性 |
| `STAT_ARB` | 统计套利 | 配对、价差、统计套利 |
| `CTA_TREND` | CTA趋势 | 趋势跟踪、期货趋势 |
| `CTA_MULTI` | CTA复合 | 多信号、多品种 CTA |
| `OPTIONS` | 期权策略 | 波动率、期权套利及方向策略 |
| `QUANT_ARB` | 量化套利 | 跨品种、跨期、基差套利 |
| `MULTI_STRATEGY` | 多策略 | 多种量化策略组合 |
| `QUANT_FIXED_INCOME` | 量化固收 | 固收量化和信用策略 |
| `UNKNOWN` | 其他/未知 | 无法可靠识别，保留给人工审核 |

`UNKNOWN` 是合法分类值。没有分类历史的品种按隐式 `UNKNOWN` 处理，同时返回 `has_record=false`、`classification_source=NONE`、`classification_confidence=INSUFFICIENT`、`review_status=UNCLASSIFIED`。

## 2. 自动分类与人工审核

### 2.1 来源种子

自动分类函数为 `strategy_classification.classify_source_labels()`，只读取现有 `instrument_catalog.strategy / strategy_l1 / strategy_l2`，不更新原始目录字段。

规则原则：

- 明确包含“量化股多/量化多头/量化股票/量化选股/量化指增/指数增强/股票量化”等标签，映射为 `QUANT_LONG`，自动置信度 `MEDIUM`；
- 明确包含“市场中性/股票对冲/股票多空”映射为 `MARKET_NEUTRAL`；其中非明确量化的对冲/多空标签置信度 `LOW`；
- 明确包含“CTA/管理期货/趋势跟踪”映射为 `CTA_TREND` 或 `CTA_MULTI`；主观 CTA 不自动归入量化 CTA；
- 明确包含“期权/波动率”映射为 `OPTIONS`；
- 明确包含“统计套利”映射为 `STAT_ARB`；“套利”映射为 `QUANT_ARB`；
- 明确包含“量化固收/固收量化/量化债券”映射为 `QUANT_FIXED_INCOME`；
- “多策略/复合策略”映射为 `MULTI_STRATEGY`，未出现“量化”时置信度 `LOW`；
- 公募基金类型（如“指数型-股票”“混合型-偏股”）不直接视作策略类型，自动结果为 `UNKNOWN`；
- 主观策略、纯债/固收+/可转债、FOF、宏观、未分类、其他策略等无法可靠映射时保持 `UNKNOWN`，记录原始来源标签供人工审核；
- 自动分类最高只给 `MEDIUM`，不冒充人工确认结果。

每条自动分类保存：

- `classification_source=AUTO_RULE`
- `classification_confidence`（`MEDIUM` / `LOW`）
- `review_status=PENDING_REVIEW`
- `classification_as_of`（实际运行日的日期）
- 原始三个分类字段和 `evidence_json`（匹配规则、原因）

自动分类操作幂等：已存在任何分类历史的品种会被跳过，不覆盖人工确认结果。API 触发时默认使用服务器当前日期，不把今天才取得的来源标签伪装成历史分类。

### 2.2 人工审核

`PUT /api/v5/strategies/{instrument_id}/classification` 及服务函数 `update_strategy_classification()`：

- 只能使用目录中启用的策略类型；
- 每次写入新增一个 `version`，不覆盖旧版本；
- 记录修改前后内容（`previous_json`）、审核人、审核备注、审核状态、置信度、生效日期和 `change_action=MANUAL_UPDATE`；
- 人工确认默认 `classification_source=MANUAL`、`review_status=CONFIRMED`；
- `classification_as_of` 可以早于今天以回填历史有效分类，但必须填写 `review_note`，且不能是未来日期；
- 只写入 `strategy_classification_history`，不修改 `instrument_catalog.strategy*`；
- 同一品种的历史版本可通过 `GET .../classification/history` 读取。

不自动分类的公募产品可以由人工审核修改为任意分类；所有分类来源、置信度和审核状态都会显示在 API 和页面上。

## 3. 策略基础画像

### 3.1 两种模式

| 模式 | 触发方式 | 指标来源 | 说明 |
|---|---|---|---|
| 当前快照 `latest_snapshot` | `as_of_date` 为空 | `instrument_metric_snapshot` | 复用最新冻结指标；不重新计算基础指标 |
| 历史 as-of `as_of` | 显式传入 `as_of_date` | 按 Phase 0.5 as-of 适配器读取原始 NAV，调用既有 `series_metrics()` 公式 | 不使用当前指标快照；仅使用当时可见观测；结果记录为 `metric_source=as_of_series_recomputed` |

当前快照模式写入 `data_cutoff = snapshot.end_date`，`as_of_date=null`。历史模式写入请求的 `as_of_date` 和实际可见序列的 `data_cutoff`。历史模式会重新执行既有指标公式而不是复用当前快照，因为当前系统尚无按历史时点冻结的基础指标快照；这是为了满足“历史画像不能读取当前快照冒充历史时点结果”的约束，并未改变任何既有指标定义或版本。

### 3.2 数据质量与画像状态

画像不是策略收益评分，也不产生最终 Sharpe/Alpha 综合分。

`profile_status` 只反映数据完整性和证据状态：

- `PASS`：关键基础指标齐全、数据质量 A/B、分类已人工确认、可用性达到来源确认标准；
- `WARNING`：存在需要关注的数据/证据问题，例如分类 `UNKNOWN`、分类未审核、分类置信度低、数据质量 C/D、私募可用性为低可信度或非完全前视安全；
- `INSUFFICIENT_DATA`：没有可用基础指标或缺少关键字段；
- `NOT_APPLICABLE`：保留状态，不用于 Phase 1 的基础画像；
- Phase 1 不产生 `FAIL`，也不根据收益高低产生通过/失败结论。

画像中的 `data_quality` 复用 A/B/C/D 等级和原因；`return_distribution` 只展示既有偏度、峰度、ES95/ES99、最差窗口、尾部样本数等基础描述，不输出综合收益质量分数。

### 3.3 模块状态

画像固定返回各模块的明确状态：

```text
strategy_classification: AVAILABLE
base_profile: AVAILABLE
factor_attribution: NOT_IMPLEMENTED
regime_analysis: NOT_IMPLEMENTED
stability: NOT_IMPLEMENTED
tail_risk: BASE_ONLY
capacity: INSUFFICIENT_DATA
validation: NOT_IMPLEMENTED
```

不存在的模块不得被当作通过，也不会用其他数据替代。

### 3.4 运行与快照

`run_strategy_profiles()` 将一次生成写入：

- `strategy_profile_runs`：运行 ID、请求 as-of、数据截止日、画像/指标版本、配置哈希、输入哈希、数量、状态、错误和创建时间；
- `strategy_profile_snapshot`：品种级画像 JSON、画像状态、分类、数据质量、指标来源、输入哈希、警告和创建时间。

每个画像包含 `input_hash`；历史画像的哈希基于截止日可见原始序列、画像输入、分类版本、可用性信息和画像版本。运行级另保存 `config_hash` 和 `input_hash`。`profile_mode`、`as_of_date`、`data_cutoff`、`metric_source` 都在结果中显式返回。

## 4. API

所有新接口以 `/api/v5/strategies/` 开头，错误统一为：

```json
{"api_version":"v5","error":"...","code":"INVALID_INPUT|INSTRUMENT_NOT_FOUND|..."}
```

### 4.1 分类目录

`GET /api/v5/strategies/taxonomy`

返回分类目录和 `taxonomy_version`。

### 4.2 策略总览/分类列表

`GET /api/v5/strategies/classifications`

查询参数：

- `strategy_type`：策略类型代码；
- `confidence`：`HIGH|MEDIUM|LOW|INSUFFICIENT`；
- `review_status`：`PENDING_REVIEW|CONFIRMED|UNCLASSIFIED`；
- `asset_class`：`public|private`；
- `q`：名称/统一 ID/公司/经理；
- `include_unknown`：默认 `1`，为 `0` 时排除隐式或显式 `UNKNOWN`；
- `only_with_metrics`：默认 `0`；
- `as_of_date`：可选；按 `classification_as_of <= as_of_date` 选择当时有效的分类；
- `page` / `size`：分页，`size` 最大 200。

返回当前分类、原始来源分类、基础风险收益字段、数据质量和分类目录。UI 默认 `include_unknown=0`，可通过勾选“包含 UNKNOWN / 未分类”查看全部。

### 4.3 分类历史

`GET /api/v5/strategies/{instrument_id}/classification/history`

返回 `current` 和全部历史版本（版本降序）。没有历史记录时 `current` 为隐式 `UNKNOWN`。

### 4.4 人工审核/修改分类

`PUT /api/v5/strategies/{instrument_id}/classification`

请求体：

```json
{
  "strategy_type": "QUANT_LONG",
  "strategy_subtype": "量化选股",
  "classification_confidence": "HIGH",
  "review_status": "CONFIRMED",
  "reviewed_by": "本地审核员",
  "review_note": "依据产品说明确认",
  "classification_as_of": "2026-12-17"
}
```

返回修改后的 classification 和 previous 版本。回填早于今天的生效日必须提供 `review_note`。

### 4.5 自动分类

`POST /api/v5/strategies/classifications/run`

请求体可为 `{"instrument_ids":["..."]}`；为空时为全部目录品种。默认自动分类生效日期为服务器当天，已存在分类历史的品种跳过。

### 4.6 画像

`GET /api/v5/strategies/{instrument_id}/profile?as_of_date=...&source=live|snapshot`

- `source=live`（默认）：按请求参数即时生成画像；
- `source=snapshot`：读取最近一次保存的画像快照；
- 不传 `as_of_date` 时使用当前冻结指标快照；
- 传 `as_of_date` 时只使用当时可见数据并重算既有指标。

`POST /api/v5/strategies/profiles/run`

请求体：

```json
{"instrument_ids":["..."],"as_of_date":"2025-03-21"}
```

也接受单个 `instrument_id`；单次最多 500 个产品。成功后返回 `run_id` 和每个品种的画像摘要。

## 5. 数据库与保留

schema 13 新增：

- `strategy_taxonomy`
- `strategy_classification_history`
- `strategy_profile_runs`
- `strategy_profile_snapshot`

这些表已加入 `integrate.PRESERVED_EXTENSION_TABLES`，全量重建保留表结构、索引、触发器和数据。`migrations.ensure_schema()` 在 v13 中创建表并写入 10 个分类目录项。

## 6. 前端

一级导航新增“量化策略研究”，内含：

- 策略总览/分类管理：筛选、分页、策略类型、置信度、审核状态、原始来源标签、基础指标；
- 人工审核面板：类型/子类型/置信度/审核状态/审核人/生效日期/备注，保存后生成新版本；
- 分类历史：版本、生效日、类型、置信度、审核、来源、动作、审核人和备注；
- 策略画像：当前快照或 as-of 画像，数据质量、可用性、分类版本、基础收益分布、模块状态和警告；
- 分类目录：10 个一级分类定义。

## 7. 限制

- 自动分类是来源种子，不是最终判断；生产种子中绝大多数公募基金为 `UNKNOWN`，需要人工审核；
- 生产分类种子生效日为当前日期（2026-12-17）；早于此日期且没有人工历史分类的 as-of 画像显示 `UNKNOWN`；
- 历史画像的产品身份字段来自当前目录，只有指标、分类、可用性按截止日解析；
- 基础画像中的 `tail_risk` 仅是既有偏度和尾部指标的描述，不包含 Bootstrap 置信区间或尾部依赖；
- 因子归因、市场状态、稳定性、容量和样本外验证仍为 `NOT_IMPLEMENTED`/`INSUFFICIENT_DATA`；
- `/api/v5` 暂无认证；人工审核适用于本机/可信网络；
- Phase 1 不引入后台任务队列；画像运行在请求内同步完成，单次限制 500 个品种。
