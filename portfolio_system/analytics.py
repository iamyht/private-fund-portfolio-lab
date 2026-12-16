#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Metrics, correlation diagnostics, stress tests, and portfolio optimization."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

from .integrate import OUT_DB
from .correlation_engine import pairwise_change_diagnostics
from .market_data_engine import (
    INDEPENDENT_STRESS_METHOD,
    INDEPENDENT_STRESS_SERIES,
    market_weekly_frame,
    refresh_independent_market_regimes,
    trailing_stress_labels,
)
from .migrations import CURRENT_SCHEMA_VERSION, ensure_schema
from .time_availability import (
    normalize_as_of_date,
    normalize_policy,
    private_nav_observations,
    weekly_return_frame,
)


WEEKS = 52.0
METRIC_VERSION = "1.5.0"


@dataclass(frozen=True)
class MetricConfig:
    annualization_factor: float = 52.0
    risk_free_rate: float = 0.0
    return_frequency: str = "auto"
    quantile_method: str = "linear"
    missing_policy: str = "strict"
    stale_limit_weeks: int = 0
    min_observations: int = 3
    min_tail_observations: int = 5
    concentration_top1_share_warning: float = 0.50
    concentration_top4_share_warning: float = 0.80
    quality_min_observations: int = 12
    quality_min_years: float = 1.0
    quality_short_years: float = 3.0
    quality_min_tail_observations: int = 5
    quality_long_gap_rate_warning: float = 0.03
    quality_long_gap_rate_critical: float = 0.10
    metric_version: str = METRIC_VERSION


