"""Supplement private-fund details and the latest 10 NAV rows per product.

The public product detail page exposes company/manager information and a
"历史净值/分红" table containing the latest 10 records. The table's getNavData
request has no exposed history pagination, so this tool does not claim to
retrieve the complete NAV history back to inception.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from browser_crawl import check_response, find_browser
from glyph_decoder import decode_glyph_images
from nuxt_payload import extract_funds, parse_html

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB_PATH = DATA / "funds.db"
CDP_DEFAULT = "http://127.0.0.1:9222"


def stamp() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS nav_history (
        fund_id TEXT, price_date TEXT, nav TEXT, cumulative_nav TEXT,
        cumulative_nav_no_reinvest TEXT, pct_change TEXT, source_url TEXT,
        captured_at TEXT, PRIMARY KEY (fund_id, price_date))"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS private_detail_progress (
        fund_id TEXT PRIMARY KEY, status TEXT, nav_rows INTEGER,
        error TEXT, captured_at TEXT)"""
    )
    conn.commit()


def product_record(page, fund_id: str) -> dict:
    records = extract_funds(parse_html(page.content()))
    for record in records:
        if str(record.get("fund_id", "")) == fund_id:
            return record
    return {}


def open_history_tab(page) -> None:
    tab = page.locator("h2.xp-nav-item", has_text="历史净值/分红")
    if tab.count() == 0:
        raise RuntimeError("详情页未找到“历史净值/分红”页签")
    tab.first.scroll_into_view_if_needed()
    tab.first.click()
    page.wait_for_timeout(1500)


def extract_history_rows(page, fund_id: str, timeout_ms: int) -> list[dict]:
    deadline = time.monotonic() + timeout_ms / 1000
    rows: list[dict] = []
    while time.monotonic() < deadline:
        rows = page.evaluate(
            """fundId => {
              const tables = [...document.querySelectorAll('.el-table')].filter(
                table => table.getBoundingClientRect().height > 0
                  && table.innerText.includes('净值日期')
                  && table.innerText.includes('单位净值')
              );
              const table = tables[tables.length - 1];
              if (!table) return [];
              return [...table.querySelectorAll('.el-table__body tr')].map(row => {
                const cells = [...row.querySelectorAll('td')];
                function visibleImages(cell) {
                  if (!cell) return [];
                  return [...cell.querySelectorAll('img')]
                    .filter(img => {
                      const style = getComputedStyle(img);
                      const rect = img.getBoundingClientRect();
                      return style.visibility === 'visible'
                        && style.display !== 'none'
                        && Number(style.opacity || 1) > 0.5
                        && rect.width >= 4;
                    })
                    .map(img => img.src);
                }
                return {
                  fundId,
                  date: cells[0] ? cells[0].innerText.trim() : '',
                  nav_images: visibleImages(cells[1]),
                  cumulative_images: visibleImages(cells[2]),
                  cumulative_no_reinvest_images: visibleImages(cells[4]),
                  pct_change: cells.length >= 6
                    ? cells[cells.length - 1].innerText.trim() : ''
                };
              });
            }""",
            fund_id,
        )
        if rows:
            break
        page.wait_for_timeout(250)
    return rows


def decode_history_rows(rows: list[dict]) -> list[dict]:
    decoded = []
    for row in rows:
        date = row.get("date", "")
        nav = decode_glyph_images(row.get("nav_images") or [])
        cumulative = decode_glyph_images(row.get("cumulative_images") or [])
        cumulative_no_reinvest = decode_glyph_images(
            row.get("cumulative_no_reinvest_images") or []
        )
        if not date or not nav:
            continue
        decoded.append(
            {
                "fund_id": row["fundId"],
                "price_date": date,
                "nav": nav[0],
                "cumulative_nav": cumulative[0] if cumulative else "",
                "cumulative_nav_no_reinvest": (
                    cumulative_no_reinvest[0] if cumulative_no_reinvest else ""
                ),
                "pct_change": row.get("pct_change", ""),
            }
        )
    return decoded


