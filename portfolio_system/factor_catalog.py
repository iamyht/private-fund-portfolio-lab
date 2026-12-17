"""Read-only service for the Phase 2A factor catalog and data contract."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .factor_definitions import (
    FACTOR_AUDIT_DATE,
    FACTOR_CATALOG_NOTES,
    FACTOR_CATALOG_VERSION,
    FACTOR_DATA_REQUIREMENTS,
    FACTOR_GROUP_LABELS,
    FACTOR_STATUSES,
    FACTOR_STATUS_LABELS,
)
from .integrate import OUT_DB

API_VERSION = "v5"


def _connect(db: Path = OUT_DB) -> sqlite3.Connection:
    path = Path(db).resolve()
    conn = sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        timeout=60,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


def _json_load(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _normalise_filter(value: str | None, allowed: tuple[str, ...], label: str) -> str:
    text = str(value or "").strip().upper()
    if text and text not in allowed:
        raise ValueError(f"无效的{label}: {value}")
    return text


def _row_payload(row: sqlite3.Row) -> dict[str, Any]:
    payload = dict(row)
    payload["source_series"] = _json_load(
        payload.pop("source_series_json", None), []
    )
    payload["evidence"] = _json_load(
        payload.pop("evidence_json", None), {}
    )
    payload["walk_forward_eligible"] = bool(
        payload.get("walk_forward_eligible")
    )
    payload["status_label"] = FACTOR_STATUS_LABELS.get(
        payload.get("availability_status"), payload.get("availability_status")
    )
    payload["factor_group_label"] = FACTOR_GROUP_LABELS.get(
        payload.get("factor_group"), payload.get("factor_group")
    )
    return payload


def list_factor_catalog(
    status: str | None = None,
    factor_group: str | None = None,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    """Return factor definitions and their proposed availability status.

    This is deliberately read-only: Phase 2A freezes definitions and the data
    contract. Factor return series are built only after source confirmation.
    """

    status_filter = _normalise_filter(status, FACTOR_STATUSES, "因子状态")
    group_filter = _normalise_filter(
        factor_group, tuple(FACTOR_GROUP_LABELS), "因子分组"
    )
    clauses = []
    params: list[Any] = []
    if status_filter:
        clauses.append("c.availability_status=?")
        params.append(status_filter)
    if group_filter:
        clauses.append("c.factor_group=?")
        params.append(group_filter)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = _connect(db)
    try:
        rows = conn.execute(
            f"""
            SELECT c.*,
              (SELECT COUNT(*) FROM factor_return_series s
               WHERE s.factor_code=c.factor_code) AS return_series_rows
            FROM factor_catalog c
            {where}
            ORDER BY c.factor_group, c.factor_code
            """,
            params,
        ).fetchall()
        status_counts = {
            row["availability_status"]: row["n"]
            for row in conn.execute(
                """
                SELECT availability_status, COUNT(*) n
                FROM factor_catalog
                GROUP BY availability_status
                """
            )
        }
        group_counts = {
            row["factor_group"]: row["n"]
            for row in conn.execute(
                """
                SELECT factor_group, COUNT(*) n
                FROM factor_catalog
                GROUP BY factor_group
                """
            )
        }
        catalog_versions = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT catalog_version FROM factor_catalog"
            )
        ]
    finally:
        conn.close()
    version = (
        catalog_versions[0]
        if len(catalog_versions) == 1
        else FACTOR_CATALOG_VERSION
    )
    return {
        "api_version": API_VERSION,
        "catalog_version": version,
        "audit_date": FACTOR_AUDIT_DATE,
        "filters": {
            "status": status_filter or None,
            "factor_group": group_filter or None,
        },
        "counts_by_status": status_counts,
        "counts_by_group": group_counts,
        "total": len(rows),
        "data_requirements": [
            dict(item) for item in FACTOR_DATA_REQUIREMENTS
        ],
        "notes": list(FACTOR_CATALOG_NOTES),
        "rows": [_row_payload(row) for row in rows],
    }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Show Phase 2A factor catalog and data-source status."
    )
    parser.add_argument("--status", default="")
    parser.add_argument("--group", default="")
    args = parser.parse_args()
    payload = list_factor_catalog(
        status=args.status or None,
        factor_group=args.group or None,
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
