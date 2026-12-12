#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only public/private fund interoperability proof of concept."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

from .analytics import (
    MetricConfig,
    _metric_payload,
    primary_weekly_returns,
    series_metrics,
    weekly_returns_with_quality,
)
from .integrate import OUT_DB


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PUBLIC_DB = Path(
    os.environ.get(
        "MIXED_POC_PUBLIC_DB",
        r"D:\mysw\公募筛选组合回测系统\app\database\fund_real.db",
    )
).resolve()
DEFAULT_PRIVATE_DB = Path(
    os.environ.get("MIXED_POC_PRIVATE_DB", OUT_DB)
).resolve()
DEFAULT_OUT_DB = ROOT / "data" / "portfolio_system" / "mixed_poc.db"
DEFAULT_REPORT = ROOT / "MIXED_POC_验收报告.md"
DEFAULT_SUMMARY = (
    ROOT / "data" / "portfolio_system" / "mixed_poc_summary.json"
)

PUBLIC = "public"
PRIVATE = "private"
PUBLIC_PREFIX = "OF"
PRIVATE_PREFIX = "PF"


@dataclass(frozen=True)
class MixedLimits:
    public_min: float = 0.30
    public_max: float = 0.70
    single_max: float = 0.05
    family_max: float = 0.10
    manager_max: float = 0.10
    tolerance: float = 1e-8


@dataclass(frozen=True)
class SourceProfile:
    path: Path
    size_bytes: int
    modified_at: str
    sha256: str


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    return value


def _source_profile(path: Path) -> SourceProfile:
    path = path.resolve()
    if not path.exists():
        raise FileNotFoundError(path)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    stat = path.stat()
    return SourceProfile(
        path=path,
        size_bytes=stat.st_size,
        modified_at=datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(
            timespec="seconds"
        ),
        sha256=digest.hexdigest(),
    )


