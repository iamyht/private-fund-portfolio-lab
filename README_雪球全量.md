# 雪球私募全量采集结果

## 核心突破

此前认为全站搜索每个私募分组固定 3 条、无法翻页。实测发现：

```text
GET /query/v3/search/all.json
  ?tabId=10
  &q=<关键词>
  &page=<页码>
  &count=30
  &sortId=COMPOSITE
```

`page` 参数稳定生效，每页返回 3 条私募产品。连续翻页直到空页或连续重复页，即可从合法登录会话中枚举公开可搜索的私募目录，无需脱加固壳、绕过 SSL pinning 或穷举产品代码。

搜索词覆盖 `0-9`、`A-H`、`号`、`基金`、`投资` 及策略/管理人词。最终搜索并集 983 只；与原库掌握但名称模式外无法搜索到的产品合并后，去重产品池如下。

## 最终覆盖

| 指标 | 数值 |
|---|---:|
| 唯一私募产品 | 1,017 |
| 有净值序列 | 992 |
| 无净值序列 | 25 |
| 净值明细 | 199,333 |
| 回撤明细 | 199,333 |
| 日期区间 | 2016-07-13 ~ 2026-12-04 |
| 重复产品码 | 0 |
| 重复净值主键 | 0 |
| 复权净值缺失/≤0 | 0 |
| 单位净值缺失 | 0 |
| `meta` 条数不符 | 0 |
| 策略缺失 | 2 |
| 管理人公司缺失 | 0 |

25 只无序列产品中，7 只接口明确返回“无净值序列”；其余 18 只主要是新成立、B/C 类无独立序列或公开接口返回空列表。

## 分类分布

| 策略 | 产品数 |
|---|---:|
| 量化股多 | 287 |
| 主观股多 | 247 |
| CTA | 108 |
| 宏观策略 | 96 |
| 多资产/多策略 | 80 |
| 股票对冲 | 64 |
| CTA+ | 35 |
| 纯债 | 22 |
| 可转债 | 21 |
| 套利策略 | 19 |
| 股票策略 | 15 |
| 固收+ | 14 |
| 海外市场 | 4 |
| 组合基金 | 2 |
| 复合策略 | 2 |
| 未分类 | 1 |

## 方法

1. 在已登录 Chrome 会话中用全站搜索分页枚举产品码。
2. 用 `fund_basic_info` 批量回填可对比产品的基础要素。
3. 对比接口判失效的产品改用 `overview_information` 回填策略、经理、风险、成立日。
4. 用 `fund_archives` 补齐管理人公司。
5. 用 `income_information`、`draw_down_information`、`derivative_index` 批量补净值、回撤和指标。
6. 归一大小写重复产品码，合并子表并做主键、数值和覆盖校验。

## 产物

- `data/xq_private_full.db`：完整 SQLite 库
- `data/雪球私募_产品清单_全量.csv`：1,017 只产品
- `data/雪球私募_净值明细_全量.csv`：199,333 条净值
- `data/雪球私募_全量汇总.xlsx`：覆盖统计、产品概况、策略业绩
- `data/xueqiu_search_pages.json`：搜索分页原始断点与产品元数据

## 脚本

```powershell
# 产品池构建
C:\Python315\python.exe .\xueqiu_full_pipeline.py build

# 基础要素、详情、公司档案
C:\Python315\python.exe .\xueqiu_full_pipeline.py enrich
C:\Python315\python.exe .\xueqiu_full_pipeline.py overview
C:\Python315\python.exe .\xueqiu_full_pipeline.py archives

# 净值、回撤、指标
C:\Python315\python.exe .\xueqiu_full_pipeline.py nav

# 规范化、校验、导出
C:\Python315\python.exe .\xueqiu_full_pipeline.py normalize
C:\Python315\python.exe .\xueqiu_full_pipeline.py verify
C:\Python315\python.exe .\xueqiu_full_pipeline.py export
```

分页爬虫为 `xueqiu_search_paginate.py`，每页默认间隔 0.6-0.7 秒，并保存断点。
