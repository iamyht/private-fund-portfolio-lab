#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
私募基金本地排行 / 筛选服务（纯标准库，无第三方依赖）

数据来源
--------
- 名录与分类：data/funds.db  → 表 funds（fund_id LIKE 'HF%' 为私募）
- 指标快照：  自动探测，优先级
    1) data/ppw_metrics.db  → 表 private_metrics（排排网连接器回包，ppw_ingest.py 写入）
    2) data/metrics.db      → 任意含 fund_id 的表（自定义净值/指标管线产物）
  两者都没有时，指标维度标记为"未同步"，界面明确提示，不伪造数据。

接口
----
GET  /              前端页面
GET  /api/meta      选项枚举、总数分布、指标可用性、数据源
POST /api/query     排行与筛选
GET  /api/fund/<id> 单只详情（含原始指标行）

启动
----
python app/server.py --port 8765
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
FUNDS_DB = ROOT / "data" / "funds.db"
CFG_PATH = APP / "config" / "filters.json"

sys.path.insert(0, str(APP))
from label_rules import translate_label  # noqa: E402

# ---------------------------------------------------------------- 指标定义
# cols 为候选列名，{p} 由统计区间替换（成立以来 → incep）；按顺序取第一个真实存在的列。
PERIODS = {"": "incep", "ytd": "ytd", "6m": "6m", "1y": "1y", "2y": "2y", "3y": "3y", "5y": "5y"}

METRIC_GROUPS = [
    {"key": "ret", "label": "收益率", "cols": ["latest_ret_{p}", "ret_{p}"], "dir": "desc"},
    {"key": "ret_a", "label": "年化收益", "cols": ["latest_ret_{p}_a", "ret_{p}_a"], "dir": "desc"},
    {"key": "maxdrawdown", "label": "最大回撤", "cols": ["latest_maxdrawdown_{p}", "maxdrawdown_{p}"], "dir": "asc"},
    {"key": "winrate", "label": "绝对胜率", "cols": ["latest_winrate_{p}", "winrate_{p}"], "dir": "desc"},
    {"key": "stddev", "label": "年化波动率", "cols": ["latest_stddev_{p}", "stddev_{p}"], "dir": "asc"},
    {"key": "sharperatio", "label": "夏普比率", "cols": ["latest_sharperatio_{p}", "sharperatio_{p}"], "dir": "desc"},
    {"key": "sortinoratio", "label": "索提诺", "cols": ["latest_sortinoratio_{p}", "sortinoratio_{p}"], "dir": "desc"},
    {"key": "calmarratio", "label": "卡玛比率", "cols": ["latest_calmarratio_{p}", "calmarratio_{p}"], "dir": "desc"},
]

EXCESS_GROUPS = [
    {"key": "excess_ret", "label": "超额收益", "cols": ["latest_excess_geometry_{p}", "excess_geometry_{p}"], "dir": "desc"},
    {"key": "excess_ret_a", "label": "超额年化", "cols": ["latest_excess_ret_{p}_a", "excess_ret_{p}_a"], "dir": "desc"},
    {"key": "excess_maxdrawdown", "label": "超额回撤", "cols": ["latest_excess_maxdrawdown_{p}", "excess_maxdrawdown_{p}"], "dir": "asc"},
    {"key": "excess_sharpe", "label": "超额夏普", "cols": ["latest_excess_sharperatio_{p}", "excess_sharperatio_{p}"], "dir": "desc"},
    {"key": "excess_stddev", "label": "超额年化波动", "cols": ["latest_excess_stddev_{p}", "excess_stddev_{p}"], "dir": "asc"},
    {"key": "excess_sortino", "label": "超额索提诺", "cols": ["latest_excess_sortinoratio_{p}", "excess_sortinoratio_{p}", "excess_sortinoratio_mar_{p}"], "dir": "desc"},
    {"key": "excess_calmar", "label": "超额卡玛", "cols": ["latest_excess_calmar_{p}", "excess_calmar_{p}", "excess_calmarratio_{p}"], "dir": "desc"},
]

