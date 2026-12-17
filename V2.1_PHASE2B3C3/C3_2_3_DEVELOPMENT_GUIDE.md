# V2.1 Phase 2B-3C-3 C3-2-3 只读 API 开发指引（设计冻结）

- **状态：** 2026-12-18 验收通过；实现、测试与独立提交完成
- **开发基线：** C3-2-2 提交 `c3f3a6d` / 标签 `v2.1-phase2b3c3-2-2-accepted`
- **代码 Schema / 生产 Schema：** 18 / 15
- **验收记录：** [`V2.1_PHASE2B3C3_2_3_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_3_ACCEPTANCE.md)
- **阶段范围：** C3-2-3 只读 API 契约、读取服务、HTTP 路由和测试
- **编码状态：** 已验收；13 项 API 测试通过；代码已独立提交并打标签
- **上游依据：**
  - [`C3_2_0_SCHEMA18_REVIEW.md`](C3_2_0_SCHEMA18_REVIEW.md)
  - [`C3_2_2_DEVELOPMENT_GUIDE.md`](C3_2_2_DEVELOPMENT_GUIDE.md)
  - [`V2.1_PHASE2B3C3_2_2_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_2_ACCEPTANCE.md)
  - [`tasks.md`](tasks.md) 的 C3-2-3 条目
- **本版落实的三项修订：**
  1. 读取完整性使用独立 `integrity_status`，不复用 C3-1 的 QF010 原因码；
  2. 区分运行级完整性错误与单因子局部完整性错误，采用不同有效评级降级范围；
  3. as-of 查询同时按运行 `as_of_date` 和持久化时间 `generated_at` 截断，防止未来创建的评级污染历史查询。

## 1. 目标与非目标

### 1.1 目标

提供只读查询和解释能力：

1. 查询当前各因子的持久化评级；
2. 查询历史评级运行及运行状态；
3. 查询运行元数据、摘要、数量、完整性状态；
4. 查询单因子评级、原因、完整持久化证据；
5. 按 `rating_run_id` 精确还原历史结果；
6. 通过 explain 读取原始质量检查和持久化证据；
7. 查看完整性、目录漂移和只读复核结果。

### 1.2 非目标

- 不实现评级计算、质量检查、评级写入或后台任务；
- 不调用 `create_factor_quality_rating_run`、C3-1 评级计算或 `run_quality_checks`；
- 不读取当前人工核验表重建历史解释；
- 不修改 Schema 18、触发器、评级规则或质量规则；
- 不实现 C3-2-4 端到端验收、C3-3 前端、C4 快照、C5 研究准入；
- 不迁移生产库、不重启生产服务、不执行因子回归；
- 不把 `portfolio_system/integrate.py` 和 `tenyuan/` 的既有改动混入本阶段提交。

## 2. 三个必须严格分开的概念

### 2.1 stored_rating / effective_rating / run_status

| 概念 | API 字段 | 来源 | 含义 |
|---|---|---|---|
| 数据库保存的因子评级 | `stored_rating` | `factor_quality_rating_results.rating` | 审计事实；API 永不改写 |
| 完整性复核后允许展示的因子评级 | `effective_rating` | 读取时由 `stored_rating` + `integrity_status` 推导 | 供展示/调用方使用；不写回数据库 |
| 评级运行的执行状态 | `run_status` | `factor_quality_rating_runs.run_status` | `SUCCESS` / `PARTIAL` / `FAILED`，属于运行，不属于因子 |

三者不能相互替代：

- `FAILED` 不是因子评级，不得设为 `effective_rating`；
- `UNASSESSED` 是因子评级，不得设为 `run_status`；
- `effective_rating` 不得写回 `stored_rating` 或数据库；
- 读取时完整性错误不属于 QF010，也不追加 QF010 评级原因；
- API 使用显式 `stored_rating` / `effective_rating` 字段；数据库列仍为 `rating`。

### 2.2 运行状态

| `run_status` | 含义 | 结果行 |
|---|---|---|
| `SUCCESS` | 计算完成，所有应有因子都有结果；因子评级仍可为 `UNASSESSED` | 全范围结果 |
| `PARTIAL` | 至少一个因子计算异常；范围结果仍齐全，异常因子为 `UNASSESSED` | 全范围结果 |
| `FAILED` | 运行级计算/持久化失败，不产生可用因子结果 | 零结果 |

`SUCCESS` 运行中的 `UNASSESSED` 结果是合法组合。`PARTIAL` 中的 `UNASSESSED` 结果参与当前评级选择，不能因为较旧运行是 `PASS` 就回退。`FAILED` 不参与当前因子结果选择。

### 2.3 运行范围

- `quality_run.factor_code IS NULL`：`FULL`；
- `quality_run.factor_code IS NOT NULL`：`SINGLE`；
- API 通过 `quality_run_id` 只读推导 `run_scope` / `scope_factor`；不新增 Schema 列；
- 质量运行缺失时 `run_scope="UNKNOWN"`，并报告完整性错误；不得猜测范围。

### 2.4 历史证据固定事实

