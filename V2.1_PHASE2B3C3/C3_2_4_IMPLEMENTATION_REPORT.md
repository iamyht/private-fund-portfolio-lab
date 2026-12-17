# V2.1 Phase 2B-3C-3 C3-2-4 实施报告

- **报告日期：** 2026-12-18
- **开发基线：** C3-2-3 提交 `b173906` / 标签 `v2.1-phase2b3c3-2-3-accepted`
- **设计状态：** C3-2-4 设计验收通过；编码已授权
- **实现状态：** 验收通过；实现、测试与独立提交完成
- **代码 Schema / 生产 Schema：** 18 / 15
- **提交状态：** 已独立提交、打标签并推送

## 1. 实施范围

按已冻结的选项 B（C3-2 最终验收 + 最小显式管理 CLI）实施：

1. 独立 CLI 模块；
2. T432–T436 CLI 专项测试；
3. T401–T405 C3-2 全链路验收测试；
4. 迁移/回滚保护复核；
5. C3-2 全量回归；
6. 阶段文档更新。

未修改 Schema 18、评级规则、C3-2-1 写入事务、C3-2-2 故障恢复、C3-2-3 只读语义。

## 2. 实现内容

### 2.1 独立 CLI

新增 `portfolio_system/factor_quality_rating_cli.py`：

- 入口：

```
python -m portfolio_system.factor_quality_rating_cli --run \
  --quality-run-id <id> --as-of <YYYY-MM-DD>
```

- 显式 `--run`、`--quality-run-id`、`--as-of`；
- 支持 `--rating-rule-version`、`--db`、`--rules-path`、`--json`；
- 参数/日期格式由 CLI 校验；质量运行/请求语义由 C3-2-1 服务校验；
- 只调用 `create_factor_quality_rating_run`；
- 不直接写表、不独立调用 C3-1 计算落库、不自动迁移；
- 不自动重试、不自动去重、不提供 HTTP 写路由、无后台调度；
- 成功输出运行 ID、运行状态、结果数量和摘要；
- 失败输出请求错误、三类失败类型、审计状态、COMMIT 不确定及清理错误；
- 审计失败时不输出看似正常的 FAILED 运行 ID。

### 2.2 测试

新增：

- `portfolio_system/tests/test_factor_quality_rating_cli.py`（5 项，T432–T436）；
- `portfolio_system/tests/test_factor_quality_rating_c3_2_acceptance.py`
  （6 项：T401–T405 全链路 + Schema18 remigration 保留评级历史）。

既有：

- `test_factor_quality_rating_migration.py`（3 项）继续覆盖 Schema17→18、
  v18 失败回滚、3,147 条因子收益保持；
- C3-2-1/C3-2-2/C3-2-3 的既有测试全部保持。

### 2.3 测试结果

最终全量回归：

- `portfolio_system/tests`：**346 项通过**
- 根目录 `tests`：**6 项通过**
- 合计：**352 项通过**

本次新增 **11 项**：

- CLI 专项：5 项（T432–T436）；
- C3-2 全链路验收：5 项（T401–T405）；
- Schema18 remigration 保护：1 项。

T401–T405 映射：

| ID | 验收测试 |
|---|---|
| T401 | 追加式历史与不可变保护端到端 |
| T402 | 新核验/新运行不重写旧运行 |
| T403 | 失败审计、无部分成功 |
| T404 | API/数据库端到端一致 |
| T405 | 评级写入不改变非评级数据 |

T432–T436 映射：

| ID | 验收测试 |
|---|---|
| T432 | CLI 参数解析、必填/非法参数、帮助 |
| T433 | CLI 正常调用写入服务、返回运行 ID 和结果摘要 |
| T434 | 计算失败、持久化失败、审计失败错误传递 |
| T435 | 不直接写表、不独立计算落库、不自动迁移 |
| T436 | 重复执行形成独立运行，不自动去重/重试 |

## 3. 工程边界核对

- Schema 18 未修改；
- C3-1 评级规则未修改；
- C3-2-1/C3-2-2/C3-2-3 既有语义未修改；
- 生产仍为 Schema 15；
- 生产 `factor_return_series` 3,147 行；
- 13 个因子 `quality_status` 全部 `UNASSESSED`；
- 生产无评级持久化表；
- 未执行生产迁移、生产重启、生产因子回归；
- 未修改 `portfolio_system/integrate.py` 和 `tenyuan/`；
- C3-3、C4、C5 未启动。

## 4. Git diff 摘要（已验收）

新增：

- `portfolio_system/factor_quality_rating_cli.py`
- `portfolio_system/tests/test_factor_quality_rating_cli.py`
- `portfolio_system/tests/test_factor_quality_rating_c3_2_acceptance.py`
- `V2.1_PHASE2B3C3/C3_2_4_SCOPE_REVIEW.md`
- `V2.1_PHASE2B3C3/C3_2_4_DEVELOPMENT_GUIDE.md`
- `V2.1_PHASE2B3C3/C3_2_4_IMPLEMENTATION_REPORT.md`

修改：

- `V2.1_PHASE2B3C3/spec.md`
- `V2.1_PHASE2B3C3/tasks.md`
- `V2.1_PHASE2B3C3/tests/test_design.md`
- `V2.1_PHASE2B3C3/V2.1_PHASE2B3C3_DEVELOPMENT_GUIDE.md`

不纳入：

- `portfolio_system/integrate.py`（既有未提交改动）；
- `tenyuan/`（既有未跟踪目录）。

## 5. 当前结论

- C3-2-4 已验收并独立提交、推送，标签 `v2.1-phase2b3c3-2-4-accepted`；
- C3-3、C4、C5 未启动；
- 生产仍为 Schema 15；不迁移生产。
