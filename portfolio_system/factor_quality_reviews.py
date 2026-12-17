"""Append-only anomaly review audit service (Phase 2B-3C-0)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .factor_quality_governance import (
    ANOMALY_REVIEW_STATUSES,
    DEFAULT_ANOMALY_REVIEW_STATUS,
    build_anomaly_fingerprint,
)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def record_anomaly_review(
    conn: sqlite3.Connection,
    *,
    factor_code: str,
    quality_run_id: int,
    check_code: str,
    observation_date: str,
    original_return: float,
    rule_version: str,
    construction_version: str | None = None,
    factor_definition_version: str | None = None,
    detection_method: str | None = None,
    period_label: str | None = None,
    metric_name: str | None = None,
    metric_value: float | None = None,
    threshold: float | None = None,
    history_window: Any = None,
    detection_parameters: Mapping[str, Any] | None = None,
    raw_evidence: Sequence[Mapping[str, Any]] | None = None,
    review_status: str = DEFAULT_ANOMALY_REVIEW_STATUS,
    reviewer: str | None = None,
    reviewed_at: str | None = None,
    review_note: str | None = None,
    evidence: Any = None,
) -> dict[str, Any]:
    """Append one anomaly-review event and return its audit identity.

    The fingerprint is derived from the anomaly data, construction/definition
    version, rule version and detection parameters.  The quality-run ID is
    stored for traceability but deliberately excluded from the fingerprint so
    rerunning the same quality check does not create a new anomaly identity.
    """
    status = str(review_status or DEFAULT_ANOMALY_REVIEW_STATUS).strip().upper()
    if status not in ANOMALY_REVIEW_STATUSES:
        raise ValueError(
            "review_status 无效，允许: " + ", ".join(ANOMALY_REVIEW_STATUSES)
        )
    if status != "PENDING_REVIEW" and not str(reviewer or "").strip():
        raise ValueError("人工核验结论必须记录 reviewer")
    factor_code = str(factor_code).strip().upper()
    if not factor_code:
        raise ValueError("factor_code 不能为空")
    run = conn.execute(
        "SELECT id,factor_code FROM factor_quality_runs WHERE id=?",
        (int(quality_run_id),),
    ).fetchone()
    if run is None:
        raise ValueError(f"质量运行不存在: {quality_run_id}")
    run_factor = run[1]
    if run_factor is not None and str(run_factor).upper() != factor_code:
        raise ValueError(
            f"quality_run_id 属于因子 {run_factor}，不能关联 {factor_code}"
        )
    exists = conn.execute(
        "SELECT 1 FROM factor_catalog WHERE factor_code=?",
        (factor_code,),
    ).fetchone()
    if exists is None:
        raise ValueError(f"因子目录不存在: {factor_code}")

    params = dict(detection_parameters or {})
    if threshold is not None:
        params["threshold"] = threshold
    if history_window is not None:
        params["history_window"] = history_window
    fingerprint = build_anomaly_fingerprint(
        factor_code=factor_code,
        construction_version=construction_version,
        factor_definition_version=factor_definition_version,
        rule_version=rule_version,
        check_code=check_code,
        detection_method=detection_method,
        observation_date=observation_date,
        period_label=period_label,
        original_return=float(original_return),
        detection_parameters=params,
        raw_evidence=raw_evidence,
        metric_name=metric_name,
        metric_value=metric_value,
    )
    previous = conn.execute(
        """
        SELECT id FROM factor_quality_anomaly_reviews
        WHERE factor_code=? AND anomaly_fingerprint=?
        ORDER BY id DESC LIMIT 1
        """,
        (factor_code, fingerprint),
    ).fetchone()
    previous_review_id = int(previous[0]) if previous is not None else None
    created_at = _now()
    review_time = reviewed_at or created_at
    cursor = conn.execute(
        """
        INSERT INTO factor_quality_anomaly_reviews(
          anomaly_fingerprint,factor_code,construction_version,
          factor_definition_version,rule_version,check_code,
          detection_method,observation_date,period_label,original_return,
          metric_name,metric_value,threshold,history_window_json,
          quality_run_id,review_status,reviewer,reviewed_at,review_note,
          evidence_json,previous_review_id,created_at
        ) VALUES(
          ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
        )
        """,
        (
            fingerprint,
            factor_code,
            construction_version,
            factor_definition_version,
            rule_version,
            check_code,
            detection_method,
            observation_date,
            period_label,
            float(original_return),
            metric_name,
            metric_value,
            threshold,
            _json(history_window),
            int(quality_run_id),
            status,
            reviewer,
            review_time,
            review_note,
            _json(evidence),
            previous_review_id,
            created_at,
        ),
    )
    conn.commit()
    return {
        "id": int(cursor.lastrowid),
        "anomaly_fingerprint": fingerprint,
        "previous_review_id": previous_review_id,
        "review_status": status,
        "quality_run_id": int(quality_run_id),
        "reviewed_at": review_time,
    }


def latest_anomaly_review(
    conn: sqlite3.Connection,
    *,
    factor_code: str,
    anomaly_fingerprint: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT * FROM factor_quality_anomaly_reviews
        WHERE factor_code=? AND anomaly_fingerprint=?
        ORDER BY id DESC LIMIT 1
        """,
        (str(factor_code).upper(), anomaly_fingerprint),
    ).fetchone()
    if row is None:
        return None
    columns = [item[0] for item in conn.execute(
        "SELECT * FROM factor_quality_anomaly_reviews LIMIT 0"
    ).description]
    payload = dict(zip(columns, row))
    for field in ("history_window_json", "evidence_json"):
        if payload.get(field):
            try:
                payload[field] = json.loads(payload[field])
            except (TypeError, ValueError):
                pass
    return payload


def current_anomaly_review_status(
    conn: sqlite3.Connection,
    *,
    factor_code: str,
    anomaly_fingerprint: str,
) -> str:
    latest = latest_anomaly_review(
        conn,
        factor_code=factor_code,
        anomaly_fingerprint=anomaly_fingerprint,
    )
    return (
        str(latest["review_status"])
        if latest is not None
        else DEFAULT_ANOMALY_REVIEW_STATUS
    )


def list_anomaly_reviews(
    conn: sqlite3.Connection,
    *,
    factor_code: str,
    anomaly_fingerprint: str,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT * FROM factor_quality_anomaly_reviews
        WHERE factor_code=? AND anomaly_fingerprint=?
        ORDER BY id
        """,
        (str(factor_code).upper(), anomaly_fingerprint),
    ).fetchall()
    columns = [item[0] for item in conn.execute(
        "SELECT * FROM factor_quality_anomaly_reviews LIMIT 0"
    ).description]
    payload = []
    for row in rows:
        item = dict(zip(columns, row))
        for field in ("history_window_json", "evidence_json"):
            if item.get(field):
                try:
                    item[field] = json.loads(item[field])
                except (TypeError, ValueError):
                    pass
        payload.append(item)
    return payload
