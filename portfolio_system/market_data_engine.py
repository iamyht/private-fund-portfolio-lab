"""Import and inspect independent market index series.

The production source is a local, previously validated asset-allocation
database. This module only reads that file and writes normalized daily close
and return values into the portfolio analysis database.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

from .integrate import OUT_DB
from .migrations import ensure_schema
from .time_availability import (
    market_series_availability,
    market_series_observations,
    normalize_as_of_date,
    normalize_policy,
    weekly_return_frame,
)


DEFAULT_SOURCE = Path(r"D:\mysw\大类资产组合\asset_allocation.db")
INDEPENDENT_STRESS_METHOD = "independent_all_share_trailing_104w_q20"
INDEPENDENT_STRESS_SERIES = "WIND::H00985.CSI"


@dataclass(frozen=True)
class CoreSeries:
    series_id: str
    market_role: str


CORE_SERIES = (
    CoreSeries("WIND::H00300.CSI", "large_cap"),
    CoreSeries("WIND::H00985.CSI", "all_share"),
    CoreSeries("WIND::H00905.CSI", "mid_cap"),
    CoreSeries("WIND::H00852.SH", "small_cap"),
    CoreSeries("WIND::932000CNY010.CSI", "micro_cap"),
    CoreSeries("AKSHARE::399006.SZ", "growth"),
    CoreSeries("WIND::H20955.CSI", "dividend_low_vol"),
    CoreSeries("WIND::8841431.WI", "microcap_equal_weight"),
    CoreSeries("LOCAL_CSV::H11001.CSI", "bond"),
    CoreSeries("NEODATA::CBA00201.CS", "bond_composite"),
)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _source_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro&immutable=1"


def _float_or_none(value: object) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _metadata(row: sqlite3.Row) -> dict:
    return {key: row[key] for key in row.keys()}


def import_market_series(
    source_db: Path,
    target_db: Path,
    series: Iterable[CoreSeries] = CORE_SERIES,
) -> dict:
    source_db = source_db.resolve()
    target_db = target_db.resolve()
    if not source_db.exists():
        raise FileNotFoundError(source_db)

    source = sqlite3.connect(_source_uri(source_db), uri=True)
    source.row_factory = sqlite3.Row
    target = sqlite3.connect(target_db)
    target.row_factory = sqlite3.Row
    ensure_schema(target)

    results = []
    try:
        for config in series:
            imported_at = _now()
            meta = source.execute(
                "SELECT * FROM series WHERE series_id=?",
                (config.series_id,),
            ).fetchone()
            if meta is None:
                target.execute(
                    """
                    INSERT INTO market_import_runs(
                      source_db,series_id,status,row_count,message,imported_at
                    ) VALUES(?,?,?,?,?,?)
                    """,
                    (str(source_db), config.series_id, "missing", 0,
                     "source catalog has no series", imported_at),
                )
                target.commit()
                results.append({
                    "series_id": config.series_id,
                    "status": "missing",
                    "rows": 0,
                })
                continue

            source_rows = source.execute(
                """
                SELECT date,close
                FROM index_daily
                WHERE series_id=?
                ORDER BY date
                """,
                (config.series_id,),
            ).fetchall()
            normalized = []
            previous_close = None
            for row in source_rows:
                close = _float_or_none(row["close"])
                if close is None or close <= 0:
                    previous_close = None
                    continue
                return_value = (
                    close / previous_close - 1.0
                    if previous_close is not None and previous_close > 0
                    else None
                )
                normalized.append((
                    config.series_id,
                    str(row["date"])[:10],
                    return_value,
                    close,
                    str(meta["source"]),
                    "daily",
                    json.dumps(
                        {
                            **_metadata(meta),
                            "market_role": config.market_role,
                            "source_database": str(source_db),
                        },
                        ensure_ascii=False,
                    ),
                ))
                previous_close = close

            target.executemany(
                """
                INSERT INTO market_series(
                  series_id,trade_date,return_value,close_value,source,
                  frequency,metadata_json
                ) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(series_id,trade_date) DO UPDATE SET
                  return_value=excluded.return_value,
                  close_value=excluded.close_value,
                  source=excluded.source,
                  frequency=excluded.frequency,
                  metadata_json=excluded.metadata_json
                """,
                normalized,
            )
            target.execute(
                """
                INSERT INTO market_series_catalog(
                  series_id,source,code,name,asset_class,market_role,
                  return_type,currency,publish_date,base_date,
                  first_available_date,eligible_for_optimizer,
                  comparable_to_standard_tr,quality_flag,notes,imported_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(series_id) DO UPDATE SET
                  source=excluded.source,
                  code=excluded.code,
                  name=excluded.name,
                  asset_class=excluded.asset_class,
                  market_role=excluded.market_role,
                  return_type=excluded.return_type,
                  currency=excluded.currency,
                  publish_date=excluded.publish_date,
                  base_date=excluded.base_date,
                  first_available_date=excluded.first_available_date,
                  eligible_for_optimizer=excluded.eligible_for_optimizer,
                  comparable_to_standard_tr=excluded.comparable_to_standard_tr,
                  quality_flag=excluded.quality_flag,
                  notes=excluded.notes,
                  imported_at=excluded.imported_at
                """,
                (
                    config.series_id,
                    meta["source"],
                    meta["code"],
                    meta["name"],
                    meta["asset_class"],
                    config.market_role,
                    meta["return_type"],
                    meta["currency"],
                    meta["publish_date"],
                    meta["base_date"],
                    meta["first_available_date"],
                    meta["eligible_for_optimizer"],
                    meta["comparable_to_standard_tr"],
                    meta["quality_flag"],
                    meta["notes"],
                    imported_at,
                ),
            )
            first_date = normalized[0][1] if normalized else None
            last_date = normalized[-1][1] if normalized else None
            status = "success" if normalized else "empty"
            target.execute(
                """
                INSERT INTO market_import_runs(
                  source_db,series_id,status,row_count,first_date,last_date,
                  message,imported_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    str(source_db), config.series_id, status, len(normalized),
                    first_date, last_date, "", imported_at,
                ),
            )
            target.commit()
            results.append({
                "series_id": config.series_id,
                "name": meta["name"],
                "market_role": config.market_role,
                "return_type": meta["return_type"],
                "status": status,
                "rows": len(normalized),
                "first_date": first_date,
                "last_date": last_date,
            })
    except Exception:
        target.rollback()
        raise
    finally:
        source.close()
        target.close()

    return {
        "source_database": str(source_db),
        "target_database": str(target_db),
        "series": results,
        "total_rows": sum(item["rows"] for item in results),
    }


