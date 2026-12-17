"""Read-only service for the factor catalog and separate status dimensions."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .factor_definitions import (
    DEFINITION_STATUSES,
    DEFINITION_STATUS_LABELS,
    FACTOR_AUDIT_DATE,
    FACTOR_CATALOG_NOTES,
    FACTOR_CATALOG_VERSION,
    FACTOR_DATA_REQUIREMENTS,
    FACTOR_GROUP_LABELS,
    FACTOR_STATUS_LABELS,
    FACTOR_TYPE_LABELS,
    FACTOR_TYPES,
    QUALITY_STATUSES,
    QUALITY_STATUS_LABELS,
    SERIES_STATUSES,
    SERIES_STATUS_LABELS,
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


def _normalise_filter(
    value: str | None, allowed: tuple[str, ...], label: str
) -> str:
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
    payload["factor_group_label"] = FACTOR_GROUP_LABELS.get(
        payload.get("factor_group"), payload.get("factor_group")
    )
    legacy = payload.pop("availability_status", None)
    payload["legacy_availability_status"] = legacy
    payload["legacy_status_label"] = FACTOR_STATUS_LABELS.get(
        legacy, legacy
    )
    payload["factor_type_label"] = FACTOR_TYPE_LABELS.get(
        payload.get("factor_type"), payload.get("factor_type")
    )
    payload["definition_status_label"] = DEFINITION_STATUS_LABELS.get(
        payload.get("definition_status"),
        payload.get("definition_status"),
    )
    payload["series_status_label"] = SERIES_STATUS_LABELS.get(
        payload.get("series_status"), payload.get("series_status")
    )
    payload["quality_status_label"] = QUALITY_STATUS_LABELS.get(
        payload.get("quality_status"), payload.get("quality_status")
    )
    return payload


def _counts(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    payload: dict[str, dict[str, int]] = {}
    for column, key in (
        ("factor_type", "counts_by_factor_type"),
        ("definition_status", "counts_by_definition_status"),
        ("series_status", "counts_by_series_status"),
        ("quality_status", "counts_by_quality_status"),
        ("factor_group", "counts_by_group"),
    ):
        payload[key] = {
            row[0] if row[0] is not None else "UNKNOWN": row[1]
            for row in conn.execute(
                f"SELECT {column}, COUNT(*) FROM factor_catalog "
                f"GROUP BY {column}"
            )
        }
    return payload


def list_factor_catalog(
    factor_type: str | None = None,
    definition_status: str | None = None,
    series_status: str | None = None,
    quality_status: str | None = None,
    factor_group: str | None = None,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    """Return factor definitions and the four independent status dimensions."""

    type_filter = _normalise_filter(
        factor_type, FACTOR_TYPES, "因子类型"
    )
    definition_filter = _normalise_filter(
        definition_status, DEFINITION_STATUSES, "定义状态"
    )
    series_filter = _normalise_filter(
        series_status, SERIES_STATUSES, "序列状态"
    )
    quality_filter = _normalise_filter(
        quality_status, QUALITY_STATUSES, "质量状态"
    )
    group_filter = _normalise_filter(
        factor_group, tuple(FACTOR_GROUP_LABELS), "因子分组"
    )
    clauses = []
    params: list[Any] = []
    for column, value in (
        ("c.factor_type", type_filter),
        ("c.definition_status", definition_filter),
        ("c.series_status", series_filter),
        ("c.quality_status", quality_filter),
        ("c.factor_group", group_filter),
    ):
        if value:
            clauses.append(f"{column}=?")
            params.append(value)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = _connect(db)
    try:
        rows = conn.execute(
            f"""
            SELECT c.*,
              (SELECT COUNT(*) FROM factor_return_series s
               WHERE s.factor_code=c.factor_code AND s.is_primary=1)
               AS return_series_rows
            FROM factor_catalog c
            {where}
            ORDER BY c.factor_group, c.factor_code
            """,
            params,
        ).fetchall()
        counts = _counts(conn)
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
            "factor_type": type_filter or None,
            "definition_status": definition_filter or None,
            "series_status": series_filter or None,
            "quality_status": quality_filter or None,
            "factor_group": group_filter or None,
        },
        **counts,
        "total": len(rows),
        "status_semantics": {
            "factor_type": FACTOR_TYPE_LABELS,
            "definition_status": DEFINITION_STATUS_LABELS,
            "series_status": SERIES_STATUS_LABELS,
            "quality_status": QUALITY_STATUS_LABELS,
        },
        "data_requirements": [
            dict(item) for item in FACTOR_DATA_REQUIREMENTS
        ],
        "notes": list(FACTOR_CATALOG_NOTES),
        "rows": [_row_payload(row) for row in rows],
    }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Show factor catalog and status dimensions."
    )
    parser.add_argument("--factor-type", default="")
    parser.add_argument("--definition-status", default="")
    parser.add_argument("--series-status", default="")
    parser.add_argument("--quality-status", default="")
    parser.add_argument("--group", default="")
    args = parser.parse_args()
    payload = list_factor_catalog(
        factor_type=args.factor_type or None,
        definition_status=args.definition_status or None,
        series_status=args.series_status or None,
        quality_status=args.quality_status or None,
        factor_group=args.group or None,
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
