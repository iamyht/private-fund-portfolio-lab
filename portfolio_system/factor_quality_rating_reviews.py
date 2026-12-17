"""Historical anomaly-review resolution for C3 factor quality ratings.

This module is read-only.  It resolves the latest eligible review for an
anomaly fingerprint at a rating as-of date, and exposes the deterministic
identity mapping from a quality-check anomaly candidate to its review
fingerprint.  The review table itself remains append-only and is never
modified here.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from .factor_quality_governance import (
    ANOMALY_REVIEW_STATUSES,
    build_anomaly_fingerprint,
)
from .integrate import OUT_DB


ANOMALY_CHECK_CODES = ("ANOM001", "ANOM002", "ANOM003")
ASIA_SHANGHAI = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class AnomalyReviewResult:
    """Resolved review state for one candidate anomaly fingerprint.

    ``valid`` and ``has_eligible_review`` are deliberately separate from
    ``semantic_status``.  A malformed eligible review must not silently fall
    back to an older record or to a PASS.
    """

    fingerprint: str
    as_of_date: str
    has_eligible_review: bool
    valid: bool
    is_default_pending: bool
    review_id: int | None = None
    review_status: str | None = None
    semantic_status: str | None = None
    reviewer: str | None = None
    reviewed_at: str | None = None
    evidence_reference: str | None = None
    reason_code: str | None = None
    review_version: str | None = None
    quality_run_id: int | None = None
    previous_review_id: int | None = None
    factor_code: str | None = None
    missing_fields: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def evidence(self) -> dict[str, Any]:
        """Return the eight-field QF005 review evidence shape."""

        return {
            "fingerprint": self.fingerprint,
            "review_id": self.review_id,
            "review_status": self.review_status,
            "reviewer": self.reviewer,
            "reviewed_at": self.reviewed_at,
            "evidence_reference": self.evidence_reference,
            "reason_code": self.reason_code,
            "review_version": self.review_version,
        }


def _connect_ro(db: str | Path = OUT_DB) -> sqlite3.Connection:
    path = Path(db).resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    conn = sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=30
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _as_of_date(value: Any) -> date:
    parsed = pd.Timestamp(value)
    if pd.isna(parsed):
        raise ValueError("as_of_date 无效")
    if parsed.tzinfo is not None:
        parsed = parsed.tz_convert("Asia/Shanghai")
    return parsed.date()


def _parse_reviewed_at(value: Any) -> datetime | None:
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
    return parsed


def _cutoff(as_of: date) -> datetime:
    """End-of-day inclusive boundary for the rating as-of date."""

    return datetime.combine(
        as_of + timedelta(days=1), time.min, tzinfo=ASIA_SHANGHAI
    )


def _row_dict(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    return {key: row[key] for key in row.keys()}


def _parse_evidence_json(value: Any) -> tuple[dict[str, Any], str | None]:
    if value in (None, ""):
        return {}, None
    if isinstance(value, Mapping):
        return dict(value), None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}, "evidence_json_unreadable"
    if not isinstance(parsed, Mapping):
        return {}, "evidence_json_not_object"
    return dict(parsed), None


def _semantic_status(
    review_status: str,
    reason_code: str | None,
) -> str:
    if review_status == "PENDING_REVIEW":
        return "PENDING_REVIEW"
    if review_status == "UNRESOLVED":
        # UNKNOWN_CAUSE is a semantic state, not a Schema 17 review_status.
        return "UNKNOWN_CAUSE" if reason_code == "UNKNOWN_CAUSE" else "UNRESOLVED"
    if review_status == "CONFIRMED_DATA_ERROR":
        return "CONFIRMED_DATA_ERROR"
    if review_status == "CONFIRMED_MARKET_EVENT":
        return "CONFIRMED_MARKET_EVENT"
    return ""


def resolve_anomaly_review(
    fingerprint: str,
    as_of_date: Any,
    *,
    db: str | Path = OUT_DB,
    conn: sqlite3.Connection | None = None,
    factor_code: str | None = None,
) -> AnomalyReviewResult:
    """Resolve the latest eligible anomaly review at ``as_of_date``.

    Only reviews with ``reviewed_at`` strictly before the end of the as-of
    date (Asia/Shanghai) are eligible.  Future reviews are ignored.  The
    latest eligible record is selected by ``reviewed_at DESC, id DESC`` and
    must be structurally valid; an invalid latest record yields an invalid
    result rather than falling back to an older record.
    """

    fingerprint = str(fingerprint or "").strip()
    if not fingerprint:
        return AnomalyReviewResult(
            fingerprint="",
            as_of_date=str(as_of_date),
            has_eligible_review=False,
            valid=False,
            is_default_pending=False,
            missing_fields=("fingerprint",),
        )
    as_of = _as_of_date(as_of_date)
    as_of_text = as_of.isoformat()
    cutoff = _cutoff(as_of)
    owned_connection = conn is None
    if owned_connection:
        conn = _connect_ro(db)
    assert conn is not None
    try:
        rows = [
            _row_dict(row)
            for row in conn.execute(
                """
                SELECT * FROM factor_quality_anomaly_reviews
                WHERE anomaly_fingerprint=?
                ORDER BY id
                """,
                (fingerprint,),
            ).fetchall()
        ]
        parsed_rows: list[tuple[dict[str, Any], datetime | None]] = []
        invalid_time_rows: list[dict[str, Any]] = []
        for row in rows:
            parsed_time = _parse_reviewed_at(row.get("reviewed_at"))
            if parsed_time is None:
                invalid_time_rows.append(row)
            parsed_rows.append((row, parsed_time))

        if invalid_time_rows:
            chosen = invalid_time_rows[-1]
            return AnomalyReviewResult(
                fingerprint=fingerprint,
                as_of_date=as_of_text,
                has_eligible_review=True,
                valid=False,
                is_default_pending=False,
                review_id=chosen.get("id"),
                review_status=chosen.get("review_status"),
                reviewer=chosen.get("reviewer"),
                reviewed_at=chosen.get("reviewed_at"),
                quality_run_id=chosen.get("quality_run_id"),
                previous_review_id=chosen.get("previous_review_id"),
                factor_code=chosen.get("factor_code"),
                missing_fields=("reviewed_at",),
            )

        eligible = [
            (row, parsed_time)
            for row, parsed_time in parsed_rows
            if parsed_time is not None and parsed_time < cutoff
        ]
        if not eligible:
            # Future reviews are not eligible and never invalidate a historical
            # pending default.
            return AnomalyReviewResult(
                fingerprint=fingerprint,
                as_of_date=as_of_text,
                has_eligible_review=False,
                valid=True,
                is_default_pending=True,
                review_status=None,
                semantic_status="PENDING_REVIEW",
            )

        selected, selected_time = max(
            eligible,
            key=lambda item: (item[1], int(item[0].get("id") or 0)),
        )
        missing: list[str] = []
        review_id = selected.get("id")
        review_status = selected.get("review_status")
        if review_status not in ANOMALY_REVIEW_STATUSES:
            missing.append("review_status")
        if not selected.get("quality_run_id"):
            missing.append("quality_run_id")

        evidence, evidence_issue = _parse_evidence_json(
            selected.get("evidence_json")
        )
        if evidence_issue:
            missing.append(evidence_issue)
        reviewer = selected.get("reviewer")
        evidence_reference = evidence.get("evidence_reference")
        reason_code = evidence.get("reason_code")
        review_version = evidence.get("review_version")

        semantic = (
            _semantic_status(str(review_status), reason_code)
            if review_status in ANOMALY_REVIEW_STATUSES
            else ""
        )
        resolved_status = bool(review_status and review_status != "PENDING_REVIEW")
        if resolved_status:
            if not str(reviewer or "").strip():
                missing.append("reviewer")
            if not str(evidence_reference or "").strip():
                missing.append("evidence_reference")
            if not str(reason_code or "").strip():
                missing.append("reason_code")
            if not str(review_version or "").strip():
                missing.append("review_version")

        if factor_code is not None and str(selected.get("factor_code") or "").upper() != str(factor_code).upper():
            missing.append("factor_code")

        # The review must refer to a real quality run for the same factor (or
        # a multi-factor run), with matching rule-version provenance.
        quality_run = None
        if selected.get("quality_run_id"):
            quality_run = conn.execute(
                "SELECT * FROM factor_quality_runs WHERE id=?",
                (int(selected["quality_run_id"]),),
            ).fetchone()
            if quality_run is None:
                missing.append("quality_run_id")
            else:
                run_factor = quality_run["factor_code"]
                if (
                    run_factor is not None
                    and str(run_factor).upper()
                    != str(selected.get("factor_code") or "").upper()
                ):
                    missing.append("quality_run_factor_scope")
                if str(quality_run["rule_version"] or "") != str(
                    selected.get("rule_version") or ""
                ):
                    missing.append("quality_run_rule_version")

        previous_id = selected.get("previous_review_id")
        if previous_id is not None:
            previous = conn.execute(
                "SELECT * FROM factor_quality_anomaly_reviews WHERE id=?",
                (int(previous_id),),
            ).fetchone()
            if previous is None:
                missing.append("previous_review_id")
            else:
                if (
                    str(previous["factor_code"] or "").upper()
                    != str(selected.get("factor_code") or "").upper()
                    or str(previous["anomaly_fingerprint"] or "")
                    != fingerprint
                    or int(previous["id"]) >= int(review_id)
                ):
                    missing.append("previous_review_chain")

        # Preserve deterministic, de-duplicated missing-field reporting.
        missing = sorted(dict.fromkeys(missing))
        if missing:
            return AnomalyReviewResult(
                fingerprint=fingerprint,
                as_of_date=as_of_text,
                has_eligible_review=True,
                valid=False,
                is_default_pending=False,
                review_id=review_id,
                review_status=review_status,
                semantic_status=None,
                reviewer=reviewer,
                reviewed_at=selected.get("reviewed_at"),
                evidence_reference=evidence_reference,
                reason_code=reason_code,
                review_version=review_version,
                quality_run_id=selected.get("quality_run_id"),
                previous_review_id=previous_id,
                factor_code=selected.get("factor_code"),
                missing_fields=tuple(missing),
            )

        return AnomalyReviewResult(
            fingerprint=fingerprint,
            as_of_date=as_of_text,
            has_eligible_review=True,
            valid=True,
            is_default_pending=False,
            review_id=review_id,
            review_status=review_status,
            semantic_status=semantic,
            reviewer=reviewer,
            reviewed_at=selected.get("reviewed_at"),
            evidence_reference=evidence_reference,
            reason_code=reason_code,
            review_version=review_version,
            quality_run_id=selected.get("quality_run_id"),
            previous_review_id=previous_id,
            factor_code=selected.get("factor_code"),
            missing_fields=(),
        )
    finally:
        if owned_connection:
            conn.close()


def candidate_review_identity(
    *,
    factor_code: str,
    check_code: str,
    check_details: Mapping[str, Any],
    candidate: Mapping[str, Any],
    rule_version: str,
    construction_version: str | None,
    factor_definition_version: str | None,
) -> dict[str, Any]:
    """Build the deterministic review identity for one anomaly candidate.

    The identity is intentionally based on the static detection definition
    and the candidate's own observation data.  Volatile run counts (for
    example evaluated_count or warning counts) are excluded so computing the
    same anomaly in another quality run keeps the same identity.
    """

    if check_code not in ANOMALY_CHECK_CODES:
        raise ValueError(f"unsupported anomaly check code: {check_code}")
    if not rule_version:
        raise ValueError("rule_version 缺失")
    if not construction_version or not factor_definition_version:
        raise ValueError("因子版本 provenance 缺失")
    details = dict(check_details or {})
    method = details.get("method")
    if not str(method or "").strip():
        raise ValueError("anomaly detection_method 缺失")
    threshold = details.get("warning_threshold")
    history_window: dict[str, Any] | None
    if check_code == "ANOM001":
        history_window = None
    elif check_code == "ANOM002":
        history_window = {
            "window": details.get("window"),
            "min_periods": details.get("min_periods"),
        }
        if any(value is None for value in history_window.values()):
            raise ValueError("ANOM002 history window 不完整")
    else:
        history_window = {
            "short_window": details.get("short_window"),
            "long_window": details.get("long_window"),
        }
        if any(value is None for value in history_window.values()):
            raise ValueError("ANOM003 history window 不完整")
    if threshold is None:
        raise ValueError("anomaly warning_threshold 缺失")

    observation_date = candidate.get("observation_date")
    period_label = candidate.get("period_label") or observation_date
    original_return = candidate.get("return_value")
    metric_name = candidate.get("metric")
    metric_value = candidate.get("metric_value")
    raw_evidence = candidate.get("raw_evidence")
    if not observation_date or original_return is None or not metric_name:
        raise ValueError("anomaly candidate 关键字段缺失")
    if metric_value is None:
        raise ValueError("anomaly metric_value 缺失")
    if raw_evidence is None:
        normalized_raw_evidence: list[Any] | None = None
    elif isinstance(raw_evidence, Mapping):
        normalized_raw_evidence = [dict(raw_evidence)]
    elif isinstance(raw_evidence, (list, tuple)):
        normalized_raw_evidence = list(raw_evidence)
    else:
        raise ValueError("anomaly raw_evidence 格式无效")

    detection_parameters: dict[str, Any] = {}
    if threshold is not None:
        detection_parameters["threshold"] = threshold
    if history_window is not None:
        detection_parameters["history_window"] = history_window
    fingerprint = build_anomaly_fingerprint(
        factor_code=factor_code,
        construction_version=construction_version,
        factor_definition_version=factor_definition_version,
        rule_version=rule_version,
        check_code=check_code,
        detection_method=str(method),
        observation_date=str(observation_date),
        period_label=(
            str(period_label) if period_label is not None else None
        ),
        original_return=float(original_return),
        detection_parameters=detection_parameters,
        raw_evidence=normalized_raw_evidence,
        metric_name=str(metric_name),
        metric_value=float(metric_value),
    )
    return {
        "factor_code": factor_code,
        "construction_version": construction_version,
        "factor_definition_version": factor_definition_version,
        "rule_version": rule_version,
        "check_code": check_code,
        "detection_method": str(method),
        "observation_date": str(observation_date),
        "period_label": (
            str(period_label) if period_label is not None else None
        ),
        "original_return": float(original_return),
        "metric_name": str(metric_name),
        "metric_value": float(metric_value),
        "raw_evidence": normalized_raw_evidence,
        "threshold": threshold,
        "history_window": history_window,
        "detection_parameters": detection_parameters,
        "detection_parameters_extra": {},
        "anomaly_fingerprint": fingerprint,
    }
