"""Equal-weight subset feasibility search over a frozen candidate pool."""

from __future__ import annotations

import itertools
import json
import math
import random
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .candidate_pool import (
    get_candidate_pool_run,
    query_candidate_pool_items,
)
from .integrate import OUT_DB
from .migrations import CURRENT_SCHEMA_VERSION, ensure_schema
from .unified_universe import load_weekly_returns


WEEKS = 52.0

DEFAULT_PARAMETERS: dict[str, Any] = {
    "target_return": 0.08,
    "target_max_drawdown": 0.15,
    "target_volatility": 0.12,
    "es95_limit": None,
    "es99_limit": None,
    "min_products": 3,
    "max_products": 8,
    "min_observations": 104,
    "search_pool_size": 40,
    "search_mode": "auto",
    "beam_width": 60,
    "random_samples": 6000,
    "max_enumeration": 200000,
    "max_evaluations": 200000,
    "min_strategies": 2,
    "min_volatility_layers": 2,
    "max_per_family": 2,
    "max_per_manager": 2,
    "max_strategy_share": 0.45,
    "max_asset_class_share": 0.85,
    "objective": "balanced_growth",
    "result_limit": 20,
    "random_seed": 42,
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _json_dump(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )


def _number(
    raw: dict[str, Any],
    key: str,
    default: float | None,
    minimum: float,
    maximum: float,
) -> float | None:
    value = raw.get(key, default)
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} 必须是数字") from exc
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValueError(f"{key} 必须在 {minimum} 到 {maximum} 之间")
    return number


