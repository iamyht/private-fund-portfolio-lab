# -*- coding: utf-8 -*-
"""Paginate Xueqiu's legitimate all-site search and checkpoint the union."""

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import quote


XQ_PROJECT = Path(r"D:\mysw\和讯私募\xueqiu私募")
sys.path.insert(0, str(XQ_PROJECT / "_probe"))
sys.path.insert(0, str(XQ_PROJECT / "_pylib"))

import cdp  # noqa: E402


FETCH_ONE_JS = r"""
(async () => {
  const kw = %KW%;
  const page = %PAGE%;
  const url = "/query/v3/search/all.json?tabId=10&q=" +
    encodeURIComponent(kw) + "&page=" + page +
    "&count=30&sortId=COMPOSITE";
  try {
    const r = await fetch(url, {credentials: "include"});
    const text = await r.text();
    let body = null;
    try { body = JSON.parse(text); } catch (e) {}
    const group = body && (body.data || []).find(g => g.name === "私募");
    const items = group ? (group.list || []) : [];
    return JSON.stringify({
      status: r.status,
      url: r.url,
      items,
      body_ok: body !== null,
      text: body === null ? text.slice(0, 300) : null
    });
  } catch (e) {
    return JSON.stringify({status: 0, error: String(e), items: []});
  }
})()
"""


def get_www_tab():
    pages = [
        t for t in cdp.targets()
        if t.get("type") == "page" and "www.xueqiu.com" in t.get("url", "")
    ]
    if not pages:
        raise RuntimeError("没有找到已登录的 www.xueqiu.com Chrome 页面")
    return cdp.Tab(pages[0]["webSocketDebuggerUrl"])


def fetch_page(tab, keyword, page):
    js = FETCH_ONE_JS.replace("%KW%", json.dumps(keyword, ensure_ascii=False))
    js = js.replace("%PAGE%", str(page))
    for attempt in range(3):
        raw = tab.eval_js(js)
        if isinstance(raw, str):
            try:
                result = json.loads(raw)
            except json.JSONDecodeError:
                result = {"status": 0, "error": "invalid JSON wrapper", "items": []}
        else:
            result = {"status": 0, "error": f"CDP returned {type(raw).__name__}", "items": []}

        if result.get("status") == 200 and result.get("body_ok"):
            return result
        if attempt < 2:
            delay = 5 * (attempt + 1)
            print(f"  page={page} 失败，{delay}s 后重试: {result}", flush=True)
            time.sleep(delay)
    return result


def crawl_keyword(tab, keyword, checkpoint, max_page, interval):
    items_by_code = checkpoint.setdefault("items", {})
    sources = checkpoint.setdefault("sources", {})
    page_log = checkpoint.setdefault("pages", {})
    completed = checkpoint.setdefault("completed_keywords", [])

    if keyword in completed:
        print(f"[{keyword}] 已完成，跳过", flush=True)
        return

    prior_pages = page_log.get(keyword, {})
    start_page = max((int(k) for k in prior_pages), default=0) + 1
    previous_set = frozenset()
    if start_page > 1:
        previous_set = frozenset(prior_pages.get(str(start_page - 1), []))

    empty_streak = 0
    repeat_streak = 0
    for page in range(start_page, max_page + 1):
        result = fetch_page(tab, keyword, page)
        codes = [
            str(item.get("code", "")).upper()
            for item in result.get("items", [])
            if item.get("code")
        ]
        current_set = frozenset(codes)

        if current_set:
            empty_streak = 0
        else:
            empty_streak += 1
        if current_set and current_set == previous_set:
            repeat_streak += 1
        else:
            repeat_streak = 0

        page_log.setdefault(keyword, {})[str(page)] = codes
        for item in result.get("items", []):
            code = str(item.get("code", "")).upper()
            if not code:
                continue
            items_by_code.setdefault(code, item)
            source = f"app_search_page:{keyword}:{page}"
            sources.setdefault(code, [])
            if source not in sources[code]:
                sources[code].append(source)

        deduped = len(set(codes))
        print(
            f"[{keyword}] page={page:03d} 返回={len(codes):2d} "
            f"本词累计={sum(len(v) for v in page_log[keyword].values()):4d} "
            f"总去重={len(items_by_code):4d}",
            flush=True,
        )
        checkpoint["updated_at"] = int(time.time())
        save_checkpoint(checkpoint)

        previous_set = current_set
        if empty_streak >= 2:
            completed.append(keyword)
            checkpoint["termination"] = checkpoint.get("termination", {})
            checkpoint["termination"][keyword] = f"empty_streak_at_page_{page}"
            save_checkpoint(checkpoint)
            print(f"[{keyword}] 连续空页，终止于 page={page}", flush=True)
            return
        if repeat_streak >= 2:
            completed.append(keyword)
            checkpoint["termination"] = checkpoint.get("termination", {})
            checkpoint["termination"][keyword] = f"repeated_streak_at_page_{page}"
            save_checkpoint(checkpoint)
            print(f"[{keyword}] 连续重复页，终止于 page={page}", flush=True)
            return
        time.sleep(interval)

    checkpoint["termination"] = checkpoint.get("termination", {})
    checkpoint["termination"][keyword] = f"max_page_{max_page}"
    save_checkpoint(checkpoint)
    print(f"[{keyword}] 到达安全上限 page={max_page}", flush=True)


def save_checkpoint(checkpoint):
    path = checkpoint["_path"]
    payload = {k: v for k, v in checkpoint.items() if not k.startswith("_")}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_existing_codes():
    db_path = XQ_PROJECT / "data" / "xq_private.db"
    if not db_path.exists():
        return set()
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT prd_code FROM products").fetchall()
    return {str(row[0]).upper() for row in rows}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "keywords",
        nargs="*",
        default=["号", "基金", "私募", "投资"],
    )
    parser.add_argument("--max-page", type=int, default=120)
    parser.add_argument("--interval", type=float, default=0.7)
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=Path(__file__).resolve().parent / "data" / "xueqiu_search_pages.json",
    )
    args = parser.parse_args()

    args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
    if args.checkpoint.exists():
        checkpoint = json.loads(args.checkpoint.read_text(encoding="utf-8"))
    else:
        checkpoint = {}
    checkpoint["_path"] = args.checkpoint
    checkpoint.setdefault("items", {})
    checkpoint.setdefault("sources", {})
    checkpoint.setdefault("pages", {})
    checkpoint.setdefault("completed_keywords", [])

    tab = get_www_tab()
    try:
        for keyword in args.keywords:
            crawl_keyword(tab, keyword, checkpoint, args.max_page, args.interval)
    finally:
        tab.close()
        save_checkpoint(checkpoint)

    existing = load_existing_codes()
    found = set(checkpoint["items"])
    print(
        f"搜索并集={len(found)}，现有库={len(existing)}，"
        f"新增候选={len(found - existing)}，已覆盖={len(found & existing)}",
        flush=True,
    )
    if found - existing:
        print("新增产品码样例:", ", ".join(sorted(found - existing)[:50]), flush=True)


if __name__ == "__main__":
    main()