def connect(readonly: bool = True) -> sqlite3.Connection:
    mode = "ro" if readonly else "rwc"
    conn = sqlite3.connect(f"file:{OUT_DB}?mode={mode}", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone() is not None


def _safe_number(value: float | np.floating | None) -> float | None:
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def datetime_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _series_from_rows(rows: Iterable[tuple]) -> pd.Series:
    data = [(str(row[0]), float(row[1])) for row in rows if row[1] is not None]
    if not data:
        return pd.Series(dtype=float)
    frame = pd.DataFrame(data, columns=["date", "nav"])
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame = frame.dropna().drop_duplicates("date", keep="last").sort_values("date")
    frame = frame[frame["nav"] > 0]
    return frame.set_index("date")["nav"].astype(float)


def legacy_weekly_returns(series: pd.Series) -> pd.Series:
    """V1.0-compatible weekly returns with six stale weeks forward-filled."""
    if series.empty:
        return pd.Series(dtype=float)
    weekly = series.resample("W-FRI").last().ffill(limit=6)
    returns = weekly.pct_change(fill_method=None)
    returns = returns.replace([np.inf, -np.inf], np.nan).dropna()
    return returns


def weekly_returns_with_quality(
    series: pd.Series,
    config: MetricConfig | None = None,
) -> tuple[pd.Series, pd.DataFrame]:
    """Build weekly returns without treating non-disclosure as zero return."""
    config = config or MetricConfig()
    if series.empty:
        return pd.Series(dtype=float), pd.DataFrame()
    weekly = series.resample("W-FRI").last()
    observations = pd.DataFrame({"nav": weekly})
    observations["observed"] = observations["nav"].notna()
    # Recompute the actual age of each weekly observation from the last valid
    # publication date rather than filling the NAV through stale weeks.
    age_map: dict[pd.Timestamp, int] = {}
    last_observed: pd.Timestamp | None = None
    for week, value in weekly.items():
        if pd.notna(value):
            last_observed = week
            age_map[week] = 0
        elif last_observed is not None:
            age_map[week] = int((week - last_observed).days)
        else:
            age_map[week] = 0
    observations["nav_age_days"] = [age_map[index] for index in weekly.index]
    observed_weekly = weekly.dropna()
    returns = observed_weekly.pct_change(fill_method=None)
    returns = returns.replace([np.inf, -np.inf], np.nan).dropna()
    if config.stale_limit_weeks > 0 and not observations.empty:
        valid_weeks = set(
            observations.index[
                observations["nav_age_days"]
                <= config.stale_limit_weeks * 7
            ]
        )
        returns = returns.loc[returns.index.intersection(valid_weeks)]
    return returns, observations


def weekly_returns(
    series: pd.Series,
    config: MetricConfig | None = None,
) -> pd.Series:
    return weekly_returns_with_quality(series, config)[0]


def _frequency_profile(series: pd.Series) -> tuple[str, float, float]:
    if len(series) < 2:
        return "unknown", 7.0, 52.0
    gaps = series.index.to_series().diff().dt.days.dropna()
    median_gap = float(gaps.median()) if len(gaps) else 7.0
    if median_gap <= 1:
        return "daily", median_gap, 252.0
    if median_gap <= 4:
        # Stable two-to-four-day disclosure is not daily. Derive the factor from
        # the observed cadence instead of assigning the 252-observation factor.
        return "subweekly", median_gap, min(252.0, 365.25 / median_gap)
    if median_gap <= 10:
        return "weekly", median_gap, 52.0
    if median_gap <= 21:
        return "biweekly", median_gap, 26.0
    if median_gap <= 45:
        return "monthly", median_gap, 12.0
    span_days = max((series.index[-1] - series.index[0]).days, 1)
    observations_per_year = len(gaps) / (span_days / 365.25)
    return "irregular", median_gap, min(252.0, max(1.0, observations_per_year))


def _data_quality_profile(
    analysis_obs: int,
    years: float,
    gaps: pd.Series,
    tail95_count: int,
    tail99_count: int,
    smoothing_flag: int,
    config: MetricConfig,
) -> tuple[str, list[str], dict]:
    median_gap = float(gaps.median()) if len(gaps) else 0.0
    max_gap = float(gaps.max()) if len(gaps) else 0.0
    gap_p95 = float(gaps.quantile(0.95)) if len(gaps) else 0.0
    long_gap_threshold = max(median_gap * 2.5, median_gap + 3.0)
    long_gap_rate = (
        float((gaps > long_gap_threshold).mean()) if len(gaps) else 0.0
    )
    severity = 0
    reasons: list[str] = []

    def flag(level: int, message: str) -> None:
        nonlocal severity
        severity = max(severity, level)
        reasons.append(message)

    if (
        analysis_obs < config.quality_min_observations
        or years < config.quality_min_years
    ):
        flag(3, f"有效样本不足：{analysis_obs} 次，{years:.2f} 年")
    if smoothing_flag:
        flag(2, "存在估值平滑或长时间未更新迹象")
    if tail95_count < config.quality_min_tail_observations:
        flag(2, f"95%尾部样本不足：{tail95_count} 个")
    if long_gap_rate > config.quality_long_gap_rate_critical:
        flag(2, f"异常长披露间隔占比 {long_gap_rate:.1%}")
    if years < config.quality_short_years:
        flag(1, f"历史长度不足 {config.quality_short_years:.1f} 年")
    if tail99_count < config.quality_min_tail_observations:
        flag(1, f"99%尾部样本不足：{tail99_count} 个")
    if long_gap_rate > config.quality_long_gap_rate_warning:
        flag(1, f"披露间隔存在缺口：长间隔占比 {long_gap_rate:.1%}")

    grade = {0: "A", 1: "B", 2: "C", 3: "D"}[severity]
    return grade, reasons, {
        "max_gap_days": max_gap,
        "gap_p95_days": gap_p95,
        "long_gap_rate": long_gap_rate,
    }


def max_drawdown(series: pd.Series) -> tuple[float | None, str | None, str | None]:
    details = drawdown_details(series)
    return (
        details["max_drawdown"],
        details["peak_date"],
        details["trough_date"],
    )


def drawdown_details(series: pd.Series) -> dict:
    if series.empty:
        return {
            "max_drawdown": None,
            "peak_date": None,
            "trough_date": None,
            "recovery_date": None,
            "duration_weeks": None,
            "recovery_weeks": None,
            "is_unrecovered": None,
        }
    running = series.cummax()
    drawdown = series / running - 1
    trough_date = drawdown.idxmin()
    value = float(drawdown.loc[trough_date])
    peak_date = series.loc[:trough_date].idxmax()
    peak_value = float(series.loc[peak_date])
    after = series.loc[trough_date:]
    recovered = after[after >= peak_value]
    recovery_date = (
        recovered.index[0]
        if len(recovered)
        else None
    )
    duration = max((trough_date - peak_date).days / 7.0, 0.0)
    recovery = (
        max((recovery_date - trough_date).days / 7.0, 0.0)
        if recovery_date is not None
        else None
    )
    return {
        "max_drawdown": value,
        "peak_date": str(peak_date.date()),
        "trough_date": str(trough_date.date()),
        "recovery_date": (
            str(recovery_date.date()) if recovery_date is not None else None
        ),
        "duration_weeks": duration,
        "recovery_weeks": recovery,
        "is_unrecovered": int(recovery_date is None),
    }


def _tail_statistics(
    returns: pd.Series | np.ndarray,
    rate: float,
    method: str = "linear",
) -> dict:
    values = np.asarray(returns, dtype=float)
    values = values[np.isfinite(values)]
    if not len(values):
        return {
            "var_return": None,
            "var_loss": None,
            "es_return": None,
            "es_loss": None,
            "tail_count": 0,
        }
    var_return = float(np.quantile(values, rate, method=method))
    tail = values[values <= var_return]
    es_return = float(np.mean(tail)) if len(tail) else var_return
    return {
        "var_return": var_return,
        "var_loss": -var_return,
        "es_return": es_return,
        "es_loss": -es_return,
        "tail_count": int(len(tail)),
    }


def _worst_window_return(returns: pd.Series, window: int) -> float | None:
    if len(returns) < window:
        return None
    compounded = (1 + returns).rolling(window).apply(np.prod, raw=True) - 1
    return _safe_number(compounded.min())


def _rolling_cagr(returns: pd.Series, window: int) -> float | None:
    if len(returns) < window:
        return None
    wealth = float((1 + returns.tail(window)).prod())
    return _safe_number(wealth ** (52.0 / window) - 1) if wealth > 0 else None


def _cagr_excluding_best(
    returns: pd.Series,
    years: float,
    count: int,
) -> float | None:
    """Annualized wealth growth after setting the best N periods to zero."""
    if len(returns) <= count or years <= 0:
        return None
    trimmed = returns.copy()
    best_index = trimmed.nlargest(count).index
    trimmed.loc[best_index] = 0.0
    wealth = float((1.0 + trimmed).prod())
    if wealth <= 0:
        return None
    return _safe_number(wealth ** (1.0 / years) - 1.0)


def series_metrics(
    series: pd.Series,
    risk_free_rate: float = 0.0,
    config: MetricConfig | None = None,
) -> dict | None:
    config = config or MetricConfig(risk_free_rate=risk_free_rate)
    if len(series) < max(3, config.min_observations):
        return None
    first, last = series.index[0], series.index[-1]
    days = max((last - first).days, 1)
    years = days / 365.25
    total_return = float(series.iloc[-1] / series.iloc[0] - 1)
    annual_return = (series.iloc[-1] / series.iloc[0]) ** (365.25 / days) - 1
    returns, disclosure = weekly_returns_with_quality(series, config)
    native_returns = series.pct_change(fill_method=None)
    native_returns = native_returns.replace([np.inf, -np.inf], np.nan).dropna()
    if len(returns) < 3 or len(native_returns) < 3:
        return None
    frequency_class, median_gap_days, annualization_factor = _frequency_profile(series)
    if config.return_frequency != "auto":
        frequency_class = config.return_frequency
        annualization_factor = config.annualization_factor
    # 收益序列与年化因子必须同频。
    # 仅周频使用重采样周收益；daily 及其他频率一律用原生收益，
    # 否则等于「周收益 × 日频因子」，会系统性高估波动与夏普。
    analysis_returns = returns if frequency_class == "weekly" else native_returns
    gaps = series.index.to_series().diff().dt.days.dropna()
    median_gap_days = float(gaps.median()) if len(gaps) else median_gap_days
    autocorr1 = _safe_number(returns.autocorr(lag=1))
    zero_return_rate = float((returns.abs() < 1e-10).mean())
    annual_arithmetic_return = float(
        analysis_returns.mean() * annualization_factor
    )
    annual_vol = float(
        analysis_returns.std(ddof=1) * np.sqrt(annualization_factor)
    )
    legacy_vol = float(returns.std(ddof=1) * np.sqrt(WEEKS))
    sharpe = (
        (annual_arithmetic_return - config.risk_free_rate) / annual_vol
        if annual_vol > 0
        else None
    )
    sharpe_cagr_legacy = (
        (float(annual_return) - config.risk_free_rate) / legacy_vol
        if legacy_vol > 0
        else None
    )
    downside = analysis_returns[analysis_returns < 0]
    downside_vol = (
        float(
            np.sqrt(np.mean(np.square(downside)))
            * np.sqrt(annualization_factor)
        )
        if len(downside)
        else None
    )
    sortino = (
        (annual_arithmetic_return - config.risk_free_rate) / downside_vol
        if downside_vol and downside_vol > 0
        else None
    )
    drawdown_path = drawdown_details(series)
    mdd = drawdown_path["max_drawdown"]
    calmar = (
        float(annual_return) / abs(mdd)
        if mdd is not None and mdd < 0
        else None
    )
    tail95 = _tail_statistics(analysis_returns, 0.05, config.quantile_method)
    tail99 = _tail_statistics(analysis_returns, 0.01, config.quantile_method)
    best = np.sort(analysis_returns.to_numpy())[::-1]
    positive_sum = float(analysis_returns[analysis_returns > 0].sum())

    def best_share(count: int) -> float | None:
        if positive_sum <= 0:
            return None
        return _safe_number(float(best[:count].sum()) / positive_sum)

    cagr_ex_best_1 = _cagr_excluding_best(analysis_returns, years, 1)
    cagr_ex_best_4 = _cagr_excluding_best(analysis_returns, years, 4)
    cagr_ex_best_8 = _cagr_excluding_best(analysis_returns, years, 8)
    best_1w_share = best_share(1)
    best_4w_share = best_share(4)
    best_8w_share = best_share(8)
    concentration_flag = int(
        (best_1w_share is not None
         and best_1w_share >= config.concentration_top1_share_warning)
        or (best_4w_share is not None
            and best_4w_share >= config.concentration_top4_share_warning)
        or (annual_return > 0 and cagr_ex_best_1 is not None
            and cagr_ex_best_1 <= 0)
    )
    smoothing_flag = int(
        (autocorr1 is not None and autocorr1 > 0.30)
        or zero_return_rate > 0.25
        or (median_gap_days is not None and median_gap_days > 14)
    )
    data_quality_grade, data_quality_reasons, gap_quality = _data_quality_profile(
        analysis_obs=int(len(analysis_returns)),
        years=years,
        gaps=gaps,
        tail95_count=int(tail95["tail_count"]),
        tail99_count=int(tail99["tail_count"]),
        smoothing_flag=smoothing_flag,
        config=config,
    )

    rolling_vol = returns.rolling(4).std(ddof=1)
    volatility_autocorr = _safe_number(rolling_vol.autocorr(lag=1))
    vol_13 = (
        float(returns.tail(13).std(ddof=1))
        if len(returns) >= 13
        else None
    )
    vol_52 = (
        float(returns.tail(52).std(ddof=1))
        if len(returns) >= 52
        else None
    )
    volatility_regime_ratio = (
        _safe_number(vol_13 / vol_52)
        if vol_13 is not None and vol_52 and vol_52 > 0
        else None
    )

    def rolling_sharpe(window: int) -> float | None:
        if len(returns) < window:
            return None
        sample = returns.tail(window)
        sample_vol = float(sample.std(ddof=1) * np.sqrt(WEEKS))
        if sample_vol <= 0:
            return None
        sample_arithmetic = float(sample.mean() * WEEKS)
        return _safe_number(
            (sample_arithmetic - config.risk_free_rate) / sample_vol
        )

    warnings = []
    if frequency_class in (
        "subweekly",
        "biweekly",
        "monthly",
        "irregular",
        "unknown",
    ):
        warnings.append(f"非周频披露: {frequency_class}")
    if tail95["tail_count"] < config.min_tail_observations:
        warnings.append("95%尾部样本不足")
    if tail99["tail_count"] < config.min_tail_observations:
        warnings.append("99%尾部样本不足")
    if len(returns) < 52:
        warnings.append("有效周收益少于52个")
    if sharpe is not None and abs(sharpe) > 20:
        warnings.append("标准夏普绝对值超过20，需核查微波动或估值平滑")
    if concentration_flag:
        warnings.append("收益集中度较高，需检查最佳收益期依赖")
    if data_quality_grade in ("C", "D"):
        warnings.append(f"数据质量等级 {data_quality_grade}，需谨慎使用")
    return {
        "nav_count": int(len(series)),
        "start_date": str(first.date()),
        "end_date": str(last.date()),
        "years": years,
        "total_return": total_return,
        "annual_return": float(annual_return),
        "annual_arithmetic_return": annual_arithmetic_return,
        "annual_vol": annual_vol,
        "sharpe": _safe_number(sharpe),
        "sharpe_cagr_legacy": _safe_number(sharpe_cagr_legacy),
        "downside_vol": downside_vol,
        "sortino": _safe_number(sortino),
        "calmar": _safe_number(calmar),
        "max_drawdown": mdd,
        "peak_date": drawdown_path["peak_date"],
        "trough_date": drawdown_path["trough_date"],
        "mdd_recovery_date": drawdown_path["recovery_date"],
        "mdd_duration_weeks": drawdown_path["duration_weeks"],
        "mdd_recovery_weeks": drawdown_path["recovery_weeks"],
        "is_unrecovered": drawdown_path["is_unrecovered"],
        "skew": _safe_number(analysis_returns.skew()),
        "excess_kurtosis": _safe_number(analysis_returns.kurt()),
        "var95_loss": tail95["var_loss"],
        "var99_loss": tail99["var_loss"],
        "es95": tail95["es_return"],
        "es99": tail99["es_return"],
        "es95_loss": tail95["es_loss"],
        "es99_loss": tail99["es_loss"],
        "tail_count95": tail95["tail_count"],
        "tail_count99": tail99["tail_count"],
        "quantile_method": config.quantile_method,
        "positive_rate": float((analysis_returns > 0).mean()),
        "weekly_obs": int(len(returns)),
        "analysis_obs": int(len(analysis_returns)),
        "median_gap_days": median_gap_days,
        "frequency_class": frequency_class,
        "annualization_factor": annualization_factor,
        # frequency_days 在建表时就已定义，但此前从未写入（死字段）。
        # 与 median_gap_days 同源，供下游判断披露节奏，不改任何判定。
        "frequency_days": median_gap_days,
        "autocorr1": autocorr1,
        "zero_return_rate": zero_return_rate,
        "worst_4w": _worst_window_return(returns, 4),
        "worst_12w": _worst_window_return(returns, 12),
        "worst_26w": _worst_window_return(returns, 26),
        "best_1w_share": best_1w_share,
        "best_4w_share": best_4w_share,
        "best_8w_share": best_8w_share,
        "cagr_ex_best_1": cagr_ex_best_1,
        "cagr_ex_best_4": cagr_ex_best_4,
        "cagr_ex_best_8": cagr_ex_best_8,
        "concentration_flag": concentration_flag,
        "max_gap_days": gap_quality["max_gap_days"],
        "gap_p95_days": gap_quality["gap_p95_days"],
        "long_gap_rate": gap_quality["long_gap_rate"],
        "data_quality_grade": data_quality_grade,
        "data_quality_reasons": data_quality_reasons,
        "volatility_autocorr": volatility_autocorr,
        "volatility_regime_ratio": volatility_regime_ratio,
        "rolling_vol_13w": (
            _safe_number(vol_13 * np.sqrt(WEEKS))
            if vol_13 is not None
            else None
        ),
        "rolling_vol_52w": (
            _safe_number(vol_52 * np.sqrt(WEEKS))
            if vol_52 is not None
            else None
        ),
        "rolling_sharpe_26w": rolling_sharpe(26),
        "rolling_sharpe_52w": rolling_sharpe(52),
        "cagr_12w": _rolling_cagr(returns, 12),
        "cagr_26w": _rolling_cagr(returns, 26),
        "cagr_52w": _rolling_cagr(returns, 52),
        "cagr_156w": _rolling_cagr(returns, 156),
        "smoothing_flag": smoothing_flag,
        "metric_version": config.metric_version,
        "sample_policy": config.missing_policy,
        "warnings": warnings,
        "weekly_series": returns,
    }


INTERVAL_WINDOWS = (
    ("ytd", "今年以来", None),
    ("1m", "近1月", pd.DateOffset(months=1)),
    ("3m", "近3月", pd.DateOffset(months=3)),
    ("6m", "近6月", pd.DateOffset(months=6)),
    ("1y", "近1年", pd.DateOffset(years=1)),
    ("2y", "近2年", pd.DateOffset(years=2)),
    ("3y", "近3年", pd.DateOffset(years=3)),
    ("5y", "近5年", pd.DateOffset(years=5)),
)


def interval_metrics(
    series: pd.Series,
    config: MetricConfig | None = None,
) -> list[dict]:
    """Compute calendar-window return and risk metrics with availability flags."""
    config = config or MetricConfig()
    if series.empty:
        return []
    end = series.index.max()
    first = series.index.min()
    output = []
    for key, label, offset in INTERVAL_WINDOWS:
        start = (
            pd.Timestamp(year=end.year, month=1, day=1)
            if key == "ytd"
            else end - offset
        )
        available = first <= start + pd.Timedelta(days=7)
        if not available:
            output.append({
                "key": key,
                "label": label,
                "available": False,
                "reason": "产品历史不足",
                "window_start": str(start.date()),
                "window_end": str(end.date()),
            })
            continue
        window = series.loc[series.index >= start]
        if len(window) < 3:
            output.append({
                "key": key,
                "label": label,
                "available": False,
                "reason": "区间有效披露不足",
                "window_start": str(start.date()),
                "window_end": str(end.date()),
            })
            continue
        result = series_metrics(window, config=config)
        if result is None:
            output.append({
                "key": key,
                "label": label,
                "available": False,
                "reason": "区间指标不可计算",
                "window_start": str(start.date()),
                "window_end": str(end.date()),
            })
            continue
        output.append({
            "key": key,
            "label": label,
            "available": True,
            "window_start": result["start_date"],
            "window_end": result["end_date"],
            "period_return": result["total_return"],
            "annual_return": result["annual_return"],
            "annual_arithmetic_return": result["annual_arithmetic_return"],
            "annual_vol": result["annual_vol"],
            "sharpe": result["sharpe"],
            "sharpe_cagr_legacy": result["sharpe_cagr_legacy"],
            "sortino": result["sortino"],
            "calmar": result["calmar"],
            "max_drawdown": result["max_drawdown"],
            "es95_loss": result["es95_loss"],
            "es99_loss": result["es99_loss"],
            "var95_loss": result["var95_loss"],
            "positive_rate": result["positive_rate"],
            "worst_4w": result["worst_4w"],
            "observations": result["analysis_obs"],
            "cagr_ex_best_1": result["cagr_ex_best_1"],
            "cagr_ex_best_4": result["cagr_ex_best_4"],
            "cagr_ex_best_8": result["cagr_ex_best_8"],
            "concentration_flag": result["concentration_flag"],
            "data_quality_grade": result["data_quality_grade"],
            "data_quality_reasons": result["data_quality_reasons"],
            "frequency_class": result["frequency_class"],
            "warnings": result["warnings"],
        })

    inception = series_metrics(series, config=config)
    if inception is not None:
        output.append({
            "key": "inception",
            "label": "成立以来",
            "available": True,
            "window_start": inception["start_date"],
            "window_end": inception["end_date"],
            "period_return": inception["total_return"],
            "annual_return": inception["annual_return"],
            "annual_arithmetic_return": inception["annual_arithmetic_return"],
            "annual_vol": inception["annual_vol"],
            "sharpe": inception["sharpe"],
            "sharpe_cagr_legacy": inception["sharpe_cagr_legacy"],
            "sortino": inception["sortino"],
            "calmar": inception["calmar"],
            "max_drawdown": inception["max_drawdown"],
            "es95_loss": inception["es95_loss"],
            "es99_loss": inception["es99_loss"],
            "var95_loss": inception["var95_loss"],
            "positive_rate": inception["positive_rate"],
            "worst_4w": inception["worst_4w"],
            "observations": inception["analysis_obs"],
            "cagr_ex_best_1": inception["cagr_ex_best_1"],
            "cagr_ex_best_4": inception["cagr_ex_best_4"],
            "cagr_ex_best_8": inception["cagr_ex_best_8"],
            "concentration_flag": inception["concentration_flag"],
            "data_quality_grade": inception["data_quality_grade"],
            "data_quality_reasons": inception["data_quality_reasons"],
            "frequency_class": inception["frequency_class"],
            "warnings": inception["warnings"],
        })
    return output


def calendar_return_matrix(series: pd.Series) -> dict:
    """Calculate annual and January-December returns without filling gaps."""
    if series.empty:
        return {"current_year": None, "years": []}
    series = series.sort_index()
    monthly = series.resample("ME").last().dropna()
    if monthly.empty:
        return {"current_year": None, "years": []}
    first_date = series.index[0]
    last_date = series.index[-1]
    month_ends = {
        (period.year, period.month): period for period in monthly.index
    }
    monthly_returns: dict[tuple[int, int], float | None] = {}
    first_observed_month = (first_date.year, first_date.month)
    previous_key = None
    for key, period in sorted(month_ends.items()):
        current_value = float(monthly.loc[period])
        if previous_key is not None:
            if previous_key in month_ends:
                base = float(monthly.loc[month_ends[previous_key]])
                monthly_returns[key] = current_value / base - 1.0
            else:
                monthly_returns[key] = None
        elif key == first_observed_month:
            first_value = float(series.iloc[0])
            monthly_returns[key] = (
                current_value / first_value - 1.0
                if first_value > 0 else None
            )
        else:
            monthly_returns[key] = None
        previous_key = key

    years = []
    for year in sorted({period.year for period in monthly.index}, reverse=True):
        month_rows = []
        for month in range(1, 13):
            key = (year, month)
            period = month_ends.get(key)
            has_data = period is not None
            partial = (
                (year == first_date.year and month == first_date.month
                 and first_date.day > 1)
                or (year == last_date.year and month == last_date.month
                    and last_date < period + pd.offsets.MonthEnd(0))
            )
            month_rows.append({
                "month": month,
                "return": monthly_returns.get((year, month)) if has_data else None,
                "available": has_data,
                "partial": bool(has_data and partial),
            })

        year_series = series.loc[str(year)]
        annual_return = None
        if not year_series.empty:
            previous_december_key = (year - 1, 12)
            if previous_december_key in month_ends:
                base = float(monthly.loc[month_ends[previous_december_key]])
            else:
                base = float(year_series.iloc[0])
            if base > 0:
                annual_return = float(year_series.iloc[-1]) / base - 1.0
        years.append({
            "year": year,
            "label": f"{year}（今年）" if year == last_date.year else str(year),
            "annual_return": annual_return,
            "partial": bool(
                (
                    year == first_date.year
                    and not (first_date.month == 1 and first_date.day == 1)
                )
                or (
                    year == last_date.year
                    and not (
                        last_date.month == 12
                        and last_date.day == 31
                    )
                )
            ),
            "months": month_rows,
        })
    return {
        "current_year": int(last_date.year),
        "sample_start": str(first_date.date()),
        "sample_end": str(last_date.date()),
        "years": years,
    }


def portfolio_return_tables(
    portfolio_returns: pd.Series,
    config: MetricConfig | None = None,
) -> tuple[list[dict], dict]:
    """Build interval and calendar return tables from portfolio returns."""
    if portfolio_returns.empty:
        return [], {"current_year": None, "years": []}
    config = config or MetricConfig()
    portfolio_nav = pd.Series(
        np.concatenate(([1.0], np.cumprod(1 + portfolio_returns.to_numpy()))),
        index=pd.DatetimeIndex(
            [
                portfolio_returns.index[0] - pd.Timedelta(days=1),
                *portfolio_returns.index,
            ]
        ),
    )
    intervals = interval_metrics(portfolio_nav, config=config)
    calendar_returns = calendar_return_matrix(portfolio_nav)
    current_year = calendar_returns.get("current_year")
    current_year_row = next(
        (
            item
            for item in calendar_returns.get("years", [])
            if item.get("year") == current_year
        ),
        None,
    )
    current_year_return = (
        current_year_row.get("annual_return") if current_year_row else None
    )
    if current_year_return is not None:
        for item in intervals:
            if item.get("key") == "ytd":
                # Calendar YTD includes the first disclosed return in January;
                # the interval window otherwise starts at that period's end NAV.
                item["period_return"] = float(current_year_return)
    return intervals, calendar_returns


METRICS_SCHEMA = """
CREATE TABLE IF NOT EXISTS product_metrics(
  canonical_id TEXT PRIMARY KEY,
  display_name TEXT,
  strategy TEXT,
  company TEXT,
  manager TEXT,
  primary_source TEXT,
  primary_quality TEXT,
  nav_count INTEGER,
  weekly_obs INTEGER,
  analysis_obs INTEGER,
  start_date TEXT,
  end_date TEXT,
  years REAL,
  total_return REAL,
  annual_return REAL,
  annual_arithmetic_return REAL,
  annual_vol REAL,
  sharpe REAL,
  sharpe_cagr_legacy REAL,
  downside_vol REAL,
  sortino REAL,
  calmar REAL,
  max_drawdown REAL,
  peak_date TEXT,
  trough_date TEXT,
  mdd_recovery_date TEXT,
  mdd_duration_weeks REAL,
  mdd_recovery_weeks REAL,
  is_unrecovered INTEGER,
  skew REAL,
  excess_kurtosis REAL,
  var95_loss REAL,
  var99_loss REAL,
  es95 REAL,
  es99 REAL,
  es95_loss REAL,
  es99_loss REAL,
  tail_count95 INTEGER,
  tail_count99 INTEGER,
  quantile_method TEXT,
  positive_rate REAL,
  median_gap_days REAL,
  frequency_class TEXT,
  annualization_factor REAL,
  autocorr1 REAL,
  zero_return_rate REAL,
  worst_4w REAL,
  worst_12w REAL,
  worst_26w REAL,
  best_1w_share REAL,
  best_4w_share REAL,
  best_8w_share REAL,
  cagr_ex_best_1 REAL,
  cagr_ex_best_4 REAL,
  cagr_ex_best_8 REAL,
  concentration_flag INTEGER,
  max_gap_days REAL,
  gap_p95_days REAL,
  long_gap_rate REAL,
  data_quality_grade TEXT,
  data_quality_reasons_json TEXT,
  volatility_autocorr REAL,
  volatility_regime_ratio REAL,
  rolling_vol_13w REAL,
  rolling_vol_52w REAL,
  rolling_sharpe_26w REAL,
  rolling_sharpe_52w REAL,
  cagr_12w REAL,
  cagr_26w REAL,
  cagr_52w REAL,
  cagr_156w REAL,
  smoothing_flag INTEGER,
  metric_version TEXT,
  sample_policy TEXT,
  warnings_json TEXT,
  computed_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS market_proxy(
  trade_date TEXT PRIMARY KEY,
  proxy_return REAL NOT NULL,
  n_products INTEGER NOT NULL,
  regime TEXT NOT NULL
);

"""


def compute_metrics() -> None:
    started = time.time()
    conn = connect(readonly=False)
    conn.executescript(METRICS_SCHEMA)
    ensure_schema(conn)
    config = MetricConfig()
    started_at = datetime_now()
    run_cursor = conn.execute(
        """
        INSERT INTO metric_runs(
          metric_version,config_json,status,data_snapshot_id,started_at
        ) VALUES(?,?,?,?,?)
        """,
        (config.metric_version, json.dumps(asdict(config), ensure_ascii=False),
         "running", None, started_at),
    )
    run_id = int(run_cursor.lastrowid)
    conn.commit()
    swapped = False
    try:
        snapshot = conn.execute(
            """
            SELECT COUNT(*),MAX(nav_date),MIN(nav_date)
            FROM nav_history
            """
        ).fetchone()
        snapshot_id = (
            f"nav:{snapshot[0]}:{snapshot[1]}:{snapshot[2]}:v{config.metric_version}"
        )
        conn.execute(
            "UPDATE metric_runs SET data_snapshot_id=? WHERE run_id=?",
            (snapshot_id, run_id),
        )
        conn.commit()

        stage_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='product_metrics'"
        ).fetchone()[0]
        for prefix in ('CREATE TABLE product_metrics', 'CREATE TABLE "product_metrics"'):
            if stage_sql.startswith(prefix):
                stage_sql = 'CREATE TABLE product_metrics_stage' + stage_sql[len(prefix):]
                break
        conn.execute("DROP TABLE IF EXISTS product_metrics_stage")
        conn.execute(stage_sql)
        proxy_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='market_proxy'"
        ).fetchone()[0]
        for prefix in ('CREATE TABLE market_proxy', 'CREATE TABLE "market_proxy"'):
            if proxy_sql.startswith(prefix):
                proxy_sql = 'CREATE TABLE market_proxy_stage' + proxy_sql[len(prefix):]
                break
        conn.execute("DROP TABLE IF EXISTS market_proxy_stage")
        conn.execute(proxy_sql)

        products = {
            row["canonical_id"]: dict(row)
            for row in conn.execute(
                """
                SELECT canonical_id,display_name,strategy,company,manager,
                       primary_source,primary_quality
                FROM products
                WHERE nav_count>=3 AND primary_source IS NOT NULL
                """
            )
        }
        print(f"计算 {len(products):,} 只产品指标", flush=True)
        rows = conn.execute(
            """
            SELECT p.canonical_id,n.nav_date,n.adj_nav
            FROM products p
            JOIN nav_history n
              ON n.source=p.primary_source AND n.source_id=p.primary_source_id
            WHERE p.primary_source IS NOT NULL
            ORDER BY p.canonical_id,n.nav_date
            """
        )
        current_id = None
        buffer: list[tuple] = []
        weekly_map: dict[str, pd.Series] = {}
        metric_records: list[dict] = []
        processed = 0

        def flush() -> None:
            if current_id is None:
                return
            series = _series_from_rows(buffer)
            result = series_metrics(series, config=config)
            if result is None:
                return
            weekly = result.pop("weekly_series")
            weekly.name = current_id
            weekly_map[current_id] = weekly
            info = products.get(current_id, {})
            record = {
                "canonical_id": current_id,
                "display_name": info.get("display_name"),
                "strategy": info.get("strategy"),
                "company": info.get("company"),
                "manager": info.get("manager"),
                "primary_source": info.get("primary_source"),
                "primary_quality": info.get("primary_quality"),
                **{
                    key: value
                    for key, value in result.items()
                    if key not in ("warnings", "data_quality_reasons")
                },
                "warnings_json": json.dumps(
                    result.get("warnings", []), ensure_ascii=False
                ),
                "data_quality_reasons_json": json.dumps(
                    result.get("data_quality_reasons", []), ensure_ascii=False
                ),
                "computed_at": datetime_now(),
            }
            metric_records.append(record)

        for row in rows:
            canonical_id = row["canonical_id"]
            if current_id is None:
                current_id = canonical_id
            if canonical_id != current_id:
                flush()
                processed += 1
                if processed % 500 == 0:
                    print(f"  指标 {processed:,}/{len(products):,}", flush=True)
                current_id = canonical_id
                buffer = []
            buffer.append((row["nav_date"], row["adj_nav"]))
        if current_id is not None:
            flush()

        if metric_records:
            columns = list(metric_records[0])
            placeholders = ",".join("?" for _ in columns)
            conn.executemany(
                f"""
                INSERT INTO product_metrics_stage({",".join(columns)})
                VALUES({placeholders})
                """,
                [tuple(record.get(column) for column in columns) for record in metric_records],
            )

        print("构建产品池横截面压力代理", flush=True)
        wide = pd.concat(
            weekly_map.values(), axis=1, keys=weekly_map.keys(), sort=True
        ).sort_index()
        counts = wide.notna().sum(axis=1)
        valid = wide.loc[counts >= max(20, int(len(wide.columns) * 0.05))]
        proxy = valid.mean(axis=1).dropna()
        market_rows = []
        if not proxy.empty:
            proxy_regime = trailing_stress_labels(proxy)
            for trade_date, item in proxy_regime.iterrows():
                market_rows.append((
                    str(trade_date.date()),
                    float(item["value"]),
                    int(counts.loc[trade_date]),
                    str(item["regime"]),
                ))
            conn.executemany(
                "INSERT INTO market_proxy_stage VALUES(?,?,?,?)", market_rows
            )

        conn.commit()
        independent_regime = refresh_independent_market_regimes(
            conn,
            series_id=INDEPENDENT_STRESS_SERIES,
            metric_version=config.metric_version,
            method=INDEPENDENT_STRESS_METHOD,
        )
        print(
            "独立市场压力状态: "
            f"{independent_regime.get('rows', 0):,} 周，"
            f"压力 {independent_regime.get('stress_rows', 0):,} 周",
            flush=True,
        )
        conn.execute("BEGIN IMMEDIATE")
        for index_name in (
            "idx_metrics_sharpe", "idx_metrics_strategy", "idx_metrics_end_date"
        ):
            conn.execute(f"DROP INDEX IF EXISTS {index_name}")
        conn.execute("DROP TABLE IF EXISTS product_metrics_previous")
        conn.execute(
            "ALTER TABLE product_metrics RENAME TO product_metrics_previous"
        )
        conn.execute(
            "ALTER TABLE product_metrics_stage RENAME TO product_metrics"
        )
        conn.execute("DROP TABLE IF EXISTS market_proxy_previous")
        conn.execute("ALTER TABLE market_proxy RENAME TO market_proxy_previous")
        conn.execute("ALTER TABLE market_proxy_stage RENAME TO market_proxy")
        conn.execute(
            "CREATE INDEX idx_metrics_sharpe ON product_metrics(sharpe)"
        )
        conn.execute(
            "CREATE INDEX idx_metrics_strategy ON product_metrics(strategy)"
        )
        conn.execute(
            "CREATE INDEX idx_metrics_end_date ON product_metrics(end_date)"
        )
        conn.execute("DROP TABLE IF EXISTS product_metrics_v2")
        conn.execute(
            "CREATE TABLE product_metrics_v2 AS SELECT * FROM product_metrics"
        )
        conn.execute(
            "DELETE FROM market_regimes WHERE method='product_pool_cross_section_q20'"
        )
        conn.executemany(
            """
            INSERT OR REPLACE INTO market_regimes(
              trade_date,method,regime,is_proxy,source_series,metric_version,
              details_json
            ) VALUES(?,?,?,?,?,?,?)
            """,
            [
                (
                    row[0], "product_pool_cross_section_q20", row[3], 1,
                    "market_proxy", config.metric_version,
                    json.dumps({"n_products": row[2]}, ensure_ascii=False),
                )
                for row in market_rows
            ],
        )
        conn.execute(
            """
            UPDATE metric_runs SET status='success',finished_at=?,products=?,
              observations=?,message=? WHERE run_id=?
            """,
            (
                datetime_now(), len(metric_records),
                int(snapshot[0]), "Atomic V1.1 metric rebuild", run_id,
            ),
        )
        conn.commit()
        swapped = True
        analyzable = conn.execute(
            "SELECT COUNT(*) FROM product_metrics"
        ).fetchone()[0]
        print(f"完成: {analyzable:,} 只有效指标，耗时 {time.time()-started:.1f}s")
    except Exception as exc:
        conn.rollback()
        if not swapped:
            conn.execute("DROP TABLE IF EXISTS product_metrics_stage")
            conn.execute("DROP TABLE IF EXISTS market_proxy_stage")
        conn.execute(
            """
            UPDATE metric_runs SET status='failed',finished_at=?,message=?
            WHERE run_id=?
            """,
            (datetime_now(), str(exc)[:1000], run_id),
        )
        conn.commit()
        raise
    finally:
        conn.close()


