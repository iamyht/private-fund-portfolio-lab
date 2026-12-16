"""Read-only V2 unified instrument contract and compatibility repository.

The module deliberately projects the existing V1.2 catalog and ETF tables into
the independent dimensions defined by the V2 architecture. It does not copy,
rewrite, or replace any raw NAV/price series.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from .integrate import OUT_DB


API_VERSION = "v4"
CONTRACT_VERSION = "v2-domain-1.0"

SOURCE_PUBLIC = "public_fund"
SOURCE_PRIVATE = "private_fund"
TYPE_EXCHANGE_ETF = "exchange_etf"
TYPE_OFF_EXCHANGE = "off_exchange_fund"
TYPE_PRIVATE = "private_fund"

PERMISSION_NAV_RESEARCH = "NAV_RESEARCH"
PERMISSION_ETF_NAV_PROXY = "RESEARCH_ONLY_NAV_PROXY"
PERMISSION_PRICE_BACKTEST = "BACKTEST_ELIGIBLE_PRICE"
PERMISSION_EXECUTION = "EXECUTION_AWARE"
PERMISSION_UNAVAILABLE = "UNAVAILABLE"

VOLATILITY_BOUNDS = (0.08, 0.15, 0.25)


@dataclass(frozen=True)
class InstrumentV2:
    instrument_id: str
    legacy_ids: list[str]
    source_domain: str
    instrument_type: str
    asset_class: str
    strategy_l1: str | None
    strategy_l2: str | None
    strategy_l3: str | None
    family_id: str | None
    manager_id: str | None
    issuer_id: str | None
    tracking_index_id: str | None
    share_class: str | None
    lifecycle_status: str | None
    volatility_tier: str
    portfolio_role_tags: list[str] = field(default_factory=list)
    data_quality_grade: str | None = None
    price_basis: str = "nav"
    research_permission: str = PERMISSION_NAV_RESEARCH
    lookahead_safe: bool = True
    lookahead_safe_fields: list[str] = field(default_factory=list)
    display_name: str = ""
    company: str | None = None
    first_date: str | None = None
    last_date: str | None = None
    observation_count: int | None = None
    frequency_class: str | None = None
    metric_version: str | None = None
    data_fingerprint: str | None = None
    metrics: dict[str, Any] = field(default_factory=dict)
    raw_attributes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        is not None
    )


def volatility_tier(value: Any) -> str:
    """Apply the V1.1.1 compatible 8/15/25 volatility boundaries."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "pending"
    if number < 0:
        return "pending"
    if number <= VOLATILITY_BOUNDS[0]:
        return "low"
    if number <= VOLATILITY_BOUNDS[1]:
        return "mid"
    if number <= VOLATILITY_BOUNDS[2]:
        return "high"
    return "out_of_range"


def _asset_class(strategy: str | None, etf_row: dict[str, Any] | None) -> str:
    if etf_row and etf_row.get("is_etf"):
        raw = str(etf_row.get("underlying_asset") or "").strip().lower()
        return {
            "equity": "股票",
            "stock": "股票",
            "bond": "债券",
            "commodity": "商品及衍生品",
            "gold": "商品及衍生品",
            "overseas": "海外",
            "qdii": "海外",
            "multi_asset": "多资产",
            "mixed": "多资产",
            "cash": "其他",
        }.get(raw, str(etf_row.get("underlying_asset") or "其他"))
    text = str(strategy or "")
    if any(token in text for token in ("海外", "QDII", "全球", "纳斯达克")):
        return "海外"
    if any(token in text for token in ("债", "固收", "利率", "信用")):
        return "债券"
    if any(token in text for token in ("CTA", "期货", "期权", "商品", "另类")):
        return "商品及衍生品"
    if any(token in text for token in ("FOF", "组合", "多元", "多资产", "复合")):
        return "多资产"
    if any(token in text for token in ("股票", "股多", "量化", "指数", "混合")):
        return "股票"
    return "其他"


