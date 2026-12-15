"""Versioned, auditable candidate-pool construction for portfolio research."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .integrate import OUT_DB
from .migrations import CURRENT_SCHEMA_VERSION, ensure_schema


VOLATILITY_LAYERS = ("low", "mid", "high")
LAYER_LABELS = {
    "low": "低波",
    "mid": "中波",
    "high": "高波",
    "out_of_range": "超范围",
    "unclassified": "未分类",
}
DECISION_LABELS = {
    "selected": "入选",
    "rejected": "淘汰",
}

DEFAULT_PARAMETERS: dict[str, Any] = {
    "allowed_quality_grades": ["A", "B"],
    "min_years": 2.0,
    "min_weekly_obs": 104,
    "min_analysis_obs": 24,
    "max_zero_return_rate": 0.70,
    "max_long_gap_rate": 0.40,
    "exclude_smoothing": True,
    "exclude_concentration": True,
    "vol_low_max": 0.08,
    "vol_mid_max": 0.15,
    "vol_high_max": 0.25,
    "max_per_group_layer": 30,
    "max_total_candidates": 120,
    "max_per_family": 2,
    "max_per_manager": 2,
    "max_strategy_share": 0.45,
}

_SHARE_SUFFIX = re.compile(
    r"(?:[-_（( ]?(?:A|B|C|D|E|I|R|Y|X)类(?:份额)?|"
    r"[-_（( ]?(?:A|B|C|D|E|I|R|Y|X)份额?|"
    r"[-_ ](?:A|B|C|D|E|I|R|Y|X))$",
    re.IGNORECASE,
)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _safe_json(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(key): _safe_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_json(item) for item in value]
    return value


def _json_dump(value: Any) -> str:
    return json.dumps(
        _safe_json(value),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )


def _as_float(value: Any, default: float | None = None) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        number = int(value)
        return number
    except (TypeError, ValueError):
        return default


def normalize_parameters(
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and fill candidate-pool parameters."""
    raw = dict(parameters or {})
    result = dict(DEFAULT_PARAMETERS)
    result.update(raw)

    grades = result.get("allowed_quality_grades", ["A", "B"])
    if isinstance(grades, str):
        grades = [item.strip() for item in grades.split(",") if item.strip()]
    grades = sorted(
        {
            str(item).upper()
            for item in grades
            if str(item).upper() in {"A", "B", "C", "D"}
        }
    )
    if not grades:
        raise ValueError("allowed_quality_grades 不能为空")
    result["allowed_quality_grades"] = grades

    numeric_ranges = {
        "min_years": (0.0, 100.0),
        "min_weekly_obs": (0.0, 10000.0),
        "min_analysis_obs": (0.0, 10000.0),
        "max_zero_return_rate": (0.0, 1.0),
        "max_long_gap_rate": (0.0, 1.0),
        "vol_low_max": (0.001, 2.0),
        "vol_mid_max": (0.001, 2.0),
        "vol_high_max": (0.001, 5.0),
        "max_strategy_share": (0.05, 1.0),
    }
    for key, (minimum, maximum) in numeric_ranges.items():
        value = _as_float(result.get(key))
        if value is None or not minimum <= value <= maximum:
            raise ValueError(f"{key} 必须在 {minimum} 到 {maximum} 之间")
        result[key] = value

    integer_ranges = {
        "max_per_group_layer": (1, 500),
        "max_total_candidates": (2, 1000),
        "max_per_family": (1, 100),
        "max_per_manager": (1, 100),
    }
    for key, (minimum, maximum) in integer_ranges.items():
        value = _as_int(result.get(key), minimum)
        if not minimum <= value <= maximum:
            raise ValueError(f"{key} 必须在 {minimum} 到 {maximum} 之间")
        result[key] = value

    if not (
        result["vol_low_max"]
        < result["vol_mid_max"]
        < result["vol_high_max"]
    ):
        raise ValueError("波动率阈值必须满足：低波上限 < 中波上限 < 高波上限")

    for key in ("exclude_smoothing", "exclude_concentration"):
        result[key] = bool(result.get(key))
    return result


def _volatility_layer(value: float | None, parameters: dict[str, Any]) -> str:
    if value is None or value < 0:
        return "unclassified"
    if value <= parameters["vol_low_max"]:
        return "low"
    if value <= parameters["vol_mid_max"]:
        return "mid"
    if value <= parameters["vol_high_max"]:
        return "high"
    return "out_of_range"


