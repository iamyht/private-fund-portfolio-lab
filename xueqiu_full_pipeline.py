# -*- coding: utf-8 -*-
"""Build, enrich, crawl, verify, and export the expanded Xueqiu fund pool."""

import argparse
import csv
import datetime
import importlib.util
import json
import os
import shutil
import sqlite3
import statistics
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent
XQ_PROJECT = Path(r"D:\mysw\和讯私募\xueqiu私募")
SOURCE_DB = XQ_PROJECT / "data" / "xq_private.db"
CHECKPOINT = ROOT / "data" / "xueqiu_search_pages.json"
TARGET_DB = ROOT / "data" / "xq_private_full.db"

sys.path.insert(0, str(XQ_PROJECT / "_probe"))
sys.path.insert(0, str(XQ_PROJECT / "_pylib"))

import cdp  # noqa: E402


def load_db_module():
    spec = importlib.util.spec_from_file_location("xueqiu_db", XQ_PROJECT / "db.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.DB = str(TARGET_DB)
    module.DATA = str(ROOT / "data")
    return module


db = load_db_module()


def connect():
    conn = sqlite3.connect(TARGET_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    db.init(conn)
    return conn


def build_pool():
    TARGET_DB.parent.mkdir(parents=True, exist_ok=True)
    if not TARGET_DB.exists():
        shutil.copy2(SOURCE_DB, TARGET_DB)
        print(f"已克隆旧库: {SOURCE_DB} -> {TARGET_DB}")

    checkpoint = json.loads(CHECKPOINT.read_text(encoding="utf-8"))
    conn = connect()
    existing = {
        str(row[0]).upper()
        for row in conn.execute("SELECT prd_code FROM products").fetchall()
    }
    added = 0
    for code, raw in checkpoint["items"].items():
        code = code.upper()
        if code in existing:
            continue
        item = dict(raw)
        item["symbol"] = code
        item["name"] = raw.get("name") or raw.get("full_name")
        item["risk_name"] = str(raw.get("risk_level")) if raw.get("risk_level") is not None else None
        if raw.get("annual_return_base") is not None:
            item["rate"] = str(raw["annual_return_base"])
            item["rate_type"] = "成立以来年化"
        tags = [
            tag.get("label")
            for tag in raw.get("recommended_tags") or []
            if isinstance(tag, dict) and tag.get("label")
        ]
        item["investment_strategy"] = " / ".join(tags) if tags else None
        source = ";".join(checkpoint.get("sources", {}).get(code, []))
        db.upsert_product(conn, item, source=source)
        existing.add(code)
        added += 1

    conn.execute(
        "INSERT OR REPLACE INTO crawl_meta(k,v) VALUES(?,?)",
        ("expanded_pool_build", json.dumps({
            "source_products": 445,
            "search_union": len(checkpoint["items"]),
            "added": added,
            "total": conn.execute("SELECT COUNT(*) FROM products").fetchone()[0],
        }, ensure_ascii=False)),
    )
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    conn.close()
    print(f"候选池合并完成: 新增 {added}，当前 {total} 只")


BASIC_JS = r"""
(async () => {
  const syms = %SYMS%;
  const out = {};
  for (const symbol of syms) {
    const url = "/private_fund/fund_compare/fund_basic_info.json?symbols=" + symbol;
    let response = null;
    try {
      const r = await fetch(url, {credentials: "include"});
      response = await r.json();
    } catch (e) {}
    const data = response && (Array.isArray(response.data)
      ? response.data
      : (response.data && response.data.list) || []);
    for (const item of data) {
      if (item && item.symbol) out[item.symbol] = item;
    }
    await new Promise(resolve => setTimeout(resolve, 120));
  }
  return JSON.stringify(out);
})()
"""


def get_tab():
    pages = [
        t for t in cdp.targets()
        if t.get("type") == "page" and "www.xueqiu.com" in t.get("url", "")
    ]
    if not pages:
        raise RuntimeError("没有找到已登录的 www.xueqiu.com Chrome 页面")
    return cdp.Tab(pages[0]["webSocketDebuggerUrl"])


def enrich_products():
    conn = connect()
    rows = conn.execute(
        """
        SELECT * FROM products
        WHERE company IS NULL OR company='' OR strategy IS NULL OR strategy=''
        ORDER BY prd_code
        """
    ).fetchall()
    codes = [row["prd_code"].upper() for row in rows]
    print(f"待补基础要素: {len(codes)} 只")
    tab = get_tab()
    updated = 0
    missing = []
    try:
        for offset in range(0, len(codes), 40):
            batch = codes[offset:offset + 40]
            raw = tab.eval_js(BASIC_JS.replace("%SYMS%", json.dumps(batch)))
            try:
                basics = json.loads(raw) if isinstance(raw, str) else {}
            except json.JSONDecodeError:
                basics = {}
            for code in batch:
                basic = basics.get(code)
                if not basic:
                    missing.append(code)
                    continue
                row = conn.execute(
                    "SELECT * FROM products WHERE prd_code=?", (code,)
                ).fetchone()
                if not row:
                    continue
                try:
                    item = json.loads(row["raw_json"] or "{}")
                except json.JSONDecodeError:
                    item = {"symbol": code, "name": row["name"]}
                item["symbol"] = code
                item["name"] = item.get("name") or row["name"]
                item["strategy"] = row["strategy"]
                item["manager_nick_name"] = row["manager"]
                item["xq_uid"] = row["xq_uid"]
                item["company"] = row["company"]
                item["risk_name"] = row["risk_level"]
                item["rate"] = row["rate"]
                item["rate_type"] = row["rate_type"]
                item["investment_strategy"] = row["invest_strategy"]
                item["_basic"] = basic
                trading = {
                    x.get("name"): x.get("value")
                    for x in basic.get("trading_information") or []
                    if isinstance(x, dict)
                }
                item["strategy"] = trading.get("产品策略") or item.get("strategy")
                item["risk_name"] = item.get("risk_name") or trading.get("风险等级")
                db.upsert_product(
                    conn,
                    item,
                    source=row["sources"] or "app_search_paged",
                )
                updated += 1
            conn.commit()
            print(
                f"基础要素进度 {min(offset + len(batch), len(codes))}/{len(codes)} "
                f"成功 {updated} 缺失 {len(missing)}",
                flush=True,
            )
            time.sleep(0.3)
    finally:
        tab.close()
    conn.close()
    print(f"基础要素回填完成: {updated} 只，接口未返回 {len(missing)} 只")
    if missing:
        print("未返回样例:", ", ".join(missing[:30]))


OVERVIEW_JS = r"""
(async () => {
  const syms = %SYMS%;
  const out = {};
  for (const symbol of syms) {
    try {
      const r = await fetch(
        "/private_fund/product/overview_information.json?symbol=" + symbol,
        {credentials: "include"}
      );
      const body = await r.json();
      if (body && body.success && body.data && body.data.symbol) {
        out[symbol] = body.data;
      }
    } catch (e) {}
    await new Promise(resolve => setTimeout(resolve, 120));
  }
  return JSON.stringify(out);
})()
"""


def enrich_overview():
    conn = connect()
    rows = conn.execute(
        """
        SELECT prd_code,name FROM products
        WHERE strategy IS NULL OR strategy='' OR strategy='--'
           OR company IS NULL OR company=''
        ORDER BY prd_code
        """
    ).fetchall()
    codes = [row["prd_code"] for row in rows]
    print(f"待补产品详情: {len(codes)} 只")
    tab = get_tab()
    updated = 0
    missing = []
    try:
        for offset in range(0, len(codes), 40):
            batch = codes[offset:offset + 40]
            raw = tab.eval_js(OVERVIEW_JS.replace("%SYMS%", json.dumps(batch)))
            try:
                overviews = json.loads(raw) if isinstance(raw, str) else {}
            except json.JSONDecodeError:
                overviews = {}
            for code in batch:
                item = overviews.get(code)
                if not item:
                    missing.append(code)
                    continue
                strategy = item.get("investment_strategy")
                manager = item.get("fund_manager")
                found_date = item.get("launch_date")
                risk = item.get("risk_rating")
                followers = item.get("follow_count")
                conn.execute(
                    """
                    UPDATE products SET
                      name=COALESCE(NULLIF(?,''),name),
                      strategy=COALESCE(NULLIF(?,''),strategy),
                      manager=COALESCE(NULLIF(?,''),manager),
                      found_date=COALESCE(NULLIF(?,''),found_date),
                      risk_level=COALESCE(NULLIF(?,''),risk_level),
                      followers=COALESCE(?,followers),
                      sources=COALESCE(sources,'')||';product_overview',
                      raw_json=?,
                      crawled_at=datetime('now','localtime')
                    WHERE prd_code=? COLLATE NOCASE
                    """,
                    (
                        item.get("name"), strategy, manager, found_date,
                        str(risk) if risk is not None else None,
                        followers, json.dumps(item, ensure_ascii=False), code,
                    ),
                )
                updated += 1
            conn.commit()
            print(
                f"详情进度 {min(offset + len(batch), len(codes))}/{len(codes)} "
                f"成功 {updated} 缺失 {len(missing)}",
                flush=True,
            )
            time.sleep(0.3)
    finally:
        tab.close()
        conn.close()
    print(f"产品详情回填完成: {updated} 只，未返回 {len(missing)} 只")
    if missing:
        print("未返回样例:", ", ".join(missing[:40]))


ARCHIVES_JS = r"""
(async () => {
  const syms = %SYMS%;
  const out = {};
  for (const symbol of syms) {
    try {
      const r = await fetch(
        "/private_fund/product/fund_archives.json?symbol=" + symbol,
        {credentials: "include"}
      );
      const body = await r.json();
      if (body && body.success && body.data) out[symbol] = body.data;
    } catch (e) {}
    await new Promise(resolve => setTimeout(resolve, 120));
  }
  return JSON.stringify(out);
})()
"""


def enrich_archives():
    conn = connect()
    rows = conn.execute(
        """
        SELECT prd_code FROM products
        WHERE company IS NULL OR company=''
        ORDER BY prd_code
        """
    ).fetchall()
    codes = [row["prd_code"] for row in rows]
    print(f"待补产品档案: {len(codes)} 只")
    tab = get_tab()
    updated = 0
    missing = []
    try:
        for offset in range(0, len(codes), 40):
            batch = codes[offset:offset + 40]
            raw = tab.eval_js(ARCHIVES_JS.replace("%SYMS%", json.dumps(batch)))
            try:
                archives = json.loads(raw) if isinstance(raw, str) else {}
            except json.JSONDecodeError:
                archives = {}
            for code in batch:
                item = archives.get(code)
                if not item:
                    missing.append(code)
                    continue
                company = item.get("company") or {}
                manager = item.get("manager") or []
                company_name = company.get("name")
                manager_names = "、".join(
                    row.get("name")
                    for row in manager
                    if isinstance(row, dict) and row.get("name")
                ) or None
                conn.execute(
                    """
                    UPDATE products SET
                      company=COALESCE(NULLIF(?,''),company),
                      manager=COALESCE(NULLIF(?,''),manager),
                      fund_manager_json=COALESCE(?,fund_manager_json),
                      fund_company_json=COALESCE(?,fund_company_json),
                      crawled_at=datetime('now','localtime')
                    WHERE prd_code=? COLLATE NOCASE
                    """,
                    (
                        company_name,
                        manager_names,
                        json.dumps(manager, ensure_ascii=False),
                        json.dumps(company, ensure_ascii=False),
                        code,
                    ),
                )
                updated += 1
            conn.commit()
            print(
                f"档案进度 {min(offset + len(batch), len(codes))}/{len(codes)} "
                f"成功 {updated} 缺失 {len(missing)}",
                flush=True,
            )
            time.sleep(0.3)
    finally:
        tab.close()
        conn.execute(
            """
            UPDATE products SET strategy=NULL
            WHERE TRIM(COALESCE(strategy,''))='--'
            """
        )
        conn.commit()
        conn.close()
    print(f"产品档案回填完成: {updated} 只，未返回 {len(missing)} 只")
    if missing:
        print("未返回样例:", ", ".join(missing[:40]))


NAV_JS = r"""
(async () => {
  const syms = %SYMS%;
  const q = "symbols=" + syms.join(",") +
    "&benchmark_index=&metric_start_date_type=strategy_update_date&type=adjusted";
  const out = {};
  async function get(endpoint, extra) {
    const response = await fetch(
      "/private_fund/fund_compare/" + endpoint + "?" + q + (extra || ""),
      {credentials: "include"}
    );
    const text = await response.text();
    try { return JSON.parse(text); } catch (e) { return null; }
  }
  out.income = await get("income_information.json", "&time_range=SAME_INTERVAL");
  out.deriv = await get("derivative_index.json");
  out.dd = await get("draw_down_information.json", "&time_range=SAME_INTERVAL");
  return JSON.stringify(out);
})()
"""


def group_by_symbol(body):
    result = {}
    if not isinstance(body, dict):
        return result
    data = body.get("data")
    if isinstance(data, dict):
        rows = data.get("list") or []
        for row in rows:
            if isinstance(row, dict) and row.get("symbol"):
                result[row["symbol"]] = row.get("list") or []
    elif isinstance(data, list):
        for row in data:
            if isinstance(row, dict) and row.get("symbol"):
                result[row["symbol"]] = row
    return result


def pick_value(values, code):
    if isinstance(values, list):
        for item in values:
            if isinstance(item, dict) and item.get("symbol") == code:
                return item.get("value")
    return None


def crawl_nav(limit=None):
    conn = connect()
    done = {
        row[0] for row in conn.execute(
            "SELECT prd_code FROM fund_meta WHERE nav_count>0"
        ).fetchall()
    }
    codes = [
        row[0] for row in conn.execute(
            "SELECT prd_code FROM products ORDER BY prd_code"
        ).fetchall()
    ]
    todo = [code for code in codes if code not in done]
    if limit:
        todo = todo[:limit]
    print(f"产品 {len(codes)} 只，已有净值 {len(done)}，本轮待采 {len(todo)}")
    if not todo:
        conn.close()
        return

    tab = get_tab()
    ok = empty = failed = 0
    try:
        for index in range(0, len(todo), 2):
            batch = todo[index:index + 2]
            result = None
            for attempt in range(3):
                raw = tab.eval_js(NAV_JS.replace("%SYMS%", json.dumps(batch)))
                if isinstance(raw, str):
                    try:
                        result = json.loads(raw)
                        break
                    except json.JSONDecodeError:
                        pass
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
            if not isinstance(result, dict):
                failed += len(batch)
                print(f"批次失败: {batch}", flush=True)
                continue

            incomes = group_by_symbol(result.get("income"))
            drawdowns = group_by_symbol(result.get("dd"))
            derivatives = group_by_symbol(result.get("deriv"))
            income_data = (result.get("income") or {}).get("data")

            for code in batch:
                points = incomes.get(code) or []
                deriv = derivatives.get(code) or {}
                if points:
                    count, first, last = db.save_nav(conn, code, points)
                    db.save_drawdown(conn, code, drawdowns.get(code) or [])
                    info = {}
                    if isinstance(income_data, dict):
                        info = {
                            "acc_rate_of_return": pick_value(
                                income_data.get("acc_rate_of_return"), code
                            ),
                            "annual_rate_of_return": pick_value(
                                income_data.get("annual_rate_of_return"), code
                            ),
                            "acc_rate_of_return_beyond_benchmark": pick_value(
                                income_data.get("acc_rate_of_return_beyond_benchmark"), code
                            ),
                        }
                    db.save_metrics(
                        conn, code, count, first, last, info, deriv
                    )
                    ok += 1
                else:
                    db.save_metrics(
                        conn, code, 0, None, None, None, deriv,
                        error="无净值序列" if not deriv else None,
                    )
                    empty += 1
            conn.commit()
            processed = index + len(batch)
            if index % 40 == 0 or processed == len(todo):
                print(
                    f"净值进度 {processed}/{len(todo)} "
                    f"有净值 {ok} 空序列 {empty} 失败 {failed}",
                    flush=True,
                )
            time.sleep(0.35)
    finally:
        tab.close()
        conn.close()
    print(f"净值采集结束: 有净值 {ok}，空序列 {empty}，失败 {failed}")


def verify():
    conn = connect()
    products = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    with_nav = conn.execute(
        "SELECT COUNT(*) FROM fund_meta WHERE nav_count>0"
    ).fetchone()[0]
    nav_rows = conn.execute("SELECT COUNT(*) FROM nav_history").fetchone()[0]
    dd_rows = conn.execute("SELECT COUNT(*) FROM drawdown_history").fetchone()[0]
    date_range = conn.execute(
        "SELECT MIN(nav_date),MAX(nav_date) FROM nav_history"
    ).fetchone()
    meta_mismatch = conn.execute(
        """
        SELECT COUNT(*) FROM (
          SELECT m.prd_code
          FROM fund_meta m
          LEFT JOIN nav_history n ON m.prd_code=n.prd_code
          GROUP BY m.prd_code
          HAVING m.nav_count<>COUNT(n.nav_date)
        )
        """
    ).fetchone()[0]
    bad_fac = conn.execute(
        "SELECT COUNT(*) FROM nav_history WHERE fac_nv IS NULL OR fac_nv<=0"
    ).fetchone()[0]
    bad_unit = conn.execute(
        "SELECT COUNT(*) FROM nav_history WHERE unit_nv IS NULL"
    ).fetchone()[0]
    duplicate = conn.execute(
        """
        SELECT COUNT(*) FROM (
          SELECT prd_code,nav_date,COUNT(*) n
          FROM nav_history GROUP BY prd_code,nav_date HAVING n>1
        )
        """
    ).fetchone()[0]
    missing_strategy = conn.execute(
        "SELECT COUNT(*) FROM products WHERE strategy IS NULL OR strategy=''"
    ).fetchone()[0]
    missing_company = conn.execute(
        "SELECT COUNT(*) FROM products WHERE company IS NULL OR company=''"
    ).fetchone()[0]
    print("== 扩池后校验 ==")
    print(f"产品 {products} | 有净值 {with_nav} | 无序列 {products-with_nav}")
    print(f"净值 {nav_rows} | 回撤 {dd_rows} | 区间 {date_range[0]} ~ {date_range[1]}")
    print(f"meta 不符 {meta_mismatch} | 复权异常 {bad_fac} | 单位净值缺失 {bad_unit} | 重复 {duplicate}")
    print(f"策略缺失 {missing_strategy} | 公司缺失 {missing_company}")
    top = conn.execute(
        """
        SELECT COALESCE(NULLIF(strategy,''),'未分类'),COUNT(*)
        FROM products GROUP BY 1 ORDER BY 2 DESC LIMIT 20
        """
    ).fetchall()
    print("策略分布:", ", ".join(f"{name} {count}" for name, count in top))
    conn.close()


def normalize_codes():
    conn = connect()
    rows = conn.execute(
        "SELECT prd_code FROM products WHERE prd_code<>UPPER(prd_code)"
    ).fetchall()
    changed = []
    for row in rows:
        old = row[0]
        new = old.upper()
        collision = conn.execute(
            "SELECT 1 FROM products WHERE prd_code=?", (new,)
        ).fetchone()
        if collision:
            source = conn.execute(
                "SELECT * FROM products WHERE prd_code=?", (old,)
            ).fetchone()
            target = conn.execute(
                "SELECT * FROM products WHERE prd_code=?", (new,)
            ).fetchone()
            updatable = [
                "name", "strategy", "manager", "xq_uid", "company", "risk_level",
                "followers", "invest_strategy", "rate", "rate_type", "found_date",
                "closed_period", "warn_line", "stop_line", "min_purchase",
                "fee_purchase", "fee_manage", "fee_redeem", "open_day", "perf_fee",
                "fund_manager_json", "fund_company_json", "raw_json", "crawled_at",
            ]
            for column in updatable:
                if (target[column] in (None, "", 0)) and source[column] not in (None, ""):
                    conn.execute(
                        f"UPDATE products SET {column}=? WHERE prd_code=?",
                        (source[column], new),
                    )
            merged_sources = ";".join(dict.fromkeys(
                part
                for part in (
                    (target["sources"] or "").split(";")
                    + (source["sources"] or "").split(";")
                )
                if part
            ))
            conn.execute(
                "UPDATE products SET sources=? WHERE prd_code=?",
                (merged_sources, new),
            )

            # Merge the child tables, then prefer the source meta if it is more complete.
            conn.execute("DELETE FROM nav_history WHERE prd_code=?", (new,))
            conn.execute(
                """
                INSERT OR REPLACE INTO nav_history
                  (prd_code,nav_date,unit_nv,fac_nv,cum_ret)
                SELECT ?,nav_date,unit_nv,fac_nv,cum_ret
                FROM nav_history WHERE prd_code=?
                """,
                (new, old),
            )
            conn.execute("DELETE FROM drawdown_history WHERE prd_code=?", (new,))
            conn.execute(
                """
                INSERT OR REPLACE INTO drawdown_history
                  (prd_code,nav_date,drawdown)
                SELECT ?,nav_date,drawdown
                FROM drawdown_history WHERE prd_code=?
                """,
                (new, old),
            )
            source_meta = conn.execute(
                "SELECT * FROM fund_meta WHERE prd_code=?", (old,)
            ).fetchone()
            target_meta = conn.execute(
                "SELECT * FROM fund_meta WHERE prd_code=?", (new,)
            ).fetchone()
            if source_meta and (
                not target_meta
                or (source_meta["nav_count"] or 0) > (target_meta["nav_count"] or 0)
                or (source_meta["last_date"] or "") > (target_meta["last_date"] or "")
            ):
                conn.execute("DELETE FROM fund_meta WHERE prd_code=?", (new,))
                conn.execute(
                    """
                    INSERT INTO fund_meta
                      (prd_code,nav_count,first_date,last_date,acc_return,annual_return,
                       beyond_benchmark,sharp,alpha,beta,calmar,sortino,metrics_json,
                       error,crawled_at)
                    SELECT ?,nav_count,first_date,last_date,acc_return,annual_return,
                           beyond_benchmark,sharp,alpha,beta,calmar,sortino,metrics_json,
                           error,crawled_at
                    FROM fund_meta WHERE prd_code=?
                    """,
                    (new, old),
                )
            conn.execute("DELETE FROM nav_history WHERE prd_code=?", (old,))
            conn.execute("DELETE FROM drawdown_history WHERE prd_code=?", (old,))
            conn.execute("DELETE FROM fund_meta WHERE prd_code=?", (old,))
            conn.execute("DELETE FROM products WHERE prd_code=?", (old,))
            changed.append((f"{old} (merged into {new})", new))
            continue
        conn.execute("UPDATE products SET prd_code=? WHERE prd_code=?", (new, old))
        conn.execute("UPDATE nav_history SET prd_code=? WHERE prd_code=?", (new, old))
        conn.execute(
            "UPDATE drawdown_history SET prd_code=? WHERE prd_code=?", (new, old)
        )
        conn.execute("UPDATE fund_meta SET prd_code=? WHERE prd_code=?", (new, old))
        changed.append((old, new))
    conn.commit()
    conn.close()
    print(f"产品码规范化: {len(changed)} 个")
    for old, new in changed:
        print(f"  {old} -> {new}")


def _number(value):
    try:
        if value in (None, "", "--"):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _days(first, last):
    try:
        return (datetime.date.fromisoformat(last) - datetime.date.fromisoformat(first)).days
    except (TypeError, ValueError):
        return None


def export_summary_xlsx(conn):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)

    sheet = workbook.active
    sheet.title = "覆盖统计"
    total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    with_nav = conn.execute(
        "SELECT COUNT(*) FROM fund_meta WHERE nav_count>0"
    ).fetchone()[0]
    nav_rows = conn.execute("SELECT COUNT(*) FROM nav_history").fetchone()[0]
    date_range = conn.execute(
        "SELECT MIN(nav_date),MAX(nav_date) FROM nav_history"
    ).fetchone()
    sheet.append(["指标", "数值"])
    sheet.append(["产品池总数", total])
    sheet.append(["有净值产品", with_nav])
    sheet.append(["无净值序列", total - with_nav])
    sheet.append(["净值明细条数", nav_rows])
    sheet.append(["净值日期区间", f"{date_range[0]} ~ {date_range[1]}"])
    sheet.append(["产品池来源", "雪球全站搜索私募分组完整分页 + 原库榜单/关键词/自选"])
    sheet.append(["净值频率", "站点可公开取得的周频披露"])
    sheet.append([])
    sheet.append(["策略分类", "产品数", "有净值", "净值条数"])
    strategy_header = sheet.max_row
    for row in conn.execute(
        """
        SELECT COALESCE(NULLIF(p.strategy,''),'未分类'),COUNT(*),
               SUM(CASE WHEN m.nav_count>0 THEN 1 ELSE 0 END),
               SUM(COALESCE(m.nav_count,0))
        FROM products p LEFT JOIN fund_meta m ON p.prd_code=m.prd_code
        GROUP BY 1 ORDER BY 2 DESC
        """
    ):
        sheet.append(tuple(row))
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = header_font
    for cell in sheet[strategy_header]:
        cell.fill = header_fill
        cell.font = header_font
    sheet.column_dimensions["A"].width = 20
    sheet.column_dimensions["B"].width = 48
    sheet.column_dimensions["C"].width = 12
    sheet.column_dimensions["D"].width = 14

    product_sheet = workbook.create_sheet("产品概况")
    product_headers = [
        "产品码", "名称", "策略分类", "基金经理", "管理人公司", "风险等级",
        "成立日", "净值条数", "净值起始", "净值最新", "单位净值", "复权净值",
        "累计收益", "年化收益", "夏普", "卡玛", "索提诺", "最大回撤", "备注",
    ]
    product_sheet.append(product_headers)
    products = []
    product_sql = """
      SELECT p.prd_code,p.name,p.strategy,p.manager,p.company,p.risk_level,p.found_date,
             m.nav_count,m.first_date,m.last_date,m.acc_return,m.annual_return,
             m.sharp,m.calmar,m.sortino,m.metrics_json,m.error
      FROM products p LEFT JOIN fund_meta m ON p.prd_code=m.prd_code
      ORDER BY p.prd_code
    """
    for row in conn.execute(product_sql):
        data = dict(row)
        try:
            metrics = json.loads(data.get("metrics_json") or "{}")
        except json.JSONDecodeError:
            metrics = {}
        item = {
            "strategy": data["strategy"],
            "with_nav": (data["nav_count"] or 0) > 0,
            "acc": _number(data["acc_return"]),
            "annual": _number(data["annual_return"]),
            "first": data["first_date"],
            "last": data["last_date"],
        }
        products.append(item)
        product_sheet.append([
            data["prd_code"], data["name"], data["strategy"], data["manager"],
            data["company"], data["risk_level"], data["found_date"],
            data["nav_count"] or 0, data["first_date"], data["last_date"],
            _number(metrics.get("unit_net_value")),
            _number(metrics.get("acc_net_value")),
            _number(data["acc_return"]), _number(data["annual_return"]),
            _number(data["sharp"]), _number(data["calmar"]),
            _number(data["sortino"]),
            _number(metrics.get("draw_down_since_founded")),
            data["error"] or "",
        ])
    for cell in product_sheet[1]:
        cell.fill = header_fill
        cell.font = header_font
    product_sheet.freeze_panes = "A2"
    for index, width in enumerate(
        [12, 28, 13, 15, 26, 9, 12, 9, 12, 12, 10, 10, 10, 10, 9, 9, 9, 10, 14],
        1,
    ):
        product_sheet.column_dimensions[get_column_letter(index)].width = width

    strategy_sheet = workbook.create_sheet("策略业绩")
    strategy_sheet.append([
        "策略分类", "产品数", "有净值", "纳入年化(存续≥180天)",
        "年化中位数", "年化均值", "正收益占比",
    ])
    groups = {}
    for item in products:
        groups.setdefault(item["strategy"] or "未分类", []).append(item)
    for strategy, items in sorted(groups.items(), key=lambda pair: -len(pair[1])):
        with_nav = [item for item in items if item["with_nav"]]
        annuals = [
            item["annual"] for item in with_nav
            if item["annual"] is not None and (_days(item["first"], item["last"]) or 0) >= 180
        ]
        positive = [item for item in with_nav if item["acc"] is not None and item["acc"] > 0]
        strategy_sheet.append([
            strategy,
            len(items),
            len(with_nav),
            len(annuals),
            round(statistics.median(annuals), 4) if annuals else None,
            round(statistics.mean(annuals), 4) if annuals else None,
            round(len(positive) / len(with_nav), 4) if with_nav else None,
        ])
    for cell in strategy_sheet[1]:
        cell.fill = header_fill
        cell.font = header_font
    for index, width in enumerate([16, 10, 10, 20, 14, 14, 14], 1):
        strategy_sheet.column_dimensions[get_column_letter(index)].width = width

    path = ROOT / "data" / "雪球私募_全量汇总.xlsx"
    workbook.save(path)
    print(f"已导出: {path}")


def export_csv_files():
    conn = connect()
    data_dir = ROOT / "data"
    products_path = data_dir / "雪球私募_产品清单_全量.csv"
    nav_path = data_dir / "雪球私募_净值明细_全量.csv"
    product_sql = """
      SELECT p.prd_code,p.name,p.strategy,p.manager,p.company,p.risk_level,
             p.found_date,p.sources,p.invest_strategy,
             m.nav_count,m.first_date,m.last_date,m.acc_return,m.annual_return,
             m.sharp,m.alpha,m.beta,m.calmar,m.sortino,m.error
      FROM products p LEFT JOIN fund_meta m ON p.prd_code=m.prd_code
      ORDER BY p.prd_code
    """
    product_cols = [
        "产品码", "名称", "策略分类", "基金经理", "管理人公司", "风险等级",
        "成立日", "来源", "投资策略描述", "净值条数", "净值起始", "净值最新",
        "累计收益", "年化收益", "夏普", "Alpha", "Beta", "卡玛", "索提诺", "备注",
    ]
    with products_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(product_cols)
        writer.writerows(conn.execute(product_sql))

    nav_sql = """
      SELECT n.prd_code,p.name,p.strategy,n.nav_date,n.unit_nv,n.fac_nv,
             n.cum_ret,d.drawdown
      FROM nav_history n
      LEFT JOIN products p ON n.prd_code=p.prd_code
      LEFT JOIN drawdown_history d
        ON d.prd_code=n.prd_code AND d.nav_date=n.nav_date
      ORDER BY n.prd_code,n.nav_date
    """
    nav_cols = [
        "产品码", "名称", "策略分类", "净值日期", "单位净值",
        "复权净值", "累计收益率", "回撤率",
    ]
    with nav_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(nav_cols)
        writer.writerows(conn.execute(nav_sql))

    export_summary_xlsx(conn)
    conn.close()
    print(f"已导出: {products_path}")
    print(f"已导出: {nav_path}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=[
            "build", "enrich", "overview", "archives", "nav",
            "normalize", "verify", "export",
        ],
    )
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.command == "build":
        build_pool()
    elif args.command == "enrich":
        enrich_products()
    elif args.command == "overview":
        enrich_overview()
    elif args.command == "archives":
        enrich_archives()
    elif args.command == "nav":
        crawl_nav(args.limit)
    elif args.command == "normalize":
        normalize_codes()
    elif args.command == "verify":
        verify()
    elif args.command == "export":
        export_csv_files()


if __name__ == "__main__":
    main()