- `rating_reasons`、`review_evidence`、`data_digest` 和因子版本字段已随结果行持久化；
- 原始 `rating_reasons` / `review_evidence` 原样返回；读取时完整性错误不合成 QF010；
- 原始检查不复制进评级结果，explain 通过 `quality_run_id` + `factor_id` 读取；
- 历史解释只使用持久化证据；不得读取当前 `factor_quality_reviews`；
- 当前 `factor_catalog` 用于目录成员/漂移，不是历史结果存在的唯一依据。

## 3. 只读与 Schema 边界

### 3.1 连接和写入禁止

- 使用 `mode=ro` SQLite URI；
- 不执行 `INSERT`/`UPDATE`/`DELETE`/DDL，不开启写事务；
- GET 不调用 `ensure_schema`、迁移 CLI、写入服务或计算函数；
- 查询后关闭连接；
- 任何 GET 前后评级表、质量表、人工核验、目录和收益序列快照应一致。

### 3.2 Schema 可用性

- 需要 Schema 18 的评级表；打开只读连接后检查；
- 检查失败返回 HTTP 503：

```json
{
  "api_version": "v5",
  "read_only": true,
  "code": "RATING_SCHEMA_NOT_AVAILABLE",
  "error": "评级只读 API 需要 Schema 18"
}
```

- 不自动迁移；不把缺表伪装成空列表；
- 生产当前 Schema 15，只读 API 必须明确报不可用；生产迁移仍需单独授权。

### 3.3 只读复核

- 运行详情、单因子、explain 执行完整完整性复核；
- 当前评级列表执行轻量完整性摘要；
- 运行列表默认不执行完整复核，明确标记 `integrity_status=NOT_CHECKED`；
- 目录漂移是 `FACTOR_CATALOG_DRIFT` 警告，不等于历史损坏；
- 读取复核不修复、不写库、不改写历史。

## 4. 当前/历史选择语义

### 4.1 当前评级

**已冻结：** 当前评级按持久化因子结果选择：

```
ORDER BY run.as_of_date DESC, rating_run_id DESC
```

只选择实际存在的结果行：

- `SUCCESS` 参与；
- `PARTIAL` 参与，包括其中的 `UNASSESSED` 结果；
- `FAILED` 无结果，不参与，不遮蔽此前有效结果；
- 较新 `PARTIAL` 中某因子为 `UNASSESSED` 时，直接返回该 `UNASSESSED`，不得回退到旧运行的 `PASS`。

不合成无结果 `UNASSESSED` 行。当前列表只为实际持久化结果返回行，行内标记
`has_persisted_rating = true`。

较新的 `FAILED` 运行不替换因子结果，但必须在运行列表/运行详情中可见；当前评级响应携带
所选结果的 `rating_run_id`、`as_of_date`、`run_status`，不得暗示它来自最新尝试。

### 4.2 as-of 查询与持久化时间截断

请求 `as_of_date = D` 时，只有同时满足以下条件的运行才可参与：

1. `run.as_of_date <= D`；
2. 评级运行的持久化时间字段在请求历史时点及之前。

Schema 18 的运行表只有持久化时间字段 `generated_at`；本阶段使用：

```
run.generated_at < D 的次日 00:00:00（Asia/Shanghai）
```

即以请求历史日期当天结束为闭区间截断。实现必须：

- 先把 `generated_at` 解析为带时区时间；
- 以 Asia/Shanghai 的 D 当天结束为截止；
- 不能只比较 `as_of_date` 而忽略运行实际创建/持久化时间；
- 不能因为某运行的 `as_of_date` 较早，就在请求历史日期早于其实际持久化时间时返回它；
- 精确 `rating_run_id` 查询是显式历史读取，不套用 as-of 时间截断；当前（无 as-of）查询也不截断。

响应的 `selection` 必须携带：

- `as_of_date`；
- `cutoff_field = "generated_at"`；
- `cutoff_at`（Asia/Shanghai 的当天结束时间）。

测试必须包含“早 as-of、晚 generated_at”的运行被 as-of 查询排除的场景。

### 4.3 精确运行追溯

- `rating_run_id=N` 只读取指定运行，不回退、不重算、不引用当前规则；
- `rating_run_id` 与 `as_of_date` 互斥，同时提供返回 `INVALID_INPUT`；
- `rating_run_id` 必须为正整数；
- 运行不存在返回 404 `RUN_NOT_FOUND`；
- 运行存在、因子不在范围返回 404 `FACTOR_NOT_IN_RUN_SCOPE`；
- 精确运行存在且因子在范围内：
  - 有结果：200，返回运行信息和结果；
  - 无结果：200，`result=null`，运行状态/完整性保留；
  - 当前/as-of 无结果：404 `RATING_NOT_FOUND`（错误码别名见第 6.8 节）。

### 4.4 目录成员与历史因子

当前目录是可变目录，历史评级是历史事实。因子目录状态由 API 显式返回：

