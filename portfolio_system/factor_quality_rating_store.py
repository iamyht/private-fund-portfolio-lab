"""C3-2 factor-quality rating persistence and read-back service.

The calculation rules remain in :mod:`factor_quality_rating`.  This module
adds the append-only persistence layer for a C3-1 rating run and its factor
results.  It never writes the factor catalog, quality runs/checks, anomaly
reviews, snapshots or return series.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .factor_quality_engine import get_quality_run
from .factor_quality_rating import (
    RATING_RULE_VERSION,
    RatingRequestError,
    _date_only,
    _normalise_quality_run_id,
    _now_iso,
    build_factor_rating_data_digest,
    build_factor_rating_input_digest,
    calculate_all_factor_quality_ratings,
    calculate_factor_quality_rating,
)
from .integrate import OUT_DB


RATING_COMPUTATION_FAILED = "RATING_COMPUTATION_FAILED"
RATING_PERSISTENCE_FAILED = "RATING_PERSISTENCE_FAILED"
RATING_AUDIT_PERSISTENCE_FAILED = "RATING_AUDIT_PERSISTENCE_FAILED"
COMMIT_OUTCOME_UNKNOWN = "COMMIT_OUTCOME_UNKNOWN"
FACTOR_CATALOG_DRIFT = "FACTOR_CATALOG_DRIFT"

_JSON_FIELDS = (
    ("hard_failures", "hard_failures_json"),
    ("evidence_gaps", "evidence_gaps_json"),
    ("warnings", "warnings_json"),
    ("rating_reasons", "rating_reasons_json"),
    ("review_evidence", "review_evidence_json"),
)
_COUNT_FIELDS = (
    "passed_checks",
    "warning_checks",
    "failed_checks",
    "unassessed_checks",
    "na_checks",
)
_FLAG_FIELDS = (
    "system_replay_available",
    "source_asof_evidence_complete",
)


class RatingRunError(RuntimeError):
    """A rating run could not be completed or persisted.

    ``failure_type`` separates computation, primary persistence and the
    independent failed-run audit.  ``rating_run_id`` is the failed audit row
    when one was actually written; it is ``None`` when no audit row was
    persisted.  Cleanup and commit-verification errors are retained
    separately and never replace the primary failure.
    """

    def __init__(
        self,
        message: str,
        *,
        failure_type: str,
        rating_run_id: int | None = None,
        error_summary: str | None = None,
        cause: BaseException | None = None,
        rollback_error: BaseException | None = None,
        close_error: BaseException | None = None,
        audit_error: BaseException | None = None,
        attempted_rating_run_id: int | None = None,
        audit_attempted: bool = False,
        audit_outcome: str = "NOT_ATTEMPTED",
        attempted_audit_run_id: int | None = None,
        commit_verification_error: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.failure_type = failure_type
        self.rating_run_id = rating_run_id
        self.error_summary = error_summary
        self.cause = cause
        self.rollback_error = rollback_error
        self.close_error = close_error
        self.audit_error = audit_error
        self.attempted_rating_run_id = attempted_rating_run_id
        self.audit_attempted = bool(audit_attempted)
        self.audit_outcome = audit_outcome
        self.attempted_audit_run_id = attempted_audit_run_id
        self.commit_verification_error = commit_verification_error

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_type": self.failure_type,
            "rating_run_id": self.rating_run_id,
            "attempted_rating_run_id": self.attempted_rating_run_id,
            "error_summary": self.error_summary,
            "cause": None if self.cause is None else str(self.cause),
            "rollback_error": (
                None
                if self.rollback_error is None
                else str(self.rollback_error)
            ),
            "close_error": (
                None if self.close_error is None else str(self.close_error)
            ),
            "audit_error": (
                None if self.audit_error is None else str(self.audit_error)
            ),
            "audit_attempted": self.audit_attempted,
            "audit_outcome": self.audit_outcome,
            "attempted_audit_run_id": self.attempted_audit_run_id,
            "commit_verification_error": (
                None
                if self.commit_verification_error is None
                else str(self.commit_verification_error)
            ),
        }


class _RunValidationError(RuntimeError):
    """The calculated run is not a complete, internally consistent contract."""


@dataclass
class _FailurePlan:
    failure_type: str
    run_meta: dict[str, Any]
    detail: str
    cause: BaseException | None = None
    rollback_error: BaseException | None = None
    close_error: BaseException | None = None
    attempted_rating_run_id: int | None = None


class _CommitOutcomeUnknownError(RuntimeError):
    """COMMIT may or may not have completed and could not be verified."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        attempted_rating_run_id: int | None,
        cause: BaseException | None = None,
        rollback_error: BaseException | None = None,
        close_error: BaseException | None = None,
        verification_error: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.attempted_rating_run_id = attempted_rating_run_id
        self.cause = cause
        self.rollback_error = rollback_error
        self.close_error = close_error
        self.verification_error = verification_error


def _safe_rollback(conn: sqlite3.Connection | None) -> BaseException | None:
    if conn is None:
        return None
    try:
        conn.rollback()
        return None
    except Exception as exc:  # noqa: BLE001 - preserve cleanup failure
        return exc


def _safe_close(conn: sqlite3.Connection | None) -> BaseException | None:
    if conn is None:
        return None
    try:
        conn.close()
        return None
    except Exception as exc:  # noqa: BLE001 - preserve cleanup failure
        return exc


def _attach_cleanup_errors(
    exc: BaseException,
    rollback_error: BaseException | None,
    close_error: BaseException | None,
) -> None:
    if rollback_error is not None:
        try:
            setattr(exc, "rollback_error", rollback_error)
        except Exception:
            pass
    if close_error is not None:
        try:
            setattr(exc, "close_error", close_error)
        except Exception:
            pass


def _connect_write(db: str | Path) -> sqlite3.Connection:
    path = Path(db).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"数据库不存在: {path}")
    conn = sqlite3.connect(
        str(path),
        timeout=90,
        isolation_level=None,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=90000")
        _require_schema18(conn)
    except Exception:
        conn.close()
        raise
    return conn


def _connect_readonly(db: str | Path) -> sqlite3.Connection:
    path = Path(db).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"数据库不存在: {path}")
    conn = sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        timeout=30,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        _require_schema18(conn)
    except Exception:
        conn.close()
        raise
    return conn


def _require_schema18(conn: sqlite3.Connection) -> None:
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if "schema_version" not in tables:
        raise RuntimeError("Schema 18 尚未应用，数据库缺少 schema_version")
    max_version = conn.execute(
        "SELECT MAX(version) FROM schema_version"
    ).fetchone()[0]
    user_version = int(
        conn.execute("PRAGMA user_version").fetchone()[0] or 0
    )
    required = {
        "factor_quality_rating_runs",
        "factor_quality_rating_results",
    }
    if (
        max_version is None
        or int(max_version) < 18
        or user_version < 18
        or not required.issubset(tables)
    ):
        raise RuntimeError(
            "Schema 18 评级持久化表尚未应用；本服务不会自动迁移数据库"
        )


