"""Phase 1 strategy profile snapshots.

The profile is a data-quality and evidence record.  It is intentionally not a
composite score.  The current/latest profile reuses the frozen unified metric
snapshot; a historical as-of profile recomputes the existing metric functions
from as-of-visible raw NAV so a historical result never reads a current
snapshot by accident.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .analytics import METRIC_VERSION, series_metrics
from .integrate import OUT_DB
from .migrations import ensure_schema
from .strategy_classification import get_current_classification
from .time_availability import (
    AVAILABILITY_CONTRACT_VERSION,
    normalize_as_of_date,
)
from .unified_universe import load_raw_series_with_availability


API_VERSION = "v5"
PROFILE_VERSION = "strategy-profile-v1.0"
CONFIDENCE_ORDER = ("INSUFFICIENT", "LOW", "MEDIUM", "HIGH")

PROFILE_METRIC_FIELDS = (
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
    "volatility_autocorr",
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
    "computed_at",
    "frequency_days",
)
REQUIRED_METRIC_FIELDS = (
    "annual_return",
    "annual_vol",
    "max_drawdown",
    "es95_loss",
)
DISTRIBUTION_FIELDS = (
    "annual_return",
    "annual_vol",
    "sharpe",
    "max_drawdown",
    "es95_loss",
    "es99_loss",
    "skew",
    "excess_kurtosis",
    "worst_4w",
    "worst_12w",
    "worst_26w",
    "positive_rate",
    "tail_count95",
    "tail_count99",
    "zero_return_rate",
    "autocorr1",
    "concentration_flag",
    "smoothing_flag",
)
MODULES = {
    "strategy_classification": {"status": "AVAILABLE"},
    "base_profile": {"status": "AVAILABLE"},
    "factor_attribution": {"status": "NOT_IMPLEMENTED"},
    "regime_analysis": {"status": "NOT_IMPLEMENTED"},
    "stability": {"status": "NOT_IMPLEMENTED"},
    "tail_risk": {
        "status": "BASE_ONLY",
        "note": "仅复用了既有偏度、峰度、ES95/ES99 与最差窗口；Bootstrap 和尾部依赖未实施",
    },
    "capacity": {
        "status": "INSUFFICIENT_DATA",
        "note": "缺少持仓、交易、完整规模历史和成交/成本数据",
    },
    "validation": {"status": "NOT_IMPLEMENTED"},
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _connect(db: Path = OUT_DB, readonly: bool = True) -> sqlite3.Connection:
    path = Path(db).resolve()
    mode = "ro" if readonly else "rwc"
    conn = sqlite3.connect(
        path.as_uri() + f"?mode={mode}",
        uri=True,
        timeout=60,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _json_load(value: Any) -> Any:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _hash_payload(value: Any) -> str:
    return hashlib.sha256(
        _json_dump(value).encode("utf-8")
    ).hexdigest()


def _instrument_row(
    conn: sqlite3.Connection,
    instrument_id: str,
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT global_id,asset_class,source_key,source_id,display_name,
               full_name,strategy,strategy_l1,strategy_l2,company,manager,
               inception_date,status,fund_family,source_quality,nav_count,
               first_date,last_date
        FROM instrument_catalog WHERE global_id=?
        """,
        (instrument_id,),
    ).fetchone()
    if row is None:
        raise KeyError(instrument_id)
    return dict(row)