def connect_source(path: Path, immutable: bool = False) -> sqlite3.Connection:
    path = path.resolve()
    if not path.exists():
        raise FileNotFoundError(path)
    suffix = "?immutable=1" if immutable else "?mode=ro"
    conn = sqlite3.connect(
        path.as_uri() + suffix,
        uri=True,
        timeout=120,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=120000")
    return conn


def global_id(asset_class: str, source_id: str) -> str:
    value = str(source_id).strip()
    if not value:
        raise ValueError("source_id 不能为空")
    if asset_class == PUBLIC:
        return f"{PUBLIC_PREFIX}:{value}"
    if asset_class == PRIVATE:
        return f"{PRIVATE_PREFIX}:{value}"
    raise ValueError(f"不支持的资产类别: {asset_class}")


def fund_family_key(name: str) -> str:
    """Remove only legal and trailing share-class suffixes for concentration."""
    value = unicodedata.normalize("NFKC", name or "").strip()
    for pattern in (
        r"[\s\-_/（(]*(?:A|B|C|D|E|H|I|R|Y)"
        r"(?:类|份额|类份额)?[)）]*$",
        r"(?:私募证券投资基金|证券投资基金|基金)$",
        r"[\s\-_/（(]*(?:A|B|C|D|E|H|I|R|Y)"
        r"(?:类|份额|类份额)?[)）]*$",
    ):
        while True:
            stripped = re.sub(
                pattern,
                "",
                value,
                flags=re.IGNORECASE,
            )
            stripped = re.sub(r"[\s\-_/（(]*$", "", stripped)
            if stripped == value:
                break
            value = stripped
    return value or unicodedata.normalize("NFKC", name or "").strip()


def allocate_strata(
    counts: dict[str, int],
    total: int,
) -> dict[str, int]:
    """Allocate a deterministic, diversity-oriented sample across strata."""
    available = {str(key): int(value) for key, value in counts.items() if value}
    if total <= 0 or not available:
        return {}
    ordered = sorted(available)
    if total <= len(ordered):
        chosen = sorted(ordered, key=lambda key: (-available[key], key))[:total]
        return {key: 1 for key in chosen}
    quotas = {key: 1 for key in ordered}
    remaining = total - len(ordered)
    while remaining:
        candidates = [key for key in ordered if quotas[key] < available[key]]
        if not candidates:
            break
        key = max(
            candidates,
            key=lambda item: (
                math.sqrt(available[item]) / (quotas[item] + 1),
                available[item],
                item,
            ),
        )
        quotas[key] += 1
        remaining -= 1
    return quotas


def _select_stratified(
    rows: list[dict[str, Any]],
    stratum_key: str,
    limit: int,
) -> list[dict[str, Any]]:
    by_stratum: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = str(row.get(stratum_key) or "未分类")
        by_stratum.setdefault(key, []).append(row)
    quotas = allocate_strata(
        {key: len(values) for key, values in by_stratum.items()},
        limit,
    )
    selected: list[dict[str, Any]] = []
    for key in sorted(by_stratum):
        quota = quotas.get(key, 0)
        if not quota:
            continue
        values = sorted(by_stratum[key], key=lambda item: item["source_id"])
        unique_both: list[dict[str, Any]] = []
        unique_family: list[dict[str, Any]] = []
        remainder: list[dict[str, Any]] = []
        families: set[str] = set()
        managers: set[str] = set()
        for row in values:
            family = fund_family_key(row["display_name"])
            manager = str(row.get("manager") or "未知经理")
            if family not in families and manager not in managers:
                unique_both.append(row)
                families.add(family)
                managers.add(manager)
            elif family not in families:
                unique_family.append(row)
                families.add(family)
            else:
                remainder.append(row)
        selected.extend(
            (unique_both + unique_family + remainder)[:quota]
        )
    return selected[:limit]


def select_public_candidates(
    conn: sqlite3.Connection,
    limit: int = 100,
    min_nav_rows: int = 700,
    min_last_date: str = "2026-09-01",
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        WITH nav_stats AS (
          SELECT fund_id,COUNT(*) nav_count,MIN(date) first_date,MAX(date) last_date
          FROM fund_nav
          GROUP BY fund_id
        )
        SELECT f.fund_code,f.fund_name,f.manager,f.fund_company,
               f.inception_date,f.fund_type,f.strategy_type,f.benchmark,
               f.status,f.aum_billion,
               n.nav_count,n.first_date,n.last_date
        FROM fund f
        JOIN nav_stats n ON n.fund_id=f.fund_code
        WHERE n.nav_count>=?
          AND n.last_date>=?
          AND f.fund_type IS NOT NULL
          AND TRIM(f.fund_type)<>''
        ORDER BY f.fund_type,f.fund_code
        """,
        (int(min_nav_rows), str(min_last_date)),
    ).fetchall()
    candidates = [
        {
            "asset_class": PUBLIC,
            "source_id": str(row["fund_code"]),
            "display_name": str(row["fund_name"] or row["fund_code"]),
            "strategy": str(row["fund_type"] or "未分类"),
            "strategy_detail": str(
                row["strategy_type"] or row["fund_type"] or "未分类"
            ),
            "company": row["fund_company"],
            "manager": row["manager"],
            "inception_date": row["inception_date"],
            "status": row["status"],
            "benchmark": row["benchmark"],
            "aum_billion": row["aum_billion"],
            "nav_count": int(row["nav_count"]),
            "first_date": row["first_date"],
            "last_date": row["last_date"],
            "source": "public_fund",
            "source_quality": "public_adj_nav",
        }
        for row in rows
    ]
    return _select_stratified(candidates, "strategy", limit)


def select_private_candidates(
    conn: sqlite3.Connection,
    limit: int = 100,
    min_years: float = 3.0,
    min_last_date: str = "2026-09-01",
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT canonical_id,display_name,strategy,company,manager,
               primary_source,primary_quality,nav_count,start_date,end_date,
               years,frequency_class,data_quality_grade,smoothing_flag
        FROM product_metrics
        WHERE data_quality_grade IN ('A','B')
          AND years>=?
          AND analysis_obs>=52
          AND smoothing_flag=0
          AND end_date>=?
        ORDER BY strategy,canonical_id
        """,
        (float(min_years), str(min_last_date)),
    ).fetchall()
    candidates = [
        {
            "asset_class": PRIVATE,
            "source_id": str(row["canonical_id"]),
            "display_name": str(row["display_name"] or row["canonical_id"]),
            "strategy": str(row["strategy"] or "未分类"),
            "strategy_detail": str(row["strategy"] or "未分类"),
            "company": row["company"],
            "manager": row["manager"],
            "inception_date": row["start_date"],
            "status": "运行中/数据可分析",
            "benchmark": None,
            "aum_billion": None,
            "nav_count": int(row["nav_count"] or 0),
            "first_date": row["start_date"],
            "last_date": row["end_date"],
            "source": row["primary_source"],
            "source_quality": row["primary_quality"],
            "frequency_class": row["frequency_class"],
            "data_quality_grade": row["data_quality_grade"],
        }
        for row in rows
    ]
    return _select_stratified(candidates, "strategy", limit)


def _load_public_series(
    conn: sqlite3.Connection,
    candidates: list[dict[str, Any]],
) -> dict[str, pd.Series]:
    ids = [item["source_id"] for item in candidates]
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT fund_id,date,COALESCE(adj_nav,nav) adjusted_nav
        FROM fund_nav
        WHERE fund_id IN ({placeholders})
          AND COALESCE(adj_nav,nav)>0
        ORDER BY fund_id,date
        """,
        ids,
    ).fetchall()
    grouped: dict[str, list[tuple[str, float]]] = {}
    for row in rows:
        grouped.setdefault(str(row["fund_id"]), []).append(
            (str(row["date"]), float(row["adjusted_nav"]))
        )
    return {
        key: _series_from_values(values)
        for key, values in grouped.items()
    }


def _load_private_series(
    conn: sqlite3.Connection,
    candidates: list[dict[str, Any]],
) -> dict[str, pd.Series]:
    ids = [item["source_id"] for item in candidates]
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT p.canonical_id,n.nav_date,n.adj_nav
        FROM products p
        JOIN nav_history n
          ON n.source=p.primary_source
         AND n.source_id=p.primary_source_id
        WHERE p.canonical_id IN ({placeholders})
          AND n.adj_nav>0
        ORDER BY p.canonical_id,n.nav_date
        """,
        ids,
    ).fetchall()
    grouped: dict[str, list[tuple[str, float]]] = {}
    for row in rows:
        grouped.setdefault(str(row["canonical_id"]), []).append(
            (str(row["nav_date"]), float(row["adj_nav"]))
        )
    return {
        key: _series_from_values(values)
        for key, values in grouped.items()
    }


def _series_from_values(values: Iterable[tuple[str, float]]) -> pd.Series:
    if not values:
        return pd.Series(dtype=float)
    index, data = zip(*values)
    series = pd.Series(
        data,
        index=pd.to_datetime(list(index)),
        dtype=float,
    )
    series = series[series.index.notna()].sort_index()
    series = series[~series.index.duplicated(keep="last")]
    return series


