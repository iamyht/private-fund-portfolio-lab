"""Walk-forward validation for constrained portfolio optimization."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from .analytics import (
    MetricConfig,
    _metric_payload,
    inverse_volatility_weights,
    optimize_portfolio,
    primary_weekly_returns,
    risk_parity_weights,
)
from .integrate import OUT_DB
from .migrations import ensure_schema


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _connect(db: Path = OUT_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=rwc", uri=True)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    return conn


def _weights_from_solution(solution: dict, symbols: list[str]) -> np.ndarray:
    return np.array([solution["weights"].get(symbol, 0.0) for symbol in symbols])


def _evaluate_test(
    test_returns: pd.DataFrame,
    weights: np.ndarray,
    config: MetricConfig,
    mdd_limit: float,
    es95_limit: float,
    es99_limit: float,
) -> dict:
    values = (test_returns.to_numpy() @ weights).astype(float)
    metrics = _metric_payload(values, config.risk_free_rate, config)
    checks = {
        "mdd": (
            metrics.get("max_drawdown") is not None
            and metrics["max_drawdown"] >= -mdd_limit
        ),
        "es95": (
            metrics.get("es95_loss") is not None
            and metrics["es95_loss"] <= es95_limit
        ),
        "es99": (
            metrics.get("es99_loss") is not None
            and metrics["es99_loss"] <= es99_limit
        ),
    }
    metrics["constraints_passed"] = all(checks.values())
    metrics["constraint_checks"] = checks
    return metrics


def run_walk_forward(
    ids: list[str],
    train_weeks: int = 156,
    test_weeks: int = 26,
    step_weeks: int = 26,
    embargo_weeks: int = 2,
    objective: str = "risk_constrained_growth",
    max_weight: float = 0.35,
    max_strategy_weight: float = 0.65,
    max_manager_weight: float = 0.45,
    max_source_weight: float = 0.80,
    mdd_limit: float = 0.20,
    es95_limit: float = 0.08,
    es99_limit: float = 0.15,
    samples: int = 4000,
    db: Path = OUT_DB,
    returns_frame: pd.DataFrame | None = None,
) -> dict:
    if len(ids) < 2:
        raise ValueError("至少需要 2 只产品")
    if min(train_weeks, test_weeks, step_weeks) <= 0:
        raise ValueError("Walk-Forward 窗口必须为正数")
    returns = (
        returns_frame.copy()
        if returns_frame is not None
        else primary_weekly_returns(ids).dropna(axis=1, thresh=52)
    )
    returns = returns.dropna(how="any")
    required = train_weeks + embargo_weeks + test_weeks
    if len(returns) < required:
        raise ValueError(
            f"共同历史只有 {len(returns)} 周，至少需要 {required} 周"
        )
    config = MetricConfig()
    folds = []
    previous_weights = None
    start = 0
    fold_number = 1
    while start + required <= len(returns):
        train = returns.iloc[start:start + train_weeks]
        test_start = start + train_weeks + embargo_weeks
        test = returns.iloc[test_start:test_start + test_weeks]
        optimized = optimize_portfolio(
            ids,
            max_weight=max_weight,
            max_strategy_weight=max_strategy_weight,
            max_manager_weight=max_manager_weight,
            max_source_weight=max_source_weight,
            mdd_limit=mdd_limit,
            es95_limit=es95_limit,
            es99_limit=es99_limit,
            objective=objective,
            samples=samples,
            returns_frame=train,
        )
        if not optimized.get("solutions"):
            folds.append({
                "fold": fold_number,
                "status": "no_feasible_solution",
                "train_start": train.index[0].strftime("%Y-%m-%d"),
                "train_end": train.index[-1].strftime("%Y-%m-%d"),
                "test_start": test.index[0].strftime("%Y-%m-%d"),
                "test_end": test.index[-1].strftime("%Y-%m-%d"),
            })
        else:
            solution = optimized["solutions"][0]
            weights = _weights_from_solution(solution, list(train.columns))
            test_metrics = _evaluate_test(
                test, weights, config, mdd_limit, es95_limit, es99_limit
            )
            factor_count = len(train.columns)
            equal = np.repeat(1 / factor_count, factor_count)
            inverse = inverse_volatility_weights(train)
            parity = risk_parity_weights(train, max_weight=max_weight)
            baselines = {
                "equal": _evaluate_test(
                    test, equal, config, mdd_limit, es95_limit, es99_limit
                ),
                "inverse_vol": _evaluate_test(
                    test, inverse, config, mdd_limit, es95_limit, es99_limit
                ),
                "risk_parity": _evaluate_test(
                    test, parity, config, mdd_limit, es95_limit, es99_limit
                ),
            }
            turnover = (
                float(np.abs(weights - previous_weights).sum())
                if previous_weights is not None else None
            )
            folds.append({
                "fold": fold_number,
                "status": "complete",
                "train_start": train.index[0].strftime("%Y-%m-%d"),
                "train_end": train.index[-1].strftime("%Y-%m-%d"),
                "test_start": test.index[0].strftime("%Y-%m-%d"),
                "test_end": test.index[-1].strftime("%Y-%m-%d"),
                "weights": {
                    symbol: float(weight)
                    for symbol, weight in zip(train.columns, weights)
                },
                "optimizer_preview": {
                    "annual_return": solution["annual_return"],
                    "annual_vol": solution["annual_vol"],
                    "max_drawdown": solution["max_drawdown"],
                    "es95_loss": solution["es95_loss"],
                    "es99_loss": solution["es99_loss"],
                },
                "test_metrics": test_metrics,
                "baselines": baselines,
                "turnover": turnover,
            })
            previous_weights = weights
        fold_number += 1
        start += step_weeks
    complete = [fold for fold in folds if fold["status"] == "complete"]
    constraint_pass_rate = (
        sum(fold["test_metrics"]["constraints_passed"] for fold in complete)
        / len(complete)
        if complete else 0.0
    )
    turnovers = [
        fold["turnover"] for fold in complete if fold["turnover"] is not None
    ]
    avg_weight_stability = (
        float(np.mean(turnovers)) if turnovers else None
    )
    if len(complete) >= 2 and constraint_pass_rate >= 0.6:
        verdict = "pass"
        verdict_text = "样本外约束通过率达标"
    elif complete:
        verdict = "warning"
        verdict_text = "样本外 fold 数量或约束通过率不足"
    else:
        verdict = "fail"
        verdict_text = "没有完整的样本外 fold"
    result = {
        "status": "success",
        "objective": objective,
        "verdict": verdict,
        "verdict_text": verdict_text,
        "sample_start": returns.index[0].strftime("%Y-%m-%d"),
        "sample_end": returns.index[-1].strftime("%Y-%m-%d"),
        "observations": int(len(returns)),
        "folds_total": len(folds),
        "folds_complete": len(complete),
        "constraint_pass_rate": constraint_pass_rate,
        "average_weight_turnover": avg_weight_stability,
        "config": {
            "train_weeks": train_weeks,
            "test_weeks": test_weeks,
            "step_weeks": step_weeks,
            "embargo_weeks": embargo_weeks,
            "max_weight": max_weight,
            "max_strategy_weight": max_strategy_weight,
            "max_manager_weight": max_manager_weight,
            "max_source_weight": max_source_weight,
            "mdd_limit": mdd_limit,
            "es95_limit": es95_limit,
            "es99_limit": es99_limit,
            "samples": samples,
        },
        "folds": folds,
    }
    conn = _connect(db)
    try:
        cursor = conn.execute(
            """
            INSERT INTO walk_forward_runs(status,config_json,result_json,created_at)
            VALUES(?,?,?,?)
            """,
            ("success", json.dumps(result["config"], ensure_ascii=False),
             json.dumps(result, ensure_ascii=False), _now()),
        )
        run_id = int(cursor.lastrowid)
        for fold in folds:
            conn.execute(
                """
                INSERT INTO walk_forward_folds(
                  run_id,fold,train_start,train_end,test_start,test_end,result_json
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    run_id, fold["fold"], fold.get("train_start"),
                    fold.get("train_end"), fold.get("test_start"),
                    fold.get("test_end"), json.dumps(fold, ensure_ascii=False),
                ),
            )
        conn.commit()
    finally:
        conn.close()
    result["run_id"] = run_id
    return result


def get_walk_forward_run(run_id: int, db: Path = OUT_DB) -> dict:
    conn = _connect(db)
    try:
        row = conn.execute(
            "SELECT * FROM walk_forward_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise KeyError(run_id)
    return json.loads(row["result_json"])