def crawl_one(page, conn: sqlite3.Connection, fund_id: str, timeout_ms: int) -> int:
    captured_at = stamp()
    url = f"https://dc.simuwang.com/product/{fund_id}.html"
    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    check_response(response, page)
    page.wait_for_timeout(1200)

    record = product_record(page, fund_id)
    if record:
        conn.execute(
            """UPDATE funds SET
                 company_name=COALESCE(NULLIF(?,''),company_name),
                 manager_name=COALESCE(NULLIF(?,''),manager_name),
                 captured_at=?
               WHERE fund_id=?""",
            (
                record.get("trust_name") or record.get("advisor_name") or "",
                record.get("managers_name") or "",
                captured_at,
                fund_id,
            ),
        )

    open_history_tab(page)
    history = decode_history_rows(
        extract_history_rows(page, fund_id, timeout_ms)
    )
    if not history:
        raise RuntimeError("历史净值表没有可解析记录")

    for row in history:
        conn.execute(
            """INSERT INTO nav_history
            (fund_id, price_date, nav, cumulative_nav,
             cumulative_nav_no_reinvest, pct_change, source_url, captured_at)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(fund_id, price_date) DO UPDATE SET
                nav=excluded.nav,
                cumulative_nav=excluded.cumulative_nav,
                cumulative_nav_no_reinvest=excluded.cumulative_nav_no_reinvest,
                pct_change=excluded.pct_change,
                source_url=excluded.source_url,
                captured_at=excluded.captured_at""",
            (
                row["fund_id"],
                row["price_date"],
                row["nav"],
                row["cumulative_nav"],
                row["cumulative_nav_no_reinvest"],
                row["pct_change"],
                url,
                captured_at,
            ),
        )
    latest = history[0]
    conn.execute(
        """INSERT INTO nav_snapshot
        (fund_id, price_date, nav, cumulative_nav, nav_is_public,
         source_url, captured_at)
        VALUES (?,?,?,?,1,?,?)
        ON CONFLICT(fund_id, price_date) DO UPDATE SET
            nav=excluded.nav,
            cumulative_nav=excluded.cumulative_nav,
            nav_is_public=1,
            source_url=excluded.source_url,
            captured_at=excluded.captured_at""",
        (
            fund_id,
            latest["price_date"],
            latest["nav"],
            latest["cumulative_nav"],
            url,
            captured_at,
        ),
    )
    conn.execute(
        """INSERT INTO private_detail_progress
        VALUES (?,?,?,?,?) ON CONFLICT(fund_id) DO UPDATE SET
            status=excluded.status, nav_rows=excluded.nav_rows,
            error=excluded.error, captured_at=excluded.captured_at""",
        (fund_id, "success", len(history), "", captured_at),
    )
    conn.commit()
    return len(history)


def crawl_one_with_retry(
    page, conn: sqlite3.Connection, fund_id: str, timeout_ms: int, attempts: int = 3
) -> int:
    """单只产品失败后重新加载页面重试。

    站点在连续请求后会偶发返回「表格存在但行未渲染/图片未就绪」的状态，
    单独访问同一产品则完全正常（实测 HF000018Z4 单独复现时 10 行齐全）。
    重试可自愈这类瞬时问题，避免把偶发失败误判为认证失效。

    若检测到安全验证弹窗则立即放弃、不做重试——那是需要人工处理的边界。
    """
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return crawl_one(page, conn, fund_id, timeout_ms)
        except Exception as exc:
            last_exc = exc
            conn.rollback()
            if detect_challenge(page):
                raise
            if attempt < attempts:
                wait_ms = 2000 * attempt
                print(
                    f"      第 {attempt} 次失败（{type(exc).__name__}），"
                    f"{wait_ms}ms 后重试",
                    flush=True,
                )
                page.wait_for_timeout(wait_ms)
    assert last_exc is not None
    raise last_exc