def normalize_parameters(
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw = dict(parameters or {})
    result = dict(DEFAULT_PARAMETERS)
    result.update(raw)
    result["target_return"] = _number(
        raw,
        "target_return",
        DEFAULT_PARAMETERS["target_return"],
        -0.95,
        10.0,
    )
    result["target_max_drawdown"] = _number(
        raw,
        "target_max_drawdown",
        DEFAULT_PARAMETERS["target_max_drawdown"],
        0.001,
        1.0,
    )
    result["target_volatility"] = _number(
        raw,
        "target_volatility",
        DEFAULT_PARAMETERS["target_volatility"],
        0.001,
        5.0,
    )
    result["es95_limit"] = _number(
        raw,
        "es95_limit",
        None,
        0.0,
        1.0,
    )
    result["es99_limit"] = _number(
        raw,
        "es99_limit",
        None,
        0.0,
        2.0,
    )
    result["max_strategy_share"] = _number(
        raw,
        "max_strategy_share",
        DEFAULT_PARAMETERS["max_strategy_share"],
        0.05,
        1.0,
    )
    result["max_asset_class_share"] = _number(
        raw,
        "max_asset_class_share",
        DEFAULT_PARAMETERS["max_asset_class_share"],
        0.05,
        1.0,
    )
    result["min_products"] = int(result.get("min_products", 3))
    result["max_products"] = int(result.get("max_products", 8))
    result["min_observations"] = int(result.get("min_observations", 104))
    result["search_pool_size"] = int(result.get("search_pool_size", 40))
    result["beam_width"] = int(result.get("beam_width", 60))
    result["random_samples"] = int(result.get("random_samples", 6000))
    result["max_enumeration"] = int(result.get("max_enumeration", 200000))
    result["max_evaluations"] = int(result.get("max_evaluations", 200000))
    result["min_strategies"] = int(result.get("min_strategies", 2))
    result["min_volatility_layers"] = int(
        result.get("min_volatility_layers", 2)
    )
    result["max_per_family"] = int(result.get("max_per_family", 2))
    result["max_per_manager"] = int(result.get("max_per_manager", 2))
    result["result_limit"] = int(result.get("result_limit", 20))
    result["random_seed"] = int(result.get("random_seed", 42))

    if not 2 <= result["min_products"] <= result["max_products"] <= 20:
        raise ValueError("产品数量必须满足 2 ≤ 最少数量 ≤ 最多数量 ≤ 20")
    if not 2 <= result["search_pool_size"] <= 200:
        raise ValueError("search_pool_size 必须在 2 到 200 之间")
    if not 10 <= result["beam_width"] <= 1000:
        raise ValueError("beam_width 必须在 10 到 1000 之间")
    if not 0 <= result["random_samples"] <= 500000:
        raise ValueError("random_samples 必须在 0 到 500000 之间")
    if not 100 <= result["max_evaluations"] <= 1000000:
        raise ValueError("max_evaluations 必须在 100 到 1000000 之间")
    if not 1 <= result["min_observations"] <= 2600:
        raise ValueError("min_observations 必须在 1 到 2600 之间")
    if not 1 <= result["min_strategies"] <= result["max_products"]:
        raise ValueError("min_strategies 不得超过最大产品数")
    if not 1 <= result["min_volatility_layers"] <= 5:
        raise ValueError("min_volatility_layers 必须在 1 到 5 之间")
    if not 1 <= result["max_per_family"] <= 100:
        raise ValueError("max_per_family 必须在 1 到 100 之间")
    if not 1 <= result["max_per_manager"] <= 100:
        raise ValueError("max_per_manager 必须在 1 到 100 之间")
    if not 1 <= result["result_limit"] <= 100:
        raise ValueError("result_limit 必须在 1 到 100 之间")
    if result["search_mode"] not in {
        "auto",
        "exhaustive",
        "beam",
        "random",
        "beam_random",
    }:
        raise ValueError("无效 search_mode")
    if result["objective"] not in {
        "balanced_growth",
        "max_cagr",
        "min_drawdown",
    }:
        raise ValueError("无效 objective")
    return result


def _apply_pool_universe_defaults(
    pool: dict[str, Any],
    raw_parameters: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Make the domain cap feasible for a single-domain candidate pool."""
    raw = dict(raw_parameters or {})
    params = normalize_parameters(raw)
    adjustments: list[dict[str, Any]] = []
    explicit_cap = raw.get("max_asset_class_share") not in (None, "")
    scope = str(pool.get("universe_scope") or "all").lower()
    if not explicit_cap and scope in {"public", "private"}:
        previous = params["max_asset_class_share"]
        params["max_asset_class_share"] = 1.0
        adjustments.append({
            "parameter": "max_asset_class_share",
            "previous": previous,
            "value": 1.0,
            "reason": (
                "候选池仅包含"
                f"{'公募' if scope == 'public' else '私募'}产品，"
                "原有域上限会使所有子集不可行"
            ),
        })
    return params, adjustments


def _load_pool_members(
    pool_run_id: int,
    db: Path,
) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    page = 1
    while True:
        payload = query_candidate_pool_items(
            pool_run_id,
            decision="selected",
            page=page,
            size=500,
            db=db,
        )
        output.extend(payload["rows"])
        if len(output) >= payload["total"] or not payload["rows"]:
            break
        page += 1
    return output


def _stratified_members(
    members: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    if limit >= len(members):
        return sorted(members, key=lambda row: row.get("rank") or 10**9)
    domain_strata: dict[
        str,
        dict[tuple[str, str, str], list[dict[str, Any]]],
    ] = defaultdict(lambda: defaultdict(list))
    for row in sorted(
        members,
        key=lambda item: item.get("rank") or 10**9,
    ):
        domain_strata[row["asset_class"]][
            (
                row["strategy"],
                row["volatility_layer"],
            )
        ].append(row)
    selected: list[dict[str, Any]] = []
    domain_order = [
        domain
        for domain in ("public", "private")
        if domain_strata.get(domain)
    ]
    cursors = {domain: 0 for domain in domain_order}
    while len(selected) < limit:
        added = False
        for domain in domain_order:
            if len(selected) >= limit:
                break
            strata = domain_strata[domain]
            ordered = sorted(strata)
            cursor = cursors[domain]
            matched: dict[str, Any] | None = None
            for offset in range(len(ordered)):
                key = ordered[(cursor + offset) % len(ordered)]
                depth = (cursor + offset) // len(ordered)
                if depth < len(strata[key]):
                    matched = strata[key][depth]
                    break
            if matched is not None:
                selected.append(matched)
                cursors[domain] = cursor + 1
                added = True
        if not added:
            break
    return selected


def _tail_mean_loss(returns: np.ndarray, level: float) -> float:
    losses = -returns
    threshold = float(np.quantile(losses, level))
    tail = losses[losses >= threshold]
    return float(tail.mean()) if len(tail) else 0.0


def _worst_window(returns: np.ndarray, window: int) -> float | None:
    if len(returns) < window:
        return None
    values = np.convolve(returns, np.ones(window), mode="valid")
    return float(values.min())


def _portfolio_metrics(
    matrix: np.ndarray,
    dates: pd.DatetimeIndex,
    indexes: tuple[int, ...],
    min_observations: int,
) -> dict[str, Any] | None:
    subset = matrix[:, indexes]
    mask = np.isfinite(subset).all(axis=1)
    count = int(mask.sum())
    if count < min_observations:
        return {
            "available": False,
            "reason": f"共同观测仅 {count} 周，低于要求 {min_observations}",
            "observations": count,
        }
    sample = subset[mask].mean(axis=1)
    wealth = np.cumprod(1 + sample)
    if len(wealth) == 0 or not np.isfinite(wealth[-1]) or wealth[-1] <= 0:
        return {"available": False, "reason": "组合财富路径无效", "observations": count}
    sample_dates = dates[mask]
    days = max((sample_dates[-1] - sample_dates[0]).days, 1)
    cagr = float(wealth[-1] ** (365.25 / days) - 1)
    annual_vol = float(sample.std(ddof=1) * math.sqrt(WEEKS))
    arithmetic = float(sample.mean() * WEEKS)
    running = np.maximum.accumulate(wealth)
    drawdown = wealth / running - 1
    max_drawdown = float(drawdown.min())
    es95 = _tail_mean_loss(sample, 0.95)
    es99 = _tail_mean_loss(sample, 0.99)
    shares = np.array([1 / len(indexes)] * len(indexes))
    return {
        "available": True,
        "observations": count,
        "common_start": sample_dates[0].strftime("%Y-%m-%d"),
        "common_end": sample_dates[-1].strftime("%Y-%m-%d"),
        "total_return": float(wealth[-1] - 1),
        "cagr": cagr,
        "annual_arithmetic_return": arithmetic,
        "annual_vol": annual_vol,
        "sharpe": arithmetic / annual_vol if annual_vol > 0 else None,
        "max_drawdown": max_drawdown,
        "es95_loss": es95,
        "es99_loss": es99,
        "positive_rate": float((sample > 0).mean()),
        "worst_4w": _worst_window(sample, 4),
        "worst_12w": _worst_window(sample, 12),
        "weights": shares,
    }


def _constraints_for(
    indexes: tuple[int, ...],
    metrics: dict[str, Any],
    members: list[dict[str, Any]],
    parameters: dict[str, Any],
) -> tuple[list[str], dict[str, Any], float]:
    violations: list[str] = []
    margins: dict[str, Any] = {}
    score = 0.0
    product_count = len(indexes)
    if product_count < parameters["min_products"]:
        violations.append(f"产品数 {product_count} 少于 {parameters['min_products']}")
        score += (
            parameters["min_products"] - product_count
        ) / parameters["min_products"]
    if product_count > parameters["max_products"]:
        violations.append(f"产品数 {product_count} 多于 {parameters['max_products']}")
        score += 1.0
    if not metrics.get("available"):
        violations.append(metrics.get("reason") or "组合指标不可用")
        return violations, margins, score + 10.0

    target_return = parameters["target_return"]
    drawdown_limit = parameters["target_max_drawdown"]
    volatility_limit = parameters["target_volatility"]
    es95_limit = parameters["es95_limit"]
    es99_limit = parameters["es99_limit"]

    return_margin = metrics["cagr"] - target_return
    drawdown_margin = drawdown_limit - abs(metrics["max_drawdown"])
    volatility_margin = volatility_limit - metrics["annual_vol"]
    margins["target_return"] = return_margin
    margins["max_drawdown"] = drawdown_margin
    margins["target_volatility"] = volatility_margin
    if return_margin < 0:
        violations.append("CAGR 低于目标")
        score += abs(return_margin) / max(abs(target_return), 0.01)
    if drawdown_margin < 0:
        violations.append("最大回撤超过上限")
        score += abs(drawdown_margin) / max(drawdown_limit, 0.01)
    if volatility_margin < 0:
        violations.append("年化波动超过上限")
        score += abs(volatility_margin) / max(volatility_limit, 0.01)
    if es95_limit is not None:
        margins["es95_loss"] = es95_limit - metrics["es95_loss"]
        if margins["es95_loss"] < 0:
            violations.append("ES95 超过上限")
            score += abs(margins["es95_loss"]) / max(es95_limit, 0.001)
    if es99_limit is not None:
        margins["es99_loss"] = es99_limit - metrics["es99_loss"]
        if margins["es99_loss"] < 0:
            violations.append("ES99 超过上限")
            score += abs(margins["es99_loss"]) / max(es99_limit, 0.001)

    chosen = [members[index] for index in indexes]
    strategies = {row["strategy"] for row in chosen}
    layers = {row["volatility_layer"] for row in chosen}
    families = Counter(row["fund_family"] for row in chosen)
    managers = Counter(
        row.get("manager") or row.get("company") or "未知经理"
        for row in chosen
    )
    strategy_counts = Counter(row["strategy"] for row in chosen)
    asset_counts = Counter(row["asset_class"] for row in chosen)

    if len(strategies) < parameters["min_strategies"]:
        violations.append(
            f"策略数 {len(strategies)} 低于 {parameters['min_strategies']}"
        )
        score += (
            parameters["min_strategies"] - len(strategies)
        ) / parameters["min_strategies"]
    if len(layers) < parameters["min_volatility_layers"]:
        violations.append(
            f"波动层数 {len(layers)} 低于 {parameters['min_volatility_layers']}"
        )
        score += (
            parameters["min_volatility_layers"] - len(layers)
        ) / parameters["min_volatility_layers"]
    max_family = max(families.values(), default=0)
    max_manager = max(managers.values(), default=0)
    if max_family > parameters["max_per_family"]:
        violations.append("同一基金家族产品过多")
        score += (
            max_family - parameters["max_per_family"]
        ) / max_family
    if max_manager > parameters["max_per_manager"]:
        violations.append("同一经理产品过多")
        score += (
            max_manager - parameters["max_per_manager"]
        ) / max_manager
    max_strategy_share = max(
        (count / product_count for count in strategy_counts.values()),
        default=0.0,
    )
    max_asset_share = max(
        (count / product_count for count in asset_counts.values()),
        default=0.0,
    )
    if max_strategy_share > parameters["max_strategy_share"]:
        violations.append("单策略产品数量占比过高")
        score += (
            max_strategy_share - parameters["max_strategy_share"]
        ) / parameters["max_strategy_share"]
    if max_asset_share > parameters["max_asset_class_share"]:
        violations.append("单产品域占比过高")
        score += (
            max_asset_share - parameters["max_asset_class_share"]
        ) / parameters["max_asset_class_share"]
    margins["strategy_count"] = len(strategies) - parameters["min_strategies"]
    margins["volatility_layer_count"] = (
        len(layers) - parameters["min_volatility_layers"]
    )
    margins["family_capacity"] = parameters["max_per_family"] - max_family
    margins["manager_capacity"] = parameters["max_per_manager"] - max_manager
    margins["strategy_share_capacity"] = (
        parameters["max_strategy_share"] - max_strategy_share
    )
    margins["asset_share_capacity"] = (
        parameters["max_asset_class_share"] - max_asset_share
    )
    return violations, margins, score


def _objective_score(metrics: dict[str, Any], objective: str) -> float:
    if not metrics.get("available"):
        return -1e9
    if objective == "max_cagr":
        return metrics["cagr"]
    if objective == "min_drawdown":
        return metrics["max_drawdown"] - 0.05 * metrics["annual_vol"]
    return (
        metrics["cagr"]
        - 0.35 * metrics["annual_vol"]
        - 0.15 * abs(metrics["max_drawdown"])
        - 0.50 * metrics["es95_loss"]
    )


def _solution_sort_key(result: dict[str, Any], objective: str) -> tuple:
    metrics = result["metrics"]
    return (
        -result["objective_score"],
        -metrics.get("cagr", -1e9),
        metrics.get("annual_vol", 1e9),
        -metrics.get("max_drawdown", -1e9),
        result["product_ids"],
    )


def _dominates(left: dict[str, Any], right: dict[str, Any]) -> bool:
    a, b = left["metrics"], right["metrics"]
    values_a = (
        a["cagr"],
        -a["annual_vol"],
        a["max_drawdown"],
        -a["es95_loss"],
    )
    values_b = (
        b["cagr"],
        -b["annual_vol"],
        b["max_drawdown"],
        -b["es95_loss"],
    )
    return all(x >= y for x, y in zip(values_a, values_b)) and any(
        x > y for x, y in zip(values_a, values_b)
    )


def _pareto_solutions(
    solutions: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    ordered = sorted(
        solutions,
        key=lambda result: (
            -result["metrics"]["cagr"],
            result["metrics"]["annual_vol"],
            -result["metrics"]["max_drawdown"],
        ),
    )
    frontier: list[dict[str, Any]] = []
    for result in ordered:
        if any(_dominates(existing, result) for existing in frontier):
            continue
        frontier.append(result)
        if len(frontier) >= limit:
            break
    return frontier


def _result_payload(
    indexes: tuple[int, ...],
    metrics: dict[str, Any],
    members: list[dict[str, Any]],
    parameters: dict[str, Any],
) -> dict[str, Any]:
    violations, margins, violation_score = _constraints_for(
        indexes,
        metrics,
        members,
        parameters,
    )
    products = []
    for index in indexes:
        member = members[index]
        product_metrics = member.get("metrics") or {}
        products.append(
            {
                "global_id": member["global_id"],
                "display_name": product_metrics.get("display_name")
                or member["global_id"],
                "asset_class": member["asset_class"],
                "strategy": member["strategy"],
                "volatility_layer": member["volatility_layer"],
                "company": member.get("company"),
                "manager": member.get("manager"),
                "family": member.get("fund_family"),
                "data_quality_grade": product_metrics.get("data_quality_grade"),
                "annual_return": product_metrics.get("annual_return"),
                "annual_vol": product_metrics.get("annual_vol"),
                "sharpe": product_metrics.get("sharpe"),
            }
        )
    metrics = dict(metrics)
    weights = metrics.pop("weights", None)
    product_ids = tuple(product["global_id"] for product in products)
    result = {
        "feasible": not violations,
        "violations": violations,
        "violation_score": violation_score,
        "product_count": len(indexes),
        "product_ids": product_ids,
        "products": products,
        "weights": {
            product_id: 1 / len(indexes) for product_id in product_ids
        }
        if weights is not None
        else {},
        "metrics": metrics,
        "margins": margins,
    }
    result["objective_score"] = _objective_score(
        metrics,
        parameters["objective"],
    )
    return result


def _beam_key(result: dict[str, Any]) -> tuple:
    return (
        len(result["violations"]),
        result["violation_score"],
        -result["objective_score"],
        result["product_count"],
        result["product_ids"],
    )


def evaluate_equal_weight_subset(
    returns: pd.DataFrame,
    members: list[dict[str, Any]],
    indexes: tuple[int, ...],
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    params = normalize_parameters(parameters)
    ids = [members[index]["global_id"] for index in indexes]
    available_ids = [global_id for global_id in ids if global_id in returns.columns]
    if len(available_ids) != len(ids):
        metrics = {
            "available": False,
            "reason": "部分产品缺少周收益序列",
            "observations": 0,
        }
        return _result_payload(indexes, metrics, members, params)
    matrix = returns[available_ids].to_numpy(dtype=float)
    metrics = _portfolio_metrics(
        matrix,
        pd.DatetimeIndex(returns.index),
        tuple(range(len(ids))),
        params["min_observations"],
    )
    return _result_payload(indexes, metrics, members, params)


def _search_subsets(
    members: list[dict[str, Any]],
    returns: pd.DataFrame,
    parameters: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    if len(members) < parameters["min_products"]:
        raise ValueError(
            f"候选池只有 {len(members)} 只产品，少于最少组合数量"
        )
    ids = [member["global_id"] for member in members]
    matrix_frame = returns[ids]
    matrix = matrix_frame.to_numpy(dtype=float)
    dates = pd.DatetimeIndex(matrix_frame.index)
    cache: dict[tuple[int, ...], dict[str, Any]] = {}
    feasible: list[dict[str, Any]] = []
    feasible_total = 0
    best_infeasible: dict[str, Any] | None = None
    index_by_id = {
        member["global_id"]: index
        for index, member in enumerate(members)
    }

    def evaluate(indexes: tuple[int, ...]) -> dict[str, Any]:
        nonlocal best_infeasible, feasible_total
        key = tuple(sorted(indexes))
        if key in cache:
            return cache[key]
        metrics = _portfolio_metrics(
            matrix,
            dates,
            key,
            parameters["min_observations"],
        )
        result = _result_payload(key, metrics, members, parameters)
        cache[key] = result
        if result["feasible"]:
            feasible_total += 1
            feasible.append(result)
            if len(feasible) > 3000:
                feasible.sort(
                    key=lambda item: _solution_sort_key(
                        item,
                        parameters["objective"],
                    )
                )
                del feasible[parameters["result_limit"] * 10 :]
        elif (
            best_infeasible is None
            or _beam_key(result) < _beam_key(best_infeasible)
        ):
            best_infeasible = result
        return result

    sizes = range(parameters["min_products"], parameters["max_products"] + 1)
    total_combinations = sum(
        math.comb(len(members), size) for size in sizes
    )
    method = str(parameters["search_mode"])
    if method == "auto":
        method = (
            "exhaustive"
            if total_combinations <= parameters["max_enumeration"]
            else "beam_random"
        )
    if method == "exhaustive":
        for size in sizes:
            for indexes in itertools.combinations(range(len(members)), size):
                if len(cache) >= parameters["max_evaluations"]:
                    break
                evaluate(indexes)
    if method in {"beam", "beam_random"}:
        seed_results = [
            evaluate((index,)) for index in range(len(members))
        ]
        beam = [
            result
            for result in sorted(seed_results, key=_beam_key)[
                : parameters["beam_width"]
            ]
        ]
        for size in range(2, parameters["max_products"] + 1):
            generated: dict[tuple[int, ...], dict[str, Any]] = {}
            for result in beam:
                used = {
                    index_by_id[product_id]
                    for product_id in result["product_ids"]
                }
                for index in range(len(members)):
                    if index in used:
                        continue
                    key = tuple(sorted((*used, index)))
                    if key in generated or key in cache:
                        continue
                    generated[key] = evaluate(key)
                    if len(cache) >= parameters["max_evaluations"]:
                        break
                if len(cache) >= parameters["max_evaluations"]:
                    break
            beam = [
                result
                for result in sorted(generated.values(), key=_beam_key)[
                    : parameters["beam_width"]
                ]
            ]
            if not beam or len(cache) >= parameters["max_evaluations"]:
                break
    if method in {"random", "beam_random"}:
        rng = random.Random(parameters["random_seed"])
        requested = parameters["random_samples"]
        attempts = 0
        while (
            requested > 0
            and attempts < requested * 4
            and len(cache) < parameters["max_evaluations"]
        ):
            attempts += 1
            size = rng.randint(
                parameters["min_products"],
                parameters["max_products"],
            )
            key = tuple(sorted(rng.sample(range(len(members)), size)))
            if key in cache:
                continue
            evaluate(key)
            requested -= 1

    method_status = {
        "configured": parameters["search_mode"],
        "used": method,
        "total_combinations": total_combinations,
        "truncated": total_combinations > len(cache),
        "cache_size": len(cache),
        "feasible_count": feasible_total,
    }
    feasible.sort(
        key=lambda item: _solution_sort_key(
            item,
            parameters["objective"],
        )
    )
    solutions = feasible[: parameters["result_limit"]]
    for rank, result in enumerate(solutions, 1):
        result["rank"] = rank
    return solutions, ([best_infeasible] if best_infeasible else []), method_status


def search_equal_weight_subsets(
    pool_run_id: int,
    parameters: dict[str, Any] | None = None,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    """Search equal-weight subsets from one frozen candidate-pool run."""
    pool_run_id = int(pool_run_id)
    pool = get_candidate_pool_run(pool_run_id, db)
    params, parameter_adjustments = _apply_pool_universe_defaults(
        pool,
        parameters,
    )
    members_all = _load_pool_members(pool_run_id, db)
    if not members_all:
        raise ValueError("候选池没有入选产品")
    members = _stratified_members(
        members_all,
        params["search_pool_size"],
    )
    returns = load_weekly_returns(
        [member["global_id"] for member in members],
        db,
    )
    if returns.empty:
        raise ValueError("候选池产品没有可用的共同周收益序列")
    usable = {
        column for column in returns.columns if returns[column].notna().any()
    }
    members = [member for member in members if member["global_id"] in usable]
    if len(members) < params["min_products"]:
        raise ValueError("候选池中具有周收益序列的产品数量不足")
    returns = returns[[member["global_id"] for member in members]]

    solutions, infeasible, method_status = _search_subsets(
        members,
        returns,
        params,
    )
    pareto = _pareto_solutions(solutions, params["result_limit"])
    for rank, result in enumerate(pareto, 1):
        result["pareto_rank"] = rank
    conflict = None
    if not solutions and infeasible:
        conflict = {
            "violations": infeasible[0]["violations"],
            "metrics": infeasible[0]["metrics"],
            "margins": infeasible[0]["margins"],
            "product_ids": list(infeasible[0]["product_ids"]),
            "suggestion": "放宽目标、扩大产品数量范围，或增加候选池中的低相关收益来源。",
        }
    result = {
        "pool_run_id": pool_run_id,
        "universe_scope": pool.get("universe_scope"),
        "status": "feasible" if solutions else "infeasible",
        "parameters": params,
        "parameter_adjustments": parameter_adjustments,
        "method": method_status,
        "search_pool": [
            {
                "global_id": member["global_id"],
                "display_name": (member.get("metrics") or {}).get("display_name")
                or member["global_id"],
                "asset_class": member["asset_class"],
                "strategy": member["strategy"],
                "volatility_layer": member["volatility_layer"],
            }
            for member in members
        ],
        "search_pool_size": len(members),
        "evaluated_count": method_status["cache_size"],
        "feasible_count": method_status["feasible_count"],
        "solutions": solutions,
        "pareto_frontier": pareto,
        "conflict": conflict,
    }
    created_at = _now()
    conn = sqlite3.connect(str(db), timeout=60)
    try:
        ensure_schema(conn)
        cursor = conn.execute(
            """
            INSERT INTO equal_weight_searches(
              pool_run_id,status,search_method,parameters_json,
              evaluated_count,feasible_count,result_count,result_json,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                pool_run_id,
                result["status"],
                method_status["used"],
                _json_dump(params),
                method_status["cache_size"],
                method_status["feasible_count"],
                len(solutions),
                _json_dump(result),
                created_at,
            ),
        )
        search_id = int(cursor.lastrowid)
        result["search_id"] = search_id
        conn.execute(
            "UPDATE equal_weight_searches SET result_json=? WHERE search_id=?",
            (_json_dump(result), search_id),
        )
        conn.executemany(
            """
            INSERT INTO equal_weight_solutions(
              search_id,rank,product_ids_json,weights_json,metrics_json,
              margins_json,feasible,violations_json,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    search_id,
                    result["rank"],
                    _json_dump(result["product_ids"]),
                    _json_dump(result["weights"]),
                    _json_dump(result["metrics"]),
                    _json_dump(result["margins"]),
                    1 if result["feasible"] else 0,
                    _json_dump(result["violations"]),
                    created_at,
                )
                for result in solutions
            ],
        )
        conn.commit()
        result["created_at"] = created_at
        result["schema_version"] = CURRENT_SCHEMA_VERSION
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_equal_weight_search(
    search_id: int,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    conn = sqlite3.connect(str(db), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM equal_weight_searches WHERE search_id=?",
            (int(search_id),),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise KeyError(int(search_id))
    payload = dict(row)
    payload["parameters"] = json.loads(payload.pop("parameters_json"))
    payload["result"] = json.loads(payload.pop("result_json"))
    return payload


def list_equal_weight_searches(
    pool_run_id: int | None = None,
    limit: int = 20,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    conn = sqlite3.connect(str(db), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        ensure_schema(conn)
        if pool_run_id is None:
            rows = conn.execute(
                """
                SELECT search_id,pool_run_id,status,search_method,evaluated_count,
                       feasible_count,result_count,created_at
                FROM equal_weight_searches ORDER BY search_id DESC LIMIT ?
                """,
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT search_id,pool_run_id,status,search_method,evaluated_count,
                       feasible_count,result_count,created_at
                FROM equal_weight_searches WHERE pool_run_id=?
                ORDER BY search_id DESC LIMIT ?
                """,
                (int(pool_run_id), max(1, min(int(limit), 100))),
            ).fetchall()
    finally:
        conn.close()
    return {"searches": [dict(row) for row in rows]}
