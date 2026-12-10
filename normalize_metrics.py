"""把 fund_metrics 里的收益指标从百分数统一为小数。

背景：排行页回包的 ret_* 是百分数（ret_1y=14.68 表示 14.68%），而服务端
label_rules 的 metric_unit 默认为 decimal，阈值与标签规则按小数比较
（0.1468 表示 14.68%）。若不换算，14.68 会被当作 1468%。

本脚本按数据自身量级判断是否需要换算，可重复执行（幂等）：
  - 若 ret_1y 的中位绝对值 > 1.5，判定为百分数 → 全部除以 100
  - 否则认为已是小数 → 跳过
"""
from __future__ import annotations

import sqlite3
import statistics as st
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "data" / "funds.db"
RET_FIELDS = [
    "ret_1m", "ret_3m", "ret_6m", "ret_1y",
    "ret_2y", "ret_3y", "ret_5y", "ret_ytd",
    "ret_incep", "ret_incep_a",
]


def main() -> int:
    conn = sqlite3.connect(DB)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(fund_metrics)")}
    if not cols:
        print("fund_metrics 表不存在或为空，无需处理")
        return 1

    vals = [r[0] for r in conn.execute(
        'SELECT ABS("ret_1y") FROM fund_metrics WHERE "ret_1y" IS NOT NULL'
    )]
    if not vals:
        print("ret_1y 无数据，跳过")
        return 0

    median_abs = st.median(vals)
    print(f"ret_1y 样本 {len(vals)} 条，中位绝对值 {median_abs:.4f}")
    if median_abs <= 1.5:
        print("判定已是小数，无需换算")
        return 0

    print("判定为百分数，执行除以 100 …")
    for f in RET_FIELDS:
        if f not in cols:
            continue
        n = conn.execute(
            f'UPDATE fund_metrics SET "{f}" = ROUND("{f}" / 100.0, 8) '
            f'WHERE "{f}" IS NOT NULL'
        ).rowcount
        print(f"  {f:<14} 更新 {n} 行")
    conn.commit()

    # 复核
    for f in ("ret_1y", "ret_incep", "ret_incep_a"):
        if f not in cols:
            continue
        r = conn.execute(
            f'SELECT MIN("{f}"), MAX("{f}"), AVG("{f}") FROM fund_metrics '
            f'WHERE "{f}" IS NOT NULL'
        ).fetchone()
        print(f"  {f:<14} {r[0]:.4f} ~ {r[1]:.4f}  avg={r[2]:.4f}")
    conn.close()
    print("换算完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
