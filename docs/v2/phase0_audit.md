# V2.0 Phase 0 现状审计（自动生成）

- 生成时间：2026-12-16T06:21:02+08:00
- 分支：main
- Commit：7778605b31093722c6b60a526b63c72633b3f411
- 模块数：18
- API 路径字面量：45
- 数据库：D:\mysw\私募排排\data\portfolio_system\private_fund_analysis.db
- Schema：12

## 关键表状态

| 表 | 行数 |
|---|---:|
| `products` | 8,568 |
| `product_metrics` | 6,259 |
| `nav_history` | 2,855,958 |
| `instrument_catalog` | 36,881 |
| `instrument_metric_snapshot` | 33,053 |
| `candidate_pool_runs` | 2 |
| `candidate_pool_items` | 66,106 |
| `equal_weight_searches` | 1 |
| `etf_catalog` | 2,052 |
| `etf_price_daily` | 1,496,060 |
| `etf_metric_snapshot` | 1,613 |

## 审计风险

- 未发现阻断级风险。

## 兼容性映射

| 现有资产 | 目标模块 |
|---|---|
| `unified_universe.py` | Identity Catalog / Application |
| `instrument_catalog` | Unified Catalog |
| `instrument_metric_snapshot` | Metric Snapshots |
| `screening_engine.py` | Screening Engine |
| `candidate_pool.py` | Candidate Pool Engine |
| `equal_weight_search.py` | Equal-weight Baseline Search |
| `etf_data.py / etf_portfolio.py` | ETF Adapter / Analytics |
| `walk_forward.py` | Validation Engine |
| `analytics.py` | Shared Returns / Risk / Portfolio Analytics |
| `static/index.html` | Presentation |
