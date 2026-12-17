"""Read-only C3-2-3 HTTP/service API for persisted factor quality ratings.

This module only reads persisted rating data.  It never calculates ratings,
runs quality checks, resolves current manual reviews, migrates databases or
writes rows.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from .factor_quality_engine import get_quality_run
from .factor_quality_rating_store import (
    FACTOR_CATALOG_DRIFT,
    get_factor_quality_rating_run,
    verify_factor_quality_rating_run_consistency,
)
from .integrate import OUT_DB
from .migrations import CURRENT_SCHEMA_VERSION


API_VERSION = "v5"
ASIA_SHANGHAI = timezone(timedelta(hours=8))
RUN_STATUSES = ("SUCCESS", "PARTIAL", "FAILED")
RATINGS = ("PASS", "WARNING", "FAIL", "UNASSESSED")
INTEGRITY_STATUSES = (
    "VALID",
    "WARNING",
    "ERROR",
    "INSUFFICIENT_EVIDENCE",
    "NOT_CHECKED",
)

INSUFFICIENT_EVIDENCE_CODES = {
    "INVALID_STORED_RUN",
    "PARENT_QUALITY_RUN_MISSING",
    "CATALOG_UNAVAILABLE",
    "DIGEST_VERIFICATION_ERROR",
    "INPUT_DIGEST_UNVERIFIABLE",
}

STATUS_SEMANTICS = {
    "run_status": {
        "SUCCESS": "运行完成，所有应有因子都有结果；因子评级仍可为 UNASSESSED",
        "PARTIAL": "运行部分失败，范围结果仍齐全；异常因子为 UNASSESSED",
        "FAILED": "运行级失败，零结果；不是因子评级",
    },
    "stored_rating": {
        "PASS": "数据库保存的 PASS",
        "WARNING": "数据库保存的 WARNING",
        "FAIL": "数据库保存的 FAIL",
        "UNASSESSED": "数据库保存的 UNASSESSED",
    },
    "effective_rating": {
        "PASS": "读取完整性复核后允许展示的 PASS",
        "WARNING": "读取完整性复核后允许展示的 WARNING",
        "FAIL": "读取完整性复核后允许展示的 FAIL",
        "UNASSESSED": "读取完整性复核后允许展示的 UNASSESSED",
    },
    "integrity_status": {
        "VALID": "完整性复核通过",
        "WARNING": "仅存在不阻断警告，如目录漂移",
        "ERROR": "已确认的运行或结果完整性错误",
        "INSUFFICIENT_EVIDENCE": "必要证据缺失或不可读，无法完成复核",
        "NOT_CHECKED": "默认未执行完整复核，不等于通过",
    },
}


class RatingReadError(ValueError):
    """Base error for read-only rating API errors."""

    status = 400
    code = "INVALID_INPUT"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        self.details = dict(details or {})

    def payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "api_version": API_VERSION,
            "read_only": True,
            "code": self.code,
            "error": str(self),
        }
        payload.update(self.details)
        return payload


class RatingSchemaUnavailableError(RatingReadError):
    status = 503
    code = "RATING_SCHEMA_NOT_AVAILABLE"


class RatingDbUnavailableError(RatingReadError):
    status = 503
    code = "RATING_DB_UNAVAILABLE"


class RatingNotFoundError(RatingReadError):
    status = 404
    code = "RUN_NOT_FOUND"


def _not_found(code: str, message: str) -> RatingNotFoundError:
    return RatingNotFoundError(message, code=code, status=404)


def _invalid(message: str) -> RatingReadError:
    return RatingReadError(message, code="INVALID_INPUT", status=400)


def _normalise_factor(value: Any) -> str:
    text = str(value or "").strip().upper()
    if not text:
        raise _invalid("factor_id 不能为空")
    return text


def _normalise_factor_optional(value: Any) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    return _normalise_factor(value)


def _parse_int(
    value: Any,
    label: str,
    *,
    minimum: int | None = None,
) -> int:
    if isinstance(value, bool):
        raise _invalid(f"{label} 必须是整数")
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise _invalid(f"{label} 必须是整数") from exc
    if minimum is not None and number < minimum:
        raise _invalid(f"{label} 必须 >= {minimum}")
    return number


def _parse_filter_int(value: Any, label: str) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    return _parse_int(value, label, minimum=1)


def _parse_date(value: Any, label: str) -> date | None:
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise _invalid(f"{label} 必须是 YYYY-MM-DD") from exc


def _parse_generated_at(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ASIA_SHANGHAI)
    return parsed.astimezone(ASIA_SHANGHAI)


def _day_cutoff(value: date) -> datetime:
    return datetime.combine(
        value + timedelta(days=1),
        time.min,
        tzinfo=ASIA_SHANGHAI,
    )


def _before_cutoff(value: Any, cutoff: datetime) -> bool:
    parsed = _parse_generated_at(value)
    return parsed is not None and parsed < cutoff


def _connect(db: str | Path) -> tuple[sqlite3.Connection, Path]:
    path = Path(db).resolve()
    if not path.is_file():
        raise RatingDbUnavailableError(f"数据库文件不存在: {path}")
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            path.as_uri() + "?mode=ro",
            uri=True,
            timeout=60,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=60000")
        conn.execute("PRAGMA foreign_keys=ON")
        _require_schema(conn)
        return conn, path
    except RatingReadError:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        raise
    except sqlite3.Error as exc:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        raise RatingDbUnavailableError(f"评级数据库不可读: {exc}") from exc


def _require_schema(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    required = {
        "factor_quality_rating_runs",
        "factor_quality_rating_results",
    }
    if version < int(CURRENT_SCHEMA_VERSION) or not required <= tables:
        raise RatingSchemaUnavailableError(
            "评级只读 API 需要 Schema 18",
            details={"schema_version": version},
        )


def _catalog_map(conn: sqlite3.Connection) -> dict[str, Any] | None:
    try:
        rows = conn.execute(
            "SELECT factor_code, series_status FROM factor_catalog"
        ).fetchall()
    except sqlite3.Error:
        return None
    return {
        str(row["factor_code"]).strip().upper(): row["series_status"]
        for row in rows
    }


def _factor_catalog_status(
    catalog: Mapping[str, Any] | None,
    factor_id: str,
) -> str:
    if catalog is None:
        return "UNKNOWN"
    return "ACTIVE" if factor_id in catalog else "RETIRED"


def _run_scope(
    conn: sqlite3.Connection,
    quality_run_id: int,
) -> tuple[str, str | None]:
    try:
        row = conn.execute(
            "SELECT factor_code FROM factor_quality_runs WHERE id=?",
            (int(quality_run_id),),
        ).fetchone()
    except sqlite3.Error:
        return "UNKNOWN", None
    if row is None:
        return "UNKNOWN", None
    factor_code = row["factor_code"]
    if factor_code is None or str(factor_code).strip() == "":
        return "FULL", None
    return "SINGLE", str(factor_code).strip().upper()


def _factor_count(
    scope: str,
    catalog: Mapping[str, Any] | None,
) -> int | None:
    if scope == "SINGLE":
        return 1
    if scope == "FULL" and catalog is not None:
        return len(catalog)
    return None


def _factor_exists(
    conn: sqlite3.Connection,
    factor_id: str,
    catalog: Mapping[str, Any] | None,
) -> bool:
    if catalog is not None and factor_id in catalog:
        return True
    try:
        row = conn.execute(
            """
            SELECT 1 FROM factor_quality_rating_results WHERE factor_id=?
            UNION ALL
            SELECT 1 FROM factor_quality_runs WHERE factor_code=?
            UNION ALL
            SELECT 1 FROM factor_quality_checks WHERE factor_code=?
            LIMIT 1
            """,
            (factor_id, factor_id, factor_id),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _issue_status(issue: Mapping[str, Any]) -> str:
    if str(issue.get("severity") or "").upper() == "WARNING":
        return "WARNING"
    if str(issue.get("code") or "") in INSUFFICIENT_EVIDENCE_CODES:
        return "INSUFFICIENT_EVIDENCE"
    return "ERROR"


def _status_from_issues(issues: list[Mapping[str, Any]]) -> str:
    statuses = {_issue_status(issue) for issue in issues}
    if "ERROR" in statuses:
        return "ERROR"
    if "INSUFFICIENT_EVIDENCE" in statuses:
        return "INSUFFICIENT_EVIDENCE"
    if "WARNING" in statuses:
        return "WARNING"
    return "VALID"


def _run_level_issues(
    issues: list[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    return [issue for issue in issues if not issue.get("factor_id")]


def _factor_issues(
    issues: list[Mapping[str, Any]],
    factor_id: str,
) -> list[Mapping[str, Any]]:
    return [
        issue
        for issue in issues
        if str(issue.get("factor_id") or "").strip().upper()
        == factor_id
    ]


def _result_status(
    issues: list[Mapping[str, Any]],
    factor_id: str,
) -> str:
    return _status_from_issues(
        _run_level_issues(issues) + _factor_issues(issues, factor_id)
    )


def _integrity_summary(
    issues: list[Mapping[str, Any]],
    status: str,
    *,
    checked: bool = True,
) -> dict[str, Any]:
    if not checked:
        return {"checked": False, "status": "NOT_CHECKED"}
    return {
        "checked": True,
        "status": status,
        "integrity_ok": status in {"VALID", "WARNING"},
        "catalog_drift": any(
            issue.get("code") == FACTOR_CATALOG_DRIFT
            for issue in issues
        ),
        "issue_count": len(issues),
        "issue_codes": sorted(
            {
                str(issue.get("code"))
                for issue in issues
                if issue.get("code")
            }
        ),
    }


def _effective_rating(stored: str, status: str) -> str:
    if status in {"ERROR", "INSUFFICIENT_EVIDENCE"}:
        return "UNASSESSED"
    return stored


def _result_payload(
    run: Mapping[str, Any],
    issues: list[Mapping[str, Any]],
    factor_id: str,
    catalog: Mapping[str, Any] | None,
    *,
    include_evidence: bool = False,
) -> dict[str, Any] | None:
    selected = None
    for item in run.get("results") or []:
        if str(item.get("factor_id") or "").strip().upper() == factor_id:
            selected = item
            break
    if selected is None:
        return None
    status = _result_status(issues, factor_id)
    scoped_issues = (
        _run_level_issues(issues) + _factor_issues(issues, factor_id)
    )
    stored = str(selected.get("rating") or "")
    payload: dict[str, Any] = {
        "factor_id": factor_id,
        "has_persisted_rating": True,
        "factor_catalog_status": _factor_catalog_status(
            catalog,
            factor_id,
        ),
        "quality_run_id": int(selected["quality_run_id"]),
        "stored_rating": stored,
        "effective_rating": _effective_rating(stored, status),
        "integrity_status": status,
        "integrity_summary": _integrity_summary(
            scoped_issues,
            status,
        ),
        "passed_checks": selected.get("passed_checks"),
        "warning_checks": selected.get("warning_checks"),
        "failed_checks": selected.get("failed_checks"),
        "unassessed_checks": selected.get("unassessed_checks"),
        "na_checks": selected.get("na_checks"),
        "data_digest": selected.get("data_digest"),
        "factor_definition_version": selected.get(
            "factor_definition_version"
        ),
        "construction_version": selected.get("construction_version"),
        "factor_series_status": selected.get("factor_series_status"),
        "system_replay_available": selected.get("system_replay_available"),
        "source_asof_evidence_complete": selected.get(
            "source_asof_evidence_complete"
        ),
    }
    if include_evidence:
        payload.update(
            {
                "hard_failures": selected.get("hard_failures"),
                "evidence_gaps": selected.get("evidence_gaps"),
                "warnings": selected.get("warnings"),
                "rating_reasons": selected.get("rating_reasons"),
                "review_evidence": selected.get("review_evidence"),
            }
        )
    return payload


def _rating_counts(
    results: list[Mapping[str, Any]],
    key: str,
) -> dict[str, int]:
    counts = {rating: 0 for rating in RATINGS}
    for result in results:
        value = str(result.get(key) or "")
        if value in counts:
            counts[value] += 1
    return counts


def _run_summary(
    run: Mapping[str, Any],
    issues: list[Mapping[str, Any]],
    scope: str,
    scope_factor: str | None,
    catalog: Mapping[str, Any] | None,
    result_payloads: list[Mapping[str, Any]],
) -> dict[str, Any]:
    status = _status_from_issues(issues)
    data_digests = {
        str(item.get("factor_id") or "").strip().upper(): item.get(
            "data_digest"
        )
        for item in run.get("results") or []
    }
    payload: dict[str, Any] = {
        "rating_run_id": int(run["rating_run_id"]),
        "as_of_date": run["as_of_date"],
        "quality_run_id": int(run["quality_run_id"]),
        "rating_rule_version": run["rating_rule_version"],
        "quality_rule_version": run["quality_rule_version"],
        "generated_at": run["generated_at"],
        "input_digest": run["input_digest"],
        "data_digests": data_digests,
        "run_status": run["run_status"],
        "error_summary": run.get("error_summary"),
        "factor_count": _factor_count(scope, catalog),
        "result_count": len(run.get("results") or []),
        "run_scope": scope,
        "scope_factor": scope_factor,
    }
    if result_payloads:
        payload["rating_counts"] = _rating_counts(
            result_payloads,
            "effective_rating",
        )
        payload["stored_rating_counts"] = _rating_counts(
            result_payloads,
            "stored_rating",
        )
    else:
        payload["rating_counts"] = _rating_counts(
            list(run.get("results") or []),
            "rating",
        )
        payload["stored_rating_counts"] = dict(payload["rating_counts"])
    payload["integrity_status"] = status
    payload["integrity_summary"] = _integrity_summary(issues, status)
    return payload


def _single_run_summary(run_summary: Mapping[str, Any]) -> dict[str, Any]:
    fields = (
        "rating_run_id",
        "as_of_date",
        "quality_run_id",
        "rating_rule_version",
        "quality_rule_version",
        "generated_at",
        "input_digest",
        "data_digests",
        "run_status",
        "error_summary",
        "factor_count",
        "result_count",
        "run_scope",
        "scope_factor",
    )
    return {field: run_summary.get(field) for field in fields}


def _raw_run_metadata(
    conn: sqlite3.Connection,
    run_id: int,
) -> dict[str, Any] | None:
    try:
        row = conn.execute(
            "SELECT * FROM factor_quality_rating_runs WHERE rating_run_id=?",
            (run_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    payload = {key: row[key] for key in row.keys()}
    payload["results"] = []
    return payload


def _inspect_run(
    conn: sqlite3.Connection,
    db: str | Path,
    run_id: int,
    catalog: Mapping[str, Any] | None,
) -> dict[str, Any]:
    raw_error = False
    try:
        run = get_factor_quality_rating_run(
            run_id,
            db=db,
            tolerate_invalid_json=True,
        )
    except Exception:
        raw_error = True
        run = _raw_run_metadata(conn, run_id)
    if run is None:
        raise _not_found("RUN_NOT_FOUND", f"评级运行不存在: {run_id}")
    if raw_error:
        report = {
            "rating_run_id": int(run_id),
            "run_status": run.get("run_status"),
            "integrity_ok": False,
            "catalog_drift": False,
            "quality_run_scope_mismatch": False,
            "result_count": None,
            "data_digests_ok": None,
            "input_digest_ok": None,
            "input_digest_verifiable": None,
            "expected_factors": [],
            "actual_factors": [],
            "catalog_drift_details": {},
            "issues": [
                {
                    "code": "INVALID_STORED_RUN",
                    "severity": "ERROR",
                    "message": "评级运行无法按存储结构读取",
                }
            ],
        }
    else:
        report = verify_factor_quality_rating_run_consistency(
            run_id,
            db=db,
            tolerate_invalid_json=True,
        )
    scope, scope_factor = _run_scope(
        conn,
        int(run["quality_run_id"]),
    )
    issues = list(report.get("issues") or [])
    result_payloads: list[dict[str, Any]] = []
    full_result_payloads: list[dict[str, Any]] = []
    for item in run.get("results") or []:
        factor = str(item.get("factor_id") or "").strip().upper()
        payload = _result_payload(run, issues, factor, catalog)
        if payload is not None:
            result_payloads.append(payload)
        full_payload = _result_payload(
            run,
            issues,
            factor,
            catalog,
            include_evidence=True,
        )
        if full_payload is not None:
            full_result_payloads.append(full_payload)
    summary = _run_summary(
        run,
        issues,
        scope,
        scope_factor,
        catalog,
        result_payloads,
    )
    return {
        "run": run,
        "report": report,
        "issues": issues,
        "scope": scope,
        "scope_factor": scope_factor,
        "results": result_payloads,
        "full_results": full_result_payloads,
        "run_summary": summary,
    }


def _selection(
    *,
    mode: str,
    as_of_date: date | None,
    rating_run_id: int | None = None,
) -> dict[str, Any]:
    cutoff = _day_cutoff(as_of_date) if as_of_date is not None else None
    return {
        "mode": mode,
        "rating_run_id": rating_run_id,
        "as_of_date": as_of_date.isoformat() if as_of_date else None,
        "cutoff_field": "generated_at",
        "cutoff_at": (
            cutoff.isoformat(timespec="seconds")
            if cutoff is not None
            else None
        ),
    }


def _candidate_result_rows(
    conn: sqlite3.Connection,
    *,
    factor_id: str | None = None,
) -> list[Mapping[str, Any]]:
    clauses = ["r.run_status IN ('SUCCESS', 'PARTIAL')"]
    params: list[Any] = []
    if factor_id is not None:
        clauses.append("rr.factor_id=?")
        params.append(factor_id)
    where = " AND ".join(clauses)
    return conn.execute(
        f"""
        SELECT rr.rating_run_id, rr.factor_id,
               r.as_of_date, r.generated_at
        FROM factor_quality_rating_results rr
        JOIN factor_quality_rating_runs r
          ON r.rating_run_id = rr.rating_run_id
        WHERE {where}
        ORDER BY rr.factor_id, r.as_of_date DESC, rr.rating_run_id DESC
        """,
        params,
    ).fetchall()


def _select_current_rows(
    conn: sqlite3.Connection,
    *,
    factor_id: str | None,
    as_of_date: date | None,
    cutoff: datetime | None,
) -> list[tuple[int, str]]:
    selected: dict[str, tuple[int, str]] = {}
    for row in _candidate_result_rows(conn, factor_id=factor_id):
        factor = str(row["factor_id"]).strip().upper()
        if factor in selected:
            continue
        if cutoff is not None and not _before_cutoff(
            row["generated_at"],
            cutoff,
        ):
            continue
        if as_of_date is not None and str(row["as_of_date"]) > as_of_date.isoformat():
            continue
        selected[factor] = (int(row["rating_run_id"]), factor)
    return sorted(selected.values(), key=lambda item: item[1])


def _select_single_row(
    conn: sqlite3.Connection,
    factor_id: str,
    *,
    as_of_date: date | None,
    cutoff: datetime | None,
) -> tuple[int, str] | None:
    for row in _candidate_result_rows(conn, factor_id=factor_id):
        if cutoff is not None and not _before_cutoff(
            row["generated_at"],
            cutoff,
        ):
            continue
        if as_of_date is not None and str(row["as_of_date"]) > as_of_date.isoformat():
            continue
        return int(row["rating_run_id"]), factor_id
    return None


def list_current_factor_quality_ratings(
    *,
    factor_id: str | None = None,
    effective_rating: str | None = None,
    as_of_date: str | date | None = None,
    db: str | Path = OUT_DB,
) -> dict[str, Any]:
    factor_filter = _normalise_factor_optional(factor_id)
    rating_filter = (
        str(effective_rating).strip().upper()
        if effective_rating not in (None, "")
        else None
    )
    if rating_filter and rating_filter not in RATINGS:
        raise _invalid(f"effective_rating 无效: {effective_rating}")
    as_of = _parse_date(as_of_date, "as_of_date")
    cutoff = _day_cutoff(as_of) if as_of is not None else None

    conn, path = _connect(db)
    try:
        catalog = _catalog_map(conn)
        selected = _select_current_rows(
            conn,
            factor_id=factor_filter,
            as_of_date=as_of,
            cutoff=cutoff,
        )
        inspections: dict[int, dict[str, Any]] = {}
        rows: list[dict[str, Any]] = []
        for run_id, factor in selected:
            inspection = inspections.get(run_id)
            if inspection is None:
                inspection = _inspect_run(
                    conn,
                    path,
                    run_id,
                    catalog,
                )
                inspections[run_id] = inspection
            result = next(
                (
                    item
                    for item in inspection["results"]
                    if item["factor_id"] == factor
                ),
                None,
            )
            if result is None:
                continue
            if (
                rating_filter is not None
                and result["effective_rating"] != rating_filter
            ):
                continue
            run_summary = inspection["run_summary"]
            rows.append(
                {
                    "factor_id": factor,
                    "has_persisted_rating": True,
                    "factor_catalog_status": result[
                        "factor_catalog_status"
                    ],
                    "rating_run_id": run_summary["rating_run_id"],
                    "as_of_date": run_summary["as_of_date"],
                    "quality_run_id": run_summary["quality_run_id"],
                    "run_status": run_summary["run_status"],
                    "stored_rating": result["stored_rating"],
                    "effective_rating": result["effective_rating"],
                    "integrity_status": result["integrity_status"],
                    "integrity_summary": result["integrity_summary"],
                    "run_integrity_status": run_summary[
                        "integrity_status"
                    ],
                    "rating_rule_version": run_summary[
                        "rating_rule_version"
                    ],
                    "quality_rule_version": run_summary[
                        "quality_rule_version"
                    ],
                    "generated_at": run_summary["generated_at"],
                    "counts": {
                        "passed_checks": result["passed_checks"],
                        "warning_checks": result["warning_checks"],
                        "failed_checks": result["failed_checks"],
                        "unassessed_checks": result[
                            "unassessed_checks"
                        ],
                        "na_checks": result["na_checks"],
                    },
                }
            )
    finally:
        conn.close()
    return {
        "api_version": API_VERSION,
        "read_only": True,
        "selection": {
            **_selection(
                mode="LATEST_FACTOR_RESULT",
                as_of_date=as_of,
            ),
            "order": ["as_of_date DESC", "rating_run_id DESC"],
        },
        "filters": {
            "factor_id": factor_filter,
            "effective_rating": rating_filter,
            "as_of_date": as_of.isoformat() if as_of else None,
        },
        "total": len(rows),
        "rows": rows,
        "status_semantics": STATUS_SEMANTICS,
    }


def _selection_for_factor(
    conn: sqlite3.Connection,
    path: Path,
    factor_id: str,
    *,
    rating_run_id: int | None,
    as_of_date: date | None,
    catalog: Mapping[str, Any] | None,
) -> dict[str, Any]:
    cutoff = _day_cutoff(as_of_date) if as_of_date is not None else None
    if rating_run_id is not None:
        inspection = _inspect_run(conn, path, rating_run_id, catalog)
        run = inspection["run"]
        scope = inspection["scope"]
        scope_factor = inspection["scope_factor"]
        result = next(
            (
                item
                for item in inspection["full_results"]
                if item["factor_id"] == factor_id
            ),
            None,
        )
        if result is None:
            if not _factor_exists(conn, factor_id, catalog):
                raise _not_found(
                    "FACTOR_NOT_FOUND",
                    f"因子不存在: {factor_id}",
                )
            if (
                scope == "SINGLE"
                and scope_factor is not None
                and scope_factor != factor_id
            ):
                raise _not_found(
                    "FACTOR_NOT_IN_RUN_SCOPE",
                    f"因子 {factor_id} 不在运行范围",
                )
            reason = (
                "RUN_STATUS_FAILED"
                if str(run.get("run_status") or "") == "FAILED"
                else "RESULT_MISSING"
            )
            return {
                "selection": _selection(
                    mode="EXACT_RUN",
                    as_of_date=None,
                    rating_run_id=rating_run_id,
                ),
                "run": _single_run_summary(inspection["run_summary"]),
                "result": None,
                "result_absent_reason": reason,
                "integrity": inspection["report"],
                "inspection": inspection,
            }
        return {
            "selection": _selection(
                mode="EXACT_RUN",
                as_of_date=None,
                rating_run_id=rating_run_id,
            ),
            "run": _single_run_summary(inspection["run_summary"]),
            "result": result,
            "result_absent_reason": None,
            "integrity": inspection["report"],
            "inspection": inspection,
        }

    selected = _select_single_row(
        conn,
        factor_id,
        as_of_date=as_of_date,
        cutoff=cutoff,
    )
    if selected is None:
        if not _factor_exists(conn, factor_id, catalog):
            raise _not_found(
                "FACTOR_NOT_FOUND",
                f"因子不存在: {factor_id}",
            )
        raise _not_found(
            "RATING_NOT_FOUND",
            f"因子没有符合条件的评级结果: {factor_id}",
        )
    run_id, _ = selected
    inspection = _inspect_run(conn, path, run_id, catalog)
    result = next(
        (
            item
            for item in inspection["full_results"]
            if item["factor_id"] == factor_id
        ),
        None,
    )
    if result is None:
        raise _not_found(
            "RATING_NOT_FOUND",
            f"因子没有符合条件的评级结果: {factor_id}",
        )
    mode = "AS_OF" if as_of_date is not None else "CURRENT"
    return {
        "selection": _selection(
            mode=mode,
            as_of_date=as_of_date,
        ),
        "run": _single_run_summary(inspection["run_summary"]),
        "result": result,
        "result_absent_reason": None,
        "integrity": inspection["report"],
        "inspection": inspection,
    }


def get_factor_quality_rating(
    factor_id: str,
    *,
    rating_run_id: int | str | None = None,
    as_of_date: str | date | None = None,
    db: str | Path = OUT_DB,
) -> dict[str, Any]:
    factor = _normalise_factor(factor_id)
    if rating_run_id not in (None, "") and as_of_date not in (None, ""):
        raise _invalid("rating_run_id 与 as_of_date 不能同时提供")
    run_filter = (
        _parse_int(rating_run_id, "rating_run_id", minimum=1)
        if rating_run_id not in (None, "")
        else None
    )
    as_of = _parse_date(as_of_date, "as_of_date")
    conn, path = _connect(db)
    try:
        catalog = _catalog_map(conn)
        selected = _selection_for_factor(
            conn,
            path,
            factor,
            rating_run_id=run_filter,
            as_of_date=as_of,
            catalog=catalog,
        )
    finally:
        conn.close()
    return {
        "api_version": API_VERSION,
        "read_only": True,
        "factor_id": factor,
        "selection": selected["selection"],
        "run": selected["run"],
        "result": selected["result"],
        **(
            {"result_absent_reason": selected["result_absent_reason"]}
            if selected["result_absent_reason"] is not None
            else {}
        ),
        "integrity": selected["integrity"],
        "status_semantics": STATUS_SEMANTICS,
    }


def list_factor_quality_rating_runs(
    *,
    limit: int | str = 50,
    offset: int | str = 0,
    run_status: str | None = None,
    factor_id: str | None = None,
    quality_run_id: int | str | None = None,
    as_of_from: str | date | None = None,
    as_of_to: str | date | None = None,
    rating_rule_version: str | None = None,
    db: str | Path = OUT_DB,
) -> dict[str, Any]:
    page_limit = _parse_int(limit, "limit", minimum=1)
    if page_limit > 200:
        raise _invalid("limit 不能超过 200")
    page_offset = _parse_int(offset, "offset", minimum=0)
    status_filter = (
        str(run_status).strip().upper()
        if run_status not in (None, "")
        else None
    )
    if status_filter and status_filter not in RUN_STATUSES:
        raise _invalid(f"run_status 无效: {run_status}")
    factor_filter = _normalise_factor_optional(factor_id)
    quality_filter = _parse_filter_int(quality_run_id, "quality_run_id")
    from_date = _parse_date(as_of_from, "as_of_from")
    to_date = _parse_date(as_of_to, "as_of_to")
    if from_date and to_date and from_date > to_date:
        raise _invalid("as_of_from 不能晚于 as_of_to")
    rule_filter = (
        str(rating_rule_version).strip()
        if rating_rule_version not in (None, "")
        else None
    )

    clauses: list[str] = []
    params: list[Any] = []
    if status_filter:
        clauses.append("r.run_status=?")
        params.append(status_filter)
    if quality_filter is not None:
        clauses.append("r.quality_run_id=?")
        params.append(quality_filter)
    if from_date:
        clauses.append("r.as_of_date >= ?")
        params.append(from_date.isoformat())
    if to_date:
        clauses.append("r.as_of_date <= ?")
        params.append(to_date.isoformat())
    if rule_filter:
        clauses.append("r.rating_rule_version=?")
        params.append(rule_filter)
    if factor_filter:
        clauses.append(
            """
            EXISTS (
              SELECT 1 FROM factor_quality_runs q
              WHERE q.id=r.quality_run_id
                AND (q.factor_code IS NULL OR q.factor_code=?)
            )
            """
        )
        params.append(factor_filter)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    conn, _path = _connect(db)
    try:
        catalog = _catalog_map(conn)
        total = int(
            conn.execute(
                f"""
                SELECT COUNT(*) FROM factor_quality_rating_runs r
                {where}
                """,
                params,
            ).fetchone()[0]
        )
        rows = conn.execute(
            f"""
            SELECT r.*,
              q.factor_code AS quality_factor_code,
              q.id AS quality_run_joined_id,
              (SELECT COUNT(*) FROM factor_quality_rating_results rr
               WHERE rr.rating_run_id=r.rating_run_id) AS result_count
            FROM factor_quality_rating_runs r
            LEFT JOIN factor_quality_runs q ON q.id=r.quality_run_id
            {where}
            ORDER BY r.rating_run_id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, page_limit, page_offset],
        ).fetchall()
    finally:
        conn.close()

    payload_rows: list[dict[str, Any]] = []
    for row in rows:
        quality_factor = row["quality_factor_code"]
        if row["quality_run_joined_id"] is None:
            scope = "UNKNOWN"
            scope_factor = None
        elif quality_factor is None or str(quality_factor).strip() == "":
            scope = "FULL"
            scope_factor = None
        else:
            scope = "SINGLE"
            scope_factor = str(quality_factor).strip().upper()
        payload_rows.append(
            {
                "rating_run_id": int(row["rating_run_id"]),
                "as_of_date": row["as_of_date"],
                "quality_run_id": int(row["quality_run_id"]),
                "rating_rule_version": row["rating_rule_version"],
                "quality_rule_version": row["quality_rule_version"],
                "generated_at": row["generated_at"],
                "run_status": row["run_status"],
                "result_count": int(row["result_count"]),
                "factor_count": _factor_count(scope, catalog),
                "error_summary": row["error_summary"],
                "run_scope": scope,
                "scope_factor": scope_factor,
                "integrity_status": "NOT_CHECKED",
                "integrity_summary": {
                    "checked": False,
                    "status": "NOT_CHECKED",
                },
            }
        )
    return {
        "api_version": API_VERSION,
        "read_only": True,
        "filters": {
            "run_status": status_filter,
            "factor_id": factor_filter,
            "quality_run_id": quality_filter,
            "as_of_from": from_date.isoformat() if from_date else None,
            "as_of_to": to_date.isoformat() if to_date else None,
            "rating_rule_version": rule_filter,
        },
        "limit": page_limit,
        "offset": page_offset,
        "total": total,
        "has_more": page_offset + len(payload_rows) < total,
        "rows": payload_rows,
        "status_semantics": STATUS_SEMANTICS,
    }


