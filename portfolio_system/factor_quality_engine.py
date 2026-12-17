"""Phase 2B-3A/3B/3C-1 factor quality-check engine and audit persistence.

This module only reads factor data and writes quality-audit tables.  It does
not modify ``factor_return_series``, does not update factor_catalog quality
status (Phase 2B-3C), and does not perform any regression.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from .factor_anomaly import run_anomaly_checks
from .factor_asof import run_as_of_checks
from .factor_continuity import run_continuity_checks
from .factor_coverage import run_coverage_checks
from .factor_freshness import run_freshness_checks
from .factor_quality_common import (
    QUALITY_CHECK_TYPES,
    QUALITY_RULE_VERSION,
    QUALITY_THRESHOLDS,
    REFERENCE_CALENDAR_BY_FACTOR,
    QualityCheckResult,
    QualityThresholds,
)
from .factor_quality_governance import INSUFFICIENT_ASOF_EVIDENCE
from .factor_quality_specs import factor_quality_spec
from .factor_reconstruction import raw_boundary_evidence
from .factor_return_validation import run_return_validation_checks
from .factor_source_reconciliation import run_source_reconciliation_checks
from .integrate import OUT_DB
from .migrations import ensure_schema
from .time_availability import (
    market_series_observations,
    normalize_as_of_date,
    optional_revision_as_of_clause,
    weekly_period_label,
    weekly_period_labels,
    weekly_return_frame,
)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _today() -> pd.Timestamp:
    return pd.Timestamp.now().normalize()


def _connect(
    db: Path = OUT_DB,
    *,
    readonly: bool = False,
) -> sqlite3.Connection:
    path = Path(db).resolve()
    mode = "ro" if readonly else "rwc"
    conn = sqlite3.connect(
        path.as_uri() + f"?mode={mode}",
        uri=True,
        timeout=90,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=90000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _parse_date(value: Any, label: str) -> pd.Timestamp | None:
    if value in (None, ""):
        return None
    try:
        parsed = normalize_as_of_date(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 日期无效: {value}") from exc
    if parsed is None:
        raise ValueError(f"{label} 日期无效: {value}")
    return parsed


def _factor_codes(value: Any) -> list[str]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        raw = value.split(",")
    else:
        raw = list(value)
    return list(
        dict.fromkeys(
            text for text in (str(item).strip().upper() for item in raw) if text
        )
    )


def _generated_factor_codes(conn: sqlite3.Connection) -> list[str]:
    placeholders = ",".join("?" for _ in REFERENCE_CALENDAR_BY_FACTOR)
    return [
        str(row["factor_code"])
        for row in conn.execute(
            f"""
            SELECT factor_code
            FROM factor_catalog
            WHERE series_status IN ('GENERATED','VERIFIED')
              AND factor_code IN ({placeholders})
            ORDER BY factor_code
            """,
            tuple(REFERENCE_CALENDAR_BY_FACTOR),
        )
    ]


def _resolve_build_run_id(
    conn: sqlite3.Connection,
    factor_codes: list[str],
) -> int | None:
    wanted = set(factor_codes)
    rows = conn.execute(
        """
        SELECT run_id,factor_codes_json
        FROM factor_data_runs
        WHERE run_type='BUILD_FACTOR_SERIES'
        ORDER BY run_id DESC
        """
    ).fetchall()
    for row in rows:
        try:
            covered = set(json.loads(row["factor_codes_json"] or "[]"))
        except (TypeError, ValueError):
            continue
        if wanted.issubset(covered):
            return int(row["run_id"])
    return None


def _load_factor_rows(
    conn: sqlite3.Connection,
    factor_code: str,
    as_of_date: pd.Timestamp,
    observation_start: pd.Timestamp | None,
    observation_end: pd.Timestamp | None,
) -> list[dict[str, Any]]:
    revision_clause, revision_params = optional_revision_as_of_clause(
        conn, "factor_return_series", as_of_date
    )
    revision_select = ", revision_at" if revision_clause else ""
    rows = conn.execute(
        f"""
        SELECT rowid AS row_order, factor_code, observation_date,
               period_start, period_end, available_at, ingested_at,
               return_value{revision_select},
               return_type, frequency, source, source_series_id,
               construction_version, quality_flag, confidence, is_primary
        FROM factor_return_series
        WHERE factor_code=? AND is_primary=1
          AND observation_date<=?
          AND substr(available_at,1,10)<=?
          {revision_clause}
        ORDER BY rowid
        """,
        (
            factor_code,
            as_of_date.strftime("%Y-%m-%d"),
            as_of_date.strftime("%Y-%m-%d"),
            *revision_params,
        ),
    ).fetchall()
    payload = [dict(row) for row in rows]
    if observation_start is not None:
        payload = [
            item
            for item in payload
            if pd.Timestamp(item["observation_date"]) >= observation_start
        ]
    if observation_end is not None:
        payload = [
            item
            for item in payload
            if pd.Timestamp(item["observation_date"]) <= observation_end
        ]
    for item in payload:
        item["period_label"] = weekly_period_label(item["observation_date"])
    as_of_text = as_of_date.strftime("%Y-%m-%d")
    payload = [
        item for item in payload if str(item["period_label"]) <= as_of_text
    ]
    return payload


def _load_reference_calendar(
    conn: sqlite3.Connection,
    series_id: str,
    as_of_date: pd.Timestamp,
) -> dict[str, Any]:
    catalog_row = conn.execute(
        "SELECT * FROM market_series_catalog WHERE series_id=?",
        (series_id,),
    ).fetchone()
    if catalog_row is None:
        raise ValueError(f"缺少因子参考日历序列目录: {series_id}")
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
        raise ValueError(f"缺少因子参考日历序列数据: {series_id}")
    observations, _metadata = market_series_observations(
        [row["trade_date"] for row in rows],
        [row["close_value"] for row in rows],
        dict(catalog_row),
        as_of_date=as_of_date,
    )
    if observations.empty:
        raise ValueError(f"参考日历序列没有可用观测: {series_id}")
    _returns, details = weekly_return_frame(
        observations,
        as_of_date=as_of_date,
    )
    if details.empty:
        raise ValueError(f"参考日历序列无法生成周频日期: {series_id}")
    calendar = details[["period_end", "available_at"]].copy()
    calendar["period_end"] = pd.to_datetime(
        calendar["period_end"]
    ).dt.normalize()
    calendar["available_at"] = pd.to_datetime(
        calendar["available_at"]
    ).dt.normalize()
    calendar["period_end"] = pd.to_datetime(
        calendar["period_end"]
    ).dt.normalize()
    calendar["period_label"] = weekly_period_labels(
        calendar["period_end"]
    ).values
    calendar = calendar.loc[
        (calendar["period_end"] <= as_of_date)
        & (calendar["available_at"] <= as_of_date)
        & (calendar["period_label"] <= as_of_date.strftime("%Y-%m-%d"))
    ]
    daily = observations.loc[
        (
            pd.to_datetime(observations["observation_date"]) <= as_of_date
        )
        & (
            pd.to_datetime(observations["available_at"]) <= as_of_date
        ),
        "observation_date",
    ]
    daily_dates = sorted(
        pd.Series(daily).dropna().dt.normalize().unique().tolist()
    )
    return {
        "weekly": calendar.sort_values(
            "period_end"
        ).drop_duplicates("period_end"),
        "daily_dates": daily_dates,
        "source_series_id": series_id,
        "availability_policy": _metadata.get("availability_policy"),
        "availability_confidence": _metadata.get(
            "availability_confidence"
        ),
        "availability_provenance": (
            "POLICY_DERIVED_FROM_MARKET_SERIES_CATALOG"
        ),
        "source_catalog_imported_at": (
            catalog_row["imported_at"]
            if "imported_at" in catalog_row.keys()
            else None
        ),
        "source_metadata": _metadata,
    }


def _validate_checks_request(
    conn: sqlite3.Connection,
    check_type: str,
    factor_codes: list[str],
) -> list[str]:
    if check_type not in QUALITY_CHECK_TYPES:
        raise ValueError(
            f"无效检查类型: {check_type}; 允许: {', '.join(QUALITY_CHECK_TYPES)}"
        )
    if check_type == "INCREMENTAL":
        raise NotImplementedError(
            "INCREMENTAL 检查尚未在 Phase 2B-3A 实现"
        )
    if factor_codes:
        placeholders = ",".join("?" for _ in factor_codes)
        existing = {
            row["factor_code"]: row["series_status"]
            for row in conn.execute(
                f"""
                SELECT factor_code,series_status
                FROM factor_catalog
                WHERE factor_code IN ({placeholders})
                """,
                tuple(factor_codes),
            )
        }
        missing = [code for code in factor_codes if code not in existing]
        if missing:
            raise ValueError("未知因子代码: " + ", ".join(missing))
        unavailable = [
            code
            for code in factor_codes
            if existing[code] not in ("GENERATED", "VERIFIED")
        ]
        if unavailable:
            raise ValueError(
                "因子尚未生成收益序列: " + ", ".join(unavailable)
            )
        unavailable_ref = [
            code
            for code in factor_codes
            if code not in REFERENCE_CALENDAR_BY_FACTOR
        ]
        if unavailable_ref:
            raise ValueError(
                "因子缺少参考日历配置: " + ", ".join(unavailable_ref)
            )
        selected = factor_codes
    else:
        selected = _generated_factor_codes(conn)
    if not selected:
        raise ValueError("没有可检查的已生成因子")
    if check_type == "SINGLE_FACTOR" and len(selected) != 1:
        raise ValueError("SINGLE_FACTOR 检查必须指定且只指定一个因子")
    return selected


def _factor_window(
    factor_row: sqlite3.Row,
    rows: list[dict[str, Any]],
    reference_weekly: pd.DataFrame,
    as_of_date: pd.Timestamp,
    observation_start: pd.Timestamp | None,
    observation_end: pd.Timestamp | None,
) -> dict[str, Any]:
    reference = reference_weekly
    if observation_end is not None:
        reference = reference.loc[
            pd.to_datetime(reference["period_end"]) <= observation_end
        ]
    reference_labels = sorted(
        set(reference["period_label"].astype(str))
    )
    reference_end_label = (
        reference_labels[-1] if reference_labels else None
    )
    observed_dates = sorted(
        {
            pd.Timestamp(item["observation_date"]).normalize()
            for item in rows
        }
    )
    observed_labels = sorted(
        {
            str(item["period_label"])
            for item in rows
        }
    )
    if observed_labels:
        window_start = observed_labels[0]
        expected = [
            item
            for item in reference_labels
            if item >= window_start
        ]
        return {
            "observed": observed_labels,
            "expected": expected,
            "observed_dates": observed_dates,
            "observed_labels": observed_labels,
            "expected_labels": expected,
            "effective_start": window_start,
            "effective_end": reference_end_label,
            "reference_labels": reference_labels,
        }
    # No observations inside the requested window.  Before the documented
    # history start this is legitimately "not yet started"; otherwise it is a
    # real missing-data state and we still build the expected window from the
    # factor's history start.
    history_start = (
        pd.Timestamp(factor_row["history_start"]).normalize()
        if factor_row["history_start"]
        else None
    )
    if history_start is None or as_of_date < history_start:
        return {
            "observed": [],
            "expected": [],
            "observed_dates": [],
            "observed_labels": [],
            "expected_labels": [],
            "effective_start": None,
            "effective_end": None,
            "reference_labels": reference_labels,
        }
    start = history_start
    if observation_start is not None and observation_start > start:
        start = observation_start
    if observation_end is not None and observation_end < start:
        return {
            "observed": [],
            "expected": [],
            "observed_dates": [],
            "observed_labels": [],
            "expected_labels": [],
            "effective_start": None,
            "effective_end": None,
            "reference_labels": reference_labels,
        }
    expected = [
        item
        for item, period_end in zip(
            reference["period_label"].astype(str),
            pd.to_datetime(reference["period_end"]),
        )
        if period_end >= start
    ]
    return {
        "observed": [],
        "expected": expected,
        "observed_dates": [],
        "observed_labels": [],
        "expected_labels": expected,
        "effective_start": expected[0] if expected else None,
        "effective_end": expected[-1] if expected else None,
        "reference_labels": reference_labels,
    }


def _quality_summary(
    checks: list[QualityCheckResult],
) -> dict[str, Any]:
    counts = {
        status: sum(1 for item in checks if item.result_status == status)
        for status in ("PASS", "WARNING", "FAIL", "NOT_APPLICABLE")
    }
    return {
        "total_checks": len(checks),
        "passed_checks": counts["PASS"],
        "warning_checks": counts["WARNING"],
        "failed_checks": counts["FAIL"],
        "not_applicable_checks": counts["NOT_APPLICABLE"],
        "checks_by_status": counts,
    }


def _factor_summary(
    factor_code: str,
    factor_row: sqlite3.Row,
    checks: list[QualityCheckResult],
    rows: list[dict[str, Any]],
    window: dict[str, Any],
    reference_series_id: str,
) -> dict[str, Any]:
    summary = _quality_summary(checks)
    coverage_check = next(
        (item for item in checks if item.check_code == "COV001"), None
    )
    asof_check = next(
        (item for item in checks if item.check_code == "ASOF002"), None
    )
    latest = window["observed_dates"][-1] if window["observed_dates"] else None
    latest_label = (
        window["observed_labels"][-1]
        if window["observed_labels"]
        else None
    )
    summary.update(
        {
            "factor_code": factor_code,
            "factor_type": factor_row["factor_type"],
            "definition_status": factor_row["definition_status"],
            "series_status": factor_row["series_status"],
            "quality_status": factor_row["quality_status"],
            "observation_count": len(window["observed_labels"]),
            "row_count": len(rows),
            "coverage_ratio": (
                coverage_check.actual_value if coverage_check else None
            ),
            "latest_observation_date": (
                latest.strftime("%Y-%m-%d") if latest is not None else None
            ),
            "latest_period_label": latest_label,
            "reference_series_id": reference_series_id,
            "effective_observation_start": (
                window["effective_start"]
                if window["effective_start"] is not None
                else None
            ),
            "effective_observation_end": (
                window["effective_end"]
                if window["effective_end"] is not None
                else None
            ),
            "blocking_issues": [
                item.check_code
                for item in checks
                if item.result_status == "FAIL"
            ],
            "warnings": [
                item.check_code
                for item in checks
                if item.result_status == "WARNING"
            ],
            "as_of_evidence_status": (
                asof_check.details.get("as_of_evidence_status")
                if asof_check is not None
                else None
            ),
            "as_of_evidence_completeness": (
                asof_check.details.get("evidence_completeness")
                if asof_check is not None
                else None
            ),
            "as_of_evidence_reason_codes": (
                list(asof_check.details.get("reason_codes", []))
                if asof_check is not None
                else []
            ),
            "system_replay_available": (
                asof_check.details.get("system_replay_available")
                if asof_check is not None
                else None
            ),
            "source_asof_evidence_complete": (
                asof_check.details.get("source_asof_evidence_complete")
                if asof_check is not None
                else None
            ),
        }
    )
    return summary


def _overall_as_of_evidence_status(
    report_factors: dict[str, dict[str, Any]],
) -> str:
    statuses = [
        item.get("as_of_evidence_status")
        for item in report_factors.values()
    ]
    if not statuses:
        return "NOT_AVAILABLE"
    if any(status == INSUFFICIENT_ASOF_EVIDENCE for status in statuses):
        return INSUFFICIENT_ASOF_EVIDENCE
    if all(status == "VERIFIED" for status in statuses):
        return "VERIFIED"
    if any(status == "PARTIAL" for status in statuses):
        return "PARTIAL"
    return "NOT_AVAILABLE"


def run_quality_checks(
    *,
    check_type: str = "FULL",
    as_of_date: Any = None,
    observation_start: Any = None,
    observation_end: Any = None,
    factor_codes: Any = None,
    rule_version: str = QUALITY_RULE_VERSION,
    thresholds: QualityThresholds = QUALITY_THRESHOLDS,
    db: Path = OUT_DB,
    benchmark_db: Path | str | None = None,
) -> dict[str, Any]:
    """Run Phase 2B-3A/3B/3C-1 quality checks and persist the audit."""

    check_type = str(check_type or "FULL").strip().upper()
    as_of = _parse_date(as_of_date, "as_of_date") or _today()
    start = _parse_date(observation_start, "observation_start")
    end = _parse_date(observation_end, "observation_end")
    if start is not None and end is not None and start > end:
        raise ValueError("observation_start 不能晚于 observation_end")
    if end is not None and end > as_of:
        raise ValueError("observation_end 不能晚于 as_of_date")
    requested = _factor_codes(factor_codes)
    if (
        check_type == "SINGLE_FACTOR"
        and len(requested) != 1
    ):
        raise ValueError("SINGLE_FACTOR 检查必须指定且只指定一个因子")

    write_conn = _connect(db, readonly=False)
    run_id = None
    selected: list[str] = []
    started_at = _now()
    try:
        ensure_schema(write_conn)
        selected = _validate_checks_request(
            write_conn, check_type, requested
        )
        build_run_id = _resolve_build_run_id(write_conn, selected)
        cursor = write_conn.execute(
            """
            INSERT INTO factor_quality_runs(
              run_id,factor_code,check_type,as_of_date,observation_start,
              observation_end,rule_version,status,started_at,total_checks,
              passed_checks,warning_checks,failed_checks
            ) VALUES(?,?,?,?,?,?,?,?,?,0,0,0,0)
            """,
            (
                build_run_id,
                selected[0] if check_type == "SINGLE_FACTOR" else None,
                check_type,
                as_of.strftime("%Y-%m-%d"),
                start.strftime("%Y-%m-%d") if start is not None else None,
                end.strftime("%Y-%m-%d") if end is not None else None,
                rule_version,
                "RUNNING",
                started_at,
            ),
        )
        run_id = int(cursor.lastrowid)
        write_conn.commit()

        results: list[QualityCheckResult] = []
        report_factors: dict[str, dict[str, Any]] = {}
        effective_starts: list[str] = []
        effective_ends: list[str] = []
        reference_cache: dict[str, dict[str, Any]] = {}
        try:
            for factor_code in selected:
                factor_row = write_conn.execute(
                    "SELECT * FROM factor_catalog WHERE factor_code=?",
                    (factor_code,),
                ).fetchone()
                if factor_row is None:
                    raise ValueError(f"因子目录缺失: {factor_code}")
                reference_series_id = REFERENCE_CALENDAR_BY_FACTOR.get(
                    factor_code
                )
                if not reference_series_id:
                    raise ValueError(
                        f"因子缺少参考日历配置: {factor_code}"
                    )
                if reference_series_id not in reference_cache:
                    reference_cache[reference_series_id] = (
                        _load_reference_calendar(
                            write_conn,
                            reference_series_id,
                            as_of,
                        )
                    )
                reference_payload = reference_cache[reference_series_id]
                reference_frame = reference_payload["weekly"]
                reference_dates = sorted(
                    pd.to_datetime(
                        reference_frame["period_end"]
                    ).tolist()
                )
                trading_dates = reference_payload["daily_dates"]
                rows = _load_factor_rows(
                    write_conn,
                    factor_code,
                    as_of,
                    start,
                    end,
                )
                window = _factor_window(
                    factor_row,
                    rows,
                    reference_frame,
                    as_of,
                    start,
                    end,
                )
                coverage_results = run_coverage_checks(
                    factor_code,
                    window["observed_labels"],
                    window["expected_labels"],
                    reference_series_id=reference_series_id,
                    history_start=factor_row["history_start"],
                    thresholds=thresholds,
                    rule_version=rule_version,
                )
                continuity_results = run_continuity_checks(
                    factor_code,
                    rows,
                    reference_dates,
                    trading_dates=trading_dates,
                    history_start=factor_row["history_start"],
                    as_of_date=as_of,
                    reference_series_id=reference_series_id,
                    thresholds=thresholds,
                    rule_version=rule_version,
                )
                spec = factor_quality_spec(factor_code)
                raw_evidence_lookup = None
                if spec is not None:
                    def raw_evidence_lookup(
                        row: dict[str, Any],
                        *,
                        _conn: sqlite3.Connection = write_conn,
                        _spec=spec,
                        _as_of=as_of,
                    ) -> list[dict[str, Any]]:
                        return raw_boundary_evidence(
                            _conn, _spec, row, _as_of
                        )
                anomaly_results = run_anomaly_checks(
                    factor_code,
                    rows,
                    thresholds=thresholds,
                    rule_version=rule_version,
                    raw_evidence=raw_evidence_lookup,
                )
                validation_results = run_return_validation_checks(
                    write_conn,
                    factor_code,
                    rows,
                    factor_row,
                    as_of,
                    thresholds=thresholds,
                    rule_version=rule_version,
                )
                freshness_results = run_freshness_checks(
                    write_conn,
                    factor_code,
                    factor_row,
                    rows,
                    reference_series_id,
                    reference_frame,
                    as_of,
                    benchmark_db=benchmark_db,
                    thresholds=thresholds,
                    rule_version=rule_version,
                )
                reconciliation_results = run_source_reconciliation_checks(
                    write_conn,
                    factor_code,
                    factor_row,
                    rows,
                    as_of,
                    benchmark_db=benchmark_db,
                    observation_end=end,
                    thresholds=thresholds,
                    rule_version=rule_version,
                )
                as_of_results = run_as_of_checks(
                    write_conn,
                    factor_code,
                    rows,
                    reference_payload,
                    as_of,
                    spec=spec,
                    benchmark_db=benchmark_db,
                    rule_version=rule_version,
                )
                factor_results = (
                    coverage_results
                    + continuity_results
                    + anomaly_results
                    + validation_results
                    + freshness_results
                    + reconciliation_results
                    + as_of_results
                )
                results.extend(factor_results)
                report_factors[factor_code] = _factor_summary(
                    factor_code,
                    factor_row,
                    factor_results,
                    rows,
                    window,
                    reference_series_id,
                )
                if window["effective_start"] is not None:
                    effective_starts.append(window["effective_start"])
                if window["effective_end"] is not None:
                    effective_ends.append(window["effective_end"])
            summary = _quality_summary(results)
            report = {
                "api_version": "v5",
                "rule_version": rule_version,
                "check_type": check_type,
                "as_of_date": as_of.strftime("%Y-%m-%d"),
                "requested_observation_start": (
                    start.strftime("%Y-%m-%d") if start is not None else None
                ),
                "requested_observation_end": (
                    end.strftime("%Y-%m-%d") if end is not None else None
                ),
                "build_run_id": build_run_id,
                "factors": report_factors,
                "totals": summary,
                "as_of_evidence_status": _overall_as_of_evidence_status(
                    report_factors
                ),
                "quality_status_changed": False,
            }
            succeeded_at = _now()
            with write_conn:
                for item in results:
                    write_conn.execute(
                        """
                        INSERT INTO factor_quality_checks(
                          quality_run_id,factor_code,check_code,check_category,
                          severity,result_status,actual_value,expected_value,
                          affected_count,affected_dates_json,details_json,
                          rule_version,created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            run_id,
                            item.factor_code,
                            item.check_code,
                            item.check_category,
                            item.severity,
                            item.result_status,
                            item.actual_value,
                            item.expected_value,
                            item.affected_count,
                            json.dumps(
                                item.affected_dates, ensure_ascii=False
                            ),
                            json.dumps(
                                item.details, ensure_ascii=False, sort_keys=True
                            ),
                            item.rule_version,
                            succeeded_at,
                        ),
                    )
                write_conn.execute(
                    """
                    UPDATE factor_quality_runs
                    SET status='SUCCESS',
                        observation_start=?,
                        observation_end=?,
                        total_checks=?,
                        passed_checks=?,
                        warning_checks=?,
                        failed_checks=?,
                        report_json=?,
                        completed_at=?
                    WHERE id=?
                    """,
                    (
                        min(effective_starts) if effective_starts else None,
                        max(effective_ends) if effective_ends else None,
                        summary["total_checks"],
                        summary["passed_checks"],
                        summary["warning_checks"],
                        summary["failed_checks"],
                        json.dumps(
                            report, ensure_ascii=False, sort_keys=True
                        ),
                        succeeded_at,
                        run_id,
                    ),
                )
            return {
                "quality_run_id": run_id,
                "status": "SUCCESS",
                **summary,
                "report": report,
            }
        except Exception as exc:
            try:
                write_conn.rollback()
                write_conn.execute(
                    """
                    UPDATE factor_quality_runs
                    SET status='FAILED', error_message=?, completed_at=?
                    WHERE id=?
                    """,
                    (str(exc), _now(), run_id),
                )
                write_conn.commit()
            except Exception:
                pass
            raise
    finally:
        write_conn.close()


