#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
排排网连接器（ppw-connector）回包入库工具 —— 私募统计指标

【为什么是"指标"而不是"净值"】
排排网 MCP 连接器对私募基金只提供统计口径指标（区间收益、年化、最大回撤及修复天数、
波动率、贝塔、夏普/索提诺/卡玛、几何超额与超额风险指标、周胜率、Alpha、规模、三级策略、
运行状态、开放安排、费用条款等），**不提供逐日净值序列**；私募净值只能在产品详情页查看。
故本表落库的是"指标快照"（snapshot），不含 nav 时间序列，也不应用于推导净值曲线。

【设计取舍】
1. 不预设列。连接器回包结构可能调整，硬编码列名会在升级时静默丢字段。
   做法：fund_id 为主键；标量字段（str/int/float/bool/None）按需 ALTER TABLE 自动扩列；
   嵌套结构（dict/list，如 open_day_list、latest_month_ret）整体保留在 raw_json，不展开。
2. 幂等。同一 fund_id 重复导入按 pulled_at 覆盖，不产生重复行。
3. 可审计。保留 raw_json 与 source_file，便于回溯某一行来自哪次取数。
4. 定位记录不依赖外层信封。回包可能是 {data:{list:[]}} / {data:[]} / 直接数组，
   统一按"递归查找含 fund_id 键的字典列表"定位，取并集并按 fund_id 去重。

【用法】
    python ppw_ingest.py init                     # 建库建表
    python ppw_ingest.py ingest raw1.json ...     # 导入一个或多个回包
    python ppw_ingest.py report                   # 覆盖率与策略分布
    python ppw_ingest.py export out.csv           # 导出宽表

【验证状态】
解析与落库逻辑已用 _probe/fixture_ppw_sample.json（人工构造的两种信封）实测通过；
**尚未**用真实回包验证，因为当前会话连接器未启用。首次真实取数后需复核列名与单位。
"""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "ppw_metrics.db"

# 报告里重点关注的字段（非空率）；缺失不影响入库
KEY_FIELDS = [
    "fund_id", "fund_name", "fund_short_name", "register_number",
    "company_name", "managers_name", "inception_date", "price_date",
    "first_strategy", "second_strategy", "third_strategy",
    "fund_asset_size", "fund_status", "is_sale", "is_nav_visible",
    "latest_ret_1y", "latest_ret_3y", "latest_maxdrawdown_1y",
    "latest_sharperatio_1y", "latest_excess_geometry_1y",
]

SCALARS = (str, int, float, bool)


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def cmd_init() -> None:
    conn = connect()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS private_metrics (
            fund_id    TEXT PRIMARY KEY,
            pulled_at  TEXT NOT NULL,
            source_file TEXT,
            raw_json   TEXT
        )
        """
    )
    conn.commit()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(private_metrics)")]
    conn.close()
    print(f"数据库: {DB_PATH}")
    print(f"表 private_metrics 就绪，现有列 {len(cols)} 个: {cols}")


def locate_records(obj, acc: list[dict]) -> None:
    """递归查找所有'含 fund_id 键的字典'，不依赖外层信封结构。"""
    if isinstance(obj, dict):
        if "fund_id" in obj and isinstance(obj.get("fund_id"), (str, int)):
            acc.append(obj)
            return
        for v in obj.values():
            locate_records(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            locate_records(v, acc)


def flatten_scalars(rec: dict) -> dict:
    """只保留标量字段用于建列；嵌套结构留在 raw_json。"""
    out = {}
    for k, v in rec.items():
        if v is None or isinstance(v, SCALARS):
            out[k] = v
    return out


def ensure_columns(conn: sqlite3.Connection, rows: list[dict]) -> list[str]:
    existing = {r[1] for r in conn.execute("PRAGMA table_info(private_metrics)")}
    added = []
    for row in rows:
        for k in row:
            if k == "fund_id" or k in existing:
                continue
            col = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in k)
            conn.execute(f'ALTER TABLE private_metrics ADD COLUMN "{col}" TEXT')
            existing.add(col)
            added.append(col)
    if added:
        conn.commit()
    return added