def _snapshot_row(
    conn: sqlite3.Connection,
    instrument_id: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM instrument_metric_snapshot WHERE global_id=?",
        (instrument_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _availability_confidence(counts: dict[str, Any] | None) -> str:
    present = [
        level
        for level, count in (counts or {}).items()
        if count and level in CONFIDENCE_ORDER
    ]
    if not present:
        return "INSUFFICIENT"
    return min(present, key=CONFIDENCE_ORDER.index)


def _availability_summary(
    payload: dict[str, Any] | None,
    asset_class: str,
) -> dict[str, Any]:
    if payload is not None:
        metadata = payload.get("metadata") or {}
        observations = payload.get("observations")
        confidence_counts = metadata.get("availability_confidence") or {}
        return {
            "contract_version": AVAILABILITY_CONTRACT_VERSION,
            "availability_policy": metadata.get("availability_policy"),
            "availability_source": metadata.get("availability_source"),
            "availability_confidence": _availability_confidence(
                confidence_counts
            ),
            "availability_confidence_counts": confidence_counts,
            "lookahead_safe": bool(metadata.get("lookahead_safe")),
            "observations_total": metadata.get("observations_total"),
            "observations_available": metadata.get("observations_available"),
            "warnings": list(metadata.get("warnings") or []),
            "as_of_date": metadata.get("as_of_date"),
            "observations": (
                len(observations)
                if observations is not None
                else None
            ),
        }
    return {
        "contract_version": AVAILABILITY_CONTRACT_VERSION,
        "availability_policy": (
            "private_nav_observation_date"
            if asset_class == "private"
            else "public_fund_information_date"
        ),
        "availability_source": "unavailable",
        "availability_confidence": "INSUFFICIENT",
        "availability_confidence_counts": {},
        "lookahead_safe": False,
        "observations_total": None,
        "observations_available": None,
        "warnings": ["availability_metadata_unavailable"],
        "as_of_date": None,
        "observations": None,
    }


def _base_metrics_from_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        field: row.get(field)
        for field in PROFILE_METRIC_FIELDS
    }


def _base_metrics_from_series_result(
    result: dict[str, Any],
) -> dict[str, Any]:
    return {
        field: result.get(field)
        for field in PROFILE_METRIC_FIELDS
    }


def _quality_reasons(snapshot: dict[str, Any] | None) -> list[Any]:
    if snapshot is None:
        return []
    reasons = _json_load(snapshot.get("data_quality_reasons_json"))
    return reasons if isinstance(reasons, list) else []


def _append_warning(
    warnings: list[dict[str, Any]],
    code: str,
    message: str,
    severity: str = "WARNING",
) -> None:
    warnings.append(
        {"code": code, "message": message, "severity": severity}
    )


def _profile_status(
    base_metrics: dict[str, Any],
    warnings: list[dict[str, Any]],
) -> str:
    if not base_metrics or any(
        base_metrics.get(field) is None
        for field in REQUIRED_METRIC_FIELDS
    ):
        return "INSUFFICIENT_DATA"
    if any(item.get("severity") == "WARNING" for item in warnings):
        return "WARNING"
    return "PASS"


def _availability_warning(
    availability: dict[str, Any],
) -> tuple[str, str] | None:
    if availability.get("availability_confidence") in {
        "LOW",
        "INSUFFICIENT",
    } or not availability.get("lookahead_safe"):
        return (
            "AVAILABILITY_LOW_CONFIDENCE",
            "数据可用性未达到来源确认的前视安全标准，历史结果仅作研究参考",
        )
    return None


def build_strategy_profile(
    instrument_id: str,
    as_of_date: Any = None,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    """Build a deterministic profile (no generated-at timestamp)."""
    cutoff = normalize_as_of_date(as_of_date)
    cutoff_string = (
        cutoff.strftime("%Y-%m-%d") if cutoff is not None else None
    )
    conn = _connect(db)
    try:
        instrument = _instrument_row(conn, instrument_id)
        snapshot = _snapshot_row(conn, instrument_id)
    finally:
        conn.close()

    classification = get_current_classification(
        instrument_id,
        as_of_date=cutoff_string,
        db=db,
    )
    warnings: list[dict[str, Any]] = []
    raw_payload: dict[str, Any] | None = None
    base_metrics: dict[str, Any] = {}
    metric_source = "unavailable"
    profile_mode = "as_of" if cutoff_string else "latest_snapshot"
    data_cutoff: str | None = None
    raw_metadata: dict[str, Any] | None = None
    metric_warnings: list[str] = []
    data_quality_reasons: list[Any] = []

    if cutoff_string is None:
        if snapshot is not None:
            base_metrics = _base_metrics_from_row(snapshot)
            metric_source = "instrument_metric_snapshot"
            data_cutoff = snapshot.get("end_date")
            data_quality_reasons = _quality_reasons(snapshot)
            metric_warnings = [
                str(item)
                for item in (_json_load(snapshot.get("warnings_json")) or [])
            ]
        try:
            raw_payload = load_raw_series_with_availability(
                instrument_id,
                private_db=db,
            )
        except Exception as exc:  # metadata is optional for snapshot mode
            _append_warning(
                warnings,
                "AVAILABILITY_METADATA_UNAVAILABLE",
                f"无法读取原始可用性元数据：{type(exc).__name__}: {exc}",
                "INFO",
            )
    else:
        try:
            raw_payload = load_raw_series_with_availability(
                instrument_id,
                private_db=db,
                as_of_date=cutoff_string,
            )
        except Exception as exc:
            _append_warning(
                warnings,
                "RAW_SERIES_UNAVAILABLE",
                f"无法读取截止日可见原始序列：{type(exc).__name__}: {exc}",
                "WARNING",
            )
        if raw_payload is not None:
            raw_series = raw_payload["series"]
            if raw_series is not None and len(raw_series):
                result = series_metrics(raw_series)
                if result is not None:
                    result.pop("weekly_series", None)
                    base_metrics = _base_metrics_from_series_result(result)
                    metric_source = "as_of_series_recomputed"
                    data_cutoff = raw_series.index.max().strftime("%Y-%m-%d")
                    data_quality_reasons = list(
                        result.get("data_quality_reasons") or []
                    )
                    metric_warnings = list(result.get("warnings") or [])
            else:
                _append_warning(
                    warnings,
                    "RAW_SERIES_EMPTY",
                    "截止日可见原始序列为空",
                )

    availability = _availability_summary(
        raw_payload,
        instrument["asset_class"],
    )
    if cutoff_string is not None:
        # Do not expose the total number of source rows (including rows after
        # the cutoff) in a historical result.  Future data must not change a
        # historical profile even through count-only metadata.
        availability["observations_total"] = None
        availability["warnings"] = [
            code
            for code in availability.get("warnings", [])
            if code != "as_of_filtered_observations"
        ]
    data_quality_grade = base_metrics.get("data_quality_grade")

    if cutoff_string is None:
        _append_warning(
            warnings,
            "LATEST_SNAPSHOT_MODE",
            "当前画像使用最新冻结指标快照；历史研究请显式传入 as_of_date",
            "INFO",
        )
    else:
        _append_warning(
            warnings,
            "AS_OF_RECOMPUTED_METRICS",
            "历史画像按 as-of 可见原始序列重算既有指标，不使用当前指标快照",
            "INFO",
        )

    if not base_metrics:
        _append_warning(
            warnings,
            "METRIC_DATA_MISSING",
            "没有可用的基础指标或原始可见序列",
        )
    else:
        missing = [
            field for field in REQUIRED_METRIC_FIELDS
            if base_metrics.get(field) is None
        ]
        if missing:
            _append_warning(
                warnings,
                "REQUIRED_METRICS_MISSING",
                "缺少关键基础指标：" + ", ".join(missing),
            )
    if data_quality_grade is None:
        _append_warning(
            warnings,
            "DATA_QUALITY_GRADE_MISSING",
            "缺少数据质量等级",
        )
    elif data_quality_grade in {"C", "D"}:
        _append_warning(
            warnings,
            "DATA_QUALITY_LOW",
            f"数据质量等级为 {data_quality_grade}",
        )

    if classification.get("strategy_type") == "UNKNOWN":
        _append_warning(
            warnings,
            "CLASSIFICATION_UNKNOWN",
            "策略分类仍为 UNKNOWN，需人工审核",
        )
    if classification.get("classification_confidence") in {
        "LOW",
        "INSUFFICIENT",
    }:
        _append_warning(
            warnings,
            "CLASSIFICATION_LOW_CONFIDENCE",
            "策略分类置信度较低",
        )
    if classification.get("review_status") != "CONFIRMED":
        _append_warning(
            warnings,
            "CLASSIFICATION_NOT_REVIEWED",
            "策略分类尚未人工确认",
        )
    availability_warning = _availability_warning(availability)
    if availability_warning:
        _append_warning(warnings, *availability_warning)
    if cutoff_string is not None:
        _append_warning(
            warnings,
            "INSTRUMENT_IDENTITY_CURRENT_CATALOG",
            "产品身份信息来自当前目录；可用性、指标和分类按截止日解析",
            "INFO",
        )

    instrument_payload = dict(instrument)
    if cutoff_string is not None:
        # Keep only identity fields from the current catalog for a historical
        # profile; sample size and date range come from the as-of metrics.
        instrument_payload = {
            key: instrument_payload.get(key)
            for key in (
                "global_id",
                "asset_class",
                "source_key",
                "source_id",
                "display_name",
                "full_name",
                "company",
                "manager",
                "inception_date",
                "fund_family",
            )
        }
    instrument_payload["source_labels"] = {
        "strategy": classification.get("source_strategy"),
        "strategy_l1": classification.get("source_strategy_l1"),
        "strategy_l2": classification.get("source_strategy_l2"),
    }

    profile: dict[str, Any] = {
        "profile_version": PROFILE_VERSION,
        "metric_version": (
            base_metrics.get("metric_version")
            if base_metrics.get("metric_version")
            else None
        ),
        "instrument_id": instrument_id,
        "profile_mode": profile_mode,
        "as_of_date": cutoff_string,
        "data_cutoff": data_cutoff,
        "metric_source": metric_source,
        "availability_contract_version": AVAILABILITY_CONTRACT_VERSION,
        "availability": availability,
        "instrument": instrument_payload,
        "classification": classification,
        "data_quality": {
            "grade": data_quality_grade,
            "reasons": data_quality_reasons,
            "frequency_class": base_metrics.get("frequency_class"),
            "observations": base_metrics.get("analysis_obs"),
            "metric_version": base_metrics.get("metric_version"),
            "smoothing_flag": base_metrics.get("smoothing_flag"),
            "concentration_flag": base_metrics.get("concentration_flag"),
        },
        "base_metrics": base_metrics,
        "return_distribution": {
            field: base_metrics.get(field)
            for field in DISTRIBUTION_FIELDS
        },
        "metric_warnings": metric_warnings,
        "modules": {key: dict(value) for key, value in MODULES.items()},
        "warnings": warnings,
    }
    profile["profile_status"] = _profile_status(base_metrics, warnings)
    profile["status_reasons"] = [
        item["code"]
        for item in warnings
        if item.get("severity") == "WARNING"
    ]
    hash_input = {
        "profile_version": PROFILE_VERSION,
        "metric_version": profile["metric_version"],
        "metric_source": metric_source,
        "as_of_date": cutoff_string,
        "data_cutoff": data_cutoff,
        "instrument": instrument_payload,
        "base_metrics": base_metrics,
        "classification": classification,
        "availability": availability,
        "raw_series_hash": (
            _hash_payload(
                {
                    "dates": [
                        value.strftime("%Y-%m-%d")
                        for value in raw_payload["series"].index
                    ],
                    "values": raw_payload["series"].tolist(),
                }
            )
            if cutoff_string is not None
            and raw_payload is not None
            and len(raw_payload["series"])
            else None
        ),
    }
    profile["input_hash"] = _hash_payload(hash_input)
    return profile


def _profile_summary(profile: dict[str, Any]) -> dict[str, Any]:
    classification = profile.get("classification") or {}
    return {
        "instrument_id": profile.get("instrument_id"),
        "profile_mode": profile.get("profile_mode"),
        "as_of_date": profile.get("as_of_date"),
        "data_cutoff": profile.get("data_cutoff"),
        "profile_status": profile.get("profile_status"),
        "strategy_type": classification.get("strategy_type"),
        "strategy_type_name": classification.get("strategy_type_name"),
        "classification_confidence": classification.get(
            "classification_confidence"
        ),
        "review_status": classification.get("review_status"),
        "data_quality_grade": (profile.get("data_quality") or {}).get("grade"),
        "metric_source": profile.get("metric_source"),
        "metric_version": profile.get("metric_version"),
        "warnings": list(profile.get("warnings") or []),
        "input_hash": profile.get("input_hash"),
    }


def run_strategy_profiles(
    instrument_ids: list[str],
    as_of_date: Any = None,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    cutoff = normalize_as_of_date(as_of_date)
    cutoff_string = (
        cutoff.strftime("%Y-%m-%d") if cutoff is not None else None
    )
    ids = list(dict.fromkeys(str(item) for item in instrument_ids if item))
    if not ids:
        raise ValueError("至少需要一个产品编号")
    if len(ids) > 500:
        raise ValueError("单次画像运行最多 500 个产品")
    profiles: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for instrument_id in ids:
        try:
            profiles.append(
                build_strategy_profile(
                    instrument_id,
                    as_of_date=cutoff_string,
                    db=db,
                )
            )
        except Exception as exc:
            errors.append(
                {
                    "instrument_id": instrument_id,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    if not profiles:
        status = "failed"
    elif errors:
        status = "partial"
    else:
        status = "success"
    data_cutoffs = [
        item.get("data_cutoff")
        for item in profiles
        if item.get("data_cutoff")
    ]
    data_cutoff = max(data_cutoffs) if data_cutoffs else None
    metric_versions = sorted(
        {
            str(item.get("metric_version"))
            for item in profiles
            if item.get("metric_version")
        }
    )
    metric_version = metric_versions[0] if len(metric_versions) == 1 else (
        ",".join(metric_versions) if metric_versions else METRIC_VERSION
    )
    config_payload = {
        "profile_version": PROFILE_VERSION,
        "as_of_date": cutoff_string,
        "profile_mode": "as_of" if cutoff_string else "latest_snapshot",
    }
    config_hash = _hash_payload(config_payload)
    input_hash = _hash_payload(
        {
            "config_hash": config_hash,
            "ids": ids,
            "profile_hashes": [
                item.get("input_hash") for item in profiles
            ],
        }
    )
    conn = _connect(db, readonly=False)
    try:
        ensure_schema(conn)
        now = _now()
        cursor = conn.execute(
            """
            INSERT INTO strategy_profile_runs(
              as_of_date,data_cutoff,profile_version,metric_version,
              config_hash,input_hash,instrument_count,status,warnings_json,
              created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                cutoff_string,
                data_cutoff,
                PROFILE_VERSION,
                metric_version,
                config_hash,
                input_hash,
                len(profiles),
                status,
                _json_dump(errors),
                now,
            ),
        )
        run_id = int(cursor.lastrowid)
        conn.executemany(
            """
            INSERT INTO strategy_profile_snapshot(
              run_id,instrument_id,as_of_date,data_cutoff,profile_status,
              strategy_type,classification_confidence,data_quality_grade,
              metric_source,metric_version,profile_version,input_hash,
              snapshot_json,warnings_json,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    run_id,
                    item["instrument_id"],
                    item.get("as_of_date"),
                    item.get("data_cutoff"),
                    item.get("profile_status"),
                    (item.get("classification") or {}).get("strategy_type"),
                    (item.get("classification") or {}).get(
                        "classification_confidence"
                    ),
                    (item.get("data_quality") or {}).get("grade"),
                    item.get("metric_source"),
                    item.get("metric_version"),
                    PROFILE_VERSION,
                    item.get("input_hash"),
                    _json_dump(item),
                    _json_dump(item.get("warnings") or []),
                    now,
                )
                for item in profiles
            ],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "api_version": API_VERSION,
        "run_id": run_id,
        "status": status,
        "profile_version": PROFILE_VERSION,
        "as_of_date": cutoff_string,
        "data_cutoff": data_cutoff,
        "metric_version": metric_version,
        "config_hash": config_hash,
        "input_hash": input_hash,
        "instrument_count": len(profiles),
        "errors": errors,
        "profiles": [_profile_summary(item) for item in profiles],
    }


def get_latest_profile_snapshot(
    instrument_id: str,
    as_of_date: Any = None,
    db: Path = OUT_DB,
) -> dict[str, Any] | None:
    cutoff = normalize_as_of_date(as_of_date)
    cutoff_string = (
        cutoff.strftime("%Y-%m-%d") if cutoff is not None else None
    )
    conn = _connect(db)
    try:
        if cutoff_string is None:
            row = conn.execute(
                """
                SELECT * FROM strategy_profile_snapshot
                WHERE instrument_id=?
                ORDER BY snapshot_id DESC LIMIT 1
                """,
                (instrument_id,),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT * FROM strategy_profile_snapshot
                WHERE instrument_id=? AND as_of_date=?
                ORDER BY snapshot_id DESC LIMIT 1
                """,
                (instrument_id, cutoff_string),
            ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    item = dict(row)
    item["profile"] = _json_load(item.pop("snapshot_json"))
    item["warnings"] = _json_load(item.pop("warnings_json")) or []
    return item
