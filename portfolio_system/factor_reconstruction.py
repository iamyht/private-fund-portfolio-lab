"""Independent raw-data reconstruction for Phase 2B-3B verification.

The factor-quality engine uses these helpers to rebuild weekly factor
returns directly from governed market-series closes.  No function from
``factor_series`` is called; the formulas and input signs are supplied by
``factor_quality_specs``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

import pandas as pd

from .factor_quality_specs import FactorQualitySpec
from .time_availability import (
    WEEKLY_PERIOD_FREQUENCY,
    market_series_observations,
    optional_revision_as_of_clause,
    weekly_period_label,
)


@dataclass
class WeeklyReconstruction:
    returns: pd.Series
    input_returns: pd.DataFrame
    weekly_levels: pd.DataFrame
    period_end_dates: pd.Series
    input_metadata: dict[str, dict[str, Any]]


def load_governed_levels(
    conn: Any,
    spec: FactorQualitySpec,
    as_of_date: Any = None,
) -> pd.DataFrame:
    """Load raw governed total-return closes for one factor's inputs."""
    frames: list[pd.Series] = []
    for input_spec in spec.inputs:
        frames.append(
            load_governed_series(
                conn, input_spec.series_id, as_of_date=as_of_date
            )
        )
    levels = pd.concat(frames, axis=1, join="inner").sort_index()
    if levels.empty:
        raise LookupError(
            f"{spec.factor_code} 的原始序列没有共同交易日"
        )
    return levels


def load_governed_series(
    conn: Any,
    series_id: str,
    as_of_date: Any = None,
) -> pd.Series:
    """Load one governed close series without aligning it to other inputs."""
    catalog = conn.execute(
        "SELECT * FROM market_series_catalog WHERE series_id=?",
        (series_id,),
    ).fetchone()
    if catalog is None:
        raise LookupError(f"缺少原始序列目录: {series_id}")
    revision_clause, revision_params = optional_revision_as_of_clause(
        conn, "market_series", as_of_date
    )
    rows = conn.execute(
        f"""
        SELECT trade_date,close_value
        FROM market_series
        WHERE series_id=? AND close_value IS NOT NULL
        {revision_clause}
        ORDER BY trade_date
        """,
        (series_id, *revision_params),
    ).fetchall()
    if not rows:
        raise LookupError(f"缺少原始序列观测: {series_id}")
    observations, _metadata = market_series_observations(
        [row["trade_date"] for row in rows],
        [row["close_value"] for row in rows],
        dict(catalog),
        as_of_date=as_of_date,
    )
    if observations.empty:
        raise LookupError(f"原始序列没有可用观测: {series_id}")
    return (
        observations.set_index("observation_date")["value"]
        .astype(float)
        .rename(series_id)
    )


def reconstruct_weekly_factor(
    levels: pd.DataFrame,
    spec: FactorQualitySpec,
) -> WeeklyReconstruction:
    """Independently aggregate raw closes to W-FRI factor returns."""
    if levels.empty:
        return WeeklyReconstruction(
            returns=pd.Series(dtype=float),
            input_returns=pd.DataFrame(),
            weekly_levels=pd.DataFrame(),
            period_end_dates=pd.Series(dtype="datetime64[ns]"),
            input_metadata={},
        )
    weekly_levels = (
        levels.resample(WEEKLY_PERIOD_FREQUENCY).last().dropna(how="any")
    )
    last_dates = (
        pd.Series(levels.index, index=levels.index)
        .resample(WEEKLY_PERIOD_FREQUENCY)
        .max()
        .reindex(weekly_levels.index)
    )
    input_returns = (
        weekly_levels.pct_change(fill_method=None).dropna(how="any")
    )
    if input_returns.empty:
        return WeeklyReconstruction(
            returns=pd.Series(dtype=float),
            input_returns=pd.DataFrame(),
            weekly_levels=pd.DataFrame(),
            period_end_dates=pd.Series(dtype="datetime64[ns]"),
            input_metadata={},
        )
    factor_returns = pd.Series(0.0, index=input_returns.index, dtype=float)
    for input_spec in spec.inputs:
        factor_returns = (
            factor_returns + input_spec.sign * input_returns[input_spec.series_id]
        )
    labels = pd.Index(
        [
            weekly_period_label(
                timestamp
            )
            for timestamp in (
                factor_returns.index.to_timestamp(how="end")
                if isinstance(factor_returns.index, pd.PeriodIndex)
                else factor_returns.index
            )
        ]
    )
    weekly_last_dates = last_dates.reindex(factor_returns.index).copy()
    weekly_last_dates.index = labels
    weekly_closes = weekly_levels.reindex(factor_returns.index).copy()
    weekly_closes.index = labels
    factor_returns.index = labels
    input_returns.index = labels
    return WeeklyReconstruction(
        returns=factor_returns,
        input_returns=input_returns,
        weekly_levels=weekly_closes,
        period_end_dates=weekly_last_dates,
        input_metadata={
            item.series_id: {
                "sign": item.sign,
                "allowed_return_types": list(item.allowed_return_types),
            }
            for item in spec.inputs
        },
    )


def raw_boundary_evidence(
    conn: Any,
    spec: FactorQualitySpec,
    row: Mapping[str, Any],
    as_of_date: Any = None,
) -> list[dict[str, Any]]:
    """Return raw closes at a factor row's stored period boundaries."""
    evidence: list[dict[str, Any]] = []
    start = str(row.get("period_start") or "")
    end = str(row.get("period_end") or "")
    revision_clause, revision_params = optional_revision_as_of_clause(
        conn, "market_series", as_of_date
    )
    for input_spec in spec.inputs:
        item: dict[str, Any] = {
            "series_id": input_spec.series_id,
            "sign": input_spec.sign,
            "period_start": start or None,
            "period_end": end or None,
            "close_start": None,
            "close_end": None,
        }
        for date_value, key in (
            (start, "close_start"),
            (end, "close_end"),
        ):
            if not date_value:
                continue
            raw = conn.execute(
                f"""
                SELECT close_value FROM market_series
                WHERE series_id=? AND trade_date=?
                {revision_clause}
                """,
                (input_spec.series_id, date_value, *revision_params),
            ).fetchone()
            if raw is not None and raw["close_value"] is not None:
                item[key] = float(raw["close_value"])
        evidence.append(item)
    return evidence