def _quality_row_for_run(
    conn: sqlite3.Connection,
    quality_run_id: int,
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT id, factor_code, rule_version
        FROM factor_quality_runs WHERE id=?
        """,
        (int(quality_run_id),),
    ).fetchone()
    if row is None:
        raise RatingRequestError(
            "指定的质量运行不存在，不能产生可追溯评级",
            code="QUALITY_RUN_NOT_FOUND",
        )
    return {key: row[key] for key in row.keys()}


def _catalog_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT factor_code, series_status
        FROM factor_catalog ORDER BY factor_code
        """
    ).fetchall()
    return {
        str(row["factor_code"]).strip().upper(): row["series_status"]
        for row in rows
    }


def _scope_for_quality_run(
    quality_row: Mapping[str, Any],
    catalog: Mapping[str, Any],
) -> tuple[str, str | None, set[str]]:
    factor_code = quality_row.get("factor_code")
    if factor_code is None:
        return "FULL", None, set(catalog)
    factor = str(factor_code).strip().upper()
    if not factor or factor not in catalog:
        raise RatingRequestError(
            "因子不在 factor_catalog 中",
            code="FACTOR_NOT_FOUND",
        )
    return "SINGLE", factor, {factor}


def _calculate_wrapper(
    *,
    scope: str,
    single_factor: str | None,
    as_of_text: str,
    quality_run_id: int,
    rating_rule_version: str,
    db_path: Path,
    rules_path: str | Path | None,
) -> dict[str, Any]:
    if scope == "SINGLE":
        result = calculate_factor_quality_rating(
            single_factor,
            as_of_text,
            quality_run_id,
            rating_rule_version,
            db=db_path,
            rules_path=rules_path,
        )
        input_digest = build_factor_rating_input_digest(
            as_of_date=str(result["as_of_date"]),
            quality_run_id=int(result["quality_run_id"]),
            quality_rule_version=str(result["quality_rule_version"]),
            rating_rule_version=str(result["rating_rule_version"]),
            results=[result],
        )
        return {
            "rating_run_id": None,
            "as_of_date": result["as_of_date"],
            "quality_run_id": int(result["quality_run_id"]),
            "rating_rule_version": result["rating_rule_version"],
            "quality_rule_version": result["quality_rule_version"],
            "generated_at": result["generated_at"],
            "input_digest": input_digest,
            "run_status": "SUCCESS",
            "error_summary": None,
            "results": [result],
        }
    return calculate_all_factor_quality_ratings(
        as_of_text,
        quality_run_id,
        rating_rule_version,
        db=db_path,
        rules_path=rules_path,
    )


def _empty_run_meta(
    *,
    as_of_text: str,
    quality_run_id: int,
    quality_row: Mapping[str, Any],
    rating_rule_version: str,
) -> dict[str, Any]:
    quality_rule_version = str(quality_row["rule_version"])
    return {
        "as_of_date": as_of_text,
        "quality_run_id": int(quality_run_id),
        "rating_rule_version": str(rating_rule_version),
        "quality_rule_version": quality_rule_version,
        "generated_at": _now_iso(),
        "input_digest": build_factor_rating_input_digest(
            as_of_date=as_of_text,
            quality_run_id=int(quality_run_id),
            quality_rule_version=quality_rule_version,
            rating_rule_version=str(rating_rule_version),
            results=[],
        ),
    }


def _wrapper_run_meta(
    wrapper: Mapping[str, Any],
    quality_row: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "as_of_date": str(wrapper.get("as_of_date") or ""),
        "quality_run_id": int(quality_row["id"]),
        "rating_rule_version": str(
            wrapper.get("rating_rule_version") or ""
        ),
        "quality_rule_version": str(
            wrapper.get("quality_rule_version") or ""
        ),
        "generated_at": str(wrapper.get("generated_at") or ""),
        "input_digest": str(wrapper.get("input_digest") or ""),
    }


def _json_array_text(value: Any, label: str) -> str:
    if not isinstance(value, list):
        raise _RunValidationError(f"{label} 必须是 JSON 数组")
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise _RunValidationError(
            f"{label} 无法序列化为 JSON: {exc}"
        ) from exc


def _flag_for_db(value: Any, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int) and value in (0, 1):
        return int(value)
    raise _RunValidationError(f"{label} 必须是布尔值或 NULL")


def _flag_from_db(value: Any) -> bool | None:
    if value is None:
        return None
    return bool(int(value))


def _optional_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _RunValidationError(f"{label} 必须是字符串或 NULL")
    return value


