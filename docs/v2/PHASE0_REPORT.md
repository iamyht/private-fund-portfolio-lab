# V2.0 Phase 0 现状审计与修复报告

审计日期：2026-12-16

依据：`01_PRD.md`、`02_Architecture.md`、`03_Tasks.md`、`04_UI_UX_Design.md`。

## 已核验基线

- 当前应用版本：`2.0.0-dev.1`。
- 数据库 schema：`12`。
- 当前代码模块：17 个 Python 模块，主前端为单页 `portfolio_system/static/index.html`。
- 当前 API：保留 V1.x/ETF 接口，并新增只读 `/api/v4/*` 兼容合同。
- 主要业务模块：统一产品库、多波动筛选、候选池、等权子集搜索、ETF 数据与组合、组合实验室、Walk-Forward。

## 发现并修复的关键风险

### 全量重建静默清空 V1.2–ETF 扩展表

`portfolio_system/integrate.py` 原先的 `PRESERVED_EXTENSION_TABLES` 只包含早期扩展表，遗漏：

- V1.2：`unified_source_registry`、`instrument_catalog`、`instrument_metric_snapshot`、`unified_import_runs`；
- V1.3：`candidate_pool_runs/groups/items`；
- V1.4：`equal_weight_searches/solutions`；
- ETF：目录、价格、流动性、指标、候选池、搜索、WF、组合与轮动表。

审计时主库保留了 8,568 只私募产品、6,259 条指标和 285 万条 NAV，但上述扩展表均为 0 行。修复和保护措施：

1. 补齐 `PRESERVED_EXTENSION_TABLES`。
2. 新增跨全量重建的回归测试，覆盖统一目录、候选池、等权搜索和 ETF 价格表。
3. 执行恢复前完整数据库备份：`v2_phase0_pre_refresh_20261216.db`，原件与备份 SHA-256 一致。
4. 从只读原始源库恢复投影：
   - 统一目录 36,881 只：私募 8,568、公募 28,313；
   - 统一指标 33,053 条；
   - ETF 目录 2,052 条、确认 ETF 1,684 只；
   - ETF 复权 NAV proxy 1,496,060 条；
   - ETF 指标 1,613 条；
   - 重建候选池 1 份与基准等权搜索 1 份。

修复后自动审计未发现阻断级风险。

### ETF 研究口径与交易口径继续隔离

ETF 历史序列以 `adjusted_nav_proxy` 导入，流动性快照 `lookahead_safe=0`。V2 领域合同保留该限制，并显示为 `RESEARCH_ONLY_NAV_PROXY` 与 `lookahead_safe=false`，禁止把 NAV proxy 当作真实场内成交回测。

### 原始数据边界

公募 `fund_real.db` 只读；私募统一 ID 和原始 NAV 不重写；ETF 数据使用独立表与明确价格口径。V2 统一目录只做投影，不复制或修改原始 NAV。

## 本阶段已实施的兼容改造

### 统一产品领域合同

新增 `portfolio_system/v2_domain.py`，各维度独立：

- `source_domain`：公募基金/私募基金；
- `instrument_type`：场内 ETF/场外公募/私募基金；
- `asset_class`：股票/债券/商品及衍生品/多资产/海外等；
- `strategy_l1/l2/l3`；
- `volatility_tier`：沿用 8%/15%/25% 边界；
- `price_basis`、`research_permission`、`lookahead_safe`；
- 组合角色标签默认为空，通过组合上下文评估，不由波动层自动推断。

ETF 归属公募产品来源，产品形态为 `exchange_etf`，不再被误建模为与公募、私募互斥的第三类。

### V2 只读 API

- `GET /api/v4/universe`
- `GET /api/v4/universe/summary`
- `GET /api/v4/instruments/{id}`
- `GET /api/v4/instruments/{id}/metrics`
- `GET /api/v4/instruments/{id}/series`：只返回序列描述，不绕过原始适配器复制 NAV。

旧 `/api/v3/universe`、`/api/candidate-pools/*`、`/api/etf/*` 全部保留。

### UI

新增一级导航“数据中心”，当前共 8 项，符合 V2 导航上限。页面按来源、形态、资产类别和质量筛选，展示波动层、价格口径、研究许可及 lookahead 警示。

## 后续阶段

1. Phase 2：显式指标定义版本与 Golden Master。
2. Phase 4：候选池版本差异和人工覆盖审计。
3. Phase 6：将 `lookahead_safe` 从展示层提升为 Walk-Forward 写入前硬拦截。
4. Phase 7：逐页迁移至统一筛选、候选池和验证工作流，保留旧入口直到验收。

机器可读清单：`phase0_audit.json`；自动摘要：`phase0_audit.md`。
