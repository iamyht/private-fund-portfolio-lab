"""Rolling correlation and structural-change diagnostics."""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class CorrelationChangeConfig:
    min_periods: int = 12
    current_window: int = 52
    prior_window: int = 52
    jump_window: int = 26
    ewma_span: int = 26
    change_threshold: float = 0.25
    jump_threshold: float = 0.35


def _number(value: object) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _safe_corr(frame: pd.DataFrame) -> float | None:
    if len(frame) < 2 or frame.iloc[:, 0].nunique() < 2 or frame.iloc[:, 1].nunique() < 2:
        return None
    return _number(frame.iloc[:, 0].corr(frame.iloc[:, 1]))


def _empty_matrix(columns: pd.Index, fill: object = np.nan) -> pd.DataFrame:
    return pd.DataFrame(fill, index=columns, columns=columns)


def pairwise_change_diagnostics(
    returns: pd.DataFrame,
    stress_dates: set[str] | None = None,
    config: CorrelationChangeConfig | None = None,
) -> dict:
    config = config or CorrelationChangeConfig()
    columns = returns.columns
    current = _empty_matrix(columns)
    prior = _empty_matrix(columns)
    delta = _empty_matrix(columns)
    ewma = _empty_matrix(columns)
    stress_minus_normal = _empty_matrix(columns)
    max_jump = _empty_matrix(columns)
    jump_date = _empty_matrix(columns, fill=None)
    flags = _empty_matrix(columns, fill=0)
    samples = _empty_matrix(columns, fill=0)
    top = []
    stress_dates = stress_dates or set()

    for i, left in enumerate(columns):
        for j, right in enumerate(columns):
            if left == right:
                current.loc[left, right] = 1.0
                prior.loc[left, right] = 1.0
                delta.loc[left, right] = 0.0
                ewma.loc[left, right] = 1.0
                stress_minus_normal.loc[left, right] = 0.0
                max_jump.loc[left, right] = 0.0
                flags.loc[left, right] = 0
                samples.loc[left, right] = int(returns[left].notna().sum())
                continue
            pair = returns[[left, right]].dropna()
            samples.loc[left, right] = int(len(pair))
            if len(pair) < config.min_periods:
                continue

            current_corr = _safe_corr(
                pair.tail(config.current_window)
            )
            prior_corr = _safe_corr(
                pair.iloc[
                    max(0, len(pair) - config.current_window - config.prior_window):
                    max(0, len(pair) - config.current_window)
                ]
            )
            current.loc[left, right] = (
                current_corr if current_corr is not None else np.nan
            )
            prior.loc[left, right] = prior_corr if prior_corr is not None else np.nan
            delta_value = (
                current_corr - prior_corr
                if current_corr is not None and prior_corr is not None
                else None
            )
            delta.loc[left, right] = (
                delta_value if delta_value is not None else np.nan
            )

            ewma_corr = pair[left].ewm(
                span=config.ewma_span,
                min_periods=config.min_periods,
            ).corr(pair[right])
            ewma_value = _number(ewma_corr.iloc[-1]) if len(ewma_corr) else None
            ewma.loc[left, right] = ewma_value if ewma_value is not None else np.nan

            pair_dates = pair.index.strftime("%Y-%m-%d")
            stressed = pair.loc[pair_dates.isin(stress_dates)]
            normal = pair.loc[~pair_dates.isin(stress_dates)]
            stress_corr = _safe_corr(stressed)
            normal_corr = _safe_corr(normal)
            stress_gap = (
                stress_corr - normal_corr
                if stress_corr is not None and normal_corr is not None
                else None
            )
            stress_minus_normal.loc[left, right] = (
                stress_gap if stress_gap is not None else np.nan
            )

            rolling = pair[left].rolling(
                config.jump_window,
                min_periods=config.min_periods,
            ).corr(pair[right])
            changes = rolling.diff().dropna()
            if len(changes):
                jump_index = changes.abs().idxmax()
                jump_value = _number(changes.loc[jump_index])
                max_jump.loc[left, right] = (
                    abs(jump_value) if jump_value is not None else np.nan
                )
                jump_date.loc[left, right] = jump_index.strftime("%Y-%m-%d")
            else:
                jump_value = None

            should_flag = (
                (delta_value is not None
                 and abs(delta_value) >= config.change_threshold)
                or (stress_gap is not None
                    and abs(stress_gap) >= config.change_threshold)
                or (jump_value is not None
                    and abs(jump_value) >= config.jump_threshold)
            )
            flags.loc[left, right] = int(should_flag)

            if i < j:
                top.append({
                    "left": left,
                    "right": right,
                    "current_52w": current_corr,
                    "prior_52w": prior_corr,
                    "delta_52w": delta_value,
                    "stress_minus_normal": stress_gap,
                    "max_rolling_26w_change": (
                        abs(jump_value) if jump_value is not None else None
                    ),
                    "jump_date": (
                        jump_date.loc[left, right]
                        if jump_date.loc[left, right] is not None
                        else None
                    ),
                    "change_flag": int(should_flag),
                    "samples": int(len(pair)),
                })

    top.sort(
        key=lambda item: max(
            abs(item["delta_52w"] or 0),
            abs(item["stress_minus_normal"] or 0),
            item["max_rolling_26w_change"] or 0,
        ),
        reverse=True,
    )
    return {
        "parameters": {
            "min_periods": config.min_periods,
            "current_window": config.current_window,
            "prior_window": config.prior_window,
            "jump_window": config.jump_window,
            "ewma_span": config.ewma_span,
            "change_threshold": config.change_threshold,
            "jump_threshold": config.jump_threshold,
        },
        "current_52w": current,
        "prior_52w": prior,
        "delta_52w": delta,
        "ewma_26w": ewma,
        "stress_minus_normal": stress_minus_normal,
        "max_rolling_26w_change": max_jump,
        "jump_date": jump_date,
        "change_flag": flags,
        "samples": samples,
        "top_changes": top[:20],
    }
