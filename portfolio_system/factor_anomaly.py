"""Anomaly detection for factor returns (Phase 2B-3B, module B1).

All detectors are descriptive audit checks.  They never modify or delete
factor observations.  Rolling windows use only observations up to the row
being evaluated; no future returns are used.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

import numpy as np
import pandas as pd

from .factor_quality_common import (
    QUALITY_RULE_VERSION,
    QUALITY_THRESHOLDS,
    QualityCheckResult,
    QualityThresholds,
    make_result,
)


_CATEGORY = "ANOMALY"
_CHECK_CODES = ("ANOM001", "ANOM002", "ANOM003")
RawEvidenceLookup = Callable[[Mapping[str, Any]], list[dict[str, Any]]]


def _sorted_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda item: (
            pd.Timestamp(item["observation_date"]),
            int(item.get("row_order") or 0),
        ),
    )


def _evidence(
    row: Mapping[str, Any],
    lookup: RawEvidenceLookup | None,
) -> Any:
    if lookup is None:
        return None
    try:
        return lookup(row)
    except Exception as exc:  # evidence must not turn a check into a crash
        return {"error": str(exc)}


def _anomaly_item(
    row: Mapping[str, Any],
    *,
    value: float,
    metric: str,
    metric_value: float,
    candidate_error: bool,
    lookup: RawEvidenceLookup | None,
    tolerance: float,
) -> dict[str, Any]:
    evidence = _evidence(row, lookup)
    preliminary_classification = "UNCLASSIFIED"
    arithmetic_consistency: bool | None = None
    if isinstance(evidence, list) and evidence:
        closes_available = all(
            item.get("close_start") is not None
            and item.get("close_end") is not None
            for item in evidence
        )
        if closes_available:
            recomputed = 0.0
            for item in evidence:
                start = float(item["close_start"])
                end = float(item["close_end"])
                recomputed += float(item["sign"]) * (end / start - 1.0)
            arithmetic_consistency = (
                abs(recomputed - value) <= tolerance
            )
            preliminary_classification = (
                "EXTREME_MOVE_CANDIDATE"
                if arithmetic_consistency
                else "FACTOR_ARITHMETIC_ERROR_CANDIDATE"
            )
    elif isinstance(evidence, dict) and evidence.get("error"):
        preliminary_classification = "UNCLASSIFIED_EVIDENCE_ERROR"
    return {
        "observation_date": str(row.get("observation_date")),
        "period_label": row.get("period_label")
        or str(row.get("observation_date")),
        "return_value": value,
        "metric": metric,
        "metric_value": metric_value,
        "candidate_severity": "ERROR" if candidate_error else "WARNING",
        "preliminary_classification": preliminary_classification,
        "boundary_arithmetic_consistent": arithmetic_consistency,
        "source_series_id": row.get("source_series_id"),
        "raw_evidence": evidence,
        "classification_note": (
            "边界价格算术一致只能排除因子公式算错，不能单独证明不是源数据错误；"
            "还需结合跨来源核对。"
        ),
    }


def run_anomaly_checks(
    factor_code: str,
    rows: list[dict[str, Any]],
    *,
    thresholds: QualityThresholds = QUALITY_THRESHOLDS,
    rule_version: str = QUALITY_RULE_VERSION,
    raw_evidence: RawEvidenceLookup | None = None,
) -> list[QualityCheckResult]:
    """Return ANOM001..ANOM003 for one factor."""
    if not rows:
        return [
            make_result(
                factor_code,
                code,
                _CATEGORY,
                "NOT_APPLICABLE",
                details={"reason": "检查窗口内没有主因子观测"},
                rule_version=rule_version,
            )
            for code in _CHECK_CODES
        ]
    ordered = _sorted_rows(rows)

    # ANOM001: fixed absolute single-period return thresholds.
    fixed_anomalies: list[dict[str, Any]] = []
    for row in ordered:
        value = float(row["return_value"])
        absolute = abs(value)
        if absolute > thresholds.fixed_return_warning:
            fixed_anomalies.append(
                _anomaly_item(
                    row,
                    value=value,
                    metric="absolute_single_period_return",
                    metric_value=absolute,
                    candidate_error=(
                        absolute > thresholds.fixed_return_candidate_error
                    ),
                    lookup=raw_evidence,
                    tolerance=thresholds.return_validation_tolerance,
                )
            )
    fixed_result = make_result(
        factor_code,
        "ANOM001",
        _CATEGORY,
        "WARNING" if fixed_anomalies else "PASS",
        actual_value=float(len(fixed_anomalies)),
        expected_value=0.0,
        affected_count=len(fixed_anomalies),
        affected_dates=[
            item["observation_date"] for item in fixed_anomalies
        ],
        details={
            "method": "fixed_absolute_return_threshold",
            "warning_threshold": thresholds.fixed_return_warning,
            "error_candidate_threshold": (
                thresholds.fixed_return_candidate_error
            ),
            "candidate_error_count": sum(
                1
                for item in fixed_anomalies
                if item["candidate_severity"] == "ERROR"
            ),
            "candidate_anomalies": fixed_anomalies,
            "note": (
                "仅产生待核验异常，不删除、不修正；需结合原始观测和"
                "市场环境人工判断。"
            ),
        },
        rule_version=rule_version,
    )

    # ANOM002: robust rolling MAD, using strictly prior observations.
    returns = [float(row["return_value"]) for row in ordered]
    mad_anomalies: list[dict[str, Any]] = []
    mad_zero_dates: list[str] = []
    insufficient_history = 0
    mad_evaluated = 0
    for index, row in enumerate(ordered):
        window = returns[
            max(0, index - thresholds.mad_window) : index
        ]
        if len(window) < thresholds.mad_min_periods:
            insufficient_history += 1
            continue
        median = float(np.median(window))
        mad = float(np.median(np.abs(np.asarray(window) - median)))
        if mad <= thresholds.mad_zero_tolerance:
            mad_zero_dates.append(str(row.get("observation_date")))
            continue
        z_score = 0.6745 * (returns[index] - median) / mad
        mad_evaluated += 1
        if abs(z_score) > thresholds.mad_z_warning:
            mad_anomalies.append(
                _anomaly_item(
                    row,
                    value=returns[index],
                    metric="rolling_robust_z",
                    metric_value=float(z_score),
                    candidate_error=(
                        abs(z_score) > thresholds.mad_z_candidate_error
                    ),
                    lookup=raw_evidence,
                    tolerance=thresholds.return_validation_tolerance,
                )
            )
    if mad_evaluated == 0:
        mad_result = make_result(
            factor_code,
            "ANOM002",
            _CATEGORY,
            "NOT_APPLICABLE",
            details={
                "method": "rolling_robust_mad_z",
                "window": thresholds.mad_window,
                "min_periods": thresholds.mad_min_periods,
                "mad_zero_tolerance": thresholds.mad_zero_tolerance,
                "window_position": "strictly_prior",
                "reason": "历史窗口不足或 MAD 为零，无充分证据计算稳健 Z",
                "insufficient_history_count": insufficient_history,
                "mad_zero_count": len(mad_zero_dates),
                "mad_zero_dates": mad_zero_dates[:20],
                "no_future_data": True,
            },
            rule_version=rule_version,
        )
    else:
        mad_result = make_result(
            factor_code,
            "ANOM002",
            _CATEGORY,
            "WARNING" if mad_anomalies else "PASS",
            actual_value=float(len(mad_anomalies)),
            expected_value=0.0,
            affected_count=len(mad_anomalies),
            affected_dates=[
                item["observation_date"] for item in mad_anomalies
            ],
            details={
                "method": "rolling_robust_mad_z",
                "window": thresholds.mad_window,
                "min_periods": thresholds.mad_min_periods,
                "mad_zero_tolerance": thresholds.mad_zero_tolerance,
                "window_position": "strictly_prior",
                "warning_threshold": thresholds.mad_z_warning,
                "error_candidate_threshold": (
                    thresholds.mad_z_candidate_error
                ),
                "evaluated_count": mad_evaluated,
                "insufficient_history_count": insufficient_history,
                "mad_zero_count": len(mad_zero_dates),
                "mad_zero_dates": mad_zero_dates[:20],
                "candidate_error_count": sum(
                    1
                    for item in mad_anomalies
                    if item["candidate_severity"] == "ERROR"
                ),
                "candidate_anomalies": mad_anomalies,
                "no_future_data": True,
            },
            rule_version=rule_version,
        )

    # ANOM003: short-window volatility versus long-window volatility.
    vol_anomalies: list[dict[str, Any]] = []
    vol_zero_count = 0
    vol_evaluated = 0
    for index, row in enumerate(ordered):
        if index + 1 < thresholds.vol_long_window:
            continue
        short = np.asarray(
            returns[index + 1 - thresholds.vol_short_window : index + 1],
            dtype=float,
        )
        long = np.asarray(
            returns[index + 1 - thresholds.vol_long_window : index + 1],
            dtype=float,
        )
        long_std = float(np.std(long, ddof=1))
        if long_std <= thresholds.vol_zero_tolerance:
            vol_zero_count += 1
            continue
        short_std = float(np.std(short, ddof=1))
        ratio = short_std / long_std
        vol_evaluated += 1
        if ratio > thresholds.vol_ratio_warning:
            vol_anomalies.append(
                _anomaly_item(
                    row,
                    value=returns[index],
                    metric="short_long_volatility_ratio",
                    metric_value=ratio,
                    candidate_error=(
                        ratio > thresholds.vol_ratio_candidate_error
                    ),
                    lookup=raw_evidence,
                    tolerance=thresholds.return_validation_tolerance,
                )
            )
    if vol_evaluated == 0:
        vol_result = make_result(
            factor_code,
            "ANOM003",
            _CATEGORY,
            "NOT_APPLICABLE",
            details={
                "method": "short_long_volatility_ratio",
                "short_window": thresholds.vol_short_window,
                "long_window": thresholds.vol_long_window,
                "zero_volatility_tolerance": thresholds.vol_zero_tolerance,
                "window_position": "ends_at_observation",
                "reason": "历史窗口不足或长期波动为零，无法计算波动率突变",
                "zero_long_volatility_count": vol_zero_count,
                "no_future_data": True,
            },
            rule_version=rule_version,
        )
    else:
        vol_result = make_result(
            factor_code,
            "ANOM003",
            _CATEGORY,
            "WARNING" if vol_anomalies else "PASS",
            actual_value=float(len(vol_anomalies)),
            expected_value=0.0,
            affected_count=len(vol_anomalies),
            affected_dates=[
                item["observation_date"] for item in vol_anomalies
            ],
            details={
                "method": "short_long_volatility_ratio",
                "short_window": thresholds.vol_short_window,
                "long_window": thresholds.vol_long_window,
                "zero_volatility_tolerance": thresholds.vol_zero_tolerance,
                "window_position": "ends_at_observation",
                "warning_threshold": thresholds.vol_ratio_warning,
                "error_candidate_threshold": (
                    thresholds.vol_ratio_candidate_error
                ),
                "evaluated_count": vol_evaluated,
                "zero_long_volatility_count": vol_zero_count,
                "candidate_error_count": sum(
                    1
                    for item in vol_anomalies
                    if item["candidate_severity"] == "ERROR"
                ),
                "candidate_anomalies": vol_anomalies,
                "no_future_data": True,
            },
            rule_version=rule_version,
        )
    return [fixed_result, mad_result, vol_result]
