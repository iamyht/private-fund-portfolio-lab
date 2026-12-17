"""Fixtures and immutable-snapshot helpers for Phase 2B-3C-2.

The helpers here never modify production or accepted validation databases.
Each test case supplies its own database and benchmark copies.
"""

from __future__ import annotations

import hashlib
import json
import random
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from portfolio_system.factor_quality_common import (
    REFERENCE_CALENDAR_BY_FACTOR,
)
from portfolio_system.factor_quality_engine import (
    _load_factor_rows,
    _load_reference_calendar,
    get_quality_run,
    run_quality_checks,
)
from portfolio_system.factor_quality_specs import FACTOR_QUALITY_SPECS
from portfolio_system.factor_reconstruction import (
    load_governed_levels,
    load_governed_series,
    reconstruct_weekly_factor,
)
from portfolio_system.factor_series import build_core_factor_series
from portfolio_system.tests.test_factor_series import (
    SERIES_SPECS,
    create_database,
    insert_market_data,
)


WEEKLY_COUNT = 160
AS_OF_INDEX = 130
CANDIDATE_BUILT_AT = "2026-12-17T00:00:00+08:00"
CANDIDATE_IMPORTED_AT = "2026-12-17T00:00:00+08:00"
HISTORICAL_SHOCKS = {
    "WIND::H00985.CSI": {70: 0.12, 105: -0.10},
    "NEODATA::CBA00201.CS": {60: -0.08, 90: 0.09},
    "WIND::H00852.SH": {75: 0.15},
    "WIND::8841431.WI": {80: 0.20, 110: -0.15},
    "WIND::H20955.CSI": {85: -0.12},
}


@dataclass(frozen=True)
class PerturbationFixture:
    db: Path
    benchmark_db: Path
    dates: tuple[pd.Timestamp, ...]
    as_of: pd.Timestamp


def _timestamp_text(value: Any) -> str | None:
    if value is None:
        return None
    parsed = pd.Timestamp(value)
    if pd.isna(parsed):
        return None
    return parsed.strftime("%Y-%m-%d")


def _series_records(series: pd.Series) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for index, value in series.items():
        if pd.isna(value):
            continue
        records.append(
            {
                "date": _timestamp_text(index),
                "value": float(value),
            }
        )
    return records


def _digest(payload: Any, count: int | None = None) -> dict[str, Any]:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    ).encode("utf-8")
    result: dict[str, Any] = {"sha256": hashlib.sha256(encoded).hexdigest()}
    if count is not None:
        result["count"] = int(count)
    return result


def _normalise_external_paths(value: Any, paths: list[str]) -> Any:
    if isinstance(value, dict):
        return {
            key: _normalise_external_paths(item, paths)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_normalise_external_paths(item, paths) for item in value]
    if isinstance(value, str) and value in paths:
        return "<EXTERNAL_DATABASE>"
    return value


def _make_benchmark_database(
    factor_db: Path,
    benchmark_db: Path,
) -> None:
    source = sqlite3.connect(factor_db)
    source.row_factory = sqlite3.Row
    market_rows = source.execute(
        """
        SELECT series_id,trade_date,close_value
        FROM market_series
        ORDER BY series_id,trade_date
        """
    ).fetchall()
    source.close()
    by_series: dict[str, list[sqlite3.Row]] = {}
    for row in market_rows:
        by_series.setdefault(str(row["series_id"]), []).append(row)

    target = sqlite3.connect(benchmark_db)
    target.executescript(
        """
        PRAGMA journal_mode=OFF;
        CREATE TABLE index_instrument(
          instrument_id TEXT PRIMARY KEY,
          canonical_code TEXT NOT NULL,
          return_type TEXT NOT NULL,
          publish_date TEXT
        );
        CREATE TABLE index_daily(
          instrument_id TEXT NOT NULL,
          trade_date TEXT NOT NULL,
          close REAL,
          built_at TEXT,
          PRIMARY KEY(instrument_id, trade_date)
        );
        CREATE TABLE index_daily_raw(
          instrument_id TEXT NOT NULL,
          source_id TEXT NOT NULL,
          trade_date TEXT NOT NULL,
          close REAL,
          imported_at TEXT
        );
        """
    )
    for series_id, spec in SERIES_SPECS.items():
        instrument_id = f"{spec['code']}::point"
        target.execute(
            """
            INSERT INTO index_instrument(
              instrument_id,canonical_code,return_type,publish_date
            ) VALUES(?,?,?,?)
            """,
            (
                instrument_id,
                spec["code"],
                spec["return_type"],
                spec["publish_date"],
            ),
        )
        for row in by_series.get(series_id, []):
            close = float(row["close_value"])
            target.execute(
                """
                INSERT INTO index_daily(
                  instrument_id,trade_date,close,built_at
                ) VALUES(?,?,?,?)
                """,
                (
                    instrument_id,
                    row["trade_date"],
                    close,
                    CANDIDATE_BUILT_AT,
                ),
            )
            target.execute(
                """
                INSERT INTO index_daily_raw(
                  instrument_id,source_id,trade_date,close,imported_at
                ) VALUES(?,?,?,?,?)
                """,
                (
                    instrument_id,
                    "TEST",
                    row["trade_date"],
                    close,
                    CANDIDATE_IMPORTED_AT,
                ),
            )
    target.commit()
    target.close()


