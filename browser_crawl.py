"""浏览器分页采集私募排排网私募产品的公开快照。

适用场景
--------
``crawl_funds.py`` 直接读取服务端渲染的公开榜单，不需要浏览器，但每个筛选页
只能拿到第一页 50 条。本脚本让官方页面自行完成分页和响应解码，再读取页面已经
交给前端的数据。脚本不解密响应、不伪造登录态、不绕过验证码或合格投资者认证。

推荐流程
--------
1. 运行 ``python browser_crawl.py login``，在打开的 Chrome 中人工登录并完成
   页面要求的认证，然后回到命令行按 Enter。
2. 运行 ``python browser_crawl.py crawl``。脚本会从私募排行页面逐页采集，并写入
   ``data/funds.db``、``data/browser_private_funds.csv`` 和
   ``data/browser_private_nav.csv``。

若站点返回 403、验证码或要求重新认证，脚本会停止。请不要用自动化绕过这些限制。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from glyph_decoder import decode_glyph_images
from nuxt_payload import extract_funds, extract_paging, parse_html

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DEFAULT_DB = DATA / "funds.db"
DEFAULT_PROFILE = ROOT / ".browser-profile"
DEFAULT_URLS = [
    f"https://dc.simuwang.com/smph/a{i}"
    for i in range(5)
]
CDP_DEFAULT = "http://127.0.0.1:9222"
CHROME_CANDIDATES = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
)

FUND_COLUMNS = [
    "fund_id",
    "fund_type",
    "fund_name",
    "fund_short_name",
    "register_number",
    "strategy",
    "first_strategy",
    "second_strategy",
    "third_strategy",
    "substrategy",
    "fund_status",
    "inception_date",
    "risk_level",
    "company_name",
    "manager_name",
    "is_sale",
    "source_url",
    "captured_at",
]
NAV_COLUMNS = [
    "fund_id",
    "price_date",
    "nav",
    "cumulative_nav",
    "nav_is_public",
    "source_url",
    "captured_at",
]
NUMERIC_RE = re.compile(r"^-?\d+(?:\.\d+)?$")

# 页面会在响应解码后自行调用 JSON.parse。这里只保存已经交给页面的榜单列表，
# 不接触密钥、密文生成或认证判断。
CAPTURE_SCRIPT = r"""
(() => {
  if (window.__PPW_CAPTURE_V1__) return;
  const state = {rankings: [], seen: new Set()};
  window.__PPW_CAPTURE_V1__ = state;

  function accept(value) {
    if (!value || typeof value !== "object") return;
    const candidates = [value, value.data, value.data && value.data.data,
                        value.result, value.result && value.result.data];
    for (const item of candidates) {
      if (!item || !Array.isArray(item.list) || !item.list.length) continue;
      if (!item.list.some(x => x && typeof x === "object" && "fund_id" in x)) continue;
      const ids = item.list.map(x => String(x.fund_id || "")).filter(Boolean);
      const signature = [item.total, item.pages, ids[0], ids[ids.length - 1],
                         ids.length].join("|");
      if (state.seen.has(signature)) return;
      state.seen.add(signature);
      state.rankings.push({
        total: item.total,
        pages: item.pages,
        price_date: item.price_date || "",
        list: item.list,
        captured_at: Date.now()
      });
      return;
    }
  }

  const originalParse = JSON.parse;
  JSON.parse = function () {
    const value = originalParse.apply(this, arguments);
    try { accept(value); } catch (_) {}
    return value;
  };
})();
"""


def utc_stamp() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def text_value(record: dict, *keys: str) -> Any:
    for key in keys:
        value = record.get(key)
        if value not in (None, "", []):
            return value
    return ""


def normalize_fund(record: dict, source_url: str, stamp: str) -> dict:
    fund_id = str(record.get("fund_id", ""))
    managers = record.get("linkmanagerlist") or []
    manager_names = [
        str(item.get("personnel_name") or item.get("managers_name") or "").strip()
        for item in managers
        if isinstance(item, dict)
    ]
    manager_names = [name for name in manager_names if name]
    return {
        "fund_id": fund_id,
        "fund_type": "私募" if fund_id.startswith("HF") else
                     ("公募" if fund_id.startswith("MF") else "其他"),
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
        "company_name": text_value(
            record,
            "company_name",
            "company_short_name",
            "advisor_name",
            "trust_name",
        ),
        "manager_name": text_value(
            record, "managers_name", "personnel_name"
        ) or "、".join(manager_names),
        "is_sale": text_value(record, "is_sale"),
        "source_url": source_url,
        "captured_at": stamp,
    }


def normalize_nav(
    record: dict,
    source_url: str,
    stamp: str,
    decoded_nav: str = "",
) -> dict:
    raw_nav = str(text_value(record, "nav"))
    nav = decoded_nav or raw_nav
    if "<img" in nav.lower():
        nav = "解析失败"
    return {
        "fund_id": str(record.get("fund_id", "")),
        "price_date": text_value(record, "price_date"),
        "nav": nav,
        "cumulative_nav": str(text_value(record, "cumulative_nav")),
        "nav_is_public": int(bool(NUMERIC_RE.fullmatch(nav))),
        "source_url": source_url,
        "captured_at": stamp,
    }


def ensure_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS funds (
        fund_id TEXT PRIMARY KEY, fund_type TEXT, fund_name TEXT,
        fund_short_name TEXT, register_number TEXT, strategy TEXT,
        first_strategy TEXT, second_strategy TEXT, third_strategy TEXT,
        substrategy TEXT, fund_status TEXT, inception_date TEXT,
        risk_level TEXT, company_name TEXT, manager_name TEXT, is_sale TEXT,
        source_url TEXT, captured_at TEXT)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS nav_snapshot (
        fund_id TEXT, price_date TEXT, nav TEXT, cumulative_nav TEXT,
        nav_is_public INTEGER, source_url TEXT, captured_at TEXT,
        PRIMARY KEY (fund_id, price_date))"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS browser_crawl_progress (
        url TEXT PRIMARY KEY, completed_pages INTEGER, total INTEGER,
        pages INTEGER, captured_at TEXT, complete INTEGER, error TEXT)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS browser_capture_errors (
        url TEXT, page_no INTEGER, error TEXT, captured_at TEXT)"""
    )
    conn.commit()
    return conn