AGE_RANGE = {  # 站点原编码 → 年数区间 [min, max)
    "1": (0, 1),
    "2": (1, 3),
    "3": (3, 5),
    "4": (5, 10),
    "5": (10, None),
}

FUND_COLS = [
    "fund_id", "fund_name", "fund_short_name", "register_number",
    "first_strategy", "second_strategy", "third_strategy",
    "inception_date", "risk_level", "is_sale", "fund_status",
    "company_name", "manager_name",
]


def load_config() -> dict:
    return json.loads(CFG_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 数据源解析
class Metrics:
    """探测可用的指标数据源，并解析每个指标实际使用的列名。"""

    def __init__(self) -> None:
        self.path: Path | None = None
        self.table: str | None = None
        self.same_db = False
        self.columns: set[str] = set()
        self.source_label = "无（指标维度未同步）"
        self._detect()

    def _detect(self) -> None:
        candidates = [
            # 排行页采集的区间收益指标，与名录同库，覆盖最广，优先使用
            (FUNDS_DB, "fund_metrics", "排行页指标"),
            (ROOT / "data" / "ppw_metrics.db", "private_metrics", "排排网连接器快照"),
            (ROOT / "data" / "metrics.db", None, "自定义指标库"),
        ]
        for path, table, label in candidates:
            if not path.exists():
                continue
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                names = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")]
                if table is None:
                    # 取第一个含 fund_id 的表
                    table = next(
                        (n for n in names
                         if "fund_id" in {c[1] for c in conn.execute(f'PRAGMA table_info("{n}")')}),
                        None,
                    )
                if not table or table not in names:
                    conn.close()
                    continue
                n = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
                conn.close()
                if n == 0:
                    continue
                self.path, self.table, self.columns = path, table, cols
                # 指标表与名录同库时不能 ATTACH 自己，查询直接用表名
                self.same_db = path.resolve() == FUNDS_DB.resolve()
                self.source_label = f"{label} · {path.name}::{table} · {n} 行"
                return
            except sqlite3.Error:
                continue

    def resolve(self, candidates: list[str], period: str) -> str | None:
        """返回第一个真实存在的列名。"""
        p = PERIODS.get(period, period or "incep")
        for tpl in candidates:
            col = tpl.format(p=p)
            if col in self.columns:
                return col
        return None

    def availability(self) -> dict:
        """指标可用性矩阵：group → {period → 列名或 None}"""
        out = {}
        for g in METRIC_GROUPS + EXCESS_GROUPS:
            out[g["key"]] = {p: self.resolve(g["cols"], p) for p in PERIODS}
        return out


METRICS = Metrics()
CONFIG = load_config()


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{FUNDS_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    if METRICS.path and METRICS.table and not METRICS.same_db:
        conn.execute("ATTACH DATABASE ? AS m", (f"file:{METRICS.path}?mode=ro",))
    return conn


def metric_ref() -> str:
    """指标表的 SQL 引用。同库时不能带 schema 前缀（ATTACH 自己会失败）。"""
    if not (METRICS.path and METRICS.table):
        return ""
    return f'"{METRICS.table}"' if METRICS.same_db else f'm."{METRICS.table}"'


def metric_join() -> tuple[str, str]:
    if METRICS.path and METRICS.table:
        return f' LEFT JOIN {metric_ref()} mx ON mx.fund_id = f.fund_id', "mx"
    return "", ""


# ---------------------------------------------------------------- 查询构造
def build_where(body: dict) -> tuple[list[str], list, list[str]]:
    """把筛选条件翻译为 SQL。返回 (clauses, params, warnings)。"""
    where: list[str] = ["f.fund_id LIKE 'HF%'"]
    params: list[object] = []
    warnings: list[str] = []

    # 策略（按名称匹配，名录库存的是中文名）
    for level, key in (("first_strategy", "l1"), ("second_strategy", "l2"), ("third_strategy", "l3")):
        vals = body.get(key) or []
        vals = [v for v in vals if isinstance(v, str) and v]
        if vals:
            where.append(f'f."{level}" IN ({",".join("?" * len(vals))})')
            params.extend(vals)

    # 成立时间：站点编码或自定义 [min,max)
    age = body.get("age")
    if isinstance(age, str) and age in AGE_RANGE:
        lo, hi = AGE_RANGE[age]
        where.append(f"date(f.inception_date) <= date('now', '-{lo} years')")
        if hi is not None:
            where.append(f"date(f.inception_date) > date('now', '-{hi} years')")
    elif isinstance(age, dict) and (age.get("min") is not None or age.get("max") is not None):
        if age.get("min") is not None:
            where.append(f"date(f.inception_date) <= date('now', '-{float(age['min'])} years')")
        if age.get("max") is not None:
            where.append(f"date(f.inception_date) > date('now', '-{float(age['max'])} years')")

    # 风险等级
    risk = [str(r) for r in (body.get("risk") or [])]
    if risk:
        where.append(f'f.risk_level IN ({",".join("?" * len(risk))})')
        params.extend(risk)

    # 运行状态 / 在售
    status = [str(s) for s in (body.get("status") or [])]
    if status:
        where.append(f'f.fund_status IN ({",".join("?" * len(status))})')
        params.extend(status)

    if body.get("sale") in (0, 1, "0", "1"):
        where.append("f.is_sale = ?")
        params.append(str(body["sale"]))

    # 公司规模档位（排行页 company_asset_size，1-6 对应 0-5亿 … 100亿以上）
    # 注意：参数名不能用 size，它与分页 size 冲突
    sizes = []
    for s in body.get("company_size") or []:
        try:
            sizes.append(int(s))
        except (TypeError, ValueError):
            continue
    if sizes:
        where.append(f'mx."company_asset_size" IN ({",".join("?" * len(sizes))})')
        params.extend(sizes)

    # 所在地区
    provinces = [str(x) for x in (body.get("province") or []) if str(x)]
    if provinces:
        where.append(f'mx."province" IN ({",".join("?" * len(provinces))})')
        params.extend(provinces)

    # 指标阈值：{"field": "ret", "period": "1y", "op": ">=", "value": 0.1}
    for m in body.get("metrics") or []:
        key, period, op, val = m.get("field"), m.get("period", ""), m.get("op", ">="), m.get("value")
        if not key or val is None or op not in (">=", "<=", ">", "<"):
            continue
        group = next((g for g in METRIC_GROUPS + EXCESS_GROUPS if g["key"] == key), None)
        if not group:
            continue
        col = METRICS.resolve(group["cols"], period)
        if not col:
            warnings.append(f"{group['label']}（{period or '成立以来'}）当前无数据，该条件已忽略")
            continue
        where.append(f'mx."{col}" IS NOT NULL')
        where.append(f'CAST(mx."{col}" AS REAL) {op} ?')
        params.append(float(val))

    # 特色筛选
    unit = CONFIG.get("metric_unit", "decimal")
    for code in body.get("labels") or []:
        label = next((l for l in CONFIG["labels"] if l["value"] == str(code)), None)
        if not label:
            continue
        res = translate_label(label, unit, has_col=lambda c: c in METRICS.columns)
        if res["unsupported"]:
            warnings.append(
                f"「{label['label']}」有 {len(res['unsupported'])} 条规则无法落到现有字段，"
                f"结果仅按可执行部分筛选"
            )
        where.extend(res["sql"])
        params.extend(res["params"])

    return where, params, warnings


def resolve_sort(body: dict) -> tuple[str, str]:
    """返回 (排序表达式, 方向)。"""
    s = body.get("sort") or {}
    key, period, direction = s.get("field"), s.get("period", ""), s.get("dir", "desc")

    if key in ("inception_date", "fund_name", "risk_level", "register_number"):
        return f"f.{key}", "desc" if direction == "desc" else "asc"

    group = next((g for g in METRIC_GROUPS + EXCESS_GROUPS if g["key"] == key), None)
    if group:
        col = METRICS.resolve(group["cols"], period)
        if col:
            return f'CAST(mx."{col}" AS REAL)', "desc" if direction == "desc" else "asc"

    return "f.inception_date", "desc"


# ---------------------------------------------------------------- HTTP 处理
class Handler(BaseHTTPRequestHandler):
    server_version = "PPWRank/1.0"

    def log_message(self, fmt, *args):  # 精简日志
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _json(self, obj, code: int = 200):
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _file(self, path: Path):
        if not path.exists() or not path.is_file():
            self.send_error(404)
            return
        mime = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8"}.get(
            path.suffix, "application/octet-stream")
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        p = urlparse(self.path).path
        if p in ("/", "/index.html"):
            self._file(APP / "static" / "index.html")
        elif p.startswith("/static/"):
            self._file(APP / p.lstrip("/"))
        elif p == "/api/meta":
            self._safe(api_meta)
        elif p.startswith("/api/fund/"):
            fid = p.rsplit("/", 1)[-1]
            self._safe(lambda: api_fund(fid))
        else:
            self.send_error(404)

    def _safe(self, fn):
        try:
            self._json(fn())
        except Exception as exc:
            import traceback
            traceback.print_exc()
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_POST(self):
        if urlparse(self.path).path != "/api/query":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json({"error": "请求体不是合法 JSON"}, 400)
            return
        try:
            self._json(api_query(body))
        except Exception as exc:  # 便于前端显示而不是白屏
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)