def _make_variable_market_returns(
    conn: sqlite3.Connection,
    dates: list[pd.Timestamp],
) -> None:
    """Give every fixture series non-degenerate returns and known history shocks.

    Constant-growth fixture data makes MAD and volatility windows degenerate.
    The shocks sit in the historical window (well before the as-of cutoff) so
    anomaly and window invariance checks operate on non-empty evidence.
    """

    for offset, (series_id, spec) in enumerate(SERIES_SPECS.items()):
        rng = random.Random(20261217 + offset * 1000)
        closes: list[float] = []
        current = 100.0
        for index in range(len(dates)):
            if index:
                ret = float(spec["weekly_growth"]) + rng.gauss(0.0, 0.012)
                ret += HISTORICAL_SHOCKS.get(series_id, {}).get(
                    index, 0.0
                )
                current *= 1.0 + ret
            closes.append(current)
        for date, close in zip(dates, closes):
            conn.execute(
                """
                UPDATE market_series SET close_value=?
                WHERE series_id=? AND trade_date=?
                """,
                (
                    close,
                    series_id,
                    date.strftime("%Y-%m-%d"),
                ),
            )
    conn.commit()


def build_fixture(root: Path) -> PerturbationFixture:
    root.mkdir(parents=True, exist_ok=True)
    db = root / "factor_perturbation_base.db"
    benchmark_db = root / "benchmark_indices.db"
    create_database(db)
    dates = list(
        pd.date_range("2021-06-04", periods=WEEKLY_COUNT, freq="W-FRI")
    )
    conn = sqlite3.connect(db)
    try:
        insert_market_data(conn, dates, dates)
        _make_variable_market_returns(conn, dates)
    finally:
        conn.close()
    build_core_factor_series(db=db)
    _make_benchmark_database(db, benchmark_db)
    return PerturbationFixture(
        db=db,
        benchmark_db=benchmark_db,
        dates=tuple(dates),
        as_of=dates[AS_OF_INDEX],
    )


def copy_case(
    fixture: PerturbationFixture,
    target_root: Path,
    *,
    copy_benchmark: bool = True,
) -> tuple[Path, Path]:
    target_root.mkdir(parents=True, exist_ok=True)
    db = target_root / "case.db"
    benchmark = target_root / "benchmark.db"
    shutil.copy2(fixture.db, db)
    if copy_benchmark:
        shutil.copy2(fixture.benchmark_db, benchmark)
    else:
        benchmark = fixture.benchmark_db
    return db, benchmark


def _factor_history_digest(
    conn: sqlite3.Connection,
    as_of: pd.Timestamp,
) -> dict[str, Any]:
    payload: list[dict[str, Any]] = []
    for factor_code in sorted(REFERENCE_CALENDAR_BY_FACTOR):
        payload.extend(
            _load_factor_rows(conn, factor_code, as_of, None, None)
        )
    return _digest(payload, len(payload))


def _governed_input_digest(
    conn: sqlite3.Connection,
    as_of: pd.Timestamp,
) -> dict[str, Any]:
    input_ids = sorted(
        {
            input_spec.series_id
            for spec in FACTOR_QUALITY_SPECS.values()
            for input_spec in spec.inputs
        }
    )
    payload = {}
    for series_id in input_ids:
        series = load_governed_series(conn, series_id, as_of)
        payload[series_id] = _series_records(series)
    return _digest(payload, sum(len(v) for v in payload.values()))