def find_browser(override: str | None) -> Path:
    if override:
        path = Path(override).expanduser().resolve()
        if path.exists():
            return path
        raise FileNotFoundError(f"浏览器不存在: {path}")
    for path in CHROME_CANDIDATES:
        if path.exists():
            return path
    raise FileNotFoundError(
        "未找到 Chrome/Edge。请用 --browser 指定浏览器可执行文件。"
    )


def check_response(response, page) -> None:
    if response is None:
        raise RuntimeError("页面没有返回 HTTP 响应")
    if response.status in (401, 403, 429):
        body = page.locator("body").inner_text(timeout=3000)[:300]
        raise RuntimeError(
            f"站点返回 HTTP {response.status}，可能需要人工登录或触发了限流；"
            f"脚本已停止。页面内容: {body!r}"
        )
    if response.status >= 400:
        raise RuntimeError(f"页面返回 HTTP {response.status}")


def page_rankings(page) -> list[dict]:
    captured = page.evaluate(
        "() => (window.__PPW_CAPTURE_V1__ && "
        "window.__PPW_CAPTURE_V1__.rankings) || []"
    )
    return captured if isinstance(captured, list) else []


def reset_capture(page) -> None:
    page.evaluate(
        """() => {
          if (window.__PPW_CAPTURE_V1__) {
            window.__PPW_CAPTURE_V1__.rankings = [];
            window.__PPW_CAPTURE_V1__.seen = new Set();
          }
        }"""
    )


def latest_ranking(page) -> dict | None:
    rankings = page_rankings(page)
    return rankings[-1] if rankings else None


def ranking_from_ssr(page) -> dict | None:
    root = parse_html(page.content())
    records = extract_funds(root)
    paging = extract_paging(root)
    if not records:
        return None
    return {
        "total": paging.get("total"),
        "pages": paging.get("pages"),
        "price_date": paging.get("price_date", ""),
        "list": records,
        "captured_at": int(time.time() * 1000),
    }


def wait_for_new_page(page, old_signature: tuple, timeout_ms: int) -> dict:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        current = latest_ranking(page)
        if current:
            ids = [
                str(x.get("fund_id", ""))
                for x in current.get("list", [])
                if isinstance(x, dict)
            ]
            signature = (
                current.get("total"),
                current.get("pages"),
                ids[0] if ids else "",
                ids[-1] if ids else "",
                len(ids),
            )
            if signature != old_signature:
                return current
        page.wait_for_timeout(250)
    raise TimeoutError(
        "等待分页数据超时。页面可能要求登录、认证、验证码，或分页控件已变化。"
    )