def market_summary(target_db: Path = OUT_DB) -> dict:
    target = sqlite3.connect(target_db)
    target.row_factory = sqlite3.Row
    ensure_schema(target)
    rows = target.execute(
        """
        SELECT c.series_id,c.code,c.name,c.asset_class,c.market_role,
               c.return_type,c.currency,c.publish_date,c.first_available_date,
               c.eligible_for_optimizer,c.quality_flag,
               COUNT(s.trade_date) AS rows,
               MIN(s.trade_date) AS first_date,
               MAX(s.trade_date) AS last_date
        FROM market_series_catalog c
        LEFT JOIN market_series s ON s.series_id=c.series_id
        GROUP BY c.series_id
        ORDER BY c.market_role,c.series_id
        """
    ).fetchall()
    target.close()
    series = []
    for row in rows:
        payload = dict(row)
        payload.update(
            market_series_availability(
                row,
                first_observation_date=row["first_date"],
            )
        )
        series.append(payload)
    return {
        "series_count": len(rows),
        "series": series,
    }


def market_weekly_frame(
    target_db: Path = OUT_DB,
    series_ids: Iterable[str] | None = None,
    as_of_date: object = None,
    availability_policy: object = None,
) -> pd.DataFrame:
    policy = normalize_policy(availability_policy)
    cutoff = normalize_as_of_date(as_of_date)
    conn = sqlite3.connect(target_db)
    conn.row_factory = sqlite3.Row
    try:
        params: list[str] = []
        clause = ""
        if series_ids is not None:
            ids = [value for value in series_ids if value]
            if not ids:
                return pd.DataFrame()
            clause = f" AND series_id IN ({','.join('?' for _ in ids)})"
            params.extend(ids)
        frame = pd.read_sql_query(
            f"""
            SELECT series_id,trade_date,close_value
            FROM market_series
            WHERE close_value IS NOT NULL{clause}
            ORDER BY trade_date
            """,
            conn,
            params=params,
        )
        catalog = {
            row["series_id"]: dict(row)
            for row in conn.execute(
                "SELECT * FROM market_series_catalog"
            ).fetchall()
        }
    finally:
        conn.close()
    if frame.empty:
        return pd.DataFrame()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="coerce")
    frame = frame.dropna(subset=["trade_date", "close_value"])
    returns: dict[str, pd.Series] = {}
    for series_id, group in frame.groupby("series_id", sort=True):
        observations, _ = market_series_observations(
            group["trade_date"].tolist(),
            group["close_value"].tolist(),
            catalog.get(series_id),
            as_of_date=cutoff,
            policy=policy,
        )
        if observations.empty:
            continue
        weekly_returns, _ = weekly_return_frame(
            observations,
            as_of_date=cutoff,
        )
        if not weekly_returns.empty:
            returns[str(series_id)] = weekly_returns
    if not returns:
        return pd.DataFrame()
    return pd.concat(returns, axis=1, sort=False).sort_index().dropna(how="all")


