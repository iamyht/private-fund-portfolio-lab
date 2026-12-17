# Phase 2B-3C-3 C3-2-0 Schema 18 设计评审

- **日期：** 2026-12-17
- **阶段：** C3-2-0（Schema 18 设计、字段合同、约束与迁移方案）
- **状态：** 2026-12-17 原则性验收通过；六项冻结决策已确认；C3-2-1 已验收并独立提交；生产未迁移
- **代码基线：** C3-1 `ff311f7` / `v2.1-phase2b3c3-1-accepted`
- **设计时 Schema / C3-2-1 代码 Schema / 生产 Schema：** 17 / 18 / 15
- **目标代码 Schema：** 18（已进入 C3-2 代码与测试，不迁移生产）
- **依据：** [spec 第 12、13 节](spec.md)、[tasks 的 C3-2 清单](tasks.md)、
  C3-1 已验收的评级结果与摘要契约

本文件只冻结 C3-2-0 的设计边界。C3-2-1 之后才实现持久化服务，C3-2-3 才实现只读 API。
本文件不修改生产库、不启动服务、不执行迁移。

## 1. 设计目标与不变量

### 1.1 目标

- C3-1 的纯计算结果可被可靠保存为“一次评级运行 + 多个因子结果”；
- 评级运行与因子结果分表，一对多，所有结果可追溯到同一质量运行；
- 历史只追加、不覆盖；数据库层阻断 UPDATE/DELETE；
- 运行级字段与结果级字段的归属清晰，避免重复和不一致；
- 部分成功、整批失败、请求级拒绝三类情况行为不同；
- 计算与持久化边界可复现，失败不会留下部分成功假象；
- 存储的摘要和核验证据足以支持后续只读复核；
- Schema 18 为纯增量迁移，可从 Schema 17 升级，且有明确的回滚边界。

### 1.2 不变量

1. 一个 `factor_quality_rating_runs` 行只绑定一个真实 `factor_quality_runs.id`。
2. 一个评级运行至少对应 0 个、典型为 1 个或 13 个结果；结果通过
   `(rating_run_id, factor_id)` 唯一。
3. 结果中的 `quality_run_id` 必须等于其评级运行的 `quality_run_id`。
4. 评级运行和结果一旦提交，数据库触发器拒绝任何 UPDATE/DELETE。
5. 不存在可变的“当前评级”指针或就地重算；查询“当前”只能选择历史运行。
6. 人工核验、原始检查、raw evidence、因子收益、质量状态不因评级写入而改变。
7. `factor_catalog.quality_status` 不作为评级输入，不因评级运行改变。
8. C3-2 不迁移生产库；生产仍保持 Schema 15。

## 2. 数据模型与字段归属

```text
factor_quality_runs (id)
        │ 1
        │ N
factor_quality_rating_runs (rating_run_id, quality_run_id, as_of_date,
                            rating_rule_version, quality_rule_version,
                            generated_at, input_digest, run_status,
                            error_summary)
        │ 1
        │ N
factor_quality_rating_results (rating_run_id, factor_id, quality_run_id,
                               rating, 五类计数, JSON 证据/原因,
                               data_digest, 版本/历史证据字段)
        │ N
        │ 1
factor_catalog (factor_code)
```

### 2.1 运行级与结果级职责

运行级字段只存于 `factor_quality_rating_runs`，不重复复制到每条结果：

| 用户要求的证据 | 存储位置 |
|---|---|
| `quality_run_id` | `factor_quality_rating_runs.quality_run_id`；结果中按冻结规格保留一份，并用组合外键约束一致 |
| `factor_id` | `factor_quality_rating_results.factor_id` |
| `as_of_date` | `factor_quality_rating_runs.as_of_date` |
| `rating_rule_version` | `factor_quality_rating_runs.rating_rule_version` |
| `quality_rule_version` | `factor_quality_rating_runs.quality_rule_version` |
| `generated_at` | `factor_quality_rating_runs.generated_at` |
| `input_digest` | `factor_quality_rating_runs.input_digest` |
| `data_digest` | `factor_quality_rating_results.data_digest` |
| `rating_status`（因子评级） | `factor_quality_rating_results.rating`（冻结规格字段名为 `rating`） |
| `rating_reasons` | `factor_quality_rating_results.rating_reasons_json` |
| 五类检查计数 | `factor_quality_rating_results.passed_checks` 等五列 |
| `system_replay_available` | `factor_quality_rating_results.system_replay_available` |
| `source_asof_evidence_complete` | `factor_quality_rating_results.source_asof_evidence_complete` |
| `review_evidence_json` | `factor_quality_rating_results.review_evidence_json` |
| 因子定义/构建版本 | `factor_quality_rating_results.factor_definition_version`、`construction_version` |

