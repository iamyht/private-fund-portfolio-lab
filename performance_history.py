"""Capture complete disclosed-frequency performance curves for private funds.

The product page renders an ECharts line chart containing the complete history
from inception. Its dataset is already present in the logged-in browser:
date columns plus cumulative return rows for the fund, benchmark and excess.
This script reads that rendered chart and stores a rebased NAV index.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from browser_crawl import check_response, find_browser
from nuxt_payload import extract_funds, parse_html
from priority_queue import build_order_sql

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB_PATH = DATA / "funds.db"
CDP_DEFAULT = "http://127.0.0.1:9222"


class NoPerformanceData(RuntimeError):
    """Raised when the product page explicitly states performance is unavailable."""


class ProductNotFound(RuntimeError):
    """Raised when the product page returns HTTP 404 / 「找不到该基金产品」.

    2026-12-15 20:38 复盘修正（原 19:40 认定「404=已下架终态空样本」误判）：
      - 登录态访问 HF00009F2E 等在采队列产品返回 404「找不到该基金产品」，
        但匿名访问同一 URL 返回 HTTP 200 且标题为真实产品名；
      - 连 12-10 已成功采集的 HF0000C9AC 也出现登录态 404 / 匿名 200。
    说明 404 是账号/会话层的访问限制（软性受限），不是产品下架。
    因此 404 不再写入 empty（会永久误标正常产品），只记为 failed 保持待采；
    当单轮出现 REPEATED_404_LIMIT 次 404 时提前停轮并输出报警标记，
    由 crawl_loop 停止循环、等待人工核验账号状态。
    """


# 单轮（probe 1 + follow 7）累计出现 3 次 404 即视为 repeated-404，提前停轮报警。
REPEATED_404_LIMIT = 3


class AccessBlocked(RuntimeError):
    """Raised when the site requests rate-limit cooldown or account verification."""


def first_visible_text(page, markers: tuple[str, ...]) -> str | None:
    for marker in markers:
        locator = page.get_by_text(marker, exact=False).filter(visible=True)
        if locator.count():
            return marker
    return None


def history_tab_has_no_data(page) -> bool:
    tab = page.get_by_text("历史净值/分红", exact=True).filter(visible=True)
    if not tab.count():
        return False
    try:
        tab.first.click()
        page.wait_for_timeout(900)
        body = page.locator("body").inner_text(timeout=5000)
    except Exception:
        return False
    start = body.find("历史净值\n")
    if start < 0:
        return False
    section = body[start:start + 900]
    has_date = bool(re.search(r"\d{4}-\d{2}-\d{2}", section))
    return "暂无数据" in section and not has_date


def stamp() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS private_performance_history (
        fund_id TEXT, data_date TEXT, cumulative_return_pct REAL,
        nav_index_rebased REAL, benchmark_name TEXT,
        benchmark_return_pct REAL, excess_return_pct REAL,
        dividend_raw TEXT, split_raw TEXT, reward_raw TEXT,
        source_url TEXT, captured_at TEXT,
        PRIMARY KEY (fund_id, data_date))"""
    )
    existing = {
        row[1]
        for row in conn.execute("PRAGMA table_info(private_performance_history)")
    }
    for column in ("split_raw", "reward_raw"):
        if column not in existing:
            conn.execute(
                f'ALTER TABLE private_performance_history ADD COLUMN "{column}" TEXT'
            )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS private_performance_progress (
        fund_id TEXT PRIMARY KEY, status TEXT, rows INTEGER,
        first_date TEXT, last_date TEXT, error TEXT, captured_at TEXT)"""
    )
    conn.commit()


def fetch_performance_api(page, fund_id: str, timeout_ms: int) -> dict:
    page.set_default_timeout(timeout_ms)
    return page.evaluate(
        """async fundId => {
          const candidates = performance.getEntriesByType('resource')
            .map(entry => entry.name)
            .filter(url => /\\/UMTaN5w9\\.js(?:\\?|$)/.test(url));
          candidates.push('/_nuxt3/7ef7fab8/UMTaN5w9.js');
          let api = null;
          for (const url of candidates) {
            try {
              api = await import(url);
              if (api.u && api.bx) break;
            } catch (_) {}
          }
          if (!api || !api.u || !api.bx) {
            throw new Error('站点请求模块未加载');
          }
          const response = await api.u('/sun/chart/fundNavTrend', {
            method: 'GET',
            requireUserid: true,
            encryptKey: api.bx().value,
            encryptData: {
              fund_id: fundId,
              id: fundId,
              compare_id: 'IN00000008',
              nav_flag: 1,
              period: '',
              start_date: '',
              end_date: '',
              raise_type: null,
              compare_mode: 1,
              is_dynamic: 1
            }
          });
          return response.data;
        }""",
        fund_id,
    )


def fetch_performance_batch(
    page,
    fund_ids: list[str],
    timeout_ms: int,
) -> list[dict]:
    page.set_default_timeout(timeout_ms)
    return page.evaluate(
        """async fundIds => {
          const candidates = performance.getEntriesByType('resource')
            .map(entry => entry.name)
            .filter(url => /\\/UMTaN5w9\\.js(?:\\?|$)/.test(url));
          candidates.push('/_nuxt3/7ef7fab8/UMTaN5w9.js');
          let api = null;
          for (const url of candidates) {
            try {
              api = await import(url);
              if (api.u && api.bx) break;
            } catch (_) {}
          }
          if (!api || !api.u || !api.bx) {
            throw new Error('站点请求模块未加载');
          }
          const key = api.bx().value;
          return Promise.all(fundIds.map(async fundId => {
            try {
              const response = await api.u('/sun/chart/fundNavTrend', {
                method: 'GET',
                requireUserid: true,
                encryptKey: key,
                encryptData: {
                  fund_id: fundId,
                  id: fundId,
                  compare_id: 'IN00000008',
                  nav_flag: 1,
                  period: '',
                  start_date: '',
                  end_date: '',
                  raise_type: null,
                  compare_mode: 1,
                  is_dynamic: 1
                }
              });
              return {fund_id: fundId, ok: true, payload: response.data};
            } catch (error) {
              return {
                fund_id: fundId,
                ok: false,
                error: String(error?.message || error)
              };
            }
          }));
        }""",
        fund_ids,
    )


def update_product_details(conn: sqlite3.Connection, page, fund_id: str) -> None:
    records = extract_funds(parse_html(page.content()))
    record = next(
        (row for row in records if str(row.get("fund_id", "")) == fund_id),
        {},
    )
    if not record:
        return
    conn.execute(
        """UPDATE funds SET
             company_name=COALESCE(NULLIF(?,''),company_name),
             manager_name=COALESCE(NULLIF(?,''),manager_name)
           WHERE fund_id=?""",
        (
            record.get("trust_name") or record.get("advisor_name") or "",
            record.get("managers_name") or "",
            fund_id,
        ),
    )


def read_chart_dataset(page, timeout_ms: int) -> dict:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        result = page.evaluate(
            """async () => {
              const candidates = performance.getEntriesByType('resource')
                .map(entry => entry.name)
                .filter(url => /\\/(?:DtPQT98k|7_-pxHRM)\\.js(?:\\?|$)/.test(url));
              candidates.push('/_nuxt3/7ef7fab8/DtPQT98k.js');
              const loaded = [];
              for (const url of candidates) {
                try {
                  const module = await import(url);
                  if (module && typeof module.k === 'function') loaded.push(module);
                } catch (_) {}
              }
              if (!loaded.length) {
                return {error: 'ECharts module not found'};
              }
              const doms = [...document.querySelectorAll('[_echarts_instance_]')];
              for (const dom of doms) {
                let chart = null;
                for (const echarts of loaded) {
                  try {
                    chart = echarts.k(dom);
                    if (chart && typeof chart.getOption === 'function') break;
                  } catch (_) {
                    chart = null;
                  }
                }
                if (!chart) continue;
                const option = chart.getOption();
                for (const dataset of option.dataset || []) {
                  const source = dataset.source;
                  if (!Array.isArray(source) || source.length < 3) continue;
                  if (!Array.isArray(source[0]) || source[0].length < 10) continue;
                  if (typeof source[0][1] !== 'string'
                      || !/^\\d{4}-\\d{2}-\\d{2}$/.test(source[0][1])) continue;
                  const rowNames = source.map(row => String(row[0] || ''));
                  if (!rowNames.some(name => name.includes('超额收益'))) continue;
                  if (rowNames.some(name => name.includes('回撤'))) continue;
                  return {source};
                }
              }
              return null;
            }"""
        )
        if isinstance(result, dict):
            if result.get("error"):
                raise RuntimeError(result["error"])
            if result.get("source"):
                return result
        page.wait_for_timeout(300)
    raise TimeoutError("等待完整历史收益曲线超时")


def chart_dataset_payload(source: list[list], fund_id: str) -> dict:
    if not source or len(source) < 3:
        raise RuntimeError("完整历史收益曲线没有可解析数据")
    dates = [str(value) for value in source[0][1:]]
    rows = {
        str(row[0]): row[1:]
        for row in source[1:]
        if isinstance(row, list) and row
    }
    fund_name = str(source[1][0])
    fund_returns = list(source[1][1:])
    benchmark_name = str(source[2][0])
    benchmark_returns = list(source[2][1:])
    excess_returns = next(
        (list(values) for name, values in rows.items() if "超额收益" in name),
        [],
    )
    dividends = next(
        (list(values) for name, values in rows.items() if "分红" in name),
        [],
    )
    splits = next(
        (list(values) for name, values in rows.items() if "拆分" in name),
        [],
    )
    rewards = next(
        (list(values) for name, values in rows.items() if "业绩报酬" in name),
        [],
    )
    benchmark_id = "__chart_benchmark__"
    return {
        "categories": dates,
        "data": {
            fund_id: {
                "ret": fund_returns,
                "bonus": dividends,
                "split": splits,
                "reward": rewards,
                "name": fund_name,
            },
            benchmark_id: benchmark_returns,
            "compare": excess_returns,
        },
        "default_benchmark": {
            "id": benchmark_id,
            "name": benchmark_name,
        },
    }


def fetch_performance_chart(page, fund_id: str, timeout_ms: int) -> dict:
    response = page.goto(
        f"https://dc.simuwang.com/product/{fund_id}.html",
        wait_until="domcontentloaded",
        timeout=max(timeout_ms, 15000),
    )
    if response is not None and response.status in (404, 410):
        raise ProductNotFound(f"HTTP {response.status} 产品页不存在")
    page.wait_for_timeout(1200)
    access_markers = (
        "访问频率过高",
        "账户安全验证",
        "异常浏览行为",
    )
    access_marker = first_visible_text(page, access_markers)
    if access_marker:
        raise AccessBlocked(access_marker)
    # 「此区间无两个以上净值数据，无法绘制曲线」是 2026-12-13 发现的第三种无数据形态：
    # 产品页所有净值字段均为 "--"，ECharts 因数据不足不绘制，此前未列入判据，
    # 导致 read_chart_dataset 空等到 45 秒超时并记为 failed，从而每轮被反复重试
    # （HF0000D9G2 连续两轮 failed，白占每轮 8 只额度中的 1 只）。
    # 注意：「找不到该基金产品」是 404 错误页文案，不是"无公开业绩"，
    # 必须归入 ProductNotFound，禁止写入 empty（2026-12-15 误判教训）。
    markers = ("不予展示基金过往业绩", "此区间无两个以上净值数据", "找不到该基金产品")
    marker = first_visible_text(page, markers)
    if marker:
        if marker == "找不到该基金产品":
            raise ProductNotFound(f"页面提示「{marker}」")
        raise NoPerformanceData(marker)
    try:
        dataset = read_chart_dataset(page, timeout_ms)
    except TimeoutError:
        marker = first_visible_text(page, markers)
        if marker:
            if marker == "找不到该基金产品":
                raise ProductNotFound(f"页面提示「{marker}」")
            raise NoPerformanceData(marker)
        if history_tab_has_no_data(page):
            raise NoPerformanceData("历史净值表暂无数据")
        raise
    return chart_dataset_payload(dataset["source"], fund_id)


def normalize_api_payload(payload: dict, fund_id: str, url: str) -> list[dict]:
    dates = [str(value) for value in payload.get("categories", [])]
    data = payload.get("data", {})
    fund_data = data.get(fund_id) or {}
    fund_returns = fund_data.get("ret") or []
    benchmark = payload.get("default_benchmark") or {}
    benchmark_id = str(benchmark.get("id") or "")
    benchmark_name = str(benchmark.get("name") or "")
    benchmark_returns = data.get(benchmark_id) or []
    excess_returns = data.get("compare") or []
    dividends = fund_data.get("bonus") or []
    splits = fund_data.get("split") or []
    rewards = fund_data.get("reward") or []
    captured_at = stamp()
    result = []
    for index, date in enumerate(dates):
        fund_value = fund_returns[index] if index < len(fund_returns) else None
        try:
            fund_value = float(fund_value) if fund_value is not None else None
        except (TypeError, ValueError):
            fund_value = None
        if fund_value is None:
            continue
        benchmark_value = (
            benchmark_returns[index] if index < len(benchmark_returns) else None
        )
        try:
            benchmark_value = (
                float(benchmark_value) if benchmark_value is not None else None
            )
        except (TypeError, ValueError):
            benchmark_value = None
        excess_value = (
            excess_returns[index] if index < len(excess_returns) else None
        )
        try:
            excess_value = float(excess_value) if excess_value is not None else None
        except (TypeError, ValueError):
            excess_value = None
        dividend_value = dividends[index] if index < len(dividends) else None
        split_value = splits[index] if index < len(splits) else None
        reward_value = rewards[index] if index < len(rewards) else None
        result.append(
            {
                "fund_id": fund_id,
                "data_date": date,
                "cumulative_return_pct": fund_value,
                "nav_index_rebased": (
                    1.0 + fund_value / 100.0
                    if fund_value is not None else None
                ),
                "benchmark_name": benchmark_name,
                "benchmark_return_pct": benchmark_value,
                "excess_return_pct": excess_value,
                "dividend_raw": (
                    "" if dividend_value is None else str(dividend_value)
                ),
                "split_raw": "" if split_value is None else str(split_value),
                "reward_raw": "" if reward_value is None else str(reward_value),
                "source_url": url,
                "captured_at": captured_at,
            }
        )
    return result


def save_performance_payload(
    conn: sqlite3.Connection,
    fund_id: str,
    payload: dict,
) -> int:
    url = f"https://dc.simuwang.com/product/{fund_id}.html"
    rows = normalize_api_payload(payload, fund_id, url)
    if not rows:
        raise RuntimeError("完整历史收益曲线没有可解析数据")
    conn.executemany(
        # 必须显式写列名，不能用 VALUES(...) 的位置绑定。
        # 2026-12-11 19:35 发现的事故：split_raw / reward_raw 原本是后期用
        # ALTER TABLE ADD COLUMN 补上的，SQLite 把新列追加在末尾，物理列序变成
        #   ..., dividend_raw, source_url, captured_at, split_raw, reward_raw
        # 而位置绑定按建表语句里的逻辑顺序写，导致 4 列整体错位：
        #   写进 split_raw 的是 URL、写进 reward_raw 的是时间戳，
        #   而 source_url / captured_at 反而收到原 split/reward 值（多为空）。
        # 后果：溯源字段丢失、分红/拆分原始值串位。已入库 1,044,464 行受影响，
        # 但因分析库只取 fund_id / data_date / nav_index_rebased（位于前 7 位，
        # 未错位），指标计算未被污染。
        """INSERT INTO private_performance_history
        (fund_id, data_date, cumulative_return_pct, nav_index_rebased,
         benchmark_name, benchmark_return_pct, excess_return_pct,
         dividend_raw, split_raw, reward_raw, source_url, captured_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(fund_id,data_date) DO UPDATE SET
            cumulative_return_pct=excluded.cumulative_return_pct,
            nav_index_rebased=excluded.nav_index_rebased,
            benchmark_name=excluded.benchmark_name,
            benchmark_return_pct=excluded.benchmark_return_pct,
            excess_return_pct=excluded.excess_return_pct,
            dividend_raw=excluded.dividend_raw,
            split_raw=excluded.split_raw,
            reward_raw=excluded.reward_raw,
            source_url=excluded.source_url,
            captured_at=excluded.captured_at""",
        [
            tuple(
                row[key]
                for key in (
                    "fund_id", "data_date", "cumulative_return_pct",
                    "nav_index_rebased", "benchmark_name",
                    "benchmark_return_pct", "excess_return_pct",
                    "dividend_raw", "split_raw", "reward_raw",
                    "source_url", "captured_at",
                )
            )
            for row in rows
        ],
    )
    conn.execute(
        """INSERT INTO private_performance_progress
        VALUES (?,?,?,?,?,?,?) ON CONFLICT(fund_id) DO UPDATE SET
            status=excluded.status, rows=excluded.rows,
            first_date=excluded.first_date, last_date=excluded.last_date,
            error=excluded.error, captured_at=excluded.captured_at""",
        (
            fund_id,
            "success",
            len(rows),
            rows[0]["data_date"],
            rows[-1]["data_date"],
            "",
            stamp(),
        ),
    )
    conn.commit()
    return len(rows)


def save_empty_payload(conn: sqlite3.Connection, fund_id: str, reason: str = "") -> None:
    conn.execute(
        """INSERT INTO private_performance_progress
        VALUES (?,?,?,?,?,?,?) ON CONFLICT(fund_id) DO UPDATE SET
            status=excluded.status, rows=0,
            first_date='', last_date='', error=excluded.error,
            captured_at=excluded.captured_at""",
        (
            fund_id,
            "empty",
            0,
            "",
            "",
            reason or "完整历史收益曲线为空列表",
            stamp(),
        ),
    )
    conn.commit()


def crawl_one(page, conn: sqlite3.Connection, fund_id: str, timeout_ms: int) -> int:
    payload = fetch_performance_api(page, fund_id, timeout_ms)
    return save_performance_payload(conn, fund_id, payload)


def export_history(conn: sqlite3.Connection) -> int:
    columns = [
        "fund_id", "data_date", "cumulative_return_pct", "nav_index_rebased",
        "benchmark_name", "benchmark_return_pct", "excess_return_pct",
        "dividend_raw", "split_raw", "reward_raw", "source_url", "captured_at",
    ]
    query = f"SELECT {','.join(columns)} FROM private_performance_history ORDER BY fund_id, data_date"
    count = 0
    with gzip.open(
        DATA / "private_performance_history.csv.gz",
        "wt",
        encoding="utf-8-sig",
        newline="",
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for row in conn.execute(query):
            writer.writerow(row)
            count += 1
    return count


def main() -> int:
    parser = argparse.ArgumentParser(
        description="采集私募产品成立以来的完整披露频率历史收益曲线"
    )
    parser.add_argument("--cdp-url", default=CDP_DEFAULT)
    parser.add_argument("--browser")
    parser.add_argument("--profile", default=str(ROOT / ".browser-profile"))
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--fund-id", help="只处理指定产品编号")
    parser.add_argument(
        "--batch-size",
        type=int,
        default=1,
        help="并发请求数；遇到频率限制时保持 1",
    )
    parser.add_argument("--delay", type=float, default=2.0)
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--restart", action="store_true")
    parser.add_argument(
        "--chart-mode",
        action="store_true",
        help="逐只打开产品页并读取已渲染的完整图表数据",
    )
    parser.add_argument(
        "--order",
        choices=("fund_id", "inception", "core"),
        default="fund_id",
        help=(
            "待采产品的取用顺序：fund_id=按编号字典序（默认，兼容旧行为）；"
            "inception=按成立日期从早到晚，优先采集历史最长的产品；"
            "core=按研究域分块推进（量化指增→多策略多资产→宏观策略，"
            "口径定义见 priority_queue.py），域内按成立日期从早到晚，"
            "三域采完后自动落回 inception 顺序"
        ),
    )
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="只导出数据库并汇总进度，不发起网络请求",
    )
    args = parser.parse_args()

    from playwright.sync_api import sync_playwright

    conn = sqlite3.connect(Path(args.db).expanduser().resolve())
    ensure_tables(conn)
    sql = """SELECT f.fund_id FROM funds f
             LEFT JOIN private_performance_progress p ON p.fund_id=f.fund_id
             WHERE f.fund_type='私募'
               AND (? OR p.status IS NULL OR p.status='failed')"""
    params: list = [1 if args.restart else 0]
    if args.fund_id:
        sql += " AND f.fund_id=?"
        params.append(args.fund_id)
    if args.order == "inception":
        # 成立越早，可核算的历史越长；缺日期的排最后，fund_id 兜底保证稳定
        sql += (" ORDER BY CASE WHEN f.inception_date IS NULL"
                " OR trim(f.inception_date)='' THEN 1 ELSE 0 END,"
                " f.inception_date, f.fund_id")
    elif args.order == "core":
        # 分域推进：排序键唯一来源是 priority_queue.py，与 crawl_loop 共用，
        # 避免探测（1 只）与续采（7 只）两处口径漂移导致重复采集。
        sql += build_order_sql(True)
    else:
        sql += " ORDER BY f.fund_id"
    if args.limit:
        sql += f" LIMIT {args.limit}"
    fund_ids = (
        [] if args.export_only
        else [row[0] for row in conn.execute(sql, params)]
    )
    print(f"待处理 {len(fund_ids)} 只产品")

    ok = failed = empty = 0
    not_found_total = 0
    repeated_404 = False
    if not args.export_only:
        with sync_playwright() as pw:
            if args.cdp_url:
                remote = pw.chromium.connect_over_cdp(args.cdp_url)
                context = remote.contexts[0]
                page = next(
                    (item for item in context.pages if "simuwang.com" in item.url),
                    context.new_page(),
                )
            else:
                context = pw.chromium.launch_persistent_context(
                    user_data_dir=str(Path(args.profile).expanduser().resolve()),
                    executable_path=str(find_browser(args.browser)),
                    headless=False,
                )
                page = context.pages[0] if context.pages else context.new_page()

            batch_size = max(1, args.batch_size)
            for start in range(0, len(fund_ids), batch_size):
                batch = fund_ids[start:start + batch_size]
                if args.chart_mode:
                    results = []
                    for fund_id in batch:
                        try:
                            results.append(
                                {
                                    "fund_id": fund_id,
                                    "ok": True,
                                    "payload": fetch_performance_chart(
                                        page, fund_id, args.timeout * 1000
                                    ),
                                }
                            )
                        except Exception as exc:
                            results.append(
                                {
                                    "fund_id": fund_id,
                                    "empty": isinstance(exc, NoPerformanceData),
                                    "not_found": isinstance(exc, ProductNotFound),
                                    "ok": False,
                                    "error": f"{type(exc).__name__}: {exc}",
                                }
                            )
                else:
                    try:
                        results = fetch_performance_batch(
                            page, batch, args.timeout * 1000
                        )
                    except Exception as exc:
                        results = [
                            {
                                "fund_id": fund_id,
                                "ok": False,
                                "error": f"{type(exc).__name__}: {exc}",
                            }
                            for fund_id in batch
                        ]
                stop = False
                for offset, result in enumerate(results, start + 1):
                    fund_id = result["fund_id"]
                    try:
                        if result.get("empty"):
                            save_empty_payload(conn, fund_id)
                            empty += 1
                            print(
                                f"  [{offset}/{len(fund_ids)}] {fund_id}: "
                                f"页面明确无公开历史业绩"
                            )
                            continue
                        if not result.get("ok"):
                            raise RuntimeError(result.get("error") or "接口失败")
                        if isinstance(result["payload"], list) and not result["payload"]:
                            save_empty_payload(conn, fund_id)
                            empty += 1
                            print(f"  [{offset}/{len(fund_ids)}] {fund_id}: 无完整历史曲线")
                            continue
                        count = save_performance_payload(
                            conn, fund_id, result["payload"]
                        )
                        ok += 1
                        print(
                            f"  [{offset}/{len(fund_ids)}] {fund_id}: "
                            f"{count} dates"
                        )
                    except Exception as exc:
                        failed += 1
                        conn.rollback()
                        conn.execute(
                            """INSERT INTO private_performance_progress
                            VALUES (?,?,?,?,?,?,?) ON CONFLICT(fund_id) DO UPDATE SET
                                status=excluded.status, rows=0, error=excluded.error,
                                captured_at=excluded.captured_at""",
                            (fund_id, "failed", 0, "", "", str(exc)[:500], stamp()),
                        )
                        conn.commit()
                        print(f"  [{offset}/{len(fund_ids)}] {fund_id}: {exc}")
                        if (
                            "ProductNotFound" in str(exc)
                            or "找不到该基金产品" in str(exc)
                        ):
                            not_found_total += 1
                            if not_found_total >= REPEATED_404_LIMIT:
                                repeated_404 = True
                                stop = True
                                print(
                                    "ALERT: 本轮累计 "
                                    f"{not_found_total} 只产品页返回 HTTP 404"
                                    "（找不到该基金产品），疑似账号访问受限；"
                                    "已提前停轮且不写入空样本，等待人工核验"
                                )
                        if any(
                            token in str(exc)
                            for token in (
                                "403",
                                "429",
                                "登录",
                                "访问频率过高",
                                "账户安全验证",
                                "异常浏览行为",
                            )
                        ):
                            stop = True
                if stop:
                    break
                page.wait_for_timeout(int(max(0.5, args.delay) * 1000))

    total = export_history(conn)
    progress = conn.execute(
        """SELECT COUNT(*), SUM(status='success'), SUM(status='failed'),
                         SUM(status='empty')
           FROM private_performance_progress"""
    ).fetchone()
    private_total = conn.execute(
        "SELECT COUNT(*) FROM funds WHERE fund_type='私募'"
    ).fetchone()[0]
    report = {
        "finished_at": stamp(),
        "processed": ok + failed + empty,
        "success": ok,
        "failed": failed,
        "empty": empty,
        "not_found": not_found_total,
        "repeated_404": repeated_404,
        "total_success": progress[1] or 0,
        "total_failed": progress[2] or 0,
        "total_empty": progress[3] or 0,
        "pending": max(
            0,
            private_total - (progress[1] or 0) - (progress[3] or 0),
        ),
        "history_rows": total,
        "scope": "complete disclosure-frequency cumulative-return curve exposed by ECharts",
    }
    (DATA / "performance_history_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    conn.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