def export_history(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        """SELECT fund_id, price_date, nav, cumulative_nav,
                  cumulative_nav_no_reinvest, pct_change, source_url, captured_at
           FROM nav_history ORDER BY fund_id, price_date DESC"""
    ).fetchall()
    columns = [
        "fund_id", "price_date", "nav", "cumulative_nav",
        "cumulative_nav_no_reinvest", "pct_change", "source_url", "captured_at",
    ]
    with (DATA / "private_nav_history_latest10.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)
    return len(rows)


CHALLENGE_HINT = re.compile(r"安全验证|验证码|身份验证|人机验证|请完成验证|异常浏览")


def detect_challenge(page) -> str:
    """只读探测站点是否弹出了安全验证/拦截弹窗。

    只做 DOM 查询，不点击、不关闭、不尝试绕过。命中即返回描述，
    供主循环立即停止，避免继续对站点发起无效请求。
    """
    try:
        info = page.evaluate(
            """() => {
              const visible = (e) => e.getBoundingClientRect().height > 0;
              const dlg = [...document.querySelectorAll('[role=dialog]')].filter(visible);
              const ov = [...document.querySelectorAll('.el-overlay')].filter(visible);
              const text = dlg
                .map((e) => (e.getAttribute('aria-label') || '') + ' ' + (e.innerText || ''))
                .join(' ')
                .replace(/\\s+/g, ' ')
                .trim();
              return { dialogs: dlg.length, overlays: ov.length, text: text.slice(0, 240) };
            }"""
        )
    except Exception:
        return ""
    if not info or (not info.get("dialogs") and not info.get("overlays")):
        return ""
    text = info.get("text") or ""
    if CHALLENGE_HINT.search(text):
        return f"检测到站点安全验证弹窗：{text[:100]}"
    if info.get("dialogs"):
        return f"检测到拦截弹窗：{text[:100]}"
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(
        description="补齐私募产品公司、经理和最新 10 条历史净值"
    )
    parser.add_argument("--cdp-url", default=CDP_DEFAULT)
    parser.add_argument("--browser")
    parser.add_argument("--profile", default=str(ROOT / ".browser-profile"))
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--limit", type=int, default=0,
                        help="本段最多处理的产品数（分段采集用，0 表示不限制）")
    parser.add_argument("--delay", type=float, default=1.5)
    parser.add_argument("--retries", type=int, default=3,
                        help="单只产品最多尝试次数（含首次），用于自愈瞬时失败")
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--restart", action="store_true")
    args = parser.parse_args()

    from playwright.sync_api import sync_playwright

    conn = sqlite3.connect(Path(args.db).expanduser().resolve())
    ensure_tables(conn)
    query = """SELECT f.fund_id FROM funds f
               LEFT JOIN private_detail_progress p ON p.fund_id=f.fund_id
               WHERE f.fund_type='私募'
                 AND (? OR p.status IS NULL OR p.status!='success')
               ORDER BY f.fund_id"""
    if args.limit:
        query += f" LIMIT {args.limit}"
    fund_ids = [row[0] for row in conn.execute(query, (1 if args.restart else 0,))]
    print(f"待处理 {len(fund_ids)} 只产品")

    ok = failed = 0
    streak = 0
    aborted = ""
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

        for index, fund_id in enumerate(fund_ids, 1):
            # 先只读探测验证弹窗：命中即整段停止，不等超时累积
            guard = detect_challenge(page)
            if guard:
                aborted = (
                    f"{guard}。请在 Chrome 窗口完成验证后重跑本命令，"
                    f"已成功的产品会自动跳过、从断点续采。"
                )
                print(aborted, flush=True)
                break
            try:
                count = crawl_one_with_retry(
                    page, conn, fund_id, args.timeout * 1000, args.retries
                )
                ok += 1
                streak = 0
                print(f"  [{index}/{len(fund_ids)}] {fund_id}: {count} rows", flush=True)
            except Exception as exc:
                failed += 1
                streak += 1
                conn.rollback()
                conn.execute(
                    """INSERT INTO private_detail_progress
                    VALUES (?,?,?,?,?) ON CONFLICT(fund_id) DO UPDATE SET
                        status=excluded.status, error=excluded.error,
                        captured_at=excluded.captured_at""",
                    (fund_id, "failed", 0, f"{type(exc).__name__}: {exc}", stamp()),
                )
                conn.commit()
                print(f"  [{index}/{len(fund_ids)}] {fund_id}: {exc}", flush=True)
                # 登录/认证失效或被限流时，后续产品会连续失败。这里主动止损，
                # 避免对站点发起数千次无效请求；已成功的进度保留，可重跑续采。
                if streak >= 6:
                    aborted = (
                        f"连续 {streak} 只产品重试后仍失败，疑似登录/合格投资者认证失效、"
                        f"被限流或站点结构变化，已停止。修复后重跑即可从断点续采。"
                    )
                    print(aborted, flush=True)
                    break
            page.wait_for_timeout(int(max(0.8, args.delay) * 1000))

    history_rows = export_history(conn)
    remaining = conn.execute(
        """SELECT COUNT(*) FROM funds f
           LEFT JOIN private_detail_progress p ON p.fund_id=f.fund_id
           WHERE f.fund_type='私募' AND (p.status IS NULL OR p.status!='success')"""
    ).fetchone()[0]
    report = {
        "finished_at": stamp(),
        "processed": len(fund_ids),
        "success": ok,
        "failed": failed,
        "history_rows": history_rows,
        "remaining": remaining,
        "aborted": aborted,
        "scope": "latest 10 exposed NAV rows per product",
    }
    (DATA / "detail_crawl_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    conn.close()
    print(
        f"本段结束：成功 {ok}、失败 {failed}、剩余未采 {remaining} 只"
        + (f"｜中断原因：{aborted}" if aborted else ""),
        flush=True,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
