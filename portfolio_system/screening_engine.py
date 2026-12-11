"""Multi-volatility screening presets, auditable runs and group comparison."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .analytics import MetricConfig, _metric_payload, primary_weekly_returns
from .integrate import OUT_DB
from .migrations import CURRENT_SCHEMA_VERSION, ensure_schema


PRESET_PARAMETER_VERSION = "1.0.0"
SCREENING_ENGINE_VERSION = "1.1.1"
GROUP_LABELS = {
    "low": "低波动组",
    "mid": "中波动组",
    "high": "高波动组",
    "out_of_range": "超出预设范围",
    "pending": "待评估",
}

SYSTEM_PRESETS = {
    "system_low_vol": {
        "name": "低波动组",
        "group_type": "low",
        "parameters": {
            "vol_min": 0.0,
            "vol_max": 0.08,
            "vol_min_inclusive": True,
            "vol_max_inclusive": True,
            "min_cagr": 0.04,
            "min_sharpe": 0.8,
            "max_mdd": 0.08,
            "max_es95": 0.025,
            "min_weekly_obs": 156,
            "allowed_quality_grades": ["A", "B"],
            "exclude_concentration": False,
        },
    },
    "system_mid_vol": {
        "name": "中波动组",
        "group_type": "mid",
        "parameters": {
            "vol_min": 0.08,
            "vol_max": 0.15,
            "vol_min_inclusive": False,
            "vol_max_inclusive": True,
            "min_cagr": 0.06,
            "min_sharpe": 0.7,
            "max_mdd": 0.15,
            "max_es95": 0.045,
            "min_weekly_obs": 156,
            "allowed_quality_grades": ["A", "B"],
            "exclude_concentration": False,
        },
    },
    "system_high_vol": {
        "name": "高波动组",
        "group_type": "high",
        "parameters": {
            "vol_min": 0.15,
            "vol_max": 0.25,
            "vol_min_inclusive": False,
            "vol_max_inclusive": True,
            "min_cagr": 0.08,
            "min_sharpe": 0.6,
            "max_mdd": 0.25,
            "max_es95": 0.07,
            "min_weekly_obs": 156,
            "allowed_quality_grades": ["A", "B"],
            "exclude_concentration": False,
        },
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _float(value: object) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _connect(db: Path = OUT_DB, readonly: bool = False) -> sqlite3.Connection:
    mode = "ro" if readonly else "rwc"
    uri = Path(db).resolve().as_uri() + f"?mode={mode}"
    conn = sqlite3.connect(uri, uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    return conn


def _validate_parameters(parameters: dict[str, Any]) -> dict[str, Any]:
    result = dict(parameters)
    required_numbers = (
        "vol_min",
        "vol_max",
        "min_cagr",
        "min_sharpe",
        "max_mdd",
        "max_es95",
    )
    for key in required_numbers:
        value = _float(result.get(key))
        if value is None:
            raise ValueError(f"{key} 必须是有限数值")
        result[key] = value
    if result["vol_min"] < 0:
        raise ValueError("vol_min 不得小于 0")
    if result["vol_max"] <= result["vol_min"]:
        raise ValueError("vol_max 必须大于 vol_min")
    if result["max_mdd"] <= 0 or result["max_es95"] <= 0:
        raise ValueError("风险上限必须为正数")
    result["vol_min_inclusive"] = bool(result.get("vol_min_inclusive", True))
    result["vol_max_inclusive"] = bool(result.get("vol_max_inclusive", True))
    min_obs = int(result.get("min_weekly_obs", 156))
    if min_obs < 0:
        raise ValueError("min_weekly_obs 不得小于 0")
    result["min_weekly_obs"] = min_obs
    grades = {
        str(value).upper()
        for value in result.get("allowed_quality_grades", ["A", "B"])
    }
    if not grades or not grades.issubset({"A", "B", "C", "D"}):
        raise ValueError("allowed_quality_grades 必须包含 A/B/C/D")
    result["allowed_quality_grades"] = sorted(grades)
    result["exclude_concentration"] = bool(
        result.get("exclude_concentration", False)
    )
    return result


def ensure_system_presets(conn: sqlite3.Connection) -> None:
    now = _now()
    for preset_id, item in SYSTEM_PRESETS.items():
        conn.execute(
            """
            INSERT OR IGNORE INTO screening_presets(
              preset_id,name,group_type,is_system,enabled,parameter_version,
              parameters_json,created_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                preset_id,
                item["name"],
                item["group_type"],
                1,
                1,
                PRESET_PARAMETER_VERSION,
                _json(item["parameters"]),
                now,
                now,
            ),
        )
    conn.commit()


