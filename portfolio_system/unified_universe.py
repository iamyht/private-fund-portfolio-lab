#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified public/private catalog and cross-database NAV adapter."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

from .analytics import (
    METRIC_VERSION,
    MetricConfig,
    _series_from_rows,
    calendar_return_matrix,
    drawdown_details,
    interval_metrics,
    series_metrics,
)
from .integrate import OUT_DB
from .migrations import CURRENT_SCHEMA_VERSION, ensure_schema
from .mixed_poc import fund_family_key
from .time_availability import (
    filter_observations_as_of,
    normalize_as_of_date,
    normalize_policy,
    private_nav_observations,
    public_nav_observations,
    weekly_return_frame,
)


PUBLIC = "public"
PRIVATE = "private"
PUBLIC_SOURCE_KEY = "public_fund_real"
PRIVATE_SOURCE_KEY = "private_fund_analysis"
DEFAULT_PUBLIC_DB = Path(
    r"D:\mysw\公募筛选组合回测系统\app\database\fund_real.db"
)
DEFAULT_PRIVATE_DB = Path(OUT_DB)

METRIC_COLUMNS = (
    "display_name",
    "strategy",
    "company",
    "manager",
    "primary_source",
    "primary_quality",
    "nav_count",
    "weekly_obs",
    "analysis_obs",
    "start_date",
    "end_date",
    "years",
    "total_return",
    "annual_return",
    "annual_arithmetic_return",
    "annual_vol",
    "sharpe",
    "sharpe_cagr_legacy",
    "downside_vol",
    "sortino",
    "calmar",
    "max_drawdown",
    "skew",
    "excess_kurtosis",
    "var95_loss",
    "var99_loss",
    "es95",
    "es99",
    "es95_loss",
    "es99_loss",
    "tail_count95",
    "tail_count99",
    "positive_rate",
    "median_gap_days",
    "frequency_class",
    "annualization_factor",
    "autocorr1",
    "zero_return_rate",
    "worst_4w",
    "worst_12w",
    "worst_26w",
    "best_1w_share",
    "best_4w_share",
    "best_8w_share",
    "cagr_ex_best_1",
    "cagr_ex_best_4",
    "cagr_ex_best_8",
    "concentration_flag",
    "max_gap_days",
    "gap_p95_days",
    "long_gap_rate",
    "data_quality_grade",
    "data_quality_reasons_json",
    "volatility_regime_ratio",
    "rolling_vol_13w",
    "rolling_vol_52w",
    "rolling_sharpe_26w",
    "rolling_sharpe_52w",
    "cagr_12w",
    "cagr_26w",
    "cagr_52w",
    "cagr_156w",
    "smoothing_flag",
    "metric_version",
    "sample_policy",
    "warnings_json",
    "computed_at",
    "frequency_days",
)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def global_id_for(asset_class: str, source_id: str) -> str:
    source_id = str(source_id).strip()
    if asset_class == PUBLIC:
        return f"OF:{source_id}"
    if asset_class == PRIVATE:
        return source_id
    raise ValueError(f"不支持的资产类别: {asset_class}")


