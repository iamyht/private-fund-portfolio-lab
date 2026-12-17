"""Cross-source reconciliation checks (Phase 2B-3B, module B4).

The governed source is ``portfolio_system.market_series``.  The benchmark
database is treated only as a candidate reference source.  Its observations
are never used to rewrite factor series or govern formal factor inputs.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .factor_quality_common import (
    QUALITY_RULE_VERSION,
    QUALITY_THRESHOLDS,
    QualityCheckResult,
    QualityThresholds,
    make_result,
)
from .factor_quality_governance import (
    CROSS_SOURCE_DIFFERENCE_PRECEDENCE,
    classify_cross_source_difference,
)
from .factor_quality_specs import FactorQualitySpec, factor_quality_spec
from .factor_reconstruction import reconstruct_weekly_factor
from .factor_sources import FACTOR_SOURCES
from .time_availability import (
    latest_completed_weekly_period_end,
    optional_revision_as_of_clause,
    weekly_period_label,
)


_CATEGORY = "SOURCE_RECONCILIATION"
_CHECK_CODES = ("SRC001", "SRC002", "SRC003")


def _benchmark_path(explicit: Path | str | None) -> Path | None:
    if explicit is not None:
        return Path(explicit)
    for item in FACTOR_SOURCES:
        if item.get("source_id") == "benchmark_indices_db":
            return Path(item["location"])
    return None


def _connect_reference(path: Path) -> sqlite3.Connection | None:
    try:
        resolved = path.expanduser().resolve()
        if not resolved.is_file():
            return None
        conn = sqlite3.connect(
            resolved.as_uri() + "?mode=ro",
            uri=True,
            timeout=30,
        )
        conn.row_factory = sqlite3.Row
        return conn
    except (sqlite3.Error, OSError):
        return None


def latest_candidate_input_labels(
    spec: FactorQualitySpec,
    as_of_date: Any,
    *,
    benchmark_db: Path | str | None = None,
) -> dict[str, str]:
    """Return candidate-source latest W-FRI labels for a factor's inputs.

    This is reference evidence only.  It does not promote candidate data to a
    governed source or alter any factor series.
    """
    benchmark = _benchmark_path(benchmark_db)
    if benchmark is None:
        return {}
    reference_conn = _connect_reference(benchmark)
    if reference_conn is None:
        return {}
    as_of = pd.Timestamp(as_of_date).normalize()
    cutoff = latest_completed_weekly_period_end(as_of)
    result: dict[str, str] = {}
    try:
        for input_spec in spec.inputs:
            row = reference_conn.execute(
                """
                SELECT MAX(trade_date) AS latest_date
                FROM index_daily
                WHERE instrument_id=? AND close IS NOT NULL AND trade_date<=?
                """,
                (
                    input_spec.benchmark_instrument_id,
                    cutoff.strftime("%Y-%m-%d"),
                ),
            ).fetchone()
            if row is not None and row["latest_date"]:
                result[input_spec.series_id] = weekly_period_label(
                    pd.Timestamp(row["latest_date"])
                )
    finally:
        reference_conn.close()
    return result


def _na_results(
    factor_code: str,
    reason: str,
    *,
    rule_version: str,
    details: Mapping[str, Any] | None = None,
) -> list[QualityCheckResult]:
    return [
        make_result(
            factor_code,
            code,
            _CATEGORY,
            "NOT_APPLICABLE",
            details={
                **(details or {}),
                "comparison_type": "REFERENCE_COMPARISON",
                "reason": reason,
            },
            rule_version=rule_version,
        )
        for code in _CHECK_CODES
    ]


def _to_series(rows: list[Any]) -> pd.Series:
    if not rows:
        return pd.Series(dtype=float)
    dates = [pd.Timestamp(row[0]).normalize() for row in rows]
    values = [float(row[1]) for row in rows]
    return pd.Series(values, index=dates, dtype=float).sort_index()


def _compare_source_pair(
    governed: pd.Series,
    candidate: pd.Series,
    *,
    start_date: pd.Timestamp,
    end_date: pd.Timestamp,
    tolerance: float,
) -> dict[str, Any]:
    gov = governed.loc[
        (governed.index >= start_date) & (governed.index <= end_date)
    ]
    cand = candidate.loc[
        (candidate.index >= start_date) & (candidate.index <= end_date)
    ]
    common = sorted(set(gov.index) & set(cand.index))
    common_index = pd.DatetimeIndex(common)
    gov_common = gov.reindex(common_index)
    cand_common = cand.reindex(common_index)
    gov_returns = gov_common.pct_change(fill_method=None).dropna()
    cand_returns = cand_common.pct_change(fill_method=None).dropna()
    return_dates = gov_returns.index.intersection(cand_returns.index)
    close_mismatch_dates: list[str] = []
    close_diff: list[float] = []
    for date_value, left, right in zip(
        common_index, gov_common.values, cand_common.values
    ):
        difference = abs(float(left) - float(right))
        close_diff.append(difference)
        if not np.isclose(
            float(left), float(right), rtol=1e-10, atol=1e-12
        ):
            close_mismatch_dates.append(
                pd.Timestamp(date_value).strftime("%Y-%m-%d")
            )
    close_mismatches = len(close_mismatch_dates)
    return_mismatches = (
        int(
            sum(
                abs(gov_returns.loc[date] - cand_returns.loc[date])
                > tolerance
                for date in return_dates
            )
        )
        if len(return_dates)
        else 0
    )
    return_mismatch_dates = (
        [
            pd.Timestamp(date_value).strftime("%Y-%m-%d")
            for date_value in return_dates
            if abs(gov_returns.loc[date_value] - cand_returns.loc[date_value])
            > tolerance
        ]
        if len(return_dates)
        else []
    )
    max_abs_return_diff = (
        float(
            (
                gov_returns.loc[return_dates]
                - cand_returns.loc[return_dates]
            )
            .abs()
            .max()
        )
        if len(return_dates)
        else 0.0
    )
    if common:
        gov_cumulative = float(
            gov_common.iloc[-1] / gov_common.iloc[0] - 1.0
        )
        cand_cumulative = float(
            cand_common.iloc[-1] / cand_common.iloc[0] - 1.0
        )
    else:
        gov_cumulative = cand_cumulative = None
    return {
        "governed_count": int(len(gov)),
        "candidate_count": int(len(cand)),
        "common_dates": int(len(common)),
        "governed_missing_in_candidate": int(
            len(set(gov.index) - set(cand.index))
        ),
        "governed_missing_dates": [
            pd.Timestamp(date_value).strftime("%Y-%m-%d")
            for date_value in sorted(set(gov.index) - set(cand.index))
        ],
        "candidate_extra_dates": int(
            len(set(cand.index) - set(gov.index))
        ),
        "candidate_later_dates": (
            int((cand.index > gov.index.max()).sum())
            if len(gov)
            else 0
        ),
        "max_abs_close_difference": (
            float(max(close_diff)) if close_diff else None
        ),
        "close_mismatch_count": close_mismatches,
        "close_mismatch_dates": close_mismatch_dates,
        "return_mismatch_count": return_mismatches,
        "return_mismatch_dates": return_mismatch_dates,
        "max_abs_return_difference": max_abs_return_diff,
        "governed_cumulative_return": gov_cumulative,
        "candidate_cumulative_return": cand_cumulative,
        "cumulative_return_difference": (
            gov_cumulative - cand_cumulative
            if gov_cumulative is not None and cand_cumulative is not None
            else None
        ),
        "date_intersection_start": (
            common_index.min().strftime("%Y-%m-%d")
            if len(common_index)
            else None
        ),
        "date_intersection_end": (
            common_index.max().strftime("%Y-%m-%d")
            if len(common_index)
            else None
        ),
        "definition_relation": "SAME",
    }


def run_source_reconciliation_checks(
    conn: Any,
    factor_code: str,
    factor_row: Mapping[str, Any],
    rows: list[dict[str, Any]],
    as_of_date: Any,
    *,
    benchmark_db: Path | str | None = None,
    observation_end: Any = None,
    thresholds: QualityThresholds = QUALITY_THRESHOLDS,
    rule_version: str = QUALITY_RULE_VERSION,
) -> list[QualityCheckResult]:
    """Return SRC001..SRC003 for one factor."""
    spec = factor_quality_spec(factor_code)
    if spec is None:
        return _na_results(
            factor_code,
            "缺少跨来源一致性检查配置",
            rule_version=rule_version,
        )
    if not rows:
        return _na_results(
            factor_code,
            "检查窗口内没有主因子观测",
            rule_version=rule_version,
        )
    benchmark = _benchmark_path(benchmark_db)
    if benchmark is None:
        return _na_results(
            factor_code,
            "未配置参考基准指数数据库",
            rule_version=rule_version,
        )
    reference_conn = _connect_reference(benchmark)
    if reference_conn is None:
        return _na_results(
            factor_code,
            f"参考基准指数数据库不可读: {benchmark}",
            rule_version=rule_version,
        )
    as_of = pd.Timestamp(as_of_date).normalize()
    start_limit = min(
        pd.Timestamp(row.get("period_start") or row.get("observation_date"))
        for row in rows
    )
    end_limit = as_of
    if observation_end not in (None, ""):
        end_limit = min(end_limit, pd.Timestamp(observation_end).normalize())
    try:
        tables = {
            row[0]
            for row in reference_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        required_tables = {
            "index_instrument",
            "index_daily",
            "index_daily_raw",
        }
        if not required_tables.issubset(tables):
            return _na_results(
                factor_code,
                "参考基准指数数据库缺少所需表",
                rule_version=rule_version,
                details={"tables": sorted(tables & required_tables)},
            )
        source_bundle = _load_source_bundle(
            conn, reference_conn, spec, as_of
        )
        if source_bundle is None:
            return _na_results(
                factor_code,
                "参考基准指数数据库缺少因子输入序列",
                rule_version=rule_version,
            )
        src001 = _source_checks(
            factor_code,
            conn,
            reference_conn,
            spec,
            source_bundle,
            start_limit,
            end_limit,
            as_of,
            thresholds,
            rule_version,
        )
        src002 = _factor_source_checks(
            factor_code,
            rows,
            spec,
            source_bundle,
            reference_conn,
            as_of,
            thresholds,
            rule_version,
        )
        src003 = _revision_checks(
            factor_code,
            reference_conn,
            spec,
            source_bundle,
            as_of,
            rule_version,
        )
        return [src001, src002, src003]
    except (sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        return _na_results(
            factor_code,
            f"参考来源比较无法执行: {exc}",
            rule_version=rule_version,
        )
    finally:
        reference_conn.close()


def _load_source_bundle(
    governed_conn: Any,
    reference_conn: Any,
    spec: FactorQualitySpec,
    as_of: pd.Timestamp,
) -> dict[str, dict[str, Any]] | None:
    result: dict[str, dict[str, Any]] = {}
    for input_spec in spec.inputs:
        governed_catalog = governed_conn.execute(
            "SELECT * FROM market_series_catalog WHERE series_id=?",
            (input_spec.series_id,),
        ).fetchone()
        instrument = reference_conn.execute(
            "SELECT * FROM index_instrument WHERE instrument_id=?",
            (input_spec.benchmark_instrument_id,),
        ).fetchone()
        if governed_catalog is None or instrument is None:
            return None
        expected_code = input_spec.series_id.split("::", 1)[-1]
        definition_same = (
            instrument["canonical_code"] == expected_code
            and governed_catalog["return_type"]
            in input_spec.allowed_return_types
            and instrument["return_type"]
            in input_spec.allowed_return_types
            and governed_catalog["return_type"]
            == instrument["return_type"]
        )
        result[input_spec.series_id] = {
            "input_spec": input_spec,
            "governed_catalog": dict(governed_catalog),
            "candidate_instrument": dict(instrument),
            "definition_same": definition_same,
            "definition_relation": (
                "SAME" if definition_same else "DIFFERENT"
            ),
        }
    return result


def _source_checks(
    factor_code: str,
    governed_conn: Any,
    reference_conn: Any,
    spec: FactorQualitySpec,
    source_bundle: dict[str, dict[str, Any]],
    start_date: pd.Timestamp,
    end_date: pd.Timestamp,
    as_of_date: pd.Timestamp,
    thresholds: QualityThresholds,
    rule_version: str,
) -> QualityCheckResult:
    details_inputs: list[dict[str, Any]] = []
    definition_different = False
    warning_found = False
    affected_dates: set[str] = set()
    revision_clause, revision_params = optional_revision_as_of_clause(
        governed_conn, "market_series", as_of_date
    )
    for input_spec in spec.inputs:
        bundle = source_bundle[input_spec.series_id]
        definition_different = (
            definition_different or not bundle["definition_same"]
        )
        governed_rows = governed_conn.execute(
            f"""
            SELECT trade_date,close_value FROM market_series
            WHERE series_id=? AND close_value IS NOT NULL
              AND trade_date>=? AND trade_date<=?
              {revision_clause}
            ORDER BY trade_date
            """,
            (
                input_spec.series_id,
                start_date.strftime("%Y-%m-%d"),
                end_date.strftime("%Y-%m-%d"),
                *revision_params,
            ),
        ).fetchall()
        candidate_rows = reference_conn.execute(
            """
            SELECT trade_date,close FROM index_daily
            WHERE instrument_id=? AND close IS NOT NULL
              AND trade_date>=? AND trade_date<=?
            ORDER BY trade_date
            """,
            (
                input_spec.benchmark_instrument_id,
                start_date.strftime("%Y-%m-%d"),
                end_date.strftime("%Y-%m-%d"),
            ),
        ).fetchall()
        metrics = _compare_source_pair(
            _to_series(
                [(row["trade_date"], row["close_value"]) for row in governed_rows]
            ),
            _to_series(
                [(row["trade_date"], row["close"]) for row in candidate_rows]
            ),
            start_date=start_date,
            end_date=end_date,
            tolerance=thresholds.return_validation_tolerance,
        )
        metrics.update(
            {
                "series_id": input_spec.series_id,
                "benchmark_instrument_id": input_spec.benchmark_instrument_id,
                "definition_relation": bundle["definition_relation"],
                "governed_return_type": bundle["governed_catalog"][
                    "return_type"
                ],
                "candidate_return_type": bundle["candidate_instrument"][
                    "return_type"
                ],
                "governed_comparable_to_standard_tr": bundle[
                    "governed_catalog"
                ].get("comparable_to_standard_tr"),
            }
        )
        price_difference = bool(
            metrics["close_mismatch_count"] > 0
            or metrics["return_mismatch_count"] > 0
        )
        coverage_difference = bool(
            metrics["governed_missing_in_candidate"] > 0
        )
        if (
            not bundle["definition_same"]
            or price_difference
            or coverage_difference
        ):
            primary, related = classify_cross_source_difference(
                definition_mismatch=not bundle["definition_same"],
                price_mismatch=price_difference,
                period_boundary_mismatch=False,
                coverage_mismatch=coverage_difference,
            )
            metrics["difference_reason_code"] = primary
            metrics["related_difference_codes"] = list(related)
            metrics["difference_evidence"] = {
                "definition_relation": bundle["definition_relation"],
                "close_mismatch_count": metrics["close_mismatch_count"],
                "return_mismatch_count": metrics["return_mismatch_count"],
                "governed_missing_in_candidate": metrics[
                    "governed_missing_in_candidate"
                ],
                "candidate_extra_dates": metrics["candidate_extra_dates"],
            }
        else:
            metrics["difference_reason_code"] = None
            metrics["related_difference_codes"] = []
        details_inputs.append(metrics)
        if bundle["definition_same"] and (
            metrics["close_mismatch_count"] > 0
            or metrics["return_mismatch_count"] > 0
            or metrics["governed_missing_in_candidate"] > 0
        ):
            warning_found = True
        affected_dates.update(metrics["close_mismatch_dates"])
        affected_dates.update(metrics["return_mismatch_dates"])
        affected_dates.update(metrics["governed_missing_dates"])
    if definition_different:
        status = "NOT_APPLICABLE"
        message = (
            "参考来源与治理来源的收益口径/定义不一致，仅作 REFERENCE_COMPARISON，"
            "不判定为数据质量失败。"
        )
    elif warning_found:
        status = "WARNING"
        message = "参考来源与治理来源存在数值或日期交集差异，需核对定义及修订。"
    else:
        status = "PASS"
        message = "参考来源与治理来源在重叠日期上的原始指数一致。"
    overall_definition = any(
        item["definition_relation"] == "DIFFERENT"
        for item in details_inputs
    )
    overall_price = any(
        item["close_mismatch_count"] > 0
        or item["return_mismatch_count"] > 0
        for item in details_inputs
    )
    overall_coverage = any(
        item["governed_missing_in_candidate"] > 0
        for item in details_inputs
    )
    overall_primary = None
    overall_related: list[str] = []
    if overall_definition or overall_price or overall_coverage:
        overall_primary, related = classify_cross_source_difference(
            definition_mismatch=overall_definition,
            price_mismatch=overall_price,
            period_boundary_mismatch=False,
            coverage_mismatch=overall_coverage,
        )
        overall_related = list(related)
    details = {
        "comparison_type": "REFERENCE_COMPARISON",
        "reference_source": "benchmark_indices_db",
        "governed_source": "portfolio_system.market_series",
        "start_date": start_date.strftime("%Y-%m-%d"),
        "end_date": end_date.strftime("%Y-%m-%d"),
        "definition_status": (
            "DIFFERENT" if definition_different else "SAME"
        ),
        "inputs": details_inputs,
        "warning_found": warning_found,
        "difference_reason_code": overall_primary,
        "related_difference_codes": overall_related,
        "message": message,
    }
    corresponding_dates = sorted(affected_dates)
    return make_result(
        factor_code,
        "SRC001",
        _CATEGORY,
        status,
        actual_value=float(
            sum(
                item["close_mismatch_count"]
                + item["return_mismatch_count"]
                + item["governed_missing_in_candidate"]
                for item in details_inputs
            )
        ),
        expected_value=0.0,
        affected_count=len(corresponding_dates),
        affected_dates=corresponding_dates,
        details=details,
        rule_version=rule_version,
    )


def _candidate_daily_frame(
    reference_conn: Any,
    spec: FactorQualitySpec,
    as_of: pd.Timestamp,
) -> pd.DataFrame | None:
    frames: list[pd.Series] = []
    cutoff = latest_completed_weekly_period_end(as_of).strftime("%Y-%m-%d")
    for input_spec in spec.inputs:
        rows = reference_conn.execute(
            """
            SELECT trade_date,close FROM index_daily
            WHERE instrument_id=? AND close IS NOT NULL
              AND trade_date<=?
            ORDER BY trade_date
            """,
            (
                input_spec.benchmark_instrument_id,
                cutoff,
            ),
        ).fetchall()
        if not rows:
            return None
        series = _to_series([(row["trade_date"], row["close"]) for row in rows])
        series = series.rename(input_spec.series_id)
        frames.append(series)
    frame = pd.concat(frames, axis=1, join="inner").dropna(how="any")
    return frame if not frame.empty else None


def _factor_source_checks(
    factor_code: str,
    rows: list[dict[str, Any]],
    spec: FactorQualitySpec,
    source_bundle: dict[str, dict[str, Any]],
    reference_conn: Any,
    as_of: pd.Timestamp,
    thresholds: QualityThresholds,
    rule_version: str,
) -> QualityCheckResult:
    definitions_same = all(
        bundle["definition_same"] for bundle in source_bundle.values()
    )
    if not definitions_same:
        return make_result(
            factor_code,
            "SRC002",
            _CATEGORY,
            "NOT_APPLICABLE",
            details={
                "comparison_type": "REFERENCE_COMPARISON",
                "definition_status": "DIFFERENT",
                "difference_reason_code": "RETURN_DEFINITION_MISMATCH",
                "reason": (
                    "参考来源与治理来源定义不一致，不能用于判定因子数据错误"
                ),
            },
            rule_version=rule_version,
        )
    candidate_frame = _candidate_daily_frame(
        reference_conn, spec, as_of
    )
    if candidate_frame is None:
        return make_result(
            factor_code,
            "SRC002",
            _CATEGORY,
            "NOT_APPLICABLE",
            details={
                "comparison_type": "REFERENCE_COMPARISON",
                "reason": "参考来源缺少因子输入的重叠日线数据",
            },
            rule_version=rule_version,
        )
    reconstruction = reconstruct_weekly_factor(candidate_frame, spec)
    if reconstruction.returns.empty:
        return make_result(
            factor_code,
            "SRC002",
            _CATEGORY,
            "NOT_APPLICABLE",
            details={
                "comparison_type": "REFERENCE_COMPARISON",
                "reason": "参考来源无法重建周频因子收益",
            },
            rule_version=rule_version,
        )
    candidate_returns = reconstruction.returns
    candidate_labels = list(candidate_returns.index)
    label_positions = {
        label: position for position, label in enumerate(candidate_labels)
    }
    mismatches: list[dict[str, Any]] = []
    missing_coverage: list[dict[str, Any]] = []
    matched_labels: dict[str, tuple[float, float]] = {}
    latest_factor_label = max(
        (weekly_period_label(row["observation_date"]) for row in rows),
        default=None,
    )
    candidate_later_labels = [
        label
        for label in candidate_labels
        if latest_factor_label is not None and label > latest_factor_label
    ]
    for row in sorted(
        rows, key=lambda item: pd.Timestamp(item["observation_date"])
    ):
        label = weekly_period_label(row["observation_date"])
        position = label_positions.get(label)
        if position is None:
            missing_coverage.append(
                {
                    "observation_date": row.get("observation_date"),
                    "period_label": label,
                    "reason": "参考来源重建中没有该 W-FRI 周期",
                    "difference_reason_code": "SOURCE_COVERAGE_MISMATCH",
                }
            )
            continue
        stored = float(row["return_value"])
        recomputed = float(candidate_returns.iloc[position])
        difference = abs(stored - recomputed)
        if label not in matched_labels:
            matched_labels[label] = (stored, recomputed)
        if difference > thresholds.return_validation_tolerance:
            candidate_period_end = pd.Timestamp(
                reconstruction.period_end_dates.iloc[position]
            ).strftime("%Y-%m-%d")
            stored_period_end = str(row.get("period_end") or "")[:10]
            period_boundary_mismatch = (
                stored_period_end != candidate_period_end
            )
            coverage_mismatch = bool(candidate_later_labels)
            price_mismatch = (
                not period_boundary_mismatch and not coverage_mismatch
            )
            difference_reason, related_reasons = (
                classify_cross_source_difference(
                    definition_mismatch=False,
                    price_mismatch=price_mismatch,
                    period_boundary_mismatch=period_boundary_mismatch,
                    coverage_mismatch=coverage_mismatch,
                )
            )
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
            mismatches.append(
                {
                    "observation_date": row.get("observation_date"),
                    "period_label": label,
                    "period_end_date": candidate_period_end,
                    "period_start": row.get("period_start"),
                    "period_end": row.get("period_end"),
                    "stored_return": stored,
                    "candidate_source_return": recomputed,
                    "absolute_difference": difference,
                    "candidate_weekly_closes": weekly_closes,
                    "difference_reason_code": difference_reason,
                    "related_difference_codes": list(related_reasons),
                    "difference_evidence": {
                        "stored_period_end": stored_period_end or None,
                        "candidate_period_end": candidate_period_end,
                        "candidate_later_periods": candidate_later_labels,
                    },
                }
            )
    labels = sorted(matched_labels)
    if labels:
        stored_cumulative = float(
            np.prod(
                [1.0 + matched_labels[label][0] for label in labels]
            )
            - 1.0
        )
        candidate_cumulative = float(
            np.prod(
                [1.0 + matched_labels[label][1] for label in labels]
            )
            - 1.0
        )
    else:
        stored_cumulative = candidate_cumulative = None
    present_reason_codes: set[str] = set()
    for item in mismatches:
        if item.get("difference_reason_code"):
            present_reason_codes.add(item["difference_reason_code"])
        present_reason_codes.update(item.get("related_difference_codes", []))
    for item in missing_coverage:
        if item.get("difference_reason_code"):
            present_reason_codes.add(item["difference_reason_code"])
    primary_difference_reason = next(
        (
            code
            for code in CROSS_SOURCE_DIFFERENCE_PRECEDENCE
            if code in present_reason_codes
        ),
        None,
    )
    if not labels:
        status = "NOT_APPLICABLE"
        message = "因子序列与参考来源重建没有共同的 W-FRI 周期"
    elif mismatches or missing_coverage:
        status = "WARNING"
        message = "参考来源重建的因子收益与已存因子序列存在差异"
    else:
        status = "PASS"
        message = "参考来源重建的因子收益与已存因子序列在重叠周期一致"
    return make_result(
        factor_code,
        "SRC002",
        _CATEGORY,
        status,
        actual_value=float(len(mismatches) + len(missing_coverage)),
        expected_value=0.0,
        affected_count=len(mismatches) + len(missing_coverage),
        affected_dates=[
            str(item["observation_date"])
            for item in mismatches + missing_coverage
        ],
        details={
            "comparison_type": "REFERENCE_COMPARISON",
            "reference_source": "benchmark_indices_db",
            "definition_status": "SAME",
            "factor_sequence": factor_code,
            "stored_rows": len(rows),
            "candidate_reconstruction_periods": len(candidate_labels),
            "common_periods": len(labels),
            "latest_factor_period_label": latest_factor_label,
            "candidate_latest_period_label": (
                candidate_labels[-1] if candidate_labels else None
            ),
            "candidate_later_periods_after_factor_latest": candidate_later_labels,
            "difference_reason_code": primary_difference_reason,
            "difference_reason_codes": sorted(present_reason_codes),
            "missing_factor_labels_in_candidate": missing_coverage,
            "mismatches": mismatches,
            "stored_cumulative_return": stored_cumulative,
            "candidate_cumulative_return": candidate_cumulative,
            "cumulative_return_difference": (
                stored_cumulative - candidate_cumulative
                if stored_cumulative is not None
                and candidate_cumulative is not None
                else None
            ),
            "message": message,
        },
        rule_version=rule_version,
    )


def _revision_checks(
    factor_code: str,
    reference_conn: Any,
    spec: FactorQualitySpec,
    source_bundle: dict[str, dict[str, Any]],
    as_of: pd.Timestamp,
    rule_version: str,
) -> QualityCheckResult:
    details_inputs: list[dict[str, Any]] = []
    warning_found = False
    for input_spec in spec.inputs:
        instrument_id = input_spec.benchmark_instrument_id
        date_limit = as_of.strftime("%Y-%m-%d")
        raw_summary = reference_conn.execute(
            """
            SELECT COUNT(*) AS raw_rows,
                   COUNT(DISTINCT trade_date) AS raw_dates,
                   COUNT(DISTINCT source_id) AS raw_sources
            FROM index_daily_raw
            WHERE instrument_id=? AND close IS NOT NULL AND trade_date<=?
            """,
            (instrument_id, date_limit),
        ).fetchone()
        conflict_dates = reference_conn.execute(
            """
            SELECT COUNT(*) FROM (
              SELECT trade_date
              FROM index_daily_raw
              WHERE instrument_id=? AND close IS NOT NULL AND trade_date<=?
              GROUP BY trade_date
              HAVING COUNT(DISTINCT close) > 1
            )
            """,
            (instrument_id, date_limit),
        ).fetchone()[0]
        duplicate_dates = reference_conn.execute(
            """
            SELECT COUNT(*) FROM (
              SELECT trade_date
              FROM index_daily_raw
              WHERE instrument_id=? AND close IS NOT NULL AND trade_date<=?
              GROUP BY trade_date
              HAVING COUNT(*) > 1
            )
            """,
            (instrument_id, date_limit),
        ).fetchone()[0]
        raw_merged_difference_dates = reference_conn.execute(
            """
            SELECT COUNT(DISTINCT r.trade_date)
            FROM index_daily_raw r
            JOIN index_daily d
              ON d.instrument_id=r.instrument_id
             AND d.trade_date=r.trade_date
            WHERE r.instrument_id=? AND r.trade_date<=?
              AND r.close IS NOT NULL AND d.close IS NOT NULL
              AND ABS(r.close-d.close) > 1e-9
            """,
            (instrument_id, date_limit),
        ).fetchone()[0]
        raw_dates_missing_merged = reference_conn.execute(
            """
            SELECT COUNT(*)
            FROM index_daily_raw r
            LEFT JOIN index_daily d
              ON d.instrument_id=r.instrument_id
             AND d.trade_date=r.trade_date
            WHERE r.instrument_id=? AND r.trade_date<=?
              AND d.instrument_id IS NULL
            """,
            (instrument_id, date_limit),
        ).fetchone()[0]
        item = {
            "series_id": input_spec.series_id,
            "benchmark_instrument_id": instrument_id,
            "candidate_raw_rows": int(raw_summary["raw_rows"]),
            "candidate_raw_dates": int(raw_summary["raw_dates"]),
            "candidate_raw_sources": int(raw_summary["raw_sources"]),
            "duplicate_raw_dates": int(duplicate_dates),
            "conflicting_raw_dates": int(conflict_dates),
            "raw_vs_merged_difference_dates": int(
                raw_merged_difference_dates
            ),
            "raw_dates_missing_from_merged": int(
                raw_dates_missing_merged
            ),
        }
        price_suspect = bool(
            conflict_dates > 0 or raw_merged_difference_dates > 0
        )
        coverage_suspect = bool(raw_dates_missing_merged > 0)
        if price_suspect or coverage_suspect:
            primary, related = classify_cross_source_difference(
                definition_mismatch=False,
                price_mismatch=price_suspect,
                period_boundary_mismatch=False,
                coverage_mismatch=coverage_suspect,
            )
            item["difference_reason_code"] = primary
            item["related_difference_codes"] = list(related)
        details_inputs.append(item)
        if (
            conflict_dates > 0
            or raw_merged_difference_dates > 0
            or raw_dates_missing_merged > 0
        ):
            warning_found = True
    present_reason_codes: set[str] = set()
    for item in details_inputs:
        if item.get("difference_reason_code"):
            present_reason_codes.add(item["difference_reason_code"])
        present_reason_codes.update(item.get("related_difference_codes", []))
    primary_difference_reason = next(
        (
            code
            for code in CROSS_SOURCE_DIFFERENCE_PRECEDENCE
            if code in present_reason_codes
        ),
        None,
    )
    return make_result(
        factor_code,
        "SRC003",
        _CATEGORY,
        "WARNING" if warning_found else "PASS",
        actual_value=float(
            sum(
                item["conflicting_raw_dates"]
                + item["raw_vs_merged_difference_dates"]
                + item["raw_dates_missing_from_merged"]
                for item in details_inputs
            )
        ),
        expected_value=0.0,
        affected_count=sum(
            item["conflicting_raw_dates"]
            + item["raw_vs_merged_difference_dates"]
            + item["raw_dates_missing_from_merged"]
            for item in details_inputs
        ),
        details={
            "comparison_type": "REFERENCE_COMPARISON",
            "reference_source": "benchmark_indices_db",
            "scope": "candidate current raw observations vs candidate merged daily",
            "reference_source_has_raw_vintages": True,
            "governed_source_has_timestamped_vintages": False,
            "difference_reason_code": primary_difference_reason,
            "difference_reason_codes": sorted(present_reason_codes),
            "inputs": details_inputs,
            "message": (
                "参考库当前原始观测与合并日线一致，未发现同一日期冲突值"
                if not warning_found
                else "参考库当前原始观测与合并日线存在差异或冲突"
            ),
        },
        rule_version=rule_version,
    )