def _normalized_share_name(value: str) -> str:
    text = re.sub(r"\s+", "", value or "").upper()
    previous = None
    while text and text != previous:
        previous = text
        text = _SHARE_SUFFIX.sub("", text)
    return text or re.sub(r"\s+", "", value or "").upper()


def _duplicate_group(row: dict[str, Any]) -> str:
    base = _normalized_share_name(
        str(row.get("full_name") or row.get("display_name") or row["global_id"])
    )
    family = str(row.get("fund_family") or row.get("company") or "")
    return f"{row['asset_class']}|{family}|{base}"


def _comparable_group(row: dict[str, Any]) -> str:
    strategy = str(row.get("strategy") or "").strip()
    if not strategy:
        candidates = (
            row.get("strategy_l1"),
            row.get("strategy_l2"),
        )
        strategy = next(
            (
                str(value).strip()
                for value in candidates
                if value and not re.fullmatch(r"\d+(?:\.0+)?", str(value).strip())
            ),
            "未分类",
        )
    return f"{row['asset_class']}|{strategy}"


def _quality_reasons(
    row: dict[str, Any],
    parameters: dict[str, Any],
) -> list[str]:
    reasons: list[str] = []
    grade = str(row.get("data_quality_grade") or "").upper()
    if not grade:
        reasons.append("缺少数据质量等级")
    elif grade not in parameters["allowed_quality_grades"]:
        reasons.append(f"数据质量 {grade} 不在允许范围")

    required = (
        "annual_return",
        "annual_vol",
        "sharpe",
        "max_drawdown",
        "es95_loss",
    )
    missing = [key for key in required if row.get(key) is None]
    if missing:
        reasons.append("关键风险收益指标缺失：" + "、".join(missing))

    years = _as_float(row.get("years"))
    if years is None or years < parameters["min_years"]:
        reasons.append(
            f"历史不足 {parameters['min_years']:.1f} 年"
        )
    weekly_obs = _as_int(row.get("weekly_obs"), 0)
    if weekly_obs < parameters["min_weekly_obs"]:
        reasons.append(
            f"周观测不足 {parameters['min_weekly_obs']}"
        )
    analysis_obs = _as_int(row.get("analysis_obs"), 0)
    if analysis_obs < parameters["min_analysis_obs"]:
        reasons.append(
            f"分析观测不足 {parameters['min_analysis_obs']}"
        )

    zero_rate = _as_float(row.get("zero_return_rate"), 0.0) or 0.0
    if zero_rate > parameters["max_zero_return_rate"]:
        reasons.append(
            f"零收益比例 {zero_rate:.1%} 超过上限"
        )
    long_gap = _as_float(row.get("long_gap_rate"), 0.0) or 0.0
    if long_gap > parameters["max_long_gap_rate"]:
        reasons.append(
            f"超长披露间隔比例 {long_gap:.1%} 超过上限"
        )
    if parameters["exclude_smoothing"] and row.get("smoothing_flag"):
        reasons.append("触发估值平滑风险")
    if (
        parameters["exclude_concentration"]
        and row.get("concentration_flag")
    ):
        reasons.append("收益集中度过高")
    return reasons


