# V2.1 Phase 2B-3C-3 C3-2-4 开发指引（设计冻结）

- **状态：** 2026-12-18 验收通过；实现、测试与独立提交完成
- **前置评审：** [`C3_2_4_SCOPE_REVIEW.md`](C3_2_4_SCOPE_REVIEW.md)
- **实施报告：** [`C3_2_4_IMPLEMENTATION_REPORT.md`](C3_2_4_IMPLEMENTATION_REPORT.md)
- **验收记录：** [`V2.1_PHASE2B3C3_2_4_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_4_ACCEPTANCE.md)
- **开发基线：** C3-2-3 提交 `b173906` / 标签 `v2.1-phase2b3c3-2-3-accepted`
- **代码 Schema / 生产 Schema：** 18 / 15
- **适用范围：** 用户已确认选项 B：C3-2 最终验收 + 最小显式管理 CLI。

本文件是已冻结设计契约；编码需用户单独批准。

## 1. 目标

在 C3-2 最终阶段完成：

1. 一个最小、显式、单次触发的评级运行 CLI 管理入口；
2. CLI 只委托 C3-2-1 写入服务，不绕过事务、失败审计和不可变保护；
3. C3-2 整体 T401–T405 端到端验收；
4. Schema 17→18 迁移/失败回滚和历史数据保持的集成回归；
5. 历史隔离、只读 API 回归、全量回归和生产边界核对；
6. C3-2-4 验收记录和独立提交。

## 2. 非目标

- 不新增 Schema、表、列、索引、触发器或幂等键；
- 不新增后台 worker、队列、调度器或作业状态表；
- 不新增 HTTP POST/PUT/DELETE 管理路由；
- 不自动重试、自动补跑或自动去重；
- 不直接写评级表，不直接调用 C3-1 计算后自行落库；
- 不修改 C3-2-1 写入事务、C3-2-2 故障恢复、C3-2-3 只读语义；
- 不修改 `factor_catalog.quality_status`、因子收益、质量运行或人工核验；
- 不迁移生产、不重启生产、不执行生产因子回归；
- 不启动 C3-3、C4、C5。

## 3. 管理 CLI 契约（选项 B）

### 3.1 入口

使用独立 CLI 模块，入口为：

```
python -m portfolio_system.factor_quality_rating_cli --run \
  --quality-run-id <id> --as-of <YYYY-MM-DD>
```

模块为 `portfolio_system/factor_quality_rating_cli.py`，职责只包括命令解析、参数校验、
调用写入服务和输出结果。不得把 CLI `main()` 放进 `factor_quality_rating_store.py`。

CLI 必须遵守：

- 只能调用 `create_factor_quality_rating_run`；
- 不直接操作评级数据库表；
- 不直接调用 C3-1 计算后自行落库；
- 不自动执行 Schema 迁移；
- 不自动重试失败运行；
- 每次显式触发形成独立运行；
- 清晰展示运行 ID、状态、结果数量和失败原因；
- 审计写入失败时明确报告审计未成功，不能伪装成正常失败运行；

- 必须显式给出 `--run`，不能仅因模块被导入或默认调用就写入；
- 不调用 `ensure_schema`/迁移，不打开写 SQL 通道绕过该服务。

### 3.2 参数

参数：

| 参数 | 必需 | 说明 |
|---|---|---|
| `--run` | 是 | 显式触发写入 |
| `--quality-run-id` | 是 | 已存在的质量运行 ID |
| `--as-of` | 是 | 评级 as-of 日期，必须与质量运行一致的真实请求 |
| `--rating-rule-version` | 否 | 默认既有评级规则版本 |
| `--db` | 否 | 默认统一输出数据库；测试可用临时库 |
| `--rules-path` | 否 | 高级/测试规则文件；生产默认配置 |
| `--json` | 否 | 输出机器可读结果 |

必须明确拒绝：

- 缺少显式 `--run`；
- `--quality-run-id` 或 `--as-of` 缺失/非法；
- `--as-of` 与质量运行不一致；
- 试图通过 CLI 自动迁移或指定未知 Schema；
- 试图自动重试/去重/批量补跑的参数。

不提供：

- `--force` 绕过失败审计；
- `--retry` 自动重试；
- `--idempotency-key` 隐式去重；
- `--migrate`；
- 多质量运行循环批量触发。

### 3.3 成功输出

至少输出：

- `rating_run_id`
- `quality_run_id`
- `as_of_date`
- `run_status`
- `result_count`
- `input_digest`
- `rating_rule_version`

`--json` 可输出完整返回对象或包含 `rating_run_id/run_status/result_count` 的机器可读
摘要；不得隐藏 result_count/状态。默认人类摘要至少包含运行 ID、状态和结果数。

### 3.4 失败输出

- `RatingRequestError`：请求级拒绝，无评级运行；输出 `code` 和错误说明，非零退出；
- `RatingRunError`：输出 `failure_type`、主错误、`rating_run_id`（如有审计 ID）、
  `audit_attempted`、`audit_outcome`、`attempted_rating_run_id`、rollback/close 错误；
- `COMMIT_OUTCOME_UNKNOWN`：输出不确定状态和 attempted ID，**不得打印成功**，
  不得自动再次触发；
- 故障审计写入失败：不得打印虚假 FAILED 审计；保留 `RATING_AUDIT_PERSISTENCE_FAILED`
  语义；
- 退出码：0 成功；2 argparse/用法错误；3 服务请求级拒绝（`RatingRequestError`）；
  4 `RatingRunError`（含审计失败、COMMIT 不确定）；5 未预期基础设施错误。

CLI 的失败输出不得改写或隐藏 C3-2-2 已验收的错误对象字段。

### 3.5 批量、状态和失败恢复

- **批量**：全目录质量运行本身就是多因子批次；CLI 一次只触发一个质量运行，不实现
  多运行循环；
- **状态追踪**：使用 C3-2-3 运行列表/详情；不增加作业状态；
- **失败恢复**：使用现有主事务回滚、独立 FAILED 审计、COMMIT 不确定核查；
  CLI 不自动重试；
- **重复运行**：每次显式调用形成独立运行，不做隐式去重；
- **并发**：依赖现有 SQLite 写锁和 `BEGIN IMMEDIATE`；CLI 不实现队列或自动冲突重试；
- **历史**：唯一 `rating_run_id` + 追加式运行；不影响当前/历史读取排序。

## 4. 不绕过保护的实现要求

- CLI 不得在自身代码中直接 `INSERT`/`UPDATE`/`DELETE` 评级表；
- 不得直接调用 C3-1 评级计算后自行写库；
- 不得自行创建 FAILED 行或覆盖审计；
- 不得修改/重写已有结果；
- 不得在 Schema 15 上自动迁移或建表；
- 不得通过 GET 或其他隐式路径触发写入；
- 必须通过专门测试证明实际委托了 `create_factor_quality_rating_run`，而不是复制
  写入逻辑。

## 5. 测试设计

### 5.1 保留的总体验收

T401–T405 仍作为 C3-2 总体验收：

| ID | 场景 | C3-2-4 重点 |
|---|---|---|
| T401 | 追加式历史/触发器 | 端到端不可变历史 |
| T402 | 新核验/新运行兼容 | 新运行追加、旧结果不重写 |
| T403 | 事务与失败记录 | 失败/部分失败/审计可查询 |
| T404 | API/DB 一致性 | 读取 API 与数据库/运行记录一致 |
| T405 | 无外部副作用 | 不改目录质量状态、C4 快照、收益序列、现有质量/核验 |

### 5.2 CLI 专项测试（已确认）

| ID | 场景 | 验收重点 |
|---|---|---|
| T432 | CLI 参数解析 | 必填参数、非法参数、帮助信息 |
| T433 | CLI 正常调用写入服务 | 成功返回运行 ID 和结果摘要 |
| T434 | 计算失败/持久化失败/审计失败 | 错误传递，审计失败不伪装成正常失败运行 |
| T435 | 不直接写表、不独立计算落库、不自动迁移 | CLI 只委托 C3-2-1 服务 |
| T436 | 重复执行 | 形成独立运行；不自动去重、不自动重试 |

### 5.3 C3-2 完整验收

- Schema 17→18 迁移成功、失败回滚、3,147 条因子收益保持；
- 只读 API T404/T405 回归；
- 当前/as-of/精确历史读取回归；
- C3-2-1/C3-2-2/C3-2-3 的 341 项基线保持通过；
- 全量回归记录和最终测试数量；
- 生产 Schema 15、3,147 条因子收益、13 个 `UNASSESSED` 无变化；
- 不触发生产迁移/重启/因子回归。

## 6. 验收标准

1. CLI 显式、单次、可审计，只委托已有写入服务；
2. 成功后可通过 C3-2-3 运行详情读取新运行；
3. 请求拒绝无运行；失败有审计或明确的 COMMIT 不确定；
4. 不自动重试、不自动去重、不做队列/后台；
5. Schema 18 未改变；生产 Schema 15 未改变；
6. T401–T405、T432–T436、迁移/回滚、历史和全量回归通过；
7. 不绕过 C3-2-2 失败/审计、不可变保护；
8. C3-2-4 验收记录、独立提交、标签和推送完成；
9. C3-3/C4/C5 未启动。

## 7. 已确认决定（2026-12-18）

1. 方案选择：B（最终验收 + 最小 CLI）；
2. CLI 自动化边界：不自动去重、不自动重试、不提供 HTTP 写路由、不使用后台调度；
3. CLI 实现位置：独立模块 `portfolio_system/factor_quality_rating_cli.py`；
4. 测试编号：T432–T436 为 CLI 专项测试，T401–T405 为 C3-2 全链路总体验收；
5. 生产边界：不执行生产迁移、不重启生产服务、不执行生产因子回归。

当前状态：验收通过；实现、测试与独立提交完成。

## 8. C3-2-4 实现结果（已验收）

- 新增独立 CLI 模块 `portfolio_system/factor_quality_rating_cli.py`：
  - 显式 `--run`；参数校验；只调用 `create_factor_quality_rating_run`；
  - 成功输出运行 ID、状态、结果数量；失败输出三类失败/审计/COMMIT 不确定字段；
  - 不直接写表、不独立计算落库、不自动迁移、不自动去重、不自动重试。
- 新增 CLI 测试 `test_factor_quality_rating_cli.py`（5 项，T432–T436）；
- 新增 C3-2 验收测试 `test_factor_quality_rating_c3_2_acceptance.py`（6 项）：
  T401–T405 全链路 + Schema18 remigration 保留评级历史；
- Schema 17→18 迁移、v18 失败回滚和 3,147 条因子收益保持由既有
  `test_factor_quality_rating_migration.py` 3 项继续覆盖；
- 最终全量回归：`portfolio_system/tests` **346 项** + 根目录 `tests` **6 项**，
  合计 **352 项通过**；
- 生产仍为 Schema 15、3,147 条因子收益、13 个 `UNASSESSED`、无评级表；
- 未修改 Schema 18、C3-1 规则或 C3-2-1/C3-2-2/C3-2-3 语义；
- 已独立提交并推送，标签 `v2.1-phase2b3c3-2-4-accepted`。C3-3、C4、C5 未启动。