def _prepare_success(
    *,
    wrapper: Mapping[str, Any],
    quality_row: Mapping[str, Any],
    catalog: Mapping[str, Any],
    expected_factors: set[str],
    as_of_text: str,
    quality_run_id: int,
    db_path: Path,
) -> dict[str, Any]:
    status = str(wrapper.get("run_status") or "").upper()
    if status not in {"SUCCESS", "PARTIAL"}:
        raise _RunValidationError(f"unexpected run_status: {status}")
    if int(wrapper.get("quality_run_id") or 0) != quality_run_id:
        raise _RunValidationError("运行 quality_run_id 与请求不一致")
    run_as_of = str(wrapper.get("as_of_date") or "")
    if run_as_of != as_of_text:
        raise _RunValidationError("运行 as_of_date 与请求不一致")
    quality_rule_version = str(
        wrapper.get("quality_rule_version") or ""
    )
    if quality_rule_version != str(quality_row["rule_version"]):
        raise _RunValidationError("运行 quality_rule_version 与质量运行不一致")
    rating_rule_version = str(
        wrapper.get("rating_rule_version") or ""
    )
    if not rating_rule_version:
        raise _RunValidationError("运行 rating_rule_version 为空")
    generated_at = str(wrapper.get("generated_at") or "")
    if not generated_at:
        raise _RunValidationError("运行 generated_at 为空")
    input_digest = str(wrapper.get("input_digest") or "")
    if not input_digest.startswith("sha256:") or len(input_digest) != 71:
        raise _RunValidationError("运行 input_digest 格式无效")
    error_summary = wrapper.get("error_summary")
    if status == "SUCCESS":
        if error_summary not in (None, ""):
            raise _RunValidationError("SUCCESS 运行不能携带 error_summary")
        error_summary = None
    else:
        if (
            not isinstance(error_summary, str)
            or not error_summary.strip()
        ):
            raise _RunValidationError("PARTIAL 运行必须有 error_summary")
    raw_results = wrapper.get("results")
    if not isinstance(raw_results, list):
        raise _RunValidationError("运行 results 必须是列表")
    if len(raw_results) != len(expected_factors):
        raise _RunValidationError(
            "结果数量与质量运行范围不一致: "
            f"expected={len(expected_factors)} actual={len(raw_results)}"
        )
    actual_factors = {
        str(item.get("factor_id") or "").strip().upper()
        for item in raw_results
        if isinstance(item, Mapping)
    }
    if actual_factors != expected_factors:
        raise _RunValidationError("结果因子集合与质量运行范围不一致")
    if len(actual_factors) != len(raw_results):
        raise _RunValidationError("结果中存在重复或非法 factor_id")

    quality_payload = get_quality_run(quality_run_id, db=db_path)
    if not isinstance(quality_payload, Mapping):
        raise _RunValidationError("质量运行在持久化校验时不可读取")
    checks_by_factor: dict[str, list[Mapping[str, Any]]] = {}
    for check in quality_payload.get("checks") or []:
        if not isinstance(check, Mapping):
            continue
        factor = str(check.get("factor_code") or "").strip().upper()
        checks_by_factor.setdefault(factor, []).append(check)

    prepared_results: list[dict[str, Any]] = []
    for item in sorted(
        raw_results,
        key=lambda value: str(value.get("factor_id") or "").upper(),
    ):
        if not isinstance(item, Mapping):
            raise _RunValidationError("结果条目不是对象")
        factor = str(item.get("factor_id") or "").strip().upper()
        if factor not in expected_factors:
            raise _RunValidationError(f"结果因子不在范围: {factor}")
        if int(item.get("quality_run_id") or 0) != quality_run_id:
            raise _RunValidationError(f"结果 quality_run_id 不一致: {factor}")
        if str(item.get("as_of_date") or "") != run_as_of:
            raise _RunValidationError(f"结果 as_of_date 不一致: {factor}")
        if (
            str(item.get("rating_rule_version") or "")
            != rating_rule_version
        ):
            raise _RunValidationError(
                f"结果 rating_rule_version 不一致: {factor}"
            )
        if (
            str(item.get("quality_rule_version") or "")
            != quality_rule_version
        ):
            raise _RunValidationError(
                f"结果 quality_rule_version 不一致: {factor}"
            )
        if str(item.get("generated_at") or "") != generated_at:
            raise _RunValidationError(f"结果 generated_at 不一致: {factor}")
        rating = str(item.get("rating") or "").upper()
        if rating not in {"PASS", "WARNING", "FAIL", "UNASSESSED"}:
            raise _RunValidationError(f"非法评级: {rating}")

        counts: dict[str, int] = {}
        for field in _COUNT_FIELDS:
            value = item.get(field)
            if isinstance(value, bool) or not isinstance(value, int):
                raise _RunValidationError(f"{factor}.{field} 必须是非负整数")
            if value < 0:
                raise _RunValidationError(f"{factor}.{field} 必须是非负整数")
            counts[field] = value

        arrays: dict[str, Any] = {}
        for public_field, _db_field in _JSON_FIELDS:
            value = item.get(public_field)
            if not isinstance(value, list):
                raise _RunValidationError(
                    f"{factor}.{public_field} 必须是数组"
                )
            arrays[public_field] = value

        flags: dict[str, int | None] = {}
        for field in _FLAG_FIELDS:
            flags[field] = _flag_for_db(item.get(field), f"{factor}.{field}")

        factor_definition_version = _optional_text(
            item.get("factor_definition_version"),
            f"{factor}.factor_definition_version",
        )
        construction_version = _optional_text(
            item.get("construction_version"),
            f"{factor}.construction_version",
        )
        factor_series_status = catalog.get(factor)
        recomputed = build_factor_rating_data_digest(
            factor_id=factor,
            as_of_date=run_as_of,
            quality_run_id=quality_run_id,
            quality_rule_version=quality_rule_version,
            rating_rule_version=rating_rule_version,
            factor_definition_version=factor_definition_version,
            construction_version=construction_version,
            factor_series_status=factor_series_status,
            checks=checks_by_factor.get(factor, []),
            review_evidence=arrays["review_evidence"],
        )
        declared = str(item.get("data_digest") or "")
        if recomputed != declared:
            raise _RunValidationError(
                f"{factor} data_digest 与保存前复算不一致"
            )

        prepared_results.append(
            {
                "db": {
                    "factor_id": factor,
                    "quality_run_id": quality_run_id,
                    "rating": rating,
                    **counts,
                    "hard_failures_json": _json_array_text(
                        arrays["hard_failures"],
                        f"{factor}.hard_failures",
                    ),
                    "evidence_gaps_json": _json_array_text(
                        arrays["evidence_gaps"],
                        f"{factor}.evidence_gaps",
                    ),
                    "warnings_json": _json_array_text(
                        arrays["warnings"],
                        f"{factor}.warnings",
                    ),
                    "rating_reasons_json": _json_array_text(
                        arrays["rating_reasons"],
                        f"{factor}.rating_reasons",
                    ),
                    "review_evidence_json": _json_array_text(
                        arrays["review_evidence"],
                        f"{factor}.review_evidence",
                    ),
                    "data_digest": declared,
                    "factor_definition_version": factor_definition_version,
                    "construction_version": construction_version,
                    "factor_series_status": factor_series_status,
                    **flags,
                },
                "public": {
                    "factor_id": factor,
                    "quality_run_id": quality_run_id,
                    "rating": rating,
                    **counts,
                    "hard_failures": arrays["hard_failures"],
                    "evidence_gaps": arrays["evidence_gaps"],
                    "warnings": arrays["warnings"],
                    "rating_reasons": arrays["rating_reasons"],
                    "review_evidence": arrays["review_evidence"],
                    "data_digest": declared,
                    "factor_definition_version": factor_definition_version,
                    "construction_version": construction_version,
                    "factor_series_status": factor_series_status,
                    "system_replay_available": item.get(
                        "system_replay_available"
                    ),
                    "source_asof_evidence_complete": item.get(
                        "source_asof_evidence_complete"
                    ),
                },
            }
        )

    recomputed_input = build_factor_rating_input_digest(
        as_of_date=run_as_of,
        quality_run_id=quality_run_id,
        quality_rule_version=quality_rule_version,
        rating_rule_version=rating_rule_version,
        results=[item for item in raw_results],
    )
    if recomputed_input != input_digest:
        raise _RunValidationError("运行 input_digest 与保存前复算不一致")

    return {
        "run": {
            "as_of_date": run_as_of,
            "quality_run_id": quality_run_id,
            "rating_rule_version": rating_rule_version,
            "quality_rule_version": quality_rule_version,
            "generated_at": generated_at,
            "input_digest": input_digest,
            "run_status": status,
            "error_summary": error_summary,
        },
        "results": prepared_results,
    }


