#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local private-fund screening and portfolio-analysis web server."""

from __future__ import annotations

import argparse
import json
import math
import mimetypes
import sqlite3
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pandas as pd
import numpy as np

from .analytics import (
    MetricConfig,
    _series_from_rows,
    analyze_portfolio,
    calendar_return_matrix,
    connect,
    drawdown_details,
    interval_metrics,
    METRIC_VERSION,
    optimize_portfolio,
    primary_weekly_returns,
    series_metrics,
)
from .migrations import CURRENT_SCHEMA_VERSION, ensure_schema
from .integrate import OUT_DB
from .candidate_pool import (
    build_candidate_pool,
    diff_candidate_pools,
    get_candidate_pool_run,
    list_candidate_pool_runs,
    query_candidate_pool_items,
)
from .equal_weight_search import (
    get_equal_weight_search,
    list_equal_weight_searches,
    search_equal_weight_subsets,
)
from .market_data_engine import market_summary
from .metric_definitions import metric_definition_catalog
from .etf_portfolio import (
    analyze_etf_portfolio,
    backtest_etf_rotation,
    build_etf_candidate_pool,
    etf_portfolio_summary,
    search_etf_equal_weights,
    walk_forward_etf,
)
from .screening_engine import (
    compare_group_portfolios,
    delete_custom_preset,
    export_run_csv,
    get_screening_run,
    latest_group_candidates,
    latest_group_runs,
    list_presets,
    run_all_system_presets,
    run_screening,
    save_custom_preset,
)
from .walk_forward import get_walk_forward_run, run_walk_forward
from .unified_universe import (
    instrument_detail,
    query_instruments,
    suggest_instruments,
    universe_stats,
)
from .v2_domain import (
    API_VERSION as V2_API_VERSION,
    get_v2_instrument,
    list_v2_instruments,
    v2_universe_summary,
)
from .strategy_classification import (
    get_classification_history,
    list_strategy_classifications,
    list_taxonomy,
    seed_strategy_classifications,
    update_strategy_classification,
)
from .strategy_profile import (
    build_strategy_profile,
    get_latest_profile_snapshot,
    run_strategy_profiles,
)
from .factor_catalog import list_factor_catalog
from .factor_sources import list_factor_sources
from .factor_quality_rating_api import (
    RatingReadError,
    explain_factor_quality_rating,
    get_factor_quality_rating,
    get_factor_quality_rating_run_detail,
    list_current_factor_quality_ratings,
    list_factor_quality_rating_runs,
)


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
APP_VERSION = "2.1.0-dev.3"


def rows_json(rows: list[sqlite3.Row]) -> list[dict]:
    return [dict(row) for row in rows]


