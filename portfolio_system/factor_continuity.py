"""Date continuity, duplicate and frequency checks for factor-return series.

Rows are expected in primary-series storage order (the engine queries by
``rowid``) so date ordering anomalies are detectable.  The checks never delete
or overwrite factor observations.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any, Iterable, Mapping

import pandas as pd

from .factor_quality_common import (
    QUALITY_RULE_VERSION,
    QUALITY_THRESHOLDS,
    REFERENCE_CALENDAR_RULE,
    QualityCheckResult,
    QualityThresholds,
    make_result,
)
from .time_availability import weekly_period_label


def _normalise_date(value: Any) -> pd.Timestamp | None:
    if value in (None, ""):
        return None
    try:
        parsed = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(parsed):
        return None
    return parsed.normalize()


def _iso(value: Any) -> str | None:
    parsed = _normalise_date(value)
    return parsed.strftime("%Y-%m-%d") if parsed is not None else None


def run_continuity_checks(
    factor_code: str,
    rows: Iterable[Mapping[str, Any]],
    reference_dates: Iterable[Any],
    *,
    trading_dates: Iterable[Any] | None = None,
    history_start: Any = None,
    as_of_date: Any = None,
    reference_series_id: str | None = None,
    thresholds: QualityThresholds = QUALITY_THRESHOLDS,
    rule_version: str = QUALITY_RULE_VERSION,
) -> list[QualityCheckResult]:
    """Return CON001..CON006 for one factor."""

    row_list = list(rows)
    reference = sorted(
        {
            parsed
            for value in reference_dates
            if (parsed := _normalise_date(value)) is not None
        }
    )
    reference_set = set(reference)
    reference_by_label: dict[str, pd.Timestamp] = {}
    for item in reference:
        reference_by_label[weekly_period_label(item)] = item
    reference_labels = sorted(reference_by_label)
    if trading_dates is None:
        trading_set = set(reference)
        trading_basis = "reference_weekly_dates_fallback"
    else:
        trading_set = {
            parsed
            for value in trading_dates
            if (parsed := _normalise_date(value)) is not None
        }
        trading_basis = "reference_daily_dates"
    context = {
        "reference_series_id": reference_series_id,
        "reference_calendar_rule": REFERENCE_CALENDAR_RULE,
        "history_start": _iso(history_start),
        "as_of_date": _iso(as_of_date),
    }
    if not row_list:
        return [
            make_result(
                factor_code,
                code,
                "CONTINUITY",
                "NOT_APPLICABLE",
                details={**context, "reason": "检查窗口内没有主因子观测"},
                rule_version=rule_version,
            )
            for code in (
                "CON001",
                "CON002",
                "CON003",
                "CON004",
                "CON005",
                "CON006",
            )
        ]

    dated_rows: list[dict[str, Any]] = []
    for position, row in enumerate(row_list):
        item = dict(row)
        item["_row_order"] = int(row.get("row_order", position))
        item["_observation_date"] = _normalise_date(
            row.get("observation_date")
        )
        item["_period_start"] = _normalise_date(row.get("period_start"))
        item["_period_end"] = _normalise_date(row.get("period_end"))
        item["_available_at"] = _normalise_date(row.get("available_at"))
        dated_rows.append(item)
    valid_rows = [
        item for item in dated_rows if item["_observation_date"] is not None
    ]
    invalid_date_rows = len(dated_rows) - len(valid_rows)

    grouped: dict[pd.Timestamp, list[dict[str, Any]]] = defaultdict(list)
    for item in valid_rows:
        grouped[item["_observation_date"]].append(item)
    duplicate_dates = sorted(
        date_value for date_value, items in grouped.items() if len(items) > 1
    )
    duplicate_details = [
        {
            "date": date_value.strftime("%Y-%m-%d"),
            "rows": len(grouped[date_value]),
            "values": [item.get("return_value") for item in grouped[date_value]],
            "distinct_values": sorted(
                {
                    float(item.get("return_value"))
                    for item in grouped[date_value]
                    if item.get("return_value") is not None
                }
            ),
        }
        for date_value in duplicate_dates
    ]
    conflict_dates = [
        date_value
        for date_value in duplicate_dates
        if len(
            {
                float(item.get("return_value"))
                for item in grouped[date_value]
                if item.get("return_value") is not None
            }
        )
        > 1
    ]
    results: list[QualityCheckResult] = []
    results.append(
        make_result(
            factor_code,
            "CON001",
            "CONTINUITY",
            "WARNING" if duplicate_dates else "PASS",
            actual_value=float(len(duplicate_dates)),
            expected_value=0.0,
            affected_count=len(duplicate_dates),
            affected_dates=[item.strftime("%Y-%m-%d") for item in duplicate_dates],
            details={**context, "duplicate_groups": duplicate_details},
            rule_version=rule_version,
        )
    )
    results.append(
        make_result(
            factor_code,
            "CON002",
            "CONTINUITY",
            "FAIL" if conflict_dates else "PASS",
            actual_value=float(len(conflict_dates)),
            expected_value=0.0,
            affected_count=len(conflict_dates),
            affected_dates=[item.strftime("%Y-%m-%d") for item in conflict_dates],
            details={
                **context,
                "conflict_groups": [
                    item
                    for item in duplicate_details
                    if len(item["distinct_values"]) > 1
                ],
            },
            rule_version=rule_version,
        )
    )

    order_failures: list[dict[str, Any]] = []
    previous_date: pd.Timestamp | None = None
    for item in dated_rows:
        if item["_observation_date"] is None:
            order_failures.append(
                {
                    "date": None,
                    "issue": "invalid_observation_date",
                }
            )
            continue
        if previous_date is not None and item["_observation_date"] < previous_date:
            order_failures.append(
                {
                    "date": item["_observation_date"].strftime("%Y-%m-%d"),
                    "previous_date": previous_date.strftime("%Y-%m-%d"),
                    "issue": "date_reversed_in_storage_order",
                }
            )
        previous_date = item["_observation_date"]
    for item in dated_rows:
        if item["_observation_date"] is None:
            continue
        start = item["_period_start"]
        end = item["_period_end"]
        if start is None or end is None:
            order_failures.append(
                {
                    "date": item["_observation_date"].strftime("%Y-%m-%d"),
                    "issue": "period_boundary_missing",
                }
            )
        elif start >= end:
            order_failures.append(
                {
                    "date": item["_observation_date"].strftime("%Y-%m-%d"),
                    "issue": "period_start_not_before_period_end",
                    "period_start": start.strftime("%Y-%m-%d"),
                    "period_end": end.strftime("%Y-%m-%d"),
                }
            )
        if end is not None and end != item["_observation_date"]:
            order_failures.append(
                {
                    "date": item["_observation_date"].strftime("%Y-%m-%d"),
                    "issue": "observation_date_not_period_end",
                    "period_end": end.strftime("%Y-%m-%d"),
                }
            )
    results.append(
        make_result(
            factor_code,
            "CON003",
            "CONTINUITY",
            "FAIL" if order_failures else "PASS",
            actual_value=float(len(order_failures)),
            expected_value=0.0,
            affected_count=len(order_failures),
            details={**context, "date_order_failures": order_failures},
            rule_version=rule_version,
        )
    )

    if not reference:
        for code in ("CON004", "CON005", "CON006"):
            results.append(
                make_result(
                    factor_code,
                    code,
                    "CONTINUITY",
                    "NOT_APPLICABLE",
                    details={
                        **context,
                        "reason": "缺少参考周收益日历，无法核对频率/交易日/范围",
                    },
                    rule_version=rule_version,
                )
            )
        return results

    frequency_failures: list[dict[str, Any]] = []
    seen_weeks: dict[str, list[str]] = defaultdict(list)
    for date_value in sorted(grouped):
        # Weekly periods are W-FRI labels; ISO calendar weeks are not the
        # factor frequency.  A Sunday period end belongs to the next W-FRI
        # week (e.g. make-up trading days around Chinese holidays).
        week_label = weekly_period_label(date_value)
        seen_weeks[week_label].append(
            date_value.strftime("%Y-%m-%d")
        )
    for week, dates in seen_weeks.items():
        if len(dates) > 1:
            frequency_failures.append(
                {
                    "issue": "multiple_observation_dates_in_week",
                    "week": week,
                    "dates": dates,
                }
            )
    for date_value, items in grouped.items():
        label = weekly_period_label(date_value)
        if label not in reference_by_label:
            frequency_failures.append(
                {
                    "issue": "observation_period_label_not_in_reference",
                    "observation_date": date_value.strftime("%Y-%m-%d"),
                    "period_label": label,
                }
            )
            continue
        label_index = reference_labels.index(label)
        expected_previous = (
            reference_by_label[reference_labels[label_index - 1]]
            if label_index > 0
            else None
        )
        if expected_previous is None:
            continue
        for item in items:
            start = item["_period_start"]
            if start != expected_previous:
                frequency_failures.append(
                    {
                        "issue": "period_start_mismatch_with_previous_reference_week",
                        "observation_date": date_value.strftime("%Y-%m-%d"),
                        "period_label": label,
                        "period_start": _iso(start),
                        "expected_period_start": expected_previous.strftime("%Y-%m-%d"),
                    }
                )
    results.append(
        make_result(
            factor_code,
            "CON004",
            "CONTINUITY",
            "FAIL" if frequency_failures else "PASS",
            actual_value=float(len(frequency_failures)),
            expected_value=0.0,
            affected_count=len(frequency_failures),
            details={
                **context,
                "frequency_failures": frequency_failures,
                "frequency": "weekly",
            },
            rule_version=rule_version,
        )
    )

    invalid_observation_dates = sorted(
        date_value for date_value in grouped if date_value not in trading_set
    )
    results.append(
        make_result(
            factor_code,
            "CON005",
            "CONTINUITY",
            "FAIL" if invalid_observation_dates else "PASS",
            actual_value=float(len(invalid_observation_dates)),
            expected_value=0.0,
            affected_count=len(invalid_observation_dates),
            affected_dates=[
                item.strftime("%Y-%m-%d")
                for item in invalid_observation_dates
            ],
            details={
                **context,
                "invalid_dates": [
                    item.strftime("%Y-%m-%d")
                    for item in invalid_observation_dates
                ],
                "trading_calendar_basis": trading_basis,
                "invalid_row_dates": invalid_date_rows,
            },
            rule_version=rule_version,
        )
    )

    range_failures: list[dict[str, Any]] = []
    history_ts = _normalise_date(history_start)
    as_of_ts = _normalise_date(as_of_date)
    max_reference = max(reference)
    for date_value in sorted(grouped):
        if history_ts is not None and date_value < history_ts:
            range_failures.append(
                {
                    "issue": "before_history_start",
                    "date": date_value.strftime("%Y-%m-%d"),
                }
            )
        if date_value > max_reference:
            range_failures.append(
                {
                    "issue": "after_reference_end",
                    "date": date_value.strftime("%Y-%m-%d"),
                }
            )
        if as_of_ts is not None and date_value > as_of_ts:
            range_failures.append(
                {
                    "issue": "after_as_of_date",
                    "date": date_value.strftime("%Y-%m-%d"),
                }
            )
    results.append(
        make_result(
            factor_code,
            "CON006",
            "CONTINUITY",
            "FAIL" if range_failures else "PASS",
            actual_value=float(len(range_failures)),
            expected_value=0.0,
            affected_count=len(range_failures),
            details={
                **context,
                "range_failures": range_failures,
                "reference_start": reference[0].strftime("%Y-%m-%d"),
                "reference_end": reference[-1].strftime("%Y-%m-%d"),
            },
            rule_version=rule_version,
        )
    )
    return results
