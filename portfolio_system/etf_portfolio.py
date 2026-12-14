"""ETF metric refresh, candidate pooling, and equal-weight subset search."""
from __future__ import annotations

import argparse
import itertools
import json
import math
import random
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

from .analytics import MetricConfig, series_metrics
from .integrate import OUT_DB
from .migrations import CURRENT_SCHEMA_VERSION, ensure_schema


METRIC_VERSION = "etf-1.0.0"

DEFAULT_BUILD_PARAMETERS: dict[str, Any] = {
    "min_observations": 252,
    "min_years": 1.0,
    "allowed_quality": ["A", "B"],
    "min_aum_yi": 2.0,
    "min_amount_wan": 500.0,
    "max_abs_premium_pct": 5.0,
    "vol_low_max": 0.08,
    "vol_mid_max": 0.16,
    "vol_high_max": 0.25,
    "selected_limit": 120,
    "deduplicate_tracking_index": True,
}

DEFAULT_SEARCH_PARAMETERS: dict[str, Any] = {
    "target_return": 0.08,
    "target_max_drawdown": 0.15,
    "target_volatility": 0.12,
    "es95_limit": None,
    "es99_limit": None,
    "min_products": 3,
    "max_products": 8,
    "min_observations": 252,
    "min_underlying_assets": 2,
    "max_per_tracking_index": 1,
    "max_per_family": 2,
    "max_issuer_share": 0.50,
    "search_pool_size": 40,
    "beam_width": 60,
    "random_samples": 6000,
    "max_evaluations": 200000,
    "search_mode": "auto",
    "objective": "balanced_growth",
    "result_limit": 20,
    "random_seed": 42,
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _float(value: Any, default: float | None = None) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return None if not np.isfinite(value) else float(value)
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    return value


def _volatility_layer(value: float | None, params: dict[str, Any]) -> str:
    if value is None:
        return "unknown"
    if value <= params["vol_low_max"]:
        return "low"
    if value <= params["vol_mid_max"]:
        return "mid"
    if value <= params["vol_high_max"]:
        return "high"
    return "out_of_range"


def refresh_etf_metrics(
    db: Path = OUT_DB,
    metric_version: str = METRIC_VERSION,
) -> dict:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    catalog = conn.execute(
        """
        SELECT global_id,fund_code,display_name
        FROM etf_catalog
        WHERE is_etf=1 AND eligible_for_etf_portfolio=1
        ORDER BY global_id
        """
    ).fetchall()
    rows = []
    for item in catalog:
        prices = conn.execute(
            """
            SELECT trade_date,adj_nav
            FROM etf_price_daily
            WHERE global_id=? AND adj_nav IS NOT NULL AND adj_nav>0
            ORDER BY trade_date
            """,
            (item["global_id"],),
        ).fetchall()
        if not prices:
            continue
        series = pd.Series(
            {pd.Timestamp(row["trade_date"]): float(row["adj_nav"]) for row in prices}
        ).sort_index()
        result = series_metrics(
            series,
            config=MetricConfig(metric_version=metric_version),
        )
        if result is None:
            continue
        result.pop("weekly_series", None)
        rows.append((
            item["global_id"],
            metric_version,
            result["start_date"],
            result["end_date"],
            result["analysis_obs"],
            result["annual_return"],
            result["annual_vol"],
            result["sharpe"],
            result["max_drawdown"],
            result["es95_loss"],
            result["es99_loss"],
            result["data_quality_grade"],
            _json(_clean(result)),
            _now(),
        ))
    conn.execute("DELETE FROM etf_metric_snapshot")
    conn.executemany(
        """
        INSERT INTO etf_metric_snapshot(
          global_id,metric_version,start_date,end_date,observations,
          annual_return,annual_vol,sharpe,max_drawdown,es95_loss,es99_loss,
          data_quality_grade,metrics_json,computed_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows,
    )
    conn.commit()
    conn.close()
    return {
        "status": "success",
        "metric_version": metric_version,
        "metrics": len(rows),
    }


def _load_candidate_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT c.*,m.metrics_json,m.start_date,m.end_date,m.observations,
               m.annual_return,m.annual_vol,m.sharpe,m.max_drawdown,
               m.es95_loss,m.es99_loss,m.data_quality_grade,
               l.aum_yi,l.latest_amount_wan,l.premium_discount_pct,
               l.as_of_date AS liquidity_as_of
        FROM etf_catalog c
        JOIN etf_metric_snapshot m ON m.global_id=c.global_id
        LEFT JOIN etf_liquidity_snapshot l
          ON l.global_id=c.global_id
         AND l.as_of_date=(
           SELECT MAX(l2.as_of_date) FROM etf_liquidity_snapshot l2
           WHERE l2.global_id=c.global_id
         )
        WHERE c.is_etf=1
        """
    ).fetchall()
    output = []
    for row in rows:
        item = dict(row)
        item["metrics"] = json.loads(item.pop("metrics_json"))
        output.append(item)
    return output


def normalize_build_parameters(parameters: dict[str, Any] | None = None) -> dict:
    result = dict(DEFAULT_BUILD_PARAMETERS)
    result.update(parameters or {})
    result["min_observations"] = int(result["min_observations"])
    result["min_years"] = float(result["min_years"])
    result["allowed_quality"] = [
        str(value).upper() for value in result.get("allowed_quality", ["A", "B"])
    ]
    for key in (
        "min_aum_yi",
        "min_amount_wan",
        "max_abs_premium_pct",
        "vol_low_max",
        "vol_mid_max",
        "vol_high_max",
    ):
        result[key] = float(result[key])
    result["selected_limit"] = max(10, min(500, int(result["selected_limit"])))
    result["deduplicate_tracking_index"] = bool(
        result["deduplicate_tracking_index"]
    )
    if not (
        0 < result["vol_low_max"]
        < result["vol_mid_max"]
        < result["vol_high_max"]
    ):
        raise ValueError("ETF波动分层阈值必须严格递增")
    return result


def build_etf_candidate_pool(
    name: str = "",
    parameters: dict[str, Any] | None = None,
    db: Path = OUT_DB,
) -> dict:
    params = normalize_build_parameters(parameters)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    rows = _load_candidate_rows(conn)
    decisions = []
    quality_candidates = []
    for row in rows:
        reasons = []
        if row["data_quality_grade"] not in params["allowed_quality"]:
            reasons.append(f"数据质量 {row['data_quality_grade']} 不在允许范围")
        if (row["observations"] or 0) < params["min_observations"]:
            reasons.append("有效观测不足")
        years = (
            (pd.Timestamp(row["end_date"]) - pd.Timestamp(row["start_date"])).days
            / 365.25
        )
        if years < params["min_years"]:
            reasons.append("历史长度不足")
        if row["aum_yi"] is not None and row["aum_yi"] < params["min_aum_yi"]:
            reasons.append("当前规模低于阈值")
        if (
            row["latest_amount_wan"] is not None
            and row["latest_amount_wan"] < params["min_amount_wan"]
        ):
            reasons.append("当前成交额低于阈值")
        if (
            row["premium_discount_pct"] is not None
            and abs(row["premium_discount_pct"]) > params["max_abs_premium_pct"]
        ):
            reasons.append("折溢价超过阈值")
        layer = _volatility_layer(row["annual_vol"], params)
        if layer == "out_of_range":
            reasons.append("波动率超过ETF高波上限")
        item = {**row, "volatility_layer": layer, "reasons": reasons}
        if reasons:
            decisions.append((item, "rejected", "quality"))
        else:
            quality_candidates.append(item)
            decisions.append((item, "selected", "quality"))

    pareto = []
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in quality_candidates:
        groups[f"{row['underlying_asset']}|{row['strategy_l2'] or '未分类'}"].append(row)
    for group_rows in groups.values():
        ordered = sorted(
            group_rows,
            key=lambda item: (
                -(item["sharpe"] if item["sharpe"] is not None else -999),
                item["annual_vol"] if item["annual_vol"] is not None else 999,
                item["max_drawdown"] if item["max_drawdown"] is not None else -999,
            ),
        )
        frontier = []
        for item in ordered:
            dominated = any(
                other["annual_return"] >= item["annual_return"]
                and other["annual_vol"] <= item["annual_vol"]
                and other["max_drawdown"] >= item["max_drawdown"]
                and other["es95_loss"] <= item["es95_loss"]
                for other in frontier
            )
            if not dominated:
                frontier.append(item)
        pareto.extend(frontier)

    # Replace quality-stage decisions for Pareto rejections later by primary decision.
    if params["deduplicate_tracking_index"]:
        by_tracking: dict[str, list[dict]] = defaultdict(list)
        unique = []
        for item in pareto:
            tracking = item["tracking_index_id"]
            if tracking:
                by_tracking[tracking].append(item)
            else:
                unique.append(item)
        for group_rows in by_tracking.values():
            unique.append(max(
                group_rows,
                key=lambda item: (
                    item["sharpe"] if item["sharpe"] is not None else -999,
                    -abs(item["premium_discount_pct"] or 0),
                    -(item["management_fee"] or 0),
                ),
            ))
        pareto = unique

    selected = []
    strata: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for item in sorted(
        pareto,
        key=lambda row: -(row["sharpe"] if row["sharpe"] is not None else -999),
    ):
        strata[(item["underlying_asset"], item["volatility_layer"])].append(item)
    keys = sorted(strata)
    depth = 0
    while len(selected) < params["selected_limit"]:
        added = False
        for key in keys:
            if depth < len(strata[key]) and len(selected) < params["selected_limit"]:
                selected.append(strata[key][depth])
                added = True
        if not added:
            break
        depth += 1

    selected_ids = {item["global_id"] for item in selected}
    pareto_ids = {item["global_id"] for item in pareto}
    quality_ids = {item["global_id"] for item in quality_candidates}
    created_at = _now()
    summary = {
        "quality_candidates": len(quality_candidates),
        "pareto_candidates": len(pareto),
        "selected": len(selected),
        "asset_counts": dict(Counter(item["underlying_asset"] for item in selected)),
        "layer_counts": dict(Counter(item["volatility_layer"] for item in selected)),
    }
    cursor = conn.execute(
        """
        INSERT INTO etf_candidate_pool_runs(
          name,status,parameters_json,metric_version,data_cutoff,
          evaluated_count,quality_passed_count,deduplicated_count,
          selected_count,summary_json,created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            name.strip() or f"ETF候选池 {created_at[:16]}",
            "success",
            _json(params),
            METRIC_VERSION,
            max((row["end_date"] for row in rows if row["end_date"]), default=None),
            len(rows),
            len(quality_candidates),
            len(pareto),
            len(selected),
            _json(summary),
            created_at,
        ),
    )
    run_id = int(cursor.lastrowid)
    item_rows = []
    for item, _, _ in decisions:
        if item["global_id"] in selected_ids:
            decision, stage, reasons = "selected", "final", []
        elif item["global_id"] in pareto_ids:
            decision, stage, reasons = "rejected", "tracking_or_limit", ["未进入最终分层配额"]
        elif item["global_id"] in quality_ids:
            decision, stage, reasons = "rejected", "pareto", ["被同组Pareto产品支配"]
        else:
            decision, stage, reasons = "rejected", "quality", item["reasons"]
        item_rows.append((
            run_id, item["global_id"], decision, stage,
            item["underlying_asset"], item["volatility_layer"],
            item["tracking_index_id"], item["company"], item["fund_family"],
            _json(reasons), _json(_clean(item["metrics"])), created_at,
        ))
    conn.executemany(
        """
        INSERT INTO etf_candidate_pool_items(
          run_id,global_id,decision,decision_stage,underlying_asset,
          volatility_layer,tracking_index_id,issuer,fund_family,
          reasons_json,metrics_json,created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        item_rows,
    )
    conn.commit()
    conn.close()
    return {
        "run_id": run_id,
        "status": "success",
        "parameters": params,
        "summary": summary,
        "schema_version": CURRENT_SCHEMA_VERSION,
    }


def _portfolio_metrics(
    matrix: np.ndarray,
    dates: pd.DatetimeIndex,
    indexes: tuple[int, ...],
    min_observations: int,
) -> dict:
    subset = matrix[:, indexes]
    mask = np.isfinite(subset).all(axis=1)
    count = int(mask.sum())
    if count < min_observations:
        return {"available": False, "observations": count}
    values = subset[mask].mean(axis=1)
    wealth = np.cumprod(1 + values)
    if wealth[-1] <= 0:
        return {"available": False, "observations": count}
    sample_dates = dates[mask]
    years = max((sample_dates[-1] - sample_dates[0]).days, 1) / 365.25
    running = np.maximum.accumulate(wealth)
    drawdown = wealth / running - 1
    vol = float(values.std(ddof=1) * math.sqrt(252))
    arithmetic = float(values.mean() * 252)
    losses = -values
    es95 = float(losses[losses >= np.quantile(losses, 0.95)].mean())
    es99 = float(losses[losses >= np.quantile(losses, 0.99)].mean())
    return {
        "available": True,
        "observations": count,
        "start_date": sample_dates[0].strftime("%Y-%m-%d"),
        "end_date": sample_dates[-1].strftime("%Y-%m-%d"),
        "cagr": float(wealth[-1] ** (1 / years) - 1),
        "annual_arithmetic_return": arithmetic,
        "annual_vol": vol,
        "sharpe": arithmetic / vol if vol > 0 else None,
        "max_drawdown": float(drawdown.min()),
        "es95_loss": es95,
        "es99_loss": es99,
        "positive_rate": float((values > 0).mean()),
    }


def normalize_search_parameters(parameters: dict[str, Any] | None = None) -> dict:
    result = dict(DEFAULT_SEARCH_PARAMETERS)
    result.update(parameters or {})
    for key in ("target_return", "target_max_drawdown", "target_volatility"):
        result[key] = float(result[key])
    for key in ("es95_limit", "es99_limit"):
        if result.get(key) not in (None, ""):
            result[key] = float(result[key])
        else:
            result[key] = None
    for key in (
        "min_products",
        "max_products",
        "min_observations",
        "min_underlying_assets",
        "max_per_tracking_index",
        "max_per_family",
        "search_pool_size",
        "beam_width",
        "random_samples",
        "max_evaluations",
        "result_limit",
        "random_seed",
    ):
        result[key] = int(result[key])
    result["max_issuer_share"] = float(result["max_issuer_share"])
    if not 2 <= result["min_products"] <= result["max_products"] <= 20:
        raise ValueError("ETF数量必须满足 2 ≤ 最少 ≤ 最多 ≤ 20")
    if result["min_observations"] < 21:
        raise ValueError("最低共同交易日不得少于21")
    return result


def _search_items(
    items: list[dict],
    returns: pd.DataFrame,
    params: dict,
) -> tuple[list[dict], list[dict], dict]:
    ids = [item["global_id"] for item in items]
    matrix = returns[ids].to_numpy(dtype=float)
    dates = pd.DatetimeIndex(returns.index)
    cache = {}
    feasible = []
    infeasible = []

    def evaluate(indexes: tuple[int, ...]) -> dict:
        key = tuple(sorted(indexes))
        if key in cache:
            return cache[key]
        metrics = _portfolio_metrics(
            matrix, dates, key, params["min_observations"]
        )
        chosen = [items[index] for index in key]
        violations = []
        if not metrics["available"]:
            violations.append("共同交易日不足")
        else:
            if metrics["cagr"] < params["target_return"]:
                violations.append("CAGR低于目标")
            if metrics["max_drawdown"] < -params["target_max_drawdown"]:
                violations.append("最大回撤超限")
            if metrics["annual_vol"] > params["target_volatility"]:
                violations.append("年化波动超限")
            if params["es95_limit"] is not None and metrics["es95_loss"] > params["es95_limit"]:
                violations.append("ES95超限")
            if params["es99_limit"] is not None and metrics["es99_loss"] > params["es99_limit"]:
                violations.append("ES99超限")
        if len({row["underlying_asset"] for row in chosen}) < params["min_underlying_assets"]:
            violations.append("底层资产数量不足")
        trackers = Counter(row["tracking_index_id"] for row in chosen if row["tracking_index_id"])
        if any(count > params["max_per_tracking_index"] for count in trackers.values()):
            violations.append("同一跟踪指数ETF过多")
        families = Counter(row["fund_family"] for row in chosen)
        if any(count > params["max_per_family"] for count in families.values()):
            violations.append("同一基金家族ETF过多")
        issuer = Counter(row["issuer"] for row in chosen)
        if issuer and max(issuer.values()) / len(chosen) > params["max_issuer_share"]:
            violations.append("单发行公司占比过高")
        metrics = dict(metrics)
        metrics["weighted_fee"] = float(np.mean([
            float(row["metrics"].get("management_fee") or 0)
            for row in chosen
        ]))
        result = {
            "feasible": not violations,
            "violations": violations,
            "product_ids": tuple(row["global_id"] for row in chosen),
            "products": [
                {
                    "global_id": row["global_id"],
                    "fund_code": row["fund_code"],
                    "display_name": row["display_name"],
                    "underlying_asset": row["underlying_asset"],
                    "tracking_index_name": row["tracking_index_name"],
                    "issuer": row["issuer"],
                    "volatility_layer": row["volatility_layer"],
                    "weight": 1 / len(chosen),
                }
                for row in chosen
            ],
            "metrics": metrics,
        }
        score = (
            -len(violations),
            metrics.get("cagr", -999) if metrics.get("available") else -999,
        )
        result["sort_key"] = score
        cache[key] = result
        (feasible if result["feasible"] else infeasible).append(result)
        return result

    total = sum(
        math.comb(len(items), size)
        for size in range(params["min_products"], params["max_products"] + 1)
    )
    method = params["search_mode"]
    if method == "auto":
        method = "exhaustive" if total <= 200000 else "beam_random"
    if method == "exhaustive":
        for size in range(params["min_products"], params["max_products"] + 1):
            for indexes in itertools.combinations(range(len(items)), size):
                evaluate(indexes)
                if len(cache) >= params["max_evaluations"]:
                    break
    if method in {"beam", "beam_random"}:
        beam = [
            evaluate((index,))
            for index in range(len(items))
        ]
        beam = sorted(beam, key=lambda x: (x["sort_key"][0], x["sort_key"][1]), reverse=True)[:params["beam_width"]]
        for _size in range(2, params["max_products"] + 1):
            generated = {}
            for result in beam:
                used = {items.index(next(x for x in items if x["global_id"] == pid)) for pid in result["product_ids"]}
                for index in range(len(items)):
                    key = tuple(sorted((*used, index)))
                    if index in used or key in cache:
                        continue
                    generated[key] = evaluate(key)
                    if len(cache) >= params["max_evaluations"]:
                        break
                if len(cache) >= params["max_evaluations"]:
                    break
            beam = sorted(generated.values(), key=lambda x: (x["sort_key"][0], x["sort_key"][1]), reverse=True)[:params["beam_width"]]
            if not beam:
                break
    if method in {"random", "beam_random"}:
        rng = random.Random(params["random_seed"])
        attempts = 0
        while attempts < params["random_samples"] * 4 and len(cache) < params["max_evaluations"]:
            attempts += 1
            size = rng.randint(params["min_products"], params["max_products"])
            evaluate(tuple(sorted(rng.sample(range(len(items)), size))))
    objective = params["objective"]
    def rank(result):
        metrics = result["metrics"]
        if objective == "max_cagr":
            return metrics.get("cagr", -999)
        if objective == "min_drawdown":
            return -abs(metrics.get("max_drawdown", 0))
        return (
            metrics.get("cagr", -999)
            - 0.35 * metrics.get("annual_vol", 999)
            - 0.5 * abs(metrics.get("max_drawdown", 0))
        )
    feasible.sort(key=rank, reverse=True)
    solutions = feasible[:params["result_limit"]]
    for index, result in enumerate(solutions, 1):
        result["rank"] = index
    best_infeasible = sorted(
        infeasible,
        key=lambda x: (len(x["violations"]), -x["metrics"].get("cagr", -999)),
    )[:3]
    return solutions, best_infeasible, {
        "configured": params["search_mode"],
        "used": method,
        "total_combinations": total,
        "evaluated": len(cache),
        "feasible": len(feasible),
        "truncated": len(cache) < total,
    }


def search_etf_equal_weights(
    pool_run_id: int,
    parameters: dict[str, Any] | None = None,
    db: Path = OUT_DB,
) -> dict:
    params = normalize_search_parameters(parameters)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    pool = conn.execute(
        "SELECT * FROM etf_candidate_pool_runs WHERE run_id=?",
        (int(pool_run_id),),
    ).fetchone()
    if pool is None:
        raise KeyError(pool_run_id)
    member_rows = conn.execute(
        """
        SELECT i.*,c.fund_code,c.display_name,c.tracking_index_name,
               c.management_fee,c.custody_fee
        FROM etf_candidate_pool_items i
        JOIN etf_catalog c ON c.global_id=i.global_id
        WHERE i.run_id=? AND i.decision='selected'
        ORDER BY i.global_id
        """,
        (int(pool_run_id),),
    ).fetchall()
    items_all = []
    for row in member_rows:
        item = dict(row)
        item["metrics"] = {
            **json.loads(item.pop("metrics_json")),
            "management_fee": item["management_fee"],
            "custody_fee": item["custody_fee"],
        }
        items_all.append(item)
    if len(items_all) < params["min_products"]:
        raise ValueError("ETF候选池入选产品不足")
    # Stratified reduction keeps assets and volatility layers represented.
    strata: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for item in items_all:
        strata[(item["underlying_asset"], item["volatility_layer"])].append(item)
    items = []
    depth = 0
    while len(items) < min(params["search_pool_size"], len(items_all)):
        added = False
        for key in sorted(strata):
            if depth < len(strata[key]) and len(items) < params["search_pool_size"]:
                items.append(strata[key][depth])
                added = True
        if not added:
            break
        depth += 1
    ids = [item["global_id"] for item in items]
    raw = conn.execute(
        f"""
        SELECT global_id,trade_date,return_value
        FROM etf_price_daily
        WHERE global_id IN ({','.join('?' for _ in ids)})
          AND return_value IS NOT NULL
        ORDER BY trade_date
        """,
        ids,
    ).fetchall()
    frame = pd.DataFrame(raw, columns=["global_id", "trade_date", "return_value"])
    returns = frame.pivot_table(
        index="trade_date",
        columns="global_id",
        values="return_value",
        aggfunc="last",
    )
    returns.index = pd.to_datetime(returns.index)
    returns = returns.sort_index()
    solutions, conflict, method = _search_items(items, returns, params)
    created_at = _now()
    status = "feasible" if solutions else "infeasible"
    result = {
        "pool_run_id": int(pool_run_id),
        "status": status,
        "parameters": params,
        "method": method,
        "search_pool_size": len(items),
        "solutions": solutions,
        "conflict": conflict,
        "created_at": created_at,
    }
    cursor = conn.execute(
        """
        INSERT INTO etf_equal_weight_searches(
          pool_run_id,status,method,parameters_json,evaluated_count,
          feasible_count,result_json,created_at
        ) VALUES(?,?,?,?,?,?,?,?)
        """,
        (
            int(pool_run_id),
            status,
            method["used"],
            _json(params),
            method["evaluated"],
            method["feasible"],
            _json(_clean(result)),
            created_at,
        ),
    )
    result["search_id"] = int(cursor.lastrowid)
    conn.execute(
        "UPDATE etf_equal_weight_searches SET result_json=? WHERE search_id=?",
        (_json(_clean(result)), result["search_id"]),
    )
    conn.commit()
    conn.close()
    return result


def _project_weight_constraints(
    weights: np.ndarray,
    asset_groups: list[str],
    max_weight: float,
    max_asset_weight: float,
) -> np.ndarray:
    weights = np.maximum(np.asarray(weights, dtype=float), 0)
    weights = weights / weights.sum() if weights.sum() > 0 else np.repeat(
        1 / len(weights), len(weights)
    )
    groups = np.asarray(asset_groups)
    for _ in range(100):
        weights = np.minimum(weights, max_weight)
        for group in set(asset_groups):
            mask = groups == group
            group_sum = float(weights[mask].sum())
            if group_sum > max_asset_weight:
                weights[mask] *= max_asset_weight / group_sum
        deficit = 1 - float(weights.sum())
        if abs(deficit) < 1e-10:
            break
        capacity = np.maximum(0, max_weight - weights)
        group_capacity = np.ones(len(weights), dtype=bool)
        for group in set(asset_groups):
            mask = groups == group
            group_capacity[mask] = weights[mask].sum() < max_asset_weight - 1e-10
        candidates = (capacity > 1e-12) & group_capacity
        if not candidates.any():
            break
        base = weights[candidates] + 1e-9
        weights[candidates] += deficit * base / base.sum()
    if weights.sum() <= 0:
        weights[:] = 1 / len(weights)
    else:
        weights /= weights.sum()
    return weights


def _daily_risk_contributions(cov: np.ndarray, weights: np.ndarray) -> np.ndarray:
    variance = float(weights @ cov @ weights)
    if variance <= 0:
        return np.zeros_like(weights)
    return weights * (cov @ weights) / variance


def _daily_weights(
    returns: pd.DataFrame,
    groups: list[str],
    mode: str,
    max_weight: float,
    max_asset_weight: float,
) -> np.ndarray:
    count = returns.shape[1]
    if mode == "equal":
        raw = np.repeat(1 / count, count)
    elif mode == "inverse_vol":
        vol = returns.std(ddof=1).to_numpy()
        raw = np.divide(1, vol, out=np.zeros_like(vol), where=vol > 0)
    elif mode == "risk_parity":
        vol = returns.std(ddof=1).to_numpy()
        raw = np.divide(1, vol, out=np.zeros_like(vol), where=vol > 0)
    else:
        raise ValueError("不支持的ETF权重模式")
    weights = _project_weight_constraints(
        raw, groups, max_weight, max_asset_weight
    )
    if mode != "risk_parity":
        return weights
    cov = returns.cov().to_numpy() * 252
    target = 1 / count
    for _ in range(300):
        contributions = _daily_risk_contributions(cov, weights)
        multiplier = np.divide(
            target,
            contributions,
            out=np.ones_like(weights),
            where=contributions > 1e-12,
        )
        updated = weights * np.sqrt(multiplier)
        new_weights = _project_weight_constraints(
            updated, groups, max_weight, max_asset_weight
        )
        if np.max(np.abs(new_weights - weights)) < 1e-8:
            weights = new_weights
            break
        weights = new_weights
    return weights


def _weighted_metrics(
    returns: pd.DataFrame,
    weights: np.ndarray,
) -> dict:
    portfolio = returns.to_numpy() @ weights
    wealth = np.cumprod(1 + portfolio)
    dates = pd.DatetimeIndex(returns.index)
    years = max((dates[-1] - dates[0]).days, 1) / 365.25
    running = np.maximum.accumulate(wealth)
    drawdown = wealth / running - 1
    vol = float(portfolio.std(ddof=1) * math.sqrt(252))
    arithmetic = float(portfolio.mean() * 252)
    losses = -portfolio
    es95 = float(losses[losses >= np.quantile(losses, 0.95)].mean())
    es99 = float(losses[losses >= np.quantile(losses, 0.99)].mean())
    return {
        "observation_start": dates[0].strftime("%Y-%m-%d"),
        "observation_end": dates[-1].strftime("%Y-%m-%d"),
        "observations": len(portfolio),
        "cagr": float(wealth[-1] ** (1 / years) - 1),
        "annual_arithmetic_return": arithmetic,
        "annual_vol": vol,
        "sharpe": arithmetic / vol if vol > 0 else None,
        "max_drawdown": float(drawdown.min()),
        "es95_loss": es95,
        "es99_loss": es99,
        "positive_rate": float((portfolio > 0).mean()),
    }


def _pool_returns(
    conn: sqlite3.Connection,
    pool_run_id: int,
    ids: list[str] | None = None,
) -> tuple[pd.DataFrame, list[dict]]:
    members = [
        dict(row)
        for row in conn.execute(
            """
            SELECT i.*,c.fund_code,c.display_name,c.tracking_index_name,
                   c.management_fee,c.custody_fee
            FROM etf_candidate_pool_items i
            JOIN etf_catalog c ON c.global_id=i.global_id
            WHERE i.run_id=? AND i.decision='selected'
            ORDER BY i.global_id
            """,
            (int(pool_run_id),),
        ).fetchall()
    ]
    for member in members:
        try:
            metric_payload = json.loads(member.pop("metrics_json") or "{}")
        except json.JSONDecodeError:
            metric_payload = {}
        metric_payload["management_fee"] = member["management_fee"]
        metric_payload["custody_fee"] = member["custody_fee"]
        member["metrics"] = metric_payload
    if ids:
        selected = set(ids)
        members = [member for member in members if member["global_id"] in selected]
    if len(members) < 2:
        raise ValueError("ETF组合至少需要2只产品")
    member_ids = [member["global_id"] for member in members]
    raw = conn.execute(
        f"""
        SELECT global_id,trade_date,return_value
        FROM etf_price_daily
        WHERE global_id IN ({','.join('?' for _ in member_ids)})
          AND return_value IS NOT NULL
        """,
        member_ids,
    ).fetchall()
    frame = pd.DataFrame(raw, columns=["global_id", "trade_date", "return_value"])
    returns = frame.pivot_table(
        index="trade_date",
        columns="global_id",
        values="return_value",
        aggfunc="last",
    )
    returns.index = pd.to_datetime(returns.index)
    returns = returns.sort_index().dropna(how="any")
    return returns, members


def analyze_etf_portfolio(
    pool_run_id: int,
    ids: list[str] | None = None,
    weighting_mode: str = "equal",
    max_weight: float = 0.35,
    max_asset_weight: float = 0.70,
    db: Path = OUT_DB,
) -> dict:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    returns, members = _pool_returns(conn, pool_run_id, ids)
    ids_available = list(returns.columns)
    member_by_id = {member["global_id"]: member for member in members}
    ordered_members = [member_by_id[global_id] for global_id in ids_available]
    groups = [member["underlying_asset"] for member in ordered_members]
    weights = _daily_weights(
        returns,
        groups,
        weighting_mode,
        min(max_weight, 1.0),
        min(max_asset_weight, 1.0),
    )
    metrics = _weighted_metrics(returns, weights)
    cov = returns.cov().to_numpy() * 252
    contributions = _daily_risk_contributions(cov, weights)
    effective_risk_n = (
        float(1 / np.sum(np.square(contributions)))
        if np.sum(np.square(contributions)) > 0
        else None
    )
    result = {
        "pool_run_id": int(pool_run_id),
        "weighting_mode": weighting_mode,
        "parameters": {
            "max_weight": max_weight,
            "max_asset_weight": max_asset_weight,
        },
        "holdings": [
            {
                "global_id": member["global_id"],
                "fund_code": member["fund_code"],
                "display_name": member["display_name"],
                "underlying_asset": member["underlying_asset"],
                "tracking_index_name": member["tracking_index_name"],
                "issuer": member["issuer"],
                "weight": float(weight),
                "risk_contribution": float(contribution),
            }
            for member, weight, contribution in zip(
                ordered_members, weights, contributions
            )
        ],
        "metrics": metrics,
        "effective_risk_n": effective_risk_n,
        "risk_contribution_sum": float(contributions.sum()),
    }
    cursor = conn.execute(
        """
        INSERT INTO etf_portfolio_runs(
          pool_run_id,weighting_mode,parameters_json,result_json,created_at
        ) VALUES(?,?,?,?,?)
        """,
        (
            int(pool_run_id),
            weighting_mode,
            _json(result["parameters"]),
            _json(_clean(result)),
            _now(),
        ),
    )
    result["run_id"] = int(cursor.lastrowid)
    conn.execute(
        "UPDATE etf_portfolio_runs SET result_json=? WHERE run_id=?",
        (_json(_clean(result)), result["run_id"]),
    )
    conn.commit()
    conn.close()
    return result


def backtest_etf_rotation(
    pool_run_id: int,
    lookback_days: int = 126,
    rebalance_days: int = 21,
    top_n: int = 5,
    transaction_cost_bps: float = 10.0,
    min_underlying_assets: int = 2,
    db: Path = OUT_DB,
) -> dict:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    returns, members = _pool_returns(conn, pool_run_id)
    values = returns.to_numpy(dtype=float)
    columns = list(returns.columns)
    member_by_id = {member["global_id"]: member for member in members}
    weights = np.zeros(len(columns), dtype=float)
    net_returns = np.zeros(len(returns), dtype=float)
    selected_history = []
    previous = np.zeros(len(columns), dtype=float)
    turnover_values = []
    for index in range(len(returns)):
        if index >= lookback_days and (index - lookback_days) % rebalance_days == 0:
            history = values[index - lookback_days:index]
            momentum = np.prod(1 + history, axis=0) - 1
            volatility = history.std(axis=0, ddof=1)
            score = np.divide(
                momentum,
                volatility,
                out=np.full_like(momentum, -999.0),
                where=volatility > 1e-12,
            )
            ordered = list(np.argsort(score)[::-1])
            chosen = []
            assets = set()
            trackers = set()
            for candidate in ordered:
                member = member_by_id[columns[candidate]]
                tracking = member["tracking_index_id"]
                if tracking and tracking in trackers:
                    continue
                chosen.append(candidate)
                assets.add(member["underlying_asset"])
                if tracking:
                    trackers.add(tracking)
                if len(chosen) >= top_n:
                    break
            if len(assets) < min_underlying_assets and chosen:
                # Keep the best representative of each next distinct asset.
                expanded = list(chosen)
                for candidate in ordered:
                    if candidate in expanded:
                        continue
                    asset = member_by_id[columns[candidate]]["underlying_asset"]
                    if asset not in assets:
                        expanded.append(candidate)
                        assets.add(asset)
                    if len(assets) >= min_underlying_assets:
                        break
                chosen = expanded
            next_weights = np.zeros(len(columns), dtype=float)
            if chosen:
                next_weights[chosen] = 1 / len(chosen)
            turnover = float(np.abs(next_weights - previous).sum() / 2)
            cost = turnover * transaction_cost_bps / 10000
            weights = next_weights
            previous = next_weights
            turnover_values.append(turnover)
            selected_history.append({
                "date": returns.index[index].strftime("%Y-%m-%d"),
                "products": [
                    {
                        "global_id": columns[candidate],
                        "display_name": member_by_id[columns[candidate]]["display_name"],
                        "weight": float(weights[candidate]),
                    }
                    for candidate in chosen
                ],
                "turnover": turnover,
                "cost": cost,
            })
        else:
            cost = 0.0
        net_returns[index] = float(values[index] @ weights) - cost
    # Signals use history ending before each trade date. Remove the warmup
    # period instead of treating it as cash so the backtest starts at the first
    # date on which weights can actually be formed.
    start_index = min(lookback_days, max(0, len(net_returns) - 1))
    net = pd.Series(
        net_returns[start_index:],
        index=returns.index[start_index:],
    )
    metrics = _weighted_metrics(pd.DataFrame({"portfolio": net}), np.array([1.0]))
    result = {
        "pool_run_id": int(pool_run_id),
        "status": "success",
        "method": "trailing_momentum_volatility_rotation",
        "parameters": {
            "lookback_days": lookback_days,
            "rebalance_days": rebalance_days,
            "top_n": top_n,
            "transaction_cost_bps": transaction_cost_bps,
            "min_underlying_assets": min_underlying_assets,
        },
        "metrics": metrics,
        "average_turnover": float(np.mean(turnover_values)) if turnover_values else None,
        "rebalances": selected_history,
        "limitations": [
            "候选池为冻结快照，跨期轮动仍需独立Walk-Forward候选池重建",
            "ETF历史价格暂使用复权净值代理",
        ],
    }
    cursor = conn.execute(
        """
        INSERT INTO etf_rotation_runs(
          pool_run_id,status,parameters_json,result_json,created_at
        ) VALUES(?,?,?,?,?)
        """,
        (
            int(pool_run_id),
            "success",
            _json(result["parameters"]),
            _json(_clean(result)),
            _now(),
        ),
    )
    result["run_id"] = int(cursor.lastrowid)
    conn.execute(
        "UPDATE etf_rotation_runs SET result_json=? WHERE run_id=?",
        (_json(_clean(result)), result["run_id"]),
    )
    conn.commit()
    conn.close()
    return result


def _asset_score(series: pd.Series) -> float | None:
    values = series.dropna()
    if len(values) < 21:
        return None
    vol = float(values.std(ddof=1) * math.sqrt(252))
    arithmetic = float(values.mean() * 252)
    return arithmetic / vol if vol > 0 else None


def walk_forward_etf(
    pool_run_id: int,
    train_days: int = 504,
    validation_days: int = 126,
    test_days: int = 63,
    step_days: int = 63,
    embargo_days: int = 5,
    max_candidates: int = 12,
    parameters: dict[str, Any] | None = None,
    db: Path = OUT_DB,
) -> dict:
    params = normalize_search_parameters(parameters)
    params["max_products"] = min(params["max_products"], 8)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    returns, members = _pool_returns(conn, pool_run_id)
    # Walk-forward must retain per-product missingness; common-sample dropping
    # would discard every newer ETF and leak the current pool composition.
    member_ids = [member["global_id"] for member in members]
    raw = conn.execute(
        f"""
        SELECT global_id,trade_date,return_value
        FROM etf_price_daily
        WHERE global_id IN ({','.join('?' for _ in member_ids)})
          AND return_value IS NOT NULL
        """,
        member_ids,
    ).fetchall()
    frame = pd.DataFrame(raw, columns=["global_id", "trade_date", "return_value"])
    all_returns = frame.pivot_table(
        index="trade_date",
        columns="global_id",
        values="return_value",
        aggfunc="last",
    )
    all_returns.index = pd.to_datetime(all_returns.index)
    all_returns = all_returns.sort_index()
    member_by_id = {member["global_id"]: member for member in members}
    folds = []
    start = 0
    fold_no = 1
    while True:
        train_end = start + train_days
        validation_end = train_end + validation_days
        test_start = validation_end + embargo_days
        test_end = test_start + test_days
        if test_end > len(all_returns):
            break
        train_dates = all_returns.index[start:validation_end]
        history = all_returns.iloc[start:validation_end]
        scores = {
            global_id: _asset_score(history[global_id])
            for global_id in history.columns
        }
        ranked_ids = [
            global_id
            for global_id, score in sorted(
                scores.items(),
                key=lambda item: item[1] if item[1] is not None else -999,
                reverse=True,
            )
            if score is not None
        ][:max_candidates]
        if len(ranked_ids) < params["min_products"]:
            start += step_days
            continue
        fold_members = [member_by_id[global_id] for global_id in ranked_ids]
        fold_history = history[ranked_ids]
        solutions, _, _ = _search_items(fold_members, fold_history, params)
        if not solutions:
            start += step_days
            continue
        chosen = solutions[0]
        indexes = tuple(ranked_ids.index(global_id) for global_id in chosen["product_ids"])
        test_frame = all_returns.iloc[test_start:test_end][ranked_ids]
        test_metrics = _portfolio_metrics(
            test_frame.to_numpy(dtype=float),
            pd.DatetimeIndex(test_frame.index),
            indexes,
            min(params["min_observations"], max(5, test_days // 2)),
        )
        constraints_passed = bool(test_metrics.get("available")) and (
            test_metrics["cagr"] >= params["target_return"]
            and test_metrics["max_drawdown"] >= -params["target_max_drawdown"]
            and test_metrics["annual_vol"] <= params["target_volatility"]
        )
        folds.append({
            "fold": fold_no,
            "train_start": all_returns.index[start].strftime("%Y-%m-%d"),
            "validation_end": all_returns.index[validation_end - 1].strftime("%Y-%m-%d"),
            "test_start": all_returns.index[test_start].strftime("%Y-%m-%d"),
            "test_end": all_returns.index[test_end - 1].strftime("%Y-%m-%d"),
            "products": [
                {
                    "global_id": product_id,
                    "display_name": member_by_id[product_id]["display_name"],
                    "weight": 1 / len(chosen["product_ids"]),
                }
                for product_id in chosen["product_ids"]
            ],
            "selection_metrics": chosen["metrics"],
            "test_metrics": test_metrics,
            "constraints_passed": constraints_passed,
        })
        fold_no += 1
        start += step_days
    pass_rate = (
        sum(1 for fold in folds if fold["constraints_passed"]) / len(folds)
        if folds
        else 0.0
    )
    verdict = (
        "pass" if len(folds) >= 3 and pass_rate >= 0.7
        else "warning" if folds
        else "insufficient"
    )
    result = {
        "pool_run_id": int(pool_run_id),
        "status": "success",
        "verdict": verdict,
        "folds": folds,
        "fold_count": len(folds),
        "constraint_pass_rate": pass_rate,
        "parameters": {
            **params,
            "train_days": train_days,
            "validation_days": validation_days,
            "test_days": test_days,
            "step_days": step_days,
            "embargo_days": embargo_days,
            "max_candidates": max_candidates,
        },
        "limitations": [
            "候选池仍是当前冻结快照，正式研究应逐Fold重建候选池",
            "ETF历史价格暂使用复权净值代理",
        ],
    }
    cursor = conn.execute(
        """
        INSERT INTO etf_walk_forward_runs(
          pool_run_id,status,parameters_json,result_json,created_at
        ) VALUES(?,?,?,?,?)
        """,
        (
            int(pool_run_id),
            "success",
            _json(result["parameters"]),
            _json(_clean(result)),
            _now(),
        ),
    )
    result["run_id"] = int(cursor.lastrowid)
    conn.execute(
        "UPDATE etf_walk_forward_runs SET result_json=? WHERE run_id=?",
        (_json(_clean(result)), result["run_id"]),
    )
    conn.commit()
    conn.close()
    return result


def etf_portfolio_summary(db: Path = OUT_DB) -> dict:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    output = {
        "catalog": conn.execute("SELECT COUNT(*) FROM etf_catalog").fetchone()[0],
        "confirmed_etf": conn.execute(
            "SELECT COUNT(*) FROM etf_catalog WHERE is_etf=1"
        ).fetchone()[0],
        "metrics": conn.execute("SELECT COUNT(*) FROM etf_metric_snapshot").fetchone()[0],
        "candidate_pool_runs": conn.execute(
            "SELECT COUNT(*) FROM etf_candidate_pool_runs"
        ).fetchone()[0],
        "equal_weight_searches": conn.execute(
            "SELECT COUNT(*) FROM etf_equal_weight_searches"
        ).fetchone()[0],
    }
    conn.close()
    return output


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(OUT_DB))
    parser.add_argument("--refresh-metrics", action="store_true")
    parser.add_argument("--build-pool", action="store_true")
    parser.add_argument("--search", type=int)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    db = Path(args.db)
    if args.refresh_metrics:
        result = refresh_etf_metrics(db)
    elif args.build_pool:
        result = build_etf_candidate_pool(db=db)
    elif args.search is not None:
        result = search_etf_equal_weights(args.search, db=db)
    elif args.summary:
        result = etf_portfolio_summary(db)
    else:
        parser.error("choose an ETF portfolio command")
        return
    print(json.dumps(_clean(result), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