结果查询通过 `rating_run_id` 连接运行表取得 as-of、规则版本、generated_at 和运行摘要；
不把运行级字段复制到结果表，避免两处版本不一致。

### 2.2 追加字段：`factor_series_status`

C3-1 已验收实现的实际 `data_digest` 输入包含 `factor_series_status`（见
`portfolio_system/factor_quality_rating.py` 的 `_factor_data_digest`）。该字段不在
C3-0 原始 §12.2 字段清单中，但为了后续按 C3-1 相同算法复核摘要，必须按评级时值保存。

本设计建议在 `factor_quality_rating_results` 增加：

```text
factor_series_status TEXT
```

其在评级写入事务中从 `factor_catalog.series_status` 读取并按原值保存。若不保存，将来
`factor_catalog.series_status` 变化后，历史评级摘要将无法在不依赖当前可变目录的情况下复核。

## 3. C3-1 摘要/证据契约对齐

### 3.1 已核对的 C3-1 输入

当前 C3-1 实现的逐因子 `data_digest` 输入为：

- `factor_id`、`as_of_date`、`quality_run_id`；
- `quality_rule_version`、`rating_rule_version`；
- `factor_definition_version`、`construction_version`、`factor_series_status`；
- 该因子的原始检查行（`factor_quality_checks`，不含检查内部 ID / created_at，且排除运行时路径）；
- 本次评级采用的完整 `review_evidence` 列表。

运行级 `input_digest` 输入为：

- `as_of_date`、`quality_run_id`、`quality_rule_version`、`rating_rule_version`；
- 按 `factor_id` 排序的逐因子 `data_digest` 列表。

### 3.2 持久化必须遵守的摘要规则

1. `review_evidence_json` 必须保存 C3-1 结果中的**完整** `review_evidence` 列表，
   包括 PENDING/默认待核验/UNCLASSIFIED、无效或未采用核验的解析结果，而不是只筛选
   `QF005` 的 8 个有效字段。该列表是 `data_digest` 的输入，裁剪后摘要将无法复算。
2. 不把原始 `factor_quality_checks` 复制进评级结果表。原始检查通过 `quality_run_id` +
   `factor_id` 从质量运行读取；评级结果只保存本次评级使用的核验证据、规则结果和摘要。
   C3-2 不修改或删除原始检查、raw_evidence 和人工核验记录。
3. 不新增 `checks_json` 快照。API 解释层需要展示原始检查时，只读读取质量运行检查记录，
   不使用当前规则重新写入评级结果。
4. 历史复核时，`data_digest` 的核验证据部分使用已保存的 `review_evidence_json`，
   **不能重新查询当前人工核验表**。这样新追加的核验记录不会让旧评级在读取时失效；
   新核验只能产生新的评级运行。
5. 保存前与读取/解释时均不修改已保存行；校验失败只是“拒绝/不返回 PASS”，
   不能通过 UPDATE 修正历史评级。
6. `data_digest` / `input_digest` 继续排除 `generated_at`、检查内部 ID/created_at、
   临时数据库路径；这些规则已由 C3-1 的 T357/T361/T328 覆盖。

### 3.3 单因子质量运行

C3-0 spec 允许单因子质量运行用于明确的单因子评级。为使这类评级也能持久化，
C3-2 单因子运行沿用与批量相同的 `input_digest` 公式，只是
`factor_data_digests_sorted` 只有一个元素；C3-1 的单因子公开 API 当前不返回
`input_digest`，C3-2-1 必须在保存路径用相同 canonical JSON / SHA-256 规则生成。
实现不得另造一套摘要算法。

## 4. Schema 18 DDL（已冻结并进入 C3-2-1 代码；生产未执行）

以下 DDL 在临时内存库做过语法与触发器验证，并已由 C3-2-1 写入
`portfolio_system/migrations.py`；生产不执行。

### 4.1 `factor_quality_rating_runs`