def _reference_calendar_digest(
    conn: sqlite3.Connection,
    as_of: pd.Timestamp,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for reference_series in sorted(set(REFERENCE_CALENDAR_BY_FACTOR.values())):
        calendar = _load_reference_calendar(conn, reference_series, as_of)
        weekly = calendar["weekly"]
        payload[reference_series] = {
            "weekly": [
                {
                    "period_label": str(row["period_label"]),
                    "period_end": _timestamp_text(row["period_end"]),
                    "available_at": _timestamp_text(row["available_at"]),
                }
                for _, row in weekly.iterrows()
            ],
            "daily_dates": [
                _timestamp_text(item) for item in calendar["daily_dates"]
            ],
        }
    return _digest(payload)


def _reconstruction_digest(
    conn: sqlite3.Connection,
    as_of: pd.Timestamp,
) -> dict[str, Any]:
    as_of_text = as_of.strftime("%Y-%m-%d")
    payload: dict[str, Any] = {}
    for factor_code, spec in sorted(FACTOR_QUALITY_SPECS.items()):
        levels = load_governed_levels(conn, spec, as_of_date=as_of)
        reconstruction = reconstruct_weekly_factor(levels, spec)
        labels = [
            str(label)
            for label in reconstruction.returns.index
            if str(label) <= as_of_text
        ]
        payload[factor_code] = {
            "returns": [
                {"label": str(label), "value": float(value)}
                for label, value in reconstruction.returns.items()
                if str(label) <= as_of_text
            ],
            "weekly_levels": [
                {
                    "label": str(label),
                    "values": {
                        str(column): float(value)
                        for column, value in row.items()
                    },
                }
                for label, row in reconstruction.weekly_levels.iterrows()
                if str(label) <= as_of_text
            ],
            "period_end_dates": [
                _timestamp_text(reconstruction.period_end_dates.get(label))
                for label in reconstruction.period_end_dates.index
                if str(label) <= as_of_text
            ],
            "input_returns": [
                {
                    "label": str(label),
                    "values": {
                        str(column): float(value)
                        for column, value in row.items()
                    },
                }
                for label, row in reconstruction.input_returns.iterrows()
                if str(label) <= as_of_text
            ],
        }
    return _digest(payload)


def _candidate_digest(
    benchmark_db: Path,
    as_of: pd.Timestamp,
) -> dict[str, Any]:
    conn = sqlite3.connect(
        Path(benchmark_db).resolve().as_uri() + "?mode=ro",
        uri=True,
    )
    conn.row_factory = sqlite3.Row
    try:
        payload: dict[str, Any] = {
            "instruments": [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT instrument_id,canonical_code,return_type,publish_date
                    FROM index_instrument ORDER BY instrument_id
                    """
                )
            ],
            "daily": [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT instrument_id,trade_date,close
                    FROM index_daily
                    WHERE trade_date<=?
                    ORDER BY instrument_id,trade_date
                    """,
                    (as_of.strftime("%Y-%m-%d"),),
                )
            ],
            "raw": [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT instrument_id,source_id,trade_date,close
                    FROM index_daily_raw
                    WHERE trade_date<=?
                    ORDER BY instrument_id,source_id,trade_date
                    """,
                    (as_of.strftime("%Y-%m-%d"),),
                )
            ],
        }
    finally:
        conn.close()
    return _digest(payload, len(payload["daily"]))


def quality_snapshot(
    db: Path,
    benchmark_db: Path,
    as_of_date: Any,
) -> dict[str, Any]:
    """Run the real quality engine and return a deterministic audit snapshot."""

    as_of = pd.Timestamp(as_of_date).normalize()
    result = run_quality_checks(
        as_of_date=as_of.strftime("%Y-%m-%d"),
        db=db,
        benchmark_db=benchmark_db,
    )
    run = get_quality_run(result["quality_run_id"], db=db)
    if run is None:
        raise AssertionError("quality run not found after execution")
    checks: list[dict[str, Any]] = []
    for item in run["checks"]:
        checks.append(
            {
                "factor_code": item["factor_code"],
                "check_code": item["check_code"],
                "check_category": item["check_category"],
                "severity": item["severity"],
                "result_status": item["result_status"],
                "actual_value": item["actual_value"],
                "expected_value": item["expected_value"],
                "affected_count": item["affected_count"],
                "affected_dates": item.get("affected_dates", []),
                "details": item.get("details", {}),
                "rule_version": item["rule_version"],
            }
        )
    external_paths = [
        str(Path(benchmark_db).resolve()),
        str(Path(db).resolve()),
    ]
    report = _normalise_external_paths(
        result["report"], external_paths
    )
    checks = _normalise_external_paths(checks, external_paths)

    conn = sqlite3.connect(
        Path(db).resolve().as_uri() + "?mode=ro",
        uri=True,
    )
    conn.row_factory = sqlite3.Row
    try:
        digests = {
            "factor_return_series": _factor_history_digest(conn, as_of),
            "governed_inputs": _governed_input_digest(conn, as_of),
            "reference_calendar": _reference_calendar_digest(conn, as_of),
            "reconstruction": _reconstruction_digest(conn, as_of),
        }
    finally:
        conn.close()
    digests["candidate_source"] = _candidate_digest(
        benchmark_db, as_of
    )
    return {
        "quality_run_id": result["quality_run_id"],
        "report": report,
        "checks": checks,
        "digests": digests,
    }


def snapshot_without_run_id(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in snapshot.items()
        if key != "quality_run_id"
    }
