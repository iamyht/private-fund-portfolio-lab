"""私募排排网公开基金数据抓取器（分类 + 最新净值快照）。

数据源：dc.simuwang.com / www.simuwang.com 的公开 SSR 榜单页与站点地图条件串。
只解析页面已经公开渲染的 __NUXT_DATA__ 载荷，不调用加密接口、不破解响应、
不绕过登录或合格投资者认证，因此私募基金的「认证可见」净值无法取得。

用法：
    python crawl_funds.py --limit 12          # 小样本验证
    python crawl_funds.py                     # 抓取 sitemap 公开榜单页并集
    python crawl_funds.py --delay 0.6         # 更保守的请求间隔

输出：data/funds.db、funds_classification.csv、funds_nav.csv、
      categories.csv、crawl_report.json

字段口径：
    fund_id       排排网产品编号，HF 前缀=私募，MF 前缀=公募
    strategy / first_strategy / second_strategy / third_strategy
                  多级分类；私募为策略分类，公募为投资类型分类
    nav / cumulative_nav / price_date
                  最新单位净值 / 累计净值 / 净值日期，均为字符串
    nav_is_public 1=数值型公开净值；0=权限受限（值为「认证可见」等占位）
    注意：「认证可见」是权限标记，不是 0，也不是缺失值，不得当作净值参与计算。

已知限制（详见 data/interface_evidence.json 与 data/analysis_report.json）：
    1. 私募基金净值需合格投资者认证，公开页面只给「认证可见」占位，本工具不获取。
    2. 列表 API 返回动态加密载荷（encode 值轮换并附 key/id），属反爬技术措施，
       按 REA 合规约束不破解、不调用。
    3. SSR 每个条件串页面只渲染第一页 50 条，翻页依赖客户端 API。
       因此本脚本得到的是公开筛选页首屏并集，不能称为全市场名单。
       需要逐页全量时使用 browser_crawl.py，由用户在可见浏览器中自行登录/认证。
    4. 公募历史净值序列不在本工具范围内；677 只公募与本地
       D:/mysw/公募筛选组合回测系统/app/database/fund_real.db 100% 匹配，
       可用 data/public_fund_crosswalk.csv 关联其 87 万条历史净值。

合规边界：遵守 robots.txt（未使用 chat_off=1、/announce、www 站带参 URL），
限速 0.35 秒/请求，不绕过登录或认证，不破解加密，仅供个人研究使用。
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from nuxt_payload import (extract_categories, extract_funds, extract_paging,
                          parse_html)

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
SITEMAP_CACHE = ROOT / "_probe" / "sitemap_dc.xml"
SITEMAP_URL = "https://dc.simuwang.com/sitemap.xml"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36")

# 榜单栏目：私募排行 smph、公募排行 jjpm、资管排行 zgph
LIST_PREFIXES = ("/smph", "/jjpm", "/zgph")
EXTRA_URLS = [
    "https://dc.simuwang.com/smph",
    "https://dc.simuwang.com/smph/a0",
    "https://dc.simuwang.com/jjpm",
    "https://dc.simuwang.com/zgph",
    "https://www.simuwang.com/gmjj",
    "https://dc.simuwang.com/",
]

FUND_COLUMNS = [
    "fund_id", "fund_type", "fund_name", "fund_short_name", "register_number",
    "strategy", "first_strategy", "second_strategy", "third_strategy",
    "substrategy", "fund_status", "inception_date", "risk_level",
    "company_name", "manager_name", "is_sale", "source_url", "captured_at",
]
NAV_COLUMNS = ["fund_id", "price_date", "nav", "cumulative_nav",
               "nav_is_public", "source_url", "captured_at"]
NUMERIC_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def http_get(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Encoding": "gzip",
        "Accept": "text/html,application/xhtml+xml",
        "Referer": "https://dc.simuwang.com/",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "ignore")


def fetch_with_retry(url: str, retries: int = 2) -> str:
    last = None
    for attempt in range(retries + 1):
        try:
            return http_get(url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{type(last).__name__}: {last}")


def load_sitemap(refresh: bool = False) -> list[str]:
    if refresh or not SITEMAP_CACHE.exists():
        SITEMAP_CACHE.parent.mkdir(parents=True, exist_ok=True)
        SITEMAP_CACHE.write_text(http_get(SITEMAP_URL), encoding="utf-8")
    text = SITEMAP_CACHE.read_text(encoding="utf-8", errors="ignore")
    root = ET.fromstring(text)
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    urls = [e.text.strip() for e in root.iter(ns + "loc") if e.text]
    return urls


def build_urls(sitemap_urls: list[str]) -> list[str]:
    out = []
    for url in EXTRA_URLS:
        out.append(url)
    for url in sitemap_urls:
        path = url.replace("https://dc.simuwang.com", "")
        if path.startswith(LIST_PREFIXES) and url not in out:
            out.append(url)
    return out


def text_value(record: dict, *keys):
    for key in keys:
        value = record.get(key)
        if value not in (None, "", []):
            return value
    return ""


def normalize_fund(record: dict, source_url: str, stamp: str) -> dict:
    fid = str(record.get("fund_id", ""))
    return {
        "fund_id": fid,
        "fund_type": "私募" if fid.startswith("HF") else ("公募" if fid.startswith("MF") else "其他"),
        "fund_name": text_value(record, "fund_name"),
        "fund_short_name": text_value(record, "fund_short_name"),
        "register_number": text_value(record, "register_number"),
        "strategy": text_value(record, "strategy"),
        "first_strategy": text_value(record, "first_strategy"),
        "second_strategy": text_value(record, "second_strategy"),
        "third_strategy": text_value(record, "third_strategy"),
        "substrategy": text_value(record, "substrategy"),
        "fund_status": text_value(record, "fund_status"),
        "inception_date": text_value(record, "inception_date"),
        "risk_level": text_value(record, "risk_level", "risk_level_name"),
        "company_name": text_value(record, "company_name", "advisor_name", "trust_name"),
        "manager_name": text_value(record, "managers_name", "personnel_name"),
        "is_sale": text_value(record, "is_sale"),
        "source_url": source_url,
        "captured_at": stamp,
    }


def normalize_nav(record: dict, source_url: str, stamp: str) -> dict:
    nav = str(text_value(record, "nav"))
    public = 1 if NUMERIC_RE.match(nav) else 0
    return {
        "fund_id": str(record.get("fund_id", "")),
        "price_date": text_value(record, "price_date"),
        "nav": nav,
        "cumulative_nav": str(text_value(record, "cumulative_nav")),
        "nav_is_public": public,
        "source_url": source_url,
        "captured_at": stamp,
    }


def init_db(path: Path):
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE IF NOT EXISTS funds (
        fund_id TEXT PRIMARY KEY, fund_type TEXT, fund_name TEXT,
        fund_short_name TEXT, register_number TEXT, strategy TEXT,
        first_strategy TEXT, second_strategy TEXT, third_strategy TEXT,
        substrategy TEXT, fund_status TEXT, inception_date TEXT,
        risk_level TEXT, company_name TEXT, manager_name TEXT, is_sale TEXT,
        source_url TEXT, captured_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS nav_snapshot (
        fund_id TEXT, price_date TEXT, nav TEXT, cumulative_nav TEXT,
        nav_is_public INTEGER, source_url TEXT, captured_at TEXT,
        PRIMARY KEY (fund_id, price_date))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS crawl_pages (
        url TEXT PRIMARY KEY, ok INTEGER, funds INTEGER, total INTEGER,
        pages INTEGER, price_date TEXT, error TEXT, captured_at TEXT)""")
    conn.commit()
    return conn


