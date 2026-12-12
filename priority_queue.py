"""待采队列的优先级口径 —— 唯一定义处。

**2026-12-11 19:05 修正**（上一版口径错误，见下）：

用户确认为核心研究域：**量化指增 / 宏观策略 / 多策略多资产**。
上一版按「产品名称含 指数增强/指增」筛选，存在两处实质缺陷：

1. 名称口径漏掉 237 只指增产品。站点已在 `third_strategy` 字段结构化标注基准
   （中证1000指增 185 / 中证500指增 147 / 其他指增 65 / 中证2000指增 39 /
   中证A500指增 37 / 沪深300指增 35 / 红利指增 23），但其中大量产品名称不含
   "指增/指数增强"字样（如「磬晟红利低波1号」「喜岳云麓C类份额」），
   名称匹配只能识别 331 只，策略字段能识别 531 只。
2. 完全未覆盖宏观策略（283 只）与复合策略（447 只，含量化多策略 254、
   主观多策略 75）。

因此改为直接读结构化字段，不做名称猜测。

三域在名录中互不重叠（两两交集实测均为 0），并集 1,261 只：
待采 934 只，已采 327 只，其中业绩 ≥3 年 383 只。

口径一致性要求：`crawl_loop.next_pending_fund()`（决定探测的 1 只）与
`performance_history.py --order core`（决定续采的 7 只）必须用同一排序键，
否则两者错位会导致重复采集或漏采。本模块即为该唯一来源。

**2026-12-11 19:45 改为分域顺序**（用户选定方案 B）：
上一版是三域混排（核心域整体排 0，组内按成立日），结果是三个域同时推进、
同时残缺，任一域都要等到 12-14 晚才整块齐备。改为按域分块推进
**指增 → 复合 → 宏观**，则量化指增单独 1.27 天即可整块到位（12-12 夜间），
最早开工的域不必等另外两个域。

域内排序键不变：仍按成立日期升序（业绩年限从长到短），保证同一域内
先拿到历史最长、指标最可信的样本。
"""

# 域分层：指增 0 → 复合 1 → 宏观 2 → 其余 3。
# 三域两两交集实测为 0，故 WHEN 的先后顺序不影响结果；
# 指增放最前是为了防止将来 third_strategy 与 second_strategy 同时命中时语义漂移。
DOMAIN_CASE_SQL = (
    "CASE"
    " WHEN f.third_strategy LIKE '%指增%' THEN 0"
    " WHEN f.second_strategy = '复合策略' THEN 1"
    " WHEN f.second_strategy = '宏观策略' THEN 2"
    " ELSE 3 END"
)

# 兼容旧引用：核心域（三域并集）判定，仍用于统计口径。
PRIORITY_SQL = (
    "(f.third_strategy LIKE '%指增%'"
    " OR f.second_strategy IN ('宏观策略', '复合策略'))"
)

PRIORITY_LABEL = "分域顺序(量化指增→多策略多资产→宏观策略)"

# 域优先级表，供报告/统计复用，避免各处硬编码中文名。
DOMAIN_ORDER = ("量化指增", "复合策略(多策略多资产)", "宏观策略")


def domain_case(enabled: bool = True) -> str:
    """返回可嵌入 ORDER BY 首位的域分层键（空串表示不分域）。"""
    if not enabled:
        return ""
    return f" {DOMAIN_CASE_SQL},"


def build_order_sql(enabled: bool = True) -> str:
    """完整的前三层排序键：域(指增→复合→宏观→其余) → 成立日期(缺失置后) → fund_id。"""
    tail = (
        " CASE WHEN f.inception_date IS NULL"
        " OR trim(f.inception_date)='' THEN 1 ELSE 0 END,"
        " f.inception_date ASC, f.fund_id ASC"
    )
    return " ORDER BY" + domain_case(enabled) + tail
