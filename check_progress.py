"""查看私募详情补采的进度与数据质量。

用法：
    .\\.venv\\Scripts\\python.exe check_progress.py
    .\\.venv\\Scripts\\python.exe check_progress.py --tail 20

只读数据库，不修改任何数据，可随时运行。
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "funds.db"
LOG_PATH = ROOT / "_probe" / "seg01.log"


def main() -> int:
    parser = argparse.ArgumentParser(description="查看详情补采进度")
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--tail", type=int, default=8, help="显示日志末尾行数")
    args = parser.parse_args()

    conn = sqlite3.connect(f"file:{Path(args.db).as_posix()}?mode=ro", uri=True)
    total = conn.execute(
        "SELECT COUNT(*) FROM funds WHERE fund_type='私募'"
    ).fetchone()[0]
    ok = conn.execute(
        "SELECT COUNT(*) FROM private_detail_progress WHERE status='success'"
    ).fetchone()[0]
    bad = conn.execute(
        "SELECT COUNT(*) FROM private_detail_progress WHERE status='failed'"
    ).fetchone()[0]
    rows = conn.execute("SELECT COUNT(*) FROM nav_history").fetchone()[0]
    with_mgr = conn.execute(
        "SELECT COUNT(*) FROM funds WHERE fund_id LIKE 'HF%' AND manager_name<>''"
    ).fetchone()[0]
    with_company = conn.execute(
        "SELECT COUNT(*) FROM funds WHERE fund_id LIKE 'HF%' AND company_name<>''"
    ).fetchone()[0]
    distinct_funds = conn.execute(
        "SELECT COUNT(DISTINCT fund_id) FROM nav_history"
    ).fetchone()[0]

    pct = 100.0 * ok / total if total else 0.0
    print("=" * 56)
    print(f"  私募产品总数      {total:>6}")
    print(f"  已完成            {ok:>6}   ({pct:.1f}%)")
    print(f"  失败待重试        {bad:>6}")
    print(f"  剩余              {total - ok:>6}")
    print("-" * 56)
    print(f"  nav_history 行数  {rows:>6}   涉及 {distinct_funds} 只产品")
    print(f"  平均每只记录      {(rows / distinct_funds if distinct_funds else 0):>6.1f} 条")
    print("-" * 56)
    print(f"  公司名称已填充    {with_company:>6}   ({100.0 * with_company / total:.1f}%)")
    print(f"  基金经理已填充    {with_mgr:>6}   ({100.0 * with_mgr / total:.1f}%)")
    print("=" * 56)

    if bad:
        print("\n失败明细（重跑会自动重试）：")
        for fid, err in conn.execute(
            "SELECT fund_id, error FROM private_detail_progress "
            "WHERE status='failed' ORDER BY fund_id LIMIT 10"
        ):
            print(f"  {fid}  {(err or '')[:64]}")

    conn.close()

    if LOG_PATH.exists() and args.tail > 0:
        lines = LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()
        print(f"\n日志末尾（{LOG_PATH.name}）：")
        for line in lines[-args.tail:]:
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