_SHARE_CLASS = re.compile(
    r"(?:([A-Z])类(?:份额)?|（([A-Z])）|\(([A-Z])\)|([A-Z])份额)$",
    re.IGNORECASE,
)


def _share_class(name: str | None) -> str | None:
    match = _SHARE_CLASS.search(str(name or "").strip())
    if not match:
        return None
    return next((item.upper() for item in match.groups() if item), None)


def _instrument_type(
    source_domain: str,
    etf_row: dict[str, Any] | None,
) -> str:
    if etf_row and etf_row.get("is_etf") == 1:
        return TYPE_EXCHANGE_ETF
    if source_domain == SOURCE_PRIVATE:
        return TYPE_PRIVATE
    return TYPE_OFF_EXCHANGE


def _research_permission(
    instrument_type: str,
    price_bases: set[str],
    lookahead_safe: bool,
) -> str:
    if instrument_type != TYPE_EXCHANGE_ETF:
        return PERMISSION_NAV_RESEARCH
    if not price_bases:
        return PERMISSION_UNAVAILABLE
    if price_bases <= {"adjusted_nav_proxy"}:
        return PERMISSION_ETF_NAV_PROXY
    if price_bases <= {"exchange_adjusted_price"}:
        return (
            PERMISSION_EXECUTION
            if lookahead_safe
            else PERMISSION_PRICE_BACKTEST
        )
    return PERMISSION_UNAVAILABLE