def persist_optimization_result(result: dict, name: str = "") -> int:
    conn = connect(readonly=False)
    try:
        cursor = conn.execute(
            """
            INSERT INTO portfolio_runs(
              run_type,status,metric_version,config_json,result_json,
              sample_start,sample_end,observations,warnings_json,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                result.get("objective", "risk_constrained_growth"),
                "success" if result.get("feasible") else "infeasible",
                result.get("metric_version"),
                json.dumps(
                    {
                        "name": name,
                        "constraints": result.get("constraints", {}),
                        "method_status": result.get("method_status", {}),
                    },
                    ensure_ascii=False,
                ),
                json.dumps(result, ensure_ascii=False),
                result.get("sample_start"),
                result.get("sample_end"),
                result.get("observations"),
                json.dumps(result.get("warnings", []), ensure_ascii=False),
                datetime.now(timezone.utc).astimezone().isoformat(
                    timespec="seconds"
                ),
            ),
        )
        run_id = int(cursor.lastrowid)
        for solution_index, solution in enumerate(result.get("solutions", [])):
            for canonical_id, weight in solution.get("weights", {}).items():
                conn.execute(
                    """
                    INSERT INTO portfolio_weights(
                      run_id,solution_index,canonical_id,weight
                    ) VALUES(?,?,?,?)
                    """,
                    (run_id, solution_index, canonical_id, float(weight)),
                )
        conn.commit()
        return run_id
    finally:
        conn.close()


def clean_float(value: object, default: float | None = None) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def query_products(params: dict[str, list[str]]) -> dict:
    def one(name: str, default: str = "") -> str:
        return (params.get(name) or [default])[0]

    clauses = ["1=1"]
    values: list[object] = []
    keyword = one("q").strip()
    if keyword:
        clauses.append(
            "(m.display_name LIKE ? OR m.company LIKE ? OR m.manager LIKE ?)"
        )
        values.extend([f"%{keyword}%"] * 3)
    strategies = [x for x in one("strategy").split(",") if x]
    if strategies:
        clauses.append(
            f"m.strategy IN ({','.join('?' for _ in strategies)})"
        )
        values.extend(strategies)
    source = one("source")
    if source:
        clauses.append("m.primary_source=?")
        values.append(source)

    numeric_filters = {
        "min_years": ("m.years >= ?", 1.0),
        "min_obs": ("m.weekly_obs >= ?", 0.0),
        "min_sharpe": ("m.sharpe >= ?", 0.0),
        "max_vol": ("m.annual_vol <= ?", 0.0),
        "min_vol": ("m.annual_vol >= ?", 0.0),
        "max_dd": ("m.max_drawdown >= ?", -1.0),
        "min_return": ("m.annual_return >= ?", 0.0),
        "max_autocorr": ("m.autocorr1 <= ?", 0.0),
    }
    for name, (sql, comparison) in numeric_filters.items():
        raw = one(name)
        if raw == "":
            continue
        value = clean_float(raw)
        if value is not None and value > comparison:
            clauses.append(sql)
            values.append(value)
    for name, sql in (
        ("min_skew", "m.skew >= ?"),
        ("max_skew", "m.skew <= ?"),
        ("min_kurtosis", "m.excess_kurtosis >= ?"),
        ("max_kurtosis", "m.excess_kurtosis <= ?"),
    ):
        raw = one(name)
        if raw == "":
            continue
        value = clean_float(raw)
        if value is not None:
            clauses.append(sql)
            values.append(value)
    if one("exclude_negative_skew") == "1":
        clauses.append("m.skew IS NOT NULL AND m.skew >= -0.5")
    if one("exclude_fat_tail") == "1":
        clauses.append(
            "m.excess_kurtosis IS NOT NULL AND m.excess_kurtosis <= 5.0"
        )
    if one("exclude_smoothing") == "1":
        clauses.append("m.smoothing_flag=0")
    quality_grades = [
        value.upper()
        for value in one("grades").split(",")
        if value.upper() in {"A", "B", "C", "D"}
    ]
    if quality_grades:
        clauses.append(
            f"m.data_quality_grade IN ({','.join('?' for _ in quality_grades)})"
        )
        values.extend(quality_grades)
    if one("exclude_concentration") == "1":
        clauses.append("m.concentration_flag=0")

    analysis_obs = clean_float(one("min_analysis_obs"))
    if analysis_obs is not None and analysis_obs > 0:
        clauses.append("m.analysis_obs >= ?")
        values.append(analysis_obs)
    min_ex_best_1 = clean_float(one("min_ex_best_1"))
    if min_ex_best_1 is not None:
        clauses.append("m.cagr_ex_best_1 >= ?")
        values.append(min_ex_best_1)
    max_best_1_share = clean_float(one("max_best_1_share"))
    if max_best_1_share is not None and max_best_1_share >= 0:
        clauses.append("m.best_1w_share <= ?")
        values.append(max_best_1_share)

    sort_fields = {
        "sharpe", "annual_return", "annual_vol", "max_drawdown", "calmar",
        "sortino", "years", "nav_count", "es95", "es99", "autocorr1",
        "cagr_ex_best_1", "best_1w_share", "analysis_obs", "long_gap_rate",
        "skew", "excess_kurtosis",
    }
    sort = one("sort", "sharpe")
    if sort not in sort_fields:
        sort = "sharpe"
    direction = "ASC" if one("dir").upper() == "ASC" else "DESC"
    page = max(1, int(clean_float(one("page", "1"), 1) or 1))
    size = min(200, max(10, int(clean_float(one("size", "50"), 50) or 50)))
    where = " AND ".join(clauses)
    conn = connect()
    total = conn.execute(
        f"SELECT COUNT(*) FROM product_metrics m WHERE {where}", values
    ).fetchone()[0]
    rows = conn.execute(
        f"""
        SELECT m.*,p.source_count
        FROM product_metrics m
        LEFT JOIN products p ON p.canonical_id=m.canonical_id
        WHERE {where}
        ORDER BY m."{sort}" IS NULL, m."{sort}" {direction}, m.display_name
        LIMIT ? OFFSET ?
        """,
        values + [size, (page - 1) * size],
    ).fetchall()
    conn.close()
    return {
        "total": total,
        "page": page,
        "size": size,
        "rows": rows_json(rows),
    }


def meta_payload() -> dict:
    conn = connect()
    universe = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    source_products = conn.execute("SELECT COUNT(*) FROM source_products").fetchone()[0]
    cross_source = conn.execute(
        "SELECT COUNT(*) FROM products WHERE source_count>1"
    ).fetchone()[0]
    nav_points = conn.execute("SELECT COUNT(*) FROM nav_history").fetchone()[0]
    metrics = conn.execute("SELECT COUNT(*) FROM product_metrics").fetchone()[0]
    date_range = conn.execute(
        "SELECT MIN(nav_date),MAX(nav_date) FROM nav_history"
    ).fetchone()
    long_history = conn.execute(
        "SELECT COUNT(*) FROM product_metrics WHERE years>=3"
    ).fetchone()[0]
    smoothing = conn.execute(
        "SELECT COUNT(*) FROM product_metrics WHERE smoothing_flag=1"
    ).fetchone()[0]
    quality_rows = conn.execute(
        """
        SELECT data_quality_grade,COUNT(*)
        FROM product_metrics
        GROUP BY data_quality_grade
        ORDER BY data_quality_grade
        """
    ).fetchall()
    concentration_alerts = conn.execute(
        "SELECT COUNT(*) FROM product_metrics WHERE concentration_flag=1"
    ).fetchone()[0]
    market_series_count = conn.execute(
        "SELECT COUNT(*) FROM market_series_catalog"
    ).fetchone()[0]
    schema_version = conn.execute(
        "SELECT MAX(version) FROM schema_version"
    ).fetchone()[0] if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone() else None
    source_rows = conn.execute(
        """
        SELECT s.source,s.products,s.series_products,s.nav_rows,s.first_date,s.last_date
        FROM source_stats s
        ORDER BY s.nav_rows DESC
        """
    ).fetchall()
    strategy_rows = conn.execute(
        """
        SELECT strategy,COUNT(*) n,
               ROUND(AVG(annual_return),4) avg_return,
               ROUND(AVG(CASE WHEN ABS(sharpe)<=20 THEN sharpe END),3) avg_sharpe
        FROM product_metrics GROUP BY strategy ORDER BY n DESC
        """
    ).fetchall()
    extreme_sharpe = conn.execute(
        "SELECT COUNT(*) FROM product_metrics WHERE ABS(sharpe)>20"
    ).fetchone()[0]
    conn.close()
    return {
        "api_version": "v2",
        "metric_version": METRIC_VERSION,
        "schema_version": schema_version,
        "universe": universe,
        "source_products": source_products,
        "cross_source_products": cross_source,
        "nav_points": nav_points,
        "metrics": metrics,
        "long_history": long_history,
        "smoothing_products": smoothing,
        "quality_grades": {row[0]: row[1] for row in quality_rows},
        "concentration_alerts": concentration_alerts,
        "market_series_count": market_series_count,
        "extreme_sharpe_products": extreme_sharpe,
        "date_range": {"first": date_range[0], "last": date_range[1]},
        "sources": rows_json(source_rows),
        "strategies": rows_json(strategy_rows),
        "method": {
            "merge": "备案号、规范化全名、规范化基础名称的保守匹配",
            "metrics": "复权净值；按实际披露频率年化；CAGR按实际存续期计算",
            "risk_free_rate": 0.0,
            "market_regime": (
                "独立市场压力使用中证全指全收益滚动104周20%分位；"
                "产品池横截面代理单独保留，不得混同"
            ),
        },
    }


def suggestions_payload() -> dict:
    conn = connect()
    candidates = conn.execute(
        """
        SELECT m.*,p.source_count
        FROM product_metrics m
        JOIN products p ON p.canonical_id=m.canonical_id
        WHERE m.years>=3
          AND m.weekly_obs>=156
          AND m.annual_vol BETWEEN 0.05 AND 0.18
          AND m.max_drawdown>=-0.20
          AND m.sharpe>=0.8
          AND m.smoothing_flag=0
          AND (m.data_quality_grade IS NULL OR m.data_quality_grade IN ('A','B'))
        ORDER BY m.sharpe DESC
        LIMIT 120
        """
    ).fetchall()
    conn.close()
    if not candidates:
        return {"rows": []}
    by_id = {row["canonical_id"]: row for row in candidates}
    returns = primary_weekly_returns(list(by_id))
    corr = returns.corr(min_periods=20)
    selected = [candidates[0]["canonical_id"]]
    strategy_counts: dict[str, int] = {}
    strategy_counts[candidates[0]["strategy"]] = 1
    remaining = {row["canonical_id"] for row in candidates[1:]}

    while remaining and len(selected) < 10:
        best_id = None
        best_score = float("inf")
        for canonical_id in remaining:
            row = by_id[canonical_id]
            correlations = []
            for chosen in selected:
                value = corr.loc[canonical_id, chosen] if (
                    canonical_id in corr.index and chosen in corr.columns
                ) else math.nan
                correlations.append(
                    abs(float(value)) if math.isfinite(float(value)) else 0.30
                )
            avg_corr = sum(correlations) / len(correlations)
            strategy_penalty = 0.08 * strategy_counts.get(row["strategy"], 0)
            score = avg_corr + strategy_penalty
            if score < best_score:
                best_score = score
                best_id = canonical_id
        if best_id is None:
            break
        selected.append(best_id)
        remaining.remove(best_id)
        strategy = by_id[best_id]["strategy"]
        strategy_counts[strategy] = strategy_counts.get(strategy, 0) + 1

    return {
        "rows": [dict(by_id[canonical_id]) for canonical_id in selected],
        "mean_abs_correlation": _mean_pair_abs_corr(corr, selected),
    }


def _mean_pair_abs_corr(corr, ids: list[str]) -> float | None:
    values = []
    for index, left in enumerate(ids):
        for right in ids[index + 1:]:
            try:
                value = float(corr.loc[left, right])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(value):
                values.append(abs(value))
    return sum(values) / len(values) if values else None


def product_payload(canonical_id: str) -> dict:
    conn = connect()
    product = conn.execute(
        """
        SELECT * FROM products WHERE canonical_id=?
        """,
        (canonical_id,),
    ).fetchone()
    if product is None:
        conn.close()
        raise KeyError(canonical_id)
    metrics_row = conn.execute(
        "SELECT * FROM product_metrics WHERE canonical_id=?",
        (canonical_id,),
    ).fetchone()
    rows = conn.execute(
        """
        SELECT n.nav_date,n.unit_nav,n.acc_nav,n.adj_nav,n.quality
        FROM products p
        JOIN nav_history n
          ON n.source=p.primary_source AND n.source_id=p.primary_source_id
        WHERE p.canonical_id=? ORDER BY n.nav_date
        """,
        (canonical_id,),
    ).fetchall()
    conn.close()
    product_data = dict(product)
    if metrics_row is not None:
        product_data.update({
            f"metric_{key}": metrics_row[key]
            for key in metrics_row.keys()
            if key not in product_data
        })
    series = _series_from_rows(
        [(row["nav_date"], row["adj_nav"]) for row in rows]
    )
    summary = series_metrics(series) if not series.empty else None
    if summary:
        summary.pop("weekly_series", None)
    return_returns = (
        series.pct_change(fill_method=None)
        .replace([np.inf, -np.inf], np.nan)
        .dropna()
    )
    histogram = []
    if len(return_returns) >= 5:
        values = return_returns.to_numpy(dtype=float)
        lower = float(np.quantile(values, 0.01))
        upper = float(np.quantile(values, 0.99))
        if upper <= lower:
            upper = lower + 1e-8
        counts, edges = np.histogram(
            np.clip(values, lower, upper),
            bins=20,
            range=(lower, upper),
        )
        histogram = [
            {
                "start": float(edges[index]),
                "end": float(edges[index + 1]),
                "count": int(counts[index]),
            }
            for index in range(len(counts))
        ]
    distribution = {}
    if summary:
        skew = summary.get("skew")
        kurtosis = summary.get("excess_kurtosis")
        observations = summary.get("analysis_obs") or 0
        warnings = []
        if observations < 20:
            warnings.append("样本不足，分布判断不稳定")
        if skew is not None and skew <= -0.5:
            warnings.append("显著负偏")
        if skew is not None and skew >= 0.5:
            warnings.append("显著正偏，需检查极端盈利依赖")
        if kurtosis is not None and kurtosis >= 5:
            warnings.append("高峰度厚尾")
        distribution = {
            "skew": skew,
            "excess_kurtosis": kurtosis,
            "worst_single_period": (
                float(return_returns.min()) if len(return_returns) else None
            ),
            "best_single_period": (
                float(return_returns.max()) if len(return_returns) else None
            ),
            "observations": int(observations),
            "warnings": warnings,
            "status": "；".join(warnings) if warnings else "分布未见明显极偏或厚尾",
        }
    intervals = interval_metrics(series) if not series.empty else []
    calendar_returns = calendar_return_matrix(series)
    curve = []
    if not series.empty:
        rebased = series / float(series.iloc[0])
        running = rebased.cummax()
        drawdown = rebased / running - 1
        frame = pd.DataFrame({
            "date": rebased.index,
            "nav_index": rebased.to_numpy(),
            "drawdown": drawdown.to_numpy(),
        })
        stride = max(1, len(frame) // 800)
        frame = frame.iloc[::stride]
        if len(frame) == 0 or frame.iloc[-1]["date"] != rebased.index[-1]:
            frame = pd.concat([
                frame,
                pd.DataFrame([{
                    "date": rebased.index[-1],
                    "nav_index": float(rebased.iloc[-1]),
                    "drawdown": float(drawdown.iloc[-1]),
                }]),
            ], ignore_index=True)
        curve = [
            {
                "date": pd.Timestamp(row["date"]).strftime("%Y-%m-%d"),
                "nav_index": float(row["nav_index"]),
                "drawdown": float(row["drawdown"]),
            }
            for _, row in frame.iterrows()
        ]
    drawdown = drawdown_details(series) if not series.empty else None
    stride = max(1, len(rows) // 500)
    sampled = rows[::stride]
    if rows and sampled[-1]["nav_date"] != rows[-1]["nav_date"]:
        sampled.append(rows[-1])
    return {
        "api_version": "v2",
        "metric_version": METRIC_VERSION,
        "product": product_data,
        "summary": summary,
        "return_histogram": histogram,
        "distribution": distribution,
        "intervals": intervals,
        "calendar_returns": calendar_returns,
        "drawdown": drawdown,
        "curve": curve,
        "series": rows_json(sampled),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "PrivatePortfolio/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def send_json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(
            payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_download(
        self,
        filename: str,
        body: bytes,
        content_type: str,
    ) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{filename}"',
        )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def serve_file(self, path: Path) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        data = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self.serve_file(STATIC / "index.html")
            return
        if parsed.path.startswith("/static/"):
            self.serve_file(STATIC / parsed.path.removeprefix("/static/"))
            return
        if parsed.path == "/api/health":
            self.send_json({
                "ok": OUT_DB.exists(),
                "app_version": APP_VERSION,
                "schema_version": CURRENT_SCHEMA_VERSION,
                "database": str(OUT_DB),
            })
            return
        if parsed.path == "/api/meta":
            self.send_json(meta_payload())
            return
        if parsed.path.startswith("/api/v5/factors/quality-ratings"):
            query = parse_qs(parsed.query)
            try:
                if parsed.path == "/api/v5/factors/quality-ratings":
                    self.send_json(
                        list_current_factor_quality_ratings(
                            factor_id=(
                                query.get("factor_id") or [None]
                            )[0],
                            effective_rating=(
                                query.get("effective_rating") or [None]
                            )[0],
                            as_of_date=(
                                query.get("as_of_date") or [None]
                            )[0],
                        )
                    )
                elif parsed.path == "/api/v5/factors/quality-ratings/runs":
                    self.send_json(
                        list_factor_quality_rating_runs(
                            limit=(query.get("limit") or ["50"])[0],
                            offset=(query.get("offset") or ["0"])[0],
                            run_status=(
                                query.get("run_status") or [None]
                            )[0],
                            factor_id=(
                                query.get("factor_id") or [None]
                            )[0],
                            quality_run_id=(
                                query.get("quality_run_id") or [None]
                            )[0],
                            as_of_from=(
                                query.get("as_of_from") or [None]
                            )[0],
                            as_of_to=(
                                query.get("as_of_to") or [None]
                            )[0],
                            rating_rule_version=(
                                query.get("rating_rule_version") or [None]
                            )[0],
                        )
                    )
                elif parsed.path.startswith(
                    "/api/v5/factors/quality-ratings/runs/"
                ):
                    run_id = unquote(
                        parsed.path.rsplit("/", 1)[-1]
                    )
                    self.send_json(
                        get_factor_quality_rating_run_detail(run_id)
                    )
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
            except RatingReadError as exc:
                self.send_json(exc.payload(), exc.status)
            return
        if parsed.path.startswith("/api/v5/factors/"):
            parts = parsed.path.strip("/").split("/")
            if (
                len(parts) == 5
                and parts[2] == "factors"
                and parts[4] == "quality-rating"
                and parts[3] not in {"quality-ratings", "catalog", "sources"}
            ):
                factor_id = unquote(parts[3])
                query = parse_qs(parsed.query)
                try:
                    self.send_json(
                        get_factor_quality_rating(
                            factor_id,
                            rating_run_id=(
                                query.get("rating_run_id") or [None]
                            )[0],
                            as_of_date=(
                                query.get("as_of_date") or [None]
                            )[0],
                        )
                    )
                except RatingReadError as exc:
                    self.send_json(exc.payload(), exc.status)
                return
            if (
                len(parts) == 6
                and parts[2] == "factors"
                and parts[4] == "quality-rating"
                and parts[5] == "explain"
                and parts[3] not in {"quality-ratings", "catalog", "sources"}
            ):
                factor_id = unquote(parts[3])
                query = parse_qs(parsed.query)
                try:
                    self.send_json(
                        explain_factor_quality_rating(
                            factor_id,
                            rating_run_id=(
                                query.get("rating_run_id") or [None]
                            )[0],
                            as_of_date=(
                                query.get("as_of_date") or [None]
                            )[0],
                        )
                    )
                except RatingReadError as exc:
                    self.send_json(exc.payload(), exc.status)
                return
        if parsed.path == "/api/v5/strategies/taxonomy":
            self.send_json(list_taxonomy())
            return
        if parsed.path == "/api/v5/factors/catalog":
            query = parse_qs(parsed.query)
            try:
                self.send_json(
                    list_factor_catalog(
                        factor_type=(query.get("factor_type") or [""])[0],
                        definition_status=(
                            query.get("definition_status") or [""]
                        )[0],
                        series_status=(
                            query.get("series_status") or [""]
                        )[0],
                        quality_status=(
                            query.get("quality_status") or [""]
                        )[0],
                        factor_group=(
                            query.get("factor_group") or [""]
                        )[0],
                    )
                )
            except ValueError as exc:
                self.send_json(
                    {
                        "api_version": "v5",
                        "error": str(exc),
                        "code": "INVALID_INPUT",
                    },
                    400,
                )
            return
        if parsed.path == "/api/v5/factors/sources":
            query = parse_qs(parsed.query)
            try:
                self.send_json(
                    list_factor_sources(
                        status=(query.get("status") or [""])[0],
                        source_kind=(query.get("kind") or [""])[0],
                    )
                )
            except ValueError as exc:
                self.send_json(
                    {
                        "api_version": "v5",
                        "error": str(exc),
                        "code": "INVALID_INPUT",
                    },
                    400,
                )
            return
        if parsed.path == "/api/v5/strategies/classifications":
            query = parse_qs(parsed.query)
            try:
                self.send_json(
                    list_strategy_classifications(
                        strategy_type=(
                            query.get("strategy_type") or [""]
                        )[0],
                        confidence=(
                            query.get("confidence") or [""]
                        )[0],
                        review_status=(
                            query.get("review_status") or [""]
                        )[0],
                        asset_class=(
                            query.get("asset_class") or [""]
                        )[0],
                        q=(query.get("q") or [""])[0],
                        include_unknown=(
                            (query.get("include_unknown") or ["1"])[0]
                            not in {"0", "false", "False"}
                        ),
                        only_with_metrics=(
                            (query.get("only_with_metrics") or ["0"])[0]
                            in {"1", "true", "True"}
                        ),
                        as_of_date=(query.get("as_of_date") or [None])[0],
                        page=int((query.get("page") or ["1"])[0]),
                        size=int((query.get("size") or ["50"])[0]),
                    )
                )
            except (TypeError, ValueError) as exc:
                self.send_json(
                    {
                        "api_version": "v5",
                        "error": str(exc),
                        "code": "INVALID_INPUT",
                    },
                    400,
                )
            return
        if parsed.path.startswith("/api/v5/strategies/"):
            parts = parsed.path.strip("/").split("/")
            if (
                len(parts) == 5
                and parts[4] == "profile"
                and parts[3] not in {"classifications", "profiles", "taxonomy"}
            ):
                instrument_id = unquote(parts[3])
                query = parse_qs(parsed.query)
                as_of_date = (query.get("as_of_date") or [None])[0]
                source = (query.get("source") or ["live"])[0]
                try:
                    if source == "snapshot":
                        snapshot = get_latest_profile_snapshot(
                            instrument_id,
                            as_of_date=as_of_date,
                        )
                        if snapshot is None:
                            self.send_json(
                                {
                                    "api_version": "v5",
                                    "error": "尚无画像快照",
                                    "code": "PROFILE_SNAPSHOT_NOT_FOUND",
                                },
                                404,
                            )
                        else:
                            self.send_json(
                                {
                                    "api_version": "v5",
                                    "snapshot": snapshot,
                                }
                            )
                    else:
                        self.send_json(
                            {
                                "api_version": "v5",
                                "profile": build_strategy_profile(
                                    instrument_id,
                                    as_of_date=as_of_date,
                                ),
                            }
                        )
                except KeyError:
                    self.send_json(
                        {
                            "api_version": "v5",
                            "error": "产品不存在",
                            "code": "INSTRUMENT_NOT_FOUND",
                        },
                        404,
                    )
                except (TypeError, ValueError) as exc:
                    self.send_json(
                        {
                            "api_version": "v5",
                            "error": str(exc),
                            "code": "INVALID_INPUT",
                        },
                        400,
                    )
                return
            if (
                len(parts) == 6
                and parts[4] == "classification"
                and parts[5] == "history"
                and parts[3] not in {"classifications", "profiles", "taxonomy"}
            ):
                instrument_id = unquote(parts[3])
                try:
                    self.send_json(
                        get_classification_history(instrument_id)
                    )
                except KeyError:
                    self.send_json(
                        {
                            "api_version": "v5",
                            "error": "产品不存在",
                            "code": "INSTRUMENT_NOT_FOUND",
                        },
                        404,
                    )
                except (TypeError, ValueError) as exc:
                    self.send_json(
                        {
                            "api_version": "v5",
                            "error": str(exc),
                            "code": "INVALID_INPUT",
                        },
                        400,
                    )
                return
        if parsed.path == "/api/v4/metric-definitions":
            self.send_json(metric_definition_catalog())
            return
        if parsed.path == "/api/v4/universe":
            query = parse_qs(parsed.query)
            try:
                self.send_json(
                    list_v2_instruments(
                        source_domain=(query.get("source_domain") or [""])[0],
                        instrument_type=(
                            query.get("instrument_type") or [""]
                        )[0],
                        asset_class=(query.get("asset_class") or [""])[0],
                        strategy=(query.get("strategy") or [""])[0],
                        quality=(query.get("quality") or [""])[0],
                        price_basis=(query.get("price_basis") or [""])[0],
                        q=(query.get("q") or [""])[0],
                        page=int((query.get("page") or ["1"])[0]),
                        size=int((query.get("size") or ["50"])[0]),
                    )
                )
            except (TypeError, ValueError) as exc:
                self.send_json(
                    {
                        "api_version": V2_API_VERSION,
                        "error": str(exc),
                    },
                    400,
                )
            return
        if parsed.path == "/api/v4/universe/summary":
            self.send_json(v2_universe_summary())
            return
        if parsed.path.startswith("/api/v4/instruments/"):
            parts = parsed.path.strip("/").split("/")
            if len(parts) < 3:
                self.send_json({"error": "缺少产品编号"}, 400)
                return
            instrument_id = unquote(parts[2])
            try:
                payload = get_v2_instrument(instrument_id)
            except KeyError:
                self.send_json(
                    {"api_version": V2_API_VERSION, "error": "产品不存在"},
                    404,
                )
                return
            if len(parts) == 4 and parts[3] == "metrics":
                instrument = payload["instrument"]
                self.send_json(
                    {
                        "api_version": V2_API_VERSION,
                        "instrument_id": instrument_id,
                        "metric_version": instrument.get("metric_version"),
                        "data_fingerprint": instrument.get("data_fingerprint"),
                        "metrics": instrument.get("metrics") or {},
                    }
                )
                return
            if len(parts) == 4 and parts[3] == "series":
                instrument = payload["instrument"]
                self.send_json(
                    {
                        "api_version": V2_API_VERSION,
                        "instrument_id": instrument_id,
                        "series_access": "source_adapter_read_only",
                        "descriptor": {
                            "price_basis": instrument.get("price_basis"),
                            "research_permission": instrument.get(
                                "research_permission"
                            ),
                            "frequency_class": instrument.get(
                                "frequency_class"
                            ),
                            "first_date": instrument.get("first_date"),
                            "last_date": instrument.get("last_date"),
                            "observation_count": instrument.get(
                                "observation_count"
                            ),
                            "lookahead_safe": instrument.get(
                                "lookahead_safe"
                            ),
                        },
                    }
                )
                return
            self.send_json(payload)
            return
        if parsed.path == "/api/v3/universe":
            self.send_json(universe_stats())
            return
        if parsed.path == "/api/candidate-pools":
            query = parse_qs(parsed.query)
            limit = int((query.get("limit") or ["20"])[0])
            self.send_json(list_candidate_pool_runs(limit))
            return
        if parsed.path == "/api/equal-weight-searches":
            query = parse_qs(parsed.query)
            raw_pool = (query.get("pool_run_id") or [""])[0]
            pool_run_id = int(raw_pool) if raw_pool else None
            self.send_json(
                list_equal_weight_searches(
                    pool_run_id=pool_run_id,
                    limit=int((query.get("limit") or ["20"])[0]),
                )
            )
            return
        if parsed.path.startswith("/api/equal-weight-searches/"):
            try:
                search_id = int(parsed.path.rsplit("/", 1)[-1])
                self.send_json(get_equal_weight_search(search_id))
            except KeyError:
                self.send_json({"error": "等权搜索结果不存在"}, 404)
            except ValueError:
                self.send_json({"error": "无效搜索编号"}, 400)
            return
        if parsed.path.startswith("/api/candidate-pools/"):
            parts = parsed.path.strip("/").split("/")
            try:
                run_id = int(parts[2])
            except (IndexError, ValueError):
                self.send_json({"error": "无效候选池编号"}, 400)
                return
            if len(parts) == 3:
                try:
                    self.send_json(get_candidate_pool_run(run_id))
                except KeyError:
                    self.send_json({"error": "候选池不存在"}, 404)
                return
            if len(parts) == 4 and parts[3] == "items":
                query = parse_qs(parsed.query)
                try:
                    payload = query_candidate_pool_items(
                        run_id,
                        decision=(query.get("decision") or [""])[0],
                        asset_class=(
                            query.get("asset_class") or [""]
                        )[0],
                        volatility_layer=(
                            query.get("layer") or [""]
                        )[0],
                        strategy=(query.get("strategy") or [""])[0],
                        q=(query.get("q") or [""])[0],
                        page=int((query.get("page") or ["1"])[0]),
                        size=int((query.get("size") or ["100"])[0]),
                    )
                    self.send_json(payload)
                except KeyError:
                    self.send_json({"error": "候选池不存在"}, 404)
                except (TypeError, ValueError) as exc:
                    self.send_json({"error": str(exc)}, 400)
                return
            if len(parts) == 5 and parts[3] == "diff":
                try:
                    other_run_id = int(parts[4])
                    self.send_json(
                        diff_candidate_pools(run_id, other_run_id)
                    )
                except KeyError:
                    self.send_json({"error": "候选池不存在"}, 404)
                except (TypeError, ValueError) as exc:
                    self.send_json({"error": str(exc)}, 400)
                return
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if parsed.path == "/api/products":
            params = parse_qs(parsed.query)
            universe = (params.get("universe") or ["private"])[0]
            if universe in {"public", "all"}:
                self.send_json(query_instruments(params))
            else:
                self.send_json(query_products(params))
            return
        if parsed.path == "/api/suggestions":
            universe = (parse_qs(parsed.query).get("universe") or ["private"])[0]
            if universe in {"public", "all"}:
                self.send_json(suggest_instruments(universe))
            else:
                self.send_json(suggestions_payload())
            return
        if parsed.path == "/api/portfolio/runs":
            conn = connect()
            try:
                rows = conn.execute(
                    """
                    SELECT run_id,run_type,status,metric_version,sample_start,
                           sample_end,observations,created_at
                    FROM portfolio_runs ORDER BY run_id DESC LIMIT 100
                    """
                ).fetchall()
            finally:
                conn.close()
            self.send_json({"runs": rows_json(rows)})
            return
        if parsed.path.startswith("/api/portfolio/runs/"):
            try:
                run_id = int(parsed.path.rsplit("/", 1)[-1])
            except ValueError:
                self.send_json({"error": "无效运行编号"}, 400)
                return
            conn = connect()
            try:
                row = conn.execute(
                    "SELECT * FROM portfolio_runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
            finally:
                conn.close()
            if row is None:
                self.send_json({"error": "优化运行不存在"}, 404)
            else:
                payload = dict(row)
                payload["config"] = json.loads(payload.pop("config_json"))
                payload["result"] = json.loads(payload.pop("result_json"))
                payload["warnings"] = json.loads(
                    payload.pop("warnings_json")
                )
                self.send_json(payload)
            return
        if parsed.path == "/api/screening/presets":
            self.send_json({"presets": list_presets()})
            return
        if parsed.path == "/api/screening/groups":
            self.send_json(latest_group_runs())
            return
        if parsed.path == "/api/screening/results":
            query = parse_qs(parsed.query)
            run_id = (query.get("run_id") or [""])[0]
            if not run_id:
                self.send_json({"error": "缺少 run_id"}, 400)
                return
            try:
                payload = get_screening_run(
                    run_id,
                    status=(query.get("status") or [None])[0],
                    limit=int((query.get("limit") or ["5000"])[0]),
                )
                self.send_json(payload)
            except KeyError:
                self.send_json({"error": "筛选运行不存在"}, 404)
            except (TypeError, ValueError) as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        if parsed.path == "/api/screening/group-candidates":
            query = parse_qs(parsed.query)
            group_type = (query.get("group_type") or ["mid"])[0]
            if group_type not in {"low", "mid", "high"}:
                self.send_json({"error": "无效波动率分组"}, 400)
                return
            rows = latest_group_candidates(
                group_type,
                limit=int((query.get("limit") or ["20"])[0]),
                status=(query.get("status") or ["passed"])[0],
            )
            self.send_json({"group_type": group_type, "rows": rows})
            return
        if parsed.path == "/api/screening/compare-groups":
            self.send_json(compare_group_portfolios())
            return
        if parsed.path == "/api/walk-forward":
            query = parse_qs(parsed.query)
            raw_id = (query.get("run_id") or [""])[0]
            if not raw_id:
                self.send_json({"error": "缺少 run_id"}, 400)
                return
            try:
                self.send_json(get_walk_forward_run(int(raw_id)))
            except (KeyError, ValueError):
                self.send_json({"error": "Walk-Forward 运行不存在"}, 404)
            return
        if parsed.path == "/api/screening/export":
            query = parse_qs(parsed.query)
            run_id = (query.get("run_id") or [""])[0]
            if not run_id:
                self.send_json({"error": "缺少 run_id"}, 400)
                return
            try:
                filename, text = export_run_csv(run_id)
                self.send_download(
                    filename,
                    ("\ufeff" + text).encode("utf-8"),
                    "text/csv; charset=utf-8",
                )
            except KeyError:
                self.send_json({"error": "筛选运行不存在"}, 404)
            return
        if parsed.path == "/api/v2/market/series":
            self.send_json(market_summary())
            return
        if parsed.path == "/api/etf/summary":
            self.send_json(etf_portfolio_summary())
            return
        if parsed.path == "/api/etf/catalog":
            query = parse_qs(parsed.query)
            q = (query.get("q") or [""])[0].strip()
            asset = (query.get("asset") or [""])[0].strip()
            page = max(1, int(clean_float((query.get("page") or ["1"])[0], 1) or 1))
            size = min(200, max(10, int(clean_float((query.get("size") or ["50"])[0], 50) or 50)))
            clauses = ["is_etf=1"]
            values: list[object] = []
            if q:
                clauses.append("(display_name LIKE ? OR full_name LIKE ? OR tracking_index_name LIKE ?)")
                values.extend([f"%{q}%"] * 3)
            if asset:
                clauses.append("underlying_asset=?")
                values.append(asset)
            where = " AND ".join(clauses)
            conn = connect()
            total = conn.execute(f"SELECT COUNT(*) FROM etf_catalog WHERE {where}", values).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT c.*,m.annual_return,m.annual_vol,m.sharpe,m.max_drawdown,
                       m.es95_loss,m.es99_loss,m.data_quality_grade
                FROM etf_catalog c
                LEFT JOIN etf_metric_snapshot m ON m.global_id=c.global_id
                WHERE {where}
                ORDER BY m.sharpe IS NULL,m.sharpe DESC,c.global_id
                LIMIT ? OFFSET ?
                """,
                values + [size, (page - 1) * size],
            ).fetchall()
            conn.close()
            self.send_json({"total": total, "page": page, "size": size, "rows": rows_json(rows)})
            return
        if parsed.path == "/api/etf/pools":
            conn = connect()
            rows = conn.execute(
                """
                SELECT run_id,name,status,selected_count,quality_passed_count,
                       deduplicated_count,data_cutoff,created_at
                FROM etf_candidate_pool_runs ORDER BY run_id DESC LIMIT 50
                """
            ).fetchall()
            conn.close()
            self.send_json({"pools": rows_json(rows)})
            return
        if parsed.path.startswith("/api/etf/pools/"):
            parts = parsed.path.strip("/").split("/")
            if len(parts) == 4:
                conn = connect()
                pool = conn.execute("SELECT * FROM etf_candidate_pool_runs WHERE run_id=?", (int(parts[3]),)).fetchone()
                if pool is None:
                    conn.close()
                    self.send_json({"error": "ETF候选池不存在"}, 404)
                    return
                items = conn.execute(
                    """
                    SELECT i.*,c.fund_code,c.display_name,c.tracking_index_name,
                           c.company,c.management_fee,c.custody_fee
                    FROM etf_candidate_pool_items i
                    JOIN etf_catalog c ON c.global_id=i.global_id
                    WHERE i.run_id=? ORDER BY i.decision,i.global_id
                    """,
                    (int(parts[3]),),
                ).fetchall()
                conn.close()
                payload = dict(pool)
                payload["parameters"] = json.loads(payload.pop("parameters_json"))
                payload["summary"] = json.loads(payload.pop("summary_json"))
                parsed_items = []
                for raw_item in items:
                    item = dict(raw_item)
                    item["metrics"] = json.loads(
                        item.pop("metrics_json") or "{}"
                    )
                    item["reasons"] = json.loads(
                        item.pop("reasons_json") or "[]"
                    )
                    parsed_items.append(item)
                payload["items"] = parsed_items
                self.send_json(payload)
                return
        if parsed.path == "/api/etf/searches":
            conn = connect()
            rows = conn.execute(
                """
                SELECT search_id,pool_run_id,status,method,evaluated_count,
                       feasible_count,created_at
                FROM etf_equal_weight_searches ORDER BY search_id DESC LIMIT 50
                """
            ).fetchall()
            conn.close()
            self.send_json({"searches": rows_json(rows)})
            return
        if parsed.path == "/api/v2/market/series/detail":
            query = parse_qs(parsed.query)
            series_id = (query.get("series_id") or [""])[0]
            if not series_id:
                self.send_json(
                    {"api_version": "v2", "error": "缺少 series_id"},
                    400,
                )
                return
            limit = min(
                10000,
                max(10, int(clean_float((query.get("limit") or ["2000"])[0], 2000) or 2000)),
            )
            conn = connect()
            catalog = conn.execute(
                "SELECT * FROM market_series_catalog WHERE series_id=?",
                (series_id,),
            ).fetchone()
            rows = conn.execute(
                """
                SELECT trade_date,return_value,close_value,source,frequency
                FROM market_series
                WHERE series_id=?
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                (series_id, limit),
            ).fetchall()
            conn.close()
            if catalog is None:
                self.send_json(
                    {"api_version": "v2", "error": "指数序列不存在"},
                    404,
                )
                return
            self.send_json({
                "api_version": "v2",
                "catalog": dict(catalog),
                "rows": list(reversed(rows_json(rows))),
            })
            return
        if parsed.path == "/api/v2/correlation":
            query = parse_qs(parsed.query)
            ids = [
                value
                for value in ",".join(query.get("ids", [])).split(",")
                if value
            ]
            try:
                result = analyze_portfolio(
                    ids,
                    missing_policy=(query.get("missing_policy") or ["strict"])[0],
                )
                self.send_json({
                    "api_version": "v2",
                    "metric_version": result.get("metric_version"),
                    "as_of": result.get("as_of"),
                    "observations": result.get("observations"),
                    "ids": result.get("ids"),
                    "correlation": result.get("correlation"),
                    "data_quality": result.get("data_quality"),
                    "stress": result.get("stress"),
                    "market_exposure": result.get("market_exposure"),
                    "market_catalog": result.get("market_catalog"),
                    "correlation_diagnostics": result.get(
                        "correlation_diagnostics"
                    ),
                    "warnings": result.get("warnings", []),
                })
            except ValueError as exc:
                self.send_json(
                    {"api_version": "v2", "error": str(exc), "code": "INVALID_INPUT"},
                    400,
                )
            return
        if parsed.path.startswith("/api/v2/product/"):
            parts = parsed.path.strip("/").split("/")
            if len(parts) == 5 and parts[-1] == "quality":
                canonical_id = parts[-2]
                conn = connect()
                row = conn.execute(
                    """
                    SELECT * FROM product_metrics
                    WHERE canonical_id=?
                    """,
                    (canonical_id,),
                ).fetchone()
                events = conn.execute(
                    """
                    SELECT event_date,event_type,severity,details_json
                    FROM data_quality_events
                    WHERE canonical_id=? ORDER BY event_date DESC
                    LIMIT 200
                    """,
                    (canonical_id,),
                ).fetchall()
                conn.close()
                if row is None:
                    self.send_json(
                        {"api_version": "v2", "error": "产品不存在"}, 404
                    )
                else:
                    self.send_json({
                        "api_version": "v2",
                        "metric_version": METRIC_VERSION,
                        "product": dict(row),
                        "quality_events": rows_json(events),
                    })
                return
        if parsed.path.startswith("/api/product/"):
            canonical_id = unquote(parsed.path.rsplit("/", 1)[-1])
            try:
                if canonical_id.startswith("OF:"):
                    self.send_json(instrument_detail(canonical_id))
                else:
                    self.send_json(product_payload(canonical_id))
            except KeyError:
                self.send_json({"error": "产品不存在"}, 404)
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        equal_weight_search = (
            parsed.path.startswith("/api/candidate-pools/")
            and parsed.path.endswith("/equal-weight-search")
        )
        etf_equal_weight_search = (
            parsed.path.startswith("/api/etf/pools/")
            and parsed.path.endswith("/equal-weight-search")
        )
        if parsed.path not in (
            "/api/analyze",
            "/api/optimize",
            "/api/v2/portfolio/analyze",
            "/api/v2/portfolio/optimize",
            "/api/v3/portfolio/analyze",
            "/api/v3/portfolio/optimize",
            "/api/screening/run",
            "/api/screening/run-all",
            "/api/screening/presets",
            "/api/candidate-pools/build",
            "/api/walk-forward",
            "/api/etf/pools/build",
            "/api/etf/portfolio/analyze",
            "/api/etf/rotation",
            "/api/etf/walk-forward",
            "/api/v5/strategies/classifications/run",
            "/api/v5/strategies/profiles/run",
        ) and not equal_weight_search and not etf_equal_weight_search:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("请求体必须是 JSON 对象")
            if parsed.path == "/api/v5/strategies/classifications/run":
                raw_ids = body.get("instrument_ids")
                ids = (
                    [str(item) for item in raw_ids]
                    if isinstance(raw_ids, list) and raw_ids
                    else None
                )
                self.send_json(
                    seed_strategy_classifications(
                        instrument_ids=ids,
                    )
                )
                return
            if parsed.path == "/api/v5/strategies/profiles/run":
                raw_ids = body.get("instrument_ids")
                ids: list[str] = []
                if isinstance(raw_ids, list):
                    ids = [str(item) for item in raw_ids if item]
                elif body.get("instrument_id"):
                    ids = [str(body.get("instrument_id"))]
                if not ids:
                    raise ValueError("缺少 instrument_ids 或 instrument_id")
                self.send_json(
                    run_strategy_profiles(
                        ids,
                        as_of_date=body.get("as_of_date"),
                    )
                )
                return
            if parsed.path == "/api/etf/portfolio/analyze":
                self.send_json(
                    analyze_etf_portfolio(
                        int(body.get("pool_run_id", 0)),
                        ids=[str(value) for value in body.get("ids", [])]
                        or None,
                        weighting_mode=str(body.get("weighting_mode", "equal")),
                        max_weight=float(body.get("max_weight", 0.35)),
                        max_asset_weight=float(body.get("max_asset_weight", 0.70)),
                    )
                )
                return
            if parsed.path == "/api/etf/rotation":
                self.send_json(
                    backtest_etf_rotation(
                        int(body.get("pool_run_id", 0)),
                        lookback_days=int(body.get("lookback_days", 126)),
                        rebalance_days=int(body.get("rebalance_days", 21)),
                        top_n=int(body.get("top_n", 5)),
                        transaction_cost_bps=float(
                            body.get("transaction_cost_bps", 10.0)
                        ),
                        min_underlying_assets=int(
                            body.get("min_underlying_assets", 2)
                        ),
                    )
                )
                return
            if parsed.path == "/api/etf/walk-forward":
                self.send_json(
                    walk_forward_etf(
                        int(body.get("pool_run_id", 0)),
                        train_days=int(body.get("train_days", 504)),
                        validation_days=int(
                            body.get("validation_days", 126)
                        ),
                        test_days=int(body.get("test_days", 63)),
                        step_days=int(body.get("step_days", 63)),
                        embargo_days=int(body.get("embargo_days", 5)),
                        max_candidates=int(body.get("max_candidates", 12)),
                        parameters=body.get("parameters") or body,
                    )
                )
                return
            if etf_equal_weight_search:
                parts = parsed.path.strip("/").split("/")
                try:
                    pool_run_id = int(parts[3])
                except (IndexError, ValueError) as exc:
                    raise ValueError("无效ETF候选池编号") from exc
                self.send_json(
                    search_etf_equal_weights(
                        pool_run_id,
                        parameters=body.get("parameters") or body,
                    )
                )
                return
            if parsed.path == "/api/etf/pools/build":
                self.send_json(
                    build_etf_candidate_pool(
                        name=str(body.get("name", "")),
                        parameters=body.get("parameters") or body,
                    )
                )
                return
            if equal_weight_search:
                parts = parsed.path.strip("/").split("/")
                try:
                    pool_run_id = int(parts[2])
                except (IndexError, ValueError) as exc:
                    raise ValueError("无效候选池编号") from exc
                self.send_json(
                    search_equal_weight_subsets(
                        pool_run_id,
                        parameters=body.get("parameters")
                        or body
                        or {},
                    )
                )
                return
            if parsed.path == "/api/candidate-pools/build":
                self.send_json(
                    build_candidate_pool(
                        name=str(body.get("name", "")),
                        universe_scope=str(
                            body.get("universe", "all")
                        ),
                        parameters=body.get("parameters") or {},
                    )
                )
                return
            if parsed.path == "/api/screening/run":
                preset_id = str(body.get("preset_id", ""))
                if not preset_id:
                    raise ValueError("缺少 preset_id")
                self.send_json(
                    run_screening(
                        preset_id,
                        parameter_overrides=body.get("parameters"),
                    )
                )
                return
            if parsed.path == "/api/screening/run-all":
                self.send_json(run_all_system_presets())
                return
            if parsed.path == "/api/screening/presets":
                action = str(body.get("action", "create"))
                if action in {"create", "update"}:
                    preset = save_custom_preset(
                        name=str(body.get("name", "")),
                        group_type=str(body.get("group_type", "mid")),
                        parameters=body.get("parameters") or {},
                        preset_id=body.get("preset_id"),
                        enabled=bool(body.get("enabled", True)),
                    )
                    self.send_json({"preset": preset})
                elif action == "delete":
                    deleted = delete_custom_preset(
                        str(body.get("preset_id", ""))
                    )
                    self.send_json({"deleted": deleted})
                else:
                    raise ValueError("不支持的自定义预设操作")
                return
            if parsed.path == "/api/walk-forward":
                ids = [str(x) for x in body.get("ids", [])]
                result = run_walk_forward(
                    ids,
                    train_weeks=int(body.get("train_weeks", 156)),
                    test_weeks=int(body.get("test_weeks", 26)),
                    step_weeks=int(body.get("step_weeks", 26)),
                    embargo_weeks=int(body.get("embargo_weeks", 2)),
                    objective=str(
                        body.get("objective", "risk_constrained_growth")
                    ),
                    max_weight=float(body.get("max_weight", 0.35)),
                    max_strategy_weight=float(
                        body.get("max_strategy_weight", 0.65)
                    ),
                    max_manager_weight=float(
                        body.get("max_manager_weight", 0.45)
                    ),
                    max_source_weight=float(
                        body.get("max_source_weight", 0.80)
                    ),
                    mdd_limit=float(body.get("mdd_limit", 0.20)),
                    es95_limit=float(body.get("es95_limit", 0.08)),
                    es99_limit=float(body.get("es99_limit", 0.15)),
                    samples=int(body.get("samples", 4000)),
                )
                self.send_json(result)
                return
            ids = [str(x) for x in body.get("ids", [])]
            if not 2 <= len(ids) <= 20:
                raise ValueError("请选择 2 至 20 只产品")
            risk_free = float(body.get("risk_free_rate", 0.0))
            if parsed.path in (
                "/api/analyze",
                "/api/v2/portfolio/analyze",
                "/api/v3/portfolio/analyze",
            ):
                weights = body.get("weights")
                weights = [float(x) for x in weights] if weights else None
                result = analyze_portfolio(
                    ids,
                    weights=weights,
                    risk_free_rate=risk_free,
                    correlation_shock=float(body.get("correlation_shock", 0.35)),
                    missing_policy=str(body.get("missing_policy", "strict")),
                )
            else:
                result = optimize_portfolio(
                    ids,
                    risk_free_rate=risk_free,
                    max_weight=float(body.get("max_weight", 0.35)),
                    max_strategy_weight=float(
                        body.get("max_strategy_weight", 0.65)
                    ),
                    max_manager_weight=float(
                        body.get("max_manager_weight", 0.45)
                    ),
                    max_source_weight=float(
                        body.get("max_source_weight", 0.80)
                    ),
                    max_asset_class_weight=float(
                        body.get("max_asset_class_weight", 0.85)
                    ),
                    max_family_weight=float(
                        body.get("max_family_weight", 0.20)
                    ),
                    mdd_limit=float(body.get("mdd_limit", 0.20)),
                    es95_limit=float(body.get("es95_limit", 0.08)),
                    es99_limit=float(body.get("es99_limit", 0.15)),
                    objective=str(
                        body.get("objective", "risk_constrained_growth")
                    ),
                    volatility_shock=float(
                        body.get("volatility_shock", 1.5)
                    ),
                    correlation_shock=float(
                        body.get("correlation_shock", 0.35)
                    ),
                    samples=int(body.get("samples", 12000)),
                    random_seed=int(body.get("random_seed", 42)),
                )
                result["run_id"] = persist_optimization_result(
                    result,
                    name=str(body.get("name", "")),
                )
            self.send_json(result)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            print(f"请求失败: {exc!r}", flush=True)
            self.send_json({"error": f"计算失败: {exc}"}, 500)

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        if not (
            len(parts) == 5
            and parts[:3] == ["api", "v5", "strategies"]
            and parts[4] == "classification"
            and parts[3] not in {"classifications", "profiles", "taxonomy"}
        ):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("请求体必须是 JSON 对象")
            if not body.get("strategy_type"):
                raise ValueError("缺少 strategy_type")
            instrument_id = unquote(parts[3])
            self.send_json(
                update_strategy_classification(
                    instrument_id,
                    str(body["strategy_type"]),
                    strategy_subtype=body.get("strategy_subtype"),
                    classification_confidence=str(
                        body.get("classification_confidence", "HIGH")
                    ),
                    review_status=str(
                        body.get("review_status", "CONFIRMED")
                    ),
                    reviewed_by=body.get("reviewed_by"),
                    review_note=body.get("review_note"),
                    classification_as_of=body.get("classification_as_of"),
                )
            )
        except KeyError:
            self.send_json(
                {
                    "api_version": "v5",
                    "error": "产品不存在",
                    "code": "INSTRUMENT_NOT_FOUND",
                },
                404,
            )
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(
                {
                    "api_version": "v5",
                    "error": str(exc),
                    "code": "INVALID_INPUT",
                },
                400,
            )
        except Exception as exc:
            print(f"请求失败: {exc!r}", flush=True)
            self.send_json(
                {
                    "api_version": "v5",
                    "error": f"计算失败: {exc}",
                    "code": "INTERNAL_ERROR",
                },
                500,
            )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    if not OUT_DB.exists():
        raise SystemExit(
            f"统一数据库不存在: {OUT_DB}\n"
            "请先运行 python -m portfolio_system.integrate --build"
        )
    migration_conn = connect(readonly=False)
    try:
        ensure_schema(migration_conn)
    finally:
        migration_conn.close()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"私募筛选与组合分析系统: http://{args.host}:{args.port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