def extract_rank_navs(
    page,
    expected_ids: list[str],
    timeout_ms: int,
) -> dict[str, tuple[str, float]]:
    """Read visible NAV glyphs from rendered table rows."""
    expected = set(expected_ids)
    deadline = time.monotonic() + timeout_ms / 1000
    rank_rows_script = """() => [...document.querySelectorAll('tr')]
      .map(row => {
        const link = row.querySelector('a[href*="/product/HF"]');
        const firstCell = row.querySelector('td');
        if (!link || !firstCell) return null;
        const match = link.getAttribute('href').match(/HF[^./]+/);
        const images = [...firstCell.querySelectorAll('img')]
          .filter(img => {
            const style = getComputedStyle(img);
            const rect = img.getBoundingClientRect();
            return style.visibility === 'visible'
              && style.display !== 'none'
              && Number(style.opacity || 1) > 0.5
            // Tiny 1px glyphs are page decoys; visible NAV slices are 8px+.
            && rect.width >= 4;
          })
          .sort((a, b) => (
            a.getBoundingClientRect().left
            - b.getBoundingClientRect().left
          ))
          .map(img => img.src);
        return {
          fundId: match ? match[0] : "",
          images
        };
      })
      .filter(Boolean)"""
    rows: list[dict] = []
    while time.monotonic() < deadline:
        rows = page.evaluate(rank_rows_script)
        visible_ids = {row["fundId"] for row in rows if row["fundId"]}
        if len(expected & visible_ids) >= min(5, len(expected)):
            # Vue replaces table rows asynchronously; wait for transition layers
            # and decoy glyph state to settle before reading pixels.
            page.wait_for_timeout(600)
            rows = page.evaluate(rank_rows_script)
            break
        page.wait_for_timeout(250)
    else:
        raise TimeoutError("表格已返回数据，但页面行未及时更新")

    decoded: dict[str, tuple[str, float]] = {}
    for row in rows:
        fund_id = row.get("fundId", "")
        images = row.get("images", [])
        if not fund_id or not images:
            continue
        result = decode_glyph_images(images)
        if result:
            decoded[fund_id] = result
    return decoded


def signature_of(payload: dict | None) -> tuple:
    if not payload:
        return ()
    ids = [
        str(x.get("fund_id", ""))
        for x in payload.get("list", [])
        if isinstance(x, dict)
    ]
    return (
        payload.get("total"),
        payload.get("pages"),
        ids[0] if ids else "",
        ids[-1] if ids else "",
        len(ids),
    )


def click_next(page, timeout_ms: int) -> dict:
    before = signature_of(latest_ranking(page))
    candidates = [
        page.locator(".el-pagination button.btn-next"),
        page.locator(".el-pagination .btn-next"),
        page.locator("button.btn-next"),
        page.get_by_role("button", name="下一页", exact=True),
        page.get_by_text("下一页", exact=True),
    ]
    for locator in candidates:
        try:
            if locator.count() == 0:
                continue
            target = locator.last
            if target.get_attribute("disabled") is not None:
                continue
            classes = target.get_attribute("class") or ""
            if "is-disabled" in classes or "disabled" in classes:
                continue
            target.scroll_into_view_if_needed()
            target.click(timeout=5000)
            return wait_for_new_page(page, before, timeout_ms)
        except Exception:
            continue
    raise RuntimeError(
        "没有找到可用的“下一页”控件，无法继续。若页面已要求登录/认证，"
        "请先运行 login 子命令完成人工认证。"
    )


def goto_page_one(page, url: str, timeout_ms: int) -> tuple[object | None, dict | None]:
    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    check_response(response, page)
    page.wait_for_timeout(1500)
    # 推荐位和主榜单可能都带 list。SSR 解析会选择记录最多、total 最大的对象，
    # 因此首页优先使用 SSR 结果；后续分页再使用浏览器捕获的新响应。
    payload = ranking_from_ssr(page) or latest_ranking(page)
    return response, payload


