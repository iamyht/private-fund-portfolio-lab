"""Independent return-formula verification (Phase 2B-3B, module B2)."""

from __future__ import annotations

import math
from typing import Any, Mapping

import pandas as pd

from .factor_quality_common import (
    QUALITY_RULE_VERSION,
    QUALITY_THRESHOLDS,
    QualityCheckResult,
    QualityThresholds,
    make_result,
)
from .factor_quality_specs import factor_quality_spec
from .factor_reconstruction import (
    load_governed_levels,
    reconstruct_weekly_factor,
)
from .time_availability import weekly_period_label


_CATEGORY = "RETURN_VALIDATION"
_CHECK_CODES = ("VAL001", "VAL002", "VAL003")


def _base_details(spec: Any) -> dict[str, Any]:
    return {
        "formula": spec.formula,
        "catalog_return_basis": spec.catalog_return_basis,
        "factor_return_type": spec.factor_return_type,
        "frequency": spec.frequency,
        "return_unit": spec.return_unit,
        "inputs": [
            {
                "series_id": item.series_id,
                "sign": item.sign,
                "allowed_return_types": list(item.allowed_return_types),
            }
            for item in spec.inputs
        ],
    }


def _na_results(
    factor_code: str,
    spec: Any,
    reason: str,
    *,
    rule_version: str,
    context: Mapping[str, Any] | None = None,
) -> list[QualityCheckResult]:
    return [
        make_result(
            factor_code,
            code,
            _CATEGORY,
            "NOT_APPLICABLE",
            details={
                **_base_details(spec),
                **(context or {}),
                "reason": reason,
            },
            rule_version=rule_version,
        )
        for code in _CHECK_CODES
    ]