def get_quality_run(
    quality_run_id: int,
    *,
    db: Path = OUT_DB,
) -> dict[str, Any] | None:
    conn = _connect(db, readonly=True)
    try:
        run = conn.execute(
            "SELECT * FROM factor_quality_runs WHERE id=?",
            (int(quality_run_id),),
        ).fetchone()
        if run is None:
            return None
        checks = conn.execute(
            """
            SELECT * FROM factor_quality_checks
            WHERE quality_run_id=?
            ORDER BY factor_code, check_code
            """,
            (int(quality_run_id),),
        ).fetchall()
    finally:
        conn.close()
    payload = dict(run)
    for field in ("report_json",):
        if payload.get(field):
            try:
                payload[field] = json.loads(payload[field])
            except (TypeError, ValueError):
                pass
    payload["checks"] = []
    for row in checks:
        item = dict(row)
        for field, default in (
            ("affected_dates_json", []),
            ("details_json", {}),
        ):
            value = item.get(field)
            if value:
                try:
                    item[field[:-5] if field.endswith("_json") else field] = (
                        json.loads(value)
                    )
                except (TypeError, ValueError):
                    pass
        payload["checks"].append(item)
    return payload


def list_quality_runs(
    *,
    limit: int = 50,
    db: Path = OUT_DB,
) -> list[dict[str, Any]]:
    conn = _connect(db, readonly=True)
    try:
        rows = conn.execute(
            """
            SELECT * FROM factor_quality_runs
            ORDER BY id DESC LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    finally:
        conn.close()
    payload = []
    for row in rows:
        item = dict(row)
        if item.get("report_json"):
            try:
                item["report_json"] = json.loads(item["report_json"])
            except (TypeError, ValueError):
                pass
        payload.append(item)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run Phase 2B-3A/3B/3C-1 factor data quality checks."
    )
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--check-type", default="FULL")
    parser.add_argument("--as-of", default="")
    parser.add_argument("--observation-start", default="")
    parser.add_argument("--observation-end", default="")
    parser.add_argument("--factor-codes", default="")
    parser.add_argument("--benchmark-db", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if not args.run:
        parser.print_help()
        return
    payload = run_quality_checks(
        check_type=args.check_type,
        as_of_date=args.as_of or None,
        observation_start=args.observation_start or None,
        observation_end=args.observation_end or None,
        factor_codes=args.factor_codes or None,
        benchmark_db=args.benchmark_db or None,
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            "QUALITY_RUN",
            payload["quality_run_id"],
            "STATUS",
            payload["status"],
            "CHECKS",
            payload["total_checks"],
            "PASS",
            payload["passed_checks"],
            "WARNING",
            payload["warning_checks"],
            "FAIL",
            payload["failed_checks"],
            "NA",
            payload["not_applicable_checks"],
        )


if __name__ == "__main__":
    main()
