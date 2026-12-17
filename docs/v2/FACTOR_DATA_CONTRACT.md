# V2.1 因子数据合同（Revision 1.1）

- **阶段：** V2.1 Phase 2B-1/2（因子数据层）
- **合同版本：** `v2.1-factor-catalog-1.1`
- **因子序列构造版本：** `v2.1-factor-series-1.0`
- **数据源登记版本：** `v2.1-factor-sources-1.0`
- **代码数据库 schema：** 16（Phase 2B-3A 质量审计基础；生产库待 2B-3D 验收迁移，当前为 15）
- **应用版本：** `2.1.0-dev.3`
- **审计日期：** 2026-12-17

## 1. 四层状态语义

Phase 2A 的 `availability_status` 是单维字段，容易把“定义可用”误读成“收益率序列可用”。Phase 2B 起，`factor_catalog` 使用以下四个独立属性；旧的 `availability_status` 仅为历史遗留字段，接口中以 `legacy_availability_status` 返回，不得单独作为研究依据。

| 属性 | 取值 |
|---|---|
| `factor_type` | `STANDARD` 标准因子；`PROXY` 代理因子；`DERIVED` 派生/策略代理 |
| `definition_status` | `CONFIRMED` 定义已确认；`CANDIDATE` 定义候选；`NOT_DEFINED` 定义未确定 |
| `series_status` | `NOT_GENERATED` 未生成；`GENERATED` 已生成待验证；`VERIFIED` 已生成并验证；`NOT_AVAILABLE` 数据不可用 |
| `quality_status` | `UNASSESSED` 未评估；`PASS` 通过；`WARNING` 有警告；`FAIL` 不通过 |

当前 13 个因子的初始状态：

| 因子 | factor_type | definition_status | series_status | quality_status |
|---|---|---|---|---|
| MARKET | STANDARD | CONFIRMED | GENERATED | UNASSESSED |
| BOND | STANDARD | CONFIRMED | GENERATED | UNASSESSED |
| SIZE | PROXY | CONFIRMED | GENERATED | UNASSESSED |
| MICROCAP | PROXY | CONFIRMED | GENERATED | UNASSESSED |
| LOW_VOL | PROXY | CONFIRMED | GENERATED | UNASSESSED |
| VALUE | PROXY | CANDIDATE | NOT_AVAILABLE | UNASSESSED |
| INDUSTRY | STANDARD | CANDIDATE | NOT_AVAILABLE | UNASSESSED |
| MOMENTUM / REVERSAL / QUALITY / LIQUIDITY / COMMODITY | STANDARD | NOT_DEFINED | NOT_AVAILABLE | UNASSESSED |
| TREND | DERIVED | NOT_DEFINED | NOT_AVAILABLE | UNASSESSED |

`GENERATED` 只表示序列已经写入，尚未完成 Phase 2B-3 的质量、覆盖率、历史一致性和新鲜度验收；不得把 `GENERATED` 当成 `VERIFIED`。

## 2. 因子收益时间规则

- `publish_date`：来源机构正式发布/可用日期。
- `first_available_date`：来源序列最早可取到观测的日期，可能早于发布日。
- `history_start`：当前定义允许正式使用的最早日期；发布日前回溯段不能作为可交易历史。
- `factor_return_series.observation_date`：因子收益的观测期结束日，使用实际共同交易日历的周最后交易日。
- `available_at`：该条收益最早可用日；必须取全部输入序列可用日的最大值。当前市场指数因子使用日期级日终口径，等于周最后交易日。
- `as_of` 查询：只读取 `observation_date <= as_of` 且 `available_at <= as_of` 的记录。
- 输入缺失时不写空值、不向前填充，缺失即不可用。
- 价格收益、总收益和代理构造必须在 `return_type` 和因子定义中明确区分。

## 3. Schema v15

### 3.1 `factor_catalog`

保留 Phase 2A 字段，并新增：

- `factor_type`
- `definition_status`
- `series_status`
- `quality_status`

原 `availability_status` 保留为 legacy 字段，仅用于迁移和历史审计。

### 3.2 `factor_return_series`

字段与前版一致：

| 字段 | 用途 |
|---|---|
| `factor_code` | 因子代码 |
| `observation_date` | 观测期结束日 |
| `period_start` / `period_end` | 收益区间 |
| `available_at` | 最早可用日期 |
| `return_value` | 因子收益（非空） |
| `return_type` | 收益类型/口径 |
| `frequency` | 收益频率 |
| `source` / `source_series_id` | 来源和原始序列 |
| `source_version` | 输入数据版本哈希 |
| `factor_version` | 因子目录/定义版本 |
| `construction_version` | 构造版本；与 `factor_code`、`observation_date` 组成主键 |
| `quality_flag` | `TOTAL_RETURN` / `PROXY_SPREAD` 等 |
| `confidence` | 因子置信度 |
| `is_primary` | 是否当前主记录 |
| `ingested_at` / `created_at` | 写入与创建时间 |

### 3.3 `factor_data_sources`

来源登记表：

- `source_id`、`name`、`source_kind`、`location`
- `status`：`GOVERNED` / `CANDIDATE` / `REFERENCE_ONLY` / `REJECTED` / `NOT_AVAILABLE`
- `allowed_for_formal`
- 收益口径、发布日期规则、可用时间规则、许可说明、质量说明
- `evidence_json`、登记/更新日期

只有 `GOVERNED` 且 `allowed_for_formal=1` 的来源可进入正式因子序列。当前仅 `portfolio_system.market_series` 为 `GOVERNED`；基准指数数据库、资产配置源为 `CANDIDATE`；量化超额环境监测缓存、宏观看板 10Y 收益率、中国货币网公开回购利率为 `REFERENCE_ONLY`；完整 DR001/DR007 历史为 `NOT_AVAILABLE`。

