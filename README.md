# 私募排排网产品分类与净值采集

本项目提供两种采集方式：

1. `crawl_funds.py`：直接解析公开的 SSR 榜单页，适合小规模公开数据快照。
2. `browser_crawl.py`：使用本机可见 Chrome 按官方页面分页，采集五个私募一级
   策略的产品、分类和最新单位净值。需要登录或合格投资者认证时，由使用者在
   浏览器中手动完成。

脚本不会破解接口加密、伪造令牌、绕过验证码、登录或合格投资者认证。“认证可见”
会作为受限占位保存，不会当作 0、空值或可用净值参与计算。

## 安装

```powershell
py -3.15 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Playwright 使用系统中的 Chrome/Edge，不需要另外运行
`playwright install`。

## 公开 SSR 快照

```powershell
.\.venv\Scripts\python.exe crawl_funds.py --limit 12
.\.venv\Scripts\python.exe crawl_funds.py --delay 1.0
```

该模式只读取页面服务端渲染的 `__NUXT_DATA__`。站点每个筛选 URL 通常只渲染
第一页 50 条，因此结果覆盖的是公开榜单各筛选条件首屏的并集，不能代表接口分页
之后的全部产品。当前缓存快照得到 1,101 只私募产品。

## 浏览器全量分页

推荐先启动一个普通可见 Chrome，再由本人完成手机号/密码登录和合格投资者认证：

```powershell
.\start_chrome_cdp.ps1
.\.venv\Scripts\python.exe browser_crawl.py crawl `
  --cdp-url http://127.0.0.1:9222 --delay 2.0
```

若微信二维码没有加载，直接选择“手机登录”或“密码登录”。脚本不处理密码、短信
验证码或站点安全验证。

也可以使用 Playwright 管理的登录窗口，但部分网络环境下该窗口可能触发站点
安全验证：

```powershell
.\.venv\Scripts\python.exe browser_crawl.py login
```

浏览器关闭后会话仍保存在 `.browser-profile`。随后采集五个私募一级策略：

```powershell
.\.venv\Scripts\python.exe browser_crawl.py crawl --delay 2.0
```

首次可先验证两页：

```powershell
.\.venv\Scripts\python.exe browser_crawl.py crawl --max-pages 2 --delay 2.0
```

脚本依次访问 `smph/a0` 至 `smph/a4`，覆盖股票策略、债券策略、期货及衍生品策略、
多资产策略和组合基金。它从官方页面的分页控件翻页，只捕获页面自身已经解码并
准备展示的榜单对象。净值数字在页面中以多张抗干扰字形图片呈现，
`glyph_decoder.py` 只识别真正可见的 8px 以上数字切片，并过滤 0/1px 隐形数字，
避免前导零和虚高数量级。
如果站点返回 401、403、429、验证码或重新认证要求，脚本会立即停止并写入错误，
不会尝试规避限制。默认使用可见浏览器；`--headless` 在目标站点上更容易触发 403。

当前一次完整采集覆盖：

| 一级策略 | 产品数 |
| --- | ---: |
| 股票策略 | 3,291 |
| 多资产策略 | 837 |
| 期货及衍生品策略 | 753 |
| 债券策略 | 307 |
| 组合基金 | 178 |
| **合计** | **5,366** |

其中 5,359 只来自五个排行榜全部 110 页，另有 7 只仍被平台收录但未进入当前
排行，已通过详情页补齐。数量与访问权限会随时间变化，以运行时的
`total/pages` 为准。

若普通 Chrome 由用户手工启动，也可以接管该会话：

```powershell
.\.venv\Scripts\python.exe browser_crawl.py crawl `
  --cdp-url http://127.0.0.1:9222 --max-pages 2
```

这种方式不会加入隐藏浏览器指纹或修改反自动化参数；遇到站点安全验证时仍需由
用户手工完成，不能由采集脚本代做。

## 公司、经理与近期历史净值

榜单本身只提供公司简称，不提供基金经理。详情页可以补齐公司全称、经理和
“历史净值/分红”表中当前暴露的最近 10 条净值：

```powershell
.\.venv\Scripts\python.exe detail_crawl.py `
  --cdp-url http://127.0.0.1:9222 --limit 10 --delay 1.5
```

`detail_crawl.py` 按 `fund_id` 记录成功或失败状态，重复运行会从上次中断处继续。
`--restart` 可重新处理全部产品。输出：

- `data/private_nav_history_latest10.csv`
- 数据库表 `nav_history`
- 数据库表 `private_detail_progress`