def save_page(
    conn: sqlite3.Connection,
    payload: dict,
    page_no: int,
    source_url: str,
    stamp: str,
    decoded_navs: dict[str, tuple[str, float]] | None = None,
) -> tuple[int, int, int]:
    private = [
        record
        for record in payload.get("list", [])
        if isinstance(record, dict)
        and str(record.get("fund_id", "")).startswith("HF")
    ]
    public_nav = 0
    restricted_nav = 0
    decoded_navs = decoded_navs or {}
    for record in private:
        fund = normalize_fund(record, f"{source_url} (page {page_no})", stamp)
        decoded = decoded_navs.get(str(record.get("fund_id", "")), ("", 0.0))
        nav = normalize_nav(
            record,
            f"{source_url} (page {page_no})",
            stamp,
            decoded_nav=decoded[0],
        )
        conn.execute(
            """INSERT INTO funds VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(fund_id) DO UPDATE SET
                fund_type=excluded.fund_type,
                fund_name=excluded.fund_name,
                fund_short_name=excluded.fund_short_name,
                register_number=excluded.register_number,
                strategy=excluded.strategy,
                first_strategy=excluded.first_strategy,
                second_strategy=excluded.second_strategy,
                third_strategy=excluded.third_strategy,
                substrategy=excluded.substrategy,
                fund_status=excluded.fund_status,
                inception_date=excluded.inception_date,
                risk_level=excluded.risk_level,
                company_name=CASE
                    WHEN company_name IS NULL OR company_name=''
                    THEN excluded.company_name ELSE company_name END,
                manager_name=CASE
                    WHEN manager_name IS NULL OR manager_name=''
                    THEN excluded.manager_name ELSE manager_name END,
                is_sale=excluded.is_sale,
                source_url=excluded.source_url,
                captured_at=excluded.captured_at""",
            tuple(fund.get(name, "") for name in FUND_COLUMNS),
        )
        if nav["price_date"] or nav["nav"]:
            conn.execute(
                """INSERT INTO nav_snapshot
                (fund_id, price_date, nav, cumulative_nav, nav_is_public,
                 source_url, captured_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(fund_id, price_date) DO UPDATE SET
                    nav=CASE WHEN excluded.nav_is_public >= nav_is_public
                             THEN excluded.nav ELSE nav END,
                    cumulative_nav=CASE WHEN excluded.nav_is_public >= nav_is_public
                                        THEN excluded.cumulative_nav
                                        ELSE cumulative_nav END,
                    nav_is_public=MAX(nav_is_public, excluded.nav_is_public),
                    source_url=excluded.source_url,
                    captured_at=excluded.captured_at
                """,
                tuple(nav.get(name, "") for name in NAV_COLUMNS),
            )
            if nav["nav_is_public"]:
                public_nav += 1
            else:
                restricted_nav += 1
    conn.commit()
    return len(private), public_nav, restricted_nav


