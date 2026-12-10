"""分类树补全 + 数据质量校验 + 与本地公募净值库关联。

用法：
    python build_report.py                # 使用已缓存的分类树
    python build_report.py --refresh      # 重新拉取明文分类树接口

不修改任何外部数据文件；本地 fund_real.db 以只读方式打开。
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import sqlite3
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
TREE_URL = "https://sppwapi.simuwang.com/pub/pubRanking/newFundV3Strategy"
LOCAL_DB = Path("D:/mysw/公募筛选组合回测系统/app/database/fund_real.db")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36")
NUMERIC_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def fetch_tree() -> dict:
    req = urllib.request.Request(TREE_URL, headers={
        "User-Agent": UA, "Accept-Encoding": "gzip",
        "Referer": "https://dc.simuwang.com/"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8", "ignore"))


def write_csv(path: Path, columns, rows):
    """写 CSV；文件被 Excel/预览占用时重试，仍失败则写 _new 备用文件。"""
    import time
    for _ in range(3):
        try:
            with path.open("w", encoding="utf-8-sig", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
                w.writeheader()
                w.writerows(rows)
            return
        except PermissionError:
            time.sleep(0.4)
    alt = path.with_name(f"{path.stem}_new{path.suffix}")
    with alt.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"[warn] {path.name} 被占用，已写入备用文件 {alt.name}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="重新拉取分类树")
    args = ap.parse_args()
    DATA.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    cache = DATA / "categories_tree.json"
    if args.refresh or not cache.exists():
        tree = fetch_tree()
        cache.write_text(json.dumps(tree, ensure_ascii=False, indent=2),
                         encoding="utf-8", newline="\n")
    else:
        tree = json.loads(cache.read_text(encoding="utf-8"))

    conn = sqlite3.connect(DATA / "funds.db")
    conn.execute("""CREATE TABLE IF NOT EXISTS category_tree (
        level TEXT, code TEXT, name TEXT, parent_code TEXT, parent_name TEXT,
        PRIMARY KEY (level, code))""")

    rows = []
    nodes = tree.get("data", {})
    parent_names = {}
    for level in ["first_strategy", "second_strategy", "third_strategy"]:
        for item in nodes.get(level, []):
            parent_code = item.get("pid")
            rows.append({
                "level": level, "code": item.get("key"),
                "name": item.get("value"),
                "parent_code": parent_code,
                "parent_name": parent_names.get(parent_code, ""),
            })
            parent_names[item.get("key")] = item.get("value")
    conn.executemany("INSERT OR REPLACE INTO category_tree VALUES (?,?,?,?,?)",
                     [tuple(r.get(c) for c in ["level", "code", "name",
                                               "parent_code", "parent_name"])
                      for r in rows])
    conn.commit()
    write_csv(DATA / "categories_full.csv",
              ["level", "code", "name", "parent_code", "parent_name"], rows)

    # 私募策略取值（来自公开页面观察到的实际分类值）
    funds = conn.execute("SELECT fund_id, fund_type, first_strategy, second_strategy, "
                         "third_strategy, strategy FROM funds").fetchall()
    private_values = []
    for level in ["first_strategy", "second_strategy", "third_strategy", "strategy"]:
        idx = {"first_strategy": 2, "second_strategy": 3,
               "third_strategy": 4, "strategy": 5}[level]
        counter = Counter(r[idx] for r in funds
                          if r[1] == "私募" and r[idx] not in (None, ""))
        for name, count in counter.most_common():
            private_values.append({"level": level, "name": name, "fund_count": count})
    write_csv(DATA / "private_strategy_values.csv",
              ["level", "name", "fund_count"], private_values)

    private_navs = conn.execute(
        """SELECT n.fund_id, n.price_date, n.nav
        FROM nav_snapshot n JOIN funds f ON f.fund_id=n.fund_id
        WHERE f.fund_type='私募' AND n.nav_is_public=1"""
    ).fetchall()
    private_nav_values = [float(row[2]) for row in private_navs]
    private_nav_quality = {
        "rows": len(private_navs),
        "funds": len({row[0] for row in private_navs}),
        "min": min(private_nav_values) if private_nav_values else None,
        "max": max(private_nav_values) if private_nav_values else None,
        "dates": Counter(row[1] for row in private_navs).most_common(),
        "leading_zero": sum(
            1 for row in private_navs
            if str(row[2]).startswith("0") and not str(row[2]).startswith("0.")
        ),
        "non_positive": sum(1 for value in private_nav_values if value <= 0),
        "over_one_million": sum(
            1 for value in private_nav_values if value >= 1_000_000
        ),
    }
    performance_rows = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT fund_id), MIN(data_date), "
        "MAX(data_date) FROM private_performance_history"
    ).fetchone()
    performance_quality = {
        "rows": performance_rows[0],
        "funds": performance_rows[1],
        "min_date": performance_rows[2],
        "max_date": performance_rows[3],
        "min_rebased_nav": conn.execute(
            "SELECT MIN(nav_index_rebased) FROM private_performance_history"
        ).fetchone()[0],
        "max_rebased_nav": conn.execute(
            "SELECT MAX(nav_index_rebased) FROM private_performance_history"
        ).fetchone()[0],
    }

    # 质量校验
    total_funds = conn.execute("SELECT COUNT(*) FROM funds").fetchone()[0]
    nav_rows = conn.execute("SELECT * FROM nav_snapshot").fetchall()
    public_nav = [r for r in nav_rows if r[4] == 1]
    bad_nav = [r for r in public_nav if not NUMERIC_RE.match(str(r[2]))]
    dates = sorted({str(r[1]) for r in public_nav if r[1]})
    field_fill = {}
    columns = ["fund_name", "register_number", "first_strategy", "second_strategy",
               "third_strategy", "inception_date", "risk_level",
               "company_name", "manager_name"]
    for col in columns:
        n = conn.execute(f'SELECT COUNT(*) FROM funds WHERE "{col}" IS NOT NULL AND "{col}" != ""').fetchone()[0]
        field_fill[col] = round(n / total_funds, 4) if total_funds else 0
    private_total = conn.execute(
        "SELECT COUNT(*) FROM funds WHERE fund_type='私募'"
    ).fetchone()[0]
    private_field_fill = {}
    for col in columns:
        n = conn.execute(
            f'SELECT COUNT(*) FROM funds WHERE fund_type=\'私募\' '
            f'AND "{col}" IS NOT NULL AND "{col}" != ""'
        ).fetchone()[0]
        private_field_fill[col] = (
            round(n / private_total, 4) if private_total else 0
        )

    # 与本地公募净值库关联（只读）
    match = {"local_db": str(LOCAL_DB), "available": LOCAL_DB.exists()}
    if LOCAL_DB.exists():
        local = sqlite3.connect(f"file:{LOCAL_DB}?mode=ro", uri=True)
        local_codes = {r[0] for r in local.execute("SELECT fund_code FROM fund")}
        local.close()
        ours = conn.execute("SELECT fund_id, register_number FROM funds "
                            "WHERE fund_type = '公募' AND register_number != ''").fetchall()
        matched = [r for r in ours if r[1] in local_codes]
        match.update({
            "local_fund_count": len(local_codes),
            "our_public_funds_with_code": len(ours),
            "matched": len(matched),
            "match_rate": round(len(matched) / len(ours), 4) if ours else 0,
            "unmatched_sample": [r[1] for r in ours if r[1] not in local_codes][:15],
        })

    # 公募基金代码桥梁表：把排排网 MF 编号映射到本地净值库的代码与覆盖区间
    crosswalk = []
    if LOCAL_DB.exists():
        ours = conn.execute(
            "SELECT fund_id, fund_name, register_number, first_strategy, second_strategy "
            "FROM funds WHERE fund_type = '公募' AND register_number != ''").fetchall()
        codes = [r[2] for r in ours]
        stats = {}
        local = sqlite3.connect(f"file:{LOCAL_DB}?mode=ro", uri=True)
        for start in range(0, len(codes), 300):
            batch = codes[start:start + 300]
            sql = ("SELECT fund_id, COUNT(*), MIN(date), MAX(date) FROM fund_nav "
                   "WHERE fund_id IN (%s) GROUP BY fund_id" % ",".join("?" * len(batch)))
            for fid, cnt, d0, d1 in local.execute(sql, batch):
                stats[fid] = (cnt, d0, d1)
        local.close()
        for fid, name, code, s1, s2 in ours:
            cnt, d0, d1 = stats.get(code, (0, "", ""))
            crosswalk.append({
                "ppw_fund_id": fid, "fund_name": name, "register_number": code,
                "first_strategy": s1, "second_strategy": s2,
                "local_nav_rows": cnt, "local_nav_first": d0, "local_nav_last": d1,
            })
        write_csv(DATA / "public_fund_crosswalk.csv",
                  ["ppw_fund_id", "fund_name", "register_number", "first_strategy",
                   "second_strategy", "local_nav_rows", "local_nav_first",
                   "local_nav_last"], crosswalk)

    report = {
        "generated_at": stamp,
        "crosswalk_rows": len(crosswalk),
        "local_nav_rows_linked": sum(r["local_nav_rows"] for r in crosswalk),
        "category_tree_levels": {k: len(v) for k, v in nodes.items()},
        "category_tree_rows": len(rows),
        "private_strategy_values": len(private_values),
        "unique_funds": total_funds,
        "by_type": dict(Counter(r[1] for r in funds)),
        "nav_rows": len(nav_rows),
        "public_nav_rows": len(public_nav),
        "restricted_nav_rows": len(nav_rows) - len(public_nav),
        "invalid_public_nav_values": len(bad_nav),
        "public_nav_dates": {"min": dates[0] if dates else None,
                             "max": dates[-1] if dates else None,
                             "distinct": len(dates)},
        "field_fill_rate": field_fill,
        "private_field_fill_rate": private_field_fill,
        "top_private_first_strategy": Counter(
            r[2] for r in funds if r[1] == "私募" and r[2]).most_common(12),
        "private_nav_quality": private_nav_quality,
        "private_performance_quality": performance_quality,
        "local_db_match": match,
    }
    (DATA / "analysis_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    conn.close()

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