注意：站点 `getNavData` 接口当前每只产品返回最近 10 条，不提供可发现的历史分页。
最近 10 条明细仍由 `detail_crawl.py` 获取。

## 完整历史收益曲线

产品详情页的 ECharts 走势图包含成立以来的完整披露频率累计收益曲线。
不同产品可能是日频、周频或混合频率，计算指标时必须使用各自的年化因子。
`performance_history.py` 读取浏览器中已经渲染的图表数据，并保存：

- 基金累计收益率
- 以成立日 `1.0` 为基准的复权净值指数
- 业绩基准累计收益率
- 几何超额收益
- 分红事件原始值

先验证 10 只：

```powershell
.\.venv\Scripts\python.exe performance_history.py `
  --cdp-url http://127.0.0.1:9222 --limit 10 `
  --batch-size 1 --delay 2.0
```

全量运行会逐只打开产品详情页，处理 5,366 只产品需要数小时；任务按
`private_performance_progress` 断点续跑。输出：

- `data/private_performance_history.csv.gz`
- 数据库表 `private_performance_history`
- 数据库表 `private_performance_progress`

该曲线是分红再投资口径的累计净值指数，适合计算回撤、波动率、夏普、相关性和
基准超额。它不是交易所逐日公布的单位净值明细。

当前实现优先复用页面自身的 `fundNavTrend` 请求封装，不再逐页渲染。站点可能返回
“访问频率过高”；脚本会立即停止并保留成功/失败状态。冷却后运行同一命令即可只
重试失败项和未处理项。若只想导出当前进度、不访问站点：

```powershell
.\.venv\Scripts\python.exe performance_history.py --export-only
```

## 输出

SQLite 数据库：`data/funds.db`

- `funds`：产品编号、名称、登记编号、公司、经理、一/二/三级分类等。
- `nav_snapshot`：产品的最新净值快照；`nav_is_public=1` 才是数值型净值。
- `browser_crawl_progress`：分页进度、页面报告总数和完成状态。
- `browser_capture_errors`：最近一次失败的页面与原因。

CSV：

- `data/funds_classification.csv`：公开 SSR 分类快照。
- `data/funds_nav.csv`：公开 SSR 净值快照。
- `data/browser_private_funds.csv`：数据库中的全部私募产品。
- `data/browser_private_nav.csv`：数据库中的全部私募净值快照。
- `data/browser_private_nav_numeric.csv`：只保留数值型私募净值。
- `data/private_products_nav.csv`：产品分类与最新单位净值合并宽表。
- `data/categories_full.csv`：公开基金分类树。
- `data/private_strategy_values.csv`：从实际产品记录汇总的私募策略分类值。

运行报告：

```powershell
.\.venv\Scripts\python.exe build_report.py --refresh
```

报告写入 `data/analysis_report.json`。若本机存在
`D:/mysw/公募筛选组合回测系统/app/database/fund_real.db`，脚本会额外生成公募
代码关联表；没有该数据库时不会影响私募采集。

## 验证

```powershell
.\.venv\Scripts\python.exe -m py_compile browser_crawl.py crawl_funds.py nuxt_payload.py
.\.venv\Scripts\python.exe -m unittest discover -v -s tests -t .
```

当前测试覆盖 Nuxt SSR 载荷还原、分页对象选择、私募过滤、受限净值标记、
可见字形解析、数值净值对受限占位的升级、频率年化边界和收益集中度反事实。
产品详情还会显示数据质量等级和具体触发原因；默认组合候选只纳入 A/B 级产品。

本轮最新快照为 5,366 条数值净值，日期主要为 2026-11-27；净值区间
`0.1313–28.2800`，质量审计未发现前导零、零/负净值或异常百万级数值。
最新快照和完整披露频率历史曲线分别保存；历史曲线需要运行
`performance_history.py` 分批补采。
榜单重跑后 5,359 只产品已有公司简称；公司全称、基金经理和最近 10 条净值需通过
`detail_crawl.py` 分批补齐。

## 合规与使用范围

- 请先确认站点服务条款、robots.txt 及你的数据使用场景允许该采集。
- 默认单浏览器、串行翻页，并在每页之间等待 2 秒。
- 不要将 `.browser-profile`、Cookie、账号信息或受限数据提交到代码仓库。
- 全市场商业使用、持续同步或对外分发，建议向站点申请官方数据授权，而不是扩大
  自动化采集规模。
