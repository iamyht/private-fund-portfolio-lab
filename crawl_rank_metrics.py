"""从私募排行列表页采集收益与风险指标（不需要详情页、不需要合格投资者认证）。

背景：详情页受站点风控限制（连续访问约 30-70 只即弹「账户安全验证」），
且只暴露最近 10 条净值，覆盖窗口中位仅 49 天。而**排行列表页**的 SSR 数据
与翻页回包里本来就有完整的区间收益指标（ret_1m … ret_incep_a）、风险等级、
公司规模档位、地区——这些正是筛选面板需要的字段，且列表页无风控弹窗。

数据来源：
  1. 首页 50 条：SSR（纯 HTTP，Nuxt devalue 载荷）
  2. 第 2 页起：浏览器翻页后由页面自己解密并渲染的回包（hook JSON.parse 捕获）

单位约定：ret_* 均为百分数（7.83 表示 7.83%），ret_incep_a 为成立以来年化。

用法：
    .\\.venv\\Scripts\\python.exe crawl_rank_metrics.py --probe
    .\\.venv\\Scripts\\python.exe crawl_rank_metrics.py
    .\\.venv\\Scripts\\python.exe crawl_rank_metrics.py --strategy 0
"""
from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB_PATH = DATA / "funds.db"
CDP_DEFAULT = "http://127.0.0.1:9222"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)

STRATEGY_URLS = [f"https://dc.simuwang.com/smph/a{i}" for i in range(5)]
STRATEGY_NAMES = ["股票策略", "债券策略", "期货及衍生品策略", "多资产策略", "组合基金"]

RET_FIELDS = [
    "ret_1m", "ret_3m", "ret_6m", "ret_1y",
    "ret_2y", "ret_3y", "ret_5y", "ret_ytd",
    "ret_incep", "ret_incep_a",
]
OTHER_FIELDS = [
    "risk_level", "company_asset_size", "province", "price_date",
    "is_nav_visible", "fund_status", "is_sale", "company_short_name",
    "first_strategy", "second_strategy", "third_strategy", "register_number",
    "inception_date", "fund_name",
]
ALL_FIELDS = RET_FIELDS + OTHER_FIELDS


def stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def ensure_table(conn: sqlite3.Connection) -> None:
    cols = ",\n".join(
        [f'  "{f}" REAL' for f in RET_FIELDS]
        + [
            '  "risk_level" INTEGER',
            '  "company_asset_size" INTEGER',
            '  "province" TEXT',
            '  "price_date" TEXT',
            '  "is_nav_visible" INTEGER',
            '  "fund_status" INTEGER',
            '  "is_sale" INTEGER',
            '  "company_short_name" TEXT',
            '  "first_strategy" TEXT',
            '  "second_strategy" TEXT',
            '  "third_strategy" TEXT',
            '  "register_number" TEXT',
            '  "inception_date" TEXT',
            '  "fund_name" TEXT',
            '  "raw_json" TEXT',
            '  "source" TEXT',
            '  "captured_at" TEXT',
        ]
    )
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS fund_metrics (
  "fund_id" TEXT PRIMARY KEY,
{cols}
)"""
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_metrics_ret1y ON fund_metrics("ret_1y")'
    )
    conn.commit()


def to_num(value):
    """回包里的数值可能是数字、字符串或 None。"""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def pct_to_decimal(value):
    """排行页的 ret_* 是百分数（7.83 表示 7.83%），统一转为小数（0.0783）。

    服务端 label_rules 的 metric_unit 默认为 decimal，阈值与标签规则都按小数比较，
    因此入库前必须换算，否则 7.83 会被当成 783%。原始百分数保留在 raw_json。
    """
    n = to_num(value)
    return None if n is None else n / 100.0


def to_int(value):
    n = to_num(value)
    return int(n) if n is not None else None


def slim_raw(record: dict) -> str:
    """保留完整记录但剔除 nav 的超大 base64，避免库体膨胀。"""
    small = {}
    for k, v in record.items():
        if k == "nav":
            s = str(v)
            small[k] = s[:24] + "…" if len(s) > 24 else s
        elif k == "fund_thumbnail":
            small[k] = str(v)[:80]
        else:
            small[k] = v
    return json.dumps(small, ensure_ascii=False)


def upsert(conn: sqlite3.Connection, records: list[dict], source: str) -> int:
    ts = stamp()
    n = 0
    for rec in records:
        fid = str(rec.get("fund_id") or "")
        if not fid.startswith("HF"):
            continue
        row = {f: pct_to_decimal(rec.get(f)) for f in RET_FIELDS}
        row.update(
            {
                "risk_level": to_int(rec.get("risk_level")),
                "company_asset_size": to_int(rec.get("company_asset_size")),
                "province": rec.get("province") or "",
                "price_date": rec.get("price_date") or "",
                "is_nav_visible": to_int(rec.get("is_nav_visible")),
                "fund_status": to_int(rec.get("fund_status")),
                "is_sale": to_int(rec.get("is_sale")),
                "company_short_name": rec.get("company_short_name") or "",
                "first_strategy": rec.get("first_strategy") or "",
                "second_strategy": rec.get("second_strategy") or "",
                "third_strategy": rec.get("third_strategy") or "",
                "register_number": rec.get("register_number") or "",
                "inception_date": rec.get("inception_date") or "",
                "fund_name": rec.get("fund_name") or "",
                "raw_json": slim_raw(rec),
                "source": source,
                "captured_at": ts,
            }
        )
        cols = ["fund_id"] + list(row.keys())
        placeholders = ",".join("?" * len(cols))
        updates = ",".join(f'"{c}"=excluded."{c}"' for c in row.keys())
        conn.execute(
            f'INSERT INTO fund_metrics ({",".join(chr(34)+c+chr(34) for c in cols)}) '
            f"VALUES ({placeholders}) ON CONFLICT(\"fund_id\") DO UPDATE SET {updates}",
            [fid] + [row[c] for c in row.keys()],
        )
        n += 1
    conn.commit()
    return n


def fetch_ssr(url: str) -> list[dict]:
    """读取 SSR 名录，仅用于确认该策略的榜单总量。

    注意：未认证会话的 SSR 载荷里 ret_* 全是字符串「认证可见」，
    不能入库为数值。真实指标只能来自已登录浏览器的翻页回包。
    """
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    sys.path.insert(0, str(ROOT))
    from nuxt_payload import extract_funds, parse_html

    return extract_funds(parse_html(body.decode("utf-8", "ignore")))


def click_prev(page, timeout_ms: int) -> dict:
    """回到上一页，用于让第 1 页也走 API（SSR 首页的指标不可用）。"""
    from browser_crawl import latest_ranking, signature_of, wait_for_new_page

    before = signature_of(latest_ranking(page))
    for sel in (".el-pagination button.btn-prev", ".el-pagination .btn-prev"):
        loc = page.locator(sel)
        if loc.count() == 0:
            continue
        target = loc.first
        if target.get_attribute("disabled") is not None:
            continue
        if "is-disabled" in (target.get_attribute("class") or ""):
            continue
        target.scroll_into_view_if_needed()
        target.click(timeout=5000)
        return wait_for_new_page(page, before, timeout_ms)
    raise RuntimeError("找不到可用的「上一页」控件")


def crawl_strategy(page, conn, index: int, delay: float, max_pages: int) -> dict:
    url = STRATEGY_URLS[index]
    name = STRATEGY_NAMES[index]
    print(f"\n=== [{index}] {name}  {url}", flush=True)

    # 只取总量做对照，指标一律不用 SSR（其值为「认证可见」）
    try:
        ssr_total = len(fetch_ssr(url))
    except Exception:
        ssr_total = 0
    print(f"  SSR 名录 {ssr_total} 条（指标不可用，仅作对照）", flush=True)

    from browser_crawl import CAPTURE_SCRIPT, click_next, latest_ranking

    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(1500)
    page.evaluate(CAPTURE_SCRIPT)

    total_rows = 0
    pages = 0
    seen: set[str] = set()

    def take(payload, tag: str) -> int:
        nonlocal total_rows
        recs = (payload or {}).get("list") or []
        if not recs:
            return 0
        added = upsert(conn, recs, tag)
        total_rows += added
        ids = {str(r.get("fund_id")) for r in recs}
        new_ids = ids - seen
        seen.update(ids)
        print(
            f"  {tag}: {len(recs)} 条（新增产品 {len(new_ids)}）→ 累计入库 {total_rows}",
            flush=True,
        )
        return len(new_ids)

    # 关键步骤：先翻到第 2 页，再回第 1 页，使首页数据也由 API 返回
    try:
        take(click_next(page, 45000), "p2")
        pages = 2
        page.wait_for_timeout(int(delay * 1000))
        take(click_prev(page, 45000), "p1")
        page.wait_for_timeout(int(delay * 1000))
    except Exception as exc:
        print(f"  首页/第2页初始化失败：{str(exc)[:80]}", flush=True)
        return {"strategy": name, "pages": pages, "rows": total_rows, "error": str(exc)[:150]}

    while pages < max_pages:
        try:
            payload = click_next(page, 45000)
        except Exception as exc:
            print(f"  翻页结束（已到末页或失败）：{str(exc)[:70]}", flush=True)
            break
        new_ids = take(payload, f"p{pages + 1}")
        pages += 1
        if new_ids == 0 and pages > 3:
            print("  无新增产品，判定到底", flush=True)
            break
        page.wait_for_timeout(int(delay * 1000))

    return {"strategy": name, "pages": pages, "rows": total_rows, "ssr_total": ssr_total}


def main() -> int:
    parser = argparse.ArgumentParser(description="采集私募排行收益与风险指标")
    parser.add_argument("--cdp-url", default=CDP_DEFAULT)
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--delay", type=float, default=1.2)
    parser.add_argument("--max-pages", type=int, default=80)
    parser.add_argument("--strategy", type=int, default=-1, help="只跑指定策略序号 0-4")
    parser.add_argument("--probe", action="store_true", help="只跑每个策略前 2 页")
    args = parser.parse_args()

    conn = sqlite3.connect(Path(args.db).expanduser().resolve())
    ensure_table(conn)

    idxs = [args.strategy] if args.strategy >= 0 else list(range(len(STRATEGY_URLS)))
    if args.probe:
        args.max_pages = 2

    from playwright.sync_api import sync_playwright

    results = []
    started = time.time()
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(args.cdp_url)
        context = browser.contexts[0]
        page = next(
            (p for p in context.pages if "simuwang.com" in p.url), context.new_page()
        )
        for i in idxs:
            try:
                results.append(crawl_strategy(page, conn, i, args.delay, args.max_pages))
            except Exception as exc:
                print(f"  策略 {i} 失败：{type(exc).__name__}: {str(exc)[:100]}", flush=True)
                results.append({"strategy": STRATEGY_NAMES[i], "error": str(exc)[:200]})

    total = conn.execute("SELECT COUNT(*) FROM fund_metrics").fetchone()[0]
    filled = conn.execute(
        'SELECT COUNT(*) FROM fund_metrics WHERE "ret_1y" IS NOT NULL'
    ).fetchone()[0]
    conn.close()

    report = {
        "finished_at": stamp(),
        "elapsed_sec": round(time.time() - started, 1),
        "per_strategy": results,
        "table_rows": total,
        "ret_1y_non_null": filled,
    }
    (DATA / "rank_metrics_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("\n" + json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