```sql
CREATE TABLE IF NOT EXISTS factor_quality_rating_runs(
  rating_run_id INTEGER PRIMARY KEY AUTOINCREMENT,
  as_of_date TEXT NOT NULL
    CHECK(length(as_of_date)=10 AND date(as_of_date)=as_of_date),
  quality_run_id INTEGER NOT NULL CHECK(quality_run_id>0),
  rating_rule_version TEXT NOT NULL CHECK(length(trim(rating_rule_version))>0),
  quality_rule_version TEXT NOT NULL CHECK(length(trim(quality_rule_version))>0),
  generated_at TEXT NOT NULL CHECK(length(trim(generated_at))>0),
  input_digest TEXT NOT NULL
    CHECK(
      length(input_digest)=71
      AND substr(input_digest,1,7)='sha256:'
      AND substr(input_digest,8) NOT GLOB '*[^0-9a-f]*'
    ),
  run_status TEXT NOT NULL
    CHECK(run_status IN ('SUCCESS','PARTIAL','FAILED')),
  error_summary TEXT,
  CHECK(
    (run_status='SUCCESS' AND error_summary IS NULL)
    OR (
      run_status IN ('PARTIAL','FAILED')
      AND error_summary IS NOT NULL
      AND length(trim(error_summary))>0
    )
  ),
  UNIQUE(rating_run_id, quality_run_id),
  FOREIGN KEY(quality_run_id) REFERENCES factor_quality_runs(id)
);
```

设计说明：

- `run_status` 只在运行写入时确定，没有 `RUNNING` 持久态；
- `SUCCESS` 不携带错误摘要；`PARTIAL`/`FAILED` 必须有非空错误摘要；
- `error_summary` 对 `FAILED` 的缺失值由 C3-2 持久化服务在写入前规范化；
- `UNIQUE(rating_run_id, quality_run_id)` 是结果表组合外键的父键约束；
- `input_digest` 必须为 `sha256:<64 位小写十六进制>`。

### 4.2 `factor_quality_rating_results`

```sql
CREATE TABLE IF NOT EXISTS factor_quality_rating_results(
  rating_run_id INTEGER NOT NULL,
  factor_id TEXT NOT NULL CHECK(length(trim(factor_id))>0),
  quality_run_id INTEGER NOT NULL CHECK(quality_run_id>0),
  rating TEXT NOT NULL
    CHECK(rating IN ('PASS','WARNING','FAIL','UNASSESSED')),
  passed_checks INTEGER NOT NULL DEFAULT 0 CHECK(passed_checks>=0),
  warning_checks INTEGER NOT NULL DEFAULT 0 CHECK(warning_checks>=0),
  failed_checks INTEGER NOT NULL DEFAULT 0 CHECK(failed_checks>=0),
  unassessed_checks INTEGER NOT NULL DEFAULT 0 CHECK(unassessed_checks>=0),
  na_checks INTEGER NOT NULL DEFAULT 0 CHECK(na_checks>=0),
  hard_failures_json TEXT NOT NULL DEFAULT '[]'
    CHECK(json_valid(hard_failures_json) AND json_type(hard_failures_json)='array'),
  evidence_gaps_json TEXT NOT NULL DEFAULT '[]'
    CHECK(json_valid(evidence_gaps_json) AND json_type(evidence_gaps_json)='array'),
  warnings_json TEXT NOT NULL DEFAULT '[]'
    CHECK(json_valid(warnings_json) AND json_type(warnings_json)='array'),
  rating_reasons_json TEXT NOT NULL DEFAULT '[]'
    CHECK(json_valid(rating_reasons_json) AND json_type(rating_reasons_json)='array'),
  review_evidence_json TEXT NOT NULL DEFAULT '[]'
    CHECK(json_valid(review_evidence_json) AND json_type(review_evidence_json)='array'),
  data_digest TEXT NOT NULL
    CHECK(
      length(data_digest)=71
      AND substr(data_digest,1,7)='sha256:'
      AND substr(data_digest,8) NOT GLOB '*[^0-9a-f]*'
    ),
  factor_definition_version TEXT
    CHECK(factor_definition_version IS NULL
          OR length(trim(factor_definition_version))>0),
  construction_version TEXT
    CHECK(construction_version IS NULL
          OR length(trim(construction_version))>0),
  factor_series_status TEXT
    CHECK(factor_series_status IS NULL
          OR length(trim(factor_series_status))>0),
  system_replay_available INTEGER
    CHECK(system_replay_available IN (0,1)),
  source_asof_evidence_complete INTEGER
    CHECK(source_asof_evidence_complete IN (0,1)),
  PRIMARY KEY(rating_run_id, factor_id),
  FOREIGN KEY(rating_run_id, quality_run_id)
    REFERENCES factor_quality_rating_runs(rating_run_id, quality_run_id),
  FOREIGN KEY(quality_run_id) REFERENCES factor_quality_runs(id),
  FOREIGN KEY(factor_id) REFERENCES factor_catalog(factor_code)
);
```

设计说明：