def _base_metric(
    row: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    metrics = {
        "annual_return": row.get("annual_return"),
        "annual_vol": row.get("annual_vol"),
        "sharpe": row.get("sharpe"),
        "max_drawdown": row.get("max_drawdown"),
        "es95_loss": row.get("es95_loss"),
        "es99_loss": row.get("es99_loss"),
        "skew": row.get("skew"),
        "excess_kurtosis": row.get("excess_kurtosis"),
        "years": row.get("years"),
        "weekly_obs": row.get("weekly_obs"),
        "analysis_obs": row.get("analysis_obs"),
        "data_quality_grade": row.get("data_quality_grade"),
    }
    common = {
        "display_name": row.get("display_name") or row.get("global_id"),
        "first_date": row.get("start_date") or row.get("first_date"),
        "last_date": row.get("end_date") or row.get("last_date"),
        "observation_count": (
            row.get("analysis_obs")
            if row.get("analysis_obs") is not None
            else row.get("weekly_obs")
            if row.get("weekly_obs") is not None
            else row.get("nav_count")
        ),
        "frequency_class": row.get("frequency_class"),
        "metric_version": row.get("metric_version"),
        "data_quality_grade": row.get("data_quality_grade"),
    }
    return metrics, common


def _load_v2_instruments_uncached(db: Path = OUT_DB) -> list[InstrumentV2]:
    conn = sqlite3.connect(str(db), timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        records: dict[str, InstrumentV2] = {}
        if _table_exists(conn, "instrument_catalog"):
            rows = conn.execute(
                """
                SELECT c.*,m.annual_return,m.annual_vol,m.sharpe,m.max_drawdown,
                       m.es95_loss,m.es99_loss,m.skew,m.excess_kurtosis,m.years,
                       m.weekly_obs,m.analysis_obs,m.start_date,m.end_date,
                       m.nav_count,m.frequency_class,m.metric_version,
                       m.data_quality_grade,m.computed_at,
                       m.data_quality_reasons_json
                FROM instrument_catalog c
                LEFT JOIN instrument_metric_snapshot m
                  ON m.global_id=c.global_id
                ORDER BY c.global_id
                """
            ).fetchall()
            for raw in rows:
                row = dict(raw)
                source_domain = (
                    SOURCE_PRIVATE
                    if row.get("asset_class") == "private"
                    else SOURCE_PUBLIC
                )
                strategy = row.get("strategy") or row.get("strategy_l1")
                tier = volatility_tier(row.get("annual_vol"))
                metrics, common = _base_metric(row)
                availability_policy = (
                    "private_nav_observation_date"
                    if source_domain == SOURCE_PRIVATE
                    else "public_fund_information_date"
                )
                records[row["global_id"]] = InstrumentV2(
                    instrument_id=row["global_id"],
                    legacy_ids=[row["global_id"]],
                    source_domain=source_domain,
                    instrument_type=_instrument_type(source_domain, None),
                    asset_class=_asset_class(strategy, None),
                    strategy_l1=row.get("strategy_l1") or strategy,
                    strategy_l2=row.get("strategy_l2") or strategy,
                    strategy_l3=None,
                    family_id=row.get("fund_family"),
                    manager_id=row.get("manager"),
                    issuer_id=row.get("company"),
                    tracking_index_id=None,
                    share_class=_share_class(row.get("display_name")),
                    lifecycle_status=row.get("status"),
                    volatility_tier=tier,
                    data_quality_grade=common["data_quality_grade"],
                    lookahead_safe=source_domain != SOURCE_PRIVATE,
                    lookahead_safe_fields=(
                        ["availability_policy:observation_date"]
                        if source_domain == SOURCE_PRIVATE
                        else []
                    ),
                    display_name=common["display_name"] or row["global_id"],
                    company=row.get("company"),
                    first_date=common["first_date"],
                    last_date=common["last_date"],
                    observation_count=common["observation_count"],
                    frequency_class=common["frequency_class"],
                    metric_version=common["metric_version"],
                    data_fingerprint=row.get("computed_at"),
                    metrics=metrics,
                    raw_attributes={
                        "catalog_source": "instrument_catalog",
                        "source_key": row.get("source_key"),
                        "source_id": row.get("source_id"),
                        "strategy": strategy,
                        "availability_policy": availability_policy,
                    },
                )

        if not _table_exists(conn, "etf_catalog"):
            return sorted(
                records.values(),
                key=lambda item: (item.source_domain, item.display_name),
            )
        etf_rows = conn.execute(
            """
            SELECT e.*,m.metric_version AS etf_metric_version,
                   m.start_date AS etf_start_date,m.end_date AS etf_end_date,
                   m.observations,m.annual_return AS etf_annual_return,
                   m.annual_vol AS etf_annual_vol,m.sharpe AS etf_sharpe,
                   m.max_drawdown AS etf_max_drawdown,
                   m.es95_loss AS etf_es95_loss,m.es99_loss AS etf_es99_loss,
                   m.data_quality_grade AS etf_quality,
                   m.metrics_json AS etf_metrics_json,
                   m.computed_at AS etf_computed_at,
                   (SELECT GROUP_CONCAT(DISTINCT p.price_basis)
                    FROM etf_price_daily p
                    WHERE p.global_id=e.global_id) AS price_bases,
                   (SELECT MIN(l.lookahead_safe)
                    FROM etf_liquidity_snapshot l
                    WHERE l.global_id=e.global_id) AS liquidity_lookahead_safe
            FROM etf_catalog e
            LEFT JOIN etf_metric_snapshot m ON m.global_id=e.global_id
            ORDER BY e.global_id
            """
        ).fetchall()
        for raw in etf_rows:
            row = dict(raw)
            instrument_id = row["global_id"]
            existing = records.get(instrument_id)
            source_domain = SOURCE_PUBLIC
            instrument_type = _instrument_type(source_domain, row)
            price_bases = {
                item.strip()
                for item in str(row.get("price_bases") or "").split(",")
                if item.strip()
            }
            lookahead_flags: list[str] = []
            if (
                instrument_type == TYPE_EXCHANGE_ETF
                and row.get("liquidity_lookahead_safe") == 0
            ):
                lookahead_flags.append("liquidity_snapshot")
            lookahead_safe = not lookahead_flags
            if instrument_type == TYPE_EXCHANGE_ETF:
                price_basis = (
                    next(iter(price_bases))
                    if len(price_bases) == 1
                    else "mixed"
                    if price_bases
                    else "unknown"
                )
            else:
                price_bases = {"nav"}
                price_basis = "nav"
            annual_vol = row.get("etf_annual_vol")
            metrics = {
                "annual_return": row.get("etf_annual_return"),
                "annual_vol": annual_vol,
                "sharpe": row.get("etf_sharpe"),
                "max_drawdown": row.get("etf_max_drawdown"),
                "es95_loss": row.get("etf_es95_loss"),
                "es99_loss": row.get("etf_es99_loss"),
                "observations": row.get("observations"),
                "data_quality_grade": row.get("etf_quality"),
            }
            records[instrument_id] = InstrumentV2(
                instrument_id=instrument_id,
                legacy_ids=sorted(
                    {
                        instrument_id,
                        existing.instrument_id if existing else instrument_id,
                    }
                ),
                source_domain=source_domain,
                instrument_type=instrument_type,
                asset_class=_asset_class(
                    row.get("strategy_l2"),
                    row if instrument_type == TYPE_EXCHANGE_ETF else None,
                ),
                strategy_l1=row.get("strategy_l1")
                or (existing.strategy_l1 if existing else None),
                strategy_l2=row.get("strategy_l2")
                or (existing.strategy_l2 if existing else None),
                strategy_l3=None,
                family_id=row.get("fund_family")
                or (existing.family_id if existing else None),
                manager_id=existing.manager_id if existing else None,
                issuer_id=row.get("company")
                or (existing.issuer_id if existing else None),
                tracking_index_id=row.get("tracking_index_id"),
                share_class=_share_class(row.get("display_name")),
                lifecycle_status=row.get("fund_status")
                or (existing.lifecycle_status if existing else None),
                volatility_tier=(
                    volatility_tier(annual_vol)
                    if annual_vol is not None
                    else existing.volatility_tier
                    if existing
                    else "pending"
                ),
                portfolio_role_tags=[],
                data_quality_grade=row.get("etf_quality")
                or (existing.data_quality_grade if existing else None),
                price_basis=price_basis,
                research_permission=_research_permission(
                    instrument_type,
                    price_bases,
                    lookahead_safe,
                ),
                lookahead_safe=lookahead_safe,
                lookahead_safe_fields=lookahead_flags,
                display_name=row.get("display_name")
                or (existing.display_name if existing else instrument_id),
                company=row.get("company")
                or (existing.company if existing else None),
                first_date=row.get("etf_start_date")
                or row.get("first_date")
                or (existing.first_date if existing else None),
                last_date=row.get("etf_end_date")
                or row.get("last_date")
                or (existing.last_date if existing else None),
                observation_count=row.get("observations")
                or row.get("nav_count")
                or (existing.observation_count if existing else None),
                frequency_class="daily"
                if instrument_type == TYPE_EXCHANGE_ETF
                else "weekly",
                metric_version=row.get("etf_metric_version")
                or (existing.metric_version if existing else None),
                data_fingerprint=row.get("etf_computed_at")
                or (existing.data_fingerprint if existing else None),
                metrics=metrics,
                raw_attributes={
                    "catalog_source": "etf_catalog",
                    "fund_code": row.get("fund_code"),
                    "exchange_code": row.get("exchange_code"),
                    "tracking_index_name": row.get("tracking_index_name"),
                    "eligible_for_etf_portfolio": row.get(
                        "eligible_for_etf_portfolio"
                    ),
                    "current_scale_yi": row.get("current_scale_yi"),
                    "current_shares_yi": row.get("current_shares_yi"),
                    "liquidity_lookahead_safe": row.get(
                        "liquidity_lookahead_safe"
                    ),
                    "price_bases": sorted(price_bases),
                },
            )
        return sorted(
            records.values(),
            key=lambda item: (item.source_domain, item.display_name),
        )
    finally:
        conn.close()


@lru_cache(maxsize=4)
def _load_v2_instruments_cached(
    db_path: str,
    modified_ns: int,
    size: int,
) -> tuple[InstrumentV2, ...]:
    del modified_ns, size
    return tuple(_load_v2_instruments_uncached(Path(db_path)))


def _load_v2_instruments(db: Path = OUT_DB) -> list[InstrumentV2]:
    path = Path(db).resolve()
    if not path.exists():
        return []
    stat = path.stat()
    return list(
        _load_v2_instruments_cached(
            str(path),
            stat.st_mtime_ns,
            stat.st_size,
        )
    )


def _counts(records: list[InstrumentV2]) -> dict[str, dict[str, int]]:
    def grouped(attribute: str) -> dict[str, int]:
        return dict(
            sorted(
                Counter(
                    str(getattr(item, attribute) or "unknown")
                    for item in records
                ).items()
            )
        )

    return {
        "source_domain": grouped("source_domain"),
        "instrument_type": grouped("instrument_type"),
        "asset_class": grouped("asset_class"),
        "volatility_tier": grouped("volatility_tier"),
        "quality": grouped("data_quality_grade"),
        "price_basis": grouped("price_basis"),
        "research_permission": grouped("research_permission"),
    }


def list_v2_instruments(
    db: Path = OUT_DB,
    source_domain: str = "",
    instrument_type: str = "",
    asset_class: str = "",
    strategy: str = "",
    quality: str = "",
    price_basis: str = "",
    q: str = "",
    page: int = 1,
    size: int = 50,
) -> dict[str, Any]:
    records = _load_v2_instruments(db)
    filtered = records
    if source_domain:
        filtered = [x for x in filtered if x.source_domain == source_domain]
    if instrument_type:
        filtered = [
            x for x in filtered if x.instrument_type == instrument_type
        ]
    if asset_class:
        filtered = [x for x in filtered if x.asset_class == asset_class]
    if strategy:
        filtered = [
            x
            for x in filtered
            if strategy in (x.strategy_l1 or "")
            or strategy in (x.strategy_l2 or "")
        ]
    if quality:
        filtered = [
            x for x in filtered if x.data_quality_grade == quality.upper()
        ]
    if price_basis:
        filtered = [x for x in filtered if x.price_basis == price_basis]
    if q.strip():
        keyword = q.strip().lower()
        filtered = [
            x
            for x in filtered
            if keyword in x.display_name.lower()
            or keyword in x.instrument_id.lower()
            or keyword in str(x.company or "").lower()
            or keyword in str(x.manager_id or "").lower()
        ]
    page = max(1, int(page))
    size = max(10, min(int(size), 200))
    total = len(filtered)
    start = (page - 1) * size
    rows = [item.to_dict() for item in filtered[start : start + size]]
    return {
        "api_version": API_VERSION,
        "contract_version": CONTRACT_VERSION,
        "generated_at": _now(),
        "rules": {
            "source_domain": [SOURCE_PUBLIC, SOURCE_PRIVATE],
            "instrument_type": [
                TYPE_EXCHANGE_ETF,
                TYPE_OFF_EXCHANGE,
                TYPE_PRIVATE,
            ],
            "volatility_boundaries": list(VOLATILITY_BOUNDS),
            "portfolio_role_policy": (
                "角色标签由组合上下文评估，不由波动层自动推断"
            ),
        },
        "total": total,
        "page": page,
        "size": size,
        "rows": rows,
        "counts": _counts(records),
    }


def get_v2_instrument(
    instrument_id: str,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    record = next(
        (
            item
            for item in _load_v2_instruments(db)
            if item.instrument_id == instrument_id
        ),
        None,
    )
    if record is None:
        raise KeyError(instrument_id)
    return {
        "api_version": API_VERSION,
        "contract_version": CONTRACT_VERSION,
        "instrument": record.to_dict(),
    }


def v2_universe_summary(db: Path = OUT_DB) -> dict[str, Any]:
    records = _load_v2_instruments(db)
    cutoffs = [item.last_date for item in records if item.last_date]
    return {
        "api_version": API_VERSION,
        "contract_version": CONTRACT_VERSION,
        "generated_at": _now(),
        "total": len(records),
        "data_cutoff": max(cutoffs) if cutoffs else None,
        "counts": _counts(records),
    }
