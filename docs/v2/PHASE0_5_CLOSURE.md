# V2.1 Phase 0.5 关闭记录

**关闭日期：** 2026-12-17

**基线提交：** `8a093a0dc267d2952c4529838947fa90876a59d2`

**冻结标签：** `v2.1-phase0.5-accepted`

**基线测试：** `portfolio_system/tests` 90 个 + 根目录 `tests` 6 个 = **96 个测试通过**

**基线数据库结构：** schema 12（tag 创建时）

## 1. Git 基线

- Phase 0.5 代码、测试、时间可用性合同和验收报告已提交并推送。
- 标签 `v2.1-phase0.5-accepted` 已推送到 `origin`。
- 此后的 Phase 1 变更基于该 tag 继续开发。

## 2. 旧快照处理

### 2.1 备份

重建前完整数据库备份：

```text
data/portfolio_system/backups/v21_phase0_5_pre_snapshot_rebuild_20261217_074129.db
1,215,639,552 bytes
```

同时保存旧派生状态与运行记录：

```text
data/portfolio_system/backups/v21_phase0_5_pre_snapshot_rebuild_20261217_074129.json
（market_regimes、market_proxy、metric_runs）
```

`data/` 在 `.gitignore` 中，以上是本机审计备份，不会提交到 GitHub。

### 2.2 重建操作

按顺序执行：

```powershell
C:\Python315\python.exe -m portfolio_system.analytics compute
C:\Python315\python.exe -m portfolio_system.unified_universe --no-source-hash
```

结果：

| 对象 | 结果 |
|---|---|
| `metric_runs` 新运行 | `run_id=28`，`metric_version=1.5.0`，`status=success` |
| 产品指标 | 6,266 只候选，6,259 只有效指标，2,855,958 条 NAV；耗时 41.6 秒 |
| 独立市场压力状态 | 780 周，压力 148 周；起始日 2011-08-12 |
| 产品池压力状态 | 493 周，压力 100 周 |
| 统一目录 | `unified_import_runs` #3（私募）/ #4（公募），均 success |
| 私募 | 目录 8,568，指标 6,259，数据截止 2026-12-14 |
| 公募 | 目录 28,313，指标 26,794，跳过 1,519，数据截止 2026-12-11 |

本次 `unified_import_runs.source_sha256` 为空，因为使用了 `--no-source-hash`；文件大小/修改时间、完整备份和重建前后差异 JSON 已保留。后续正式发布可启用源文件哈希。

### 2.3 新旧差异

备份与重建后主库对比记录保存在：

```text
data/portfolio_system/backups/v21_phase0_5_pre_snapshot_rebuild_20261217_074129_diff.json
```

关键结果：

| 数据 | 旧 | 新 | 差异 |
|---|---:|---:|---|
| `market_regimes` 总行数 | 1,579 | 1,273 | 删除 322、新增 16、标签变化 37 |
| 独立市场压力状态 | 1,086 周 | 780 周 | 正式发布日 2011-08-02 前回溯段被移除 |
| 产品池压力状态 | 493 周 | 493 周 | 25 个周标签变化（滚动阈值替代全样本阈值） |
| `market_proxy` | 493 | 493 | 25 个周标签变化 |
| `product_metrics` | 6,259 | 6,259 | 比较的 11 个关键字段 0 变化 |
| `instrument_metric_snapshot` | 33,053 | 33,053 | 比较的 11 个关键字段 0 变化 |
| `instrument_catalog` | 36,881 | 36,881 | 无新增/删除 |
| 候选池 / 等权搜索 / ETF 价格 | 3 / 2 / 1,496,060 | 相同 | 未被重建改动 |

独立压力状态的 `details_json` 已写入：

```json
{
  "available_from": "2011-08-02",
  "publish_date": "2011-08-02",
  "first_available_date": "2004-12-31",
  "availability_policy": "market_index_publish_date",
  "availability_confidence": "HIGH",
  "lookahead_safe": true
}
```

结论：

- 新市场状态与市场代理已由 Phase 0.5 新逻辑生成；
- 基础产品指标和统一指标快照已重建，关键字段无变化；
- 旧派生态保存在完整备份与 JSON 快照中，可追溯；
- 后续研究只使用新快照，不会把旧 `market_regimes`/`market_proxy` 与新逻辑混合使用。

## 3. 未来数据扰动回归测试

现有测试覆盖：

- `test_future_data_perturbation_does_not_change_history`：公募/私募原始可见序列、周收益、`series_metrics()` 历史结果；
- `test_trailing_stress_labels_ignore_future_returns`：市场压力状态滚动标签；
- `test_profile_as_of_ignores_future_data_and_classification`：Phase 1 策略画像 as-of 链路、市场数据、分类历史点；
- `test_market_index_and_state_future_perturbation`：市场指数周频结果与独立市场状态。

测试方式：在历史截止日 T 之后追加/修改未来数据，再以同一 T 重算，比较 T 之前的结果。全部通过。

## 4. 关闭结论

Phase 0.5 已完成收尾：

1. 代码、测试、文档基线已提交并打 tag；
2. 重建前已备份数据库和旧派生状态；
3. 市场状态、市场代理、产品指标与统一指标快照已重建并记录差异；
4. 未来数据扰动测试已扩充到 Phase 1 实际使用的画像链路。

Phase 1 在此基线上继续；生产库在 Phase 1 中迁移到 schema 13。