- 主键为 `(rating_run_id, factor_id)`；一次运行中每个因子只能有一行；
- `quality_run_id` 同时通过组合外键与父运行一致，并直接受质量运行外键约束；
- `rating` / 五类计数 / 证据数组在 DB 层做基本约束，规则语义仍由 C3-1 引擎负责；
- 五个 JSON 数组均校验为合法数组；
- 两个历史证据字段用可空 `INTEGER(0/1)` 保存 `true/false/null`，保持独立，不合并；
- `factor_definition_version`、`construction_version` 缺失时可为 NULL，仍保留
  C3-1 的 `UNASSESSED/QF010` 事实；
- `factor_series_status` 是 C3-2 为摘要复核新增的字段。

### 4.3 不可变触发器与跨表保护

```sql
CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_runs_no_update
BEFORE UPDATE ON factor_quality_rating_runs
BEGIN
  SELECT RAISE(ABORT, 'factor_quality_rating_runs is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_runs_no_delete
BEFORE DELETE ON factor_quality_rating_runs
BEGIN
  SELECT RAISE(ABORT, 'factor_quality_rating_runs is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_no_update
BEFORE UPDATE ON factor_quality_rating_results
BEGIN
  SELECT RAISE(ABORT, 'factor_quality_rating_results is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_no_delete
BEFORE DELETE ON factor_quality_rating_results
BEGIN
  SELECT RAISE(ABORT, 'factor_quality_rating_results is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_runs_quality_version
BEFORE INSERT ON factor_quality_rating_runs
WHEN NOT EXISTS (
  SELECT 1 FROM factor_quality_runs
  WHERE id=NEW.quality_run_id
    AND rule_version=NEW.quality_rule_version
)
BEGIN
  SELECT RAISE(ABORT, 'quality_rule_version must match factor_quality_runs.rule_version');
END;

CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_parent
BEFORE INSERT ON factor_quality_rating_results
WHEN NOT EXISTS (
  SELECT 1 FROM factor_quality_rating_runs
  WHERE rating_run_id=NEW.rating_run_id
    AND quality_run_id=NEW.quality_run_id
)
BEGIN
  SELECT RAISE(ABORT, 'result must match parent run and quality run');
END;

CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_failed_run_guard
BEFORE INSERT ON factor_quality_rating_results
WHEN (
  SELECT run_status FROM factor_quality_rating_runs
  WHERE rating_run_id=NEW.rating_run_id
)='FAILED'
BEGIN
  SELECT RAISE(ABORT, 'FAILED rating run cannot have result rows');
END;

CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_factor_scope
BEFORE INSERT ON factor_quality_rating_results
WHEN (
  SELECT factor_code FROM factor_quality_runs
  WHERE id=NEW.quality_run_id
) IS NOT NULL
AND (
  SELECT factor_code FROM factor_quality_runs
  WHERE id=NEW.quality_run_id
) <> NEW.factor_id
BEGIN
  SELECT RAISE(ABORT, 'factor does not match single-factor quality run scope');
END;

CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_runs_no_replace
BEFORE INSERT ON factor_quality_rating_runs
WHEN EXISTS (
  SELECT 1 FROM factor_quality_rating_runs
  WHERE rating_run_id=NEW.rating_run_id
)
BEGIN
  SELECT RAISE(ABORT, 'factor_quality_rating_runs cannot replace an existing run');
END;

CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_no_replace
BEFORE INSERT ON factor_quality_rating_results
WHEN EXISTS (
  SELECT 1 FROM factor_quality_rating_results
  WHERE rating_run_id=NEW.rating_run_id
    AND factor_id=NEW.factor_id
)
BEGIN
  SELECT RAISE(ABORT, 'factor_quality_rating_results cannot replace an existing result');
END;
```

说明：

- 前四个触发器是无条件 UPDATE/DELETE 阻断，不依赖 Python 代码或连接参数；
- 运行插入时校验质量规则版本与质量运行一致；
- 结果插入时校验父运行/质量运行一致、FAILED 运行无结果、单因子质量运行只能写入其因子；
- 两张表的 `INSERT OR REPLACE` 由 BEFORE INSERT 重复键保护阻断。SQLite 的 REPLACE
  冲突解决在递归触发器关闭时可能绕过 DELETE 触发器；不能只依赖 UPDATE/DELETE 触发器；
- 组合外键与父运行触发器同时存在，外键 `PRAGMA foreign_keys=ON` 仍是写服务的要求；
- 不修改 `factor_quality_runs`、`factor_quality_checks`、`factor_quality_anomaly_reviews` 的触发器或数据。

### 4.4 索引与查询支持