def _dominates(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_values = (
        left["annual_return"],
        -left["annual_vol"],
        left["max_drawdown"],
        -left["es95_loss"],
    )
    right_values = (
        right["annual_return"],
        -right["annual_vol"],
        right["max_drawdown"],
        -right["es95_loss"],
    )
    return all(a >= b for a, b in zip(left_values, right_values)) and any(
        a > b for a, b in zip(left_values, right_values)
    )


def _rank_key(row: dict[str, Any]) -> tuple:
    quality_rank = {"A": 0, "B": 1, "C": 2, "D": 3}.get(
        str(row.get("data_quality_grade") or "").upper(),
        9,
    )
    return (
        quality_rank,
        -(_as_float(row.get("sharpe"), -999.0) or -999.0),
        -(_as_float(row.get("annual_return"), -999.0) or -999.0),
        -(_as_float(row.get("max_drawdown"), -999.0) or -999.0),
        _as_float(row.get("annual_vol"), 999.0) or 999.0,
        str(row.get("display_name") or row["global_id"]),
    )


def _parquet_metrics(row: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "display_name",
        "start_date",
        "end_date",
        "years",
        "nav_count",
        "weekly_obs",
        "analysis_obs",
        "annual_return",
        "annual_vol",
        "sharpe",
        "sortino",
        "calmar",
        "max_drawdown",
        "es95_loss",
        "es99_loss",
        "skew",
        "excess_kurtosis",
        "zero_return_rate",
        "autocorr1",
        "long_gap_rate",
        "cagr_ex_best_1",
        "best_1w_share",
        "smoothing_flag",
        "concentration_flag",
        "data_quality_grade",
        "data_quality_reasons_json",
        "primary_source",
    )
    return {key: row.get(key) for key in keys}


def _load_rows(
    conn: sqlite3.Connection,
    universe_scope: str,
) -> list[dict[str, Any]]:
    where = ""
    values: list[Any] = []
    if universe_scope in {"public", "private"}:
        where = "WHERE m.asset_class=?"
        values.append(universe_scope)
    elif universe_scope != "all":
        raise ValueError("universe_scope 必须为 public/private/all")
    rows = conn.execute(
        f"""
        SELECT m.global_id,m.asset_class,m.display_name,m.strategy,m.company,
               m.manager,m.primary_source,m.primary_quality,m.nav_count,
               m.weekly_obs,m.analysis_obs,m.start_date,m.end_date,m.years,
               m.annual_return,m.annual_vol,m.sharpe,m.sortino,m.calmar,
               m.max_drawdown,m.es95_loss,m.es99_loss,m.skew,
               m.excess_kurtosis,m.zero_return_rate,m.autocorr1,
               m.long_gap_rate,m.cagr_ex_best_1,m.best_1w_share,
               m.smoothing_flag,m.concentration_flag,m.data_quality_grade,
               m.data_quality_reasons_json,m.computed_at,m.metric_version,
               c.full_name,c.strategy_l1,c.strategy_l2,c.fund_family
        FROM instrument_metric_snapshot m
        JOIN instrument_catalog c ON c.global_id=m.global_id
        {where}
        """,
        values,
    ).fetchall()
    return [dict(row) for row in rows]


def _data_snapshot(
    conn: sqlite3.Connection,
    universe_scope: str,
) -> tuple[str, str, str]:
    where = ""
    values: list[Any] = []
    if universe_scope in {"public", "private"}:
        where = "WHERE m.asset_class=?"
        values.append(universe_scope)
    row = conn.execute(
        f"""
        SELECT COUNT(*),MAX(m.end_date),MAX(m.metric_version),
               MAX(m.computed_at),MAX(c.updated_at)
        FROM instrument_metric_snapshot m
        JOIN instrument_catalog c ON c.global_id=m.global_id
        {where}
        """,
        values,
    ).fetchone()
    fingerprint_source = "|".join(str(value or "") for value in row)
    fingerprint = hashlib.sha256(
        fingerprint_source.encode("utf-8")
    ).hexdigest()[:20]
    return fingerprint, str(row[1] or ""), str(row[2] or "")


def _summary_for_rows(
    rows: list[dict[str, Any]],
    selected: list[dict[str, Any]],
    pareto_passed: int,
    quality_passed: int,
) -> dict[str, Any]:
    rejected_by_stage = Counter(
        row["decision_stage"]
        for row in rows
        if row["decision"] == "rejected"
    )
    rejected_by_reason: Counter[str] = Counter()
    for row in rows:
        if row["decision"] == "rejected":
            rejected_by_reason.update(row["reasons"])

    def count_selected(key: str) -> dict[str, int]:
        return dict(
            sorted(
                Counter(str(row.get(key) or "未分类") for row in selected).items()
            )
        )

    return {
        "evaluated_count": len(rows),
        "quality_passed_count": quality_passed,
        "pareto_passed_count": pareto_passed,
        "selected_count": len(selected),
        "rejected_count": len(rows) - len(selected),
        "selected_by_domain": count_selected("asset_class"),
        "selected_by_layer": count_selected("volatility_layer"),
        "selected_by_strategy": count_selected("strategy"),
        "selected_by_family": count_selected("fund_family"),
        "selected_by_manager": count_selected("manager"),
        "rejected_by_stage": dict(sorted(rejected_by_stage.items())),
        "rejected_by_reason": dict(
            rejected_by_reason.most_common(30)
        ),
        "layer_labels": LAYER_LABELS,
    }


def build_candidate_pool(
    name: str = "",
    universe_scope: str = "all",
    parameters: dict[str, Any] | None = None,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    """Build and persist one immutable candidate-pool snapshot."""
    universe_scope = str(universe_scope or "all").lower()
    if universe_scope not in {"public", "private", "all"}:
        raise ValueError("universe_scope 必须为 public/private/all")
    normalized = normalize_parameters(parameters)
    conn = sqlite3.connect(str(db), timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        ensure_schema(conn)
        raw_rows = _load_rows(conn, universe_scope)
        fingerprint, data_cutoff, metric_version = _data_snapshot(
            conn,
            universe_scope,
        )
        if not raw_rows:
            raise ValueError("统一产品库没有可筛选的指标数据")

        items: dict[str, dict[str, Any]] = {}
        for raw in raw_rows:
            comparable_group = _comparable_group(raw)
            layer = _volatility_layer(
                _as_float(raw.get("annual_vol")),
                normalized,
            )
            row = dict(raw)
            row.update(
                {
                    "comparable_group": comparable_group,
                    "duplicate_group": _duplicate_group(raw),
                    "volatility_layer": layer,
                    "decision": "rejected",
                    "decision_stage": "quality",
                    "reasons": [],
                    "rank": None,
                }
            )
            row["reasons"] = _quality_reasons(raw, normalized)
            if not row["reasons"]:
                row["decision_stage"] = (
                    "volatility_range"
                    if layer == "out_of_range"
                    else "pareto"
                )
                if layer == "out_of_range":
                    row["reasons"] = [
                        f"年化波动超过高波上限 {normalized['vol_high_max']:.1%}"
                    ]
            items[row["global_id"]] = row

        quality_passed = [
            row
            for row in items.values()
            if not row["reasons"] and row["decision_stage"] == "pareto"
        ]

        by_group_layer: dict[tuple[str, str], list[dict[str, Any]]] = (
            defaultdict(list)
        )
        for row in quality_passed:
            by_group_layer[
                (row["comparable_group"], row["volatility_layer"])
            ].append(row)

        pareto_passed: list[dict[str, Any]] = []
        for rows in by_group_layer.values():
            ordered = sorted(rows, key=_rank_key)
            frontier: list[dict[str, Any]] = []
            for row in ordered:
                dominators = [
                    kept for kept in frontier if _dominates(kept, row)
                ]
                if dominators:
                    dominator = min(dominators, key=_rank_key)
                    row["decision_stage"] = "pareto"
                    row["reasons"] = [
                        "被同组同波动层产品 Pareto 支配："
                        + str(dominator.get("display_name") or dominator["global_id"])
                    ]
                    continue
                frontier = [
                    kept for kept in frontier if not _dominates(row, kept)
                ]
                frontier.append(row)
            for row in frontier:
                row["decision_stage"] = "deduplication"
                pareto_passed.append(row)

        # Share classes are compared after quality and Pareto filtering.
        eligible: list[dict[str, Any]] = []
        for group_key, rows in by_group_layer.items():
            seen_duplicates: dict[str, dict[str, Any]] = {}
            for row in sorted(
                (item for item in rows if item["decision_stage"] == "deduplication"),
                key=_rank_key,
            ):
                existing = seen_duplicates.get(row["duplicate_group"])
                if existing is not None:
                    row["decision_stage"] = "duplicate"
                    row["reasons"] = [
                        "疑似同一产品的其他份额类别；保留 "
                        + str(existing.get("display_name") or existing["global_id"])
                    ]
                    continue
                seen_duplicates[row["duplicate_group"]] = row
                row["decision_stage"] = "group_cap"
                eligible.append(row)

        eligible_by_group: dict[tuple[str, str], list[dict[str, Any]]] = (
            defaultdict(list)
        )
        for row in eligible:
            eligible_by_group[
                (row["comparable_group"], row["volatility_layer"])
            ].append(row)

        selection_queues: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for group_key, rows in eligible_by_group.items():
            ordered = sorted(rows, key=_rank_key)
            for row in ordered[normalized["max_per_group_layer"]:]:
                row["decision_stage"] = "group_cap"
                row["reasons"] = [
                    f"超过同组同波动层候选上限 {normalized['max_per_group_layer']}"
                ]
            selection_queues[group_key] = ordered[
                : normalized["max_per_group_layer"]
            ]

        selected: list[dict[str, Any]] = []
        family_counts: Counter[str] = Counter()
        manager_counts: Counter[str] = Counter()
        strategy_counts: Counter[str] = Counter()
        strategy_limit = max(
            1,
            math.floor(
                normalized["max_total_candidates"]
                * normalized["max_strategy_share"]
            ),
        )
        domain_groups: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for group_key in sorted(selection_queues):
            domain_groups[group_key[0].split("|", 1)[0]].append(group_key)
        domain_order = (
            ("public", "private")
            if universe_scope == "all"
            else (universe_scope,)
        )
        group_cursors = {domain: 0 for domain in domain_order}
        while len(selected) < normalized["max_total_candidates"]:
            made_selection = False
            for domain in domain_order:
                groups = domain_groups.get(domain, [])
                if not groups:
                    continue
                attempts = 0
                domain_selected = False
                while (
                    attempts < len(groups)
                    and not domain_selected
                ):
                    cursor = group_cursors[domain]
                    group_key = groups[cursor % len(groups)]
                    group_cursors[domain] = cursor + 1
                    attempts += 1
                    queue = selection_queues[group_key]
                    while queue:
                        row = queue.pop(0)
                        family = str(
                            row.get("fund_family")
                            or row.get("company")
                            or row["global_id"]
                        )
                        strategy = str(row.get("strategy") or "未分类")
                        manager = str(
                            row.get("manager")
                            or row.get("company")
                            or "未知经理"
                        )
                        if (
                            family_counts[family]
                            >= normalized["max_per_family"]
                        ):
                            row["decision_stage"] = "family_cap"
                            row["reasons"] = [
                                "同一基金家族超过 "
                                f"{normalized['max_per_family']} 只"
                            ]
                            continue
                        if (
                            manager_counts[manager]
                            >= normalized["max_per_manager"]
                        ):
                            row["decision_stage"] = "manager_cap"
                            row["reasons"] = [
                                "同一经理超过 "
                                f"{normalized['max_per_manager']} 只"
                            ]
                            continue
                        if strategy_counts[strategy] >= strategy_limit:
                            row["decision_stage"] = "strategy_cap"
                            row["reasons"] = [
                                "同策略名额已达 "
                                f"{normalized['max_strategy_share']:.0%}"
                            ]
                            continue
                        row["decision"] = "selected"
                        row["decision_stage"] = "selected"
                        row["reasons"] = [
                            "通过净值质量、可比分组、波动层和 Pareto 准入"
                        ]
                        row["rank"] = len(selected) + 1
                        selected.append(row)
                        family_counts[family] += 1
                        manager_counts[manager] += 1
                        strategy_counts[strategy] += 1
                        domain_selected = True
                        made_selection = True
                        break
                if len(selected) >= normalized["max_total_candidates"]:
                    break
            if not made_selection:
                break

        if len(selected) >= normalized["max_total_candidates"]:
            selected_ids = {row["global_id"] for row in selected}
            for row in items.values():
                if (
                    row["global_id"] not in selected_ids
                    and row["decision_stage"] == "group_cap"
                    and not row["reasons"]
                ):
                    row["decision_stage"] = "total_cap"
                    row["reasons"] = [
                        f"达到全池候选上限 {normalized['max_total_candidates']}"
                    ]
        else:
            selected_ids = {row["global_id"] for row in selected}
            for row in items.values():
                if (
                    row["global_id"] not in selected_ids
                    and row["decision_stage"] == "group_cap"
                    and not row["reasons"]
                ):
                    row["decision_stage"] = "selection_queue"
                    row["reasons"] = [
                        "通过前置筛选，但未进入本轮最终候选名额"
                    ]

        group_summary: dict[tuple[str, str], dict[str, Any]] = {}
        for group_key in (
            set(by_group_layer)
            | set(eligible_by_group)
            | set(selection_queues)
        ):
            all_rows = [
                row
                for row in items.values()
                if (
                    row["comparable_group"] == group_key[0]
                    and row["volatility_layer"] == group_key[1]
                )
            ]
            passed_quality = [
                row
                for row in all_rows
                if row["decision_stage"]
                not in {"quality", "volatility_range"}
                and not any(
                    reason.startswith("年化波动超过")
                    for reason in row["reasons"]
                )
            ]
            passed_pareto = [
                row
                for row in all_rows
                if row["decision_stage"]
                not in {"quality", "volatility_range", "pareto"}
            ]
            selected_rows = [
                row for row in all_rows if row["decision"] == "selected"
            ]
            vol_values = sorted(
                value
                for value in (
                    _as_float(row.get("annual_vol")) for row in all_rows
                )
                if value is not None
            )
            median_vol = (
                vol_values[len(vol_values) // 2] if vol_values else None
            )
            if group_key[1] == "low":
                thresholds = (0.0, normalized["vol_low_max"])
            elif group_key[1] == "mid":
                thresholds = (
                    normalized["vol_low_max"],
                    normalized["vol_mid_max"],
                )
            elif group_key[1] == "high":
                thresholds = (
                    normalized["vol_mid_max"],
                    normalized["vol_high_max"],
                )
            else:
                thresholds = (
                    normalized["vol_high_max"],
                    float("inf"),
                )
            group_summary[group_key] = {
                "evaluated_count": len(all_rows),
                "quality_passed_count": len(passed_quality),
                "pareto_passed_count": len(passed_pareto),
                "selected_count": len(selected_rows),
                "threshold_low": thresholds[0],
                "threshold_high": thresholds[1],
                "median_vol": median_vol,
            }

        summary = _summary_for_rows(
            list(items.values()),
            selected,
            len(pareto_passed),
            len(quality_passed),
        )
        summary["group_count"] = len(group_summary)
        summary["strategy_limit"] = strategy_limit
        summary["parameter_version"] = "candidate-pool-v1"
        comparison_plan = (
            "先按公募/私募与一级策略建立可比组，再在组内按波动层筛选；"
            "不得跨策略直接用同一波动门槛排名。全市场门槛保留为兜底。"
        )
        summary["comparison_plan"] = comparison_plan

        created_at = _now()
        cursor = conn.execute(
            """
            INSERT INTO candidate_pool_runs(
              name,universe_scope,status,parameters_json,thresholds_json,
              metric_version,schema_version,data_cutoff,data_fingerprint,
              evaluated_count,quality_passed_count,pareto_passed_count,
              selected_count,summary_json,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                name.strip()
                or f"候选池 {created_at.replace('T', ' ')[:16]}",
                universe_scope,
                "success",
                _json_dump(normalized),
                _json_dump(
                    {
                        "vol_low_max": normalized["vol_low_max"],
                        "vol_mid_max": normalized["vol_mid_max"],
                        "vol_high_max": normalized["vol_high_max"],
                    }
                ),
                metric_version,
                CURRENT_SCHEMA_VERSION,
                data_cutoff,
                fingerprint,
                len(items),
                len(quality_passed),
                len(pareto_passed),
                len(selected),
                _json_dump(summary),
                created_at,
            ),
        )
        run_id = int(cursor.lastrowid)
        conn.executemany(
            """
            INSERT INTO candidate_pool_groups(
              run_id,comparable_group,volatility_layer,evaluated_count,
              quality_passed_count,pareto_passed_count,selected_count,
              threshold_low,threshold_high,median_vol,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    run_id,
                    group_key[0],
                    group_key[1],
                    values["evaluated_count"],
                    values["quality_passed_count"],
                    values["pareto_passed_count"],
                    values["selected_count"],
                    values["threshold_low"],
                    values["threshold_high"],
                    values["median_vol"],
                    created_at,
                )
                for group_key, values in sorted(group_summary.items())
            ],
        )
        conn.executemany(
            """
            INSERT INTO candidate_pool_items(
              run_id,global_id,asset_class,strategy,company,manager,
              fund_family,comparable_group,duplicate_group,volatility_layer,
              decision,decision_stage,reasons_json,rank,metrics_json,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    run_id,
                    row["global_id"],
                    row["asset_class"],
                    row.get("strategy") or "未分类",
                    row.get("company"),
                    row.get("manager"),
                    row.get("fund_family") or row.get("company") or "未知",
                    row["comparable_group"],
                    row["duplicate_group"],
                    row["volatility_layer"],
                    row["decision"],
                    row["decision_stage"],
                    _json_dump(row["reasons"]),
                    row["rank"],
                    _json_dump(_parquet_metrics(row)),
                    created_at,
                )
                for row in items.values()
            ],
        )
        conn.commit()
        return get_candidate_pool_run(run_id, db)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_candidate_pool_runs(
    limit: int = 20,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 100))
    conn = sqlite3.connect(str(db), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        ensure_schema(conn)
        rows = conn.execute(
            """
            SELECT * FROM candidate_pool_runs
            ORDER BY run_id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    runs = []
    for row in rows:
        item = dict(row)
        item["parameters"] = json.loads(item.pop("parameters_json"))
        item["thresholds"] = json.loads(item.pop("thresholds_json"))
        item["summary"] = json.loads(item.pop("summary_json"))
        runs.append(item)
    return {"runs": runs}


def get_candidate_pool_run(
    run_id: int,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    conn = sqlite3.connect(str(db), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM candidate_pool_runs WHERE run_id=?",
            (int(run_id),),
        ).fetchone()
        if row is None:
            raise KeyError(int(run_id))
        groups = conn.execute(
            """
            SELECT * FROM candidate_pool_groups
            WHERE run_id=?
            ORDER BY comparable_group,volatility_layer
            """,
            (int(run_id),),
        ).fetchall()
    finally:
        conn.close()
    result = dict(row)
    result["parameters"] = json.loads(result.pop("parameters_json"))
    result["thresholds"] = json.loads(result.pop("thresholds_json"))
    result["summary"] = json.loads(result.pop("summary_json"))
    result["groups"] = [dict(group) for group in groups]
    return result


def query_candidate_pool_items(
    run_id: int,
    decision: str = "",
    asset_class: str = "",
    volatility_layer: str = "",
    strategy: str = "",
    q: str = "",
    page: int = 1,
    size: int = 100,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    get_candidate_pool_run(run_id, db)
    clauses = ["i.run_id=?"]
    values: list[Any] = [int(run_id)]
    if decision:
        if decision not in {"selected", "rejected"}:
            raise ValueError("decision 必须为 selected 或 rejected")
        clauses.append("i.decision=?")
        values.append(decision)
    if asset_class:
        if asset_class not in {"public", "private"}:
            raise ValueError("asset_class 必须为 public 或 private")
        clauses.append("i.asset_class=?")
        values.append(asset_class)
    if volatility_layer:
        if volatility_layer not in LAYER_LABELS:
            raise ValueError("无效波动层")
        clauses.append("i.volatility_layer=?")
        values.append(volatility_layer)
    if strategy:
        clauses.append("i.strategy=?")
        values.append(strategy)
    if q.strip():
        clauses.append(
            "(json_extract(i.metrics_json,'$.display_name') LIKE ? "
            "OR i.company LIKE ? OR i.manager LIKE ?)"
        )
        keyword = f"%{q.strip()}%"
        values.extend([keyword, keyword, keyword])
    page = max(1, int(page))
    size = max(10, min(int(size), 500))
    where = " AND ".join(clauses)
    conn = sqlite3.connect(str(db), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        total = conn.execute(
            f"SELECT COUNT(*) FROM candidate_pool_items i WHERE {where}",
            values,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT i.* FROM candidate_pool_items i
            WHERE {where}
            ORDER BY
              CASE WHEN i.decision='selected' THEN 0 ELSE 1 END,
              COALESCE(i.rank,2147483647),
              i.asset_class,i.comparable_group,i.volatility_layer,
              json_extract(i.metrics_json,'$.sharpe') DESC
            LIMIT ? OFFSET ?
            """,
            values + [size, (page - 1) * size],
        ).fetchall()
    finally:
        conn.close()
    items = []
    for row in rows:
        item = dict(row)
        item["reasons"] = json.loads(item.pop("reasons_json"))
        item["metrics"] = json.loads(item.pop("metrics_json"))
        item["layer_label"] = LAYER_LABELS.get(
            item["volatility_layer"],
            item["volatility_layer"],
        )
        item["decision_label"] = DECISION_LABELS.get(
            item["decision"],
            item["decision"],
        )
        items.append(item)
    return {
        "run_id": int(run_id),
        "total": total,
        "page": page,
        "size": size,
        "rows": items,
    }


def _load_all_pool_items(
    run_id: int,
    db: Path,
) -> dict[str, dict[str, Any]]:
    conn = sqlite3.connect(str(db), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT * FROM candidate_pool_items
            WHERE run_id=?
            ORDER BY global_id
            """,
            (int(run_id),),
        ).fetchall()
    finally:
        conn.close()
    output: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        item["reasons"] = json.loads(item.pop("reasons_json"))
        item["metrics"] = json.loads(item.pop("metrics_json"))
        output[item["global_id"]] = item
    return output


def _diff_member_view(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    metrics = item.get("metrics") or {}
    return {
        "global_id": item["global_id"],
        "display_name": metrics.get("display_name") or item["global_id"],
        "asset_class": item["asset_class"],
        "strategy": item["strategy"],
        "volatility_layer": item["volatility_layer"],
        "comparable_group": item["comparable_group"],
        "decision": item["decision"],
        "decision_stage": item["decision_stage"],
        "rank": item.get("rank"),
        "data_quality_grade": metrics.get("data_quality_grade"),
        "annual_return": metrics.get("annual_return"),
        "annual_vol": metrics.get("annual_vol"),
        "sharpe": metrics.get("sharpe"),
        "max_drawdown": metrics.get("max_drawdown"),
        "es95_loss": metrics.get("es95_loss"),
        "reasons": item.get("reasons") or [],
    }


def diff_candidate_pools(
    base_run_id: int,
    compare_run_id: int,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    """Compare two frozen candidate-pool snapshots without mutating either."""
    base_run = get_candidate_pool_run(base_run_id, db)
    compare_run = get_candidate_pool_run(compare_run_id, db)
    base = _load_all_pool_items(base_run_id, db)
    compare = _load_all_pool_items(compare_run_id, db)
    base_selected = {
        global_id
        for global_id, item in base.items()
        if item["decision"] == "selected"
    }
    compare_selected = {
        global_id
        for global_id, item in compare.items()
        if item["decision"] == "selected"
    }
    added_ids = sorted(compare_selected - base_selected)
    removed_ids = sorted(base_selected - compare_selected)
    retained_ids = sorted(base_selected & compare_selected)
    added = [_diff_member_view(compare[global_id]) for global_id in added_ids]
    removed = [_diff_member_view(base[global_id]) for global_id in removed_ids]

    metric_keys = (
        "annual_return",
        "annual_vol",
        "sharpe",
        "max_drawdown",
        "es95_loss",
    )
    changes: list[dict[str, Any]] = []
    counts = Counter()
    for global_id in retained_ids:
        left = base[global_id]
        right = compare[global_id]
        left_metrics = left.get("metrics") or {}
        right_metrics = right.get("metrics") or {}
        change_types: list[str] = []
        if left["volatility_layer"] != right["volatility_layer"]:
            change_types.append("volatility_layer")
        if left["strategy"] != right["strategy"]:
            change_types.append("strategy")
        if left["decision_stage"] != right["decision_stage"]:
            change_types.append("decision_stage")
        if left_metrics.get("data_quality_grade") != right_metrics.get(
            "data_quality_grade"
        ):
            change_types.append("quality")
        if left.get("rank") != right.get("rank"):
            change_types.append("rank")
        metric_deltas: dict[str, float] = {}
        for key in metric_keys:
            before = _as_float(left_metrics.get(key))
            after = _as_float(right_metrics.get(key))
            if before is None or after is None:
                if before != after:
                    change_types.append("metrics")
                    metric_deltas[key] = (
                        (after - before)
                        if after is not None and before is not None
                        else 0.0
                    )
                continue
            delta = after - before
            metric_deltas[key] = delta
            if abs(delta) > 1e-12 and "metrics" not in change_types:
                change_types.append("metrics")
        if change_types:
            counts.update(change_types)
            changes.append(
                {
                    "global_id": global_id,
                    "display_name": right_metrics.get("display_name")
                    or global_id,
                    "change_types": change_types,
                    "base": _diff_member_view(left),
                    "compare": _diff_member_view(right),
                    "metric_deltas": metric_deltas,
                }
            )

    attribution: list[str] = []
    if base_run.get("parameters") != compare_run.get("parameters"):
        attribution.append("筛选参数或阈值发生变化")
    if base_run.get("data_fingerprint") != compare_run.get("data_fingerprint"):
        attribution.append("数据快照或指标计算版本发生变化")
    if base_run.get("metric_version") != compare_run.get("metric_version"):
        attribution.append("指标版本发生变化")
    if not attribution and (added_ids or removed_ids or changes):
        attribution.append("快照构建结果发生变化，需检查成员输入与执行环境")
    return {
        "base_run": {
            "run_id": base_run["run_id"],
            "name": base_run["name"],
            "data_cutoff": base_run.get("data_cutoff"),
            "data_fingerprint": base_run.get("data_fingerprint"),
            "selected_count": len(base_selected),
            "parameters": base_run.get("parameters"),
        },
        "compare_run": {
            "run_id": compare_run["run_id"],
            "name": compare_run["name"],
            "data_cutoff": compare_run.get("data_cutoff"),
            "data_fingerprint": compare_run.get("data_fingerprint"),
            "selected_count": len(compare_selected),
            "parameters": compare_run.get("parameters"),
        },
        "summary": {
            "base_selected": len(base_selected),
            "compare_selected": len(compare_selected),
            "added_count": len(added),
            "removed_count": len(removed),
            "retained_count": len(retained_ids),
            "changed_retained_count": len(changes),
            "volatility_layer_changes": counts["volatility_layer"],
            "strategy_changes": counts["strategy"],
            "decision_stage_changes": counts["decision_stage"],
            "quality_changes": counts["quality"],
            "rank_changes": counts["rank"],
            "metric_changes": counts["metrics"],
        },
        "attribution": attribution,
        "added": added,
        "removed": removed,
        "changes": changes,
    }
