"""Temporary-database helpers for C3-1 factor rating tests.

No helper in this module touches the production database.  A clean quality
run is built once in a process-local temporary directory; each test receives
a private copy.
"""

from __future__ import annotations

import atexit
import json
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from portfolio_system.factor_quality_engine import run_quality_checks
from portfolio_system.factor_quality_rating_reviews import (
    candidate_review_identity,
)
from portfolio_system.factor_quality_reviews import record_anomaly_review
from portfolio_system.tests.factor_perturbation_support import (
    build_fixture,
    copy_case,
)


AS_OF = "2023-12-01"
AUTO_EVIDENCE = object()
REVIEW_VERSION = "v2.1-anomaly-review-1.0"
_TEMPLATE: "RatingTemplate | None" = None
_TEMPLATE_ROOT: Path | None = None


@dataclass(frozen=True)
class RatingTemplate:
    db: Path
    as_of: str
    quality_run_id: int
    root: Path


def _connect(db: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


def _parse_json(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _status_counts(rows: list[sqlite3.Row]) -> dict[str, int]:
    counts = {
        "PASS": 0,
        "WARNING": 0,
        "FAIL": 0,
        "NOT_APPLICABLE": 0,
    }
    for row in rows:
        status = str(row["result_status"] or "").upper()
        if status in counts:
            counts[status] += 1
    return counts


def sync_quality_report(conn: sqlite3.Connection, quality_run_id: int) -> None:
    """Synchronise report summaries after a test mutates check rows."""

    run = conn.execute(
        "SELECT report_json FROM factor_quality_runs WHERE id=?",
        (int(quality_run_id),),
    ).fetchone()
    if run is None:
        raise AssertionError(f"quality run missing: {quality_run_id}")
    report = _parse_json(run["report_json"], {})
    if not isinstance(report, dict):
        raise AssertionError("quality report is not an object")
    checks = conn.execute(
        """
        SELECT * FROM factor_quality_checks
        WHERE quality_run_id=? ORDER BY factor_code, check_code, id
        """,
        (int(quality_run_id),),
    ).fetchall()
    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in checks:
        grouped.setdefault(str(row["factor_code"]), []).append(row)

    factor_summaries = report.get("factors")
    if not isinstance(factor_summaries, dict):
        factor_summaries = {}
        report["factors"] = factor_summaries

    for factor_code, summary in factor_summaries.items():
        if not isinstance(summary, dict):
            continue
        rows = grouped.get(str(factor_code), [])
        status_counts = _status_counts(rows)
        summary["total_checks"] = len(rows)
        summary["passed_checks"] = status_counts["PASS"]
        summary["warning_checks"] = status_counts["WARNING"]
        summary["failed_checks"] = status_counts["FAIL"]
        summary["not_applicable_checks"] = status_counts["NOT_APPLICABLE"]
        summary["checks_by_status"] = {
            **status_counts,
        }
        summary["warnings"] = sorted(
            str(row["check_code"])
            for row in rows
            if str(row["result_status"] or "").upper() == "WARNING"
        )
        summary["blocking_issues"] = sorted(
            str(row["check_code"])
            for row in rows
            if str(row["result_status"] or "").upper() == "FAIL"
        )
        asof_rows = [
            row for row in rows if str(row["check_code"]) == "ASOF002"
        ]
        if asof_rows:
            details = _parse_json(asof_rows[0]["details_json"], {})
            if isinstance(details, dict):
                summary["system_replay_available"] = details.get(
                    "system_replay_available"
                )
                summary["source_asof_evidence_complete"] = details.get(
                    "source_asof_evidence_complete"
                )
                summary["as_of_evidence_status"] = details.get(
                    "as_of_evidence_status"
                )
                summary["as_of_evidence_completeness"] = details.get(
                    "evidence_completeness"
                )
                summary["as_of_evidence_reason_codes"] = details.get(
                    "reason_codes"
                )
        else:
            summary["system_replay_available"] = None
            summary["source_asof_evidence_complete"] = None
            summary["as_of_evidence_status"] = None
            summary["as_of_evidence_completeness"] = None
            summary["as_of_evidence_reason_codes"] = []

    total_counts = _status_counts(checks)
    totals = report.setdefault("totals", {})
    if isinstance(totals, dict):
        totals["total_checks"] = len(checks)
        totals["passed_checks"] = total_counts["PASS"]
        totals["warning_checks"] = total_counts["WARNING"]
        totals["failed_checks"] = total_counts["FAIL"]
        totals["not_applicable_checks"] = total_counts["NOT_APPLICABLE"]
        totals["checks_by_status"] = {**total_counts}

    conn.execute(
        """
        UPDATE factor_quality_runs
        SET total_checks=?, passed_checks=?, warning_checks=?, failed_checks=?,
            report_json=?
        WHERE id=?
        """,
        (
            len(checks),
            total_counts["PASS"],
            total_counts["WARNING"],
            total_counts["FAIL"],
            json.dumps(report, ensure_ascii=False, separators=(",", ":")),
            int(quality_run_id),
        ),
    )


def _clean_asof_evidence(conn: sqlite3.Connection, quality_run_id: int) -> None:
    generated = conn.execute(
        """
        SELECT factor_code FROM factor_catalog
        WHERE series_status IN ('GENERATED','VERIFIED')
        ORDER BY factor_code
        """
    ).fetchall()
    for factor in generated:
        factor_code = str(factor["factor_code"])
        row = conn.execute(
            """
            SELECT id, details_json FROM factor_quality_checks
            WHERE quality_run_id=? AND factor_code=? AND check_code='ASOF002'
            """,
            (int(quality_run_id), factor_code),
        ).fetchone()
        if row is None:
            continue
        details = _parse_json(row["details_json"], {})
        if not isinstance(details, dict):
            details = {}
        details.update(
            {
                "as_of_evidence_status": "VERIFIED",
                "evidence_completeness": "COMPLETE",
                "reason_codes": [],
                "mandatory_gaps": [],
                "system_replay_available": True,
                "source_asof_evidence_complete": True,
                "strict_historical_evidence_complete": True,
                "strict_formal_asof_evidence_available": True,
                "system_replay_blockers": [],
                "source_asof_evidence_blockers": [],
            }
        )
        conn.execute(
            """
            UPDATE factor_quality_checks
            SET result_status='PASS', details_json=?
            WHERE id=?
            """,
            (
                json.dumps(details, ensure_ascii=False, separators=(",", ":")),
                int(row["id"]),
            ),
        )
    sync_quality_report(conn, quality_run_id)


def _build_template() -> RatingTemplate:
    root = Path(tempfile.mkdtemp(prefix="c31-factor-rating-"))
    try:
        fixture = build_fixture(root / "fixture")
        db, benchmark = copy_case(fixture, root / "case")
        quality = run_quality_checks(
            as_of_date=fixture.as_of.strftime("%Y-%m-%d"),
            db=db,
            benchmark_db=benchmark,
        )
        quality_run_id = int(quality["quality_run_id"])
        conn = _connect(db)
        try:
            _clean_asof_evidence(conn, quality_run_id)
            conn.commit()
        finally:
            conn.close()
        return RatingTemplate(
            db=db,
            as_of=fixture.as_of.strftime("%Y-%m-%d"),
            quality_run_id=quality_run_id,
            root=root,
        )
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise


def rating_template() -> RatingTemplate:
    global _TEMPLATE, _TEMPLATE_ROOT
    if _TEMPLATE is None:
        _TEMPLATE = _build_template()
        _TEMPLATE_ROOT = _TEMPLATE.root
    return _TEMPLATE


def fresh_case(target_root: Path) -> Path:
    target_root.mkdir(parents=True, exist_ok=True)
    db = target_root / "rating_case.db"
    shutil.copy2(rating_template().db, db)
    return db


def add_quality_run(db: str | Path) -> int:
    """Execute the real quality engine again in an isolated test database."""

    template = rating_template()
    result = run_quality_checks(
        as_of_date=template.as_of,
        db=Path(db),
        benchmark_db=template.db.with_name("benchmark.db"),
    )
    return int(result["quality_run_id"])


def add_single_factor_quality_run(
    db: str | Path,
    factor_code: str,
) -> int:
    """Run the real quality engine for one explicit factor in a test DB."""

    template = rating_template()
    result = run_quality_checks(
        check_type="SINGLE_FACTOR",
        factor_codes=[factor_code],
        as_of_date=template.as_of,
        db=Path(db),
        benchmark_db=template.db.with_name("benchmark.db"),
    )
    return int(result["quality_run_id"])


def _cleanup_template() -> None:
    if _TEMPLATE_ROOT is not None:
        shutil.rmtree(_TEMPLATE_ROOT, ignore_errors=True)


atexit.register(_cleanup_template)


def update_check(
    db: str | Path,
    factor_code: str,
    check_code: str,
    *,
    quality_run_id: int | None = None,
    status: str | None = None,
    details: Mapping[str, Any] | None = None,
    replace_details: bool = False,
    rule_version: str | None = None,
    actual_value: Any = None,
    expected_value: Any = None,
    affected_count: int | None = None,
    sync_report: bool = True,
) -> dict[str, Any]:
    run_id = quality_run_id or rating_template().quality_run_id
    conn = _connect(db)
    try:
        row = conn.execute(
            """
            SELECT * FROM factor_quality_checks
            WHERE quality_run_id=? AND factor_code=? AND check_code=?
            ORDER BY id LIMIT 1
            """,
            (int(run_id), factor_code, check_code),
        ).fetchone()
        if row is None:
            raise AssertionError(
                f"check not found: {factor_code}/{check_code}"
            )
        current_details = _parse_json(row["details_json"], {})
        if not isinstance(current_details, dict):
            current_details = {}
        if replace_details:
            new_details = dict(details or {})
        else:
            new_details = dict(current_details)
            new_details.update(details or {})
        fields: list[str] = []
        values: list[Any] = []
        if status is not None:
            fields.append("result_status=?")
            values.append(status)
        if details is not None or replace_details:
            fields.append("details_json=?")
            values.append(
                json.dumps(new_details, ensure_ascii=False, separators=(",", ":"))
            )
        if rule_version is not None:
            fields.append("rule_version=?")
            values.append(rule_version)
        if actual_value is not None:
            fields.append("actual_value=?")
            values.append(actual_value)
        if expected_value is not None:
            fields.append("expected_value=?")
            values.append(expected_value)
        if affected_count is not None:
            fields.append("affected_count=?")
            values.append(int(affected_count))
        if fields:
            values.append(int(row["id"]))
            conn.execute(
                f"UPDATE factor_quality_checks SET {', '.join(fields)} WHERE id=?",
                values,
            )
        if sync_report:
            sync_quality_report(conn, run_id)
        conn.commit()
        return new_details
    finally:
        conn.close()


def delete_check(
    db: str | Path,
    factor_code: str,
    check_code: str,
    *,
    quality_run_id: int | None = None,
    sync_report: bool = True,
) -> None:
    run_id = quality_run_id or rating_template().quality_run_id
    conn = _connect(db)
    try:
        conn.execute(
            """
            DELETE FROM factor_quality_checks
            WHERE quality_run_id=? AND factor_code=? AND check_code=?
            """,
            (int(run_id), factor_code, check_code),
        )
        if sync_report:
            sync_quality_report(conn, run_id)
        conn.commit()
    finally:
        conn.close()


def delete_all_checks(
    db: str | Path,
    factor_code: str,
    *,
    quality_run_id: int | None = None,
) -> None:
    run_id = quality_run_id or rating_template().quality_run_id
    conn = _connect(db)
    try:
        conn.execute(
            """
            DELETE FROM factor_quality_checks
            WHERE quality_run_id=? AND factor_code=?
            """,
            (int(run_id), factor_code),
        )
        sync_quality_report(conn, run_id)
        conn.commit()
    finally:
        conn.close()


def insert_check(
    db: str | Path,
    factor_code: str,
    check_code: str,
    *,
    quality_run_id: int | None = None,
    status: str = "PASS",
    severity: str = "WARNING",
    details: Mapping[str, Any] | None = None,
    rule_version: str | None = None,
) -> None:
    run_id = quality_run_id or rating_template().quality_run_id
    conn = _connect(db)
    try:
        if rule_version is None:
            row = conn.execute(
                "SELECT rule_version FROM factor_quality_runs WHERE id=?",
                (int(run_id),),
            ).fetchone()
            rule_version = str(row["rule_version"] if row else "2.1.4")
        conn.execute(
            """
            INSERT INTO factor_quality_checks(
              quality_run_id,factor_code,check_code,check_category,severity,
              result_status,actual_value,expected_value,affected_count,
              affected_dates_json,details_json,rule_version,created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                int(run_id),
                factor_code,
                check_code,
                "EXTRA_TEST_CHECK",
                severity,
                status,
                0.0,
                0.0,
                0,
                "[]",
                json.dumps(
                    dict(details or {}),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                str(rule_version),
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        sync_quality_report(conn, run_id)
        conn.commit()
    finally:
        conn.close()


def set_asof_evidence(
    db: str | Path,
    factor_code: str,
    *,
    status: str = "PASS",
    system_replay_available: bool,
    source_asof_evidence_complete: bool,
    quality_run_id: int | None = None,
) -> None:
    complete = bool(
        system_replay_available and source_asof_evidence_complete
    )
    update_check(
        db,
        factor_code,
        "ASOF002",
        quality_run_id=quality_run_id,
        status=status,
        details={
            "system_replay_available": system_replay_available,
            "source_asof_evidence_complete": source_asof_evidence_complete,
            "strict_historical_evidence_complete": complete,
            "strict_formal_asof_evidence_available": complete,
            "as_of_evidence_status": (
                "VERIFIED" if complete else "INSUFFICIENT_ASOF_EVIDENCE"
            ),
            "evidence_completeness": (
                "COMPLETE" if complete else "INSUFFICIENT"
            ),
            "reason_codes": (
                [] if complete else ["INSUFFICIENT_ASOF_EVIDENCE"]
            ),
            "mandatory_gaps": (
                [] if complete else ["SYNTHETIC_TEST_EVIDENCE_GAP"]
            ),
            "system_replay_blockers": (
                [] if system_replay_available else ["SYNTHETIC_TEST_GAP"]
            ),
            "source_asof_evidence_blockers": (
                [] if source_asof_evidence_complete else ["SYNTHETIC_TEST_GAP"]
            ),
        },
    )


def set_anomaly_classification(
    db: str | Path,
    factor_code: str,
    check_code: str,
    classification: str,
    *,
    quality_run_id: int | None = None,
) -> None:
    run_id = quality_run_id or rating_template().quality_run_id
    conn = _connect(db)
    try:
        row = conn.execute(
            """
            SELECT id, details_json FROM factor_quality_checks
            WHERE quality_run_id=? AND factor_code=? AND check_code=?
            ORDER BY id LIMIT 1
            """,
            (int(run_id), factor_code, check_code),
        ).fetchone()
        if row is None:
            raise AssertionError("anomaly check missing")
        details = _parse_json(row["details_json"], {})
        if not isinstance(details, dict):
            details = {}
        candidates = details.get("candidate_anomalies")
        if not isinstance(candidates, list):
            raise AssertionError("candidate_anomalies missing")
        for candidate in candidates:
            if isinstance(candidate, dict):
                candidate["preliminary_classification"] = classification
        conn.execute(
            "UPDATE factor_quality_checks SET details_json=? WHERE id=?",
            (
                json.dumps(
                    details, ensure_ascii=False, separators=(",", ":")
                ),
                int(row["id"]),
            ),
        )
        sync_quality_report(conn, run_id)
        conn.commit()
    finally:
        conn.close()


def _candidate_context(
    db: str | Path,
    *,
    factor_code: str,
    check_code: str,
    candidate_index: int,
    quality_run_id: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    run_id = quality_run_id or rating_template().quality_run_id
    conn = _connect(db)
    try:
        run = conn.execute(
            """
            SELECT fqr.rule_version, fqr.run_id,
                   fdr.catalog_version, fdr.construction_version
            FROM factor_quality_runs fqr
            LEFT JOIN factor_data_runs fdr ON fdr.run_id=fqr.run_id
            WHERE fqr.id=?
            """,
            (int(run_id),),
        ).fetchone()
        if run is None:
            raise AssertionError(f"quality run missing: {run_id}")
        check = conn.execute(
            """
            SELECT details_json FROM factor_quality_checks
            WHERE quality_run_id=? AND factor_code=? AND check_code=?
            ORDER BY id LIMIT 1
            """,
            (int(run_id), factor_code, check_code),
        ).fetchone()
        if check is None:
            raise AssertionError(
                f"check missing: {factor_code}/{check_code}"
            )
        details = _parse_json(check["details_json"], {})
        candidates = details.get("candidate_anomalies")
        if not isinstance(candidates, list) or not (
            0 <= candidate_index < len(candidates)
        ):
            raise AssertionError("candidate index out of range")
        identity = candidate_review_identity(
            factor_code=factor_code,
            check_code=check_code,
            check_details=details,
            candidate=candidates[candidate_index],
            rule_version=str(run["rule_version"]),
            construction_version=(
                str(run["construction_version"])
                if run["construction_version"] not in (None, "")
                else None
            ),
            factor_definition_version=(
                str(run["catalog_version"])
                if run["catalog_version"] not in (None, "")
                else None
            ),
        )
        return identity, details
    finally:
        conn.close()


def candidate_identity(
    db: str | Path,
    *,
    factor_code: str,
    check_code: str,
    candidate_index: int = 0,
    quality_run_id: int | None = None,
) -> dict[str, Any]:
    identity, _ = _candidate_context(
        db,
        factor_code=factor_code,
        check_code=check_code,
        candidate_index=candidate_index,
        quality_run_id=quality_run_id,
    )
    return identity


def complete_review_evidence(
    *,
    reason_code: str = "EXTREME_MOVE_CANDIDATE",
    evidence_reference: str = "INCIDENT-ANOM-001",
    review_version: str = REVIEW_VERSION,
) -> dict[str, str]:
    return {
        "evidence_reference": evidence_reference,
        "reason_code": reason_code,
        "review_version": review_version,
    }


def add_review(
    db: str | Path,
    *,
    factor_code: str,
    check_code: str = "ANOM002",
    candidate_index: int = 0,
    review_status: str,
    reviewed_at: str,
    reviewer: str | None = "reviewer-1",
    evidence: Any = AUTO_EVIDENCE,
    quality_run_id: int | None = None,
) -> dict[str, Any]:
    run_id = quality_run_id or rating_template().quality_run_id
    identity, _ = _candidate_context(
        db,
        factor_code=factor_code,
        check_code=check_code,
        candidate_index=candidate_index,
        quality_run_id=run_id,
    )
    if evidence is AUTO_EVIDENCE:
        evidence_payload = (
            None
            if review_status == "PENDING_REVIEW"
            else complete_review_evidence()
        )
    else:
        evidence_payload = evidence
    conn = _connect(db)
    try:
        return record_anomaly_review(
            conn,
            factor_code=factor_code,
            quality_run_id=run_id,
            check_code=check_code,
            observation_date=identity["observation_date"],
            original_return=identity["original_return"],
            rule_version=identity["rule_version"],
            construction_version=identity["construction_version"],
            factor_definition_version=identity["factor_definition_version"],
            detection_method=identity["detection_method"],
            period_label=identity["period_label"],
            metric_name=identity["metric_name"],
            metric_value=identity["metric_value"],
            threshold=identity["threshold"],
            history_window=identity["history_window"],
            detection_parameters=identity["detection_parameters_extra"],
            raw_evidence=identity["raw_evidence"],
            review_status=review_status,
            reviewer=reviewer,
            reviewed_at=reviewed_at,
            evidence=evidence_payload,
        )
    finally:
        conn.close()


def generated_factor_codes(db: str | Path) -> list[str]:
    conn = _connect(db)
    try:
        rows = conn.execute(
            """
            SELECT factor_code FROM factor_catalog
            WHERE series_status IN ('GENERATED','VERIFIED')
            ORDER BY factor_code
            """
        ).fetchall()
        return [str(row["factor_code"]) for row in rows]
    finally:
        conn.close()


def set_quality_run_factor_code(
    db: str | Path,
    factor_code: str | None,
    *,
    quality_run_id: int | None = None,
) -> None:
    run_id = quality_run_id or rating_template().quality_run_id
    conn = _connect(db)
    try:
        conn.execute(
            "UPDATE factor_quality_runs SET factor_code=? WHERE id=?",
            (factor_code, int(run_id)),
        )
        conn.commit()
    finally:
        conn.close()


def set_factor_versions(
    db: str | Path,
    *,
    catalog_version: str | None = None,
    construction_version: str | None = None,
) -> None:
    conn = _connect(db)
    try:
        conn.execute(
            """
            UPDATE factor_data_runs
            SET catalog_version=COALESCE(?, catalog_version),
                construction_version=COALESCE(?, construction_version)
            """,
            (catalog_version, construction_version),
        )
        conn.commit()
    finally:
        conn.close()


def clear_factor_versions(db: str | Path) -> None:
    conn = _connect(db)
    try:
        conn.execute(
            """
            UPDATE factor_data_runs
            SET catalog_version=NULL, construction_version=NULL
            """
        )
        conn.commit()
    finally:
        conn.close()


def set_quality_rule_version(db: str | Path, rule_version: str) -> None:
    conn = _connect(db)
    try:
        run = conn.execute(
            "SELECT report_json FROM factor_quality_runs WHERE id=?",
            (rating_template().quality_run_id,),
        ).fetchone()
        report = _parse_json(run["report_json"], {})
        if isinstance(report, dict):
            report["rule_version"] = rule_version
        conn.execute(
            "UPDATE factor_quality_runs SET rule_version=?, report_json=? WHERE id=?",
            (
                rule_version,
                json.dumps(
                    report, ensure_ascii=False, separators=(",", ":")
                ),
                rating_template().quality_run_id,
            ),
        )
        conn.execute(
            """
            UPDATE factor_quality_checks SET rule_version=?
            WHERE quality_run_id=?
            """,
            (rule_version, rating_template().quality_run_id),
        )
        conn.commit()
    finally:
        conn.close()


def set_quality_run_status(db: str | Path, status: str) -> None:
    conn = _connect(db)
    try:
        conn.execute(
            "UPDATE factor_quality_runs SET status=? WHERE id=?",
            (status, rating_template().quality_run_id),
        )
        conn.commit()
    finally:
        conn.close()


def mutate_report_factor_count(
    db: str | Path,
    factor_code: str,
    key: str,
    value: int,
) -> None:
    conn = _connect(db)
    try:
        row = conn.execute(
            "SELECT report_json FROM factor_quality_runs WHERE id=?",
            (rating_template().quality_run_id,),
        ).fetchone()
        report = _parse_json(row["report_json"], {})
        report["factors"][factor_code][key] = value
        conn.execute(
            "UPDATE factor_quality_runs SET report_json=? WHERE id=?",
            (
                json.dumps(report, ensure_ascii=False, separators=(",", ":")),
                rating_template().quality_run_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def count_rows(db: str | Path, table: str) -> int:
    conn = _connect(db)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


def insert_review_raw(
    db: str | Path,
    *,
    factor_code: str,
    check_code: str = "ANOM002",
    candidate_index: int = 0,
    review_status: str,
    reviewed_at: str,
    reviewer: str | None = "reviewer-1",
    evidence: Any = AUTO_EVIDENCE,
    quality_run_id: int | None = None,
    stored_quality_run_id: int | None = None,
    stored_factor_code: str | None = None,
    previous_review_id: int | None = None,
) -> dict[str, Any]:
    """Append a deliberately malformed review row for resolver tests.

    The production table is append-only, so tests cannot UPDATE an existing
    row to corrupt it.  This helper inserts the malformed event directly.
    """

    run_id = quality_run_id or rating_template().quality_run_id
    stored_run_id = stored_quality_run_id if stored_quality_run_id is not None else run_id
    stored_factor = stored_factor_code or factor_code
    identity, _ = _candidate_context(
        db,
        factor_code=factor_code,
        check_code=check_code,
        candidate_index=candidate_index,
        quality_run_id=run_id,
    )
    if evidence is AUTO_EVIDENCE:
        evidence_payload = (
            None
            if review_status == "PENDING_REVIEW"
            else complete_review_evidence()
        )
    else:
        evidence_payload = evidence
    history_window = identity["history_window"]
    evidence_json = (
        None
        if evidence_payload is None
        else json.dumps(
            evidence_payload, ensure_ascii=False, separators=(",", ":")
        )
    )
    conn = _connect(db)
    try:
        cursor = conn.execute(
            """
            INSERT INTO factor_quality_anomaly_reviews(
              anomaly_fingerprint,factor_code,construction_version,
              factor_definition_version,rule_version,check_code,
              detection_method,observation_date,period_label,original_return,
              metric_name,metric_value,threshold,history_window_json,
              quality_run_id,review_status,reviewer,reviewed_at,review_note,
              evidence_json,previous_review_id,created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identity["anomaly_fingerprint"],
                stored_factor,
                identity["construction_version"],
                identity["factor_definition_version"],
                identity["rule_version"],
                check_code,
                identity["detection_method"],
                identity["observation_date"],
                identity["period_label"],
                identity["original_return"],
                identity["metric_name"],
                identity["metric_value"],
                identity["threshold"],
                (
                    json.dumps(
                        history_window,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    if history_window is not None
                    else None
                ),
                stored_run_id,
                review_status,
                reviewer,
                reviewed_at,
                None,
                evidence_json,
                previous_review_id,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
        return {
            "id": int(cursor.lastrowid),
            "anomaly_fingerprint": identity["anomaly_fingerprint"],
            "review_status": review_status,
            "quality_run_id": int(stored_run_id),
            "reviewed_at": reviewed_at,
            "previous_review_id": previous_review_id,
            "factor_code": stored_factor,
        }
    finally:
        conn.close()


def get_check_details(
    db: str | Path,
    factor_code: str,
    check_code: str,
    *,
    quality_run_id: int | None = None,
) -> dict[str, Any]:
    run_id = quality_run_id or rating_template().quality_run_id
    conn = _connect(db)
    try:
        row = conn.execute(
            """
            SELECT details_json FROM factor_quality_checks
            WHERE quality_run_id=? AND factor_code=? AND check_code=?
            ORDER BY id LIMIT 1
            """,
            (int(run_id), factor_code, check_code),
        ).fetchone()
        if row is None:
            raise AssertionError(
                f"check missing: {factor_code}/{check_code}"
            )
        details = _parse_json(row["details_json"], {})
        return dict(details) if isinstance(details, dict) else {}
    finally:
        conn.close()