```sql
CREATE INDEX IF NOT EXISTS idx_fqrr_asof
  ON factor_quality_rating_runs(as_of_date, rating_run_id DESC);
CREATE INDEX IF NOT EXISTS idx_fqrr_quality_run
  ON factor_quality_rating_runs(quality_run_id, rating_run_id DESC);
CREATE INDEX IF NOT EXISTS idx_fqrr_generated
  ON factor_quality_rating_runs(generated_at, rating_run_id DESC);
CREATE INDEX IF NOT EXISTS idx_fqrr_status
  ON factor_quality_rating_runs(run_status, rating_run_id DESC);
CREATE INDEX IF NOT EXISTS idx_fqres_factor_run
  ON factor_quality_rating_results(factor_id, rating_run_id DESC);
CREATE INDEX IF NOT EXISTS idx_fqres_quality_run_factor
  ON factor_quality_rating_results(quality_run_id, factor_id);
```

索引对应的后续读取模式：

- 因子当前/历史列表：按 `factor_id` 找结果，再按运行的 `as_of_date` 和 `rating_run_id`
  排序；
- 运行列表：按生成时间或运行 ID 查；
- 单次运行详情：由运行主键与结果主键直接读取；
- 按质量运行追溯：由 `quality_run_id` 找评级运行和结果；
- 解释端点：通过 `quality_run_id` 读取原始检查，通过结果主键读取已保存评级。

“当前评级”的最终排序语义在 C3-2-3 冻结；建议按
`as_of_date DESC, rating_run_id DESC` 取最近一次评级，而不是依赖可变的目录状态。

### 4.5 C3-2-1 数据库约束验收标准（2026-12-17 追加）

1. **组合外键必须真实生效**：结果表的
   `(rating_run_id, quality_run_id)` 必须引用父运行，并由数据库外键及父键触发器共同拒绝
   不一致组合；不得只在 Python 服务层校验。测试必须直接执行 SQL 验证拒绝。
2. **`FAILED` 运行必须零结果**：计算级失败和持久化失败后写入的独立 `FAILED` 审计运行
   均满足 `FAILED => result_count = 0`；数据库触发器阻止向 `FAILED` 运行插入结果。
3. **`SUCCESS` 与 `PARTIAL` 的结果完整性**：
   - `SUCCESS` 必须有一份覆盖质量运行范围的完整结果集；
   - `PARTIAL` 必须保留整个范围的完整结果集，包括单因子计算异常因子的 `UNASSESSED` 回退结果；
   - 任何单因子失败不得静默丢弃该因子。
   SQLite 没有 commit-time 延迟断言；精确集合基数由唯一写入服务在插入前校验并用专项测试
   保证，数据库层同时保证结果主键、因子外键、范围触发器和 `FAILED` 零结果约束。测试必须
   明确区分“数据库结构约束”和“写入服务集合完整性”，不能只测其一。
4. **不可变约束覆盖两张表并覆盖间接修改路径**：
   - `factor_quality_rating_runs` 和 `factor_quality_rating_results` 的 UPDATE/DELETE
     均由数据库触发器阻断；
   - `INSERT OR REPLACE` 不得绕过保护，必须由重复键 BEFORE INSERT 触发器阻断；
   - 外键无 `ON DELETE CASCADE` 路径；在外键开启时，删除被引用的质量运行/因子必须被拒绝；
   - 测试覆盖 UPDATE、DELETE、REPLACE、外键删除和级联/间接路径。

## 5. 写入粒度、状态与失败恢复

### 5.1 持久化运行的因子范围

建议冻结为“运行范围等于所绑定的质量运行范围”：

- 质量运行 `factor_code IS NULL`：全目录运行，使用 C3-1
  `calculate_all_factor_quality_ratings`，运行包含 `factor_catalog` 全部 13 个因子结果
  （无序列/无检查因子为 `UNASSESSED`）；
- 质量运行 `factor_code IS NOT NULL`：单因子运行，只计算并保存该因子，使用 C3-1
  单因子入口；运行只含 1 个结果；
- 多因子质量运行不允许持久化“任意单因子切片”；单因子是质量运行范围，不是调用方任意裁剪；
- C3-1 中从多因子质量运行对一个因子做纯计算的能力仍可保留为只读计算能力，但 C3-2 的
  评级运行范围由质量运行确定；
- `rating_run` 不额外设置 `rating_scope` 列；运行范围由所绑定的质量运行和结果集合确定。

每个成功触发的管理操作都生成一个新的 `rating_run_id`。不设置基于 `input_digest` 的
唯一约束，也不做隐式去重；相同输入重复触发会形成多条独立运行记录。若以后需要幂等键，
需要单独提出 schema 变更，不能在 C3-2-1 中暗中加入。