| `factor_catalog_status` | 含义 | 处理 |
|---|---|---|
| `ACTIVE` | 当前 `factor_catalog` 存在 | 正常 |
| `RETIRED` | 有历史评级结果，但已退出当前目录 | 历史结果仍可查；标记 `RETIRED`；完整性 `WARNING`；报告 `FACTOR_CATALOG_DRIFT`；不降级 |
| `UNKNOWN` | 当前目录不可读/不可判定 | 完整性 `INSUFFICIENT_EVIDENCE`；不伪造成员状态 |

- 当前评级列表不得静默丢弃 `RETIRED` 历史结果；由调用方决定是否展示；
- 单因子路径不以当前目录作为唯一存在依据；
- 当前目录漂移不将历史有效评级降级。

## 5. 完整性状态、降级范围和有效评级

### 5.1 独立完整性状态

读取完整性不复用 C3-1 的 QF010；使用独立 `integrity_status`：

| 状态 | 含义 | 对结果的处理 |
|---|---|---|
| `VALID` | 复核通过，无问题 | `effective_rating = stored_rating` |
| `WARNING` | 只有不阻断的警告（如目录漂移） | `effective_rating = stored_rating` |
| `ERROR` | 已确认的运行/结果完整性错误 | 受影响结果 `effective_rating = UNASSESSED` |
| `INSUFFICIENT_EVIDENCE` | 必要证据/来源缺失或不可读，无法完成复核 | 受影响结果 `effective_rating = UNASSESSED` |
| `NOT_CHECKED` | 运行列表默认未执行完整复核 | 不推断有效评级；不显示为通过 |

`NOT_CHECKED` 只用于运行列表的轻量摘要，不能解释为 `VALID`。当前评级列表、单因子、
运行详情和 explain 必须执行复核，不得返回 `NOT_CHECKED` 作为评级结果状态。

### 5.2 降级范围

**已冻结：** 分为运行级和单因子局部：

- **运行级完整性错误：** 例如运行状态/错误摘要、父子关系、结果数量、结果集合/范围、
  运行 `input_digest` 不一致等，使该运行所有结果降级；
- **单因子局部完整性错误：** 例如某结果的证据 JSON 损坏、某因子字段/评级/计数、
  该因子数据摘要或该因子目录关系问题，只降级该因子，不影响其他因子；
- 仅 `FACTOR_CATALOG_DRIFT` / 系列状态漂移等 WARNING 不降级。

实现必须使用因子级解析，不得因某个结果行 JSON 解析失败而把整个运行的所有结果都降级。
若完整复核函数只能返回整运行失败，C3-2-3 读取层必须补充逐因子解析/问题归类；
不得用“整运行失败”充当单因子局部错误的降级范围。

### 5.3 运行级与结果级状态

- 运行详情顶层 `integrity_status` 表示整个运行的完整性状态；
- 每个结果对象另有结果级 `integrity_status`，由运行级问题和该因子问题共同决定；
- `effective_rating` 使用结果级状态：`ERROR`/`INSUFFICIENT_EVIDENCE` → `UNASSESSED`；
  `VALID`/`WARNING` → `stored_rating`；
- 运行级状态和结果级状态分别返回，不互相替代；
- `run_status` 不因完整性状态变化；`effective_rating` 不写回数据库。

状态归类：

- `ERROR`：已确认的摘要不一致、结果集合/数量/范围异常、非法评级/计数/JSON、
  FAILED 有结果、SUCCESS/PARTIAL 零结果、结果与质量运行不一致、质量规则版本不一致、
  重复结果等；
- `INSUFFICIENT_EVIDENCE`：必要质量运行/检查缺失或不可读、当前目录不可读、
  复核无法完成等；
- 运行级 `ERROR` 在结果级传播到全部结果；单因子 `ERROR` 只传播到该因子。

### 5.4 完整性和有效评级的接口表达

- `stored_rating` 保留数据库值；
- `effective_rating` 仅为 API 读取派生值；
- `rating_reasons` 和 `review_evidence` 保持持久化原样，不追加读取时 QF010；
- 完整性原因通过 `integrity_status`、`integrity_summary`、`integrity` 问题列表表达；
- 不能把 `effective_rating="UNASSESSED"` 写成一个新的持久化评级；
- 运行级 `run_status` 与因子级 `effective_rating` 分列。

## 6. API 契约

### 6.1 通用约定

- API 版本：`v5`；所有成功/错误响应含 `api_version` 和 `"read_only": true`；
- 成功 200；参数错误 400；对象不存在 404；Schema/DB 不可用 503；
- 完整性异常在对象可读时返回 200 并携带完整性状态/问题，不伪装 4xx/5xx；
- 错误响应：

```json
{
  "api_version": "v5",
  "read_only": true,
  "code": "INVALID_INPUT",
  "error": "可读的错误说明"
}
```

- 列表返回确定性排序和 `total`；
- 所有响应返回 `status_semantics`，定义运行状态和有效/存储评级关系；
- 不新增独立完整性端点。

### 6.2 端点总览

| 方法 | 路径 | 用途 | 完整性复核 |
|---|---|---|---|
| GET | `/api/v5/factors/quality-ratings` | 当前因子评级列表（持久化结果） | 轻量 |
| GET | `/api/v5/factors/{factor_id}/quality-rating` | 单因子当前/as-of/精确运行 | 完整 |
| GET | `/api/v5/factors/quality-ratings/runs` | 历史运行列表 | 默认不完整复核 |
| GET | `/api/v5/factors/quality-ratings/runs/{run_id}` | 运行详情 | 完整 |
| GET | `/api/v5/factors/{factor_id}/quality-rating/explain` | 完整原因、证据和原始检查 | 完整 |