def acquire_payloads(
    conn: sqlite3.Connection,
    page,
    url: str,
    start_page: int,
    max_pages: int,
    delay_seconds: float,
    timeout_ms: int,
    resume: bool,
) -> dict:
    stamp = utc_stamp()
    reset_capture(page)
    _, payload = goto_page_one(page, url, timeout_ms)
    if not payload:
        raise RuntimeError(
            "页面没有返回可识别的榜单数据。若需要登录，请先运行 login。"
        )

    total = int(payload.get("total") or 0)
    page_count = int(payload.get("pages") or 0)
    if page_count <= 0 and total:
        page_count = (total + len(payload.get("list", [])) - 1) // max(
            1, len(payload.get("list", []))
        )
    if max_pages:
        page_count = min(page_count, max_pages)

    saved = 0
    private_seen: set[str] = set()
    public_nav = 0
    restricted_nav = 0
    if resume:
        row = conn.execute(
            "SELECT completed_pages FROM browser_crawl_progress WHERE url=?",
            (url,),
        ).fetchone()
        # 页面首次加载仍从第 1 页开始；已完成页只用于判断是否可提前结束。
        completed_pages = int(row[0]) if row else 0
    else:
        completed_pages = 0
        conn.execute("DELETE FROM browser_crawl_progress WHERE url=?", (url,))
        conn.commit()

    effective_start_page = max(1, start_page, completed_pages + 1)
    if effective_start_page > 1:
        print(f"续爬：前 {effective_start_page - 1} 页已存在，从第 {effective_start_page} 页开始保存")

    for page_no in range(1, page_count + 1):
        if page_no > 1:
            page.wait_for_timeout(int(delay_seconds * 1000))
            payload = click_next(page, timeout_ms)
        if page_no < effective_start_page:
            continue

        private_count, public_count, restricted_count = save_page(
            conn,
            payload,
            page_no,
            url,
            stamp,
            decoded_navs=extract_rank_navs(
                page,
                [
                    str(item.get("fund_id", ""))
                    for item in payload.get("list", [])
                    if isinstance(item, dict)
                ],
                timeout_ms,
            ),
        )
        records = payload.get("list", [])
        private_seen.update(
            str(x.get("fund_id"))
            for x in records
            if isinstance(x, dict)
            and str(x.get("fund_id", "")).startswith("HF")
        )
        saved += private_count
        public_nav += public_count
        restricted_nav += restricted_count
        conn.execute(
            """INSERT INTO browser_crawl_progress
            (url, completed_pages, total, pages, captured_at, complete, error)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(url) DO UPDATE SET
                completed_pages=excluded.completed_pages,
                total=excluded.total, pages=excluded.pages,
                captured_at=excluded.captured_at,
                complete=excluded.complete, error=excluded.error""",
            (url, page_no, total, page_count, stamp, 0, ""),
        )
        conn.commit()
        print(
            f"  [{page_no}/{page_count}] 私募 {private_count} 只，"
            f"累计去重 {len(private_seen)} 只"
        )

    unique_in_db = conn.execute(
        "SELECT COUNT(DISTINCT fund_id) FROM funds WHERE fund_id LIKE 'HF%'"
    ).fetchone()[0]
    complete = (
        page_count == int(payload.get("pages") or 0)
        if total and page_count == payload.get("pages")
        else False
    )
    conn.execute(
        """UPDATE browser_crawl_progress
        SET completed_pages=?, total=?, pages=?, captured_at=?, complete=?, error=''
        WHERE url=?""",
        (page_count, total, page_count, stamp, int(complete), url),
    )
    conn.commit()
    return {
        "total_reported": total,
        "pages_reported": page_count,
        "private_rows_seen": saved,
        "unique_private_funds": unique_in_db,
        "public_nav_rows": public_nav,
        "restricted_nav_rows": restricted_nav,
        "complete": complete,
        "captured_at": stamp,
    }


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    for attempt in range(3):
        try:
            with path.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(
                    fh, fieldnames=columns, extrasaction="ignore"
                )
                writer.writeheader()
                writer.writerows(rows)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.5)


def export_private(conn: sqlite3.Connection) -> dict:
    funds = [
        dict(zip(FUND_COLUMNS, row))
        for row in conn.execute(
            f"SELECT {','.join(FUND_COLUMNS)} FROM funds "
            "WHERE fund_type='私募' ORDER BY fund_id"
        )
    ]
    navs = [
        dict(zip(NAV_COLUMNS, row))
        for row in conn.execute(
            f"SELECT {','.join(NAV_COLUMNS)} FROM nav_snapshot "
            "WHERE fund_id LIKE 'HF%' ORDER BY fund_id, price_date"
        )
    ]
    numeric_navs = [row for row in navs if int(row["nav_is_public"]) == 1]
    wide_columns = [
        "fund_id", "fund_name", "fund_short_name", "register_number",
        "first_strategy", "second_strategy", "third_strategy",
        "company_name", "manager_name", "fund_status", "inception_date",
        "risk_level", "nav", "price_date", "nav_is_public",
        "source_url", "captured_at",
    ]
    wide_rows = [
        dict(zip(wide_columns, row))
        for row in conn.execute(
            """SELECT f.fund_id, f.fund_name, f.fund_short_name,
                      f.register_number, f.first_strategy, f.second_strategy,
                      f.third_strategy, f.company_name, f.manager_name,
                      f.fund_status, f.inception_date, f.risk_level,
                      n.nav, n.price_date, n.nav_is_public,
                      n.source_url, n.captured_at
               FROM funds f
               JOIN nav_snapshot n ON n.fund_id=f.fund_id
               WHERE f.fund_type='私募' AND n.nav_is_public=1
               ORDER BY f.first_strategy, f.fund_id"""
        )
    ]
    write_csv(DATA / "browser_private_funds.csv", FUND_COLUMNS, funds)
    write_csv(DATA / "browser_private_nav.csv", NAV_COLUMNS, navs)
    write_csv(
        DATA / "browser_private_nav_numeric.csv",
        NAV_COLUMNS,
        numeric_navs,
    )
    write_csv(DATA / "private_products_nav.csv", wide_columns, wide_rows)
    return {
        "funds": funds,
        "navs": navs,
        "numeric_navs": numeric_navs,
        "wide_rows": wide_rows,
    }