### 5.2 写入事务边界

管理触发路径不得通过 GET 隐式执行。建议 C3-2-1 提供显式管理服务（CLI 或受控后台任务），
C3-2-3 的 HTTP API 保持只读。

推荐写入序列：

1. 用专用可写连接打开数据库，设置 `PRAGMA foreign_keys=ON`、`PRAGMA busy_timeout`；
2. `BEGIN IMMEDIATE`，先取得写锁；在写事务内读取目标质量运行的范围和规则版本，
   请求级范围错误直接拒绝；
3. 在写锁内执行评级计算；
4. 按质量运行范围调用已验收的 C3-1 纯计算入口（批量或单因子）；
5. 校验运行级一致性、结果集合完整性、JSON 字段、五类计数、两个独立证据字段和状态；
6. 按 C3-1 相同算法复核 `data_digest` / `input_digest`；不通过则不写入成功结果；
7. 在同一事务插入运行行（最终 `run_status`、`error_summary`）及所有结果行；
8. 提交，一次性对外可见；
9. 任何异常均回滚；不得留下部分结果。

在评级计算前取得 `BEGIN IMMEDIATE` 的原因：

- 新人工核验、新质量检查或目录状态变化不能在计算与落库之间插入；
- C3-1 入口会打开只读连接；SQLite 在持有 RESERVED 写锁时允许只读读取，
  此时没有其他写事务能够提交；
- 运行与结果的输入快照与实际写入保持一致。

需要由 C3-2-2 的测试验证“持有写锁时 C3-1 只读计算可完成且输入不漂移”。

### 5.3 运行状态语义

| 状态 | 定义 | 结果行 | 是否持久化 |
|---|---|---|---|
| `SUCCESS` | 有效请求计算完成，所有应有因子结果产生；因子评级仍可为 PASS/WARNING/FAIL/UNASSESSED | 全量应有结果 | 是 |
| `PARTIAL` | 批量计算中至少一个因子计算异常；全量结果仍保存，异常因子为 `UNASSESSED` 回退结果 | 全部因子结果（含异常因子回退行） | 是 |
| `FAILED` | 有效请求的运行级计算/完整性阶段失败，未产生可用因子结果 | 零结果 | 是 |
| 请求级拒绝 | 质量运行不存在、范围/批量约束错误、规则版本请求错误等输入完整性违规 | 无运行 | 否 |

`SUCCESS` 是计算/操作状态，不等同于因子评级为 `PASS`。对因子级的 `FAIL`/`UNASSESSED`
不能通过运行状态改写。

### 5.4 失败处理
本节按 2026-12-17 验收意见修订，第 5 项为有条件通过。

1. **请求级失败**：C3-1 的 `RatingRequestError`（例如缺失质量运行、因子/质量运行错配、
   批量使用单因子运行、高于已登记版本的未来质量规则版本等）直接拒绝，不写运行或结果。
2. **单因子计算异常（批量内）**：C3-1 已返回该因子的 `UNASSESSED` 回退结果和
   `run_status=PARTIAL`；C3-2 保存整个运行及全部结果，不丢弃其他已成功结果。
   这是运行结果状态 `PARTIAL`，不是运行级失败，也不是独立持久化失败审计。
3. **运行级计算失败**：有效请求在计算阶段无法形成结果集时，保存 `FAILED` 运行、零结果、
   非空 `error_summary`。其失败类型为 `RATING_COMPUTATION_FAILED`。
4. **正常持久化**：有效的 `SUCCESS` / `PARTIAL` 运行及其全部结果必须在**同一个事务**中
   提交；任一结果插入失败，整个主事务回滚，不得留下部分成功的正式运行或部分结果。
5. **持久化失败后的独立审计**：主事务回滚后，允许开启**独立事务**，尝试写入一个
   `FAILED` 运行审计记录，零结果。该记录必须把失败标识为持久化阶段，而不是计算阶段。
   只有当运行级元数据和 `input_digest` 已确定时才能形成该审计；请求级失败不写审计。
6. **审计写入也可能失败**：如果主事务回滚后数据库连接失效、磁盘不可写、数据库不可用或
   审计插入本身受约束拒绝，独立事务可能失败。不得伪称已经形成持久化审计记录；必须向
   调用方返回明确的 `RATING_AUDIT_PERSISTENCE_FAILED` 状态，并保留原始持久化错误和审计
   写入错误的可追踪信息。此时不得存在由本次请求产生的正式运行或结果。
7. **独立审计的边界**：审计事务只写 `FAILED` 运行行，零结果；它不违反“正常运行时
   运行与结果同事务”，也不能补写任何成功结果。审计状态和错误摘要必须可见。