### 6.3 当前评级列表

`GET /api/v5/factors/quality-ratings`

查询参数：

- `factor_id`：可选；
- `effective_rating`：可选；按有效评级过滤；
- `as_of_date`：可选；按第 4.2 节同时按 `run.as_of_date` 和 `run.generated_at` 截断。

当前列表不分页；只返回有持久化结果的因子，不合成无结果 `UNASSESSED`。
不提供 `run_status=FAILED` 的因子行。

响应结构：

```json
{
  "api_version": "v5",
  "read_only": true,
  "selection": {
    "mode": "LATEST_FACTOR_RESULT",
    "as_of_date": null,
    "cutoff_field": "generated_at",
    "cutoff_at": null,
    "order": ["as_of_date DESC", "rating_run_id DESC"]
  },
  "filters": {
    "factor_id": null,
    "effective_rating": null,
    "as_of_date": null
  },
  "total": 1,
  "rows": [
    {
      "factor_id": "MARKET",
      "has_persisted_rating": true,
      "factor_catalog_status": "ACTIVE",
      "rating_run_id": 12,
      "as_of_date": "2026-12-17",
      "quality_run_id": 7,
      "run_status": "PARTIAL",
      "stored_rating": "PASS",
      "effective_rating": "PASS",
      "integrity_status": "VALID",
      "integrity_summary": {
        "checked": true,
        "status": "VALID",
        "integrity_ok": true,
        "catalog_drift": false,
        "issue_count": 0,
        "issue_codes": []
      },
      "run_integrity_status": "VALID",
      "rating_rule_version": "2.1.5",
      "quality_rule_version": "2.1.4",
      "generated_at": "2026-12-17T21:00:00+08:00",
      "counts": {
        "passed_checks": 17,
        "warning_checks": 2,
        "failed_checks": 1,
        "unassessed_checks": 1,
        "na_checks": 3
      }
    }
  ],
  "status_semantics": {}
}
```

说明：

- `effective_rating` 是当前列表的展示评级；`stored_rating` 保留原始值；
- `integrity_status` 是结果级状态；`run_integrity_status` 是所选运行整体状态；
- `factor_catalog_status=RETIRED` 的历史结果仍返回，状态为 `WARNING` 并带目录漂移；
- 不返回 `rating_reasons`/`review_evidence` 大对象；完整证据走单因子/explain。

### 6.4 单因子评级

`GET /api/v5/factors/{factor_id}/quality-rating`

查询参数（`rating_run_id` 与 `as_of_date` 互斥；都省略为当前）：

- `rating_run_id`：精确历史；
- `as_of_date`：按第 4.2 节 latest eligible result。

响应结构：

```json
{
  "api_version": "v5",
  "read_only": true,
  "factor_id": "MARKET",
  "selection": {
    "mode": "CURRENT",
    "rating_run_id": null,
    "as_of_date": null,
    "cutoff_field": "generated_at",
    "cutoff_at": null
  },
  "run": {
    "rating_run_id": 12,
    "as_of_date": "2026-12-17",
    "quality_run_id": 7,
    "rating_rule_version": "2.1.5",
    "quality_rule_version": "2.1.4",
    "generated_at": "2026-12-17T21:00:00+08:00",
    "input_digest": "sha256:...",
    "data_digests": {
      "MARKET": "sha256:..."
    },
    "run_status": "PARTIAL",
    "error_summary": null,
    "factor_count": 13,
    "result_count": 13,
    "run_scope": "FULL",
    "scope_factor": null
  },
  "result": {
    "factor_id": "MARKET",
    "has_persisted_rating": true,
    "factor_catalog_status": "ACTIVE",
    "quality_run_id": 7,
    "stored_rating": "PASS",
    "effective_rating": "PASS",
    "integrity_status": "VALID",
    "integrity_summary": {
      "checked": true,
      "status": "VALID",
      "integrity_ok": true,
      "catalog_drift": false,
      "issue_count": 0,
      "issue_codes": []
    },
    "passed_checks": 17,
    "warning_checks": 2,
    "failed_checks": 1,
    "unassessed_checks": 1,
    "na_checks": 3,
    "hard_failures": [],
    "evidence_gaps": [],
    "warnings": [],
    "rating_reasons": [],
    "review_evidence": [],
    "data_digest": "sha256:...",
    "factor_definition_version": "v2.1-factor-catalog-1.1",
    "construction_version": null,
    "factor_series_status": "GENERATED",
    "system_replay_available": true,
    "source_asof_evidence_complete": true
  },
  "integrity": {},
  "status_semantics": {}
}
```

说明：

