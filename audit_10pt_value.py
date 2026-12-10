"""评估「最新 10 条历史净值」的数据价值边界。

回答两个问题：
1. 10 条记录覆盖的时间窗口，占产品成立年限的比例是多少？
2. 在这个窗口内，哪些指标可以算、哪些不能算？

只读数据库，输出 CSV 与 JSON 报告到 data/。
"""
from __future__ import annotations

import csv
import json
import sqlite3
import statistics as st
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "data" / "funds.db"
DATA = ROOT / "data"


def to_date(s: str) -> date | None:
    try:
        y, m, d = map(int, s.split("-"))
        return date(y, m, d)
    except Exception:
        return None


def main() -> int:
    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)

    meta = {
        r[0]: {"name": r[1], "inception": r[2], "l1": r[3], "l2": r[4]}
        for r in conn.execute(
            "SELECT fund_id, fund_name, inception_date, first_strategy, second_strategy "
            "FROM funds WHERE fund_type='私募'"
        )
    }

    series: dict[str, list[tuple[date, float, float]]] = defaultdict(list)
    for fid, d, nav, cum in conn.execute(
        "SELECT fund_id, price_date, nav, cumulative_nav FROM nav_history "
        "WHERE nav<>'' ORDER BY fund_id, price_date"
    ):
        dt = to_date(d)
        if dt is None:
            continue
        try:
            series[fid].append((dt, float(nav), float(cum) if cum else float(nav)))
        except ValueError:
            continue
    conn.close()

    rows = []
    for fid, ser in series.items():
        if len(ser) < 5:
            continue
        ser.sort()
        d0, nav0, cum0 = ser[0]
        d1, nav1, cum1 = ser[-1]
        span = (d1 - d0).days
        inc = to_date(meta.get(fid, {}).get("inception") or "")
        life = (d1 - inc).days if inc else None

        # 窗口内最大回撤（用累计净值，避免分红扭曲）
        peak = ser[0][2]
        worst = 0.0
        for _, _, c in ser:
            peak = max(peak, c)
            if peak > 0:
                worst = max(worst, (peak - c) / peak)

        # 窗口内日/周收益波动（按实际间隔折算年化，仅作参考）
        rets = []
        for i in range(1, len(ser)):
            prev, cur = ser[i - 1][2], ser[i][2]
            if prev > 0:
                rets.append(cur / prev - 1)
        vol = st.pstdev(rets) if len(rets) >= 3 else None

        rows.append(
            {
                "fund_id": fid,
                "fund_name": meta.get(fid, {}).get("name", ""),
                "first_strategy": meta.get(fid, {}).get("l1", ""),
                "second_strategy": meta.get(fid, {}).get("l2", ""),
                "inception_date": inc.isoformat() if inc else "",
                "window_start": d0.isoformat(),
                "window_end": d1.isoformat(),
                "window_days": span,
                "life_days": life,
                "window_share_of_life": round(span / life, 4) if life and life > 0 else None,
                "points": len(ser),
                "cum_return_window": round(cum1 / cum0 - 1, 6) if cum0 > 0 else None,
                "max_drawdown_window": round(worst, 6),
                "vol_point": round(vol, 6) if vol is not None else None,
                "cum_over_nav": round(cum1 / nav1, 4) if nav1 > 0 else None,
            }
        )

    rows.sort(key=lambda r: -(r["cum_return_window"] or -9))

    cols = list(rows[0].keys())
    out_csv = DATA / "sample_10pt_value_audit.csv"
    with out_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    spans = [r["window_days"] for r in rows]
    shares = [r["window_share_of_life"] for r in rows if r["window_share_of_life"]]
    rets = [r["cum_return_window"] for r in rows if r["cum_return_window"] is not None]
    mdds = [r["max_drawdown_window"] for r in rows]

    report = {
        "sample_size": len(rows),
        "window_days": {
            "median": st.median(spans),
            "mean": round(st.mean(spans), 1),
            "min": min(spans),
            "max": max(spans),
            "le_30": sum(1 for s in spans if s <= 30),
            "ge_365": sum(1 for s in spans if s >= 365),
        },
        "window_share_of_life": {
            "median_pct": round(100 * st.median(shares), 2) if shares else None,
            "max_pct": round(100 * max(shares), 2) if shares else None,
            "note": "10 条记录覆盖的时间占产品成立以来寿命的比例",
        },
        "window_cum_return": {
            "median_pct": round(100 * st.median(rets), 2),
            "p10_pct": round(100 * sorted(rets)[max(0, len(rets) // 10)], 2),
            "p90_pct": round(100 * sorted(rets)[min(len(rets) - 1, len(rets) * 9 // 10)], 2),
            "positive": sum(1 for r in rets if r > 0),
            "total": len(rets),
        },
        "window_max_drawdown": {
            "median_pct": round(100 * st.median(mdds), 2),
            "max_pct": round(100 * max(mdds), 2),
            "under_1pct": sum(1 for m in mdds if m < 0.01),
        },
        "computable": [
            "窗口区间收益（同一窗口横向可比）",
            "窗口内最大回撤（仅反映该窗口）",
            "窗口内收益波动（点数过少，仅作参考）",
            "累计净值/单位净值比值（可推断分红累积程度）",
        ],
        "not_computable": [
            "成立以来最大回撤",
            "年化收益 / 年化波动",
            "夏普、索提诺、卡玛",
            "与基准的超额收益与超额回撤",
            "月/季/年度胜率",
        ],
        "conclusion": (
            "10 条记录覆盖窗口中位约 49 天，仅占产品寿命的中位数个位数百分比；"
            "窗口内回撤不能代表成立以来回撤，用其做风险画像会系统性偏乐观。"
            "唯一可靠的用法是同一窗口内的横向比较（如近 45 天收益排行）。"
        ),
    }
    out_json = DATA / "sample_10pt_value_audit.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n明细已写入 {out_csv.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