def extract_product_nav(page, fund_id: str, timeout_ms: int) -> dict | None:
    url = f"https://dc.simuwang.com/product/{fund_id}.html"
    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    check_response(response, page)
    page.wait_for_timeout(1800)
    data = page.evaluate(
        """() => {
          const label = [...document.querySelectorAll('div')].find(
            el => String(el.className).includes('c-black/80')
              && el.textContent.trim().startsWith('单位净值')
          );
          if (!label || !label.parentElement) return null;
          const container = label.parentElement;
          const glyphHost = container.querySelector('.font-DIN');
          if (!glyphHost) return null;
          const contextText = container.parentElement
            ? container.parentElement.innerText : container.innerText;
          const date = (contextText.match(/\\d{4}-\\d{2}-\\d{2}/) || [''])[0];
          return {
            date,
            images: [...glyphHost.querySelectorAll('img')]
              .map(img => {
                const style = getComputedStyle(img);
                const rect = img.getBoundingClientRect();
                return {
                  src: img.src,
                  width: rect.width,
                  opacity: style.opacity,
                  visibility: style.visibility,
                  display: style.display
                };
              })
              .filter(item => item.visibility === 'visible'
                && item.display !== 'none'
                && Number(item.opacity || 1) > 0.5
                && item.width >= 4)
              .map(item => item.src)
          };
        }"""
    )
    if not data:
        return None
    decoded = decode_glyph_images(data.get("images") or [])
    if not decoded:
        return None
    return {
        "fund_id": fund_id,
        "price_date": data.get("date", ""),
        "nav": decoded[0],
        "source_url": url,
    }