- `result` 包含原始 `rating_reasons` 和 `review_evidence`，不追加读取时原因；
- `stored_rating` 与 `effective_rating` 分列；
- `integrity` 是运行完整报告，`result.integrity_status` 是结果级状态；
- 运行级/结果级降级范围按第 5.2 节；
- 因子的 `factor_catalog_status` 可 `ACTIVE`/`RETIRED`/`UNKNOWN`。

无结果：

- 当前/as-of 无结果：404 `RATING_NOT_FOUND`；不退回旧运行；
- 精确运行不存在：404 `RUN_NOT_FOUND`；
- 精确运行存在但因子不在范围：404 `FACTOR_NOT_IN_RUN_SCOPE`；
- 精确运行存在且因子在范围、无结果：200，`result=null`；
  - `FAILED`：`result_absent_reason="RUN_STATUS_FAILED"`；
  - 运行成功/部分成功但结果行缺失：`result_absent_reason="RESULT_MISSING"`，完整性报告；
- 精确运行返回 200 时，运行状态、完整性、运行范围仍完整返回。

### 6.5 运行列表

`GET /api/v5/factors/quality-ratings/runs`

查询参数：

- `limit`：默认 50，范围 1–200；
- `offset`：默认 0，最小 0；
- `run_status`：`SUCCESS`/`PARTIAL`/`FAILED`；
- `factor_id`：按质量运行范围过滤，包括零结果 `FAILED` 运行；
- `quality_run_id`；
- `as_of_from` / `as_of_to`；
- `rating_rule_version`。

排序：`rating_run_id DESC`。

响应：

```json
{
  "api_version": "v5",
  "read_only": true,
  "filters": {
    "run_status": null,
    "factor_id": null,
    "quality_run_id": null,
    "as_of_from": null,
    "as_of_to": null,
    "rating_rule_version": null
  },
  "limit": 50,
  "offset": 0,
  "total": 1,
  "has_more": false,
  "rows": [
    {
      "rating_run_id": 12,
      "as_of_date": "2026-12-17",
      "quality_run_id": 7,
      "rating_rule_version": "2.1.5",
      "quality_rule_version": "2.1.4",
      "generated_at": "2026-12-17T21:00:00+08:00",
      "run_status": "PARTIAL",
      "result_count": 13,
      "factor_count": 13,
      "error_summary": null,
      "run_scope": "FULL",
      "scope_factor": null,
      "integrity_status": "NOT_CHECKED",
      "integrity_summary": {
        "checked": false,
        "status": "NOT_CHECKED"
      }
    }
  ],
  "status_semantics": {}
}
```

- 默认不执行完整复核；`NOT_CHECKED` 不等于通过；
- 运行详情、单因子、explain 才做完整复核；
- 列表不返回 `rating_reasons`/`review_evidence`；
- `factor_count` 为运行范围预期因子数，`result_count` 为实际持久化结果数；
  `FULL` 范围的预期数使用读取时当前 `factor_catalog`（没有历史因子 manifest），
  目录变化通过完整性/目录漂移报告，不能当作历史快照；
- `has_more` 必须由总数/偏移计算，不依赖当前页是否满。

### 6.6 运行详情

`GET /api/v5/factors/quality-ratings/runs/{run_id}`

响应：

```json
{
  "api_version": "v5",
  "read_only": true,
  "run": {
    "rating_run_id": 12,
    "as_of_date": "2026-12-17",
    "quality_run_id": 7,
    "rating_rule_version": "2.1.5",
    "quality_rule_version": "2.1.4",
    "generated_at": "2026-12-17T21:00:00+08:00",
    "input_digest": "sha256:...",
    "data_digests": {
      "MARKET": "sha256:..."
    },
    "run_status": "SUCCESS",
    "error_summary": null,
    "factor_count": 13,
    "result_count": 13,
    "rating_counts": {
      "PASS": 4,
      "WARNING": 1,
      "FAIL": 3,
      "UNASSESSED": 5
    },
    "stored_rating_counts": {
      "PASS": 5,
      "WARNING": 1,
      "FAIL": 3,
      "UNASSESSED": 4
    },
    "run_scope": "FULL",
    "scope_factor": null,
    "integrity_status": "VALID",
    "integrity_summary": {
      "checked": true,
      "status": "VALID",
      "integrity_ok": true,
      "catalog_drift": false,
      "issue_count": 0,
      "issue_codes": []
    }
  },
  "result_count": 13,
  "results": [
    {
      "factor_id": "MARKET",
      "has_persisted_rating": true,
      "factor_catalog_status": "ACTIVE",
      "stored_rating": "PASS",
      "effective_rating": "PASS",
      "integrity_status": "VALID",
      "integrity_summary": {
        "checked": true,
        "status": "VALID",
        "integrity_ok": true,
        "catalog_drift": false,
        "issue_count": 0,
        "issue_codes": []
      },
      "passed_checks": 17,
      "warning_checks": 2,
      "failed_checks": 1,
      "unassessed_checks": 1,
      "na_checks": 3,
      "data_digest": "sha256:...",
      "factor_definition_version": "v2.1-factor-catalog-1.1",
      "construction_version": null,
      "factor_series_status": "GENERATED",
      "system_replay_available": true,
      "source_asof_evidence_complete": true
    }
  ],
  "integrity": {},
  "status_semantics": {}
}
```