def _fetch_input_metadata(
    conn: Any,
    spec: Any,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    metadata: dict[str, dict[str, Any]] = {}
    failures: list[dict[str, Any]] = []
    for input_spec in spec.inputs:
        row = conn.execute(
            "SELECT * FROM market_series_catalog WHERE series_id=?",
            (input_spec.series_id,),
        ).fetchone()
        if row is None:
            failures.append(
                {
                    "issue": "input_source_catalog_missing",
                    "series_id": input_spec.series_id,
                }
            )
            continue
        item = {
            "return_type": row["return_type"],
            "source": row["source"],
            "comparable_to_standard_tr": row["comparable_to_standard_tr"],
            "publish_date": row["publish_date"],
            "first_available_date": row["first_available_date"],
        }
        metadata[input_spec.series_id] = item
        if row["return_type"] not in input_spec.allowed_return_types:
            failures.append(
                {
                    "issue": "input_return_basis_mismatch",
                    "series_id": input_spec.series_id,
                    "expected_return_types": list(
                        input_spec.allowed_return_types
                    ),
                    "actual_return_type": row["return_type"],
                }
            )
    return metadata, failures


def _basis_details(
    factor_code: str,
    spec: Any,
    factor_row: Mapping[str, Any],
    rows: list[dict[str, Any]],
    conn: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    if factor_row["return_basis"] != spec.catalog_return_basis:
        failures.append(
            {
                "issue": "factor_catalog_return_basis_mismatch",
                "expected": spec.catalog_return_basis,
                "actual": factor_row["return_basis"],
            }
        )
    if factor_row["frequency"] != spec.frequency:
        failures.append(
            {
                "issue": "factor_catalog_frequency_mismatch",
                "expected": spec.frequency,
                "actual": factor_row["frequency"],
            }
        )
    if factor_row["formula"] != spec.formula:
        failures.append(
            {
                "issue": "factor_catalog_formula_mismatch",
                "expected_formula": spec.formula,
                "actual_formula": factor_row["formula"],
            }
        )
    if factor_row["source_db"] != "portfolio_system.market_series":
        failures.append(
            {
                "issue": "factor_catalog_source_db_mismatch",
                "expected": "portfolio_system.market_series",
                "actual": factor_row["source_db"],
            }
        )
    expected_source_id = "|".join(
        input_spec.series_id for input_spec in spec.inputs
    )
    for row in rows:
        issues = []
        if row.get("return_type") != spec.factor_return_type:
            issues.append(
                {
                    "issue": "factor_row_return_type_mismatch",
                    "expected": spec.factor_return_type,
                    "actual": row.get("return_type"),
                }
            )
        if row.get("frequency") != spec.frequency:
            issues.append(
                {
                    "issue": "factor_row_frequency_mismatch",
                    "expected": spec.frequency,
                    "actual": row.get("frequency"),
                }
            )
        if row.get("source") != "portfolio_system.market_series":
            issues.append(
                {
                    "issue": "factor_row_source_mismatch",
                    "expected": "portfolio_system.market_series",
                    "actual": row.get("source"),
                }
            )
        if row.get("source_series_id") != expected_source_id:
            issues.append(
                {
                    "issue": "factor_row_source_series_mismatch",
                    "expected": expected_source_id,
                    "actual": row.get("source_series_id"),
                }
            )
        if issues:
            failures.append(
                {
                    "observation_date": row.get("observation_date"),
                    "issues": issues,
                }
            )
        value = row.get("return_value")
        if value is None or not math.isfinite(float(value)):
            failures.append(
                {
                    "observation_date": row.get("observation_date"),
                    "issue": "non_finite_return_value",
                    "value": value,
                }
            )
    raw_metadata, raw_failures = _fetch_input_metadata(conn, spec)
    failures.extend(raw_failures)
    return failures, raw_metadata


def run_return_validation_checks(
    conn: Any,
    factor_code: str,
    rows: list[dict[str, Any]],
    factor_row: Mapping[str, Any],
    as_of_date: Any,
    *,
    thresholds: QualityThresholds = QUALITY_THRESHOLDS,
    rule_version: str = QUALITY_RULE_VERSION,
) -> list[QualityCheckResult]:
    """Return VAL001..VAL003 for one factor.

    Returns are independently rebuilt from raw governed closes and W-FRI
    aggregation.  The original factor-building functions are not called.
    """
    spec = factor_quality_spec(factor_code)
    if spec is None:
        return [
            make_result(
                factor_code,
                code,
                _CATEGORY,
                "NOT_APPLICABLE",
                details={"reason": "缺少独立收益率复核公式配置"},
                rule_version=rule_version,
            )
            for code in _CHECK_CODES
        ]
    if not rows:
        return _na_results(
            factor_code,
            spec,
            "检查窗口内没有主因子观测",
            rule_version=rule_version,
        )

    basis_failures, raw_metadata = _basis_details(
        factor_code, spec, factor_row, rows, conn
    )
    basis_result = make_result(
        factor_code,
        "VAL002",
        _CATEGORY,
        "FAIL" if basis_failures else "PASS",
        actual_value=float(len(basis_failures)),
        expected_value=0.0,
        affected_count=len(basis_failures),
        details={
            **_base_details(spec),
            "factor_catalog_return_basis": factor_row["return_basis"],
            "factor_catalog_frequency": factor_row["frequency"],
            "factor_catalog_formula": factor_row["formula"],
            "source_db": factor_row["source_db"],
            "input_metadata": raw_metadata,
            "failures": basis_failures,
            "adjustment_note": (
                "五个原始输入均为总收益口径；TR_WIND_EQUAL 是微盘股等权总收益口径，"
                "不可与标准 TR 视为同一加权方式。"
            ),
        },
        rule_version=rule_version,
    )

    try:
        levels = load_governed_levels(conn, spec, as_of_date=as_of_date)
        reconstruction = reconstruct_weekly_factor(levels, spec)
    except (LookupError, ValueError, TypeError) as exc:
        val001 = make_result(
            factor_code,
            "VAL001",
            _CATEGORY,
            "NOT_APPLICABLE",
            details={
                **_base_details(spec),
                "reason": f"原始数据不足，无法独立重算: {exc}",
            },
            rule_version=rule_version,
        )
        val003 = make_result(
            factor_code,
            "VAL003",
            _CATEGORY,
            "WARNING",
            actual_value=float(len(rows)),
            expected_value=0.0,
            affected_count=len(rows),
            affected_dates=[
                str(row.get("observation_date")) for row in rows
            ],
            details={
                **_base_details(spec),
                "reason": f"原始来源缺失，无法完成独立重算: {exc}",
            },
            rule_version=rule_version,
        )
        return [val001, basis_result, val003]

    if reconstruction.returns.empty:
        val001 = make_result(
            factor_code,
            "VAL001",
            _CATEGORY,
            "NOT_APPLICABLE",
            details={
                **_base_details(spec),
                "reason": "独立重建未得到可比较的周收益",
            },
            rule_version=rule_version,
        )
        val003 = make_result(
            factor_code,
            "VAL003",
            _CATEGORY,
            "WARNING",
            actual_value=float(len(rows)),
            expected_value=0.0,
            affected_count=len(rows),
            affected_dates=[
                str(row.get("observation_date")) for row in rows
            ],
            details={
                **_base_details(spec),
                "reason": "独立重建结果为空",
            },
            rule_version=rule_version,
        )
        return [val001, basis_result, val003]

    reconstructed = reconstruction.returns
    labels = reconstructed.index
    label_positions = {label: position for position, label in enumerate(labels)}
    mismatches: list[dict[str, Any]] = []
    missing_labels: list[dict[str, Any]] = []
    compared = 0
    for row in rows:
        label = weekly_period_label(row["observation_date"])
        if label not in label_positions:
            missing_labels.append(
                {
                    "observation_date": row.get("observation_date"),
                    "period_label": label,
                    "reason": "独立重建中没有对应 W-FRI 周期",
                }
            )
            continue
        position = label_positions[label]
        stored = float(row["return_value"])
        recomputed = float(reconstructed.iloc[position])
        difference = abs(stored - recomputed)
        compared += 1
        if difference > thresholds.return_validation_tolerance:
            weekly_closes = {
                key: (
                    float(value)
                    if value is not None and pd.notna(value)
                    else None
                )
                for key, value in reconstruction.weekly_levels.iloc[
                    position
                ].items()
            }
            previous_label = labels[position - 1] if position > 0 else None
            previous_closes = (
                {
                    key: (
                        float(value)
                        if value is not None and pd.notna(value)
                        else None
                    )
                    for key, value in reconstruction.weekly_levels.iloc[
                        position - 1
                    ].items()
                }
                if position > 0
                else {}
            )
            end_date = pd.Timestamp(
                reconstruction.period_end_dates.iloc[position]
            )
            mismatches.append(
                {
                    "observation_date": row.get("observation_date"),
                    "period_label": label,
                    "period_end_date": end_date.strftime("%Y-%m-%d"),
                    "period_start": row.get("period_start"),
                    "period_end": row.get("period_end"),
                    "stored_return": stored,
                    "recomputed_return": recomputed,
                    "absolute_difference": difference,
                    "previous_period_label": previous_label,
                    "weekly_closes": weekly_closes,
                    "previous_weekly_closes": previous_closes,
                }
            )
    val001 = make_result(
        factor_code,
        "VAL001",
        _CATEGORY,
        "FAIL" if mismatches else "PASS",
        actual_value=float(len(mismatches)),
        expected_value=0.0,
        affected_count=len(mismatches),
        affected_dates=[
            str(item["observation_date"]) for item in mismatches
        ],
        details={
            **_base_details(spec),
            "as_of_date": pd.Timestamp(as_of_date).strftime("%Y-%m-%d"),
            "tolerance": thresholds.return_validation_tolerance,
            "compared_rows": compared,
            "reconstructed_periods": int(len(reconstructed)),
            "mismatches": mismatches,
            "message": (
                "收益率与原始治理序列独立重算结果一致"
                if not mismatches
                else "收益率与原始治理序列独立重算结果存在差异"
            ),
        },
        rule_version=rule_version,
    )
    val003 = make_result(
        factor_code,
        "VAL003",
        _CATEGORY,
        "WARNING" if missing_labels else "PASS",
        actual_value=float(len(missing_labels)),
        expected_value=0.0,
        affected_count=len(missing_labels),
        affected_dates=[
            str(item["observation_date"]) for item in missing_labels
        ],
        details={
            **_base_details(spec),
            "compared_rows": compared,
            "row_count": len(rows),
            "missing_reconstruction_coverage": missing_labels,
        },
        rule_version=rule_version,
    )
    return [val001, basis_result, val003]