def cmd_ingest(paths: list[str]) -> None:
    if not paths:
        sys.exit("用法: python ppw_ingest.py ingest <json> [json ...]")

    stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    total_records, files_used = 0, 0
    conn = connect()

    for p in paths:
        path = Path(p)
        if not path.exists():
            print(f"跳过（不存在）: {p}")
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # 回包可能被截断或非 JSON
            print(f"跳过（解析失败: {type(exc).__name__}）: {p}")
            continue

        found: list[dict] = []
        locate_records(obj, found)
        if not found:
            print(f"跳过（未定位到含 fund_id 的记录）: {p}")
            continue

        # 同文件内按 fund_id 去重，后者覆盖前者
        dedup: dict[str, dict] = {}
        for rec in found:
            dedup[str(rec["fund_id"])] = rec
        rows = list(dedup.values())

        added = ensure_columns(conn, [flatten_scalars(r) for r in rows])
        if added:
            print(f"  自动扩列 {len(added)} 个: {added[:8]}{' ...' if len(added) > 8 else ''}")

        all_cols = [r[1] for r in conn.execute("PRAGMA table_info(private_metrics)")]
        for rec in rows:
            flat = flatten_scalars(rec)
            data = {c: flat.get(c) for c in all_cols}
            data["fund_id"] = str(rec["fund_id"])
            data["pulled_at"] = stamp
            data["source_file"] = path.name
            data["raw_json"] = json.dumps(rec, ensure_ascii=False)

            cols = [c for c in data if c != "fund_id"]
            placeholders = ",".join("?" for _ in cols)
            updates = ",".join(f'"{c}"=excluded."{c}"' for c in cols)
            quoted = ",".join(chr(34) + c + chr(34) for c in cols)
            conn.execute(
                f'INSERT INTO private_metrics ("fund_id",{quoted}) '
                f"VALUES (?,{placeholders}) "
                f'ON CONFLICT("fund_id") DO UPDATE SET {updates}',
                [data["fund_id"]] + [data[c] for c in cols],
            )

        conn.commit()
        files_used += 1
        total_records += len(rows)
        print(f"  入库 {len(rows)} 条: {path.name}")

    conn.close()
    print(f"\n完成: {files_used} 个文件, 累计处理 {total_records} 条记录")


def cmd_report() -> None:
    if not DB_PATH.exists():
        sys.exit("数据库不存在，先运行 init")
    conn = connect()
    total = conn.execute("SELECT COUNT(*) FROM private_metrics").fetchone()[0]
    cols = [r[1] for r in conn.execute("PRAGMA table_info(private_metrics)")]

    print(f"表 private_metrics: {total} 行, {len(cols)} 列")
    if total == 0:
        conn.close()
        return

    print("\n关键字段非空率:")
    for f in KEY_FIELDS:
        if f not in cols:
            print(f"  {f:<28} 字段缺失")
            continue
        n = conn.execute(
            f'SELECT COUNT(*) FROM private_metrics WHERE "{f}" IS NOT NULL AND "{f}" != \'\''
        ).fetchone()[0]
        print(f"  {f:<28} {n:>6} / {total}  {n / total * 100:5.1f}%")

    for col in ("first_strategy", "fund_status", "is_nav_visible"):
        if col not in cols:
            continue
        print(f"\n{col} 分布:")
        for v, n in conn.execute(
            f'SELECT "{col}", COUNT(*) FROM private_metrics GROUP BY 1 ORDER BY 2 DESC LIMIT 12'
        ):
            print(f"  {str(v):<24} {n}")

    conn.close()


def cmd_export(out: str) -> None:
    conn = connect()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(private_metrics)")]
    cols = [c for c in cols if c != "raw_json"]
    quoted = ",".join(chr(34) + c + chr(34) for c in cols)
    rows = conn.execute(f'SELECT {quoted} FROM private_metrics').fetchall()
    conn.close()
    with open(out, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        w.writerows(rows)
    print(f"导出 {len(rows)} 行 -> {out}")


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "init":
        cmd_init()
    elif cmd == "ingest":
        cmd_ingest(args)
    elif cmd == "report":
        cmd_report()
    elif cmd == "export":
        if not args:
            sys.exit("用法: python ppw_ingest.py export <out.csv>")
        cmd_export(args[0])
    else:
        sys.exit(f"未知命令: {cmd}")


if __name__ == "__main__":
    main()