def primary_weekly_returns(
    ids: list[str],
    as_of_date: object = None,
    availability_policy: object = None,
) -> pd.DataFrame:
    if not ids:
        return pd.DataFrame()
    policy = normalize_policy(availability_policy)
    cutoff = normalize_as_of_date(as_of_date)
    conn = connect()
    if _table_exists(conn, "instrument_catalog"):
        conn.close()
        from .unified_universe import load_weekly_returns

        unified = load_weekly_returns(
            ids,
            as_of_date=cutoff,
            availability_policy=policy,
        )
        if not unified.empty:
            return unified
        conn = connect()
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT p.canonical_id,n.nav_date,n.adj_nav
        FROM products p
        JOIN nav_history n
          ON n.source=p.primary_source AND n.source_id=p.primary_source_id
        WHERE p.canonical_id IN ({placeholders})
        ORDER BY p.canonical_id,n.nav_date
        """,
        ids,
    )
    grouped: dict[str, list[tuple]] = {}
    for row in rows:
        grouped.setdefault(row["canonical_id"], []).append(
            (row["nav_date"], row["adj_nav"])
        )
    conn.close()
    series = {}
    for canonical_id, values in grouped.items():
        if cutoff is None:
            returns = weekly_returns(_series_from_rows(values))
        else:
            observations = private_nav_observations(
                [value[0] for value in values],
                [value[1] for value in values],
                policy,
            )
            returns, _ = weekly_return_frame(
                observations,
                as_of_date=cutoff,
            )
        if len(returns) >= 8:
            series[canonical_id] = returns
    return pd.concat(series.values(), axis=1, keys=series.keys()) if series else pd.DataFrame()


def _metric_payload(
    values: np.ndarray,
    risk_free_rate: float,
    config: MetricConfig | None = None,
) -> dict:
    config = config or MetricConfig(risk_free_rate=risk_free_rate)
    values = values[np.isfinite(values)]
    if len(values) < 4:
        return {}
    wealth = np.cumprod(1 + values)
    years = len(values) / WEEKS
    cagr = float(wealth[-1] ** (1 / years) - 1) if wealth[-1] > 0 else None
    arithmetic = float(np.mean(values) * WEEKS)
    vol = float(np.std(values, ddof=1) * np.sqrt(WEEKS))
    running = np.maximum.accumulate(wealth)
    drawdown = wealth / running - 1
    mdd = float(np.min(drawdown))
    tail95 = _tail_statistics(values, 0.05, config.quantile_method)
    tail99 = _tail_statistics(values, 0.01, config.quantile_method)
    series = pd.Series(values)
    return {
        "annual_return": cagr,
        "annual_arithmetic_return": arithmetic,
        "annual_vol": vol,
        "sharpe": (
            (arithmetic - config.risk_free_rate) / vol if vol > 0 else None
        ),
        "sharpe_cagr_legacy": (
            (cagr - config.risk_free_rate) / vol
            if vol > 0 and cagr is not None
            else None
        ),
        "max_drawdown": mdd,
        "var95_loss": tail95["var_loss"],
        "var99_loss": tail99["var_loss"],
        "es95": tail95["es_return"],
        "es99": tail99["es_return"],
        "es95_loss": tail95["es_loss"],
        "es99_loss": tail99["es_loss"],
        "tail_count95": tail95["tail_count"],
        "tail_count99": tail99["tail_count"],
        "positive_rate": float(np.mean(values > 0)),
        "worst_4w": _worst_window_return(series, 4),
        "worst_12w": _worst_window_return(series, 12),
        "worst_26w": _worst_window_return(series, 26),
    }


def _risk_contributions(cov: np.ndarray, weights: np.ndarray) -> np.ndarray:
    variance = float(weights @ cov @ weights)
    if variance <= 0:
        return np.zeros_like(weights)
    contributions = weights * (cov @ weights) / variance
    return contributions


def validate_weights(
    weights: np.ndarray | list[float],
    count: int | None = None,
    upper: float | None = None,
    lower: float = 0.0,
    require_full_investment: bool = True,
    tolerance: float = 1e-8,
) -> np.ndarray:
    array = np.asarray(weights, dtype=float)
    expected = count if count is not None else len(array)
    if array.ndim != 1 or len(array) != expected:
        raise ValueError(f"权重长度必须为 {expected}")
    if not np.all(np.isfinite(array)):
        raise ValueError("权重必须全部为有限数值")
    if np.any(array < lower - tolerance):
        raise ValueError(f"权重不得低于 {lower}")
    if upper is not None and np.any(array > upper + tolerance):
        raise ValueError(f"权重不得超过单品上限 {upper}")
    total = float(array.sum())
    if require_full_investment and not math.isclose(
        total, 1.0, rel_tol=0, abs_tol=tolerance
    ):
        raise ValueError("权重之和必须为 1")
    return array


def project_capped_simplex(
    values: np.ndarray,
    upper: float,
    lower: float = 0.0,
) -> np.ndarray:
    """Euclidean projection onto {sum(w)=1, lower<=w<=upper}."""
    values = np.asarray(values, dtype=float)
    count = len(values)
    if not np.all(np.isfinite(values)):
        values = np.nan_to_num(values, nan=0.0, posinf=0.0, neginf=0.0)
    if upper * count < 1 - 1e-12:
        raise ValueError("单品上限与产品数量不相容")
    if lower * count > 1 + 1e-12 or lower < 0:
        raise ValueError("权重下限不相容")
    low = float(np.min(values - upper))
    high = float(np.max(values - lower))
    for _ in range(100):
        midpoint = (low + high) / 2
        projected = np.clip(values - midpoint, lower, upper)
        if projected.sum() > 1:
            low = midpoint
        else:
            high = midpoint
    weights = np.clip(values - (low + high) / 2, lower, upper)
    weights += (1 - weights.sum()) / count
    weights = np.clip(weights, lower, upper)
    if abs(weights.sum() - 1) > 1e-9:
        weights[np.argmax(weights)] += 1 - weights.sum()
    return validate_weights(weights, count=count, upper=upper, lower=lower)


def inverse_volatility_weights(returns: pd.DataFrame) -> np.ndarray:
    vol = returns.std(ddof=1).to_numpy()
    inv = np.divide(1.0, vol, out=np.zeros_like(vol), where=vol > 0)
    return inv / inv.sum() if inv.sum() else np.repeat(1 / len(vol), len(vol))


def risk_parity_weights_with_status(
    returns: pd.DataFrame,
    max_weight: float = 0.4,
    tolerance: float = 1e-6,
) -> tuple[np.ndarray, bool, int, float]:
    cov = returns.cov().to_numpy() * WEEKS
    count = cov.shape[0]
    if max_weight * count < 1:
        raise ValueError("单产品权重上限过低，无法满足满仓约束")
    weights = project_capped_simplex(inverse_volatility_weights(returns), max_weight)
    target = 1 / count
    converged = False
    error = float("inf")
    iteration = 0
    for _ in range(500):
        iteration = _ + 1
        contributions = _risk_contributions(cov, weights)
        ratios = np.divide(
            target, contributions, out=np.ones_like(weights), where=contributions > 1e-12
        )
        updated = weights * np.sqrt(ratios)
        weights = project_capped_simplex(updated, max_weight)
        error = float(np.max(np.abs(_risk_contributions(cov, weights) - target)))
        if error < tolerance:
            converged = True
            break
    return weights, converged, iteration, error


def risk_parity_weights(returns: pd.DataFrame, max_weight: float = 0.4) -> np.ndarray:
    weights, _, _, _ = risk_parity_weights_with_status(
        returns, max_weight=max_weight
    )
    return weights


def _pair_matrices(
    returns: pd.DataFrame,
    market: pd.DataFrame,
    independent_stress_dates: set[str] | None = None,
) -> dict[str, pd.DataFrame]:
    corr = returns.corr(min_periods=12)
    recent = returns.tail(60).corr(min_periods=12)
    market_stress = set(
        market.loc[market["regime"] == "stress", "trade_date"].astype(str)
    )
    stress_frame = returns.copy()
    stress_frame.index = stress_frame.index.strftime("%Y-%m-%d")
    stress_frame = stress_frame.loc[
        stress_frame.index.intersection(sorted(market_stress))
    ]
    crisis = (
        stress_frame.corr(min_periods=6)
        if len(stress_frame) >= 6
        else pd.DataFrame(np.nan, index=corr.index, columns=corr.columns)
    )
    independent_dates = independent_stress_dates or set()
    independent_stress_frame = returns.copy()
    independent_stress_frame.index = independent_stress_frame.index.strftime(
        "%Y-%m-%d"
    )
    independent_stress_frame = independent_stress_frame.loc[
        independent_stress_frame.index.intersection(sorted(independent_dates))
    ]
    independent_crisis = (
        independent_stress_frame.corr(min_periods=6)
        if len(independent_stress_frame) >= 6
        else pd.DataFrame(np.nan, index=corr.index, columns=corr.columns)
    )
    columns = returns.columns
    joint_tail = pd.DataFrame(np.nan, index=columns, columns=columns, dtype=float)
    conditional_tail = pd.DataFrame(
        np.nan, index=columns, columns=columns, dtype=float
    )
    tail_lift = pd.DataFrame(np.nan, index=columns, columns=columns, dtype=float)
    tail_samples = pd.DataFrame(
        0, index=columns, columns=columns, dtype=int
    )
    for i, left in enumerate(columns):
        for j, right in enumerate(columns):
            if left == right:
                joint_tail.loc[left, right] = 1.0
                conditional_tail.loc[left, right] = 1.0
                tail_lift.loc[left, right] = 1.0
                tail_samples.loc[left, right] = int(returns[left].notna().sum())
                continue
            pair = returns[[left, right]].dropna()
            if len(pair) < 12:
                continue
            qa = pair[left].quantile(0.05)
            qb = pair[right].quantile(0.05)
            a_tail = pair[left] <= qa
            b_tail = pair[right] <= qb
            joint = float((a_tail & b_tail).mean())
            p_a = float(a_tail.mean())
            p_b = float(b_tail.mean())
            conditional = (
                float((a_tail & b_tail).sum() / a_tail.sum())
                if a_tail.any()
                else None
            )
            joint_tail.loc[left, right] = joint
            conditional_tail.loc[left, right] = conditional
            tail_lift.loc[left, right] = (
                conditional / p_b
                if conditional is not None and p_b > 0
                else None
            )
            tail_samples.loc[left, right] = int(len(pair))
    return {
        "full": corr,
        "recent_60w": recent,
        "crisis_proxy": crisis,
        "market_stress": independent_crisis,
        "tail_joint": joint_tail,
        "tail_conditional": conditional_tail,
        "tail_lift": tail_lift,
        "tail_samples": tail_samples,
    }


def _matrix_payload(frame: pd.DataFrame) -> dict:
    cleaned = frame.astype(object).where(pd.notna(frame), None)
    return cleaned.to_dict()


def _market_exposure(
    returns: pd.DataFrame,
    market_returns: pd.DataFrame,
    stress_dates: set[str],
) -> dict[str, dict]:
    output: dict[str, dict] = {}
    if market_returns.empty:
        return output
    market_returns = market_returns.copy()
    market_returns.index = market_returns.index.strftime("%Y-%m-%d")
    for product_id in returns.columns:
        product = returns[product_id]
        product.index = product.index.strftime("%Y-%m-%d")
        output[product_id] = {}
        for series_id in market_returns.columns:
            pair = pd.concat(
                [
                    product.rename("product"),
                    market_returns[series_id].rename("market"),
                ],
                axis=1,
            ).dropna()
            full_corr = (
                _safe_number(pair["product"].corr(pair["market"]))
                if len(pair) >= 12
                else None
            )
            stressed = pair.loc[pair.index.intersection(sorted(stress_dates))]
            stress_corr = (
                _safe_number(stressed["product"].corr(stressed["market"]))
                if len(stressed) >= 6
                else None
            )
            normal = pair.loc[~pair.index.isin(sorted(stress_dates))]
            normal_corr = (
                _safe_number(normal["product"].corr(normal["market"]))
                if len(normal) >= 6
                else None
            )
            current_52 = pair.tail(52)
            prior_52 = pair.iloc[max(0, len(pair) - 104):max(0, len(pair) - 52)]
            current_corr_52 = (
                _safe_number(current_52["product"].corr(current_52["market"]))
                if len(current_52) >= 6
                else None
            )
            prior_corr_52 = (
                _safe_number(prior_52["product"].corr(prior_52["market"]))
                if len(prior_52) >= 6
                else None
            )
            delta_52 = (
                current_corr_52 - prior_corr_52
                if current_corr_52 is not None and prior_corr_52 is not None
                else None
            )
            output[product_id][series_id] = {
                "full_corr": full_corr,
                "stress_corr": stress_corr,
                "current_52w": current_corr_52,
                "prior_52w": prior_corr_52,
                "delta_52w": delta_52,
                "stress_minus_normal": (
                    stress_corr - normal_corr
                    if stress_corr is not None and normal_corr is not None
                    else None
                ),
                "change_flag": int(
                    delta_52 is not None and abs(delta_52) >= 0.25
                ),
                "observations": int(len(pair)),
                "stress_observations": int(len(stressed)),
            }
    return output


def _volatility_group(value: object) -> str:
    number = _safe_number(value)
    if number is None or number < 0:
        return "pending"
    if number <= 0.08:
        return "low"
    if number <= 0.15:
        return "mid"
    if number <= 0.25:
        return "high"
    return "out_of_range"


def _group_analysis(
    ids: list[str],
    weights: np.ndarray,
    contributions: np.ndarray,
    product_returns: pd.DataFrame,
) -> dict:
    conn = connect()
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"""
            SELECT canonical_id,annual_vol FROM product_metrics
            WHERE canonical_id IN ({placeholders})
            """,
            ids,
        ).fetchall()
    finally:
        conn.close()
    volatility = {
        row["canonical_id"]: row["annual_vol"] for row in rows
    }
    group_map = {
        canonical_id: _volatility_group(volatility.get(canonical_id))
        for canonical_id in ids
    }
    annualized_mean = product_returns.mean() * WEEKS
    groups: dict[str, dict] = {}
    for index, canonical_id in enumerate(ids):
        group_type = group_map[canonical_id]
        item = groups.setdefault(group_type, {
            "weight": 0.0,
            "risk_contribution": 0.0,
            "arithmetic_return_contribution": 0.0,
            "product_count": 0,
        })
        item["weight"] += float(weights[index])
        item["risk_contribution"] += float(contributions[index])
        item["arithmetic_return_contribution"] += float(
            weights[index] * annualized_mean[canonical_id]
        )
        item["product_count"] += 1
    return {
        "by_product": group_map,
        "by_group": groups,
    }


def _return_contributions(
    returns: pd.DataFrame,
    weights: np.ndarray,
    stress_dates: set[str],
) -> dict:
    """Arithmetic return decomposition in the exact aligned sample."""
    weighted = returns.mul(weights, axis=1)
    annualized = weighted.mean(axis=0) * WEEKS
    portfolio_annual = float(weighted.sum(axis=1).mean() * WEEKS)
    cumulative = weighted.sum(axis=0)
    date_strings = returns.index.strftime("%Y-%m-%d")
    stressed = weighted.loc[date_strings.isin(stress_dates)]
    stress_mean = (
        stressed.mean(axis=0) * WEEKS
        if len(stressed) else pd.Series(np.nan, index=returns.columns)
    )
    by_product = {}
    for symbol in returns.columns:
        value = _safe_number(annualized[symbol])
        by_product[symbol] = {
            "annualized_arithmetic_contribution": value,
            "share_of_portfolio_arithmetic_return": (
                _safe_number(value / portfolio_annual)
                if value is not None and abs(portfolio_annual) > 1e-12
                else None
            ),
            "cumulative_arithmetic_contribution": _safe_number(
                cumulative[symbol]
            ),
            "stress_annualized_contribution": _safe_number(
                stress_mean[symbol]
            ),
        }
    return {
        "portfolio_annual_arithmetic_return": _safe_number(portfolio_annual),
        "method": "加权算术收益分解；各产品年化贡献之和等于组合年化算术收益",
        "stress_observations": int(len(stressed)),
        "by_product": by_product,
    }


def analyze_portfolio(
    ids: list[str],
    weights: list[float] | None = None,
    risk_free_rate: float = 0.0,
    correlation_shock: float = 0.35,
    missing_policy: str = "strict",
) -> dict:
    if missing_policy != "strict":
        raise ValueError("V1.1 P0 仅支持 strict 共同样本模式")
    config = MetricConfig(
        risk_free_rate=risk_free_rate,
        missing_policy=missing_policy,
    )
    returns = primary_weekly_returns(ids)
    if returns.empty:
        raise ValueError("所选产品没有足够的周频共同历史")
    available = list(returns.columns)
    if weights:
        if len(weights) != len(ids):
            raise ValueError("权重数量必须与产品数量一致")
        weight_map = dict(zip(ids, weights))
        weights_array = np.array(
            [weight_map.get(key, 0.0) for key in available], dtype=float
        )
        weights_array = validate_weights(weights_array, count=len(available))
    else:
        weights_array = np.repeat(1 / len(available), len(available))
    aligned = returns[available].dropna(how="any")
    if len(aligned) < 12:
        raise ValueError("所选产品共同历史不足 12 周")
    portfolio_returns = aligned.to_numpy() @ weights_array
    metrics = _metric_payload(portfolio_returns, risk_free_rate, config)
    portfolio_intervals, portfolio_calendar = portfolio_return_tables(
        pd.Series(portfolio_returns, index=aligned.index),
        config=config,
    )
    cov = aligned.cov().to_numpy() * WEEKS
    contributions = _risk_contributions(cov, weights_array)
    effective_n = (
        float(1 / np.sum(np.square(weights_array)))
        if np.sum(np.square(weights_array)) > 0
        else None
    )
    effective_risk_n = (
        float(1 / np.sum(np.square(contributions)))
        if np.sum(np.square(contributions)) > 0
        else None
    )
    volatility = np.sqrt(np.maximum(np.diag(cov), 1e-20))
    identity_corr = np.ones((len(available), len(available)))
    stressed_cov = (1 - correlation_shock) * cov + correlation_shock * (
        np.outer(volatility, volatility) * identity_corr
    )
    stressed_vol = float(np.sqrt(weights_array @ stressed_cov @ weights_array))
    wealth = np.cumprod(1 + portfolio_returns)
    running = np.maximum.accumulate(wealth)
    drawdown = wealth / running - 1
    stride = max(1, len(aligned) // 180)
    sample_indices = list(range(0, len(aligned), stride))
    if sample_indices and sample_indices[-1] != len(aligned) - 1:
        sample_indices.append(len(aligned) - 1)
    curve = [
        {
            "date": aligned.index[index].strftime("%Y-%m-%d"),
            "wealth": float(wealth[index]),
            "drawdown": float(drawdown[index]),
        }
        for index in sample_indices
    ]
    holding_curves: dict[str, dict] = {}
    for column in available:
        holding_wealth = np.cumprod(
            1 + aligned[column].to_numpy(dtype=float)
        )
        holding_curves[column] = {
            "id": column,
            "weight": float(
                weights_array[available.index(column)]
            ),
            "start_date": aligned.index[0].strftime("%Y-%m-%d"),
            "end_date": aligned.index[-1].strftime("%Y-%m-%d"),
            "observations": int(len(aligned)),
            "total_return": float(holding_wealth[-1] - 1),
            "curve": [
                {
                    "date": aligned.index[index].strftime("%Y-%m-%d"),
                    "wealth": float(holding_wealth[index]),
                }
                for index in sample_indices
            ],
        }
    rolling4 = pd.Series(portfolio_returns, index=aligned.index).rolling(4).apply(
        lambda values: np.prod(1 + values) - 1, raw=True
    )
    rolling12 = pd.Series(portfolio_returns, index=aligned.index).rolling(12).apply(
        lambda values: np.prod(1 + values) - 1, raw=True
    )
    rolling26 = pd.Series(portfolio_returns, index=aligned.index).rolling(26).apply(
        lambda values: np.prod(1 + values) - 1, raw=True
    )
    market_conn = connect()
    try:
        market = pd.read_sql_query(
            "SELECT trade_date,proxy_return,n_products,regime FROM market_proxy",
            market_conn,
        )
        independent_regimes = pd.read_sql_query(
            """
            SELECT trade_date,regime,source_series
            FROM market_regimes
            WHERE method=? AND is_proxy=0
            ORDER BY trade_date
            """,
            market_conn,
            params=(INDEPENDENT_STRESS_METHOD,),
        )
        market_catalog = pd.read_sql_query(
            """
            SELECT series_id,code,name,market_role,return_type
            FROM market_series_catalog
            ORDER BY market_role,series_id
            """,
            market_conn,
        )
    finally:
        market_conn.close()
    independent_stress_dates = set(
        independent_regimes.loc[
            independent_regimes["regime"] == "stress", "trade_date"
        ].astype(str)
    )
    matrices = _pair_matrices(returns, market, independent_stress_dates)
    independent_market_returns = market_weekly_frame(
        OUT_DB,
        market_catalog["series_id"].tolist(),
    )
    correlation_diagnostics = pairwise_change_diagnostics(
        returns,
        independent_stress_dates,
    )
    market_exposure = _market_exposure(
        returns,
        independent_market_returns,
        independent_stress_dates,
    )
    coverage = {
        key: float(aligned[key].notna().sum() / max(returns[key].notna().sum(), 1))
        for key in available
    }

    conn = connect()
    placeholders = ",".join("?" for _ in available)
    try:
        if _table_exists(conn, "instrument_metric_snapshot"):
            meta_rows = conn.execute(
                f"""
                SELECT m.global_id AS canonical_id,m.display_name,m.strategy,
                       m.company,m.manager,m.asset_class,m.primary_source,
                       m.nav_count,m.years,m.annual_return,m.annual_vol,
                       m.metric_version,m.annual_arithmetic_return,m.sharpe,
                       m.sharpe_cagr_legacy,m.max_drawdown,m.es95,m.es99,
                       m.es95_loss,m.es99_loss,m.var95_loss,m.var99_loss,
                       m.skew,m.excess_kurtosis,m.median_gap_days,
                       m.frequency_class,m.autocorr1,m.zero_return_rate,
                       m.smoothing_flag,m.warnings_json
                FROM instrument_metric_snapshot m
                WHERE m.global_id IN ({placeholders})
                """,
                available,
            ).fetchall()
        else:
            meta_rows = []
        if not meta_rows:
            meta_rows = conn.execute(
                f"""
                SELECT m.canonical_id,m.display_name,m.strategy,m.company,m.manager,
                       'private' AS asset_class,
                       m.primary_source,m.nav_count,m.years,m.annual_return,
                       m.annual_vol,m.metric_version,m.annual_arithmetic_return,
                       m.sharpe,m.sharpe_cagr_legacy,m.max_drawdown,m.es95,m.es99,
                       m.es95_loss,m.es99_loss,m.var95_loss,m.var99_loss,
                       m.skew,m.excess_kurtosis,m.median_gap_days,
                       m.frequency_class,m.autocorr1,m.zero_return_rate,
                       m.smoothing_flag,m.warnings_json
                FROM product_metrics m
                WHERE m.canonical_id IN ({placeholders})
                """,
                available,
            ).fetchall()
    finally:
        conn.close()
    meta = {row["canonical_id"]: dict(row) for row in meta_rows}
    group_analysis = _group_analysis(
        available,
        weights_array,
        contributions,
        returns[available],
    )
    return_contributions = _return_contributions(
        aligned,
        weights_array,
        independent_stress_dates,
    )
    return {
        "api_version": "v2",
        "metric_version": config.metric_version,
        "as_of": aligned.index[-1].strftime("%Y-%m-%d"),
        "sample_start": aligned.index[0].strftime("%Y-%m-%d"),
        "sample_end": aligned.index[-1].strftime("%Y-%m-%d"),
        "observations": int(len(aligned)),
        "warnings": (
            [] if missing_policy == "strict"
            else ["非严格缺失处理模式"]
        ),
        "data_quality": {
            "missing_policy": missing_policy,
            "coverage_by_product": coverage,
            "market_proxy_type": "product_pool_cross_section_q20",
            "market_proxy_is_independent_index": False,
            "market_stress_method": INDEPENDENT_STRESS_METHOD,
            "market_stress_source_series": INDEPENDENT_STRESS_SERIES,
            "market_stress_is_independent_index": bool(
                independent_stress_dates
            ),
            "market_stress_observations": len(independent_stress_dates),
        },
        "market_exposure": market_exposure,
        "group_analysis": group_analysis,
        "return_contributions": return_contributions,
        "correlation_diagnostics": {
            "parameters": correlation_diagnostics["parameters"],
            "top_changes": correlation_diagnostics["top_changes"],
        },
        "market_catalog": market_catalog.to_dict(orient="records"),
        "ids": available,
        "weights": {
            key: float(weight)
            for key, weight in zip(available, weights_array)
        },
        "metrics": metrics,
        "intervals": portfolio_intervals,
        "calendar_returns": portfolio_calendar,
        "risk_contributions": {
            key: float(value)
            for key, value in zip(available, contributions)
        },
        "diversification": {
            "effective_n": effective_n,
            "effective_risk_n": effective_risk_n,
        },
        "weight_diagnostics": {
            "sum": float(weights_array.sum()),
            "min": float(weights_array.min()),
            "max": float(weights_array.max()),
        },
        "correlation": {
            "full": _matrix_payload(matrices["full"].round(4)),
            "recent_60w": _matrix_payload(matrices["recent_60w"].round(4)),
            "crisis": _matrix_payload(matrices["crisis_proxy"].round(4)),
            "crisis_proxy": _matrix_payload(matrices["crisis_proxy"].round(4)),
            "market_stress": _matrix_payload(
                matrices["market_stress"].round(4)
            ),
            "rolling_52w": _matrix_payload(
                correlation_diagnostics["current_52w"].round(4)
            ),
            "prior_52w": _matrix_payload(
                correlation_diagnostics["prior_52w"].round(4)
            ),
            "delta_52w": _matrix_payload(
                correlation_diagnostics["delta_52w"].round(4)
            ),
            "ewma_26w": _matrix_payload(
                correlation_diagnostics["ewma_26w"].round(4)
            ),
            "stress_gap": _matrix_payload(
                correlation_diagnostics["stress_minus_normal"].round(4)
            ),
            "max_rolling_change": _matrix_payload(
                correlation_diagnostics["max_rolling_26w_change"].round(4)
            ),
            "change_flag": _matrix_payload(
                correlation_diagnostics["change_flag"]
            ),
            "change_samples": _matrix_payload(
                correlation_diagnostics["samples"]
            ),
            "tail_coexceedance": _matrix_payload(matrices["tail_joint"].round(6)),
            "tail_joint": _matrix_payload(matrices["tail_joint"].round(6)),
            "tail_conditional": _matrix_payload(
                matrices["tail_conditional"].round(6)
            ),
            "tail_lift": _matrix_payload(matrices["tail_lift"].round(6)),
            "tail_samples": _matrix_payload(matrices["tail_samples"]),
        },
        "products": meta,
        "stress": {
            "worst_4w": float(rolling4.min()),
            "worst_12w": float(rolling12.min()),
            "worst_26w": (
                float(rolling26.min()) if rolling26.notna().any() else None
            ),
            "correlation_shock": correlation_shock,
            "stressed_annual_vol": stressed_vol,
            "market_regime_source": (
                INDEPENDENT_STRESS_METHOD
                if independent_stress_dates
                else "product_pool_cross_section_q20"
            ),
            "market_regime_is_independent_index": bool(
                independent_stress_dates
            ),
            "observations": int(len(aligned)),
            "start_date": aligned.index[0].strftime("%Y-%m-%d"),
            "end_date": aligned.index[-1].strftime("%Y-%m-%d"),
        },
        "curve": curve,
        "holding_curves": holding_curves,
    }


def optimize_portfolio(
    ids: list[str],
    risk_free_rate: float = 0.0,
    max_weight: float = 0.35,
    max_strategy_weight: float = 0.65,
    max_manager_weight: float = 0.45,
    max_source_weight: float = 0.80,
    max_asset_class_weight: float = 1.0,
    max_family_weight: float = 1.0,
    mdd_limit: float = 0.20,
    es95_limit: float = 0.08,
    es99_limit: float = 0.15,
    objective: str = "risk_constrained_growth",
    volatility_shock: float = 1.5,
    correlation_shock: float = 0.35,
    samples: int = 12000,
    random_seed: int = 42,
    returns_frame: pd.DataFrame | None = None,
) -> dict:
    if len(ids) < 2:
        raise ValueError("至少需要 2 只产品")
    if objective not in {
        "growth", "risk_constrained_growth", "survival"
    }:
        raise ValueError("不支持的优化目标")
    if not 0 <= max_weight <= 1:
        raise ValueError("单产品权重上限必须在 0 到 1 之间")
    if not 0 < max_asset_class_weight <= 1:
        raise ValueError("资产域权重上限必须在 0 到 1 之间")
    if not 0 < max_family_weight <= 1:
        raise ValueError("基金家族权重上限必须在 0 到 1 之间")
    if mdd_limit <= 0 or es95_limit <= 0 or es99_limit <= 0:
        raise ValueError("风险约束必须为正数")
    config = MetricConfig(risk_free_rate=risk_free_rate)
    returns = (
        returns_frame.copy()
        if returns_frame is not None
        else primary_weekly_returns(ids)
    )
    returns = returns.dropna(axis=1, thresh=52)
    if returns.shape[1] < 2:
        raise ValueError("至少需要 2 只有 52 周以上共同历史的产品")
    returns = returns.dropna(how="any")
    if len(returns) < 52:
        raise ValueError("共同历史不足 52 周")
    symbols = list(returns.columns)
    count = len(symbols)
    metadata = {}
    meta_conn = None
    try:
        meta_conn = connect()
        placeholders = ",".join("?" for _ in symbols)
        if _table_exists(meta_conn, "instrument_metric_snapshot"):
            meta_rows = meta_conn.execute(
                f"""
                SELECT m.global_id AS canonical_id,m.strategy,m.manager,
                       m.primary_source,m.asset_class,
                       COALESCE(c.fund_family,m.display_name) AS fund_family
                FROM instrument_metric_snapshot m
                LEFT JOIN instrument_catalog c ON c.global_id=m.global_id
                WHERE m.global_id IN ({placeholders})
                """,
                symbols,
            ).fetchall()
        else:
            meta_rows = []
        if not meta_rows:
            meta_rows = meta_conn.execute(
                f"""
                SELECT canonical_id,strategy,manager,primary_source,
                       'private' AS asset_class,
                       COALESCE(display_name,canonical_id) AS fund_family
                FROM product_metrics
                WHERE canonical_id IN ({placeholders})
                """,
                symbols,
            ).fetchall()
        metadata = {row["canonical_id"]: dict(row) for row in meta_rows}
    except sqlite3.OperationalError:
        metadata = {}
    finally:
        if meta_conn is not None:
            meta_conn.close()
    if max_weight * count < 1:
        return {
            "api_version": "v2",
            "metric_version": config.metric_version,
            "feasible": False,
            "message": "单品上限与产品数量不相容，无可行满仓组合",
            "conflict_constraints": ["max_weight * product_count < 1"],
            "solutions": [],
            "diagnostic_solutions": [],
        }
    values = returns.to_numpy()

    equal = validate_weights(
        np.repeat(1 / count, count), count=count, upper=max_weight
    )
    inverse = project_capped_simplex(
        inverse_volatility_weights(returns), max_weight
    )
    parity, parity_converged, parity_iterations, parity_error = (
        risk_parity_weights_with_status(
            returns, max_weight=max_weight
        )
    )
    rng = np.random.default_rng(random_seed)
    random_weights = np.vstack([
        project_capped_simplex(row, max_weight)
        for row in rng.dirichlet(np.ones(count), size=max(1, min(samples, 100000)))
    ])
    candidate_weights = [equal, inverse, parity, *list(random_weights)]
    matrix = np.vstack(candidate_weights)
    for row in matrix:
        validate_weights(row, count=count, upper=max_weight)
    portfolio_returns = values @ matrix.T
    wealth = np.cumprod(1 + portfolio_returns, axis=0)
    years = len(values) / WEEKS
    cagr = wealth[-1] ** (1 / years) - 1
    arithmetic = portfolio_returns.mean(axis=0) * WEEKS
    vol = portfolio_returns.std(axis=0, ddof=1) * np.sqrt(WEEKS)
    sharpe = (arithmetic - risk_free_rate) / np.where(vol > 0, vol, np.nan)
    legacy_sharpe = (cagr - risk_free_rate) / np.where(vol > 0, vol, np.nan)
    running = np.maximum.accumulate(wealth, axis=0)
    mdd = np.min(wealth / running - 1, axis=0)
    var95_return = np.quantile(
        portfolio_returns, 0.05, axis=0, method=config.quantile_method
    )
    var99_return = np.quantile(
        portfolio_returns, 0.01, axis=0, method=config.quantile_method
    )
    mask95 = portfolio_returns <= var95_return[None, :]
    mask99 = portfolio_returns <= var99_return[None, :]
    count95 = mask95.sum(axis=0)
    count99 = mask99.sum(axis=0)
    es95_return = np.divide(
        (portfolio_returns * mask95).sum(axis=0),
        count95,
        out=var95_return.copy(),
        where=count95 > 0,
    )
    es99_return = np.divide(
        (portfolio_returns * mask99).sum(axis=0),
        count99,
        out=var99_return.copy(),
        where=count99 > 0,
    )
    var95_loss = -var95_return
    var99_loss = -var99_return
    es95_loss = -es95_return
    es99_loss = -es99_return
    covariance = returns.cov().to_numpy() * WEEKS
    asset_vol = np.sqrt(np.maximum(np.diag(covariance), 0.0))
    portfolio_var = np.einsum("ij,jk,ik->i", matrix, covariance, matrix)
    marginal = matrix @ covariance
    contributions_matrix = np.divide(
        matrix * marginal,
        portfolio_var[:, None],
        out=np.zeros_like(matrix),
        where=portfolio_var[:, None] > 1e-20,
    )
    contribution_sum = contributions_matrix.sum(axis=1)
    contribution_hhi = np.divide(
        1.0,
        np.square(contributions_matrix).sum(axis=1),
        out=np.ones(len(matrix)),
        where=portfolio_var > 1e-20,
    )
    corr_matrix = returns.corr().to_numpy()
    eigenvalues = np.maximum(np.linalg.eigvalsh(corr_matrix), 0.0)
    correlation_effective_n = (
        float(1 / np.square(eigenvalues / eigenvalues.sum()).sum())
        if eigenvalues.sum() > 0 else None
    )
    effective_risk_n = np.minimum(
        contribution_hhi,
        correlation_effective_n if correlation_effective_n is not None else np.inf,
    )
    if np.any(portfolio_var <= 1e-20):
        effective_risk_n[portfolio_var <= 1e-20] = np.nan

    concentration_limits = {
        "strategy": max_strategy_weight,
        "manager": max_manager_weight,
        "source": max_source_weight,
        "asset_class": max_asset_class_weight,
        "family": max_family_weight,
    }
    concentration_masks = {}
    for dimension in concentration_limits:
        metadata_key = (
            {
                "source": "primary_source",
                "family": "fund_family",
            }.get(dimension, dimension)
        )
        values_by_symbol = [
            metadata.get(symbol, {}).get(metadata_key) or "(未分类)"
            for symbol in symbols
        ]
        for label in sorted(set(values_by_symbol)):
            concentration_masks[(dimension, label)] = np.array(
                [value == label for value in values_by_symbol],
                dtype=float,
            )
    concentration_ok = np.ones(len(matrix), dtype=bool)
    concentration_values = {
        dimension: {} for dimension in concentration_limits
    }
    for (dimension, label), mask in concentration_masks.items():
        values = matrix @ mask
        concentration_values[dimension][label] = values
        concentration_ok &= values <= concentration_limits[dimension] + 1e-12

    stress_dates = set()
    stress_dates = set()
    try:
        market_conn = connect()
        stress_dates = {
            row["trade_date"]
            for row in market_conn.execute(
                """
                SELECT trade_date FROM market_regimes
                WHERE method='independent_all_share_trailing_104w_q20'
                  AND is_proxy=0 AND regime='stress'
                """
            )
        }
        market_conn.close()
    except sqlite3.OperationalError:
        stress_dates = set()
    date_strings = returns.index.strftime("%Y-%m-%d")
    stress_mask = date_strings.isin(stress_dates)
    if stress_mask.any():
        stress_returns = portfolio_returns[stress_mask]
        stress_mean = stress_returns.mean(axis=0)
        stress_worst = stress_returns.min(axis=0)
    else:
        stress_mean = np.full(len(matrix), np.nan)
        stress_worst = np.full(len(matrix), np.nan)

    weights_frame = pd.DataFrame(portfolio_returns)
    worst_4w = weights_frame.rolling(4).apply(
        lambda values: np.prod(1 + values) - 1, raw=True
    ).min().to_numpy()
    worst_12w = weights_frame.rolling(12).apply(
        lambda values: np.prod(1 + values) - 1, raw=True
    ).min().to_numpy()
    worst_26w = weights_frame.rolling(26).apply(
        lambda values: np.prod(1 + values) - 1, raw=True
    ).min().to_numpy()

    stressed_cov_vol = (
        (1 - correlation_shock) * portfolio_var
        + correlation_shock * np.square(matrix @ asset_vol)
    ) * np.square(volatility_shock)
    stressed_vol = np.sqrt(np.maximum(stressed_cov_vol, 0.0))
    feasible = (
        (mdd >= -mdd_limit)
        & (es95_loss <= es95_limit)
        & (es99_loss <= es99_limit)
        & concentration_ok
        & np.isfinite(cagr)
        & np.isfinite(sharpe)
    )
    if feasible.any():
        order = np.where(feasible)[0]
        objective_label = {
            "growth": "长期几何收益",
            "risk_constrained_growth": "约束下几何收益与夏普",
            "survival": "压力生存能力",
        }[objective]
        message = (
            f"在 {int(feasible.sum()):,} 个可行组合中按"
            f"{objective_label}排序"
        )
        output_indices = order
        is_feasible_result = True
    else:
        violation = (
            np.maximum(0, -mdd_limit - mdd) / max(mdd_limit, 1e-9)
            + np.maximum(0, es95_loss - es95_limit) / max(es95_limit, 1e-9)
            + np.maximum(0, es99_loss - es99_limit) / max(es99_limit, 1e-9)
        )
        output_indices = np.argsort(violation)
        is_feasible_result = False
        message = "没有组合同时满足全部硬约束；不输出推荐组合"
    def objective_key(index: int) -> tuple:
        cagr_value = float(cagr[index]) if np.isfinite(cagr[index]) else -999
        sharpe_value = (
            float(sharpe[index]) if np.isfinite(sharpe[index]) else -999
        )
        stress_value = (
            float(stress_mean[index])
            if np.isfinite(stress_mean[index]) else -999
        )
        if objective == "growth":
            return (cagr_value, sharpe_value)
        if objective == "survival":
            return (
                stress_value,
                -float(es99_loss[index]),
                -float(es95_loss[index]),
                float(mdd[index]),
                cagr_value,
            )
        return (cagr_value, sharpe_value, -float(es99_loss[index]))

    ranked = sorted(output_indices.tolist(), key=objective_key, reverse=True)

    pareto_indices = []
    if feasible.any():
        feasible_indices = np.where(feasible)[0]
        if len(feasible_indices) > 800:
            keep = set(
                feasible_indices[
                    np.argsort(-np.nan_to_num(cagr[feasible_indices], nan=-999))[:250]
                ].tolist()
            )
            keep.update(
                feasible_indices[
                    np.argsort(-np.nan_to_num(stress_mean[feasible_indices], nan=-999))[:250]
                ].tolist()
            )
            keep.update(
                feasible_indices[
                    np.argsort(-np.nan_to_num(effective_risk_n[feasible_indices], nan=-999))[:250]
                ].tolist()
            )
            feasible_indices = np.array(sorted(keep), dtype=int)
        for candidate_index in feasible_indices:
            dominated = False
            for other_index in feasible_indices:
                if candidate_index == other_index:
                    continue
                no_worse = (
                    cagr[other_index] >= cagr[candidate_index]
                    and mdd[other_index] >= mdd[candidate_index]
                    and es95_loss[other_index] <= es95_loss[candidate_index]
                    and es99_loss[other_index] <= es99_loss[candidate_index]
                    and (
                        not np.isfinite(stress_mean[other_index])
                        or not np.isfinite(stress_mean[candidate_index])
                        or stress_mean[other_index] >= stress_mean[candidate_index]
                    )
                )
                strictly_better = (
                    cagr[other_index] > cagr[candidate_index]
                    or mdd[other_index] > mdd[candidate_index]
                    or es95_loss[other_index] < es95_loss[candidate_index]
                    or es99_loss[other_index] < es99_loss[candidate_index]
                    or stress_mean[other_index] > stress_mean[candidate_index]
                )
                if no_worse and strictly_better:
                    dominated = True
                    break
            if not dominated:
                pareto_indices.append(int(candidate_index))
        pareto_indices = sorted(
            pareto_indices, key=objective_key, reverse=True
        )[:20]
    solutions = []
    diagnostic_solutions = []
    signatures = set()
    for index in ranked:
        weights = matrix[index]
        validate_weights(weights, count=count, upper=max_weight)
        signature = tuple(np.round(weights, 3))
        if signature in signatures:
            continue
        signatures.add(signature)
        solution = {
            "weights": {
                symbol: float(weight)
                for symbol, weight in zip(symbols, weights)
            },
            "annual_return": _safe_number(cagr[index]),
            "annual_arithmetic_return": _safe_number(arithmetic[index]),
            "annual_vol": _safe_number(vol[index]),
            "sharpe": _safe_number(sharpe[index]),
            "sharpe_cagr_legacy": _safe_number(legacy_sharpe[index]),
            "max_drawdown": _safe_number(mdd[index]),
            "var95_loss": _safe_number(var95_loss[index]),
            "var99_loss": _safe_number(var99_loss[index]),
            "es95": _safe_number(es95_return[index]),
            "es99": _safe_number(es99_return[index]),
            "es95_loss": _safe_number(es95_loss[index]),
            "es99_loss": _safe_number(es99_loss[index]),
            "tail_count95": int(count95[index]),
            "tail_count99": int(count99[index]),
            "weight_sum": float(weights.sum()),
            "max_single_weight": float(weights.max()),
            "feasible": bool(feasible[index]),
            "risk_contributions": {
                symbol: float(contributions_matrix[index, position])
                for position, symbol in enumerate(symbols)
            },
            "risk_contribution_sum": _safe_number(
                contribution_sum[index]
            ),
            "effective_risk_n": _safe_number(
                effective_risk_n[index]
            ),
            "correlation_effective_n": correlation_effective_n,
            "concentration": {
                dimension: {
                    label: float(values[index])
                    for label, values in labels.items()
                }
                for dimension, labels in concentration_values.items()
            },
            "worst_4w": _safe_number(worst_4w[index]),
            "worst_12w": _safe_number(worst_12w[index]),
            "worst_26w": _safe_number(worst_26w[index]),
            "stress_mean_week": _safe_number(stress_mean[index]),
            "stress_worst_week": _safe_number(stress_worst[index]),
            "stressed_annual_vol": _safe_number(stressed_vol[index]),
            "constraint_margins": {
                "mdd": _safe_number(-mdd_limit - abs(float(mdd[index]))),
                "es95": _safe_number(es95_limit - float(es95_loss[index])),
                "es99": _safe_number(es99_limit - float(es99_loss[index])),
            },
        }
        if is_feasible_result:
            solutions.append(solution)
            if len(solutions) >= 5:
                break
        else:
            diagnostic_solutions.append(solution)
            if len(diagnostic_solutions) >= 3:
                break
    pareto_front = []
    for index in pareto_indices[:20]:
        weights = matrix[index]
        pareto_front.append({
            "weights": {
                symbol: float(weight)
                for symbol, weight in zip(symbols, weights)
            },
            "annual_return": _safe_number(cagr[index]),
            "annual_vol": _safe_number(vol[index]),
            "sharpe": _safe_number(sharpe[index]),
            "max_drawdown": _safe_number(mdd[index]),
            "es95_loss": _safe_number(es95_loss[index]),
            "es99_loss": _safe_number(es99_loss[index]),
            "stress_mean_week": _safe_number(stress_mean[index]),
            "effective_risk_n": _safe_number(effective_risk_n[index]),
        })
    return {
        "api_version": "v2",
        "metric_version": config.metric_version,
        "feasible": bool(feasible.any()),
        "message": message,
        "feasible_count": int(feasible.sum()),
        "samples": int(len(matrix)),
        "objective": objective,
        "solutions": solutions,
        "pareto_front": pareto_front,
        "diagnostic_solutions": diagnostic_solutions,
        "method_status": {
            "risk_parity_converged": parity_converged,
            "risk_parity_iterations": parity_iterations,
            "risk_parity_error": parity_error,
            "random_seed": random_seed,
            "deterministic_candidates": 3,
            "random_candidates": len(random_weights),
        },
        "constraints": {
            "max_weight": max_weight,
            "max_strategy_weight": max_strategy_weight,
            "max_manager_weight": max_manager_weight,
            "max_source_weight": max_source_weight,
            "max_asset_class_weight": max_asset_class_weight,
            "max_family_weight": max_family_weight,
            "mdd_limit": mdd_limit,
            "es95_limit": es95_limit,
            "es99_limit": es99_limit,
            "volatility_shock": volatility_shock,
            "correlation_shock": correlation_shock,
        },
        "sample_start": returns.index[0].strftime("%Y-%m-%d"),
        "sample_end": returns.index[-1].strftime("%Y-%m-%d"),
        "observations": int(len(returns)),
        "warnings": (
            ["风险平价未在迭代上限内收敛"]
            if not parity_converged
            else []
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["compute"])
    args = parser.parse_args()
    if args.command == "compute":
        compute_metrics()


if __name__ == "__main__":
    main()