故障类型（不得混淆）：

| 失败类型 | 故障层次 | 持久化行 | 调用方结果 |
|---|---|---|---|
| `RATING_COMPUTATION_FAILED` | 评级计算阶段 | 允许一个零结果 `FAILED` 运行；不产生成功结果 | 明确失败，带失败类型和运行 ID（如有） |
| `RATING_PERSISTENCE_FAILED` | 主持久化事务 | 主事务回滚；独立事务可形成一个零结果 `FAILED` 审计运行 | 明确失败；带回滚结果和审计运行 ID（若审计成功） |
| `RATING_AUDIT_PERSISTENCE_FAILED` | 独立失败审计写入 | 本次请求不得留下正式运行/结果；审计行未形成 | 明确失败；同时保留主持久化错误和审计写入错误 |

实现上应通过显式异常/错误对象暴露 `failure_type`，并把相同类型写入对应失败运行的
`error_summary`（例如以类型名为前缀）；不新增未冻结的 schema 列。调用方不能把
`RATING_PERSISTENCE_FAILED` 误报为计算失败，也不能把审计写入失败伪称为已持久化。

### 5.5 新核验/新运行/旧历史

- 每次新评级运行绑定一个质量运行；新人工核验、新质量检查运行、新规则版本只追加
  新评级运行；
- 旧评级运行/结果不因任何新记录而 UPDATE、DELETE 或回算覆盖；
- 历史查询只读取已保存的运行、结果、核验证据和原始检查；
- 读取/解释复核使用已保存的 `review_evidence_json`，不重新解析当前核验表来使旧行失效；
- 若读取复核发现摘要不一致，只能报告完整性失败或返回非 PASS 的拒绝结果，不得改写历史。

## 6. Schema 18 迁移方案

### 6.1 代码与迁移入口

- C3-2 代码基线：Schema 18；生产库仍保持 Schema 15；
- 沿用 `portfolio_system/migrations.py` 的版本化增量迁移入口，不另建 ORM；
- 将 `CURRENT_SCHEMA_VERSION` 提升为 18，并在 v17 之后追加 v18 的增量 DDL；
- v18 迁移记录写入 `schema_version` 和 `migration_log`，`PRAGMA user_version` 最后设置；
- 迁移只新建次级评级表、索引、触发器，不改动既有表结构或数据。

### 6.2 原子性与幂等性

- v18 的表、索引、触发器、版本记录和 `user_version` 更新必须在一个事务中完成；
  任一步失败则回滚，不能留下半套 Schema 18；
- 重复执行 `ensure_schema` 必须幂等：对象使用 `IF NOT EXISTS`，版本记录按版本去重；
- 对 Schema 17 到 18 的升级路径进行测试；对 Schema 15 直接到 18 的路径也应在
  临时副本测试；
- C3-2-4 需要调整当前硬编码 `CURRENT_SCHEMA_VERSION == 17` 的测试，并在迁移测试中
  同时删除/恢复 v18 对象与版本行。

### 6.3 迁移前备份与校验

迁移前（独立环境、服务停止或可控维护窗口）：

1. 备份数据库文件，确保 WAL/SHM 已合并或一并保存；
2. `PRAGMA integrity_check`；
3. 记录 `PRAGMA user_version`、`MAX(schema_version)`、是否已存在评级表；
4. 记录 `factor_quality_runs`、`factor_quality_checks`、
   `factor_quality_anomaly_reviews`、`factor_quality_snapshots`、
   `factor_return_series`、`factor_catalog` 的行数；
5. 记录 `factor_catalog.quality_status` 分布和 `PRAGMA foreign_key_check` 结果；
6. 确认 SQLite 支持迁移所需的 JSON 函数（本设计 DDL 使用 `json_valid`/`json_type`）；
7. 如果已经有评级表但版本号未到 18，或存在未知的更高版本，停止迁移并人工处理。

### 6.4 迁移后校验

1. `schema_version` 最大版本为 18，`PRAGMA user_version` 为 18；
2. 两张评级表、全部索引和触发器存在；
3. 所有既有业务表行数与迁移前一致，既有因子/质量/核验数据未被改写；
4. 评级表初始为空（迁移本身不生成评级）；
5. `PRAGMA integrity_check` 和 `PRAGMA foreign_key_check` 无新增异常；
6. `factor_catalog.quality_status`、C4 快照、因子收益序列未被迁移改动。

### 6.5 回滚策略