说明：

- `rating_counts` 是有效评级计数，`stored_rating_counts` 是原始评级计数；
- `factor_count` 是运行范围预期因子数，`result_count` 是实际结果数；
- 运行表没有独立的运行级 `data_digest` 列：API 返回存储的 `input_digest` 和
  `data_digests`（逐因子持久化 `data_digest` 映射）；结果摘要中保留各结果
  `data_digest`。不新造摘要算法，不伪造运行级 `data_digest`；
- 结果不重复展开 `rating_reasons`/`review_evidence`，完整证据用单因子/explain；
- `FAILED` 结果数组为空、`result_count=0`，不补造因子结果。

### 6.7 单因子解释

`GET /api/v5/factors/{factor_id}/quality-rating/explain`

使用与单因子端点相同的 `rating_run_id` / `as_of_date` / 当前选择；额外返回原始质量检查。

响应：

```json
{
  "api_version": "v5",
  "read_only": true,
  "factor_id": "MARKET",
  "selection": {
    "mode": "CURRENT",
    "rating_run_id": null,
    "as_of_date": null,
    "cutoff_field": "generated_at",
    "cutoff_at": null
  },
  "run": {},
  "result": {},
  "explanation": {
    "quality_run": {
      "id": 7,
      "factor_code": null,
      "check_type": "FULL",
      "as_of_date": "2026-12-17",
      "rule_version": "2.1.4",
      "status": "SUCCESS",
      "total_checks": 120,
      "passed_checks": 85,
      "warning_checks": 10,
      "failed_checks": 5
    },
    "quality_run_available": true,
    "quality_checks": [],
    "quality_check_count": 24
  },
  "integrity": {},
  "status_semantics": {}
}
```

示例中的 `run`、`result` 为空对象表示与单因子端点相同结构，不是实际空响应。

- `run`/`result` 与单因子端点一致，包含完整 `rating_reasons`/`review_evidence`；
- `quality_checks` 是该 `quality_run_id` 中该因子的持久化原始检查；
- 不读取当前 `factor_quality_reviews`，不调用 `resolve_anomaly_review`；
- 不重新计算评级或质量检查；
- 父质量运行缺失时 `quality_run_available=false`、`quality_checks=[]`，保留完整性错误；
- 结果级完整性/有效评级按第 5 节；不允许用当前规则或当前核验覆盖历史。

### 6.8 错误码

| HTTP | code | 场景 |
|---|---|---|
| 400 | `INVALID_INPUT` | 参数格式、互斥参数、limit/offset、状态/过滤器非法 |
| 404 | `RUN_NOT_FOUND` | 运行不存在 |
| 404 | `RATING_NOT_FOUND` | 当前/as-of 无因子结果 |
| 404 | `FACTOR_NOT_FOUND` | 因子在当前目录和历史数据中都不存在 |
| 404 | `FACTOR_NOT_IN_RUN_SCOPE` | 精确运行存在但因子不在范围 |
| 503 | `RATING_SCHEMA_NOT_AVAILABLE` | Schema 15、评级表缺失、结构不满足 |
| 503 | `RATING_DB_UNAVAILABLE` | 数据库文件缺失或只读打开失败 |

- 当前/as-of 无结果 404；精确运行无结果 200/null（见第 6.4 节）；
- 完整性错误不返回 5xx；对象可读则 200 并给出状态/问题；
- 错误路径不触发写入、迁移、计算或后台任务。

## 7. 读取实现结构

### 7.1 模块

新增 `portfolio_system/factor_quality_rating_api.py`，只放读取服务：

- `list_current_factor_quality_ratings(...)`
- `get_factor_quality_rating(...)`
- `list_factor_quality_rating_runs(...)`
- `get_factor_quality_rating_run_detail(...)`
- `explain_factor_quality_rating(...)`
- 读取错误类型（Schema 不可用、未找到、数据库不可用等）

允许使用：

- `factor_quality_rating_store` 的只读 `get_factor_quality_rating_run`；
- C3-1 的摘要/校验 helper 和 C3-2-2 只读完整性报告；
- `factor_quality_engine.get_quality_run` 的持久化检查；
- 当前目录只读查询（用于 `factor_catalog_status` 和目录漂移）。

不得使用：

- `create_factor_quality_rating_run`、`run_quality_checks`、C3-1 评级计算；
- `resolve_anomaly_review`、当前人工核验表；
- 迁移/`ensure_schema`；
- 任何写 SQL。

### 7.2 单因子与运行级完整性

- 运行详情/单因子/explain 必须逐结果读取并解析，以支持单因子局部降级；
- 某个结果 JSON 损坏不应使用整运行的统一失败结果替代所有因子；
- 需要将完整性报告问题归类为运行级或因子级；因子级问题只影响对应结果；
- 运行级状态与结果级状态分别计算；
- 读取层不得修改 `factor_quality_rating_store` 写入语义或 C3-2-2 故障恢复语义；
  如新增只读 helper，必须保持现有 C3-2-2 行为兼容。

### 7.3 当前列表