def normalize_to_weekly(
    series: pd.Series,
    config: MetricConfig | None = None,
) -> tuple[pd.Series, pd.Series]:
    """Return observed Friday NAV and weekly returns without zero filling."""
    if series.empty:
        return pd.Series(dtype=float), pd.Series(dtype=float)
    returns, observations = weekly_returns_with_quality(
        series.sort_index(),
        config=config or MetricConfig(),
    )
    weekly_nav = observations.loc[observations["observed"], "nav"].dropna()
    return weekly_nav.astype(float), returns.astype(float)


def validate_mixed_weights(
    weights: np.ndarray,
    asset_classes: list[str],
    family_keys: list[str],
    manager_keys: list[str],
    limits: MixedLimits = MixedLimits(),
) -> dict[str, Any]:
    array = np.asarray(weights, dtype=float)
    if array.ndim != 1 or len(array) != len(asset_classes):
        raise ValueError("权重与资产类别长度不一致")
    if not np.all(np.isfinite(array)) or np.any(array < -limits.tolerance):
        raise ValueError("权重必须为有限非负数")
    if abs(float(array.sum()) - 1.0) > limits.tolerance:
        raise ValueError("权重之和必须为 1")
    if np.any(array > limits.single_max + limits.tolerance):
        raise ValueError("单产品权重突破上限")
    public_weight = float(
        array[np.asarray(asset_classes) == PUBLIC].sum()
    )
    if not (
        limits.public_min - limits.tolerance
        <= public_weight
        <= limits.public_max + limits.tolerance
    ):
        raise ValueError("公募资产类别权重突破限制")
    family_weight = (
        pd.Series(array).groupby(pd.Series(family_keys)).sum()
    )
    manager_weight = (
        pd.Series(array).groupby(pd.Series(manager_keys)).sum()
    )
    if float(family_weight.max()) > limits.family_max + limits.tolerance:
        raise ValueError("基金家族权重突破上限")
    if float(manager_weight.max()) > limits.manager_max + limits.tolerance:
        raise ValueError("管理人权重突破上限")
    return {
        "sum": float(array.sum()),
        "public_weight": public_weight,
        "private_weight": 1.0 - public_weight,
        "single_max": float(array.max()),
        "family_max": float(family_weight.max()),
        "manager_max": float(manager_weight.max()),
    }


def _class_target_weights(
    returns: pd.DataFrame,
    asset_classes: pd.Series,
    limits: MixedLimits,
    public_target: float,
) -> np.ndarray:
    """Equal-weight within each class, scaled to the class target."""
    weights = np.zeros(len(returns.columns), dtype=float)
    for asset_class, target in (
        (PUBLIC, public_target),
        (PRIVATE, 1.0 - public_target),
    ):
        columns = asset_classes.index[asset_classes == asset_class]
        if not len(columns):
            if target > limits.tolerance:
                raise ValueError(f"缺少 {asset_class} 产品，无法满足资产类别下限")
            continue
        weights[returns.columns.get_indexer(columns)] = target / len(columns)
    return weights


def _return_metrics(
    returns: pd.Series,
    config: MetricConfig,
) -> dict[str, Any]:
    values = returns.dropna().to_numpy(dtype=float)
    payload = _metric_payload(values, config.risk_free_rate, config)
    if not payload:
        return {}
    wealth = float(np.prod(1.0 + values))
    return {
        **payload,
        "total_return": wealth - 1.0,
        "observations": int(len(values)),
        "start_date": returns.index.min().strftime("%Y-%m-%d"),
        "end_date": returns.index.max().strftime("%Y-%m-%d"),
    }


def _check(
    name: str,
    status: str,
    detail: str,
    metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "check": name,
        "status": status,
        "detail": detail,
        "metrics": _json_safe(metrics or {}),
    }


def _weekly_reference(series: pd.Series) -> pd.Series:
    weekly = series.resample("W-FRI").last().dropna()
    return weekly.pct_change(fill_method=None).replace(
        [np.inf, -np.inf], np.nan
    ).dropna()


def _comparison(
    left: pd.Series,
    right: pd.Series,
) -> tuple[int, float]:
    common = left.index.intersection(right.index)
    if not len(common):
        return 0, float("inf")
    difference = (left.loc[common] - right.loc[common]).abs()
    return int(len(common)), float(difference.max())


def _shared_week_panel(
    returns_frame: pd.DataFrame,
    asset_by_id: dict[str, str],
    min_weeks: int = 104,
    min_coverage_ratio: float = 0.90,
    min_class_products: int = 10,
) -> pd.DataFrame:
    """Choose a recent weekly panel without filling missing observations."""
    if returns_frame.empty:
        raise ValueError("没有可对齐的周收益序列")
    last_dates = sorted(
        {
            series.last_valid_index()
            for _, series in returns_frame.items()
            if series.last_valid_index() is not None
        },
        reverse=True,
    )
    best: tuple[int, pd.DataFrame] | None = None
    for end in last_dates:
        start = end - pd.Timedelta(weeks=min_weeks + 24 - 1)
        panel = returns_frame.loc[start:end]
        if panel.empty:
            continue
        date_coverage = panel.notna().mean(axis=1)
        candidate_dates = panel.index[
            date_coverage >= min_coverage_ratio
        ]
        if len(candidate_dates) < min_weeks:
            continue
        coverage = panel.loc[candidate_dates].notna().mean(axis=0)
        eligible = panel.columns[coverage >= min_coverage_ratio]
        class_counts = {
            asset_class: sum(
                asset_by_id[key] == asset_class for key in eligible
            )
            for asset_class in (PUBLIC, PRIVATE)
        }
        if any(
            value < min_class_products
            for value in class_counts.values()
        ):
            continue
        complete = panel.loc[candidate_dates, eligible].dropna(how="any")
        if len(complete) < min_weeks:
            continue
        score = len(eligible)
        if best is None or score > best[0]:
            best = (score, complete)
        if score >= math.ceil(
            len(returns_frame.columns) * min_coverage_ratio
        ):
            return complete
    if best is None:
        raise ValueError(
            "没有同时满足周数、覆盖率及公私分类下限的周频窗口"
        )
    return best[1]


