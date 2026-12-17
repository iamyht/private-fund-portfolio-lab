# V2.1 Phase 2A 因子数据合同

- **阶段：** V2.1 Phase 2A
- **合同版本：** `v2.1-factor-catalog-1.0`
- **审计日期：** 2026-12-17
- **数据库 schema：** 14
- **应用版本：** `2.1.0-dev.2`
- **范围：** 因子目录定义、来源与可用时间、数据状态、因子收益序列表结构和只读目录接口。Phase 2A 不构建因子收益序列，不实现回归归因。

## 1. 因子状态

`factor_catalog.availability_status` 只接受以下值：

| 状态 | 含义 | 是否允许进入正式因子归因 |
|---|---|---|
| `AVAILABLE` | 数据来源、收益口径和发布日已有本地证据，可按定义构建因子收益 | 允许，且必须通过 `walk_forward_eligible` 和具体模型检查 |
| `PROXY_ONLY` | 只有明确声明的代理指数收益差，不是标准学术因子或股票级多空构造 | 不允许直接进入正式归因；只能作为显式标注的研究预览 |
| `CANDIDATE` | 本地存在候选数据，但来源治理、发布日、总收益口径或导入流程尚未确认 | 不允许；注册为正式数据资产并重新验收后才可提升 |
| `NOT_AVAILABLE` | 缺少数据或缺少经确认的构造方法 | 不允许；必须返回不可用，不能用相似指数冒名替代 |

任何状态提升都必须有新的证据、测试和合同版本；不能静默把代理换成正式因子。

## 2. 因子收益时间规则

- `publish_date`：来源机构正式发布/可用日期。
- `first_available_date`：来源序列最早可取到观测的日期；可能早于发布日，通常包含回溯段。
- `history_start`：在当前状态下允许正式使用的最早日期。正式因子不得把发布日前回溯段当作可交易历史。
- `factor_return_series.observation_date`：因子观测期结束日；周频因子通常为周末或最后一个交易日。
- `available_at`：该条因子收益最早可被研究使用的日期/时间。必须取所有输入序列可取时间的最大值；无来源信息的观测不得写入。
- `as_of` 查询：只允许读取 `available_at <= as_of` 的观测；不得用当前因子数据替代历史时点数据。
- 因子收益在输入缺失时不写空值、不向前填充；缺失即不可用。
- 收益口径必须写明价格收益、总收益或代理构造。不能用价格指数冒充总收益指数。
- 代理因子的构造必须在 `construction_method` 和 `formula` 中写清楚，并保留 `PROXY_ONLY` 状态。

## 3. Schema v14

### 3.1 `factor_catalog`

每行定义一个因子或其代理候选：

| 字段 | 用途 |
|---|---|
| `factor_code` | 唯一因子代码，主键 |
| `name` | 因子名称 |
| `factor_group` | `MARKET` / `STYLE` / `ASSET_CLASS` / `INDUSTRY` / `STRATEGY` |
| `description` | 因子定义 |
| `construction_method` | 数据构建方法；代理口径必须写明 |
| `formula` | 明确公式；不可用因子为 NULL |
| `return_basis` | 收益基础、代理类型或 `NOT_AVAILABLE` |
| `frequency` | 计划频率；Phase 2A 目录统一记录周频 |
| `rebalance_frequency` | 来源调仓/再平衡特征 |
| `transaction_cost_assumption` | 交易成本假设；指数收益不允许误写为净收益 |
| `source_db` | 来源数据库或资产 |
| `source_series_json` | 输入序列、角色、发布日和候选历史起点 |
| `publish_date` / `first_available_date` / `history_start` | 可用时间元数据 |
| `availability_status` | 当前状态 |
| `status_reason` | 状态理由；必须可审计 |
| `confidence` | `HIGH` / `MEDIUM` / `LOW` / `INSUFFICIENT` |
| `walk_forward_eligible` | 是否具备 Walk-Forward 资格；代理与候选当前均为 0 |
| `catalog_version` | 目录版本 |
| `evidence_json` | 审计证据与限制 |
| `notes` | 附加说明 |
| `created_at` / `updated_at` | 创建和更新时间 |

