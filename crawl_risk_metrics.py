"""采集「收益&风险指标」与「超额指标」两类字段（回撤/夏普/波动/胜率/索提诺/卡玛/超额）。

背景与边界
----------
排行页有三个指标页签，回包字段随页签与统计区间变化：
  tab_type=1 区间收益      → ret_*（已由 crawl_rank_metrics.py 采集）
  tab_type=4 收益&风险指标 → maxdrawdown_*/sharperatio_*/stddev_*/winrate_*/...
  超额指标                 → excess_*
因此风险字段必须单独再跑一遍，按「统计区间」逐段采集。

回包由页面自身的 axios 解密后交给 JSON.parse，本脚本只读取页面已经拿到的数据；
接口需要 x-requested-with 签名头，不能直接 HTTP 复现，必须走浏览器。

写入策略
--------
只 UPDATE 已存在的 fund_metrics 行（不 INSERT、不触碰 ret_*），字段名沿用接口原名
（如 maxdrawdown_1y），与 app/server.py 的 METRIC_GROUPS 列名规则一致。

用法
----
    .\\.venv\\Scripts\\python.exe crawl_risk_metrics.py --probe
    .\\.venv\\Scripts\\python.exe crawl_risk_metrics.py --tab risk --period incep
    .\\.venv\\Scripts\\python.exe crawl_risk_metrics.py --tab excess --period incep
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from browser_crawl import CAPTURE_SCRIPT, click_next, latest_ranking  # noqa: E402
from crawl_rank_metrics import (  # noqa: E402
    CDP_DEFAULT,
    DB_PATH,
    OTHER_FIELDS,
    RET_FIELDS,
    STRATEGY_NAMES,
    STRATEGY_URLS,
    ensure_table,
    stamp,
)

TABS = {"risk": "收益&风险指标", "excess": "超额指标"}
REQUESTS: list[str] = []

# 与 CAPTURE_SCRIPT 并存：不去重地记录每个回包，用于确认统计区间是否真的切换
CAPTURE_ALL = r"""
(() => {
  window.__RISK_CAP__ = {items: []};
  const orig = JSON.parse;
  JSON.parse = function () {
    const v = orig.apply(this, arguments);
    try {
      const cands = [v, v && v.data, v && v.data && v.data.data];
      for (const it of cands) {
        if (it && Array.isArray(it.list) && it.list.length &&
            it.list.some(x => x && typeof x === 'object' && 'fund_id' in x)) {
          window.__RISK_CAP__.items.push({total: it.total, pages: it.pages, list: it.list});
        }
      }
    } catch (_) {}
    return v;
  };
})();
"""
PERIOD_LABELS = {
    "incep": "成立以来",
    "ytd": "今年以来",
    "6m": "最近半年",
    "1y": "最近一年",
    "2y": "最近两年",
    "3y": "最近三年",
    "5y": "最近五年",
}

# 基础字段不再覆盖（由 crawl_rank_metrics.py 负责）
SKIP = set(RET_FIELDS) | set(OTHER_FIELDS) | {
    "fund_id", "nav", "fund_thumbnail", "linkmanagerlist", "company_id",
    "primary_benchmark_id", "cal_start_date", "id", "rum",
    "first_strategy_id", "second_strategy_id", "third_strategy_id",
    "substrategy", "strategy", "fund_type", "show_inception_date",
    "show_nav_apply", "performance_disclosure_mark", "special_tips",
    "subscription_fee_conf", "raise_type", "umbrella_fund", "istiered",
    "is_third", "is_link", "is_online_sale", "is_low500", "is_select",
    "is_ranking", "is_wealth", "initial_unit_value", "p_fund_id",
    "fund_short_name", "strategy_str", "substrategy_str",
}

# 这些字段在接口里是百分数（25.3 表示 25.3%），入库统一转小数，与 ret_* 口径一致
PCT_HINTS = (
    "maxdrawdown", "stddev", "winrate", "downsidedev", "capture_ratio",
    "alpha", "geometry", "excess_ret", "ret_",
)
# 比率类字段保持原值
RATIO_HINTS = ("sharperatio", "sortinoratio", "calmarratio", "beta")


def is_pct(name: str) -> bool:
    if any(h in name for h in RATIO_HINTS):
        return False
    return any(h in name for h in PCT_HINTS)


def to_num(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def numeric_fields(record: dict) -> dict[str, float]:
    """取出可入库的数值型扩展字段，并统一百分数口径。"""
    out: dict[str, float] = {}
    for key, raw in record.items():
        if key in SKIP:
            continue
        num = to_num(raw)
        if num is None:
            continue
        out[key] = round(num / 100.0, 8) if is_pct(key) else num
    return out


def ensure_columns(conn: sqlite3.Connection, names: set[str]) -> None:
    existing = {d[1] for d in conn.execute("PRAGMA table_info(fund_metrics)")}
    added = []
    for name in sorted(names - existing):
        conn.execute(f'ALTER TABLE fund_metrics ADD COLUMN "{name}" REAL')
        added.append(name)
    if added:
        conn.commit()
        print(f"  新增列 {len(added)} 个: {', '.join(added[:12])}"
              f"{' …' if len(added) > 12 else ''}", flush=True)


def upsert_fields(conn: sqlite3.Connection, records: list[dict], source: str) -> tuple[int, int]:
    """只更新已存在的行；返回 (更新行数, 跳过行数)。"""
    ts = stamp()
    updated = skipped = 0
    pending: dict[str, float] = {}
    rows: list[tuple[dict[str, float], str]] = []
    for rec in records:
        fid = str(rec.get("fund_id") or "")
        if not fid.startswith("HF"):
            continue
        fields = numeric_fields(rec)
        if not fields:
            continue
        rows.append((fields, fid))
        pending.update(fields)

    if not rows:
        return 0, 0

    ensure_columns(conn, set(pending))
    for fields, fid in rows:
        cols = list(fields)
        sets = ", ".join(f'"{c}"=?' for c in cols) + ', "risk_captured_at"=?, "risk_source"=?'
        cur = conn.execute(
            f"UPDATE fund_metrics SET {sets} WHERE fund_id = ?",
            [fields[c] for c in cols] + [ts, source, fid],
        )
        if cur.rowcount:
            updated += 1
        else:
            skipped += 1
    conn.commit()
    return updated, skipped


def click_label(page, label: str, timeout_ms: int = 10000) -> bool:
    """按可见短文本点击页签/单选项。

    Element Plus 的 radio/checkbox 只有点外层容器才会切换，因此优先点最近的
    .el-radio / .el-checkbox 祖先，避免只点文字而状态不变。
    """
    js = r"""
    (label) => {
      const hits = [...document.querySelectorAll('div,span,label,button,a,li')]
        .filter(el => (el.textContent || '').trim() === label && el.children.length === 0);
      for (const el of hits) {
        const r = el.getBoundingClientRect();
        if (r.width < 10 || r.height < 8) continue;
        const target = el.closest('.el-radio, .el-checkbox, [role="radio"]') || el;
        target.scrollIntoView({block: 'center'});
        target.click();
        return true;
      }
      return false;
    }
    """
    try:
        return bool(page.evaluate(js, label))
    except Exception:
        return False


def capture_count(page) -> int:
    try:
        return page.evaluate("() => (window.__RISK_CAP__ || {}).items?.length || 0")
    except Exception:
        return 0


def last_risk_payload(page) -> dict | None:
    try:
        items = page.evaluate("() => (window.__RISK_CAP__ || {}).items || []")
    except Exception:
        return None
    return items[-1] if items else None


def crawl_one(page, conn, index: int, tab: str, period: str, delay: float,
              max_pages: int, probe: bool, sub: str | None = None) -> dict:
    url = STRATEGY_URLS[index]
    name = STRATEGY_NAMES[index]
    tab_label = TABS[tab]
    period_label = PERIOD_LABELS[period]
    source = f"{tab}:{period}"
    print(f"\n=== [{index}] {name} · {tab_label} · {period_label}", flush=True)

    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(1800)
    page.evaluate(CAPTURE_SCRIPT)
    page.evaluate(CAPTURE_ALL)

    if not click_label(page, tab_label):
        raise RuntimeError(f"未找到页签「{tab_label}」")
    page.wait_for_timeout(2500)

    # 子指标（最大回撤/夏普…）点击本身不发请求，但会写入下一次请求的 condition，
    # 统计区间只对当前子指标生效，因此顺序必须是 页签 → 子指标 → 区间
    if sub:
        if not click_label(page, sub):
            raise RuntimeError(f"未找到子指标「{sub}」")
        page.wait_for_timeout(1200)

    n_before = capture_count(page)
    if period != "incep":
        if not click_label(page, period_label):
            raise RuntimeError(f"未找到统计区间「{period_label}」")
        # 等统计区间真正触发新请求，否则会误用上一个区间的回包
        waited = 0
        while waited < 20 and capture_count(page) <= n_before:
            page.wait_for_timeout(500)
            waited += 1
        if capture_count(page) <= n_before:
            raise RuntimeError(f"切换统计区间「{period_label}」后未触发新请求")
        page.wait_for_timeout(800)
    # 成立以来是默认区间，点它不会触发新请求，直接用页签回包

    payload = last_risk_payload(page)
    if not payload:
        raise RuntimeError("切换页签后未捕获到回包")

    if probe:
        urls = [u for u in REQUESTS if "fundRankV3" in u]
        print("  最近请求:", flush=True)
        for u in urls[-3:]:
            import re as _re
            m = _re.search(r"tab_type=(\d+)&frequency=(\w+)&index_period=(\w+)", u)
            print("   ", m.group(0) if m else u[:160], flush=True)
        rec = payload["list"][0]
        nums = numeric_fields(rec)
        print(f"  回包 total={payload.get('total')} n={len(payload['list'])}", flush=True)
        print(f"  扩展字段 {len(nums)} 个:", flush=True)
        for k, v in sorted(nums.items()):
            print(f"    {k:36s} {v}", flush=True)
        return {"strategy": name, "probe": True, "fields": len(nums)}

    total_rows = 0
    pages = 0
    seen: set[str] = set()

    def take(payload, tag: str) -> int:
        nonlocal total_rows
        recs = (payload or {}).get("list") or []
        if not recs:
            return 0
        ids = {str(r.get("fund_id")) for r in recs}
        new_ids = ids - seen
        seen.update(ids)
        upd, skip = upsert_fields(conn, recs, source)
        total_rows += upd
        print(f"  {tag}: {len(recs)} 条（新 {len(new_ids)}，更新 {upd}，缺行 {skip}）"
              f"→ 累计 {total_rows}", flush=True)
        return len(new_ids)

    take(payload, "p1")
    pages = 1
    page.wait_for_timeout(int(delay * 1000))

    while pages < max_pages:
        try:
            nxt = click_next(page, 45000)
        except Exception as exc:
            print(f"  翻页结束：{str(exc)[:60]}", flush=True)
            break
        new_ids = take(nxt, f"p{pages + 1}")
        pages += 1
        if new_ids == 0 and pages > 3:
            print("  无新增产品，判定到底", flush=True)
            break
        page.wait_for_timeout(int(delay * 1000))

    return {"strategy": name, "pages": pages, "rows": total_rows}


def main() -> int:
    parser = argparse.ArgumentParser(description="采集风险与超额指标")
    parser.add_argument("--cdp-url", default=CDP_DEFAULT)
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--tab", choices=list(TABS), default="risk")
    parser.add_argument("--period", choices=list(PERIOD_LABELS), default="incep")
    parser.add_argument("--sub", default=None, help="子指标，如 最大回撤/夏普比率/年化波动率")
    parser.add_argument("--strategy", type=int, default=-1)
    parser.add_argument("--delay", type=float, default=1.2)
    parser.add_argument("--max-pages", type=int, default=80)
    parser.add_argument("--probe", action="store_true", help="只采第 1 页并打印字段")
    args = parser.parse_args()

    conn = sqlite3.connect(args.db)
    ensure_table(conn)
    ensure_columns(conn, {"risk_captured_at", "risk_source"})

    from playwright.sync_api import sync_playwright

    idxs = [args.strategy] if args.strategy >= 0 else list(range(len(STRATEGY_URLS)))
    results = []
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(args.cdp_url)
        context = browser.contexts[0]
        page = next((p for p in context.pages if "simuwang.com" in p.url), None) or context.new_page()
        page.on("request", lambda r: REQUESTS.append(r.url) if "fundRankV3" in r.url else None)
        for i in idxs:
            try:
                results.append(
                    crawl_one(page, conn, i, args.tab, args.period,
                              args.delay, 1 if args.probe else args.max_pages,
                              args.probe, args.sub)
                )
            except Exception as exc:
                print(f"  [{i}] 失败：{str(exc)[:160]}", flush=True)
                results.append({"strategy": STRATEGY_NAMES[i], "error": str(exc)[:200]})

    print("\n=== 汇总 ===", flush=True)
    for r in results:
        print(" ", r, flush=True)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
