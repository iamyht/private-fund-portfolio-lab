"""V2.1 point-in-time availability contract and data adapters.

This module centralises the rules that decide when an observation is allowed to
exist in a historical research sample.  Source NAV/price tables are never
modified; every adapter returns a derived frame carrying availability metadata.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping

import pandas as pd


AVAILABILITY_CONTRACT_VERSION = "v21-time-availability-1.0"
WEEKLY_PERIOD_FREQUENCY = "W-FRI"
CONFIDENCE_LEVELS = ("INSUFFICIENT", "LOW", "MEDIUM", "HIGH")
CONFIDENCE_RANK = {level: index for index, level in enumerate(CONFIDENCE_LEVELS)}


@dataclass(frozen=True)
class AvailabilityPolicy:
    """Explicit policy used when the source has no publication timestamp."""

    private_policy: str = "observation_date"
    private_lag_days: int = 0
    public_fallback_policy: str = "observation_date_fallback"
    market_missing_publish_policy: str = "first_available_date_fallback"
    version: str = AVAILABILITY_CONTRACT_VERSION

    def __post_init__(self) -> None:
        if self.private_policy != "observation_date":
            raise ValueError(
                "private_policy 仅支持 observation_date；"
                "其他来源必须提供显式 available_at 适配器"
            )
        if int(self.private_lag_days) != self.private_lag_days:
            raise ValueError("private_lag_days 必须是非负整数")
        if self.private_lag_days < 0:
            raise ValueError("private_lag_days 不能为负数")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def private_policy_id(self) -> str:
        if self.private_lag_days == 0:
            return "private_nav_observation_date"
        return (
            "private_nav_observation_date_plus_"
            f"{int(self.private_lag_days)}d"
        )

    @property
    def public_policy_id(self) -> str:
        return "public_fund_information_date"

    @property
    def market_policy_id(self) -> str:
        return "market_index_publish_date"


def normalize_policy(
    value: AvailabilityPolicy | Mapping[str, Any] | None,
) -> AvailabilityPolicy:
    if value is None:
        return AvailabilityPolicy()
    if isinstance(value, AvailabilityPolicy):
        return value
    if isinstance(value, Mapping):
        allowed = {
            "private_policy",
            "private_lag_days",
            "public_fallback_policy",
            "market_missing_publish_policy",
            "version",
        }
        unknown = set(value) - allowed
        if unknown:
            raise ValueError(
                "未知 availability_policy 字段: " + ", ".join(sorted(unknown))
            )
        return AvailabilityPolicy(**dict(value))
    raise TypeError("availability_policy 必须是 AvailabilityPolicy 或字典")


def _parse_date(value: Any) -> pd.Timestamp | None:
    if value is None or value == "":
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        return None
    if timestamp.tzinfo is not None:
        timestamp = timestamp.tz_localize(None)
    return timestamp.normalize()


def normalize_as_of_date(
    value: Any,
) -> pd.Timestamp | None:
    """Normalize an inclusive as-of date.  ``None`` means the latest data."""
    return _parse_date(value)


def _iso(value: pd.Timestamp | None) -> str | None:
    return value.strftime("%Y-%m-%d") if value is not None else None


def weekly_period_label(value: Any) -> str:
    """Return the canonical W-FRI period label for one observation date."""
    parsed = pd.Timestamp(value)
    if pd.isna(parsed):
        raise ValueError("无效日期，无法生成周频标签")
    return parsed.to_period(WEEKLY_PERIOD_FREQUENCY).strftime("%Y-%m-%d")


def weekly_period_labels(values: Any) -> pd.Series:
    """Vectorised canonical W-FRI period labels, preserving Series index."""
    dates = pd.to_datetime(values)
    if not isinstance(dates, pd.Series):
        dates = pd.Series(dates)
    return dates.map(weekly_period_label)


def latest_completed_weekly_period_end(value: Any) -> pd.Timestamp:
    """Return the latest completed W-FRI period end on or before a date."""
    parsed = pd.Timestamp(value).normalize()
    if pd.isna(parsed):
        raise ValueError("无效日期，无法计算最近完整周频周期")
    period_end = parsed.to_period(WEEKLY_PERIOD_FREQUENCY).end_time.normalize()
    if period_end > parsed:
        period_end = period_end - pd.Timedelta(days=7)
    return period_end


def _date_series(values: Iterable[Any], count: int) -> pd.Series:
    if values is None:
        return pd.Series(pd.NaT, index=range(count), dtype="datetime64[ns]")
    series = pd.Series(list(values))
    if len(series) != count:
        raise ValueError("日期序列长度与观测数量不一致")
    return pd.to_datetime(series, errors="coerce").dt.normalize()


def _value_series(values: Iterable[Any], count: int, name: str) -> pd.Series:
    series = pd.Series(list(values))
    if len(series) != count:
        raise ValueError(f"{name} 长度与观测数量不一致")
    return pd.to_numeric(series, errors="coerce")


def public_nav_observations(
    dates: Iterable[Any],
    values: Iterable[Any],
    information_dates: Iterable[Any] | None = None,
    policy: AvailabilityPolicy | Mapping[str, Any] | None = None,
) -> pd.DataFrame:
    """Build availability-aware observations for public fund NAV.

    ``available_at`` is the disclosure date (``fund_nav.information_date``).  A
    missing disclosure date is never silently treated as perfectly safe: it
    falls back to the observation date with ``LOW`` confidence and
    ``lookahead_safe=False``.
    """
    policy = normalize_policy(policy)
    date_values = list(dates)
    observation = _date_series(date_values, len(date_values))
    count = len(observation)
    value = _value_series(values, count, "values")
    information = _date_series(information_dates, count)
    has_information = information.notna()
    before_observation = has_information & (information < observation)
    available = information.where(has_information, observation)
    available = pd.concat([available, observation], axis=1).max(axis=1)
    available = available.where(observation.notna(), pd.NaT)

    confidence = pd.Series("HIGH", index=range(count), dtype=object)
    confidence.loc[~has_information] = "LOW"
    confidence.loc[before_observation] = "LOW"
    source = pd.Series(
        "fund_nav.information_date", index=range(count), dtype=object
    )
    source.loc[~has_information] = policy.public_fallback_policy
    source.loc[before_observation] = (
        "fund_nav.information_date_before_observation"
    )
    lookahead_safe = (has_information & ~before_observation).fillna(False)

    frame = pd.DataFrame(
        {
            "observation_date": observation,
            "value": value,
            "available_at": available,
            "availability_source": source,
            "availability_confidence": confidence,
            "availability_policy": policy.public_policy_id,
            "lookahead_safe": lookahead_safe.astype(bool),
        }
    )
    frame = frame.dropna(subset=["observation_date", "value"])
    return frame.reset_index(drop=True)


def private_nav_observations(
    dates: Iterable[Any],
    values: Iterable[Any],
    policy: AvailabilityPolicy | Mapping[str, Any] | None = None,
) -> pd.DataFrame:
    """Build availability-aware observations for private fund NAV.

    Private NAV history currently has no publication timestamp.  The explicit
    default policy is observation-date availability plus an optional configured
    lag.  It is always marked ``lookahead_safe=False`` and ``LOW`` confidence.
    """
    policy = normalize_policy(policy)
    date_values = list(dates)
    observation = _date_series(date_values, len(date_values))
    count = len(observation)
    value = _value_series(values, count, "values")
    available = observation + pd.Timedelta(days=int(policy.private_lag_days))
    frame = pd.DataFrame(
        {
            "observation_date": observation,
            "value": value,
            "available_at": available,
            "availability_source": "availability_policy",
            "availability_confidence": "LOW",
            "availability_policy": policy.private_policy_id,
            "lookahead_safe": False,
        }
    )
    frame = frame.dropna(subset=["observation_date", "value"])
    return frame.reset_index(drop=True)


def market_series_availability(
    catalog_row: Mapping[str, Any] | Any | None,
    first_observation_date: Any = None,
    policy: AvailabilityPolicy | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve the first usable date for one independent market index series."""
    policy = normalize_policy(policy)

    def one(key: str) -> Any:
        if catalog_row is None:
            return None
        if isinstance(catalog_row, Mapping):
            return catalog_row.get(key)
        try:
            return catalog_row[key]
        except (KeyError, TypeError, IndexError):
            return getattr(catalog_row, key, None)

    publish = _parse_date(one("publish_date"))
    first_available = _parse_date(one("first_available_date"))
    first_observation = _parse_date(first_observation_date)
    warnings: list[str] = []
    if catalog_row is None:
        available_from = first_observation
        warnings.append("catalog_entry_missing")
        return {
            "available_from": _iso(available_from),
            "publish_date": None,
            "first_available_date": None,
            "availability_policy": "observation_date_fallback",
            "availability_confidence": "INSUFFICIENT",
            "lookahead_safe": False,
            "warnings": warnings,
        }
    if publish is not None:
        lower = publish
        if first_available is not None and first_available > lower:
            lower = first_available
        return {
            "available_from": _iso(lower),
            "publish_date": _iso(publish),
            "first_available_date": _iso(first_available),
            "availability_policy": policy.market_policy_id,
            "availability_confidence": "HIGH",
            "lookahead_safe": True,
            "warnings": warnings,
        }
    if first_available is not None:
        warnings.append("publish_date_missing")
        return {
            "available_from": _iso(first_available),
            "publish_date": None,
            "first_available_date": _iso(first_available),
            "availability_policy": policy.market_missing_publish_policy,
            "availability_confidence": "LOW",
            "lookahead_safe": False,
            "warnings": warnings,
        }
    warnings.append("series_availability_dates_missing")
    return {
        "available_from": _iso(first_observation),
        "publish_date": None,
        "first_available_date": None,
        "availability_policy": policy.market_missing_publish_policy,
        "availability_confidence": "INSUFFICIENT",
        "lookahead_safe": False,
        "warnings": warnings,
    }