def list_presets(db: Path = OUT_DB) -> list[dict]:
    conn = _connect(db)
    try:
        ensure_schema(conn)
        ensure_system_presets(conn)
        rows = conn.execute(
            """
            SELECT * FROM screening_presets
            ORDER BY is_system DESC,
                     CASE group_type WHEN 'low' THEN 0 WHEN 'mid' THEN 1
                                     WHEN 'high' THEN 2 ELSE 3 END,
                     name
            """
        ).fetchall()
    finally:
        conn.close()
    output = []
    for row in rows:
        item = dict(row)
        item["parameters"] = json.loads(item.pop("parameters_json"))
        output.append(item)
    return output


def get_preset(preset_id: str, db: Path = OUT_DB) -> dict:
    for preset in list_presets(db):
        if preset["preset_id"] == preset_id:
            return preset
    raise KeyError(preset_id)


def save_custom_preset(
    name: str,
    group_type: str,
    parameters: dict,
    preset_id: str | None = None,
    enabled: bool = True,
    db: Path = OUT_DB,
) -> dict:
    if group_type not in {"low", "mid", "high"}:
        raise ValueError("group_type 必须为 low、mid 或 high")
    name = name.strip()
    if not name:
        raise ValueError("预设名称不能为空")
    normalized = _validate_parameters(parameters)
    now = _now()
    preset_id = preset_id or f"custom_{uuid.uuid4().hex[:12]}"
    conn = _connect(db)
    try:
        ensure_schema(conn)
        ensure_system_presets(conn)
        existing = conn.execute(
            "SELECT is_system FROM screening_presets WHERE preset_id=?",
            (preset_id,),
        ).fetchone()
        if existing and existing["is_system"]:
            raise ValueError("系统预设不可覆盖，请另存为自定义预设")
        conn.execute(
            """
            INSERT INTO screening_presets(
              preset_id,name,group_type,is_system,enabled,parameter_version,
              parameters_json,created_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(preset_id) DO UPDATE SET
              name=excluded.name,
              group_type=excluded.group_type,
              enabled=excluded.enabled,
              parameter_version=excluded.parameter_version,
              parameters_json=excluded.parameters_json,
              updated_at=excluded.updated_at
            """,
            (
                preset_id,
                name,
                group_type,
                0,
                int(enabled),
                PRESET_PARAMETER_VERSION,
                _json(normalized),
                now,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return get_preset(preset_id, db)


def delete_custom_preset(preset_id: str, db: Path = OUT_DB) -> bool:
    conn = _connect(db)
    try:
        ensure_schema(conn)
        row = conn.execute(
            "SELECT is_system FROM screening_presets WHERE preset_id=?",
            (preset_id,),
        ).fetchone()
        if row is None:
            return False
        if row["is_system"]:
            raise ValueError("系统预设不可删除")
        conn.execute(
            "DELETE FROM screening_presets WHERE preset_id=?",
            (preset_id,),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def classify_volatility(value: object) -> str:
    volatility = _float(value)
    if volatility is None or volatility < 0:
        return "pending"
    if volatility <= 0.08:
        return "low"
    if volatility <= 0.15:
        return "mid"
    if volatility <= 0.25:
        return "high"
    return "out_of_range"


def _metric_record(row: sqlite3.Row) -> dict:
    return {
        "canonical_id": row["canonical_id"],
        "display_name": row["display_name"],
        "strategy": row["strategy"],
        "company": row["company"],
        "annual_return": _float(row["annual_return"]),
        "annual_vol": _float(row["annual_vol"]),
        "sharpe": _float(row["sharpe"]),
        "max_drawdown": _float(row["max_drawdown"]),
        "es95_loss": _float(row["es95_loss"]),
        "es99_loss": _float(row["es99_loss"]),
        "weekly_obs": int(row["weekly_obs"] or 0),
        "analysis_obs": int(row["analysis_obs"] or 0),
        "data_quality_grade": row["data_quality_grade"],
        "smoothing_flag": int(row["smoothing_flag"] or 0),
        "concentration_flag": int(row["concentration_flag"] or 0),
        "skew": _float(row["skew"]),
        "excess_kurtosis": _float(row["excess_kurtosis"]),
        "calmar": _float(row["calmar"]),
        "cagr_ex_best_1": _float(row["cagr_ex_best_1"]),
    }


def _check(
    code: str,
    label: str,
    passed: bool,
    actual: object,
    limit: object,
    message: str,
) -> dict:
    return {
        "code": code,
        "label": label,
        "passed": bool(passed),
        "actual": actual,
        "limit": limit,
        "message": message if not passed else "合格",
    }


def _evaluate(metric: dict, preset: dict) -> dict:
    parameters = preset["parameters"]
    volatility = metric["annual_vol"]
    group = classify_volatility(volatility)
    checks: list[dict] = []

    if group == "pending":
        return {
            "status": "pending",
            "group": group,
            "checks": [],
            "failures": ["年度波动率不可计算"],
        }

    vol_min = parameters["vol_min"]
    vol_max = parameters["vol_max"]
    vol_ok = (
        (volatility >= vol_min if parameters["vol_min_inclusive"]
         else volatility > vol_min)
        and (volatility <= vol_max if parameters["vol_max_inclusive"]
             else volatility < vol_max)
    )
    checks.append(_check(
        "volatility",
        "年化波动率",
        vol_ok,
        volatility,
        [vol_min, vol_max],
        "年化波动率超出预设区间",
    ))

    required = (
        metric["annual_return"],
        metric["sharpe"],
        metric["max_drawdown"],
        metric["es95_loss"],
    )
    if any(value is None for value in required):
        return {
            "status": "pending",
            "group": group,
            "checks": checks,
            "failures": ["核心筛选指标不可计算"],
        }

    checks.extend([
        _check(
            "cagr",
            "CAGR",
            metric["annual_return"] >= parameters["min_cagr"],
            metric["annual_return"],
            parameters["min_cagr"],
            "CAGR 低于预设最低值",
        ),
        _check(
            "sharpe",
            "Sharpe",
            metric["sharpe"] >= parameters["min_sharpe"],
            metric["sharpe"],
            parameters["min_sharpe"],
            "Sharpe 低于预设最低值",
        ),
        _check(
            "max_drawdown",
            "最大回撤",
            abs(min(0.0, metric["max_drawdown"])) <= parameters["max_mdd"],
            metric["max_drawdown"],
            -parameters["max_mdd"],
            "最大回撤超过预设上限",
        ),
        _check(
            "es95",
            "ES95 损失",
            metric["es95_loss"] <= parameters["max_es95"],
            metric["es95_loss"],
            parameters["max_es95"],
            "ES95 损失超过预设上限",
        ),
        _check(
            "weekly_obs",
            "有效周观测",
            metric["weekly_obs"] >= parameters["min_weekly_obs"],
            metric["weekly_obs"],
            parameters["min_weekly_obs"],
            "历史有效样本不足",
        ),
        _check(
            "quality",
            "数据质量",
            metric["data_quality_grade"] in parameters["allowed_quality_grades"],
            metric["data_quality_grade"],
            parameters["allowed_quality_grades"],
            "数据质量等级不符合预设要求",
        ),
    ])
    if parameters["exclude_concentration"]:
        checks.append(_check(
            "concentration",
            "收益集中度",
            metric["concentration_flag"] == 0,
            metric["concentration_flag"],
            0,
            "收益集中度警示未通过",
        ))
    failures = [item["message"] for item in checks if not item["passed"]]
    return {
        "status": "passed" if not failures else "rejected",
        "group": group,
        "checks": checks,
        "failures": failures,
    }


def _rank_key(metric: dict, group_type: str) -> tuple:
    if group_type == "low":
        return (
            metric["es95_loss"] if metric["es95_loss"] is not None else 999,
            abs(metric["max_drawdown"] or 0),
            -(metric["sharpe"] or -999),
            -(metric["annual_return"] or -999),
        )
    if group_type == "mid":
        return (
            -(metric["annual_return"] or -999),
            -(metric["sharpe"] or -999),
            metric["es95_loss"] if metric["es95_loss"] is not None else 999,
        )
    return (
        -(metric["annual_return"] or -999),
        metric["es95_loss"] if metric["es95_loss"] is not None else 999,
        metric["es99_loss"] if metric["es99_loss"] is not None else 999,
        metric["concentration_flag"],
    )


def _distribution(values: list[float]) -> dict:
    clean = np.asarray([value for value in values if value is not None], dtype=float)
    if not len(clean):
        return {"min": None, "p25": None, "median": None, "p75": None, "max": None}
    return {
        "min": float(np.min(clean)),
        "p25": float(np.quantile(clean, 0.25)),
        "median": float(np.median(clean)),
        "p75": float(np.quantile(clean, 0.75)),
        "max": float(np.max(clean)),
    }


def _fingerprint(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        """
        SELECT COUNT(*),MIN(start_date),MAX(end_date),MAX(computed_at),
               MAX(metric_version)
        FROM product_metrics
        """
    ).fetchone()
    raw = "|".join("" if value is None else str(value) for value in row)
    return {
        "data_cutoff": row[2],
        "sample_start": row[1],
        "sample_end": row[2],
        "metric_version": row[4],
        "data_fingerprint": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    }


def run_screening(
    preset_id: str,
    parameter_overrides: dict | None = None,
    db: Path = OUT_DB,
) -> dict:
    preset = get_preset(preset_id, db)
    if not preset["enabled"]:
        raise ValueError("当前预设已停用")
    parameters = _validate_parameters({
        **preset["parameters"],
        **(parameter_overrides or {}),
    })
    group_type = preset["group_type"]
    parameter_hash = hashlib.sha256(
        f"{SCREENING_ENGINE_VERSION}|{_json(parameters)}".encode("utf-8")
    ).hexdigest()

    conn = _connect(db)
    try:
        ensure_schema(conn)
        snapshot = _fingerprint(conn)
        if not snapshot["metric_version"]:
            raise ValueError("产品指标尚未生成")
        existing = conn.execute(
            """
            SELECT run_id FROM screening_runs
            WHERE preset_id=? AND parameter_hash=? AND data_fingerprint=?
            ORDER BY created_at DESC LIMIT 1
            """,
            (preset_id, parameter_hash, snapshot["data_fingerprint"]),
        ).fetchone()
        if existing:
            return get_screening_run(existing["run_id"], db)

        rows = conn.execute(
            """
            SELECT canonical_id,display_name,strategy,company,annual_return,
                   annual_vol,sharpe,max_drawdown,es95_loss,es99_loss,
                   weekly_obs,analysis_obs,data_quality_grade,smoothing_flag,
                   concentration_flag,skew,excess_kurtosis,calmar,cagr_ex_best_1
            FROM product_metrics
            ORDER BY canonical_id
            """
        ).fetchall()
        metrics = [_metric_record(row) for row in rows]
        assignments: dict[str, int] = {
            "low": 0, "mid": 0, "high": 0,
            "out_of_range": 0, "pending": 0,
        }
        group_rows = []
        group_metrics = []
        passed = []
        rejected = []
        pending = []

        for metric in metrics:
            assignment = classify_volatility(metric["annual_vol"])
            assignments[assignment] += 1
            reason = None
            if assignment == "pending":
                reason = "年度波动率不可计算"
            elif assignment == "out_of_range":
                reason = "年化波动率超过25%"
            group_rows.append((
                "", metric["canonical_id"], assignment,
                "pending" if assignment == "pending" else "assigned",
                reason, _json(metric),
            ))
            if assignment != group_type:
                continue
            evaluated = _evaluate(metric, {**preset, "parameters": parameters})
            group_metrics.append(metric)
            if evaluated["status"] == "passed":
                passed.append((metric, evaluated))
            elif evaluated["status"] == "pending":
                pending.append((metric, evaluated))
            else:
                rejected.append((metric, evaluated))

        passed.sort(key=lambda item: _rank_key(item[0], group_type))
        run_id = f"scr_{uuid.uuid4().hex}"
        created_at = _now()
        ranked = []
        for rank, (metric, evaluated) in enumerate(passed, 1):
            ranked.append((metric, evaluated, rank))
        ranked.extend(
            (metric, evaluated, None) for metric, evaluated in rejected + pending
        )

        failure_counts: dict[str, int] = {}
        for metric, evaluated, rank in ranked:
            for reason in evaluated["failures"]:
                failure_counts[reason] = failure_counts.get(reason, 0) + 1
            conn.execute(
                """
                INSERT INTO screening_results(
                  run_id,canonical_id,group_type,status,rank,metrics_json,
                  checks_json,failure_reasons_json,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    run_id,
                    metric["canonical_id"],
                    group_type,
                    evaluated["status"],
                    rank,
                    _json(metric),
                    _json(evaluated["checks"]),
                    _json(evaluated["failures"]),
                    created_at,
                ),
            )
        conn.executemany(
            """
            INSERT INTO screening_groups(
              run_id,canonical_id,assigned_group,status,primary_reason,metrics_json
            ) VALUES(?,?,?,?,?,?)
            """,
            [(run_id, *row[1:]) for row in group_rows],
        )
        summary = {
            "engine_version": SCREENING_ENGINE_VERSION,
            "assignments": assignments,
            "rank_basis": {
                "low": "ES95升序 → 最大回撤绝对值 → Sharpe → CAGR",
                "mid": "CAGR → Sharpe → ES95",
                "high": "CAGR → ES95 → ES99 → 收益集中度",
            }[group_type],
            "distributions": {
                "annual_vol": _distribution(
                    [metric["annual_vol"] for metric in group_metrics]
                ),
                "annual_return": _distribution(
                    [metric["annual_return"] for metric in group_metrics]
                ),
                "sharpe": _distribution(
                    [metric["sharpe"] for metric in group_metrics]
                ),
                "max_drawdown": _distribution(
                    [metric["max_drawdown"] for metric in group_metrics]
                ),
                "es95_loss": _distribution(
                    [metric["es95_loss"] for metric in group_metrics]
                ),
            },
            "quality_grades": dict(sorted(
                pd.Series([
                    metric["data_quality_grade"] for metric in group_metrics
                    if metric["data_quality_grade"]
                ]).value_counts().to_dict().items()
            )),
            "failure_reason_counts": failure_counts,
        }
        conn.execute(
            """
            INSERT INTO screening_runs(
              run_id,preset_id,preset_name,group_type,parameters_json,
              parameter_hash,metric_version,schema_version,data_cutoff,
              data_fingerprint,sample_start,sample_end,product_count,
              passed_count,rejected_count,pending_count,summary_json,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                run_id,
                preset_id,
                preset["name"],
                group_type,
                _json(parameters),
                parameter_hash,
                snapshot["metric_version"],
                CURRENT_SCHEMA_VERSION,
                snapshot["data_cutoff"],
                snapshot["data_fingerprint"],
                snapshot["sample_start"],
                snapshot["sample_end"],
                len(group_metrics),
                len(passed),
                len(rejected),
                len(pending),
                _json(summary),
                created_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return get_screening_run(run_id, db)


def run_all_system_presets(db: Path = OUT_DB) -> dict:
    return {
        "runs": [
            run_screening(preset_id, db=db)
            for preset_id in SYSTEM_PRESETS
        ]
    }


def get_screening_run(
    run_id: str,
    db: Path = OUT_DB,
    status: str | None = None,
    limit: int = 500,
) -> dict:
    conn = _connect(db, readonly=True)
    try:
        row = conn.execute(
            "SELECT * FROM screening_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise KeyError(run_id)
        query = "SELECT * FROM screening_results WHERE run_id=?"
        params: list[object] = [run_id]
        if status:
            query += " AND status=?"
            params.append(status)
        query += " ORDER BY CASE status WHEN 'passed' THEN 0 WHEN 'rejected' THEN 1 ELSE 2 END,rank,canonical_id LIMIT ?"
        params.append(max(1, min(int(limit), 5000)))
        result_rows = conn.execute(query, params).fetchall()
    finally:
        conn.close()
    run = dict(row)
    run["parameters"] = json.loads(run.pop("parameters_json"))
    run["summary"] = json.loads(run.pop("summary_json"))
    run["results"] = []
    for item in result_rows:
        record = dict(item)
        record["metrics"] = json.loads(record.pop("metrics_json"))
        record["checks"] = json.loads(record.pop("checks_json"))
        record["failure_reasons"] = json.loads(
            record.pop("failure_reasons_json")
        )
        run["results"].append(record)
    return run


def latest_group_runs(db: Path = OUT_DB) -> dict:
    conn = _connect(db)
    try:
        ensure_schema(conn)
        ensure_system_presets(conn)
        rows = conn.execute(
            """
            SELECT r.* FROM screening_runs r
            JOIN (
              SELECT group_type,MAX(created_at) AS latest
              FROM screening_runs
              WHERE group_type IN ('low','mid','high')
              GROUP BY group_type
            ) x ON x.group_type=r.group_type AND x.latest=r.created_at
            ORDER BY CASE r.group_type WHEN 'low' THEN 0 WHEN 'mid' THEN 1 ELSE 2 END
            """
        ).fetchall()
        latest_assignments = conn.execute(
            """
            SELECT assigned_group,COUNT(*)
            FROM screening_groups
            WHERE run_id=(
              SELECT run_id FROM screening_runs ORDER BY created_at DESC LIMIT 1
            )
            GROUP BY assigned_group
            """
        ).fetchall()
    finally:
        conn.close()
    runs = []
    for row in rows:
        record = dict(row)
        record["parameters"] = json.loads(record.pop("parameters_json"))
        record["summary"] = json.loads(record.pop("summary_json"))
        runs.append(record)
    return {
        "groups": runs,
        "latest_assignments": {
            row[0]: row[1] for row in latest_assignments
        },
        "group_labels": GROUP_LABELS,
    }


def latest_group_candidates(
    group_type: str,
    limit: int = 20,
    status: str = "passed",
    db: Path = OUT_DB,
) -> list[dict]:
    conn = _connect(db, readonly=True)
    try:
        run = conn.execute(
            """
            SELECT run_id FROM screening_runs
            WHERE group_type=? ORDER BY created_at DESC LIMIT 1
            """,
            (group_type,),
        ).fetchone()
        if run is None:
            return []
        rows = conn.execute(
            """
            SELECT * FROM screening_results
            WHERE run_id=? AND status=?
            ORDER BY rank,canonical_id LIMIT ?
            """,
            (run["run_id"], status, max(1, min(limit, 200))),
        ).fetchall()
    finally:
        conn.close()
    output = []
    for row in rows:
        item = dict(row)
        item["metrics"] = json.loads(item.pop("metrics_json"))
        item["checks"] = json.loads(item.pop("checks_json"))
        item["failure_reasons"] = json.loads(
            item.pop("failure_reasons_json")
        )
        output.append(item)
    return output


def group_for_ids(ids: list[str], db: Path = OUT_DB) -> dict[str, str]:
    if not ids:
        return {}
    conn = _connect(db, readonly=True)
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
    return {
        row["canonical_id"]: classify_volatility(row["annual_vol"])
        for row in rows
    }


def compare_group_portfolios(
    max_products: int = 10,
    db: Path = OUT_DB,
) -> dict:
    latest = latest_group_runs(db)
    config = MetricConfig()
    conn = _connect(db, readonly=True)
    try:
        stress = conn.execute(
            """
            SELECT trade_date FROM market_regimes
            WHERE method='independent_all_share_trailing_104w_q20'
              AND is_proxy=0 AND regime='stress'
            """
        ).fetchall()
        stress_dates = {row["trade_date"] for row in stress}
    finally:
        conn.close()
    comparisons = []
    for run in latest["groups"]:
        group_type = run["group_type"]
        candidates = latest_group_candidates(
            group_type,
            limit=max_products,
            db=db,
        )
        ids = [item["canonical_id"] for item in candidates]
        metrics = None
        stress_mean = None
        if len(ids) >= 2:
            returns = primary_weekly_returns(ids).dropna(how="any")
            if len(returns) >= 12:
                weights = np.repeat(1 / len(ids), len(ids))
                portfolio_returns = returns.to_numpy() @ weights
                metrics = _metric_payload(portfolio_returns, 0.0, config)
                dates = returns.index.strftime("%Y-%m-%d")
                stressed = portfolio_returns[dates.isin(stress_dates)]
                stress_mean = (
                    float(np.mean(stressed)) if len(stressed) else None
                )
        comparisons.append({
            "group_type": group_type,
            "group_label": GROUP_LABELS[group_type],
            "run_id": run["run_id"],
            "passed_count": run["passed_count"],
            "products_used": len(ids),
            "metrics": metrics,
            "independent_market_stress_mean_week": stress_mean,
        })
    by_group = {item["group_type"]: item for item in comparisons}

    def marginal(high: str, low: str) -> float | None:
        upper = by_group.get(high, {}).get("metrics")
        lower = by_group.get(low, {}).get("metrics")
        if not upper or not lower:
            return None
        denominator = upper["annual_vol"] - lower["annual_vol"]
        return (
            float((upper["annual_return"] - lower["annual_return"]) / denominator)
            if denominator > 1e-12
            else None
        )

    return {
        "comparisons": comparisons,
        "marginal_geometric_compensation": {
            "mid_vs_low": marginal("mid", "low"),
            "high_vs_low": marginal("high", "low"),
            "high_vs_mid": marginal("high", "mid"),
        },
        "warning": "比较使用各组最新筛选的前若干合格产品等权组合；不是未来收益预测。",
    }


def export_run_csv(run_id: str, db: Path = OUT_DB) -> tuple[str, str]:
    run = get_screening_run(run_id, db=db, limit=5000)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "preset_name", "group_type", "canonical_id", "display_name",
        "status", "rank", "annual_return", "annual_vol", "sharpe",
        "max_drawdown", "es95_loss", "es99_loss", "weekly_obs",
        "skew", "excess_kurtosis", "data_quality_grade", "failure_reasons",
    ])
    for item in run["results"]:
        metric = item["metrics"]
        writer.writerow([
            run["preset_name"], run["group_type"], item["canonical_id"],
            metric.get("display_name"), item["status"], item["rank"],
            metric.get("annual_return"), metric.get("annual_vol"),
            metric.get("sharpe"), metric.get("max_drawdown"),
            metric.get("es95_loss"), metric.get("es99_loss"),
            metric.get("weekly_obs"), metric.get("skew"),
            metric.get("excess_kurtosis"), metric.get("data_quality_grade"),
            "；".join(item["failure_reasons"]),
        ])
    filename = f"screening_{run['group_type']}_{run_id}.csv"
    return filename, buffer.getvalue()
