"""Phase 2B core factor-return construction from governed market series.

Only the five factors whose inputs and constructions are already governed are
built here: MARKET, BOND and the SIZE / MICROCAP / LOW_VOL proxy spreads.
No regression, alpha/beta or strategy scoring is implemented in this module.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from .factor_definitions import FACTOR_CATALOG_VERSION
from .factor_sources import FACTOR_SOURCE_REGISTRY_VERSION
from .integrate import OUT_DB
from .migrations import ensure_schema
from .time_availability import (
    WEEKLY_PERIOD_FREQUENCY,
    market_series_observations,
    normalize_as_of_date,
    optional_revision_as_of_clause,
)

FACTOR_SERIES_CONSTRUCTION_VERSION = "v2.1-factor-series-1.0"
FACTOR_SERIES_SOURCE_ID = "portfolio_system.market_series"
FACTOR_SERIES_SOURCE_VERSION_LABEL = "market_series_catalog"

# factor_code -> ((series_id, sign), ...)
CORE_FACTOR_INPUTS: dict[str, tuple[tuple[str, float], ...]] = {
    "MARKET": (("WIND::H00985.CSI", 1.0),),
    "BOND": (("NEODATA::CBA00201.CS", 1.0),),
    "SIZE": (
        ("WIND::H00852.SH", 1.0),
        ("WIND::H00985.CSI", -1.0),
    ),
    "MICROCAP": (
        ("WIND::8841431.WI", 1.0),
        ("WIND::H00985.CSI", -1.0),
    ),
    "LOW_VOL": (
        ("WIND::H20955.CSI", 1.0),
        ("WIND::H00985.CSI", -1.0),
    ),
}
CORE_FACTOR_CODES = tuple(CORE_FACTOR_INPUTS)
RETURN_TYPES = {
    "MARKET": "TOTAL_RETURN",
    "BOND": "TOTAL_RETURN",
    "SIZE": "TOTAL_RETURN_SPREAD_PROXY",
    "MICROCAP": "TOTAL_RETURN_SPREAD_PROXY",
    "LOW_VOL": "TOTAL_RETURN_SPREAD_PROXY",
}
QUALITY_FLAGS = {
    "MARKET": "TOTAL_RETURN",
    "BOND": "TOTAL_RETURN",
    "SIZE": "PROXY_SPREAD",
    "MICROCAP": "PROXY_SPREAD",
    "LOW_VOL": "PROXY_SPREAD",
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _connect(db: Path = OUT_DB, readonly: bool = True) -> sqlite3.Connection:
    path = Path(db).resolve()
    mode = "ro" if readonly else "rwc"
    conn = sqlite3.connect(
        path.as_uri() + f"?mode={mode}",
        uri=True,
        timeout=90,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=90000")
    return conn


def _normalise_factor_codes(codes: Any) -> tuple[str, ...]:
    if codes is None or codes == "":
        return CORE_FACTOR_CODES
    if isinstance(codes, str):
        requested = [part.strip().upper() for part in codes.split(",")]
    else:
        requested = [str(part).strip().upper() for part in codes]
    requested = tuple(dict.fromkeys(code for code in requested if code))
    unknown = [code for code in requested if code not in CORE_FACTOR_INPUTS]
    if unknown:
        raise ValueError(
            "当前Phase 2B只支持构建已治理核心因子: "
            + ", ".join(CORE_FACTOR_CODES)
            + f"；不支持: {', '.join(unknown)}"
        )
    return requested


def _hash_inputs(
    loaded: dict[str, dict[str, Any]],
    factor_code: str,
) -> str:
    parts: list[str] = [factor_code, FACTOR_SERIES_CONSTRUCTION_VERSION]
    for series_id in sorted(loaded):
        catalog = loaded[series_id].get("catalog") or {}
        parts.append(
            "CATALOG|"
            + "|".join(
                str(catalog.get(key) or "")
                for key in (
                    "series_id",
                    "return_type",
                    "publish_date",
                    "first_available_date",
                    "quality_flag",
                    "source",
                    "code",
                )
            )
        )
        observations = loaded[series_id]["observations"]
        for row in observations.itertuples(index=False):
            date_value = pd.Timestamp(
                row.observation_date
            ).strftime("%Y-%m-%d")
            available_value = pd.Timestamp(
                row.available_at
            ).strftime("%Y-%m-%d")
            parts.append(
                f"{series_id}|{date_value}|{float(row.value):.15g}"
                f"|{available_value}"
            )
    return hashlib.sha256(
        "\n".join(parts).encode("utf-8")
    ).hexdigest()


def _load_market_series_input(
    conn: sqlite3.Connection,
    series_id: str,
    as_of_date: Any = None,
) -> dict[str, Any]:
    catalog_row = conn.execute(
        "SELECT * FROM market_series_catalog WHERE series_id=?",
        (series_id,),
    ).fetchone()
    if catalog_row is None:
        raise ValueError(f"缺少市场序列目录: {series_id}")
    revision_clause, revision_params = optional_revision_as_of_clause(
        conn, "market_series", as_of_date
    )
    rows = conn.execute(
        f"""
        SELECT trade_date,close_value
        FROM market_series
        WHERE series_id=? AND close_value IS NOT NULL
        {revision_clause}
        ORDER BY trade_date
        """,
        (series_id, *revision_params),
    ).fetchall()
    if not rows:
        raise ValueError(f"缺少市场序列数据: {series_id}")
    observations, metadata = market_series_observations(
        [row["trade_date"] for row in rows],
        [row["close_value"] for row in rows],
        dict(catalog_row),
        as_of_date=as_of_date,
    )
    if observations.empty:
        raise ValueError(
            f"市场序列没有满足可用时间/截止日期的观测: {series_id}"
        )
    return {
        "observations": observations,
        "metadata": metadata,
        "catalog": dict(catalog_row),
    }


def _compute_factor_frame(
    conn: sqlite3.Connection,
    factor_code: str,
    as_of_date: Any = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    factor_row = conn.execute(
        "SELECT * FROM factor_catalog WHERE factor_code=?",
        (factor_code,),
    ).fetchone()
    if factor_row is None:
        raise ValueError(f"因子目录缺少: {factor_code}")
    inputs = CORE_FACTOR_INPUTS[factor_code]
    loaded: dict[str, dict[str, Any]] = {}
    for series_id, _sign in inputs:
        loaded[series_id] = _load_market_series_input(
            conn, series_id, as_of_date=as_of_date
        )

    value_frames = []
    availability_frames = []
    for series_id, _sign in inputs:
        observations = loaded[series_id]["observations"].copy()
        observations["observation_date"] = pd.to_datetime(
            observations["observation_date"]
        ).dt.normalize()
        observations["available_at"] = pd.to_datetime(
            observations["available_at"]
        ).dt.normalize()
        observations = observations.set_index("observation_date")
        value_frames.append(
            observations["value"].astype(float).rename(series_id)
        )
        availability_frames.append(
            observations["available_at"].rename(series_id)
        )
    values = (
        pd.concat(value_frames, axis=1, join="inner")
        .dropna(how="any")
        .sort_index()
    )
    if values.empty:
        raise ValueError(f"因子输入没有共同交易日: {factor_code}")
    availability = pd.concat(
        availability_frames, axis=1, join="inner"
    ).reindex(values.index)

    weekly_levels = (
        values.resample(WEEKLY_PERIOD_FREQUENCY).last().dropna(how="any")
    )
    if len(weekly_levels) < 2:
        raise ValueError(f"因子输入不足以形成周收益: {factor_code}")
    weekly_last_date = (
        pd.Series(values.index, index=values.index)
        .resample(WEEKLY_PERIOD_FREQUENCY)
        .max()
        .reindex(weekly_levels.index)
    )
    weekly_availability = (
        availability.resample(WEEKLY_PERIOD_FREQUENCY)
        .last()
        .reindex(weekly_levels.index)
        .max(axis=1)
    )
    returns = weekly_levels.pct_change(fill_method=None).dropna(how="any")
    if returns.empty:
        raise ValueError(f"因子周收益为空: {factor_code}")
    factor_returns = pd.Series(0.0, index=returns.index, dtype=float)
    for series_id, sign in inputs:
        factor_returns = factor_returns + sign * returns[series_id]

    frame = pd.DataFrame(
        {
            "period_end": weekly_last_date.loc[returns.index],
            "period_start": weekly_last_date.shift(1).loc[returns.index],
            "available_at": weekly_availability.loc[returns.index],
            "return_value": factor_returns,
        }
    )
    frame = frame.dropna()
    history_start = factor_row["history_start"]
    if history_start:
        frame = frame.loc[
            frame["period_end"] >= pd.Timestamp(history_start)
        ]
    if frame.empty:
        raise ValueError(
            f"因子在历史起点后没有有效周收益: {factor_code}"
        )
    frame["observation_date"] = frame["period_end"]
    frame = frame.reset_index(drop=True)
    input_hash = _hash_inputs(loaded, factor_code)
    summary = {
        "factor_code": factor_code,
        "source_db": FACTOR_SERIES_SOURCE_ID,
        "source_series": [
            {"series_id": series_id, "sign": sign}
            for series_id, sign in inputs
        ],
        "rows": int(len(frame)),
        "start_date": frame["period_end"].min().strftime("%Y-%m-%d"),
        "end_date": frame["period_end"].max().strftime("%Y-%m-%d"),
        "available_at_min": frame["available_at"].min().strftime("%Y-%m-%d"),
        "available_at_max": frame["available_at"].max().strftime("%Y-%m-%d"),
        "input_hash": input_hash,
        "factor_confidence": factor_row["confidence"],
        "history_start": history_start,
        "source_version_label": FACTOR_SERIES_SOURCE_VERSION_LABEL,
    }
    return frame, summary


def _frame_to_rows(
    frame: pd.DataFrame,
    factor_code: str,
    *,
    factor_version: str,
    source_version: str,
    confidence: str,
    quality_flag: str,
    created_at: str,
) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = []
    source_series = "|".join(
        series_id for series_id, _sign in CORE_FACTOR_INPUTS[factor_code]
    )
    for item in frame.itertuples(index=False):
        rows.append(
            (
                factor_code,
                item.period_end.strftime("%Y-%m-%d"),
                item.period_start.strftime("%Y-%m-%d"),
                item.period_end.strftime("%Y-%m-%d"),
                item.available_at.strftime("%Y-%m-%d"),
                float(item.return_value),
                RETURN_TYPES[factor_code],
                "weekly",
                FACTOR_SERIES_SOURCE_ID,
                source_series,
                source_version,
                factor_version,
                FACTOR_SERIES_CONSTRUCTION_VERSION,
                quality_flag,
                confidence,
                1,
                created_at,
                created_at,
            )
        )
    return rows


def build_core_factor_series(
    factor_codes: Any = None,
    *,
    as_of_date: Any = None,
    persist: bool = True,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    """Build and optionally persist core factor-return series.

    The returned summary is JSON-serialisable and is also stored in
    ``factor_data_runs`` when persisted.  Only already governed market series
    are used.  No factor regression is performed here.
    """

    codes = _normalise_factor_codes(factor_codes)
    cutoff = normalize_as_of_date(as_of_date)
    started_at = _now()
    frames: dict[str, pd.DataFrame] = {}
    summaries: list[dict[str, Any]] = []
    catalog_versions: list[str] = []
    read_conn = _connect(db, readonly=True)
    try:
        source_row = read_conn.execute(
            "SELECT status,allowed_for_formal FROM factor_data_sources "
            "WHERE source_id=?",
            (FACTOR_SERIES_SOURCE_ID,),
        ).fetchone()
        if (
            source_row is None
            or source_row["status"] != "GOVERNED"
            or not source_row["allowed_for_formal"]
        ):
            raise ValueError(
                "因子输入来源未通过治理，禁止构建正式因子序列: "
                + FACTOR_SERIES_SOURCE_ID
            )
        for factor_code in codes:
            factor_row = read_conn.execute(
                "SELECT catalog_version,definition_status FROM factor_catalog "
                "WHERE factor_code=?",
                (factor_code,),
            ).fetchone()
            if factor_row is None:
                raise ValueError(f"因子目录缺少: {factor_code}")
            if factor_row["definition_status"] != "CONFIRMED":
                raise ValueError(
                    f"因子定义未确认，禁止构建: {factor_code}"
                )
            catalog_versions.append(str(factor_row["catalog_version"]))
            frame, summary = _compute_factor_frame(
                read_conn, factor_code, as_of_date=cutoff
            )
            frames[factor_code] = frame
            summaries.append(summary)
    finally:
        read_conn.close()

    catalog_version = (
        catalog_versions[0]
        if len(set(catalog_versions)) == 1
        else FACTOR_CATALOG_VERSION
    )
    combined_payload = json.dumps(
        {
            "factor_codes": list(codes),
            "as_of_date": cutoff.isoformat() if cutoff else None,
            "construction_version": FACTOR_SERIES_CONSTRUCTION_VERSION,
            "source_id": FACTOR_SERIES_SOURCE_ID,
            "source_registry_version": FACTOR_SOURCE_REGISTRY_VERSION,
            "catalog_version": catalog_version,
            "summaries": summaries,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    config_hash = hashlib.sha256(
        combined_payload.encode("utf-8")
    ).hexdigest()
    input_hash = hashlib.sha256(
        "|".join(
            summary["input_hash"]
            for summary in sorted(
                summaries, key=lambda item: item["factor_code"]
            )
        ).encode("utf-8")
    ).hexdigest()
    summary_payload = {
        "api_version": "v5",
        "status": "success",
        "operation": "build_core_factor_series",
        "as_of_date": cutoff.isoformat() if cutoff else None,
        "construction_version": FACTOR_SERIES_CONSTRUCTION_VERSION,
        "catalog_version": catalog_version,
        "source_id": FACTOR_SERIES_SOURCE_ID,
        "source_registry_version": FACTOR_SOURCE_REGISTRY_VERSION,
        "factors": summaries,
        "rows_written": sum(len(frame) for frame in frames.values()),
        "series_count": len(frames),
        "input_hash": input_hash,
        "config_hash": config_hash,
        "persisted": bool(persist),
    }
    if not persist:
        summary_payload["run_id"] = None
        return summary_payload

    now = _now()
    write_conn = _connect(db, readonly=False)
    try:
        ensure_schema(write_conn)
        run_id = None
        with write_conn:
            cursor = write_conn.execute(
                """
                INSERT INTO factor_data_runs(
                  run_type,source_id,factor_codes_json,requested_as_of,status,
                  series_count,rows_written,start_date,end_date,
                  catalog_version,construction_version,input_hash,config_hash,
                  summary_json,warnings_json,message,started_at,finished_at,
                  created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "BUILD_FACTOR_SERIES",
                    FACTOR_SERIES_SOURCE_ID,
                    json.dumps(list(codes), ensure_ascii=False),
                    cutoff.isoformat() if cutoff else None,
                    "success",
                    len(frames),
                    summary_payload["rows_written"],
                    min(
                        item["start_date"]
                        for item in summaries
                        if item.get("start_date")
                    ),
                    max(
                        item["end_date"]
                        for item in summaries
                        if item.get("end_date")
                    ),
                    catalog_version,
                    FACTOR_SERIES_CONSTRUCTION_VERSION,
                    input_hash,
                    config_hash,
                    json.dumps(
                        {"factors": summaries},
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    json.dumps(
                        [
                            "PROXY_SPREAD 因子仅用于明确标注的研究预览"
                        ]
                        if any(
                            "PROXY" in RETURN_TYPES[code]
                            for code in codes
                        )
                        else [],
                        ensure_ascii=False,
                    ),
                    "Built core factor-return series from governed market series",
                    started_at,
                    now,
                    now,
                ),
            )
            run_id = int(cursor.lastrowid)
            for factor_code in codes:
                factor_row = write_conn.execute(
                    "SELECT catalog_version,confidence FROM factor_catalog "
                    "WHERE factor_code=?",
                    (factor_code,),
                ).fetchone()
                factor_version = str(factor_row["catalog_version"])
                confidence = str(factor_row["confidence"])
                rows = _frame_to_rows(
                    frames[factor_code],
                    factor_code,
                    factor_version=factor_version,
                    source_version=input_hash,
                    confidence=confidence,
                    quality_flag=QUALITY_FLAGS[factor_code],
                    created_at=now,
                )
                write_conn.execute(
                    "UPDATE factor_return_series SET is_primary=0 "
                    "WHERE factor_code=?",
                    (factor_code,),
                )
                write_conn.execute(
                    "DELETE FROM factor_return_series "
                    "WHERE factor_code=? AND construction_version=?",
                    (factor_code, FACTOR_SERIES_CONSTRUCTION_VERSION),
                )
                write_conn.executemany(
                    """
                    INSERT INTO factor_return_series(
                      factor_code,observation_date,period_start,period_end,
                      available_at,return_value,return_type,frequency,source,
                      source_series_id,source_version,factor_version,
                      construction_version,quality_flag,confidence,is_primary,
                      ingested_at,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    rows,
                )
                write_conn.execute(
                    """
                    UPDATE factor_catalog
                    SET series_status='GENERATED',
                        quality_status='UNASSESSED',
                        updated_at=?
                    WHERE factor_code=?
                    """,
                    (now, factor_code),
                )
        summary_payload["run_id"] = run_id
        summary_payload["persisted"] = True
        return summary_payload
    finally:
        write_conn.close()


def load_factor_returns(
    factor_codes: Any = None,
    *,
    as_of_date: Any = None,
    db: Path = OUT_DB,
) -> pd.DataFrame:
    """Read primary factor-return rows with an inclusive availability cutoff."""

    codes = _normalise_factor_codes(factor_codes)
    cutoff = normalize_as_of_date(as_of_date)
    conn = _connect(db, readonly=True)
    try:
        placeholders = ",".join("?" for _ in codes)
        sql = (
            "SELECT * FROM factor_return_series "
            f"WHERE factor_code IN ({placeholders}) AND is_primary=1"
        )
        params: list[Any] = list(codes)
        if cutoff is not None:
            sql += " AND available_at<=? AND observation_date<=?"
            params.extend([cutoff.isoformat(), cutoff.isoformat()])
        sql += " ORDER BY factor_code, observation_date"
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    if not rows:
        return pd.DataFrame()
    frame = pd.DataFrame([dict(row) for row in rows])
    for column in (
        "observation_date",
        "period_start",
        "period_end",
        "available_at",
    ):
        if column in frame:
            frame[column] = pd.to_datetime(
                frame[column], errors="coerce"
            ).dt.normalize()
    frame["return_value"] = pd.to_numeric(
        frame["return_value"], errors="coerce"
    )
    return frame


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Build or inspect Phase 2B core factor-return series."
    )
    parser.add_argument(
        "--build",
        action="store_true",
        help="Build and persist core factor-return series.",
    )
    parser.add_argument(
        "--factor-codes",
        default="",
        help="Comma-separated factor codes; default all core factors.",
    )
    parser.add_argument(
        "--as-of",
        default="",
        help="Optional as-of date for a calculation-only check.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the full JSON summary.",
    )
    args = parser.parse_args()
    if not args.build:
        frame = load_factor_returns(
            args.factor_codes or None,
            as_of_date=args.as_of or None,
        )
        payload = {
            "rows": len(frame),
            "factors": (
                sorted(frame["factor_code"].unique().tolist())
                if not frame.empty
                else []
            ),
        }
    else:
        payload = build_core_factor_series(
            args.factor_codes or None,
            as_of_date=args.as_of or None,
            persist=True,
        )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif args.build:
        print(
            "BUILT",
            payload.get("series_count"),
            "factor series,",
            payload.get("rows_written"),
            "rows; run_id=",
            payload.get("run_id"),
        )
    else:
        print(
            "FACTOR_ROWS",
            payload["rows"],
            "FACTORS",
            ",".join(payload["factors"]),
        )


if __name__ == "__main__":
    main()