def market_series_observations(
    trade_dates: Iterable[Any],
    close_values: Iterable[Any],
    catalog_row: Mapping[str, Any] | Any | None,
    as_of_date: Any = None,
    policy: AvailabilityPolicy | Mapping[str, Any] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Return market observations usable for a historical research date."""
    policy = normalize_policy(policy)
    dates = list(trade_dates)
    observation = _date_series(dates, len(dates))
    count = len(observation)
    value = _value_series(close_values, count, "close_values")
    metadata = market_series_availability(
        catalog_row,
        first_observation_date=(
            observation.min() if not observation.dropna().empty else None
        ),
        policy=policy,
    )
    cutoff = normalize_as_of_date(as_of_date)
    available_from = _parse_date(metadata["available_from"])
    frame = pd.DataFrame(
        {
            "observation_date": observation,
            "value": value,
            "available_at": observation,
            "availability_source": "market_series_catalog",
            "availability_confidence": metadata["availability_confidence"],
            "availability_policy": metadata["availability_policy"],
            "lookahead_safe": bool(metadata["lookahead_safe"]),
        }
    )
    frame = frame.dropna(subset=["observation_date", "value"])
    if available_from is not None:
        frame = frame.loc[frame["observation_date"] >= available_from]
    if cutoff is not None:
        frame = frame.loc[
            (frame["observation_date"] <= cutoff)
            & (frame["available_at"] <= cutoff)
        ]
    metadata["as_of_date"] = _iso(cutoff)
    metadata["observations_after_availability"] = int(len(frame))
    return frame.reset_index(drop=True), metadata


def filter_observations_as_of(
    observations: pd.DataFrame,
    as_of_date: Any,
    *,
    available_column: str = "available_at",
    observation_column: str = "observation_date",
) -> pd.DataFrame:
    """Apply an inclusive as-of cutoff using availability, never period labels."""
    cutoff = normalize_as_of_date(as_of_date)
    if cutoff is None:
        return observations.copy()
    if available_column not in observations.columns:
        raise ValueError(f"观测缺少 {available_column} 列，无法执行 as-of 过滤")
    if observation_column not in observations.columns:
        raise ValueError(f"观测缺少 {observation_column} 列，无法执行 as-of 过滤")
    available = pd.to_datetime(
        observations[available_column], errors="coerce"
    ).dt.normalize()
    observed = pd.to_datetime(
        observations[observation_column], errors="coerce"
    ).dt.normalize()
    mask = (
        observed.notna()
        & (observed <= cutoff)
        & available.notna()
        & (available <= cutoff)
    )
    return observations.loc[mask].copy()


def optional_revision_as_of_clause(
    conn: Any,
    table: str,
    as_of_date: Any = None,
    *,
    alias: str | None = None,
) -> tuple[str, list[Any]]:
    """Return an SQL guard for an optional ``revision_at`` column.

    The current governing tables do not store historical revisions.  When a
    future schema (or a test copy) adds a nullable ``revision_at`` timestamp,
    rows whose revision timestamp is later than the query cutoff must not be
    used.  Rows without revision metadata remain eligible; their lack of a
    verifiable pre-revision version is handled by the ASOF evidence checks.
    """

    cutoff = normalize_as_of_date(as_of_date)
    if cutoff is None:
        return "", []
    try:
        columns = {
            row[1]
            for row in conn.execute(f'PRAGMA table_info("{table}")')
        }
    except Exception:
        return "", []
    if "revision_at" not in columns:
        return "", []
    prefix = f"{alias}." if alias else ""
    return (
        f" AND ({prefix}revision_at IS NULL"
        f" OR trim({prefix}revision_at)=''"
        f" OR substr({prefix}revision_at,1,10)<=?)",
        [cutoff.strftime("%Y-%m-%d")],
    )


def _confidence_min(left: str, right: str) -> str:
    return min(
        (left, right),
        key=lambda value: CONFIDENCE_RANK.get(str(value), 0),
    )


def _combine_confidence(first: pd.Series, second: pd.Series) -> pd.Series:
    return pd.Series(
        [
            _confidence_min(left, right)
            for left, right in zip(first.fillna("INSUFFICIENT"), second.fillna("INSUFFICIENT"))
        ],
        index=first.index,
        dtype=object,
    )


def weekly_return_frame(
    observations: pd.DataFrame,
    as_of_date: Any = None,
    *,
    value_column: str = "value",
    observation_column: str = "observation_date",
    available_column: str = "available_at",
    period_frequency: str = WEEKLY_PERIOD_FREQUENCY,
) -> tuple[pd.Series, pd.DataFrame]:
    """Build weekly returns and per-return availability metadata.

    Weekly period keys remain ``W-FRI`` so existing cross-series comparisons
    stay compatible.  The period label is *not* an availability date:
    ``available_at`` is always the maximum availability date of the two NAV
    observations used by the return.  A Saturday/Sunday observation belongs to
    the W-FRI period ending on or after that observation date.
    """
    required = {
        value_column,
        observation_column,
        available_column,
    }
    missing = required - set(observations.columns)
    if missing:
        raise ValueError(
            "周收益观测缺少字段: " + ", ".join(sorted(missing))
        )
    frame = observations.copy()
    frame[observation_column] = pd.to_datetime(
        frame[observation_column], errors="coerce"
    ).dt.normalize()
    frame[available_column] = pd.to_datetime(
        frame[available_column], errors="coerce"
    ).dt.normalize()
    frame[value_column] = pd.to_numeric(
        frame[value_column], errors="coerce"
    )
    frame = frame.dropna(
        subset=[observation_column, available_column, value_column]
    )
    cutoff = normalize_as_of_date(as_of_date)
    if cutoff is not None:
        frame = frame.loc[
            (frame[observation_column] <= cutoff)
            & (frame[available_column] <= cutoff)
        ]
    if frame.empty:
        return (
            pd.Series(dtype=float, name="return"),
            pd.DataFrame(),
        )
    frame = (
        frame.sort_values(observation_column)
        .drop_duplicates(observation_column, keep="last")
        .copy()
    )
    for column, default in (
        ("availability_source", "unknown"),
        ("availability_confidence", "INSUFFICIENT"),
        ("availability_policy", "unknown"),
        ("lookahead_safe", False),
    ):
        if column not in frame.columns:
            frame[column] = default
    frame["period_end"] = frame[observation_column]
    indexed = frame.set_index(observation_column)
    weekly = indexed.resample(period_frequency).agg(
        {
            value_column: "last",
            available_column: "last",
            "availability_source": "last",
            "availability_confidence": "last",
            "availability_policy": "last",
            "lookahead_safe": "last",
            "period_end": "last",
        }
    )
    weekly = weekly.dropna(subset=[value_column, available_column])
    if weekly.empty:
        return (
            pd.Series(dtype=float, name="return"),
            pd.DataFrame(),
        )
    returns = weekly[value_column].pct_change(fill_method=None)
    valid = returns.replace([float("inf"), float("-inf")], pd.NA).notna()
    returns = returns.loc[valid].astype(float)
    returns.name = "return"
    if returns.empty:
        return returns, pd.DataFrame()

    selected = weekly.loc[returns.index]
    previous_end = weekly["period_end"].shift(1).loc[returns.index]
    previous_available = weekly[available_column].shift(1).loc[returns.index]
    previous_source = weekly["availability_source"].shift(1).loc[returns.index]
    previous_confidence = (
        weekly["availability_confidence"].shift(1).loc[returns.index]
    )
    previous_policy = weekly["availability_policy"].shift(1).loc[returns.index]
    previous_safe = weekly["lookahead_safe"].shift(1).loc[returns.index]
    available_at = pd.concat(
        [previous_available, selected[available_column]], axis=1
    ).max(axis=1)
    confidence = _combine_confidence(
        previous_confidence, selected["availability_confidence"]
    )
    policy = pd.Series(
        [
            left if left == right else "mixed"
            for left, right in zip(
                previous_policy.fillna("unknown"),
                selected["availability_policy"].fillna("unknown"),
            )
        ],
        index=returns.index,
        dtype=object,
    )
    details = pd.DataFrame(
        {
            "period_start": previous_end,
            "period_end": selected["period_end"],
            "available_at_start": previous_available,
            "available_at_end": selected[available_column],
            "available_at": available_at,
            "availability_source_start": previous_source,
            "availability_source_end": selected["availability_source"],
            "availability_policy_start": previous_policy,
            "availability_policy_end": selected["availability_policy"],
            "availability_policy": policy,
            "availability_confidence": confidence,
            "lookahead_safe": (
                previous_safe.fillna(False).astype(bool)
                & selected["lookahead_safe"].fillna(False).astype(bool)
            ),
        }
    )
    details.index.name = returns.index.name
    return returns, details