def _label_support(label: dict) -> dict:
    """预先算出一条特色筛选有多少规则能落到现有字段，供前端标注「部分可用」。"""
    unit = CONFIG.get("metric_unit", "decimal")
    res = translate_label(label, unit, has_col=lambda c: c in METRICS.columns)
    tags = label.get("tags") or []
    return {
        "total": len(tags),
        "ok": len(tags) - len(res["unsupported"]),
        "unsupported": res["unsupported"],
    }


def api_meta() -> dict:
    conn = connect()
    total = conn.execute("SELECT COUNT(*) FROM funds f WHERE f.fund_id LIKE 'HF%'").fetchone()[0]

    def dist(col: str):
        return [
            {"value": r[0], "count": r[1]}
            for r in conn.execute(
                f'SELECT f."{col}", COUNT(*) FROM funds f WHERE f.fund_id LIKE \'HF%\' '
                f'GROUP BY 1 ORDER BY 2 DESC')
        ]

    # 各指标维度的实际覆盖率
    avail = METRICS.availability()
    coverage = {}
    if METRICS.path and METRICS.table:
        for g in METRIC_GROUPS + EXCESS_GROUPS:
            col = METRICS.resolve(g["cols"], "1y") or METRICS.resolve(g["cols"], "")
            if col:
                n = conn.execute(
                    f'SELECT COUNT(*) FROM funds f JOIN {metric_ref()} mx '
                    f'ON mx.fund_id = f.fund_id WHERE f.fund_id LIKE \'HF%\' '
                    f'AND mx."{col}" IS NOT NULL').fetchone()[0]
                coverage[g["key"]] = {"column": col, "filled": n, "total": total}

    result = {
        "as_of": date.today().isoformat(),
        "total_private": total,
        "metrics_source": METRICS.source_label,
        "metrics_ready": bool(METRICS.path),
        "metric_coverage": coverage,
        "metric_availability": avail,
        "options": {
            "strategy": CONFIG["strategy"],
            "age_bucket": CONFIG["age_bucket"],
            "risk_level": CONFIG["risk_level"],
            "company_size": CONFIG["company_size"],
            "org_type": CONFIG["org_type"],
            "period": CONFIG["period"],
            "labels": [
                {**l, "support": _label_support(l)} for l in CONFIG["labels"]
            ],
            "metric_groups": [{"key": g["key"], "label": g["label"], "dir": g["dir"]} for g in METRIC_GROUPS],
            "excess_groups": [{"key": g["key"], "label": g["label"], "dir": g["dir"]} for g in EXCESS_GROUPS],
        },
        "dist": {
            "first_strategy": dist("first_strategy"),
            "second_strategy": dist("second_strategy"),
            "risk_level": dist("risk_level"),
            "is_sale": dist("is_sale"),
            "fund_status": dist("fund_status"),
        },
    }
    # 公司规模 / 所在地区：来自排行页回包，随指标表一起可用
    if METRICS.path and METRICS.table:
        for key, col in (("company_size", "company_asset_size"), ("province", "province")):
            try:
                result["dist"][key] = [
                    {"value": r[0], "count": r[1]}
                    for r in conn.execute(
                        f'SELECT mx."{col}", COUNT(*) FROM {metric_ref()} mx '
                        f"JOIN funds f ON f.fund_id = mx.fund_id "
                        f"WHERE f.fund_id LIKE 'HF%' AND mx.\"{col}\" IS NOT NULL "
                        f"AND mx.\"{col}\" <> '' GROUP BY 1 ORDER BY 2 DESC")
                ]
            except sqlite3.Error:
                result["dist"][key] = []
    else:
        result["dist"]["company_size"] = []
        result["dist"]["province"] = []

    conn.close()
    return result