def _json_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _file_fingerprint(path: Path) -> tuple[int, str]:
    stat = path.stat()
    modified = datetime.fromtimestamp(
        stat.st_mtime,
        tz=timezone.utc,
    ).astimezone().isoformat(timespec="seconds")
    return stat.st_size, modified


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def connect_public(path: Path = DEFAULT_PUBLIC_DB) -> sqlite3.Connection:
    path = Path(path).resolve()
    conn = sqlite3.connect(
        path.as_uri() + "?immutable=1",
        uri=True,
        timeout=120,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def connect_private(
    path: Path = DEFAULT_PRIVATE_DB,
    readonly: bool = True,
) -> sqlite3.Connection:
    path = Path(path).resolve()
    if readonly:
        conn = sqlite3.connect(
            path.as_uri() + "?immutable=1",
            uri=True,
            timeout=120,
        )
        conn.execute("PRAGMA query_only=ON")
    else:
        conn = sqlite3.connect(path, timeout=120)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=120000")
    return conn


def _metric_payload(global_id: str, asset_class: str, row: dict[str, Any]) -> dict:
    values = {
        column: row.get(column)
        for column in METRIC_COLUMNS
    }
    values["global_id"] = global_id
    values["asset_class"] = asset_class
    return values


def _insert_metric(conn: sqlite3.Connection, payload: dict[str, Any]) -> None:
    columns = ("global_id", "asset_class", *METRIC_COLUMNS)
    conn.execute(
        f"""
        INSERT OR REPLACE INTO instrument_metric_snapshot(
          {','.join(columns)}
        ) VALUES({','.join('?' for _ in columns)})
        """,
        [payload.get(column) for column in columns],
    )


def _insert_catalog(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    columns = (
        "global_id",
        "asset_class",
        "source_key",
        "source_id",
        "display_name",
        "full_name",
        "strategy",
        "strategy_l1",
        "strategy_l2",
        "company",
        "manager",
        "inception_date",
        "status",
        "is_sale",
        "fund_family",
        "source_quality",
        "nav_count",
        "first_date",
        "last_date",
        "metadata_json",
        "updated_at",
    )
    conn.execute(
        f"""
        INSERT OR REPLACE INTO instrument_catalog(
          {','.join(columns)}
        ) VALUES({','.join('?' for _ in columns)})
        """,
        [row.get(column) for column in columns],
    )


def _register_source(
    conn: sqlite3.Connection,
    source_key: str,
    asset_class: str,
    db_path: Path,
    data_cutoff: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO unified_source_registry(
          source_key,asset_class,db_path,access_mode,enabled,schema_version,
          data_cutoff,notes,updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?)
        ON CONFLICT(source_key) DO UPDATE SET
          asset_class=excluded.asset_class,
          db_path=excluded.db_path,
          access_mode=excluded.access_mode,
          enabled=1,
          schema_version=excluded.schema_version,
          data_cutoff=excluded.data_cutoff,
          notes=excluded.notes,
          updated_at=excluded.updated_at
        """,
        (
            source_key,
            asset_class,
            str(db_path.resolve()),
            "immutable_readonly",
            1,
            CURRENT_SCHEMA_VERSION,
            data_cutoff,
            "Raw NAV remains in the source database; only catalog and metrics are unified.",
            _now(),
        ),
    )


def _refresh_private(conn: sqlite3.Connection, private_db: Path) -> tuple[int, int]:
    source_conn = connect_private(private_db)
    try:
        products = source_conn.execute("SELECT * FROM products").fetchall()
        metrics_rows = source_conn.execute(
            "SELECT * FROM product_metrics"
        ).fetchall()
    finally:
        source_conn.close()
    now = _now()
    for row in products:
        product = dict(row)
        _insert_catalog(
            conn,
            {
                "global_id": product["canonical_id"],
                "asset_class": PRIVATE,
                "source_key": PRIVATE_SOURCE_KEY,
                "source_id": product["canonical_id"],
                "display_name": product["display_name"],
                "full_name": product.get("full_name"),
                "strategy": product.get("strategy") or "未分类",
                "strategy_l1": product.get("strategy_l1"),
                "strategy_l2": product.get("strategy_l2"),
                "company": product.get("company"),
                "manager": product.get("manager"),
                "inception_date": product.get("inception_date"),
                "status": product.get("status"),
                "is_sale": product.get("is_sale"),
                "fund_family": fund_family_key(product["display_name"]),
                "source_quality": product.get("primary_quality"),
                "nav_count": product.get("nav_count"),
                "first_date": product.get("first_date"),
                "last_date": product.get("last_date"),
                "metadata_json": json.dumps(
                    {
                        "sources": product.get("sources"),
                        "source_count": product.get("source_count"),
                        "reg_number": product.get("reg_number"),
                    },
                    ensure_ascii=False,
                ),
                "updated_at": now,
            },
        )
    for row in metrics_rows:
        metric = dict(row)
        metric["global_id"] = metric["canonical_id"]
        metric["asset_class"] = PRIVATE
        _insert_metric(conn, _metric_payload(
            metric["canonical_id"],
            PRIVATE,
            metric,
        ))
    return len(products), len(metrics_rows)


def _iter_public_nav(
    conn: sqlite3.Connection,
) -> Iterable[tuple[str, list[tuple[str, float]]]]:
    current_id = None
    values: list[tuple[str, float]] = []
    rows = conn.execute(
        """
        SELECT fund_id,date,COALESCE(adj_nav,nav) adjusted_nav
        FROM fund_nav
        WHERE COALESCE(adj_nav,nav)>0
        ORDER BY fund_id,date
        """
    )
    for row in rows:
        fund_id = str(row["fund_id"])
        if current_id is None:
            current_id = fund_id
        elif fund_id != current_id:
            yield current_id, values
            current_id = fund_id
            values = []
        values.append((str(row["date"]), float(row["adjusted_nav"])))
    if current_id is not None:
        yield current_id, values


def _public_metric_row(summary: dict[str, Any] | None) -> dict[str, Any]:
    if not summary:
        return {}
    values = {
        column: summary.get(column)
        for column in METRIC_COLUMNS
    }
    values["weekly_obs"] = summary.get("analysis_obs")
    values["data_quality_reasons_json"] = _json_value(
        summary.get("data_quality_reasons", [])
    )
    values["warnings_json"] = _json_value(summary.get("warnings", []))
    values["metric_version"] = METRIC_VERSION
    values["sample_policy"] = "native_frequency"
    values["computed_at"] = _now()
    return values


def _refresh_public(
    conn: sqlite3.Connection,
    public_db: Path,
    metric_limit: int | None = None,
    include_metrics: bool = True,
) -> tuple[int, int, int]:
    source_conn = connect_public(public_db)
    now = _now()
    try:
        funds = source_conn.execute(
            """
            SELECT f.fund_code,f.fund_name,f.manager,f.fund_company,
                   f.inception_date,f.fund_type,f.strategy_type,f.benchmark,
                   f.status,f.aum_billion,
                   s.nav_count,s.first_date,s.last_date
            FROM fund f
            LEFT JOIN (
              SELECT fund_id,COUNT(*) nav_count,MIN(date) first_date,MAX(date) last_date
              FROM fund_nav GROUP BY fund_id
            ) s ON s.fund_id=f.fund_code
            ORDER BY f.fund_code
            """
        ).fetchall()
        for row in funds:
            fund = dict(row)
            global_id = global_id_for(PUBLIC, fund["fund_code"])
            _insert_catalog(
                conn,
                {
                    "global_id": global_id,
                    "asset_class": PUBLIC,
                    "source_key": PUBLIC_SOURCE_KEY,
                    "source_id": fund["fund_code"],
                    "display_name": fund["fund_name"],
                    "full_name": fund["fund_name"],
                    "strategy": fund.get("fund_type") or "未分类",
                    "strategy_l1": "公募基金",
                    "strategy_l2": fund.get("fund_type"),
                    "company": fund.get("fund_company"),
                    "manager": fund.get("manager"),
                    "inception_date": fund.get("inception_date"),
                    "status": fund.get("status"),
                    "is_sale": None,
                    "fund_family": fund_family_key(fund["fund_name"]),
                    "source_quality": "public_adj_nav",
                    "nav_count": fund.get("nav_count"),
                    "first_date": fund.get("first_date"),
                    "last_date": fund.get("last_date"),
                    "metadata_json": json.dumps(
                        {
                            "benchmark": fund.get("benchmark"),
                            "strategy_type": fund.get("strategy_type"),
                            "aum_billion": fund.get("aum_billion"),
                        },
                        ensure_ascii=False,
                    ),
                    "updated_at": now,
                },
            )
        metric_rows = 0
        skipped = 0
        if include_metrics:
            config = MetricConfig()
            for fund_id, values in _iter_public_nav(source_conn):
                if metric_limit is not None and metric_rows >= metric_limit:
                    break
                series = _series_from_rows(values)
                summary = series_metrics(series, config=config)
                if not summary:
                    skipped += 1
                    continue
                summary.pop("weekly_series", None)
                metric = _public_metric_row(summary)
                catalog = conn.execute(
                    """
                    SELECT display_name,strategy,company,manager
                    FROM instrument_catalog WHERE global_id=?
                    """,
                    (global_id_for(PUBLIC, fund_id),),
                ).fetchone()
                if catalog is None:
                    skipped += 1
                    continue
                metric.update(dict(catalog))
                metric["primary_source"] = "public_fund"
                metric["primary_quality"] = "public_adj_nav"
                _insert_metric(
                    conn,
                    _metric_payload(
                        global_id_for(PUBLIC, fund_id),
                        PUBLIC,
                        metric,
                    ),
                )
                metric_rows += 1
        return len(funds), metric_rows, skipped
    finally:
        source_conn.close()


def refresh_unified_universe(
    private_db: Path = DEFAULT_PRIVATE_DB,
    public_db: Path = DEFAULT_PUBLIC_DB,
    include_public_metrics: bool = True,
    public_metric_limit: int | None = None,
    hash_sources: bool = True,
) -> dict[str, Any]:
    private_db = Path(private_db).resolve()
    public_db = Path(public_db).resolve()
    public_hash = _file_sha256(public_db) if hash_sources else None
    private_hash = _file_sha256(private_db) if hash_sources else None
    conn = connect_private(private_db, readonly=False)
    started = _now()
    try:
        ensure_schema(conn)
        public_conn = connect_public(public_db)
        try:
            public_cutoff = public_conn.execute(
                "SELECT MAX(date) FROM fund_nav"
            ).fetchone()[0]
        finally:
            public_conn.close()
        private_cutoff = conn.execute(
            "SELECT MAX(nav_date) FROM nav_history"
        ).fetchone()[0]
        _register_source(
            conn,
            PRIVATE_SOURCE_KEY,
            PRIVATE,
            private_db,
            private_cutoff,
        )
        _register_source(
            conn,
            PUBLIC_SOURCE_KEY,
            PUBLIC,
            public_db,
            public_cutoff,
        )
        conn.execute(
            "DELETE FROM instrument_catalog WHERE asset_class=?",
            (PRIVATE,),
        )
        conn.execute(
            "DELETE FROM instrument_metric_snapshot WHERE asset_class=?",
            (PRIVATE,),
        )
        private_catalog, private_metrics = _refresh_private(conn, private_db)
        conn.execute(
            "DELETE FROM instrument_catalog WHERE asset_class=?",
            (PUBLIC,),
        )
        conn.execute(
            "DELETE FROM instrument_metric_snapshot WHERE asset_class=?",
            (PUBLIC,),
        )
        public_catalog, public_metrics, public_skipped = _refresh_public(
            conn,
            public_db,
            metric_limit=public_metric_limit,
            include_metrics=include_public_metrics,
        )
        finished = _now()
        conn.executemany(
            """
            INSERT INTO unified_import_runs(
              asset_class,source_key,status,catalog_rows,metric_rows,
              skipped_rows,source_sha256,started_at,finished_at,message
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    PRIVATE,
                    PRIVATE_SOURCE_KEY,
                    "success",
                    private_catalog,
                    private_metrics,
                    0,
                    private_hash,
                    started,
                    finished,
                    "Private catalog copied from source database.",
                ),
                (
                    PUBLIC,
                    PUBLIC_SOURCE_KEY,
                    "success",
                    public_catalog,
                    public_metrics,
                    public_skipped,
                    public_hash,
                    started,
                    finished,
                    (
                        "Public catalog and native-frequency metrics; raw NAV not copied."
                        if include_public_metrics
                        else "Public catalog only; metrics skipped."
                    ),
                ),
            ],
        )
        conn.commit()
        public_size, public_modified = _file_fingerprint(public_db)
        private_size, private_modified = _file_fingerprint(private_db)
        return {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "private": {
                "catalog_rows": private_catalog,
                "metric_rows": private_metrics,
                "cutoff": private_cutoff,
                "size": private_size,
                "modified_at": private_modified,
                "sha256": private_hash,
            },
            "public": {
                "catalog_rows": public_catalog,
                "metric_rows": public_metrics,
                "skipped_rows": public_skipped,
                "cutoff": public_cutoff,
                "size": public_size,
                "modified_at": public_modified,
                "sha256": public_hash,
            },
            "started_at": started,
            "finished_at": finished,
        }
    finally:
        conn.close()


def universe_stats(private_db: Path = DEFAULT_PRIVATE_DB) -> dict[str, Any]:
    conn = connect_private(private_db)
    try:
        classes = {
            row["asset_class"]: {
                "catalog": row["catalog"],
                "metrics": row["metrics"],
                "last_date": row["last_date"],
            }
            for row in conn.execute(
                """
                SELECT c.asset_class,COUNT(*) catalog,
                       SUM(CASE WHEN m.global_id IS NOT NULL THEN 1 ELSE 0 END) metrics,
                       MAX(c.last_date) last_date
                FROM instrument_catalog c
                LEFT JOIN instrument_metric_snapshot m ON m.global_id=c.global_id
                GROUP BY c.asset_class
                """
            )
        }
        sources = [
            dict(row)
            for row in conn.execute(
                """
                SELECT source_key,asset_class,db_path,access_mode,enabled,
                       schema_version,data_cutoff,updated_at
                FROM unified_source_registry ORDER BY asset_class
                """
            )
        ]
        imports = [
            dict(row)
            for row in conn.execute(
                """
                SELECT run_id,asset_class,status,catalog_rows,metric_rows,
                       skipped_rows,started_at,finished_at,message
                FROM unified_import_runs ORDER BY run_id DESC LIMIT 8
                """
            )
        ]
        strategies = [
            dict(row)
            for row in conn.execute(
                """
                SELECT asset_class,strategy,COUNT(*) n
                FROM instrument_catalog
                GROUP BY asset_class,strategy
                ORDER BY asset_class,n DESC,strategy
                """
            )
        ]
        return {
            "schema_version": conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()[0],
            "classes": classes,
            "sources": sources,
            "recent_imports": imports,
            "strategies": strategies,
        }
    finally:
        conn.close()


def _catalog_row(
    private_db: Path,
    global_id: str,
) -> dict[str, Any] | None:
    conn = connect_private(private_db)
    try:
        row = conn.execute(
            "SELECT * FROM instrument_catalog WHERE global_id=?",
            (global_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _source_paths(private_db: Path) -> dict[str, Path]:
    conn = connect_private(private_db)
    try:
        return {
            row["asset_class"]: Path(row["db_path"])
            for row in conn.execute(
                """
                SELECT asset_class,db_path FROM unified_source_registry
                WHERE enabled=1
                """
            )
        }
    finally:
        conn.close()


def _public_nav_columns(conn: sqlite3.Connection) -> set[str]:
    return {
        row[1]
        for row in conn.execute("PRAGMA table_info(fund_nav)").fetchall()
    }


def _load_source_observations(
    global_id: str,
    private_db: Path,
    policy,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    catalog = _catalog_row(private_db, global_id)
    if catalog is None:
        raise KeyError(global_id)
    paths = _source_paths(private_db)
    asset_class = catalog["asset_class"]
    source_id = catalog["source_id"]
    warnings: list[str] = []
    if asset_class == PUBLIC:
        source = connect_public(paths[PUBLIC])
        try:
            has_information_date = (
                "information_date" in _public_nav_columns(source)
            )
            if has_information_date:
                rows = source.execute(
                    """
                    SELECT date,COALESCE(adj_nav,nav) adjusted_nav,
                           information_date
                    FROM fund_nav
                    WHERE fund_id=? AND COALESCE(adj_nav,nav)>0
                    ORDER BY date
                    """,
                    (source_id,),
                ).fetchall()
            else:
                warnings.append("fund_nav.information_date_missing")
                rows = source.execute(
                    """
                    SELECT date,COALESCE(adj_nav,nav) adjusted_nav
                    FROM fund_nav
                    WHERE fund_id=? AND COALESCE(adj_nav,nav)>0
                    ORDER BY date
                    """,
                    (source_id,),
                ).fetchall()
        finally:
            source.close()
        observations = public_nav_observations(
            [row["date"] for row in rows],
            [row["adjusted_nav"] for row in rows],
            (
                [row["information_date"] for row in rows]
                if has_information_date
                else None
            ),
            policy,
        )
        source_meta = {
            "availability_source": "fund_nav.information_date",
            "information_date_column_present": has_information_date,
        }
    elif asset_class == PRIVATE:
        source = connect_private(paths[PRIVATE])
        try:
            rows = source.execute(
                """
                SELECT n.nav_date,n.adj_nav
                FROM products p
                JOIN nav_history n
                  ON n.source=p.primary_source
                 AND n.source_id=p.primary_source_id
                WHERE p.canonical_id=? AND n.adj_nav>0
                ORDER BY n.nav_date
                """,
                (source_id,),
            ).fetchall()
        finally:
            source.close()
        observations = private_nav_observations(
            [row["nav_date"] for row in rows],
            [row["adj_nav"] for row in rows],
            policy,
        )
        warnings.append(
            "private_availability_from_policy_not_publication_confirmed"
        )
        source_meta = {
            "availability_source": "availability_policy",
            "information_date_column_present": False,
        }
    else:
        raise ValueError(asset_class)
    observations = (
        observations.sort_values("observation_date")
        .drop_duplicates("observation_date", keep="last")
        .reset_index(drop=True)
    )
    metadata = {
        "instrument_id": global_id,
        "asset_class": asset_class,
        "source_id": source_id,
        "availability_contract_version": policy.version,
        "availability_policy": policy.to_dict(),
        **source_meta,
        "warnings": warnings,
    }
    return observations, metadata


def load_raw_series_with_availability(
    global_id: str,
    private_db: Path = DEFAULT_PRIVATE_DB,
    as_of_date: Any = None,
    availability_policy: Any = None,
) -> dict[str, Any]:
    """Load one raw NAV series plus its availability metadata.

    ``as_of_date`` is inclusive and filters on ``available_at``.  The original
    source NAV table is never changed; all filtering happens in this adapter.
    """
    policy = normalize_policy(availability_policy)
    cutoff = normalize_as_of_date(as_of_date)
    observations, metadata = _load_source_observations(
        global_id, private_db, policy
    )
    visible = (
        filter_observations_as_of(observations, cutoff)
        if cutoff is not None
        else observations.copy()
    )
    metadata = {
        **metadata,
        "as_of_date": (
            cutoff.strftime("%Y-%m-%d") if cutoff is not None else None
        ),
        "observations_total": int(len(observations)),
        "observations_available": int(len(visible)),
        "availability_confidence": (
            visible["availability_confidence"]
            .value_counts()
            .to_dict()
            if len(visible)
            else {}
        ),
        "lookahead_safe": (
            bool(visible["lookahead_safe"].all())
            if len(visible)
            else False
        ),
    }
    if cutoff is not None:
        metadata["warnings"] = [
            *metadata["warnings"],
            *(
                ["as_of_filtered_observations"]
                if len(visible) < len(observations)
                else []
            ),
        ]
    series = (
        visible.set_index("observation_date")["value"]
        .astype(float)
        .sort_index()
        if len(visible)
        else pd.Series(dtype=float)
    )
    if len(series):
        series.index.name = "date"
    return {
        "instrument_id": global_id,
        "series": series,
        "observations": visible,
        "metadata": metadata,
    }


def load_raw_series(
    global_id: str,
    private_db: Path = DEFAULT_PRIVATE_DB,
    as_of_date: Any = None,
    availability_policy: Any = None,
) -> pd.Series:
    return load_raw_series_with_availability(
        global_id,
        private_db=private_db,
        as_of_date=as_of_date,
        availability_policy=availability_policy,
    )["series"]


def load_weekly_returns(
    global_ids: list[str],
    private_db: Path = DEFAULT_PRIVATE_DB,
    as_of_date: Any = None,
    availability_policy: Any = None,
    return_metadata: bool = False,
) -> pd.DataFrame | tuple[pd.DataFrame, dict[str, Any]]:
    policy = normalize_policy(availability_policy)
    output: dict[str, pd.Series] = {}
    metadata: dict[str, Any] = {}
    for global_id in global_ids:
        try:
            payload = load_raw_series_with_availability(
                global_id,
                private_db=private_db,
                as_of_date=as_of_date,
                availability_policy=policy,
            )
        except KeyError:
            continue
        returns, availability = weekly_return_frame(
            payload["observations"],
            as_of_date=as_of_date,
        )
        if len(returns) >= 8:
            output[global_id] = returns
            metadata[global_id] = {
                "source": payload["metadata"],
                "weekly": availability,
            }
    frame = (
        pd.concat(output, axis=1, sort=False).sort_index()
        if output
        else pd.DataFrame()
    )
    if return_metadata:
        return frame, metadata
    return frame


def query_instruments(
    params: dict[str, list[str]],
    private_db: Path = DEFAULT_PRIVATE_DB,
) -> dict[str, Any]:
    def one(name: str, default: str = "") -> str:
        return (params.get(name) or [default])[0]

    universe = one("universe", "private").lower()
    clauses = ["1=1"]
    values: list[Any] = []
    if universe in {PUBLIC, PRIVATE}:
        clauses.append("m.asset_class=?")
        values.append(universe)
    elif universe not in {"all", ""}:
        raise ValueError("universe 必须为 private/public/all")
    keyword = one("q").strip()
    if keyword:
        clauses.append(
            "(c.display_name LIKE ? OR c.company LIKE ? OR c.manager LIKE ?)"
        )
        values.extend([f"%{keyword}%"] * 3)
    strategies = [item for item in one("strategy").split(",") if item]
    if strategies:
        clauses.append(
            f"c.strategy IN ({','.join('?' for _ in strategies)})"
        )
        values.extend(strategies)
    source = one("source")
    if source:
        clauses.append("m.primary_source=?")
        values.append(source)
    numeric = {
        "min_years": "m.years>=?",
        "min_obs": "m.weekly_obs>=?",
        "min_analysis_obs": "m.analysis_obs>=?",
        "min_sharpe": "m.sharpe>=?",
        "max_vol": "m.annual_vol<=?",
        "min_vol": "m.annual_vol>=?",
        "max_dd": "m.max_drawdown>=?",
        "min_return": "m.annual_return>=?",
        "max_autocorr": "m.autocorr1<=?",
        "min_skew": "m.skew>=?",
        "max_skew": "m.skew<=?",
        "min_kurtosis": "m.excess_kurtosis>=?",
        "max_kurtosis": "m.excess_kurtosis<=?",
        "min_ex_best_1": "m.cagr_ex_best_1>=?",
        "max_best_1_share": "m.best_1w_share<=?",
    }
    for name, sql in numeric.items():
        raw = one(name)
        if raw == "":
            continue
        try:
            value = float(raw)
        except ValueError:
            continue
        if math.isfinite(value):
            clauses.append(sql)
            values.append(value)
    if one("exclude_negative_skew") == "1":
        clauses.append("m.skew IS NOT NULL AND m.skew>=-0.5")
    if one("exclude_fat_tail") == "1":
        clauses.append("m.excess_kurtosis IS NOT NULL AND m.excess_kurtosis<=5")
    if one("exclude_smoothing") == "1":
        clauses.append("COALESCE(m.smoothing_flag,0)=0")
    if one("exclude_concentration") == "1":
        clauses.append("COALESCE(m.concentration_flag,0)=0")
    grades = [
        item.upper()
        for item in one("grades").split(",")
        if item.upper() in {"A", "B", "C", "D"}
    ]
    if grades:
        clauses.append(
            f"m.data_quality_grade IN ({','.join('?' for _ in grades)})"
        )
        values.extend(grades)
    sort_fields = {
        "sharpe",
        "annual_return",
        "annual_vol",
        "max_drawdown",
        "calmar",
        "sortino",
        "years",
        "nav_count",
        "es95_loss",
        "es99_loss",
        "autocorr1",
        "cagr_ex_best_1",
        "best_1w_share",
        "analysis_obs",
        "long_gap_rate",
        "skew",
        "excess_kurtosis",
    }
    sort = one("sort", "sharpe")
    if sort not in sort_fields:
        sort = "sharpe"
    direction = "ASC" if one("dir").upper() == "ASC" else "DESC"
    page = max(1, int(float(one("page", "1") or 1)))
    size = min(200, max(10, int(float(one("size", "50") or 50))))
    where = " AND ".join(clauses)
    conn = connect_private(private_db)
    try:
        # Normalize null primary_source for UI compatibility.
        total = conn.execute(
            f"""
            SELECT COUNT(*) FROM instrument_metric_snapshot m
            JOIN instrument_catalog c ON c.global_id=m.global_id
            WHERE {where}
            """,
            values,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT m.*,c.global_id canonical_id,c.display_name,c.company,
                   c.manager,c.strategy,c.asset_class,c.fund_family,
                   COALESCE(c.nav_count,m.nav_count) nav_count,
                   c.first_date,c.last_date,1 source_count
            FROM instrument_metric_snapshot m
            JOIN instrument_catalog c ON c.global_id=m.global_id
            WHERE {where}
            ORDER BY m."{sort}" IS NULL,m."{sort}" {direction},c.display_name
            LIMIT ? OFFSET ?
            """,
            values + [size, (page - 1) * size],
        ).fetchall()
        return {
            "total": total,
            "page": page,
            "size": size,
            "rows": [dict(row) for row in rows],
        }
    finally:
        conn.close()


def instrument_detail(
    global_id: str,
    private_db: Path = DEFAULT_PRIVATE_DB,
) -> dict[str, Any]:
    conn = connect_private(private_db)
    try:
        catalog_row = conn.execute(
            "SELECT * FROM instrument_catalog WHERE global_id=?",
            (global_id,),
        ).fetchone()
        metric_row = conn.execute(
            "SELECT * FROM instrument_metric_snapshot WHERE global_id=?",
            (global_id,),
        ).fetchone()
    finally:
        conn.close()
    if catalog_row is None:
        raise KeyError(global_id)
    catalog = dict(catalog_row)
    metric = dict(metric_row) if metric_row else {}
    product = {
        "canonical_id": global_id,
        "display_name": catalog["display_name"],
        "full_name": catalog.get("full_name"),
        "strategy": catalog["strategy"],
        "company": catalog.get("company"),
        "manager": catalog.get("manager"),
        "inception_date": catalog.get("inception_date"),
        "status": catalog.get("status"),
        "primary_source": metric.get("primary_source"),
        "primary_quality": metric.get("primary_quality"),
        "source_count": 1,
        "asset_class": catalog["asset_class"],
        "fund_family": catalog["fund_family"],
        "nav_count": catalog.get("nav_count"),
        "first_date": catalog.get("first_date"),
        "last_date": catalog.get("last_date"),
    }
    product.update({
        f"metric_{key}": value
        for key, value in metric.items()
        if key not in product and key not in {"global_id", "display_name", "company", "manager", "strategy"}
    })
    series = load_raw_series(global_id, private_db)
    summary = series_metrics(series) if not series.empty else None
    if summary:
        summary.pop("weekly_series", None)
        _insertable = {
            column: summary.get(column)
            for column in METRIC_COLUMNS
        }
    else:
        _insertable = {}
    return_returns = (
        series.pct_change(fill_method=None)
        .replace([np.inf, -np.inf], np.nan)
        .dropna()
    )
    histogram = []
    if len(return_returns) >= 5:
        values = return_returns.to_numpy(dtype=float)
        lower = float(np.quantile(values, 0.01))
        upper = float(np.quantile(values, 0.99))
        if upper <= lower:
            upper = lower + 1e-8
        counts, edges = np.histogram(
            np.clip(values, lower, upper),
            bins=20,
            range=(lower, upper),
        )
        histogram = [
            {
                "start": float(edges[index]),
                "end": float(edges[index + 1]),
                "count": int(counts[index]),
            }
            for index in range(len(counts))
        ]
    distribution: dict[str, Any] = {}
    if summary:
        skew = summary.get("skew")
        kurtosis = summary.get("excess_kurtosis")
        observations = summary.get("analysis_obs") or 0
        warnings = []
        if observations < 20:
            warnings.append("样本不足，分布判断不稳定")
        if skew is not None and skew <= -0.5:
            warnings.append("显著负偏")
        if skew is not None and skew >= 0.5:
            warnings.append("显著正偏，需检查极端盈利依赖")
        if kurtosis is not None and kurtosis >= 5:
            warnings.append("高峰度厚尾")
        distribution = {
            "skew": skew,
            "excess_kurtosis": kurtosis,
            "worst_single_period": (
                float(return_returns.min()) if len(return_returns) else None
            ),
            "best_single_period": (
                float(return_returns.max()) if len(return_returns) else None
            ),
            "observations": int(observations),
            "warnings": warnings,
            "status": "；".join(warnings) if warnings else "分布未见明显极偏或厚尾",
        }
    curve = []
    if not series.empty:
        rebased = series / float(series.iloc[0])
        running = rebased.cummax()
        drawdown = rebased / running - 1
        stride = max(1, len(series) // 800)
        frame = pd.DataFrame(
            {
                "date": rebased.index[::stride],
                "nav_index": rebased.to_numpy()[::stride],
                "drawdown": drawdown.to_numpy()[::stride],
            }
        )
        if len(frame) == 0 or frame.iloc[-1]["date"] != rebased.index[-1]:
            frame = pd.concat(
                [
                    frame,
                    pd.DataFrame(
                        [
                            {
                                "date": rebased.index[-1],
                                "nav_index": rebased.iloc[-1],
                                "drawdown": drawdown.iloc[-1],
                            }
                        ]
                    ),
                ],
                ignore_index=True,
            )
        curve = [
            {
                "date": pd.Timestamp(row["date"]).strftime("%Y-%m-%d"),
                "nav_index": float(row["nav_index"]),
                "drawdown": float(row["drawdown"]),
            }
            for _, row in frame.iterrows()
        ]
    stride = max(1, len(series) // 500)
    sampled = series.iloc[::stride]
    return {
        "api_version": "v3",
        "schema_version": CURRENT_SCHEMA_VERSION,
        "metric_version": METRIC_VERSION,
        "product": product,
        "summary": summary,
        "return_histogram": histogram,
        "distribution": distribution,
        "intervals": interval_metrics(series) if not series.empty else [],
        "calendar_returns": calendar_return_matrix(series),
        "drawdown": drawdown_details(series) if not series.empty else None,
        "curve": curve,
        "series": [
            {
                "nav_date": index.strftime("%Y-%m-%d"),
                "unit_nav": float(value),
                "acc_nav": float(value),
                "adj_nav": float(value),
                "quality": product["primary_quality"],
            }
            for index, value in sampled.items()
        ],
    }


def suggest_instruments(
    universe: str = "all",
    private_db: Path = DEFAULT_PRIVATE_DB,
    limit: int = 12,
) -> dict[str, Any]:
    if universe not in {"private", "public", "all"}:
        raise ValueError("universe 必须为 private/public/all")
    candidates = query_instruments(
        {
            "universe": [universe],
            "size": ["200"],
            "min_years": ["3"],
            "min_obs": ["156"],
            "min_vol": ["0.05"],
            "max_vol": ["0.18"],
            "max_dd": ["-0.20"],
            "min_sharpe": ["0.8"],
            "grades": ["A,B"],
            "exclude_smoothing": ["1"],
            "sort": ["sharpe"],
            "dir": ["desc"],
        },
        private_db,
    )["rows"]
    if not candidates:
        return {"rows": [], "asset_classes": {}, "method": "none"}
    by_id = {row["canonical_id"]: row for row in candidates}
    returns = load_weekly_returns(list(by_id), private_db)
    if returns.empty:
        return {"rows": [], "asset_classes": {}, "method": "none"}
    candidates = [
        row
        for row in candidates
        if row["canonical_id"] in returns.columns
    ]
    if not candidates:
        return {"rows": [], "asset_classes": {}, "method": "none"}
    corr = returns.corr(min_periods=20)
    selected = [candidates[0]["canonical_id"]]
    remaining = {row["canonical_id"] for row in candidates[1:]}
    strategy_counts: dict[str, int] = {
        candidates[0]["strategy"]: 1
    }
    family_counts: dict[str, int] = {
        candidates[0]["fund_family"]: 1
    }
    class_counts: dict[str, int] = {
        candidates[0]["asset_class"]: 1
    }
    while remaining and len(selected) < limit:
        best_id = None
        best_score = float("inf")
        for candidate_id in remaining:
            row = by_id[candidate_id]
            correlations = []
            for chosen in selected:
                value = (
                    corr.loc[candidate_id, chosen]
                    if candidate_id in corr.index and chosen in corr.columns
                    else np.nan
                )
                correlations.append(
                    abs(float(value))
                    if math.isfinite(float(value))
                    else 0.30
                )
            avg_corr = sum(correlations) / len(correlations)
            penalty = (
                0.08 * strategy_counts.get(row["strategy"], 0)
                + 0.12 * family_counts.get(row["fund_family"], 0)
                + 0.06 * class_counts.get(row["asset_class"], 0)
            )
            score = avg_corr + penalty
            if score < best_score:
                best_score = score
                best_id = candidate_id
        if best_id is None:
            break
        row = by_id[best_id]
        selected.append(best_id)
        remaining.remove(best_id)
        strategy_counts[row["strategy"]] = (
            strategy_counts.get(row["strategy"], 0) + 1
        )
        family_counts[row["fund_family"]] = (
            family_counts.get(row["fund_family"], 0) + 1
        )
        class_counts[row["asset_class"]] = (
            class_counts.get(row["asset_class"], 0) + 1
        )
    return {
        "rows": [by_id[item] for item in selected],
        "asset_classes": class_counts,
        "method": "greedy_low_correlation_with_family_and_domain_penalty",
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="V1.2 unified public/private fund migration"
    )
    parser.add_argument("--private-db", type=Path, default=DEFAULT_PRIVATE_DB)
    parser.add_argument("--public-db", type=Path, default=DEFAULT_PUBLIC_DB)
    parser.add_argument("--skip-public-metrics", action="store_true")
    parser.add_argument("--public-metric-limit", type=int)
    parser.add_argument("--no-source-hash", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    result = refresh_unified_universe(
        private_db=args.private_db,
        public_db=args.public_db,
        include_public_metrics=not args.skip_public_metrics,
        public_metric_limit=args.public_metric_limit,
        hash_sources=not args.no_source_hash,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
