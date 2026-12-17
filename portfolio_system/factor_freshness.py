"""Data freshness and source-lag classification (Phase 2B-3B, module B3)."""

from __future__ import annotations

from typing import Any, Mapping

import pandas as pd

from .factor_quality_common import (
    QUALITY_RULE_VERSION,
    QUALITY_THRESHOLDS,
    QualityCheckResult,
    QualityThresholds,
    make_result,
)
from .factor_quality_governance import (
    classify_freshness_cause,
)
from .factor_quality_specs import factor_quality_spec
from .factor_reconstruction import load_governed_series
from .factor_source_reconciliation import latest_candidate_input_labels
from .time_availability import (
    latest_completed_weekly_period_end,
    weekly_period_label,
)


_CATEGORY = "FRESHNESS"


def _period_gap(later_label: Any, earlier_label: Any) -> int:
    if later_label is None or earlier_label is None:
        return 0
    later = pd.Timestamp(later_label)
    earlier = pd.Timestamp(earlier_label)
    if pd.isna(later) or pd.isna(earlier):
        return 0
    return max(0, int((later - earlier).days // 7))


def _expected_labels_between(
    after_label: Any,
    through_label: Any,
) -> list[str]:
    if after_label is None or through_label is None:
        return []
    after = pd.Timestamp(after_label)
    through = pd.Timestamp(through_label)
    result: list[str] = []
    current = after + pd.Timedelta(days=7)
    while current <= through:
        result.append(current.strftime("%Y-%m-%d"))
        current = current + pd.Timedelta(days=7)
    return result


def run_freshness_checks(
    conn: Any,
    factor_code: str,
    factor_row: Mapping[str, Any],
    rows: list[dict[str, Any]],
    reference_series_id: str,
    reference_weekly: pd.DataFrame,
    as_of_date: Any,
    *,
    benchmark_db: Any = None,
    thresholds: QualityThresholds = QUALITY_THRESHOLDS,
    rule_version: str = QUALITY_RULE_VERSION,
) -> list[QualityCheckResult]:
    """Return FRESH001: expected-period lag plus evidence-based cause."""
    frequency = str(factor_row["frequency"] or "").strip().lower()
    if frequency not in ("weekly", "w"):
        return [
            make_result(
                factor_code,
                "FRESH001",
                _CATEGORY,
                "NOT_APPLICABLE",
                details={
                    "frequency": factor_row["frequency"],
                    "as_of_date": pd.Timestamp(as_of_date).strftime("%Y-%m-%d"),
                    "reason": "Phase 2B-3B 只对周频因子计算预期观测周期滞后",
                },
                rule_version=rule_version,
            )
        ]
    if not rows:
        return [
            make_result(
                factor_code,
                "FRESH001",
                _CATEGORY,
                "NOT_APPLICABLE",
                details={
                    "frequency": frequency,
                    "as_of_date": pd.Timestamp(as_of_date).strftime("%Y-%m-%d"),
                    "reason": "检查窗口内没有主因子观测",
                },
                rule_version=rule_version,
            )
        ]

    as_of = pd.Timestamp(as_of_date).normalize()
    ordered = sorted(
        rows, key=lambda item: pd.Timestamp(item["observation_date"])
    )
    latest = ordered[-1]
    latest_observation = pd.Timestamp(latest["observation_date"]).normalize()
    latest_label = weekly_period_label(latest_observation)
    latest_available = max(
        (
            pd.Timestamp(item["available_at"]).normalize()
            for item in ordered
            if item.get("available_at")
        ),
        default=None,
    )
    natural_day_lag = max(0, int((as_of - latest_observation).days))
    expected_period_end = latest_completed_weekly_period_end(as_of)
    expected_label = weekly_period_label(expected_period_end)
    expected_periods_late = _period_gap(expected_label, latest_label)

    reference_labels = sorted(
        {
            str(value)
            for value in reference_weekly.get("period_label", [])
            if value is not None and not pd.isna(value)
        }
    )
    reference_latest_label = reference_labels[-1] if reference_labels else None
    reference_latest_date = None
    if not reference_weekly.empty:
        reference_latest_date = pd.Timestamp(
            reference_weekly["period_end"].max()
        ).strftime("%Y-%m-%d")

    input_latest: dict[str, dict[str, Any]] = {}
    limiting_inputs: list[str] = []
    limiting_label = None
    input_error = None
    spec = factor_quality_spec(factor_code)
    if spec is None:
        input_error = "缺少因子质量规格"
    else:
        for input_spec in spec.inputs:
            try:
                series = load_governed_series(
                    conn,
                    input_spec.series_id,
                    as_of_date=as_of,
                ).dropna()
                series = series.loc[
                    pd.to_datetime(series.index) <= expected_period_end
                ]
            except (LookupError, ValueError, TypeError) as exc:
                input_error = str(exc)
                continue
            if series.empty:
                input_error = f"输入序列没有可用观测: {input_spec.series_id}"
                continue
            latest_date = pd.Timestamp(series.index.max()).normalize()
            label = weekly_period_label(latest_date)
            input_latest[input_spec.series_id] = {
                "latest_observation_date": latest_date.strftime("%Y-%m-%d"),
                "latest_period_label": label,
                }
    if input_latest:
        labels = {
            item["latest_period_label"] for item in input_latest.values()
        }
        limiting_label = min(labels) if labels else None
        limiting_inputs = sorted(
            series_id
            for series_id, item in input_latest.items()
            if item["latest_period_label"] == limiting_label
        )
    factor_vs_input_gap = _period_gap(limiting_label, latest_label)
    input_vs_reference_gap = _period_gap(
        reference_latest_label, limiting_label
    )
    candidate_input_latest: dict[str, str] = {}
    if spec is not None:
        try:
            candidate_input_latest = latest_candidate_input_labels(
                spec, as_of, benchmark_db=benchmark_db
            )
        except Exception:
            candidate_input_latest = {}
    candidate_later_for_limiting = bool(
        limiting_inputs
        and all(
            candidate_input_latest.get(series_id) is not None
            and _period_gap(
                candidate_input_latest[series_id], limiting_label
            )
            > 0
            for series_id in limiting_inputs
        )
    )
    candidate_source_complete = bool(
        spec is not None
        and all(
            input_spec.series_id in candidate_input_latest
            for input_spec in spec.inputs
        )
    )
    current_period_incomplete = (
        weekly_period_label(as_of) != expected_label
    )
    freshness_cause_code, cause_confidence, evidence_completeness = (
        classify_freshness_cause(
            input_error=bool(input_error),
            expected_periods_late=expected_periods_late,
            current_period_incomplete=current_period_incomplete,
            factor_vs_input_gap=factor_vs_input_gap,
            candidate_later_for_limiting=candidate_later_for_limiting,
            candidate_source_complete=candidate_source_complete,
        )
    )
    if expected_periods_late == 0:
        classification = "FRESH"
    elif input_error:
        classification = "UNKNOWN"
    elif factor_vs_input_gap > 0:
        classification = "FACTOR_BUILD_LAG"
    elif input_vs_reference_gap > 0:
        classification = (
            "DATA_LAG" if candidate_later_for_limiting else "SOURCE_GAP"
        )
    else:
        classification = "DATA_LAG"

    if expected_periods_late > thresholds.freshness_weekly_fail:
        status = "FAIL"
    elif expected_periods_late > thresholds.freshness_weekly_warning:
        status = "WARNING"
    else:
        status = "PASS"
    expected_missing = _expected_labels_between(
        latest_label, expected_label
    )
    return [
        make_result(
            factor_code,
            "FRESH001",
            _CATEGORY,
            status,
            actual_value=float(expected_periods_late),
            expected_value=0.0,
            affected_count=len(expected_missing),
            affected_dates=expected_missing,
            details={
                "frequency": frequency,
                "as_of_date": as_of.strftime("%Y-%m-%d"),
                "latest_observation_date": latest_observation.strftime(
                    "%Y-%m-%d"
                ),
                "latest_available_at": (
                    latest_available.strftime("%Y-%m-%d")
                    if latest_available is not None
                    else None
                ),
                "latest_period_label": latest_label,
                "latest_completed_expected_period_label": expected_label,
                "natural_day_lag": natural_day_lag,
                "expected_periods_late": expected_periods_late,
                "reference_series_id": reference_series_id,
                "reference_latest_period_label": reference_latest_label,
                "reference_latest_observation_date": reference_latest_date,
                "input_latest": input_latest,
                "limiting_inputs": limiting_inputs,
                "limiting_input_latest_period_label": limiting_label,
                "factor_vs_limiting_input_periods": factor_vs_input_gap,
                "limiting_input_vs_reference_periods": input_vs_reference_gap,
                "candidate_input_latest": candidate_input_latest,
                "candidate_later_data_for_limiting_inputs": (
                    candidate_later_for_limiting
                ),
                "candidate_source_complete": candidate_source_complete,
                "current_period_incomplete": current_period_incomplete,
                "freshness_cause_code": freshness_cause_code,
                "cause_confidence": cause_confidence,
                "cause_evidence_completeness": evidence_completeness,
                "freshness_cause_evidence": {
                    "input_error": input_error,
                    "expected_periods_late": expected_periods_late,
                    "current_period_incomplete": current_period_incomplete,
                    "factor_vs_limiting_input_periods": factor_vs_input_gap,
                    "candidate_later_for_limiting": candidate_later_for_limiting,
                    "candidate_source_complete": candidate_source_complete,
                    "limiting_input_vs_reference_periods": input_vs_reference_gap,
                },
                "lag_classification": classification,
                "input_error": input_error,
                "thresholds": {
                    "weekly_warning_periods": thresholds.freshness_weekly_warning,
                    "weekly_fail_periods": thresholds.freshness_weekly_fail,
                },
                "note": (
                    "自然日滞后与预期 W-FRI 周期滞后分别报告；"
                    "原因分类使用因子、治理输入、参考日历和可选候选来源的"
                    "日期证据；候选来源只作参考。"
                ),
            },
            rule_version=rule_version,
        )
    ]