- **迁移失败**：事务回滚，保留 Schema 17 及既有数据；记录失败原因，不允许带着半套 v18 对象运行。
- **迁移成功后、尚无评级数据**：可提供显式的 `rollback v18` 管理操作，仅在
  `factor_quality_rating_runs`/`factor_quality_rating_results` 均为 0 行时：
  删除两表（自动删除索引和触发器）、删除 v18 的 `schema_version`/`migration_log`
  记录、将 `user_version` 恢复为 17。
- **一旦存在任何评级运行或结果**：禁止破坏性回滚。评级历史是审计数据，不能用删除
  两表来“回滚代码”。应用回退时必须保留 Schema 18 表；回退流程必须避免旧代码的
  `ensure_schema` 将 `PRAGMA user_version` 降回 17。
- C3-2 不在生产执行上述迁移或回滚；迁移只在临时副本和测试中使用。

## 7. C3-2-1 之后的实现边界

- C3-2-1 已实现写入服务、范围判定、事务、保存前摘要校验和失败分类，已验收并独立提交；
- C3-2-2：在 C3-2-1 已实现的触发器/事务/失败审计基础上，继续故障恢复专项加固、
  不可变完整性测试和边界场景；不重复实现已验收触发器；
- C3-2-3：只读 API，包括当前/历史、运行详情、解释和读取时摘要复核；
- C3-2-4：迁移/回滚测试、历史隔离、全量回归和验收；
- C3-3 才做前端展示；C4 快照、C5 研究准入、因子回归和产品评分不启动。

## 8. 已冻结决策

2026-12-17 用户原则性验收通过以下六项，第 5 项按第 5.4 节的故障边界执行：

1. 新增 `factor_series_status`，保证 `data_digest` 历史可复核。
2. 持久化范围等于质量运行范围：多因子质量运行保存 13 个结果，单因子质量运行保存 1 个结果。
3. 保存完整 `review_evidence_json`，不单独保存 `checks_json`；原始检查仍由质量运行记录提供。
4. 不按 `input_digest` 去重；每次管理触发均形成独立历史运行。
5. 持久化事务失败后允许独立写入 `FAILED` 审计，但有条件：
   - 正常运行及全部结果同事务提交；
   - 任一结果插入失败，主事务完全回滚，不留部分成功；
   - 主事务回滚后才允许独立 FAILED 审计；
   - 审计记录必须标识持久化阶段失败，而不是计算阶段失败；
   - 审计写入失败不得伪称已形成审计，也不能保证数据库整体不可用时一定能写入；
   - 失败类型至少区分 `RATING_COMPUTATION_FAILED`、`RATING_PERSISTENCE_FAILED`、
     `RATING_AUDIT_PERSISTENCE_FAILED`。
6. 数据库/API 使用 `rating`（与 C3-0/C3-1 命名一致），`rating_status` 是同一语义的外部称呼。

此外，第 4.5 节的四项数据库约束与间接修改路径验证作为 C3-2-1 验收标准；第 5.4 节的
故障类型分层作为失败恢复验收标准。

## 9. C3-2-1 专项测试

C3-2-1 必须覆盖以下专项测试（并保留原有 T301–T368 全量回归）：

1. 同一 `input_digest` 连续执行两次，产生两次独立运行；
2. 13 因子批次中单因子计算异常，必须保存 13 条结果，异常因子为 `UNASSESSED`，运行 `PARTIAL`；
3. 任一结果插入失败，主事务完全回滚，不产生部分成功；
4. 主事务失败后，独立 `FAILED` 审计写入成功路径覆盖；
5. 主事务失败且独立审计写入也失败路径覆盖，返回
   `RATING_AUDIT_PERSISTENCE_FAILED`，且没有伪称审计记录；
6. 父运行与子结果的 `quality_run_id` 不一致，数据库拒绝；
7. 评级运行/结果写入后，UPDATE、DELETE、`INSERT OR REPLACE` 及外键级联/间接路径不能绕过保护；
8. 旧评级读取不依赖当前人工核验表状态；
9. Schema 17→18 迁移前后，既有 3,147 条因子收益数据及其摘要保持一致；
10. 单因子质量运行只写 1 条结果，多因子质量运行按范围写全；`FAILED` 运行零结果。

C3-2-1 最终以 16 项测试覆盖上述场景、保存前摘要不一致、v18 迁移失败回滚，以及
C3 连接 `foreign_keys` 和 Schema 18 结构清单/幂等；全量回归 306 项通过，
生产仍为 Schema 15。提交收尾三项核对与验收记录见
[`V2.1_PHASE2B3C3_2_1_ACCEPTANCE.md`](../V2.1_PHASE2B3C3_2_1_ACCEPTANCE.md)。
