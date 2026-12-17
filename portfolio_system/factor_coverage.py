"""Coverage and missing-period checks for factor-return series.

All checks are pure functions over observed and expected weekly period dates.
The engine supplies expected dates from a governed reference market series;
holiday-shortened weeks are therefore not misclassified as missing.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any, Iterable

import pandas as pd

from .factor_quality_common import (
    QUALITY_RULE_VERSION,
    QUALITY_THRESHOLDS,
    REFERENCE_CALENDAR_RULE,
    QualityCheckResult,
    QualityThresholds,
    make_result,
)


def _normalise_dates(values: Iterable[Any]) -> list[pd.Timestamp]:
    dates: set[pd.Timestamp] = set()
    for value in values:
        if value in (None, ""):
            continue
        parsed = pd.Timestamp(value)
        if pd.isna(parsed):
            continue
        dates.add(parsed.normalize())
    return sorted(dates)


def _period_coverage(
    expected: list[pd.Timestamp],
    observed: set[pd.Timestamp],
    *,
    by_quarter: bool = False,
) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "expected": 0,
            "observed": 0,
        }
    )
    for item in expected:
        if by_quarter:
            key = f"{item.year}-Q{(item.month - 1) // 3 + 1}"
        else:
            key = str(item.year)
        buckets[key]["expected"] += 1
        if item in observed:
            buckets[key]["observed"] += 1
    result: dict[str, dict[str, Any]] = {}
    for key in sorted(buckets):
        bucket = buckets[key]
        ratio = (
            bucket["observed"] / bucket["expected"]
            if bucket["expected"]
            else None
        )
        result[key] = {
            "expected": bucket["expected"],
            "observed": bucket["observed"],
            "coverage_ratio": ratio,
        }
    return result


def _missing_intervals(
    expected: list[pd.Timestamp],
    observed: set[pd.Timestamp],
) -> list[dict[str, Any]]:
    intervals: list[dict[str, Any]] = []
    current: list[pd.Timestamp] = []
    previous_missing = False
    for item in expected:
        if item in observed:
            previous_missing = False
            continue
        if not previous_missing:
            current = [item]
            intervals.append(
                {
                    "start": item.strftime("%Y-%m-%d"),
                    "end": item.strftime("%Y-%m-%d"),
                    "periods": current,
                }
            )
        else:
            current.append(item)
            intervals[-1]["end"] = item.strftime("%Y-%m-%d")
            intervals[-1]["periods"] = current
        previous_missing = True
    return intervals


def _coverage_status(
    ratio: float | None,
    thresholds: QualityThresholds,
) -> str:
    if ratio is None:
        return "NOT_APPLICABLE"
    if ratio >= thresholds.coverage_pass:
        return "PASS"
    if ratio >= thresholds.coverage_warning:
        return "WARNING"
    return "FAIL"


def _sample_status(
    count: int,
    thresholds: QualityThresholds,
) -> str:
    if count >= thresholds.sample_weeks_pass:
        return "PASS"
    if count >= thresholds.sample_weeks_warning:
        return "WARNING"
    return "FAIL"


def _as_iso(value: Any) -> str | None:
    if value in (None, ""):
        return None
    parsed = pd.Timestamp(value)
    if pd.isna(parsed):
        return None
    return parsed.strftime("%Y-%m-%d")


def run_coverage_checks(
    factor_code: str,
    observed_dates: Iterable[Any],
    expected_dates: Iterable[Any],
    *,
    reference_series_id: str | None = None,
    history_start: Any = None,
    thresholds: QualityThresholds = QUALITY_THRESHOLDS,
    rule_version: str = QUALITY_RULE_VERSION,
) -> list[QualityCheckResult]:
    """Return COV001..COV006 for one factor.

    ``expected_dates`` should be the reference-calendar weekly return dates
    inside the quality window.  Pre-start periods are not included by the
    engine, so a young factor is not penalised for not existing yet.
    """

    observed = _normalise_dates(observed_dates)
    expected = _normalise_dates(expected_dates)
    observed_set = set(observed)
    expected_set = set(expected)
    context = {
        "reference_series_id": reference_series_id,
        "reference_calendar_rule": REFERENCE_CALENDAR_RULE,
        "history_start": _as_iso(history_start),
        "thresholds": {
            "coverage_pass": thresholds.coverage_pass,
            "coverage_warning": thresholds.coverage_warning,
            "annual_coverage_pass": thresholds.annual_coverage_pass,
            "missing_periods_warning": thresholds.missing_periods_warning,
            "missing_periods_fail": thresholds.missing_periods_fail,
            "sample_weeks_pass": thresholds.sample_weeks_pass,
            "sample_weeks_warning": thresholds.sample_weeks_warning,
        },
    }
    if not expected:
        reason = "本次检查窗口内没有可用的参考周收益日历"
        results = [
            make_result(
                factor_code,
                code,
                "COVERAGE",
                "NOT_APPLICABLE",
                details={**context, "reason": reason},
                rule_version=rule_version,
            )
            for code in (
                "COV001",
                "COV002",
                "COV003",
                "COV004",
                "COV005",
                "COV006",
            )
        ]
        if observed:
            # A series without a reference calendar is still a data-quality
            # problem, so the reference-coverage rule is not silently passed.
            results[5] = make_result(
                factor_code,
                "COV006",
                "COVERAGE",
                "FAIL",
                actual_value=None,
                expected_value=0.0,
                affected_count=len(observed),
                affected_dates=[item.strftime("%Y-%m-%d") for item in observed],
                details={
                    **context,
                    "reason": "存在因子观测但缺少参考日历，无法核对数据源覆盖范围",
                },
                rule_version=rule_version,
            )
        return results

    missing = sorted(expected_set - observed_set)
    extra = sorted(observed_set - expected_set)
    expected_count = len(expected)
    observed_expected = len(expected_set & observed_set)
    coverage_ratio = observed_expected / expected_count if expected_count else None
    first_observed = observed[0] if observed else None
    last_observed = observed[-1] if observed else None
    common = {
        **context,
        "observation_start": _as_iso(first_observed),
        "observation_end": _as_iso(last_observed),
        "expected_start": _as_iso(expected[0]),
        "expected_end": _as_iso(expected[-1]),
        "expected_observations": expected_count,
        "observed_expected_observations": observed_expected,
        "extra_observations": len(extra),
    }

    results: list[QualityCheckResult] = []
    results.append(
        make_result(
            factor_code,
            "COV001",
            "COVERAGE",
            _coverage_status(coverage_ratio, thresholds),
            actual_value=coverage_ratio,
            expected_value=thresholds.coverage_pass,
            affected_count=len(missing),
            affected_dates=[item.strftime("%Y-%m-%d") for item in missing],
            details={**common, "missing_observations": len(missing)},
            rule_version=rule_version,
        )
    )

    annual = _period_coverage(expected, observed_set)
    quarterly = _period_coverage(expected, observed_set, by_quarter=True)
    annual_below = [
        key
        for key, item in annual.items()
        if item["coverage_ratio"] is not None
        and item["coverage_ratio"] < thresholds.annual_coverage_pass
    ]
    min_annual = min(
        (
            item["coverage_ratio"]
            for item in annual.values()
            if item["coverage_ratio"] is not None
        ),
        default=None,
    )
    annual_status = "WARNING" if annual_below else "PASS"
    results.append(
        make_result(
            factor_code,
            "COV002",
            "COVERAGE",
            annual_status,
            actual_value=min_annual,
            expected_value=thresholds.annual_coverage_pass,
            affected_count=len(annual_below),
            affected_dates=annual_below,
            details={
                **common,
                "annual_coverage": annual,
                "quarter_coverage": quarterly,
                "years_below_threshold": annual_below,
            },
            rule_version=rule_version,
        )
    )

    intervals = _missing_intervals(expected, observed_set)
    max_missing_run = max(
        (len(item["periods"]) for item in intervals), default=0
    )
    if max_missing_run > thresholds.missing_periods_fail:
        missing_status = "FAIL"
    elif max_missing_run > thresholds.missing_periods_warning:
        missing_status = "WARNING"
    else:
        missing_status = "PASS"
    results.append(
        make_result(
            factor_code,
            "COV003",
            "COVERAGE",
            missing_status,
            actual_value=float(max_missing_run),
            expected_value=float(thresholds.missing_periods_warning),
            affected_count=len(missing),
            affected_dates=[item.strftime("%Y-%m-%d") for item in missing],
            details={
                **common,
                "missing_intervals": [
                    {
                        "start": item["start"],
                        "end": item["end"],
                        "periods": len(item["periods"]),
                    }
                    for item in intervals
                ],
                "max_consecutive_missing_periods": max_missing_run,
            },
            rule_version=rule_version,
        )
    )

    sample_status = _sample_status(len(observed), thresholds)
    results.append(
        make_result(
            factor_code,
            "COV004",
            "COVERAGE",
            sample_status,
            actual_value=float(len(observed)),
            expected_value=float(thresholds.sample_weeks_pass),
            affected_count=0 if sample_status == "PASS" else len(observed),
            details={
                **common,
                "history_length_weeks": len(observed),
                "sample_weeks_pass": thresholds.sample_weeks_pass,
                "sample_weeks_warning": thresholds.sample_weeks_warning,
                "note": "历史长度不足与覆盖率不足分别报告；本项不因代理因子样本较短而自动判失败。",
            },
            rule_version=rule_version,
        )
    )

    start_failures: list[str] = []
    if not observed:
        start_failures.append("no_observations")
    else:
        history_ts = pd.Timestamp(history_start) if history_start else None
        if history_ts is not None and first_observed < history_ts:
            start_failures.append("observation_before_history_start")
        if last_observed > expected[-1]:
            start_failures.append("observation_after_reference_end")
        if first_observed > expected[-1]:
            start_failures.append("observation_after_reference_end")
    results.append(
        make_result(
            factor_code,
            "COV005",
            "COVERAGE",
            "FAIL" if start_failures else "PASS",
            affected_count=len(start_failures),
            details={
                **common,
                "failures": start_failures,
                "first_observation": _as_iso(first_observed),
                "last_observation": _as_iso(last_observed),
            },
            rule_version=rule_version,
        )
    )

    trailing_expected = [
        item for item in expected if last_observed is None or item > last_observed
    ]
    if trailing_expected:
        source_status = "WARNING"
    else:
        source_status = "PASS"
    results.append(
        make_result(
            factor_code,
            "COV006",
            "COVERAGE",
            source_status,
            actual_value=float(len(trailing_expected)),
            expected_value=float(thresholds.source_trailing_warning),
            affected_count=len(trailing_expected),
            affected_dates=[
                item.strftime("%Y-%m-%d") for item in trailing_expected
            ],
            details={
                **common,
                "reference_end": _as_iso(expected[-1]),
                "trailing_missing_periods": len(trailing_expected),
            },
            rule_version=rule_version,
        )
    )
    return results