def get_factor_quality_rating_run_detail(
    rating_run_id: int | str,
    *,
    db: str | Path = OUT_DB,
) -> dict[str, Any]:
    run_filter = _parse_int(rating_run_id, "rating_run_id", minimum=1)
    conn, path = _connect(db)
    try:
        catalog = _catalog_map(conn)
        inspection = _inspect_run(conn, path, run_filter, catalog)
    finally:
        conn.close()
    summary = inspection["run_summary"]
    return {
        "api_version": API_VERSION,
        "read_only": True,
        "run": summary,
        "result_count": summary["result_count"],
        "results": inspection["results"],
        "integrity": inspection["report"],
        "status_semantics": STATUS_SEMANTICS,
    }


def explain_factor_quality_rating(
    factor_id: str,
    *,
    rating_run_id: int | str | None = None,
    as_of_date: str | date | None = None,
    db: str | Path = OUT_DB,
) -> dict[str, Any]:
    factor = _normalise_factor(factor_id)
    if rating_run_id not in (None, "") and as_of_date not in (None, ""):
        raise _invalid("rating_run_id 与 as_of_date 不能同时提供")
    run_filter = (
        _parse_int(rating_run_id, "rating_run_id", minimum=1)
        if rating_run_id not in (None, "")
        else None
    )
    as_of = _parse_date(as_of_date, "as_of_date")
    conn, path = _connect(db)
    try:
        catalog = _catalog_map(conn)
        selected = _selection_for_factor(
            conn,
            path,
            factor,
            rating_run_id=run_filter,
            as_of_date=as_of,
            catalog=catalog,
        )
        inspection = selected["inspection"]
        quality_run_id = int(inspection["run_summary"]["quality_run_id"])
        quality = get_quality_run(
            quality_run_id,
            db=path,
        )
        quality_checks: list[dict[str, Any]] = []
        if isinstance(quality, Mapping):
            quality_checks = [
                dict(item)
                for item in quality.get("checks") or []
                if str(item.get("factor_code") or "").strip().upper()
                == factor
            ]
    finally:
        conn.close()
    quality_summary = None
    if isinstance(quality, Mapping):
        quality_summary = {
            "id": quality.get("id"),
            "factor_code": quality.get("factor_code"),
            "check_type": quality.get("check_type"),
            "as_of_date": quality.get("as_of_date"),
            "rule_version": quality.get("rule_version"),
            "status": quality.get("status"),
            "total_checks": quality.get("total_checks"),
            "passed_checks": quality.get("passed_checks"),
            "warning_checks": quality.get("warning_checks"),
            "failed_checks": quality.get("failed_checks"),
        }
    return {
        "api_version": API_VERSION,
        "read_only": True,
        "factor_id": factor,
        "selection": selected["selection"],
        "run": selected["run"],
        "result": selected["result"],
        **(
            {"result_absent_reason": selected["result_absent_reason"]}
            if selected["result_absent_reason"] is not None
            else {}
        ),
        "explanation": {
            "quality_run": quality_summary,
            "quality_run_available": isinstance(quality, Mapping),
            "quality_checks": quality_checks,
            "quality_check_count": len(quality_checks),
        },
        "integrity": selected["integrity"],
        "status_semantics": STATUS_SEMANTICS,
    }