def api_query(body: dict) -> dict:
    where, params, warnings = build_where(body)
    order_expr, order_dir = resolve_sort(body)
    page = max(1, int(body.get("page") or 1))
    size = min(200, max(5, int(body.get("size") or 20)))
    offset = (page - 1) * size

    join_sql, alias = metric_join()
    where_sql = " AND ".join(where)

    conn = connect()
    total = conn.execute(
        f"SELECT COUNT(*) FROM funds f{join_sql} WHERE {where_sql}", params
    ).fetchone()[0]

    select_cols = ", ".join(f'f."{c}"' for c in FUND_COLS)
    rows = conn.execute(
        f"SELECT {select_cols} FROM funds f{join_sql} WHERE {where_sql} "
        f"ORDER BY {order_expr} IS NULL, {order_expr} {order_dir}, f.fund_id "
        f"LIMIT ? OFFSET ?",
        params + [size, offset],
    ).fetchall()

    # 附带当前排序指标的值，便于表格展示
    metric_vals: dict[str, object] = {}
    s = body.get("sort") or {}
    group = next((g for g in METRIC_GROUPS + EXCESS_GROUPS if g["key"] == s.get("field")), None)
    if group and alias:
        col = METRICS.resolve(group["cols"], s.get("period", ""))
        if col:
            ids = [r["fund_id"] for r in rows]
            if ids:
                q = (f'SELECT fund_id, "{col}" AS v FROM {metric_ref()} '
                     f'WHERE fund_id IN ({",".join("?" * len(ids))})')
                metric_vals = {r[0]: r[1] for r in conn.execute(q, ids)}
    conn.close()

    out_rows = []
    for i, r in enumerate(rows):
        d = {k: r[k] for k in FUND_COLS}
        d["rank"] = offset + i + 1
        if metric_vals:
            d["sort_value"] = metric_vals.get(r["fund_id"])
        out_rows.append(d)

    return {
        "total": total,
        "page": page,
        "size": size,
        "pages": (total + size - 1) // size,
        "sort": {"field": s.get("field"), "period": s.get("period", ""), "dir": order_dir},
        "warnings": warnings,
        "rows": out_rows,
    }


def api_fund(fund_id: str) -> dict:
    conn = connect()
    row = conn.execute(
        f'SELECT {", ".join(chr(34)+c+chr(34) for c in FUND_COLS)} FROM funds WHERE fund_id = ?',
        (fund_id,),
    ).fetchone()
    if not row:
        conn.close()
        return {"error": "未找到该基金"}
    out = {"fund": dict(row), "metrics": None}
    if METRICS.path and METRICS.table:
        m = conn.execute(
            f'SELECT * FROM {metric_ref()} WHERE fund_id = ?', (fund_id,)
        ).fetchone()
        if m:
            out["metrics"] = {k: m[k] for k in m.keys() if k != "raw_json"}
    conn.close()
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()

    if not FUNDS_DB.exists():
        sys.exit(f"缺少名录库: {FUNDS_DB}")
    print(f"名录库   : {FUNDS_DB}")
    print(f"指标数据源: {METRICS.source_label}")
    print(f"服务地址 : http://{args.host}:{args.port}")
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
