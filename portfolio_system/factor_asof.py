"""Strict historical as-of (point-in-time) checks for factor quality.

The checks separate the four time concepts used by Phase 2B-3C-1:

* observation date (what date the data describes);
* availability date (when the data was published/available);
* ingestion date (when the data entered this system);
* revision date/history (when a historical value was revised).

The quality engine filters factor data and reference-calendar observations by
observation and availability.  This module records evidence completeness and
raises an explicit ``INSUFFICIENT_ASOF_EVIDENCE`` warning whenever the
mandatory historical fields or revision history cannot be verified.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from .factor_quality_common import (
    QUALITY_RULE_VERSION,
    QualityCheckResult,
    make_result,
)
from .factor_quality_governance import INSUFFICIENT_ASOF_EVIDENCE
from .factor_quality_specs import FactorQualitySpec
from .factor_sources import FACTOR_SOURCES
from .time_availability import market_series_availability


_CATEGORY = "AS_OF"
_CHECK_CODES = ("ASOF001", "ASOF002")
_TIME_FIELDS = ("available_at", "ingested_at", "revision_at")


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {
            str(row[1])
            for row in conn.execute(f'PRAGMA table_info("{table}")')
        }
    except sqlite3.Error:
        return set()


def _revision_history_table_present(
    conn: sqlite3.Connection,
    base_table: str,
) -> bool:
    candidates = {
        f"{base_table}_revisions",
        f"{base_table}_revision_history",
        f"{base_table}_history",
    }
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    except sqlite3.Error:
        return False
    return bool(candidates & tables)


def _date_key(value: Any) -> pd.Timestamp | None:
    if value in (None, ""):
        return None
    try:
        parsed = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(parsed):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.tz_localize(None)
    return parsed.normalize()


def _field_stats(
    rows: list[dict[str, Any]],
    field: str,
    as_of: pd.Timestamp,
    *,
    field_present: bool = True,
) -> dict[str, Any]:
    if not field_present:
        return {
            "field_present": False,
            "present_rows": 0,
            "missing_rows": len(rows),
            "rows_after_as_of": 0,
            "latest_date": None,
        }
    present = 0
    missing = 0
    after = 0
    latest: pd.Timestamp | None = None
    for row in rows:
        value = row.get(field)
        if value in (None, ""):
            missing += 1
            continue
        parsed = _date_key(value)
        if parsed is None:
            missing += 1
            continue
        present += 1
        if latest is None or parsed > latest:
            latest = parsed
        if parsed > as_of:
            after += 1
    return {
        "field_present": True,
        "present_rows": present,
        "missing_rows": missing,
        "rows_after_as_of": after,
        "latest_date": (
            latest.strftime("%Y-%m-%d") if latest is not None else None
        ),
    }


def _factor_evidence(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    as_of: pd.Timestamp,
) -> dict[str, Any]:
    columns = _table_columns(conn, "factor_return_series")
    evidence: dict[str, Any] = {
        "table": "factor_return_series",
        "row_count": len(rows),
        "field_presence": {
            field: field in columns
            for field in ("observation_date", *_TIME_FIELDS)
        },
        "observation_date": _field_stats(
            rows,
            "observation_date",
            as_of,
            field_present="observation_date" in columns,
        ),
        "period_label": _field_stats(
            rows,
            "period_label",
            as_of,
            field_present=bool(rows),
        ),
    }
    for field in _TIME_FIELDS:
        evidence[field] = _field_stats(
            rows,
            field,
            as_of,
            field_present=field in columns,
        )
    evidence["available_at_provenance"] = (
        "factor_return_series.available_at"
        if evidence["field_presence"]["available_at"]
        else "NOT_AVAILABLE"
    )
    evidence["ingested_at_provenance"] = (
        "factor_return_series.ingested_at"
        if evidence["field_presence"]["ingested_at"]
        else "NOT_AVAILABLE"
    )
    evidence["revision_history_available"] = bool(
        evidence["field_presence"]["revision_at"]
        and evidence["revision_at"]["present_rows"]
        and _revision_history_table_present(
            conn, "factor_return_series"
        )
    )
    return evidence


def _raw_market_time_stats(
    conn: sqlite3.Connection,
    series_id: str,
    columns: set[str],
    as_of: pd.Timestamp,
) -> dict[str, Any]:
    """Aggregate stored time fields for one raw governed input."""

    available_columns = [
        field for field in _TIME_FIELDS if field in columns
    ]
    select_parts = ["COUNT(*) AS rows_used"]
    for field in available_columns:
        select_parts.append(
            f"SUM(CASE WHEN {field} IS NULL OR {field}='' THEN 1 ELSE 0 END)"
            f" AS {field}_missing"
        )
        select_parts.append(
            f"SUM(CASE WHEN {field} IS NOT NULL AND {field}<>''"
            f" AND substr({field},1,10)>:as_of THEN 1 ELSE 0 END)"
            f" AS {field}_after"
        )
    sql = (
        "SELECT "
        + ", ".join(select_parts)
        + " FROM market_series"
        + " WHERE series_id=:series_id AND trade_date<=:as_of"
    )
    row = conn.execute(
        sql,
        {
            "as_of": as_of.strftime("%Y-%m-%d"),
            "series_id": series_id,
        },
    ).fetchone()
    result: dict[str, Any] = {
        "stored_time_fields": {
            field: field in columns for field in _TIME_FIELDS
        },
        "rows_used": int(row[0]) if row is not None else 0,
    }
    if row is not None:
        for index, field in enumerate(available_columns, start=1):
            result[f"{field}_missing"] = int(row[index] or 0)
        offset = 1 + len(available_columns)
        for index, field in enumerate(available_columns):
            result[f"{field}_after_as_of"] = int(row[offset + index] or 0)
    for field in _TIME_FIELDS:
        if field not in available_columns:
            result[f"{field}_missing"] = result["rows_used"]
            result[f"{field}_after_as_of"] = 0
    return result


def _governed_input_evidence(
    conn: sqlite3.Connection,
    spec: FactorQualitySpec | None,
    as_of: pd.Timestamp,
) -> tuple[list[dict[str, Any]], list[str]]:
    if spec is None:
        return [], ["FACTOR_QUALITY_SPEC_MISSING"]
    raw_columns = _table_columns(conn, "market_series")
    catalog_columns = _table_columns(conn, "market_series_catalog")
    inputs: list[dict[str, Any]] = []
    gaps: list[str] = []
    for input_spec in spec.inputs:
        catalog_row = conn.execute(
            "SELECT * FROM market_series_catalog WHERE series_id=?",
            (input_spec.series_id,),
        ).fetchone()
        if catalog_row is None:
            inputs.append(
                {
                    "series_id": input_spec.series_id,
                    "status": "NOT_AVAILABLE",
                    "reason": "market_series_catalog 缺失",
                }
            )
            gaps.append(f"GOVERNED_SOURCE_CATALOG_MISSING:{input_spec.series_id}")
            continue
        catalog = dict(catalog_row)
        metadata = market_series_availability(catalog)
        stored = _raw_market_time_stats(
            conn, input_spec.series_id, raw_columns, as_of
        )
        imported_at = (
            catalog.get("imported_at")
            if isinstance(catalog, Mapping)
            else None
        )
        imported_date = _date_key(imported_at)
        publish_date = (
            catalog.get("publish_date")
            if isinstance(catalog, Mapping)
            else None
        )
        entry: dict[str, Any] = {
            "series_id": input_spec.series_id,
            "table": "market_series",
            "catalog_table": "market_series_catalog",
            "stored_time_fields": stored["stored_time_fields"],
            "rows_used": stored["rows_used"],
            "catalog_publish_date": publish_date,
            "catalog_available_from": metadata.get("available_from"),
            "catalog_imported_at": imported_at,
            "availability_policy": metadata.get("availability_policy"),
            "availability_confidence": metadata.get("availability_confidence"),
            "lookahead_safe": metadata.get("lookahead_safe"),
            "available_at_provenance": (
                "market_series.available_at"
                if "available_at" in raw_columns
                else "POLICY_DERIVED_FROM_MARKET_SERIES_CATALOG"
            ),
            "ingested_at_provenance": (
                "market_series.ingested_at"
                if "ingested_at" in raw_columns
                else "NOT_STORED_PER_OBSERVATION"
            ),
            "revision_history_available": bool(
                "revision_at" in raw_columns
                and stored["revision_at_missing"] == 0
                and _revision_history_table_present(
                    conn, "market_series"
                )
            ),
            "catalog_imported_after_as_of": bool(
                imported_date is not None and imported_date > as_of
            ),
            "system_ingestion_provenance": (
                "market_series_catalog.imported_at (batch-level)"
                if imported_at
                else "NOT_AVAILABLE"
            ),
        }
        for field in _TIME_FIELDS:
            entry[f"{field}_missing_rows"] = stored[f"{field}_missing"]
            entry[f"{field}_after_as_of_rows"] = stored[
                f"{field}_after_as_of"
            ]
        inputs.append(entry)
        if "available_at" not in raw_columns:
            gaps.append(
                f"RAW_AVAILABLE_AT_NOT_STORED:{input_spec.series_id}"
            )
        elif stored["available_at_missing"]:
            gaps.append(
                f"RAW_AVAILABLE_AT_MISSING:{input_spec.series_id}"
            )
        if "ingested_at" not in raw_columns:
            gaps.append(
                f"RAW_INGESTED_AT_NOT_STORED:{input_spec.series_id}"
            )
        elif stored["ingested_at_missing"]:
            gaps.append(
                f"RAW_INGESTED_AT_MISSING:{input_spec.series_id}"
            )
        if "revision_at" not in raw_columns or not _revision_history_table_present(
            conn, "market_series"
        ):
            gaps.append(
                f"RAW_REVISION_HISTORY_UNAVAILABLE:{input_spec.series_id}"
            )
        elif stored["revision_at_missing"]:
            gaps.append(
                f"RAW_REVISION_AT_MISSING:{input_spec.series_id}"
            )
        if stored["revision_at_after_as_of"]:
            gaps.append(
                f"RAW_REVISION_AFTER_AS_OF:{input_spec.series_id}"
            )
        if not imported_at:
            gaps.append(
                f"RAW_CATALOG_IMPORTED_AT_MISSING:{input_spec.series_id}"
            )
        elif imported_date is not None and imported_date > as_of:
            gaps.append(
                f"RAW_CATALOG_IMPORTED_AFTER_AS_OF:{input_spec.series_id}"
            )
    return inputs, gaps


def _benchmark_path(explicit: Path | str | None) -> Path | None:
    if explicit is not None:
        return Path(explicit)
    for item in FACTOR_SOURCES:
        if item.get("source_id") == "benchmark_indices_db":
            return Path(item["location"])
    return None


def _candidate_evidence(
    benchmark_db: Path | str | None,
    spec: FactorQualitySpec | None,
    as_of: pd.Timestamp,
) -> dict[str, Any]:
    benchmark = _benchmark_path(benchmark_db)
    if benchmark is None:
        return {
            "status": "NOT_CONFIGURED",
            "reference_only": True,
            "supports_strict_asof_proof": False,
            "reason": "未配置候选基准指数库",
        }
    path = benchmark.expanduser().resolve()
    result: dict[str, Any] = {
        "path": str(path),
        "reference_only": True,
        "supports_strict_asof_proof": False,
    }
    connection: sqlite3.Connection | None = None
    try:
        if not path.is_file():
            result.update(
                {
                    "status": "NOT_AVAILABLE",
                    "reason": "候选基准指数库不存在",
                }
            )
            return result
        connection = sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True, timeout=30
        )
        connection.row_factory = sqlite3.Row
        daily_columns = _table_columns(connection, "index_daily")
        raw_columns = _table_columns(connection, "index_daily_raw")
        instrument_columns = _table_columns(connection, "index_instrument")
        instrument_ids = [
            item.benchmark_instrument_id for item in spec.inputs
        ] if spec is not None else []
        publishes: list[dict[str, Any]] = []
        for instrument_id in instrument_ids:
            row = connection.execute(
                "SELECT publish_date FROM index_instrument"
                " WHERE instrument_id=?",
                (instrument_id,),
            ).fetchone()
            publishes.append(
                {
                    "instrument_id": instrument_id,
                    "publish_date": row["publish_date"] if row else None,
                }
            )
        result.update(
            {
                "status": "AVAILABLE",
                "stored_time_fields": {
                    "observation_date": "trade_date" in daily_columns,
                    "available_at": "available_at" in daily_columns,
                    "ingested_at": "ingested_at" in daily_columns,
                    "revision_at": "revision_at" in daily_columns,
                },
                "has_built_at": "built_at" in daily_columns,
                "has_raw_imported_at": "imported_at" in raw_columns,
                "has_instrument_publish_date": (
                    "publish_date" in instrument_columns
                ),
                "instrument_publish_dates": publishes,
                "ingested_at_provenance": (
                    "index_daily_raw.imported_at (not per-observation)"
                    if "imported_at" in raw_columns
                    else "NOT_AVAILABLE"
                ),
                "available_at_provenance": "NOT_STORED",
                "revision_history_available": False,
                "note": (
                    "候选基准库只作参考比较；缺少可作为严格历史 as-of "
                    "证明的发布/入库/修订时间字段。"
                ),
            }
        )
        return result
    except (sqlite3.Error, OSError) as exc:
        result.update(
            {
                "status": "UNAVAILABLE",
                "reason": str(exc),
            }
        )
        return result
    finally:
        if connection is not None:
            connection.close()


def _mandatory_evidence_gaps(
    factor_evidence: Mapping[str, Any],
    governed_inputs: list[dict[str, Any]],
    raw_gaps: list[str],
    as_of: pd.Timestamp,
) -> list[str]:
    gaps = list(raw_gaps)
    if not factor_evidence["row_count"]:
        gaps.append("FACTOR_ROWS_MISSING")
    fields = factor_evidence["field_presence"]
    if not fields.get("available_at"):
        gaps.append("FACTOR_AVAILABLE_AT_NOT_STORED")
    elif factor_evidence["available_at"]["missing_rows"]:
        gaps.append("FACTOR_AVAILABLE_AT_MISSING")
    if factor_evidence["available_at"]["rows_after_as_of"]:
        gaps.append("FACTOR_AVAILABLE_AT_AFTER_AS_OF")
    if not fields.get("ingested_at"):
        gaps.append("FACTOR_INGESTED_AT_NOT_STORED")
    elif factor_evidence["ingested_at"]["missing_rows"]:
        gaps.append("FACTOR_INGESTED_AT_MISSING")
    if factor_evidence["ingested_at"]["rows_after_as_of"]:
        gaps.append("FACTOR_INGESTED_AFTER_AS_OF")
    if not factor_evidence["revision_history_available"]:
        gaps.append("FACTOR_REVISION_HISTORY_UNAVAILABLE")
    elif fields.get("revision_at") and factor_evidence["revision_at"]["missing_rows"]:
        gaps.append("FACTOR_REVISION_AT_MISSING")
    if factor_evidence["revision_at"]["rows_after_as_of"]:
        gaps.append("FACTOR_REVISION_AFTER_AS_OF")
    for item in governed_inputs:
        if item.get("status") == "NOT_AVAILABLE":
            continue
        if item.get("catalog_imported_after_as_of"):
            gaps.append(
                f"RAW_CATALOG_IMPORTED_AFTER_AS_OF:{item['series_id']}"
            )
    return sorted(dict.fromkeys(gaps))


def run_as_of_checks(
    conn: sqlite3.Connection,
    factor_code: str,
    rows: list[dict[str, Any]],
    reference_payload: dict[str, Any],
    as_of_date: Any,
    *,
    spec: FactorQualitySpec | None,
    benchmark_db: Path | str | None = None,
    rule_version: str = QUALITY_RULE_VERSION,
) -> list[QualityCheckResult]:
    """Return ASOF001 (filtering) and ASOF002 (evidence sufficiency)."""

    as_of = pd.Timestamp(as_of_date).normalize()
    reference_weekly = reference_payload.get("weekly", pd.DataFrame())
    violations: list[dict[str, Any]] = []
    factor_violation_counts = {
        "observation_after_as_of": 0,
        "available_at_after_as_of": 0,
        "period_label_after_as_of": 0,
    }
    for row in rows:
        observation = _date_key(row.get("observation_date"))
        available = _date_key(row.get("available_at"))
        label = _date_key(row.get("period_label"))
        if observation is not None and observation > as_of:
            factor_violation_counts["observation_after_as_of"] += 1
        if available is not None and available > as_of:
            factor_violation_counts["available_at_after_as_of"] += 1
        if label is not None and label > as_of:
            factor_violation_counts["period_label_after_as_of"] += 1
    reference_weekly_count = len(reference_weekly.index)
    reference_label_after = 0
    reference_available_after = 0
    if not reference_weekly.empty:
        labels = pd.to_datetime(
            reference_weekly.get("period_label"), errors="coerce"
        )
        reference_label_after = int((labels > as_of).sum())
        available = pd.to_datetime(
            reference_weekly.get("available_at"), errors="coerce"
        )
        reference_available_after = int((available > as_of).sum())
    if factor_violation_counts["observation_after_as_of"]:
        violations.append(
            {
                "scope": "factor_return_series",
                "violation": "observation_date_after_as_of",
                "count": factor_violation_counts[
                    "observation_after_as_of"
                ],
            }
        )
    if factor_violation_counts["available_at_after_as_of"]:
        violations.append(
            {
                "scope": "factor_return_series",
                "violation": "available_at_after_as_of",
                "count": factor_violation_counts[
                    "available_at_after_as_of"
                ],
            }
        )
    if factor_violation_counts["period_label_after_as_of"]:
        violations.append(
            {
                "scope": "factor_return_series",
                "violation": "period_label_after_as_of",
                "count": factor_violation_counts[
                    "period_label_after_as_of"
                ],
            }
        )
    if reference_label_after:
        violations.append(
            {
                "scope": "reference_calendar",
                "violation": "period_label_after_as_of",
                "count": reference_label_after,
            }
        )
    if reference_available_after:
        violations.append(
            {
                "scope": "reference_calendar",
                "violation": "available_at_after_as_of",
                "count": reference_available_after,
            }
        )
    asof001 = make_result(
        factor_code,
        "ASOF001",
        _CATEGORY,
        "FAIL" if violations else "PASS",
        actual_value=float(sum(item["count"] for item in violations)),
        expected_value=0.0,
        affected_count=sum(item["count"] for item in violations),
        details={
            "as_of_date": as_of.strftime("%Y-%m-%d"),
            "factor_rows_checked": len(rows),
            "reference_periods_checked": reference_weekly_count,
            "factor_violation_counts": factor_violation_counts,
            "reference_period_label_after_as_of": reference_label_after,
            "reference_available_at_after_as_of": (
                reference_available_after
            ),
            "violations": violations,
            "rule": (
                "observation_date/available_at/period_label 不得晚于 as_of；"
                "所有已加载因子行和参考周期均须通过过滤。"
            ),
        },
        rule_version=rule_version,
    )

    factor_evidence = _factor_evidence(conn, rows, as_of)
    governed_inputs, raw_gaps = _governed_input_evidence(
        conn, spec, as_of
    )
    candidate_evidence = _candidate_evidence(benchmark_db, spec, as_of)
    mandatory_gaps = _mandatory_evidence_gaps(
        factor_evidence, governed_inputs, raw_gaps, as_of
    )
    factor_ingested_after = factor_evidence["ingested_at"][
        "rows_after_as_of"
    ]
    catalog_import_after = any(
        item.get("catalog_imported_after_as_of")
        for item in governed_inputs
    )
    system_replay_available = bool(
        factor_evidence["row_count"]
        and factor_ingested_after == 0
        and not catalog_import_after
    )
    # C3 rating consumes two independent historical evidence flags.  The
    # system can have a complete replay chain while the source availability /
    # revision evidence is incomplete, and vice versa.  Keep both values
    # rather than collapsing them into a single strict-evidence boolean.
    system_replay_gap_codes = {
        "FACTOR_INGESTED_AFTER_AS_OF",
        "RAW_CATALOG_IMPORTED_AFTER_AS_OF",
    }
    source_asof_evidence_blockers = [
        gap for gap in mandatory_gaps if gap not in system_replay_gap_codes
    ]
    source_asof_evidence_complete = not source_asof_evidence_blockers
    strict_historical_evidence_complete = bool(
        system_replay_available and source_asof_evidence_complete
    )
    if mandatory_gaps:
        evidence_status = INSUFFICIENT_ASOF_EVIDENCE
        evidence_completeness = "INSUFFICIENT"
        asof002_status = "WARNING"
        reason_codes = [INSUFFICIENT_ASOF_EVIDENCE, *mandatory_gaps]
    else:
        evidence_status = "VERIFIED"
        evidence_completeness = "COMPLETE"
        asof002_status = "PASS"
        reason_codes = []
    asof002 = make_result(
        factor_code,
        "ASOF002",
        _CATEGORY,
        asof002_status,
        actual_value=float(len(mandatory_gaps)),
        expected_value=0.0,
        affected_count=len(mandatory_gaps),
        details={
            "as_of_date": as_of.strftime("%Y-%m-%d"),
            "as_of_evidence_status": evidence_status,
            "evidence_completeness": evidence_completeness,
            "reason_codes": reason_codes,
            "mandatory_gaps": mandatory_gaps,
            "factor_series": factor_evidence,
            "governed_inputs": governed_inputs,
            "reference_calendar": {
                "source_series_id": reference_payload.get(
                    "source_series_id"
                ),
                "availability_policy": reference_payload.get(
                    "availability_policy"
                ),
                "availability_confidence": reference_payload.get(
                    "availability_confidence"
                ),
                "available_at_provenance": reference_payload.get(
                    "availability_provenance", "POLICY_DERIVED"
                ),
                "source_catalog_imported_at": reference_payload.get(
                    "source_catalog_imported_at"
                ),
                "inherits_raw_market_limitations": True,
                "period_count": reference_weekly_count,
            },
            "candidate_reference_source": candidate_evidence,
            "system_replay_available": system_replay_available,
            "source_asof_evidence_complete": source_asof_evidence_complete,
            "source_asof_evidence_blockers": source_asof_evidence_blockers,
            "strict_historical_evidence_complete": (
                strict_historical_evidence_complete
            ),
            "system_replay_blockers": [
                "factor_ingested_after_as_of"
            ]
            if factor_ingested_after
            else []
            + (["catalog_imported_after_as_of"] if catalog_import_after else []),
            "strict_formal_asof_evidence_available": not mandatory_gaps,
            "ingested_at_policy": (
                "ingested_at 与 revision_at 单独记录；本检查不以可用性过滤"
                "替代系统重放证据。"
            ),
            "notes": [
                "证据不足不改变其他质量检查结果，但独立阻止 FORMAL。",
                "候选基准库为 reference-only，不能用于严格 FORMAL as-of 证明。",
            ],
        },
        rule_version=rule_version,
    )
    return [asof001, asof002]