- 按每个所选运行分组，每运行最多复核一次；
- 计算结果级和运行级 `integrity_status`；
- `effective_rating` 只读派生；
- `factor_catalog_status` 根据目录成员关系；
- 不因目录漂移丢弃历史结果；
- 不因 `FAILED` 运行回退到旧结果；当前选择只取实际结果。

### 7.4 服务端路由

在 `portfolio_system/server.py` 的 `do_GET` 增加路由，顺序必须：

1. `/api/v5/factors/quality-ratings`；
2. `/api/v5/factors/quality-ratings/runs`；
3. `/api/v5/factors/quality-ratings/runs/{run_id}`；
4. `/api/v5/factors/{factor_id}/quality-rating`；
5. `/api/v5/factors/{factor_id}/quality-rating/explain`。

不得让 `quality-ratings` 被当成 `{factor_id}`；不破坏既有 `/api/v5/factors/catalog`、
`/sources`。只增加 GET 路由，不增加写入路由。

## 8. 测试设计

### 8.1 编号与总体约束

用户已同意采用 `T419–T431`；`T404` 保留为 C3-2 总体 API/DB 一致性验收。
C3-2-4 仍负责 T401–T405 的端到端、迁移/回滚、历史隔离和全量验收。

| ID | 场景 | 验收重点 |
|---|---|---|
| T419 | 当前评级列表 | `as_of_date DESC, rating_run_id DESC`；只取持久化结果；`has_persisted_rating`；`ACTIVE`/`RETIRED` 不静默丢弃；`FAILED` 无结果 |
| T420 | 新 `FAILED` 不遮蔽旧评级 | 旧有效结果仍被当前选择；运行列表/详情显示新失败；响应的 `rating_run_id` 不被替换 |
| T421 | `PARTIAL`/`UNASSESSED` 选择 | `PARTIAL` 参与；其中 `UNASSESSED` 直接返回，不得回退旧 `PASS` |
| T422 | as-of 时间截断 | `as_of_date` 和 `generated_at` 双重截断；早 as-of、晚持久化时间的运行被排除；`cutoff_at` 正确 |
| T423 | 精确 `rating_run_id` 追溯 | 只读指定运行；不回退、不重算；运行不存在/不在范围/无结果语义 |
| T424 | 无结果 HTTP 语义 | 精确运行无结果为 200/null；当前/as-of 无结果为 404；`RATING_NOT_FOUND`/`RUN_STATUS_FAILED` 等区分 |
| T425 | 历史因子已退出目录 | `factor_catalog_status=RETIRED`；历史评级仍可查；完整性 WARNING；不降级 |
| T426 | 目录漂移 | 当前目录变化只产生 `FACTOR_CATALOG_DRIFT`，不误判历史损坏；`ACTIVE/RETIRED` 与完整性分离 |
| T427 | 完整性降级范围 | 运行级 ERROR 使全部有效评级降级；单因子局部 JSON/字段错误只降级该因子；`STORED` 保留；不写 QF010/不修改数据库 |
| T428 | 运行列表 | `rating_run_id DESC`、`limit`/`offset`/`total`/`has_more`；过滤；默认 `integrity_status=NOT_CHECKED` |
| T429 | 运行详情摘要 | 运行元数据、`factor_count`、`result_count`、`rating_counts`、`stored_rating_counts`、`input_digest`/`data_digests`、完整完整性；不展开大证据 |
| T430 | explain 历史证据 | 返回持久化 `rating_reasons`/`review_evidence` 和对应 `quality_run_id` 的原始检查；不读取当前人工核验、不重算 |
| T431 | 只读与不可用边界 | 所有 GET 不写库、不触发评级计算；Schema 15/缺表返回 503；不自动迁移；运行前后快照一致 |

### 8.2 强制断言

- GET 请求不触发评级计算；
- GET 请求不修改任何数据库记录；
- 历史解释不读取当前人工核验表；
- 原始检查来自对应 `quality_run_id`；
- Schema 15 或评级表缺失返回明确 503；
- 不自动执行 Schema 18 迁移；
- 运行状态、持久化评级、有效评级三者分别验证；
- 当前评级列表不合成无结果 `UNASSESSED`；
- 单因子局部异常不扩大为整运行所有结果降级。

### 8.3 夹具与隔离

- 使用 C3-2-1/C3-2-2 临时 Schema 18 数据库和运行夹具；
- 使用临时数据库追加人工核验/目录变化/完整性破坏；
- HTTP 测试复用现有 `ThreadingHTTPServer` 测试方式；
- 生产库、生产迁移和生产服务不参与测试。

## 9. 验收标准

1. 五个只读端点与数据库一致，覆盖当前、as-of、精确运行和运行详情；
2. `stored_rating`、`effective_rating`、`run_status` 严格分开；
3. `SUCCESS`/`PARTIAL`/`FAILED` 与因子 `PASS`/`WARNING`/`FAIL`/`UNASSESSED`
   不混淆；