def _instrument_rows(
    candidates: list[dict[str, Any]],
    public_series: dict[str, pd.Series],
    private_series: dict[str, pd.Series],
) -> list[dict[str, Any]]:
    output = []
    for item in candidates:
        source = (
            public_series
            if item["asset_class"] == PUBLIC
            else private_series
        )
        series = source.get(item["source_id"])
        if series is None or series.empty:
            continue
        output.append({
            **item,
            "global_id": global_id(item["asset_class"], item["source_id"]),
            "family_key": fund_family_key(item["display_name"]),
            "manager_key": item["manager"] or "未知经理",
            "raw_nav_count": int(len(series)),
            "raw_first_date": series.index.min().strftime("%Y-%m-%d"),
            "raw_last_date": series.index.max().strftime("%Y-%m-%d"),
        })
    return output


def _create_output_db(
    path: Path,
    instruments: list[dict[str, Any]],
    weekly_nav: dict[str, pd.Series],
    weekly_returns: dict[str, pd.Series],
    weights: pd.Series,
    metrics: dict[str, dict[str, Any]],
    checks: list[dict[str, Any]],
    meta: dict[str, Any],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE poc_meta(
              key TEXT PRIMARY KEY,
              value_json TEXT NOT NULL
            );
            CREATE TABLE poc_instruments(
              global_id TEXT PRIMARY KEY,
              asset_class TEXT NOT NULL,
              source_id TEXT NOT NULL,
              display_name TEXT NOT NULL,
              strategy TEXT NOT NULL,
              company TEXT,
              manager TEXT,
              family_key TEXT NOT NULL,
              manager_key TEXT NOT NULL,
              inception_date TEXT,
              first_date TEXT,
              last_date TEXT,
              source TEXT,
              source_quality TEXT,
              raw_nav_count INTEGER
            );
            CREATE UNIQUE INDEX idx_poc_source_unique
              ON poc_instruments(asset_class,source_id);
            CREATE TABLE poc_weekly_nav(
              global_id TEXT NOT NULL,
              week_date TEXT NOT NULL,
              adjusted_nav REAL NOT NULL,
              PRIMARY KEY(global_id,week_date)
            );
            CREATE TABLE poc_weekly_returns(
              global_id TEXT NOT NULL,
              week_date TEXT NOT NULL,
              return_value REAL NOT NULL,
              PRIMARY KEY(global_id,week_date)
            );
            CREATE TABLE poc_portfolio_weights(
              global_id TEXT PRIMARY KEY,
              asset_class TEXT NOT NULL,
              weight REAL NOT NULL,
              family_key TEXT NOT NULL,
              manager_key TEXT NOT NULL
            );
            CREATE TABLE poc_metrics(
              scope TEXT NOT NULL,
              metric TEXT NOT NULL,
              value REAL,
              PRIMARY KEY(scope,metric)
            );
            CREATE TABLE poc_validation(
              check_name TEXT PRIMARY KEY,
              status TEXT NOT NULL,
              detail TEXT NOT NULL,
              metrics_json TEXT NOT NULL
            );
            """
        )
        conn.executemany(
            "INSERT INTO poc_meta(key,value_json) VALUES(?,?)",
            [
                (str(key), json.dumps(_json_safe(value), ensure_ascii=False))
                for key, value in meta.items()
            ],
        )
        conn.executemany(
            """
            INSERT INTO poc_instruments(
              global_id,asset_class,source_id,display_name,strategy,company,
              manager,family_key,manager_key,inception_date,first_date,
              last_date,source,source_quality,raw_nav_count
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    row["global_id"],
                    row["asset_class"],
                    row["source_id"],
                    row["display_name"],
                    row["strategy"],
                    row.get("company"),
                    row.get("manager"),
                    row["family_key"],
                    row["manager_key"],
                    row.get("inception_date"),
                    row["raw_first_date"],
                    row["raw_last_date"],
                    row.get("source"),
                    row.get("source_quality"),
                    row["raw_nav_count"],
                )
                for row in instruments
            ],
        )
        conn.executemany(
            """
            INSERT INTO poc_weekly_nav(global_id,week_date,adjusted_nav)
            VALUES(?,?,?)
            """,
            [
                (key, index.strftime("%Y-%m-%d"), float(value))
                for key, series in weekly_nav.items()
                for index, value in series.items()
            ],
        )
        conn.executemany(
            """
            INSERT INTO poc_weekly_returns(global_id,week_date,return_value)
            VALUES(?,?,?)
            """,
            [
                (key, index.strftime("%Y-%m-%d"), float(value))
                for key, series in weekly_returns.items()
                for index, value in series.items()
            ],
        )
        lookup = {row["global_id"]: row for row in instruments}
        conn.executemany(
            """
            INSERT INTO poc_portfolio_weights(
              global_id,asset_class,weight,family_key,manager_key
            ) VALUES(?,?,?,?,?)
            """,
            [
                (
                    key,
                    lookup[key]["asset_class"],
                    float(weight),
                    lookup[key]["family_key"],
                    lookup[key]["manager_key"],
                )
                for key, weight in weights.items()
            ],
        )
        conn.executemany(
            "INSERT INTO poc_metrics(scope,metric,value) VALUES(?,?,?)",
            [
                (scope, metric, float(value))
                for scope, values in metrics.items()
                for metric, value in values.items()
                if isinstance(value, (int, float, np.integer, np.floating))
                and math.isfinite(float(value))
            ],
        )
        conn.executemany(
            """
            INSERT INTO poc_validation(
              check_name,status,detail,metrics_json
            ) VALUES(?,?,?,?)
            """,
            [
                (
                    row["check"],
                    row["status"],
                    row["detail"],
                    json.dumps(row["metrics"], ensure_ascii=False),
                )
                for row in checks
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _fmt_pct(value: Any) -> str:
    if value is None or not isinstance(value, (int, float, np.number)):
        return "—"
    if not math.isfinite(float(value)):
        return "—"
    return f"{float(value):.2%}"


def _fmt_num(value: Any) -> str:
    if value is None or not isinstance(value, (int, float, np.number)):
        return "—"
    if not math.isfinite(float(value)):
        return "—"
    return f"{float(value):.3f}"


def _write_report(
    path: Path,
    summary: dict[str, Any],
    checks: list[dict[str, Any]],
    metrics: dict[str, dict[str, Any]],
    instruments: list[dict[str, Any]],
) -> None:
    status_counts = {
        status: sum(row["status"] == status for row in checks)
        for status in ("pass", "warn", "fail")
    }
    public = [row for row in instruments if row["asset_class"] == PUBLIC]
    private = [row for row in instruments if row["asset_class"] == PRIVATE]
    public_types = (
        pd.Series([row["strategy"] for row in public]).value_counts()
        if public else pd.Series(dtype=int)
    )
    private_types = (
        pd.Series([row["strategy"] for row in private]).value_counts()
        if private else pd.Series(dtype=int)
    )
    check_rows = "\n".join(
        f"| {row['check']} | {row['status'].upper()} | {row['detail']} |"
        for row in checks
    )
    metric_rows = "\n".join(
        "| {scope} | {ret} | {vol} | {sharpe} | {mdd} | {es95} | {obs} |".format(
            scope=scope,
            ret=_fmt_pct(values.get("annual_return")),
            vol=_fmt_pct(values.get("annual_vol")),
            sharpe=_fmt_num(values.get("sharpe")),
            mdd=_fmt_pct(values.get("max_drawdown")),
            es95=_fmt_pct(values.get("es95_loss")),
            obs=values.get("observations", "—"),
        )
        for scope, values in metrics.items()
    )
    public_type_text = "、".join(
        f"{key} {value}" for key, value in public_types.head(12).items()
    )
    private_type_text = "、".join(
        f"{key} {value}" for key, value in private_types.head(12).items()
    )
    final_status = (
        "通过"
        if not status_counts["fail"]
        else "不通过"
    )
    report = f"""# 公募/私募统一分析 PoC 验收报告

生成时间：{summary['generated_at']}
最终结论：**{final_status}**
校验结果：PASS {status_counts['pass']} / WARN {status_counts['warn']} / FAIL {status_counts['fail']}

## 1. PoC 范围

- 公募样本：{len(public)} 只；
- 私募样本：{len(private)} 只；
- 进入共同周频组合：公募 {summary['common_eligible']['public']} 只、私募 {summary['common_eligible']['private']} 只；
- 公募类型覆盖：{public_type_text or '—'}；
- 私募策略覆盖：{private_type_text or '—'}；
- 公共周频样本：{summary['common_start']} 至 {summary['common_end']}，共 {summary['common_weeks']} 周；
- 源数据库保持只读，PoC 结果单独写入 `{summary['out_db']}`。

## 2. 数据源

| 来源 | 文件 | 大小 | SHA-256 |
|---|---|---:|---|
| 公募 | `{summary['public_db']}` | {summary['public_size']:,} B | `{summary['public_sha256']}` |
| 私募 | `{summary['private_db']}` | {summary['private_size']:,} B | `{summary['private_sha256']}` |

## 3. 验收检查

| 检查 | 结果 | 说明 |
|---|---|---|
{check_rows}

## 4. 可比较组合结果

以下结果均使用同一批周频共同样本，年化因子为 52；公募和私募子组合分别与混合组合在同一日期集合上计算。

| 范围 | 年化收益 | 年化波动 | Sharpe | 最大回撤 | ES95损失 | 周数 |
|---|---:|---:|---:|---:|---:|---:|
{metric_rows}

## 5. 混合权重与约束

- 公募目标权重：{_fmt_pct(summary['weights']['public_weight'])}；
- 私募目标权重：{_fmt_pct(summary['weights']['private_weight'])}；
- 单产品最大权重：{_fmt_pct(summary['weights']['single_max'])}；
- 基金家族最大权重：{_fmt_pct(summary['weights']['family_max'])}；
- 管理人最大权重：{_fmt_pct(summary['weights']['manager_max'])}；
- 资产类别限制：公募 {_fmt_pct(summary['limits']['public_min'])}–{_fmt_pct(summary['limits']['public_max'])}；
- 单品上限 {_fmt_pct(summary['limits']['single_max'])}、家族上限 {_fmt_pct(summary['limits']['family_max'])}、经理上限 {_fmt_pct(summary['limits']['manager_max'])}。

## 6. 实现结论

PoC 已验证公募与私募可以共享同一套周频复权收益接口，并通过适配层实现：

1. 公募六位代码与私募 `canonical_id` 使用带域前缀的全局 ID，不发生主键碰撞；
2. 公募日频净值与私募混合频率净值都转为周五观测；
3. 缺失披露不按零收益填充；
4. 私募适配结果与现有管线交叉核对；
5. 混合组合能够执行资产类别、单产品、基金家族和管理人四层约束。

{'可以进入正式迁移设计。' if final_status == '通过' else '存在 FAIL 项，不应进入正式迁移。'}

## 7. 正式迁移前仍需完成

- 将本 PoC 的全局 ID、目录和适配器迁移为 schema v7；
- 将“仅公募 / 仅私募 / 全部”和“原生频率 / 周频共同样本”加入 API；
- 对全部公募构建指标快照，而非仅在组合请求时实时计算；
- 将基金家族和管理人约束加入优化器与 Walk-Forward；
- 对 ETF、A/C 份额、清盘状态和净值停更规则做全量质量审计；
- 禁止前向填充和不完整周期的虚假零收益。

## 8. 复跑

```powershell
C:\\Python315\\python.exe -m portfolio_system.mixed_poc
```

脚本默认只读源库，并覆盖 PoC 数据库、摘要 JSON 和本报告。正式迁移前，任何
PASS/WARN/FAIL 变化都应先审查，不能只关注最终 PASS 数量。
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report, encoding="utf-8")


def run_poc(
    public_db: Path = DEFAULT_PUBLIC_DB,
    private_db: Path = DEFAULT_PRIVATE_DB,
    out_db: Path = DEFAULT_OUT_DB,
    report_path: Path = DEFAULT_REPORT,
    summary_path: Path = DEFAULT_SUMMARY,
    public_count: int = 100,
    private_count: int = 100,
    public_target: float = 0.5,
    limits: MixedLimits = MixedLimits(),
) -> dict[str, Any]:
    if not 0 <= public_target <= 1:
        raise ValueError("公募目标权重必须在 0 到 1 之间")
    if not (
        limits.public_min <= public_target <= limits.public_max
    ):
        raise ValueError("公募目标权重不在资产类别限制内")
    public_profile = _source_profile(Path(public_db))
    private_profile = _source_profile(Path(private_db))
    config = MetricConfig()

    public_conn = connect_source(Path(public_db), immutable=True)
    try:
        public_candidates = select_public_candidates(
            public_conn,
            limit=public_count,
        )
        public_series = _load_public_series(public_conn, public_candidates)
    finally:
        public_conn.close()

    private_conn = connect_source(Path(private_db), immutable=False)
    try:
        private_candidates = select_private_candidates(
            private_conn,
            limit=private_count,
        )
        private_series = _load_private_series(
            private_conn,
            private_candidates,
        )
        private_metric_rows = {
            str(row["canonical_id"]): dict(row)
            for row in private_conn.execute(
                """
                SELECT canonical_id,annual_return,annual_vol,max_drawdown,es95_loss
                FROM product_metrics
                WHERE canonical_id IN (%s)
                """
                % ",".join("?" for _ in private_candidates),
                [row["source_id"] for row in private_candidates],
            )
        } if private_candidates else {}
    finally:
        private_conn.close()

    instruments = _instrument_rows(
        public_candidates + private_candidates,
        public_series,
        private_series,
    )
    weekly_nav: dict[str, pd.Series] = {}
    weekly_returns: dict[str, pd.Series] = {}
    for row in instruments:
        series = (
            public_series[row["source_id"]]
            if row["asset_class"] == PUBLIC
            else private_series[row["source_id"]]
        )
        nav, returns = normalize_to_weekly(series, config=config)
        if len(returns) < 52:
            continue
        weekly_nav[row["global_id"]] = nav
        weekly_returns[row["global_id"]] = returns

    instruments = [
        row for row in instruments if row["global_id"] in weekly_returns
    ]
    if not instruments:
        raise RuntimeError("没有通过周频历史门槛的产品")
    returns_frame = pd.concat(
        weekly_returns,
        axis=1,
        sort=False,
    ).sort_index()
    lookup = {row["global_id"]: row for row in instruments}
    common = _shared_week_panel(
        returns_frame,
        {
            key: row["asset_class"]
            for key, row in lookup.items()
        },
        min_weeks=104,
        min_coverage_ratio=0.90,
        min_class_products=max(
            2,
            math.ceil(public_target / limits.single_max),
            math.ceil((1.0 - public_target) / limits.single_max),
        ),
    )
    if len(common) < 52:
        raise RuntimeError(f"共同周频样本不足: {len(common)}")
    global_ids = list(common.columns)
    common_ids = global_ids
    asset_classes = pd.Series(
        [lookup[key]["asset_class"] for key in global_ids],
        index=global_ids,
    )
    family_keys = [lookup[key]["family_key"] for key in global_ids]
    manager_keys = [lookup[key]["manager_key"] for key in global_ids]

    raw_weights = _class_target_weights(
        common,
        asset_classes,
        limits=limits,
        public_target=float(public_target),
    )
    weight_summary = validate_mixed_weights(
        raw_weights,
        asset_classes.tolist(),
        family_keys,
        manager_keys,
        limits,
    )
    weights = pd.Series(raw_weights, index=global_ids, dtype=float)
    mixed_returns = common.mul(weights, axis=1).sum(axis=1)
    matrix_returns = pd.Series(
        common.to_numpy() @ raw_weights,
        index=common.index,
    )
    reconstruction_error = float(
        (mixed_returns - matrix_returns).abs().max()
    )
    public_columns = asset_classes.index[asset_classes == PUBLIC]
    private_columns = asset_classes.index[asset_classes == PRIVATE]
    metrics = {
        "public_equal": _return_metrics(
            common.loc[:, public_columns].mean(axis=1),
            config,
        ) if len(public_columns) else {},
        "private_equal": _return_metrics(
            common.loc[:, private_columns].mean(axis=1),
            config,
        ) if len(private_columns) else {},
        "mixed": _return_metrics(mixed_returns, config),
    }

    checks: list[dict[str, Any]] = []
    public_ids = {
        row["global_id"] for row in instruments if row["asset_class"] == PUBLIC
    }
    private_ids = {
        row["global_id"] for row in instruments if row["asset_class"] == PRIVATE
    }
    all_ids = [row["global_id"] for row in instruments]
    checks.append(
        _check(
            "全局主键唯一",
            "pass" if len(all_ids) == len(set(all_ids)) else "fail",
            f"{len(all_ids)} 个产品，重复 {len(all_ids)-len(set(all_ids))}",
            {
                "public": len(public_ids),
                "private": len(private_ids),
                "overlap": len(public_ids & private_ids),
            },
        )
    )
    checks.append(
        _check(
            "周频日期规范",
            "pass"
            if all(common.index.day_of_week == 4)
            else "fail",
            "共同样本全部为周五观测",
            {"weeks": len(common)},
        )
    )
    manual_public_errors = []
    for row in instruments:
        if row["asset_class"] != PUBLIC:
            continue
        gid = row["global_id"]
        _, max_error = _comparison(
            weekly_returns[gid],
            _weekly_reference(public_series[row["source_id"]]),
        )
        manual_public_errors.append(max_error)
    public_max_error = max(manual_public_errors, default=float("inf"))
    checks.append(
        _check(
            "公募频率转换",
            "pass" if public_max_error <= 1e-12 else "fail",
            "适配器周收益与手工 W-FRI 复采样对照",
            {
                "products": len(manual_public_errors),
                "max_abs_error": public_max_error,
            },
        )
    )

    private_reference_errors = []
    private_metric_errors = []
    reference_indexes = []
    for row in instruments:
        if row["asset_class"] != PRIVATE:
            continue
        gid = row["global_id"]
        source_id = row["source_id"]
        reference = _weekly_reference(private_series[source_id])
        observed, max_error = _comparison(
            weekly_returns[gid],
            reference,
        )
        private_reference_errors.append(max_error)
        if observed:
            reference_indexes.append(observed)
        source_metrics = series_metrics(
            private_series[source_id],
            config=config,
        )
        stored = private_metric_rows.get(source_id, {})
        if source_metrics:
            for metric in (
                "annual_return",
                "annual_vol",
                "max_drawdown",
                "es95_loss",
            ):
                if source_metrics.get(metric) is None or stored.get(metric) is None:
                    continue
                private_metric_errors.append(
                    abs(
                        float(source_metrics[metric])
                        - float(stored[metric])
                    )
                )
    private_max_error = max(private_reference_errors, default=float("inf"))
    private_metric_max_error = max(private_metric_errors, default=float("inf"))
    checks.append(
        _check(
            "私募频率转换",
            "pass" if private_max_error <= 1e-12 else "fail",
            "适配器周收益与手工 W-FRI 复采样对照",
            {
                "products": len(private_reference_errors),
                "max_abs_error": private_max_error,
            },
        )
    )
    if Path(private_db).resolve() == DEFAULT_PRIVATE_DB.resolve():
        pipeline_ids = [
            row["source_id"]
            for row in instruments
            if row["asset_class"] == PRIVATE
        ]
        pipeline_reference = primary_weekly_returns(pipeline_ids)
        pipeline_errors = []
        pipeline_compared = 0
        for source_id in pipeline_ids:
            if source_id not in pipeline_reference.columns:
                continue
            compared, max_error = _comparison(
                weekly_returns[global_id(PRIVATE, source_id)],
                pipeline_reference[source_id],
            )
            if compared:
                pipeline_compared += 1
                pipeline_errors.append(max_error)
        pipeline_max_error = max(pipeline_errors, default=float("inf"))
        checks.append(
            _check(
                "私募现有管线",
                "pass"
                if pipeline_compared >= len(pipeline_ids) * 0.95
                and pipeline_max_error <= 1e-12
                else "fail",
                "适配器与 primary_weekly_returns 现有私募管线对照",
                {
                    "products": pipeline_compared,
                    "max_abs_error": pipeline_max_error,
                },
            )
        )
    checks.append(
        _check(
            "私募指标复算",
            "pass" if private_metric_max_error <= 1e-10 else "fail",
            "从源净值复算指标与数据库指标对照",
            {
                "comparisons": len(private_metric_errors),
                "max_abs_error": private_metric_max_error,
            },
        )
    )
    checks.append(
        _check(
            "共同样本充分性",
            "pass"
            if len(common) >= 104
            and len(common_ids) >= len(instruments) * 0.90
            else "warn",
            f"完整共同周数 {len(common)}，可用产品 {len(common_ids)}/{len(instruments)}",
            {
                "weeks": len(common),
                "eligible_products": len(common_ids),
                "sampled_products": len(instruments),
            },
        )
    )
    checks.append(
        _check(
            "组合收益重构",
            "pass" if reconstruction_error <= 1e-12 else "fail",
            "DataFrame 加权收益与矩阵乘法一致性",
            {"max_abs_error": reconstruction_error},
        )
    )
    checks.append(
        _check(
            "混合约束",
            "pass",
            "资产类别、单品、基金家族和管理人约束全部满足",
            weight_summary,
        )
    )
    rejection_passed = False
    try:
        rejection = np.zeros_like(raw_weights)
        public_mask = asset_classes.to_numpy() == PUBLIC
        rejected_public_weight = min(1.0, limits.public_max + 0.02)
        rejection[public_mask] = (
            raw_weights[public_mask]
            / raw_weights[public_mask].sum()
            * rejected_public_weight
        )
        rejection[~public_mask] = (
            raw_weights[~public_mask]
            / raw_weights[~public_mask].sum()
            * (1.0 - rejected_public_weight)
        )
        validate_mixed_weights(
            rejection,
            asset_classes.tolist(),
            family_keys,
            manager_keys,
            limits,
        )
    except ValueError:
        rejection_passed = True
    checks.append(
        _check(
            "约束反向探测",
            "pass" if rejection_passed else "fail",
            "故意突破资产类别权重时校验器应拒绝",
        )
    )
    requested = public_count + private_count
    checks.append(
        _check(
            "抽样目标",
            "pass" if len(instruments) >= requested * 0.95 else "warn",
            f"目标 {requested}，实际 {len(instruments)}",
            {
                "public": len(public_ids),
                "private": len(private_ids),
            },
        )
    )

    final_status = (
        "fail"
        if any(row["status"] == "fail" for row in checks)
        else "pass"
    )
    generated_at = _now()
    summary = {
        "generated_at": generated_at,
        "status": final_status,
        "public_db": str(public_profile.path),
        "private_db": str(private_profile.path),
        "public_size": public_profile.size_bytes,
        "private_size": private_profile.size_bytes,
        "public_sha256": public_profile.sha256,
        "private_sha256": private_profile.sha256,
        "public_modified_at": public_profile.modified_at,
        "private_modified_at": private_profile.modified_at,
        "out_db": str(Path(out_db).resolve()),
        "report_path": str(Path(report_path).resolve()),
        "requested": {"public": public_count, "private": private_count},
        "selected": {
            "public": len(public_ids),
            "private": len(private_ids),
        },
        "common_eligible": {
            "public": int(
                sum(lookup[key]["asset_class"] == PUBLIC for key in common_ids)
            ),
            "private": int(
                sum(lookup[key]["asset_class"] == PRIVATE for key in common_ids)
            ),
            "total": len(common_ids),
        },
        "common_start": common.index.min().strftime("%Y-%m-%d"),
        "common_end": common.index.max().strftime("%Y-%m-%d"),
        "common_weeks": int(len(common)),
        "weights": weight_summary,
        "limits": {
            "public_min": limits.public_min,
            "public_max": limits.public_max,
            "single_max": limits.single_max,
            "family_max": limits.family_max,
            "manager_max": limits.manager_max,
        },
        "metrics": metrics,
        "checks": checks,
        "public_strata": (
            pd.Series(
                [
                    row["strategy"]
                    for row in instruments
                    if row["asset_class"] == PUBLIC
                ]
            ).value_counts().to_dict()
        ),
        "private_strata": (
            pd.Series(
                [
                    row["strategy"]
                    for row in instruments
                    if row["asset_class"] == PRIVATE
                ]
            ).value_counts().to_dict()
        ),
    }
    summary = _json_safe(summary)
    meta = {
        "poc_version": "0.1",
        "generated_at": generated_at,
        "public_db": str(public_profile.path),
        "private_db": str(private_profile.path),
        "public_sha256": public_profile.sha256,
        "private_sha256": private_profile.sha256,
        "frequency": "weekly_w_fri",
        "common_start": summary["common_start"],
        "common_end": summary["common_end"],
        "common_weeks": len(common),
        "status": final_status,
    }
    _create_output_db(
        Path(out_db),
        instruments,
        weekly_nav,
        weekly_returns,
        weights,
        metrics,
        checks,
        meta,
    )
    _write_report(
        Path(report_path),
        summary,
        checks,
        metrics,
        instruments,
    )
    Path(summary_path).parent.mkdir(parents=True, exist_ok=True)
    Path(summary_path).write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="公募/私募只读适配混合组合 PoC"
    )
    parser.add_argument("--public-db", type=Path, default=DEFAULT_PUBLIC_DB)
    parser.add_argument("--private-db", type=Path, default=DEFAULT_PRIVATE_DB)
    parser.add_argument("--out-db", type=Path, default=DEFAULT_OUT_DB)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--summary", type=Path, default=DEFAULT_SUMMARY)
    parser.add_argument("--public-count", type=int, default=100)
    parser.add_argument("--private-count", type=int, default=100)
    parser.add_argument("--public-target", type=float, default=0.5)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    result = run_poc(
        public_db=args.public_db,
        private_db=args.private_db,
        out_db=args.out_db,
        report_path=args.report,
        summary_path=args.summary,
        public_count=args.public_count,
        private_count=args.private_count,
        public_target=args.public_target,
    )
    print(
        json.dumps(
            {
                "status": result["status"],
                "selected": result["selected"],
                "common_start": result["common_start"],
                "common_end": result["common_end"],
                "common_weeks": result["common_weeks"],
                "checks": {
                    status: sum(
                        row["status"] == status
                        for row in result["checks"]
                    )
                    for status in ("pass", "warn", "fail")
                },
                "out_db": result["out_db"],
                "report": result["report_path"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if result["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