def trailing_stress_labels(
    values: pd.Series,
    *,
    lookback_weeks: int = 104,
    min_periods: int = 52,
    quantile: float = 0.20,
) -> pd.DataFrame:
    """Classify weekly returns using only information known up to each date."""
    series = pd.Series(values).dropna().astype(float).sort_index()
    if series.empty:
        return pd.DataFrame(
            columns=["value", "threshold", "warmup", "regime"]
        )
    threshold = (
        series.shift(1)
        .rolling(lookback_weeks, min_periods=min_periods)
        .quantile(quantile, interpolation="linear")
    )
    frame = pd.DataFrame({"value": series, "threshold": threshold})
    frame["warmup"] = frame["threshold"].isna()
    frame["regime"] = np.where(
        frame["warmup"],
        "normal",
        np.where(
            frame["value"] <= frame["threshold"],
            "stress",
            "normal",
        ),
    )
    return frame


def refresh_independent_market_regimes(
    conn: sqlite3.Connection,
    series_id: str = INDEPENDENT_STRESS_SERIES,
    metric_version: str = "1.4.0",
    method: str = INDEPENDENT_STRESS_METHOD,
    as_of_date: object = None,
    availability_policy: object = None,
) -> dict:
    policy = normalize_policy(availability_policy)
    cutoff = normalize_as_of_date(as_of_date)
    frame = pd.read_sql_query(
        """
        SELECT trade_date,close_value
        FROM market_series
        WHERE series_id=? AND close_value IS NOT NULL
        ORDER BY trade_date
        """,
        conn,
        params=(series_id,),
    )
    catalog_row = conn.execute(
        """
        SELECT series_id,publish_date,first_available_date
        FROM market_series_catalog WHERE series_id=?
        """,
        (series_id,),
    ).fetchone()
    catalog = (
        {
            "series_id": catalog_row[0],
            "publish_date": catalog_row[1],
            "first_available_date": catalog_row[2],
        }
        if catalog_row is not None
        else None
    )
    if frame.empty:
        return {"status": "empty", "method": method, "rows": 0}
    frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="coerce")
    frame = frame.dropna(subset=["trade_date", "close_value"])
    observations, availability = market_series_observations(
        frame["trade_date"].tolist(),
        frame["close_value"].tolist(),
        catalog,
        as_of_date=cutoff,
        policy=policy,
    )
    if observations.empty:
        return {
            "status": "empty",
            "method": method,
            "rows": 0,
            "availability": availability,
        }
    weekly_return, _ = weekly_return_frame(
        observations,
        as_of_date=cutoff,
    )
    regime_frame = trailing_stress_labels(weekly_return)
    rows = []
    for trade_date, item in regime_frame.iterrows():
        value = float(item["value"])
        limit = item["threshold"]
        warmup = bool(item["warmup"])
        regime = str(item["regime"])
        rows.append((
            trade_date.strftime("%Y-%m-%d"),
            method,
            regime,
            0,
            series_id,
            metric_version,
            json.dumps(
                {
                    "weekly_return": float(value),
                    "trailing_20pct_threshold": (
                        None if warmup else float(limit)
                    ),
                    "lookback_weeks": 104,
                    "minimum_history_weeks": 52,
                    "warmup": warmup,
                    "available_from": availability["available_from"],
                    "publish_date": availability["publish_date"],
                    "first_available_date": availability[
                        "first_available_date"
                    ],
                    "availability_policy": availability[
                        "availability_policy"
                    ],
                    "availability_confidence": availability[
                        "availability_confidence"
                    ],
                    "lookahead_safe": availability["lookahead_safe"],
                    "as_of_date": availability.get("as_of_date"),
                },
                ensure_ascii=False,
            ),
        ))
    conn.execute("DELETE FROM market_regimes WHERE method=?", (method,))
    conn.executemany(
        """
        INSERT INTO market_regimes(
          trade_date,method,regime,is_proxy,source_series,metric_version,
          details_json
        ) VALUES(?,?,?,?,?,?,?)
        """,
        rows,
    )
    conn.commit()
    return {
        "status": "success",
        "method": method,
        "series_id": series_id,
        "rows": len(rows),
        "stress_rows": sum(1 for row in rows if row[2] == "stress"),
        "first_date": rows[0][0] if rows else None,
        "last_date": rows[-1][0] if rows else None,
        "availability": availability,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-db", default=str(DEFAULT_SOURCE))
    parser.add_argument("--target-db", default=str(OUT_DB))
    parser.add_argument("--import-core", action="store_true")
    parser.add_argument("--build-regime", action="store_true")
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    if args.summary:
        result = market_summary(Path(args.target_db))
    elif args.import_core:
        result = import_market_series(
            Path(args.source_db),
            Path(args.target_db),
        )
    elif args.build_regime:
        target = sqlite3.connect(args.target_db)
        try:
            ensure_schema(target)
            result = refresh_independent_market_regimes(target)
        finally:
            target.close()
    else:
        parser.error("choose --import-core, --build-regime or --summary")
        return
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