### 3.2 `factor_return_series`

| 字段 | 用途 |
|---|---|
| `factor_code` | 因子代码 |
| `observation_date` | 观测期结束日 |
| `period_start` / `period_end` | 收益区间 |
| `available_at` | 最早可用日期/时间 |
| `return_value` | 因子收益，必须非空 |
| `return_type` | 收益类型/口径 |
| `frequency` | 收益频率 |
| `source` / `source_series_id` | 来源和原始序列 |
| `source_version` | 来源版本 |
| `factor_version` | 因子目录/定义版本 |
| `construction_version` | 构造版本，和 `factor_code`、`observation_date` 组成主键 |
| `quality_flag` | 质量标记 |
| `confidence` | 数据置信度 |
| `is_primary` | 是否主记录 |
| `ingested_at` / `created_at` | 数据导入与创建时间 |

当前生产库 `factor_return_series` 为 **0 行**：Phase 2A 只冻结结构和目录，尚未生成任何因子收益。

## 4. 首批目录与当前状态

`factor_catalog` 已写入 13 条定义：

- `AVAILABLE` 2 条：`MARKET`、`BOND`；
- `PROXY_ONLY` 3 条：`SIZE`、`MICROCAP`、`LOW_VOL`；
- `CANDIDATE` 2 条：`VALUE`、`INDUSTRY`；
- `NOT_AVAILABLE` 6 条：`MOMENTUM`、`REVERSAL`、`QUALITY`、`LIQUIDITY`、`COMMODITY`、`TREND`。

详细来源、公式、日期和缺口见同目录 [`V2.1_PHASE2A_FACTOR_DATA_AUDIT.md`](../../V2.1_PHASE2A_FACTOR_DATA_AUDIT.md)。

## 5. 只读接口

`GET /api/v5/factors/catalog`

查询参数：

- `status`：`AVAILABLE` / `PROXY_ONLY` / `CANDIDATE` / `NOT_AVAILABLE`；
- `factor_group`：因子分组代码。

返回：

- `catalog_version`、`audit_date`、`api_version=v5`；
- `counts_by_status`、`counts_by_group`、`total`；
- `rows`：因子定义、来源、日期、状态、置信度、`source_series`、`evidence` 和当前 `return_series_rows`；
- `data_requirements`：无风险收益、股票级数据、行业、宽基商品、风格总收益、趋势等前置数据缺口；
- `notes`：不可把代理当正式因子等关键约束。

无效状态或分组返回 HTTP 400。Phase 2A 不提供因子收益写入、回归或归因接口；这些属于 Phase 2B。

## 6. 无风险收益与模型前置条件

本地尚无已确认的无风险收益回报序列：

- 宏观看板有中国 10 年期国债收益率日序列（2005-01-04 至 2026-12-11），但它是收益率，不是可直接作为无风险收益的现金/短端回报序列；
- DR007 只有近期快照/近端文件，未见可审计的完整历史；
- 因此 `MARKET` 和 `BOND` 的目录收益口径仍是原始总收益指数，没有扣减无风险利率。

Phase 2B 开始前必须二选一：

1. 取得并治理无风险收益序列，明确年化/日频转换和可用时间；
2. 明确批准“无风险利率不扣减”的研究模型，并在模型版本和结果中显式记录。

## 7. 变更与验收流程

1. 修改因子定义或状态来源时，更新 `FACTOR_CATALOG_VERSION`/相关迁移和审计文档；
2. 提升为 `AVAILABLE` 前，提供原始序列、可复算构造、历史起点、发布日、缺失处理、单元测试和保留测试；
3. 数据导入必须先形成可追溯的文件/数据库来源和校验记录，再写入 `factor_return_series`；
4. 回归模型只能使用 `AVAILABLE` 且满足 `walk_forward_eligible` 的因子；代理只能在明确标记的预览研究中使用；
5. 质量、流动性、动量、反转、商品、趋势等缺失数据的需求仍按 `data_requirements` 跟踪。