def write_csv(path: Path, columns: list[str], rows: list[dict]):
    """写 CSV；文件被 Excel/预览占用时重试，仍失败则写 _new 备用文件。"""
    for _ in range(3):
        try:
            with path.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            return
        except PermissionError:
            time.sleep(0.4)
    alt = path.with_name(f"{path.stem}_new{path.suffix}")
    with alt.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"[warn] {path.name} 被占用，已写入备用文件 {alt.name}")


def main():
    ap = argparse.ArgumentParser(description="抓取私募排排网公开基金分类与净值")
    ap.add_argument("--limit", type=int, default=0, help="只抓取前 N 个页面（0=全量）")
    ap.add_argument("--delay", type=float, default=0.35, help="请求间隔秒数")
    ap.add_argument("--refresh-sitemap", action="store_true", help="重新下载站点地图")
    args = ap.parse_args()

    DATA.mkdir(exist_ok=True)
    db_path = DATA / "funds.db"
    conn = init_db(db_path)
    stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    sitemap = load_sitemap(args.refresh_sitemap)
    urls = build_urls(sitemap)
    if args.limit:
        urls = urls[:args.limit]
    print(f"站点地图 URL {len(sitemap)} 条，本次抓取 {len(urls)} 个页面，间隔 {args.delay}s")

    funds: dict[str, dict] = {}
    navs: dict[tuple[str, str], dict] = {}
    categories: dict[tuple, dict] = {}
    page_rows = []
    ok_count = 0

    for i, url in enumerate(urls, 1):
        try:
            html = fetch_with_retry(url)
            root = parse_html(html)
            records = extract_funds(root)
            paging = extract_paging(root)
            for rec in records:
                fid = str(rec.get("fund_id", ""))
                if not fid:
                    continue
                row = normalize_fund(rec, url, stamp)
                old = funds.get(fid)
                # 后出现的记录若字段更完整则覆盖
                if old is None or sum(bool(v) for v in row.values()) > sum(bool(v) for v in old.values()):
                    funds[fid] = row
                nav = normalize_nav(rec, url, stamp)
                key = (nav["fund_id"], str(nav["price_date"]))
                if key not in navs or nav["nav_is_public"] > navs[key]["nav_is_public"]:
                    navs[key] = nav
            for cat in extract_categories(root):
                categories[(cat["level"], cat["code"])] = cat
            page_rows.append({"url": url, "ok": 1, "funds": len(records),
                              "total": paging.get("total"),
                              "pages": paging.get("pages"),
                              "price_date": paging.get("price_date"),
                              "error": "", "captured_at": stamp})
            ok_count += 1
            if i % 10 == 0 or i == len(urls):
                print(f"  [{i}/{len(urls)}] 页面 {len(records)} 条记录，累计去重 {len(funds)} 只")
        except Exception as exc:
            page_rows.append({"url": url, "ok": 0, "funds": 0, "total": None,
                              "pages": None, "price_date": "", "error": str(exc)[:180],
                              "captured_at": stamp})
            print(f"  [{i}/{len(urls)}] 失败 {url} -> {type(exc).__name__}: {str(exc)[:90]}")
        time.sleep(args.delay)

    # 写库
    conn.executemany(
        "INSERT OR REPLACE INTO funds VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [tuple(r.get(c, "") for c in FUND_COLUMNS) for r in funds.values()])
    conn.executemany(
        "INSERT OR REPLACE INTO nav_snapshot VALUES (?,?,?,?,?,?,?)",
        [tuple(r.get(c, "") for c in NAV_COLUMNS) for r in navs.values()])
    conn.executemany(
        "INSERT OR REPLACE INTO crawl_pages VALUES (?,?,?,?,?,?,?,?)",
        [tuple(r.get(c) for c in ["url", "ok", "funds", "total", "pages",
                                  "price_date", "error", "captured_at"])
         for r in page_rows])
    conn.commit()

    fund_rows = sorted(funds.values(), key=lambda r: r["fund_id"])
    nav_rows = sorted(navs.values(), key=lambda r: (r["fund_id"], str(r["price_date"])))
    cat_rows = sorted(categories.values(), key=lambda r: (r["level"], str(r["code"])))
    write_csv(DATA / "funds_classification.csv", FUND_COLUMNS, fund_rows)
    write_csv(DATA / "funds_nav.csv", NAV_COLUMNS, nav_rows)
    write_csv(DATA / "categories.csv", ["level", "code", "name", "count"], cat_rows)

    type_counter = Counter(r["fund_type"] for r in fund_rows)
    public_nav = sum(1 for r in nav_rows if r["nav_is_public"] == 1)
    strategy_counter = Counter(r["first_strategy"] for r in fund_rows if r["first_strategy"])
    max_total = max((r["total"] or 0) for r in page_rows if isinstance(r["total"], int)) if page_rows else 0
    report = {
        "captured_at": stamp,
        "pages_attempted": len(urls),
        "pages_ok": ok_count,
        "pages_failed": len(urls) - ok_count,
        "unique_funds": len(fund_rows),
        "by_type": dict(type_counter),
        "nav_rows": len(nav_rows),
        "public_nav_rows": public_nav,
        "restricted_nav_rows": len(nav_rows) - public_nav,
        "category_enums": len(cat_rows),
        "max_list_total_on_single_page": max_total,
        "top_first_strategy": strategy_counter.most_common(20),
        "notes": [
            "私募基金净值字段为『认证可见』，属权限受限数据，本工具不获取。",
            "列表 API 返回动态加密载荷，本工具不破解，仅解析公开 SSR 页面。",
            "本次名单是公开筛选页首屏并集，每个条件页仅 50 条，不是全市场价格全集。",
            "逐页全量请使用 browser_crawl.py；受限数据仍需用户自行完成认证或取得官方授权。",
        ],
    }
    (DATA / "crawl_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    conn.close()

    print("\n=== 抓取结果 ===")
    print(f"成功页面 {ok_count}/{len(urls)}，去重基金 {len(fund_rows)} 只：{dict(type_counter)}")
    print(f"净值记录 {len(nav_rows)} 条，其中公开数值 {public_nav} 条、受限 {len(nav_rows) - public_nav} 条")
    print(f"分类枚举 {len(cat_rows)} 条，单页最大榜单总量 {max_total}")
    print(f"输出目录：{DATA}")


if __name__ == "__main__":
    main()