4. 当前选择遵守最新持久化结果、`PARTIAL` 的 `UNASSESSED` 不回退、`FAILED` 不遮蔽；
5. as-of 查询同时按运行 `as_of_date` 和 `generated_at` 截断；
6. 完整性使用独立 `integrity_status`，不复用 QF010；运行级与单因子局部降级范围正确；
7. 历史解释只使用持久化证据和对应质量运行检查，不读取当前人工核验、不重算；
8. 目录漂移与历史损坏分开；已退出目录的历史因子仍可查询；
9. 运行列表默认 `NOT_CHECKED`，不能伪装为完整性通过；
10. Schema 15/缺表明确 503，GET 全程只读；
11. C3-2-1/C3-2-2 的 328 项基线保持通过，C3-2-3 新增 T419–T431 通过；
12. 未修改 Schema 18、评级规则、生产库；未启动 C3-2-4/C3-3/C4/C5。

## 10. 已冻结决定（2026-12-18）

用户确认以下 8 项，其中第 4 项按本次意见调整：

1. 当前评级采用最近持久化因子结果，`as_of_date DESC, rating_run_id DESC`；`FAILED`
   零结果不遮蔽旧结果；`PARTIAL` 的 `UNASSESSED` 不回退旧 `PASS`；
2. 当前列表只返回有持久化结果的因子，行内 `has_persisted_rating=true`，返回
   `factor_catalog_status`；`RETIRED` 历史结果不静默丢弃；
3. 运行详情返回轻量结果摘要；完整 `rating_reasons`/`review_evidence` 通过单因子/
   explain 获取；
4. 读取完整性使用独立 `integrity_status`（`VALID`/`WARNING`/`ERROR`/
   `INSUFFICIENT_EVIDENCE`；列表默认 `NOT_CHECKED`），不复用 QF010；运行级错误
   使全部结果降级，单因子局部错误只降级该因子；`stored_rating` 保留；
5. 精确运行查询有结果返回 200；运行存在但无结果返回 200 + `result=null`；
   运行不存在、当前/as-of 无结果返回 404；
6. 已退出当前目录的历史因子仍可查询；返回 `factor_catalog_status`；目录漂移为
   WARNING，不降级；
7. 运行列表按 `rating_run_id DESC`，使用 `limit`/`offset`/`total`/`has_more`，
   默认不做完整完整性复核并标记 `NOT_CHECKED`；
8. 不新增独立完整性端点。

额外冻结：

- 运行详情支持 `rating_run_id`、`run_status`、`as_of_date`、规则版本、质量规则版本、
  `factor_count`、`result_count`、有效/存储 `rating_counts`、`input_digest`/
  `data_digests`、`integrity_status`/`integrity_summary`；
- 读取层不写入数据库，`effective_rating` 不是数据库状态；
- as-of 查询使用持久化时间字段截断，不使用未来创建/持久化的评级运行；
- 不修改 C3-2-1 写入语义、C3-2-2 G1/G2/故障恢复语义、Schema 18 或生产库。

## 11. 阶段边界

- C3-2-3 已验收并独立提交、推送，标签 `v2.1-phase2b3c3-2-3-accepted`；
- C3-2-3 不改变 Schema 18、C3-1 评级规则、C3-2-2 G1/G2 或生产库；
- C3-2-4、C3-3、C4、C5 未启动；
- 生产 Schema 15；不自动迁移、不重启、不执行因子回归；
- `integrate.py` 和 `tenyuan/` 保持独立。

## 12. C3-2-3 实现结果（已验收）

- 新增只读服务：
  `portfolio_system/factor_quality_rating_api.py`
  - 当前评级列表、单因子（当前/as-of/精确运行）、运行列表、运行详情、explain；
  - 独立 `integrity_status`、结果级/运行级状态、`stored_rating`/`effective_rating`、
    `has_persisted_rating`、`factor_catalog_status`；
  - as-of 同时使用 `as_of_date` 与 `generated_at`（Asia/Shanghai 次日零点截断）；
  - 运行列表 `limit`/`offset`/`total`/`has_more`，默认 `NOT_CHECKED`。
- `portfolio_system/factor_quality_rating_store.py`：
  - 增加向后兼容的 `tolerate_invalid_json` 只读选项，逐结果保留 JSON 解析错误，
    支持单因子局部完整性降级；默认行为不变；
- `portfolio_system/server.py`：
  - 增加五个 GET 路由，保持既有 v5 路由和只读边界；
  - 错误统一映射 400/404/503，Schema 15 不自动迁移；
- 新增测试 `test_factor_quality_rating_api.py`（13 项，T419–T431）：
  - 覆盖当前选择、`FAILED` 不遮蔽、`PARTIAL` 不回退、as-of 截断、精确运行、
    无结果语义、目录/历史因子、完整性范围、运行列表/详情、explain、只读和 Schema 15；
- 最终全量回归：
  `portfolio_system/tests` **335 项** + 根目录 `tests` **6 项**，合计 **341 项通过**；
- 未修改 Schema 18、C3-1 规则或生产库；生产仍为 Schema 15、3,147 条因子收益、
  13 个 `UNASSESSED` 质量状态；未迁移、未重启、未执行因子回归；
- 已独立提交并推送，标签 `v2.1-phase2b3c3-2-3-accepted`。C3-2-4、C3-3、
  C4/C5 未启动。