### 3.4 `factor_data_runs`

记录每次因子序列构建/导入的审计信息：运行类型、来源、因子代码、请求 as-of、状态、序列数、行数、日期范围、目录版本、构造版本、输入哈希、配置哈希、摘要、警告、时间戳。当前生产库已有一次 `BUILD_FACTOR_SERIES` 成功运行，`run_id=1`。

## 4. 核心因子收益序列

Phase 2B-1/2 只从已治理的 `market_series` 构建以下 5 条序列，使用共同交易日对齐后按周频重采样：

| 因子 | 构造 | 生产行数 | 观测起点 | 观测终点 |
|---|---|---:|---|---|
| MARKET | H00985 总收益指数周收益 | 780 | 2011-08-12 | 2026-11-06 |
| BOND | CBA00201 总收益指数周收益 | 979 | 2007-12-07 | 2026-11-06 |
| SIZE | H00852 - H00985（总收益价差代理） | 617 | 2014-10-24 | 2026-11-06 |
| MICROCAP | 8841431 - H00985（总收益价差代理） | 288 | 2021-03-19 | 2026-10-29 |
| LOW_VOL | H20955 - H00985（红利低波价差代理） | 483 | 2017-06-02 | 2026-11-06 |

共同特征：

- 构造版本为 `v2.1-factor-series-1.0`；
- 收益行 `available_at` 使用周最后交易日；
- 输入哈希和来源版本写入每行，运行摘要写入 `factor_data_runs`；
- `MARKET`、`BOND` 的 `return_type=TOTAL_RETURN`，其余为 `TOTAL_RETURN_SPREAD_PROXY`；
- 不包含无风险利率扣减，不包含回归、Alpha/Beta 或因子贡献。

## 5. 只读接口

### 5.1 因子目录

`GET /api/v5/factors/catalog`

查询参数：

- `factor_type`
- `definition_status`
- `series_status`
- `quality_status`
- `factor_group`

返回 `catalog_version`、四组状态计数、`status_semantics`、`data_requirements`、`notes` 和每个因子的完整状态/来源/当前主序列行数。旧 `status` 查询参数不再作为主接口；`availability_status` 只以 `legacy_availability_status` 返回。

### 5.2 数据源登记

`GET /api/v5/factors/sources`

查询参数：

- `status`
- `kind`

返回来源登记、治理状态、是否允许正式使用、许可和质量说明。

当前 Phase 2B-1/2 不提供因子收益写入、回归、Alpha/Beta 或因子归因接口。

## 6. 无风险收益（尚未解决）

本轮再次核验后，本地没有可审计的完整 DR001/DR007 历史序列：

- 中国货币网公开 DR 历史图仅约 3 个月（`prr-chrt.csv`，约 62 个交易日，自 2026-09-16）；
- FR/FDR 是中国货币网的回购定盘利率，其中 FDR 为存款类机构定盘利率；本地项目明确记录：FDR007 是定盘利率，不等同 DR007 加权平均利率；
- 本地 iFinD 直连 token 已过期，未安装 WindPy / iFinDPy / rqdatac；
- 宏观看板的中国 10 年期国债收益率（5,486 行，2005-01-04 至 2026-12-11）是长端收益率，不能充当短端无风险回报。

因此当前因子收益均为原始收益（未扣 Rf），正式 Alpha/超额收益尚未开始。Phase 2B-2 没有伪造无风险收益序列；需要数据提供或口径确认后才能进入 Phase 2C。

## 7. 变更与验收流程

1. 修改因子定义或状态来源时，更新 `FACTOR_CATALOG_VERSION`、迁移和审计文档；
2. `series_status` 只有在真实写入 `factor_return_series` 后才能从 `NOT_GENERATED` 提升；当前为 `GENERATED`；
3. `quality_status` 必须由 Phase 2B-3 的质量检查、覆盖率矩阵、历史一致性检查、未来扰动测试和新鲜度检查后更新；
4. 只有 `GOVERNED` 来源且 `allowed_for_formal=1` 才能构建正式因子序列；代理因子只能写明研究预览；
5. 股票级数据、行业正式来源、宽基商品、趋势代理和无风险收益仍按 `data_requirements` 跟踪。

## 8. Phase 2B-3A/3B 质量审计增补

代码已准备 schema 16 的三张质量审计表（`factor_quality_runs`、`factor_quality_checks`、`factor_quality_snapshots`）和只读因子数据质量引擎；生产库尚未迁移。2B-3A 实现覆盖率与连续性规则；2B-3B 追加异常收益检测、收益率独立复核、数据新鲜度和跨来源一致性检查（规则版本 `2.1.1`）。质量引擎不更新 `factor_catalog.quality_status`，不写入快照，不进行 as-of/未来扰动/质量准入判定，也不启动任何因子回归。规则合同见 `docs/v2/quality_rules/` 下的 COVERAGE、CONTINUITY、ANOMALY、RETURN_VALIDATION、FRESHNESS、SOURCE_RECONCILIATION 六份文档；阶段结果见 `V2.1_PHASE2B3A_QUALITY_FOUNDATION.md` 和 `V2.1_PHASE2B3B_QUALITY_RULES.md`。

质量引擎按 W-FRI 周期标签核对周频覆盖和频率；当前 `factor_return_series` 没有独立 `period_label` 字段，标签由 `factor_series`、质量引擎和连续性检查统一调用 `time_availability.weekly_period_label` / `weekly_period_labels` 从 `observation_date` 推导，并在质量摘要中同时保留实际观测日与周期标签。若要求在因子表中单独持久化周标签，需要另行批准结构变更。