def supplement_missing_navs(
    conn: sqlite3.Connection,
    page,
    delay_seconds: float,
    timeout_ms: int,
) -> list[dict]:
    missing = [
        row[0]
        for row in conn.execute(
            """SELECT f.fund_id FROM funds f
            WHERE f.fund_type='私募'
              AND NOT EXISTS (
                SELECT 1 FROM nav_snapshot n
                WHERE n.fund_id=f.fund_id AND n.nav_is_public=1
              )
            ORDER BY f.fund_id"""
        )
    ]
    results = []
    stamp = utc_stamp()
    for index, fund_id in enumerate(missing, 1):
        try:
            item = extract_product_nav(page, fund_id, timeout_ms)
            if not item or not item.get("price_date"):
                raise RuntimeError("详情页未显示可解析的单位净值")
            conn.execute(
                """INSERT INTO nav_snapshot
                (fund_id, price_date, nav, cumulative_nav, nav_is_public,
                 source_url, captured_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(fund_id, price_date) DO UPDATE SET
                    nav=excluded.nav,
                    nav_is_public=excluded.nav_is_public,
                    source_url=excluded.source_url,
                    captured_at=excluded.captured_at
                """,
                (
                    fund_id,
                    item["price_date"],
                    item["nav"],
                    "",
                    1,
                    item["source_url"],
                    stamp,
                ),
            )
            conn.commit()
            results.append({"ok": True, **item})
            print(f"  [{index}/{len(missing)}] {fund_id}: {item['nav']}")
        except Exception as exc:
            conn.rollback()
            results.append(
                {
                    "ok": False,
                    "fund_id": fund_id,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            print(f"  [{index}/{len(missing)}] {fund_id}: 失败 {exc}")
        page.wait_for_timeout(int(max(1.0, delay_seconds) * 1000))
    return results


def cmd_login(args) -> int:
    from playwright.sync_api import sync_playwright

    browser_path = find_browser(args.browser)
    profile = Path(args.profile).expanduser().resolve()
    profile.mkdir(parents=True, exist_ok=True)
    print(f"浏览器: {browser_path}")
    print(f"会话目录: {profile}")
    print("登录信息只保存在本机该目录，不会写入数据库或源码。")
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            executable_path=str(browser_path),
            headless=False,
            viewport={"width": 1480, "height": 950},
        )
        page = context.pages[0] if context.pages else context.new_page()
        response = page.goto(
            args.url or DEFAULT_URLS[0],
            wait_until="domcontentloaded",
            timeout=60000,
        )
        if response and response.status >= 400:
            print(f"[warn] 首次打开返回 HTTP {response.status}")
        input("请在浏览器中完成登录/认证，确认榜单可正常查看后，在这里按 Enter...")
        context.close()
    return 0


def cmd_crawl(args) -> int:
    from playwright.sync_api import sync_playwright

    urls = [args.url] if args.url else list(DEFAULT_URLS)
    browser_path = None if args.cdp_url else find_browser(args.browser)
    profile = Path(args.profile).expanduser().resolve()
    db_path = Path(args.db).expanduser().resolve()
    conn = ensure_db(db_path)
    stamp = utc_stamp()
    report: dict[str, Any] = {
        "started_at": stamp,
        "source_urls": urls,
        "mode": f"CDP {args.cdp_url}" if args.cdp_url else "managed browser",
        "notes": [
            "只保存页面已经展示给用户的数据。",
            "『认证可见』作为受限占位保留，不当作数值净值。",
            "遇到 401/403/429、验证码或重新认证即停止。",
        ],
    }
    current_url = urls[0]
    try:
        with sync_playwright() as pw:
            if args.cdp_url:
                remote = pw.chromium.connect_over_cdp(args.cdp_url)
                if not remote.contexts:
                    raise RuntimeError(
                        "已连接 Chrome，但没有可用的浏览器上下文。"
                    )
                context = remote.contexts[0]
                pages = [
                    candidate
                    for candidate in context.pages
                    if "simuwang.com" in candidate.url
                ]
                page = pages[0] if pages else (
                    context.pages[0] if context.pages else context.new_page()
                )
                close_context = False
            else:
                context = pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile),
                    executable_path=str(browser_path),
                    headless=args.headless,
                    viewport={"width": 1480, "height": 950},
                )
                page = context.pages[0] if context.pages else context.new_page()
                close_context = True
            context.add_init_script(CAPTURE_SCRIPT)
            page.add_init_script(CAPTURE_SCRIPT)
            page.evaluate(CAPTURE_SCRIPT)
            category_reports = []
            try:
                for index, current_url in enumerate(urls, 1):
                    print(
                        f"\n=== 分类 {index}/{len(urls)}: {current_url} ==="
                    )
                    category_reports.append(
                        {
                            "url": current_url,
                            **acquire_payloads(
                                conn=conn,
                                page=page,
                                url=current_url,
                                start_page=args.start_page,
                                max_pages=args.max_pages,
                                delay_seconds=max(1.0, args.delay),
                                timeout_ms=args.timeout * 1000,
                                resume=not args.restart,
                            ),
                        }
                    )
                report.update(
                    {
                        "categories": category_reports,
                        "supplemental_navs": supplement_missing_navs(
                            conn,
                            page,
                            args.delay,
                            args.timeout * 1000,
                        ),
                        "total_reported": sum(
                            item["total_reported"] for item in category_reports
                        ),
                        "pages_reported": sum(
                            item["pages_reported"] for item in category_reports
                        ),
                        "private_rows_seen": sum(
                            item["private_rows_seen"] for item in category_reports
                        ),
                        "unique_private_funds": category_reports[-1][
                            "unique_private_funds"
                        ],
                        "complete": all(
                            item["complete"] for item in category_reports
                        ),
                    }
                )
            finally:
                if close_context:
                    context.close()
    except Exception as exc:
        conn.execute(
            "INSERT INTO browser_capture_errors VALUES (?,?,?,?)",
            (
                current_url,
                args.start_page,
                f"{type(exc).__name__}: {exc}",
                stamp,
            ),
        )
        conn.commit()
        report.update(
            {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "finished_at": utc_stamp(),
            }
        )
        (DATA / "browser_crawl_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"[error] {report['error']}", file=sys.stderr)
        conn.close()
        return 2

    exported = export_private(conn)
    conn.close()
    nav_rows = exported["navs"]
    report.update(
        {
            "ok": True,
            "database": str(db_path),
            "exported_private_funds": len(exported["funds"]),
            "exported_private_nav_rows": len(nav_rows),
            "numeric_private_nav_rows": sum(
                int(x["nav_is_public"]) for x in nav_rows
            ),
            "first_strategy_distribution": Counter(
                x["first_strategy"]
                for x in exported["funds"]
                if x["first_strategy"]
            ).most_common(),
            "finished_at": utc_stamp(),
        }
    )
    (DATA / "browser_crawl_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("\n=== 浏览器采集完成 ===")
    print(
        f"各策略页面报告总数 {report.get('total_reported', 0)}，"
        f"本次去重私募 {report.get('unique_private_funds', 0)} 只；"
        f"数据库累计私募 {len(exported['funds'])} 只"
    )
    print(
        f"数值净值 {report['numeric_private_nav_rows']} 条，"
        f"受限/非数值 {len(nav_rows) - report['numeric_private_nav_rows']} 条"
    )
    print(f"输出: {DATA}")
    return 0


def cmd_supplement(args) -> int:
    from playwright.sync_api import sync_playwright

    browser_path = None if args.cdp_url else find_browser(args.browser)
    profile = Path(args.profile).expanduser().resolve()
    db_path = Path(args.db).expanduser().resolve()
    conn = ensure_db(db_path)
    report: dict[str, Any] = {
        "started_at": utc_stamp(),
        "mode": f"CDP {args.cdp_url}" if args.cdp_url else "managed browser",
    }
    try:
        with sync_playwright() as pw:
            if args.cdp_url:
                remote = pw.chromium.connect_over_cdp(args.cdp_url)
                context = remote.contexts[0]
                pages = [
                    candidate for candidate in context.pages
                    if "simuwang.com" in candidate.url
                ]
                page = pages[0] if pages else context.new_page()
                close_context = False
            else:
                context = pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile),
                    executable_path=str(browser_path),
                    headless=args.headless,
                )
                page = context.pages[0] if context.pages else context.new_page()
                close_context = True
            try:
                results = supplement_missing_navs(
                    conn, page, args.delay, args.timeout * 1000
                )
            finally:
                if close_context:
                    context.close()
    except Exception as exc:
        report.update(
            {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "finished_at": utc_stamp(),
            }
        )
        (DATA / "browser_supplement_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        conn.close()
        print(f"[error] {report['error']}", file=sys.stderr)
        return 2

    exported = export_private(conn)
    conn.close()
    report.update(
        {
            "ok": True,
            "results": results,
            "success": sum(1 for item in results if item["ok"]),
            "failed": sum(1 for item in results if not item["ok"]),
            "exported_private_nav_rows": len(exported["navs"]),
            "numeric_private_nav_rows": sum(
                int(item["nav_is_public"]) for item in exported["navs"]
            ),
            "finished_at": utc_stamp(),
        }
    )
    (DATA / "browser_supplement_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(
        f"补充完成：成功 {report['success']}，失败 {report['failed']}，"
        f"数值净值合计 {report['numeric_private_nav_rows']}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="通过官方网页分页采集私募排排网私募产品快照"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_browser_args(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "--browser", help="Chrome/Edge 可执行文件；默认自动查找系统浏览器"
        )
        command.add_argument(
            "--profile",
            default=str(DEFAULT_PROFILE),
            help="持久化浏览器会话目录（默认 .browser-profile）",
        )
        command.add_argument(
            "--url",
            help="只抓取指定 URL；默认依次抓取 a0-a4 五个私募一级策略",
        )
        command.add_argument(
            "--cdp-url",
            help=f"接管已启动的普通 Chrome，例如 {CDP_DEFAULT}",
        )

    login = sub.add_parser("login", help="打开可见浏览器，人工登录/认证")
    add_browser_args(login)
    login.set_defaults(func=cmd_login)

    crawl = sub.add_parser("crawl", help="逐页采集并入库")
    add_browser_args(crawl)
    crawl.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 路径")
    crawl.add_argument("--start-page", type=int, default=1)
    crawl.add_argument(
        "--max-pages", type=int, default=0, help="最多抓取页数；0 表示全部"
    )
    crawl.add_argument("--delay", type=float, default=2.0, help="翻页间隔秒数")
    crawl.add_argument("--timeout", type=int, default=45, help="页面等待秒数")
    crawl.add_argument(
        "--headless",
        action="store_true",
        help="无头模式；通常更容易触发站点 403，默认使用可见浏览器",
    )
    crawl.add_argument(
        "--restart",
        action="store_true",
        help="忽略上次进度；默认会覆盖已完成页并安全续爬",
    )
    crawl.set_defaults(func=cmd_crawl)

    supplement = sub.add_parser(
        "supplement", help="补齐未进入当前排行的产品详情页净值"
    )
    add_browser_args(supplement)
    supplement.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 路径")
    supplement.add_argument("--delay", type=float, default=2.0)
    supplement.add_argument("--timeout", type=int, default=45)
    supplement.add_argument("--headless", action="store_true")
    supplement.set_defaults(func=cmd_supplement)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