def _insert_prepared(
    conn: sqlite3.Connection,
    prepared: Mapping[str, Any],
) -> int:
    run = prepared["run"]
    cursor = conn.execute(
        """
        INSERT INTO factor_quality_rating_runs(
          as_of_date, quality_run_id, rating_rule_version,
          quality_rule_version, generated_at, input_digest,
          run_status, error_summary
        ) VALUES(?,?,?,?,?,?,?,?)
        """,
        (
            run["as_of_date"],
            int(run["quality_run_id"]),
            run["rating_rule_version"],
            run["quality_rule_version"],
            run["generated_at"],
            run["input_digest"],
            run["run_status"],
            run["error_summary"],
        ),
    )
    rating_run_id = int(cursor.lastrowid)
    for result in prepared["results"]:
        row = result["db"]
        conn.execute(
            """
            INSERT INTO factor_quality_rating_results(
              rating_run_id, factor_id, quality_run_id, rating,
              passed_checks, warning_checks, failed_checks,
              unassessed_checks, na_checks,
              hard_failures_json, evidence_gaps_json, warnings_json,
              rating_reasons_json, review_evidence_json,
              data_digest, factor_definition_version,
              construction_version, factor_series_status,
              system_replay_available, source_asof_evidence_complete
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                rating_run_id,
                row["factor_id"],
                int(row["quality_run_id"]),
                row["rating"],
                row["passed_checks"],
                row["warning_checks"],
                row["failed_checks"],
                row["unassessed_checks"],
                row["na_checks"],
                row["hard_failures_json"],
                row["evidence_gaps_json"],
                row["warnings_json"],
                row["rating_reasons_json"],
                row["review_evidence_json"],
                row["data_digest"],
                row["factor_definition_version"],
                row["construction_version"],
                row["factor_series_status"],
                row["system_replay_available"],
                row["source_asof_evidence_complete"],
            ),
        )
    return rating_run_id


def _public_run(
    prepared: Mapping[str, Any],
    rating_run_id: int,
) -> dict[str, Any]:
    payload = dict(prepared["run"])
    payload["rating_run_id"] = rating_run_id
    payload["results"] = [
        {
            **result["public"],
            "rating_run_id": rating_run_id,
        }
        for result in prepared["results"]
    ]
    return payload


_COMMIT_RUN_FIELDS = (
    "as_of_date",
    "quality_run_id",
    "rating_rule_version",
    "quality_rule_version",
    "generated_at",
    "input_digest",
    "run_status",
    "error_summary",
)
_COMMIT_RESULT_FIELDS = (
    "quality_run_id",
    "rating",
    "passed_checks",
    "warning_checks",
    "failed_checks",
    "unassessed_checks",
    "na_checks",
    "hard_failures",
    "evidence_gaps",
    "warnings",
    "rating_reasons",
    "review_evidence",
    "data_digest",
    "factor_definition_version",
    "construction_version",
    "factor_series_status",
    "system_replay_available",
    "source_asof_evidence_complete",
)


def _run_payload_matches(
    stored: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> bool:
    for field in _COMMIT_RUN_FIELDS:
        if stored.get(field) != expected.get(field):
            return False
    stored_results = {
        str(item.get("factor_id") or "").strip().upper(): item
        for item in stored.get("results") or []
        if isinstance(item, Mapping)
    }
    expected_results = {
        str(item.get("factor_id") or "").strip().upper(): item
        for item in expected.get("results") or []
        if isinstance(item, Mapping)
    }
    if set(stored_results) != set(expected_results):
        return False
    for factor, expected_item in expected_results.items():
        stored_item = stored_results[factor]
        for field in _COMMIT_RESULT_FIELDS:
            if stored_item.get(field) != expected_item.get(field):
                return False
    return True


def _verify_main_commit(
    path: Path,
    expected_payload: Mapping[str, Any],
) -> tuple[bool | None, str | None, BaseException | None]:
    try:
        stored = get_factor_quality_rating_run(
            int(expected_payload["rating_run_id"]),
            db=path,
        )
    except Exception as exc:  # noqa: BLE001 - outcome verification
        return None, f"无法读取提交后的运行记录: {exc}", exc
    if stored is None:
        return False, "提交后未找到该运行记录", None
    if _run_payload_matches(stored, expected_payload):
        return True, None, None
    return None, "存在同 ID 运行但运行/完整结果不匹配", None


def _verify_audit_commit(
    path: Path | str,
    audit_run_id: int,
    run_meta: Mapping[str, Any],
    summary: str,
) -> tuple[bool | None, str | None, BaseException | None]:
    try:
        stored = get_factor_quality_rating_run(audit_run_id, db=path)
    except Exception as exc:  # noqa: BLE001 - outcome verification
        return None, f"无法读取 FAILED 审计记录: {exc}", exc
    if stored is None:
        return False, "FAILED 审计提交后未找到记录", None
    expected = {
        "as_of_date": run_meta["as_of_date"],
        "quality_run_id": int(run_meta["quality_run_id"]),
        "rating_rule_version": run_meta["rating_rule_version"],
        "quality_rule_version": run_meta["quality_rule_version"],
        "generated_at": run_meta["generated_at"],
        "input_digest": run_meta["input_digest"],
        "run_status": "FAILED",
        "error_summary": summary,
    }
    if stored.get("results") or any(
        stored.get(field) != value
        for field, value in expected.items()
    ):
        return None, "FAILED 审计同 ID 记录不匹配", None
    return True, None, None


def _attempt_create(
    *,
    path: Path,
    quality_run_id: int,
    as_of_text: str,
    rating_rule_version: str,
    rules_path: str | Path | None,
) -> tuple[dict[str, Any] | None, _FailurePlan | None]:
    conn = _connect_write(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        quality_row = _quality_row_for_run(conn, quality_run_id)
        catalog = _catalog_snapshot(conn)
        scope, single_factor, expected_factors = _scope_for_quality_run(
            quality_row,
            catalog,
        )

        try:
            wrapper = _calculate_wrapper(
                scope=scope,
                single_factor=single_factor,
                as_of_text=as_of_text,
                quality_run_id=quality_run_id,
                rating_rule_version=rating_rule_version,
                db_path=path,
                rules_path=rules_path,
            )
        except RatingRequestError as exc:
            rollback_error = _safe_rollback(conn)
            close_error = _safe_close(conn)
            conn = None
            _attach_cleanup_errors(exc, rollback_error, close_error)
            raise
        except Exception as exc:  # noqa: BLE001 - classified failure
            plan = _FailurePlan(
                failure_type=RATING_COMPUTATION_FAILED,
                run_meta=_empty_run_meta(
                    as_of_text=as_of_text,
                    quality_run_id=quality_run_id,
                    quality_row=quality_row,
                    rating_rule_version=rating_rule_version,
                ),
                detail=f"{type(exc).__name__}: {exc}",
                cause=exc,
            )
            plan.rollback_error = _safe_rollback(conn)
            plan.close_error = _safe_close(conn)
            conn = None
            return None, plan

        status = str(wrapper.get("run_status") or "").upper()
        if status == "FAILED":
            detail = str(
                wrapper.get("error_summary")
                or "rating computation returned FAILED"
            )
            plan = _FailurePlan(
                failure_type=RATING_COMPUTATION_FAILED,
                run_meta=_wrapper_run_meta(wrapper, quality_row),
                detail=detail,
            )
            plan.rollback_error = _safe_rollback(conn)
            plan.close_error = _safe_close(conn)
            conn = None
            return None, plan

        rating_run_id: int | None = None
        try:
            prepared = _prepare_success(
                wrapper=wrapper,
                quality_row=quality_row,
                catalog=catalog,
                expected_factors=expected_factors,
                as_of_text=as_of_text,
                quality_run_id=quality_run_id,
                db_path=path,
            )
            rating_run_id = _insert_prepared(conn, prepared)
            public_payload = _public_run(prepared, rating_run_id)
        except RatingRequestError as exc:
            rollback_error = _safe_rollback(conn)
            close_error = _safe_close(conn)
            conn = None
            _attach_cleanup_errors(exc, rollback_error, close_error)
            raise
        except Exception as exc:  # noqa: BLE001 - classified failure
            plan = _FailurePlan(
                failure_type=RATING_PERSISTENCE_FAILED,
                run_meta=_wrapper_run_meta(wrapper, quality_row),
                detail=f"{type(exc).__name__}: {exc}",
                cause=exc,
                attempted_rating_run_id=rating_run_id,
            )
            plan.rollback_error = _safe_rollback(conn)
            plan.close_error = _safe_close(conn)
            conn = None
            return None, plan

        try:
            conn.commit()
        except Exception as commit_exc:  # noqa: BLE001 - commit may be uncertain
            rollback_error = _safe_rollback(conn)
            close_error = _safe_close(conn)
            conn = None
            committed, detail, verification_error = _verify_main_commit(
                path,
                public_payload,
            )
            if committed is True:
                return public_payload, None
            if committed is False:
                return None, _FailurePlan(
                    failure_type=RATING_PERSISTENCE_FAILED,
                    run_meta=_wrapper_run_meta(wrapper, quality_row),
                    detail=(
                        "COMMIT failed and run was not committed: "
                        f"{type(commit_exc).__name__}: {commit_exc}"
                    ),
                    cause=commit_exc,
                    rollback_error=rollback_error,
                    close_error=close_error,
                    attempted_rating_run_id=rating_run_id,
                )
            raise _CommitOutcomeUnknownError(
                f"COMMIT outcome unknown: {detail or 'unverified'}",
                stage="MAIN",
                attempted_rating_run_id=rating_run_id,
                cause=commit_exc,
                rollback_error=rollback_error,
                close_error=close_error,
                verification_error=verification_error,
            )
        return public_payload, None
    except Exception as exc:
        if conn is not None:
            rollback_error = _safe_rollback(conn)
            close_error = _safe_close(conn)
            conn = None
            _attach_cleanup_errors(exc, rollback_error, close_error)
        raise
    finally:
        if conn is not None:
            _safe_close(conn)


def _failure_summary(plan: _FailurePlan) -> str:
    detail = " ".join(str(plan.detail or "").split())
    parts = [f"{plan.failure_type}: {detail}"]
    if plan.rollback_error is not None:
        parts.append(f"rollback_error={plan.rollback_error}")
    if plan.close_error is not None:
        parts.append(f"close_error={plan.close_error}")
    return " | ".join(parts)[:4000]


def _write_failed_run_audit(
    db: str | Path,
    plan: _FailurePlan,
) -> int:
    summary = _failure_summary(plan)
    meta = plan.run_meta
    conn = _connect_write(db)
    audit_run_id: int | None = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """
            INSERT INTO factor_quality_rating_runs(
              as_of_date, quality_run_id, rating_rule_version,
              quality_rule_version, generated_at, input_digest,
              run_status, error_summary
            ) VALUES(?,?,?,?,?,?,?,?)
            """,
            (
                meta["as_of_date"],
                int(meta["quality_run_id"]),
                meta["rating_rule_version"],
                meta["quality_rule_version"],
                meta["generated_at"],
                meta["input_digest"],
                "FAILED",
                summary,
            ),
        )
        audit_run_id = int(cursor.lastrowid)
        try:
            conn.commit()
        except Exception as commit_exc:  # noqa: BLE001 - audit commit may be uncertain
            rollback_error = _safe_rollback(conn)
            close_error = _safe_close(conn)
            conn = None
            committed, detail, verification_error = _verify_audit_commit(
                db,
                audit_run_id,
                meta,
                summary,
            )
            if committed is True:
                return audit_run_id
            if committed is False:
                _attach_cleanup_errors(
                    commit_exc,
                    rollback_error,
                    close_error,
                )
                raise commit_exc
            raise _CommitOutcomeUnknownError(
                f"FAILED audit COMMIT outcome unknown: "
                f"{detail or 'unverified'}",
                stage="AUDIT",
                attempted_rating_run_id=audit_run_id,
                cause=commit_exc,
                rollback_error=rollback_error,
                close_error=close_error,
                verification_error=verification_error,
            )
        return audit_run_id
    except Exception as exc:
        if conn is not None:
            rollback_error = _safe_rollback(conn)
            close_error = _safe_close(conn)
            conn = None
            _attach_cleanup_errors(exc, rollback_error, close_error)
        raise
    finally:
        if conn is not None:
            _safe_close(conn)


def _raise_after_audit(
    db: str | Path,
    plan: _FailurePlan,
) -> None:
    summary = _failure_summary(plan)
    try:
        audit_run_id = _write_failed_run_audit(db, plan)
    except _CommitOutcomeUnknownError as audit_unknown:
        raise RatingRunError(
            "COMMIT_OUTCOME_UNKNOWN: 独立 FAILED 审计的 COMMIT 状态无法确认，"
            "不能伪称审计已写入或未写入: "
            f"{audit_unknown}",
            failure_type=COMMIT_OUTCOME_UNKNOWN,
            rating_run_id=None,
            error_summary=summary,
            cause=plan.cause,
            rollback_error=plan.rollback_error,
            close_error=plan.close_error,
            audit_error=audit_unknown.cause,
            attempted_rating_run_id=plan.attempted_rating_run_id,
            audit_attempted=True,
            audit_outcome="UNKNOWN",
            attempted_audit_run_id=audit_unknown.attempted_rating_run_id,
            commit_verification_error=audit_unknown.verification_error,
        ) from audit_unknown
    except Exception as audit_exc:  # noqa: BLE001 - explicit audit path
        raise RatingRunError(
            "独立 FAILED 审计写入失败，不能伪称已形成持久化审计记录: "
            f"{plan.failure_type} => {audit_exc}",
            failure_type=RATING_AUDIT_PERSISTENCE_FAILED,
            rating_run_id=None,
            error_summary=summary,
            cause=plan.cause,
            rollback_error=plan.rollback_error,
            close_error=plan.close_error,
            audit_error=audit_exc,
            attempted_rating_run_id=plan.attempted_rating_run_id,
            audit_attempted=True,
            audit_outcome="NOT_WRITTEN",
            attempted_audit_run_id=None,
            commit_verification_error=None,
        ) from audit_exc
    raise RatingRunError(
        f"{plan.failure_type}: {plan.detail} "
        f"(FAILED audit rating_run_id={audit_run_id})",
        failure_type=plan.failure_type,
        rating_run_id=audit_run_id,
        error_summary=summary,
        cause=plan.cause,
        rollback_error=plan.rollback_error,
        close_error=plan.close_error,
        audit_attempted=True,
        audit_outcome="WRITTEN",
        attempted_audit_run_id=audit_run_id,
        attempted_rating_run_id=plan.attempted_rating_run_id,
    )


def create_factor_quality_rating_run(
    quality_run_id: int,
    as_of_date: Any,
    rating_rule_version: str = RATING_RULE_VERSION,
    *,
    db: str | Path = OUT_DB,
    rules_path: str | Path | None = None,
) -> dict[str, Any]:
    """Calculate and atomically persist one rating run and all its results.

    The run scope is the quality run scope.  A full quality run persists all
    catalog factor results; a single-factor quality run persists one result.
    Request-level errors raise :class:`RatingRequestError` without a run.
    Computation/persistence failures attempt one independent, zero-result
    ``FAILED`` audit run and raise :class:`RatingRunError`.  If a COMMIT
    outcome cannot be determined, raises ``COMMIT_OUTCOME_UNKNOWN`` without
    writing a false FAILED audit or automatically retrying.
    """

    quality_run_id = _normalise_quality_run_id(quality_run_id)
    as_of_text = _date_only(as_of_date).isoformat()
    rating_rule_version = str(rating_rule_version)
    path = Path(db).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"数据库不存在: {path}")
    try:
        created, failure = _attempt_create(
            path=path,
            quality_run_id=quality_run_id,
            as_of_text=as_of_text,
            rating_rule_version=rating_rule_version,
            rules_path=rules_path,
        )
    except RatingRequestError:
        raise
    except _CommitOutcomeUnknownError as unknown:
        raise RatingRunError(
            f"{COMMIT_OUTCOME_UNKNOWN}: "
            f"{unknown}",
            failure_type=COMMIT_OUTCOME_UNKNOWN,
            rating_run_id=None,
            error_summary=f"{COMMIT_OUTCOME_UNKNOWN}: {unknown}",
            cause=unknown.cause,
            rollback_error=unknown.rollback_error,
            close_error=unknown.close_error,
            attempted_rating_run_id=unknown.attempted_rating_run_id,
            audit_attempted=False,
            audit_outcome="NOT_ATTEMPTED",
            commit_verification_error=unknown.verification_error,
        ) from unknown
    except RatingRunError:
        raise
    except Exception as exc:  # noqa: BLE001 - infrastructure failure
        raise RatingRunError(
            f"{RATING_PERSISTENCE_FAILED}: 无法开始评级持久化: {exc}",
            failure_type=RATING_PERSISTENCE_FAILED,
            rating_run_id=None,
            error_summary=f"{RATING_PERSISTENCE_FAILED}: {exc}",
            cause=exc,
            rollback_error=getattr(exc, "rollback_error", None),
            close_error=getattr(exc, "close_error", None),
            attempted_rating_run_id=None,
            audit_attempted=False,
            audit_outcome="NOT_ATTEMPTED",
        ) from exc
    if created is not None:
        return created
    if failure is None:
        raise RuntimeError("rating persistence produced no result")
    _raise_after_audit(path, failure)
    raise AssertionError("unreachable")


def _parse_json_array(value: Any) -> list[Any]:
    parsed = json.loads(value)
    if not isinstance(parsed, list):
        raise RuntimeError("stored rating JSON field is not an array")
    return parsed


def _read_result_row(
    row: sqlite3.Row,
    *,
    tolerate_invalid_json: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "rating_run_id": int(row["rating_run_id"]),
        "factor_id": row["factor_id"],
        "quality_run_id": int(row["quality_run_id"]),
        "rating": row["rating"],
    }
    for field in _COUNT_FIELDS:
        result[field] = int(row[field])
    invalid_json_fields: list[str] = []
    for public_field, db_field in _JSON_FIELDS:
        try:
            result[public_field] = _parse_json_array(row[db_field])
        except Exception:
            if not tolerate_invalid_json:
                raise
            result[public_field] = None
            invalid_json_fields.append(public_field)
    if invalid_json_fields:
        result["_invalid_json_fields"] = invalid_json_fields
    result.update(
        {
            "data_digest": row["data_digest"],
            "factor_definition_version": row["factor_definition_version"],
            "construction_version": row["construction_version"],
            "factor_series_status": row["factor_series_status"],
            "system_replay_available": _flag_from_db(
                row["system_replay_available"]
            ),
            "source_asof_evidence_complete": _flag_from_db(
                row["source_asof_evidence_complete"]
            ),
        }
    )
    return result


def get_factor_quality_rating_run(
    rating_run_id: int,
    *,
    db: str | Path = OUT_DB,
    tolerate_invalid_json: bool = False,
) -> dict[str, Any] | None:
    """Read one persisted rating run; never calculates or writes."""

    conn = _connect_readonly(db)
    try:
        run = conn.execute(
            "SELECT * FROM factor_quality_rating_runs WHERE rating_run_id=?",
            (int(rating_run_id),),
        ).fetchone()
        if run is None:
            return None
        results = conn.execute(
            """
            SELECT * FROM factor_quality_rating_results
            WHERE rating_run_id=? ORDER BY factor_id
            """,
            (int(rating_run_id),),
        ).fetchall()
    finally:
        conn.close()
    payload = {key: run[key] for key in run.keys()}
    payload["rating_run_id"] = int(payload["rating_run_id"])
    payload["quality_run_id"] = int(payload["quality_run_id"])
    payload["results"] = [
        _read_result_row(
            row,
            tolerate_invalid_json=tolerate_invalid_json,
        )
        for row in results
    ]
    return payload


def verify_factor_quality_rating_run_digests(
    rating_run_id: int,
    *,
    db: str | Path = OUT_DB,
    tolerate_invalid_json: bool = False,
) -> dict[str, Any]:
    """Recompute stored digests without consulting current reviews.

    Factor data digests use the stored ``review_evidence`` and the original
    quality-run check rows.  This makes later reviews affect only new rating
    runs, never the digest validity of a historical run.
    """

    run = get_factor_quality_rating_run(
        rating_run_id,
        db=db,
        tolerate_invalid_json=tolerate_invalid_json,
    )
    if run is None:
        raise LookupError(f"rating run not found: {rating_run_id}")
    quality_run_id = int(run["quality_run_id"])
    quality_payload = get_quality_run(quality_run_id, db=Path(db).resolve())
    checks_by_factor: dict[str, list[Mapping[str, Any]]] = {}
    if isinstance(quality_payload, Mapping):
        for check in quality_payload.get("checks") or []:
            if not isinstance(check, Mapping):
                continue
            factor = str(check.get("factor_code") or "").strip().upper()
            checks_by_factor.setdefault(factor, []).append(check)

    data_checks: list[dict[str, Any]] = []
    data_ok = True
    for result in run["results"]:
        factor = str(result["factor_id"]).strip().upper()
        if result.get("_invalid_json_fields"):
            data_ok = False
            data_checks.append(
                {
                    "factor_id": factor,
                    "declared_data_digest": result["data_digest"],
                    "recomputed_data_digest": None,
                    "data_digest_ok": False,
                    "invalid_json_fields": list(
                        result["_invalid_json_fields"]
                    ),
                }
            )
            continue
        recomputed = build_factor_rating_data_digest(
            factor_id=factor,
            as_of_date=run["as_of_date"],
            quality_run_id=quality_run_id,
            quality_rule_version=run["quality_rule_version"],
            rating_rule_version=run["rating_rule_version"],
            factor_definition_version=result[
                "factor_definition_version"
            ],
            construction_version=result["construction_version"],
            factor_series_status=result["factor_series_status"],
            checks=checks_by_factor.get(factor, []),
            review_evidence=result["review_evidence"],
        )
        ok = recomputed == result["data_digest"]
        data_ok = data_ok and ok
        data_checks.append(
            {
                "factor_id": factor,
                "declared_data_digest": result["data_digest"],
                "recomputed_data_digest": recomputed,
                "data_digest_ok": ok,
            }
        )

    recomputed_input = build_factor_rating_input_digest(
        as_of_date=run["as_of_date"],
        quality_run_id=quality_run_id,
        quality_rule_version=run["quality_rule_version"],
        rating_rule_version=run["rating_rule_version"],
        results=[
            {
                "factor_id": result["factor_id"],
                "data_digest": result["data_digest"],
            }
            for result in run["results"]
        ],
    )
    input_verifiable = True
    input_ok: bool | None = (
        recomputed_input == run["input_digest"]
    )
    if (
        run["run_status"] == "FAILED"
        and not run["results"]
        and not input_ok
    ):
        input_verifiable = False
        input_ok = None
    return {
        "rating_run_id": int(run["rating_run_id"]),
        "run_status": run["run_status"],
        "data_digests_ok": data_ok,
        "input_digest_ok": input_ok,
        "input_digest_verifiable": input_verifiable,
        "result_checks": data_checks,
        "quality_run_available": isinstance(quality_payload, Mapping),
    }


def verify_factor_quality_rating_run_consistency(
    rating_run_id: int,
    *,
    db: str | Path = OUT_DB,
    tolerate_invalid_json: bool = False,
) -> dict[str, Any]:
    """Read-only structural, result-set and digest consistency report.

    This function never writes, repairs or migrates.  It does not resolve
    current manual reviews; factor data digests use the stored
    ``review_evidence``.  Current factor-catalog evolution is reported as a
    separate ``FACTOR_CATALOG_DRIFT`` warning rather than historical data
    corruption.
    """

    issues: list[dict[str, Any]] = []

    def add_issue(
        code: str,
        message: str,
        *,
        severity: str = "ERROR",
        factor_id: str | None = None,
    ) -> None:
        item: dict[str, Any] = {
            "code": code,
            "severity": severity,
            "message": message,
        }
        if factor_id is not None:
            item["factor_id"] = factor_id
        issues.append(item)

    try:
        run = get_factor_quality_rating_run(
            rating_run_id,
            db=db,
            tolerate_invalid_json=tolerate_invalid_json,
        )
    except Exception as exc:  # noqa: BLE001 - invalid stored row
        add_issue(
            "INVALID_STORED_RUN",
            f"评级运行无法按存储结构读取: {type(exc).__name__}: {exc}",
        )
        return {
            "rating_run_id": int(rating_run_id),
            "run_status": None,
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
            "issues": issues,
        }
    if run is None:
        add_issue("RUN_NOT_FOUND", "评级运行不存在")
        return {
            "rating_run_id": int(rating_run_id),
            "run_status": None,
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
            "issues": issues,
        }

    run_status = str(run.get("run_status") or "")
    if run_status not in {"SUCCESS", "PARTIAL", "FAILED"}:
        add_issue("INVALID_RUN_STATUS", f"非法运行状态: {run_status!r}")
    error_summary = run.get("error_summary")
    if run_status == "SUCCESS" and error_summary not in (None, ""):
        add_issue("INVALID_ERROR_SUMMARY", "SUCCESS 运行不能携带错误摘要")
    if run_status in {"PARTIAL", "FAILED"} and (
        not isinstance(error_summary, str) or not error_summary.strip()
    ):
        add_issue("INVALID_ERROR_SUMMARY", "PARTIAL/FAILED 运行必须有错误摘要")

    results = list(run.get("results") or [])
    actual_factors = [
        str(item.get("factor_id") or "").strip().upper()
        for item in results
    ]
    duplicate_factors = sorted(
        {
            factor
            for factor in actual_factors
            if factor and actual_factors.count(factor) > 1
        }
    )
    if duplicate_factors:
        add_issue(
            "RESULT_DUPLICATE",
            f"结果中存在重复因子: {', '.join(duplicate_factors)}",
        )
    if run_status == "FAILED" and results:
        add_issue("FAILED_WITH_RESULTS", "FAILED 运行必须零结果")
    if run_status == "SUCCESS" and not results:
        add_issue("SUCCESS_WITHOUT_RESULTS", "SUCCESS 运行没有结果")
    if run_status == "PARTIAL" and not results:
        add_issue("PARTIAL_WITHOUT_RESULTS", "PARTIAL 运行没有结果")

    for item in results:
        factor = str(item.get("factor_id") or "").strip().upper()
        rating = str(item.get("rating") or "").upper()
        if rating not in {"PASS", "WARNING", "FAIL", "UNASSESSED"}:
            add_issue(
                "INVALID_RATING",
                f"非法评级: {rating!r}",
                factor_id=factor,
            )
        for field in _COUNT_FIELDS:
            value = item.get(field)
            if isinstance(value, bool) or not isinstance(value, int):
                add_issue(
                    "INVALID_CHECK_COUNT",
                    f"{field} 不是整数",
                    factor_id=factor,
                )
            elif value < 0:
                add_issue(
                    "INVALID_CHECK_COUNT",
                    f"{field} 为负数: {value}",
                    factor_id=factor,
                )
        for public_field, _db_field in _JSON_FIELDS:
            if not isinstance(item.get(public_field), list):
                add_issue(
                    "INVALID_JSON_FIELD",
                    f"{public_field} 不是数组",
                    factor_id=factor,
                )
        if int(item.get("quality_run_id") or 0) != int(run["quality_run_id"]):
            add_issue(
                "RESULT_QUALITY_RUN_MISMATCH",
                "结果 quality_run_id 与父运行不一致",
                factor_id=factor,
            )

    quality_run_id = int(run["quality_run_id"])
    quality_payload = get_quality_run(
        quality_run_id,
        db=Path(db).resolve(),
    )
    if not isinstance(quality_payload, Mapping):
        add_issue(
            "PARENT_QUALITY_RUN_MISSING",
            f"父质量运行不存在: {quality_run_id}",
        )
    elif str(quality_payload.get("rule_version") or "") != str(
        run.get("quality_rule_version") or ""
    ):
        add_issue(
            "QUALITY_RULE_VERSION_MISMATCH",
            "运行 quality_rule_version 与父质量运行不一致",
        )

    catalog: dict[str, Any] | None
    try:
        catalog_conn = _connect_readonly(db)
        try:
            catalog = _catalog_snapshot(catalog_conn)
        finally:
            _safe_close(catalog_conn)
    except Exception as exc:  # noqa: BLE001 - catalog unavailable
        catalog = None
        add_issue(
            "CATALOG_UNAVAILABLE",
            f"当前因子目录不可读: {type(exc).__name__}: {exc}",
        )

    scope = "FULL"
    quality_factor: str | None = None
    expected_factors: set[str] | None = None
    if isinstance(quality_payload, Mapping) and quality_payload.get(
        "factor_code"
    ) is not None:
        scope = "SINGLE"
        quality_factor = str(quality_payload["factor_code"]).strip().upper()
        expected_factors = {quality_factor} if quality_factor else set()
    elif catalog is not None:
        expected_factors = set(catalog)

    digest_result: dict[str, Any] | None = None
    data_digests_ok: bool | None = None
    input_digest_ok: bool | None = None
    input_digest_verifiable: bool | None = None
    try:
        digest_result = verify_factor_quality_rating_run_digests(
            rating_run_id,
            db=db,
            tolerate_invalid_json=tolerate_invalid_json,
        )
        data_digests_ok = bool(digest_result.get("data_digests_ok"))
        input_digest_ok = digest_result.get("input_digest_ok")
        input_digest_verifiable = digest_result.get(
            "input_digest_verifiable"
        )
        for check in digest_result.get("result_checks") or []:
            if not check.get("data_digest_ok"):
                add_issue(
                    "DATA_DIGEST_MISMATCH",
                    f"{check.get('factor_id')} data_digest 复算不一致",
                    factor_id=str(check.get("factor_id") or ""),
                )
    except Exception as exc:  # noqa: BLE001 - invalid stored row/digest
        add_issue(
            "DIGEST_VERIFICATION_ERROR",
            f"摘要复核无法完成: {type(exc).__name__}: {exc}",
        )

    actual_set = set(actual_factors)
    if (
        run_status in {"SUCCESS", "PARTIAL"}
        and scope == "SINGLE"
        and expected_factors is not None
    ):
        missing = sorted(expected_factors - actual_set)
        extra = sorted(actual_set - expected_factors)
        if missing or extra:
            add_issue(
                "QUALITY_RUN_SCOPE_MISMATCH",
                "结果因子集合与单因子质量运行范围不一致",
            )
        for factor in missing:
            add_issue(
                "RESULT_MISSING",
                f"缺少质量运行范围内的因子结果: {factor}",
                factor_id=factor,
            )
        for factor in extra:
            add_issue(
                "RESULT_EXTRA",
                f"出现质量运行范围外的因子结果: {factor}",
                factor_id=factor,
            )
        if catalog is not None and quality_factor not in catalog:
            add_issue(
                FACTOR_CATALOG_DRIFT,
                f"单因子运行的质量因子已不在当前目录: {quality_factor}",
                severity="WARNING",
                factor_id=quality_factor,
            )
    elif (
        run_status in {"SUCCESS", "PARTIAL"}
        and scope == "FULL"
        and results
    ):
        current_factors = set(catalog or {})
        missing = sorted(current_factors - actual_set)
        extra = sorted(actual_set - current_factors)
        if catalog is not None and (missing or extra):
            if input_digest_ok is True:
                add_issue(
                    FACTOR_CATALOG_DRIFT,
                    "结果集合与当前因子目录不同，但保存的 input_digest 与结果自洽；"
                    "按目录漂移处理，不判定历史结果损坏",
                    severity="WARNING",
                )
            else:
                add_issue(
                    "RESULT_SET_MISMATCH",
                    "结果集合与当前目录不同，且 input_digest 不能证明结果集自洽",
                )
                for factor in missing:
                    add_issue(
                        "RESULT_MISSING",
                        f"缺少结果因子: {factor}",
                        factor_id=factor,
                    )
                for factor in extra:
                    add_issue(
                        "RESULT_EXTRA",
                        f"额外结果因子: {factor}",
                        factor_id=factor,
                    )

    series_status_differences: list[dict[str, Any]] = []
    if catalog is not None and run_status in {"SUCCESS", "PARTIAL"}:
        for item in results:
            factor = str(item.get("factor_id") or "").strip().upper()
            if factor not in catalog:
                continue
            stored_status = item.get("factor_series_status")
            current_status = catalog.get(factor)
            if stored_status != current_status:
                series_status_differences.append(
                    {
                        "factor_id": factor,
                        "stored_series_status": stored_status,
                        "current_series_status": current_status,
                    }
                )
                add_issue(
                    FACTOR_CATALOG_DRIFT,
                    f"{factor} 的 factor_series_status 与当前目录不同",
                    severity="WARNING",
                    factor_id=factor,
                )

    if run_status in {"SUCCESS", "PARTIAL"} and input_digest_ok is False:
        add_issue(
            "INPUT_DIGEST_MISMATCH",
            "运行 input_digest 与已存结果复算不一致",
        )
    if (
        run_status in {"SUCCESS", "PARTIAL"}
        and input_digest_verifiable is False
    ):
        add_issue(
            "INPUT_DIGEST_UNVERIFIABLE",
            "非 FAILED 运行的 input_digest 无法复核",
        )

    current_catalog_factors = sorted(catalog or {})
    actual_sorted = sorted(actual_set)
    scope_expected = (
        sorted(expected_factors)
        if expected_factors is not None
        else current_catalog_factors
    )
    factors_only_in_current_catalog = (
        sorted(set(current_catalog_factors) - actual_set)
        if scope == "FULL"
        else []
    )
    catalog_factors_not_in_scope = (
        sorted(set(current_catalog_factors) - set(scope_expected))
        if scope == "SINGLE"
        else []
    )
    catalog_drift_details = {
        "scope": scope,
        "current_catalog_factors": current_catalog_factors,
        "scope_expected_factors": scope_expected,
        "result_factors": actual_sorted,
        "factors_only_in_current_catalog": factors_only_in_current_catalog,
        "catalog_factors_not_in_scope": catalog_factors_not_in_scope,
        "factors_only_in_results": sorted(
            actual_set - set(current_catalog_factors)
        ),
        "series_status_differences": series_status_differences,
        "input_digest_consistent": input_digest_ok,
    }
    integrity_ok = not any(
        issue.get("severity") == "ERROR" for issue in issues
    )
    return {
        "rating_run_id": int(run["rating_run_id"]),
        "run_status": run_status,
        "integrity_ok": integrity_ok,
        "catalog_drift": any(
            issue.get("code") == FACTOR_CATALOG_DRIFT
            for issue in issues
        ),
        "quality_run_scope_mismatch": any(
            issue.get("code") == "QUALITY_RUN_SCOPE_MISMATCH"
            for issue in issues
        ),
        "result_count": len(results),
        "data_digests_ok": data_digests_ok,
        "input_digest_ok": input_digest_ok,
        "input_digest_verifiable": input_digest_verifiable,
        "expected_factors": scope_expected,
        "actual_factors": actual_sorted,
        "catalog_drift_details": catalog_drift_details,
        "issues": issues,
    }
