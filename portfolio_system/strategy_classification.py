"""Phase 1 strategy classification, source-seeded review and history service."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .integrate import OUT_DB
from .migrations import ensure_schema
from .strategy_taxonomy import (
    STRATEGY_TYPE_CODES,
    STRATEGY_TYPES,
    TAXONOMY_VERSION,
)


API_VERSION = "v5"
CLASSIFICATION_METHOD_VERSION = "strategy-seed-v1.0"
MANUAL_REVIEW_METHOD_VERSION = "manual-review-v1.0"
CLASSIFICATION_SOURCES = ("AUTO_RULE", "MANUAL", "NONE")
CONFIDENCE_LEVELS = ("HIGH", "MEDIUM", "LOW", "INSUFFICIENT")
REVIEW_STATUSES = ("PENDING_REVIEW", "CONFIRMED")
IMPLICIT_REVIEW_STATUS = "UNCLASSIFIED"
_NUMERIC = re.compile(r"^\d+(?:\.0+)?$")


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now().astimezone().date().isoformat()


def _normalise_date(value: Any, *, default_today: bool = True) -> str | None:
    if value in (None, ""):
        return _today() if default_today else None
    text = str(value).strip()[:10]
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("日期格式必须为 YYYY-MM-DD") from exc
    return parsed.isoformat()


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


def _subtype_from_source(strategy_l2: Any) -> str | None:
    text = str(strategy_l2 or "").strip()
    if not text or _NUMERIC.match(text):
        return None
    return text[:200]


def classify_source_labels(
    strategy: Any,
    strategy_l1: Any,
    strategy_l2: Any,
) -> dict[str, Any]:
    """Map existing source labels into the V2.1 taxonomy.

    This is deliberately a source-seed, not a final judgement.  It never maps
    a label to HIGH confidence and leaves ambiguous labels as UNKNOWN.
    """
    strategy_text = str(strategy or "").strip()
    l1_text = str(strategy_l1 or "").strip()
    l2_text = str(strategy_l2 or "").strip()
    text = " ".join(
        value.lower()
        for value in (strategy_text, l1_text, l2_text)
        if value
    )

    def result(
        code: str,
        confidence: str,
        rule_code: str,
        reason: str,
    ) -> dict[str, Any]:
        return {
            "strategy_type": code,
            "strategy_subtype": (
                _subtype_from_source(l2_text)
                if code != "UNKNOWN"
                else None
            ),
            "classification_confidence": confidence,
            "rule_code": rule_code,
            "reason": reason,
            "source_labels": {
                "strategy": strategy_text or None,
                "strategy_l1": l1_text or None,
                "strategy_l2": l2_text or None,
            },
        }

    if not text:
        return result("UNKNOWN", "LOW", "no_source_label", "来源分类为空")
    if "统计套利" in text:
        return result(
            "STAT_ARB", "MEDIUM", "explicit_stat_arb", "来源标签明确为统计套利"
        )
    if "期权" in text or "波动率" in text:
        return result(
            "OPTIONS", "MEDIUM", "explicit_options", "来源标签明确为期权策略"
        )
    if "cta" in text or "管理期货" in text or "趋势跟踪" in text:
        if "主观" in text and "量化" not in text:
            return result(
                "UNKNOWN",
                "LOW",
                "subjective_cta_unmapped",
                "来源标签为主观 CTA，暂不自动归入量化 CTA",
            )
        if "趋势" in text:
            return result(
                "CTA_TREND",
                "MEDIUM",
                "explicit_cta_trend",
                "来源标签明确包含趋势跟踪",
            )
        if "量化" in text:
            return result(
                "CTA_MULTI",
                "MEDIUM",
                "explicit_quant_cta",
                "来源标签明确包含量化 CTA",
            )
        return result(
            "CTA_MULTI",
            "LOW",
            "cta_label_seed",
            "来源标签为 CTA，具体子类型待人工审核",
        )
    if "市场中性" in text or "股票对冲" in text or "股票多空" in text:
        if "市场中性" in text or "量化" in text:
            return result(
                "MARKET_NEUTRAL",
                "MEDIUM",
                "explicit_market_neutral",
                "来源标签明确为市场中性/量化对冲",
            )
        return result(
            "MARKET_NEUTRAL",
            "LOW",
            "hedged_equity_seed",
            "来源标签为股票对冲/多空，是否量化待人工审核",
        )
    if "套利" in text:
        return result(
            "QUANT_ARB",
            "MEDIUM",
            "explicit_arbitrage",
            "来源标签明确为套利策略",
        )
    if any(
        token in text
        for token in (
            "量化股多",
            "量化多头",
            "量化股票",
            "量化选股",
            "量化指增",
            "指数增强",
            "股票量化",
        )
    ):
        return result(
            "QUANT_LONG",
            "MEDIUM",
            "explicit_quant_long",
            "来源标签明确为量化多头/指增",
        )
    if any(
        token in text
        for token in ("量化固收", "固收量化", "量化债券", "量化债")
    ):
        return result(
            "QUANT_FIXED_INCOME",
            "MEDIUM",
            "explicit_quant_fixed_income",
            "来源标签明确为量化固收",
        )
    if "多策略" in text or "复合策略" in text:
        confidence = "MEDIUM" if "量化" in text else "LOW"
        return result(
            "MULTI_STRATEGY",
            confidence,
            "multi_strategy_seed",
            "来源标签为多策略/复合策略，仍需核验子策略构成",
        )
    if any(
        token in text
        for token in ("纯债", "固收+", "可转债", "债券", "转债")
    ):
        return result(
            "UNKNOWN",
            "LOW",
            "bond_label_not_quant_identified",
            "来源标签为固收/债券类别，未明确为量化固收",
        )
    if "主观" in text:
        return result(
            "UNKNOWN",
            "LOW",
            "subjective_label_unmapped",
            "来源标签为主观策略，暂不自动归入量化策略",
        )
    return result(
        "UNKNOWN",
        "LOW",
        "unmapped_source_label",
        "来源标签无法可靠映射到量化策略类型",
    )


def _taxonomy_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT code,name,description,sort_order,enabled,taxonomy_version
        FROM strategy_taxonomy
        WHERE enabled=1
        ORDER BY sort_order,code
        """
    ).fetchall()
    if rows:
        return [dict(row) for row in rows]
    return [
        {
            "code": str(item["code"]),
            "name": str(item["name"]),
            "description": str(item.get("description") or ""),
            "sort_order": int(item["sort_order"]),
            "enabled": 1,
            "taxonomy_version": TAXONOMY_VERSION,
        }
        for item in STRATEGY_TYPES
    ]


def list_taxonomy(db: Path = OUT_DB) -> dict[str, Any]:
    conn = _connect(db)
    try:
        rows = _taxonomy_rows(conn)
    finally:
        conn.close()
    return {
        "api_version": API_VERSION,
        "taxonomy_version": (
            rows[0].get("taxonomy_version")
            if rows
            else TAXONOMY_VERSION
        ),
        "taxonomy": rows,
    }


def _classification_payload(
    row: sqlite3.Row | dict[str, Any] | None,
    instrument_id: str,
    taxonomy: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if row is None:
        unknown = taxonomy.get("UNKNOWN", {})
        return {
            "instrument_id": instrument_id,
            "has_record": False,
            "version": 0,
            "strategy_type": "UNKNOWN",
            "strategy_type_name": unknown.get("name", "其他/未知"),
            "strategy_subtype": None,
            "classification_source": "NONE",
            "classification_confidence": "INSUFFICIENT",
            "review_status": IMPLICIT_REVIEW_STATUS,
            "classification_as_of": None,
            "classification_method_version": None,
            "source_strategy": None,
            "source_strategy_l1": None,
            "source_strategy_l2": None,
            "evidence": None,
            "reviewed_by": None,
            "review_note": None,
            "change_action": None,
            "previous": None,
            "created_at": None,
        }
    item = dict(row)
    classification_type = str(item.get("strategy_type") or "UNKNOWN")
    payload = {
        "instrument_id": instrument_id,
        "has_record": True,
        "version": int(item.get("version") or 0),
        "strategy_type": classification_type,
        "strategy_type_name": taxonomy.get(
            classification_type, {}
        ).get("name", classification_type),
        "strategy_subtype": item.get("strategy_subtype"),
        "classification_source": item.get("classification_source"),
        "classification_confidence": item.get("classification_confidence"),
        "review_status": item.get("review_status"),
        "classification_as_of": item.get("classification_as_of"),
        "classification_method_version": item.get(
            "classification_method_version"
        ),
        "source_strategy": item.get("source_strategy"),
        "source_strategy_l1": item.get("source_strategy_l1"),
        "source_strategy_l2": item.get("source_strategy_l2"),
        "evidence": _json_load(item.get("evidence_json")),
        "reviewed_by": item.get("reviewed_by"),
        "review_note": item.get("review_note"),
        "change_action": item.get("change_action"),
        "previous": _json_load(item.get("previous_json")),
        "created_at": item.get("created_at"),
    }
    return payload


def _taxonomy_map(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {row["code"]: row for row in _taxonomy_rows(conn)}


def get_current_classification(
    instrument_id: str,
    as_of_date: Any = None,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    cutoff = _normalise_date(as_of_date, default_today=False)
    conn = _connect(db)
    try:
        taxonomy = _taxonomy_map(conn)
        if cutoff is None:
            row = conn.execute(
                """
                SELECT * FROM strategy_classification_history
                WHERE instrument_id=?
                ORDER BY version DESC
                LIMIT 1
                """,
                (instrument_id,),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT * FROM strategy_classification_history
                WHERE instrument_id=? AND classification_as_of<=?
                ORDER BY version DESC
                LIMIT 1
                """,
                (instrument_id, cutoff),
            ).fetchone()
    finally:
        conn.close()
    return _classification_payload(row, instrument_id, taxonomy)


def get_classification_history(
    instrument_id: str,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    conn = _connect(db)
    try:
        exists = conn.execute(
            "SELECT 1 FROM instrument_catalog WHERE global_id=?",
            (instrument_id,),
        ).fetchone()
        if exists is None:
            raise KeyError(instrument_id)
        taxonomy = _taxonomy_map(conn)
        rows = conn.execute(
            """
            SELECT * FROM strategy_classification_history
            WHERE instrument_id=?
            ORDER BY version DESC
            """,
            (instrument_id,),
        ).fetchall()
    finally:
        conn.close()
    history = [
        _classification_payload(row, instrument_id, taxonomy)
        for row in rows
    ]
    current = history[0] if history else get_current_classification(
        instrument_id,
        db=db,
    )
    return {
        "api_version": API_VERSION,
        "instrument_id": instrument_id,
        "taxonomy_version": TAXONOMY_VERSION,
        "current": current,
        "history": history,
    }


def seed_strategy_classifications(
    instrument_ids: list[str] | None = None,
    classification_as_of: Any = None,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    """Seed source-label-based classifications for instruments without history."""
    effective_date = _normalise_date(classification_as_of)
    conn = _connect(db, readonly=False)
    created = 0
    skipped = 0
    missing: list[str] = []
    by_type: dict[str, int] = {}
    by_confidence: dict[str, int] = {}
    try:
        ensure_schema(conn)
        if instrument_ids:
            unique_ids = list(dict.fromkeys(str(item) for item in instrument_ids))
            placeholders = ",".join("?" for _ in unique_ids)
            rows = conn.execute(
                f"""
                SELECT global_id,strategy,strategy_l1,strategy_l2
                FROM instrument_catalog
                WHERE global_id IN ({placeholders})
                """,
                unique_ids,
            ).fetchall()
            found_ids = {row["global_id"] for row in rows}
            missing = [item for item in unique_ids if item not in found_ids]
        else:
            rows = conn.execute(
                """
                SELECT global_id,strategy,strategy_l1,strategy_l2
                FROM instrument_catalog
                ORDER BY asset_class,global_id
                """
            ).fetchall()
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT instrument_id FROM strategy_classification_history"
            ).fetchall()
        }
        now = _now()
        insert_rows = []
        for row in rows:
            instrument_id = row["global_id"]
            if instrument_id in existing:
                skipped += 1
                continue
            result = classify_source_labels(
                row["strategy"],
                row["strategy_l1"],
                row["strategy_l2"],
            )
            classification_type = result["strategy_type"]
            confidence = result["classification_confidence"]
            by_type[classification_type] = by_type.get(classification_type, 0) + 1
            by_confidence[confidence] = by_confidence.get(confidence, 0) + 1
            insert_rows.append(
                (
                    instrument_id,
                    1,
                    classification_type,
                    result["strategy_subtype"],
                    "AUTO_RULE",
                    confidence,
                    "PENDING_REVIEW",
                    effective_date,
                    CLASSIFICATION_METHOD_VERSION,
                    row["strategy"],
                    row["strategy_l1"],
                    row["strategy_l2"],
                    _json_dump(result),
                    None,
                    None,
                    "AUTO_SEED",
                    None,
                    now,
                )
            )
            created += 1
        if insert_rows:
            conn.executemany(
                """
                INSERT INTO strategy_classification_history(
                  instrument_id,version,strategy_type,strategy_subtype,
                  classification_source,classification_confidence,
                  review_status,classification_as_of,
                  classification_method_version,source_strategy,
                  source_strategy_l1,source_strategy_l2,evidence_json,
                  reviewed_by,review_note,change_action,previous_json,
                  created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                insert_rows,
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "api_version": API_VERSION,
        "status": "success",
        "classification_as_of": effective_date,
        "considered": len(rows),
        "created": created,
        "skipped_existing": skipped,
        "missing_instrument_ids": missing,
        "by_strategy_type": by_type,
        "by_confidence": by_confidence,
    }


def update_strategy_classification(
    instrument_id: str,
    strategy_type: str,
    *,
    strategy_subtype: str | None = None,
    classification_confidence: str = "HIGH",
    review_status: str = "CONFIRMED",
    reviewed_by: str | None = None,
    review_note: str | None = None,
    classification_as_of: Any = None,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    classification_type = str(strategy_type or "").strip().upper()
    confidence = str(classification_confidence or "").strip().upper()
    status = str(review_status or "").strip().upper()
    if classification_type not in STRATEGY_TYPE_CODES:
        raise ValueError("未知策略分类类型")
    if confidence not in CONFIDENCE_LEVELS:
        raise ValueError("无效分类置信度")
    if status not in REVIEW_STATUSES:
        raise ValueError("无效审核状态")
    effective_date = _normalise_date(classification_as_of)
    today = _today()
    if effective_date > today:
        raise ValueError("classification_as_of 不能晚于今天")
    if effective_date < today and not str(review_note or "").strip():
        raise ValueError("回溯生效日必须填写审核备注")
    reviewer = str(reviewed_by or "local-user").strip()[:120] or "local-user"
    conn = _connect(db, readonly=False)
    try:
        ensure_schema(conn)
        catalog = conn.execute(
            """
            SELECT global_id,strategy,strategy_l1,strategy_l2
            FROM instrument_catalog WHERE global_id=?
            """,
            (instrument_id,),
        ).fetchone()
        if catalog is None:
            raise KeyError(instrument_id)
        taxonomy = conn.execute(
            "SELECT 1 FROM strategy_taxonomy WHERE code=? AND enabled=1",
            (classification_type,),
        ).fetchone()
        if taxonomy is None:
            raise ValueError("策略分类代码不存在或已停用")
        previous = conn.execute(
            """
            SELECT * FROM strategy_classification_history
            WHERE instrument_id=?
            ORDER BY version DESC LIMIT 1
            """,
            (instrument_id,),
        ).fetchone()
        version = int(previous["version"]) + 1 if previous is not None else 1
        previous_json = (
            _json_dump(dict(previous))
            if previous is not None
            else None
        )
        now = _now()
        conn.execute(
            """
            INSERT INTO strategy_classification_history(
              instrument_id,version,strategy_type,strategy_subtype,
              classification_source,classification_confidence,
              review_status,classification_as_of,
              classification_method_version,source_strategy,
              source_strategy_l1,source_strategy_l2,evidence_json,
              reviewed_by,review_note,change_action,previous_json,
              created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                instrument_id,
                version,
                classification_type,
                str(strategy_subtype).strip()[:200] if strategy_subtype else None,
                "MANUAL",
                confidence,
                status,
                effective_date,
                MANUAL_REVIEW_METHOD_VERSION,
                catalog["strategy"],
                catalog["strategy_l1"],
                catalog["strategy_l2"],
                _json_dump(
                    {
                        "method": "manual_review",
                        "reviewed_by": reviewer,
                        "previous_classification_present": previous is not None,
                    }
                ),
                reviewer,
                str(review_note).strip()[:1000] if review_note else None,
                "MANUAL_UPDATE",
                previous_json,
                now,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    current = get_current_classification(instrument_id, db=db)
    return {
        "api_version": API_VERSION,
        "instrument_id": instrument_id,
        "classification": current,
        "previous": (
            _json_load(previous_json) if previous_json is not None else None
        ),
    }


def _classification_query_filters(
    *,
    asset_class: str,
    q: str,
    include_unknown: bool,
    only_with_metrics: bool,
    strategy_type: str,
    confidence: str,
    review_status: str,
) -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    values: list[Any] = []
    if asset_class:
        clauses.append("c.asset_class=?")
        values.append(asset_class)
    if not include_unknown:
        clauses.append("COALESCE(l.strategy_type,'UNKNOWN')<>'UNKNOWN'")
    if strategy_type:
        clauses.append("COALESCE(l.strategy_type,'UNKNOWN')=?")
        values.append(strategy_type)
    if confidence:
        clauses.append("COALESCE(l.classification_confidence,'INSUFFICIENT')=?")
        values.append(confidence)
    if review_status:
        clauses.append("COALESCE(l.review_status,'UNCLASSIFIED')=?")
        values.append(review_status)
    if only_with_metrics:
        clauses.append("m.global_id IS NOT NULL")
    if q and q.strip():
        keyword = f"%{q.strip()}%"
        clauses.append(
            "(c.display_name LIKE ? OR c.global_id LIKE ? "
            "OR c.company LIKE ? OR c.manager LIKE ?)"
        )
        values.extend([keyword, keyword, keyword, keyword])
    return clauses, values


def list_strategy_classifications(
    *,
    strategy_type: str = "",
    confidence: str = "",
    review_status: str = "",
    asset_class: str = "",
    q: str = "",
    include_unknown: bool = True,
    only_with_metrics: bool = False,
    as_of_date: Any = None,
    page: int = 1,
    size: int = 50,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    strategy_type = str(strategy_type or "").strip().upper()
    confidence = str(confidence or "").strip().upper()
    review_status = str(review_status or "").strip().upper()
    asset_class = str(asset_class or "").strip().lower()
    if strategy_type and strategy_type not in STRATEGY_TYPE_CODES:
        raise ValueError("无效策略分类类型")
    if confidence and confidence not in CONFIDENCE_LEVELS:
        raise ValueError("无效分类置信度")
    if review_status and review_status not in (
        *REVIEW_STATUSES,
        IMPLICIT_REVIEW_STATUS,
    ):
        raise ValueError("无效审核状态")
    if asset_class and asset_class not in {"public", "private"}:
        raise ValueError("asset_class 必须为 public 或 private")
    cutoff = _normalise_date(as_of_date, default_today=False)
    page = max(1, int(page))
    size = max(1, min(int(size), 200))
    conn = _connect(db)
    try:
        taxonomy_rows = _taxonomy_rows(conn)
        taxonomy = {row["code"]: row for row in taxonomy_rows}
        as_of_clause = ""
        as_of_values: list[Any] = []
        if cutoff is not None:
            as_of_clause = "WHERE h.classification_as_of<=?"
            as_of_values.append(cutoff)
        cte = f"""
            WITH ranked AS (
              SELECT h.*,
                     ROW_NUMBER() OVER (
                       PARTITION BY h.instrument_id ORDER BY h.version DESC
                     ) AS rn
              FROM strategy_classification_history h
              {as_of_clause}
            )
        """
        clauses, values = _classification_query_filters(
            asset_class=asset_class,
            q=q,
            include_unknown=include_unknown,
            only_with_metrics=only_with_metrics,
            strategy_type=strategy_type,
            confidence=confidence,
            review_status=review_status,
        )
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        base_params = [*as_of_values, *values]
        total = conn.execute(
            f"""
            {cte}
            SELECT COUNT(*)
            FROM instrument_catalog c
            LEFT JOIN ranked l ON l.instrument_id=c.global_id AND l.rn=1
            LEFT JOIN instrument_metric_snapshot m ON m.global_id=c.global_id
            {where_sql}
            """,
            base_params,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            {cte}
            SELECT c.global_id,c.display_name,c.asset_class,c.company,c.manager,
                   c.strategy AS source_strategy,
                   c.strategy_l1 AS source_strategy_l1,
                   c.strategy_l2 AS source_strategy_l2,
                   l.history_id,l.version,l.strategy_type,l.strategy_subtype,
                   l.classification_source,l.classification_confidence,
                   l.review_status,l.classification_as_of,
                   l.reviewed_by,l.review_note,l.change_action,
                   m.data_quality_grade,m.annual_return,m.annual_vol,
                   m.sharpe,m.max_drawdown,m.es95_loss,m.es99_loss,
                   m.skew,m.excess_kurtosis,m.years,m.weekly_obs,
                   m.analysis_obs,m.start_date,m.end_date,m.frequency_class,
                   m.metric_version,
                   t.name AS strategy_type_name,t.sort_order AS taxonomy_order
            FROM instrument_catalog c
            LEFT JOIN ranked l ON l.instrument_id=c.global_id AND l.rn=1
            LEFT JOIN instrument_metric_snapshot m ON m.global_id=c.global_id
            LEFT JOIN strategy_taxonomy t
              ON t.code=COALESCE(l.strategy_type,'UNKNOWN')
            {where_sql}
            ORDER BY COALESCE(t.sort_order,999),
                     c.asset_class,c.display_name,c.global_id
            LIMIT ? OFFSET ?
            """,
            [*base_params, size, (page - 1) * size],
        ).fetchall()
        output_rows = []
        for row in rows:
            item = dict(row)
            classification = _classification_payload(
                (row if item.get("history_id") is not None else None),
                item["global_id"],
                taxonomy,
            )
            # The list query already joined the metric snapshot; expose only
            # the base overview fields and keep the full snapshot in profile.
            metrics = {
                key: item.get(key)
                for key in (
                    "data_quality_grade",
                    "annual_return",
                    "annual_vol",
                    "sharpe",
                    "max_drawdown",
                    "es95_loss",
                    "es99_loss",
                    "skew",
                    "excess_kurtosis",
                    "years",
                    "weekly_obs",
                    "analysis_obs",
                    "start_date",
                    "end_date",
                    "frequency_class",
                    "metric_version",
                )
            }
            output_rows.append(
                {
                    "instrument_id": item["global_id"],
                    "display_name": item["display_name"],
                    "asset_class": item["asset_class"],
                    "company": item["company"],
                    "manager": item["manager"],
                    "source_labels": {
                        "strategy": item.get("source_strategy"),
                        "strategy_l1": item.get("source_strategy_l1"),
                        "strategy_l2": item.get("source_strategy_l2"),
                    },
                    "classification": classification,
                    "metrics": metrics,
                    "has_metrics": item.get("data_quality_grade") is not None,
                }
            )
    finally:
        conn.close()
    return {
        "api_version": API_VERSION,
        "taxonomy_version": TAXONOMY_VERSION,
        "as_of_date": cutoff,
        "total": int(total),
        "page": page,
        "size": size,
        "rows": output_rows,
        "taxonomy": taxonomy_rows,
    }


def _parser() -> Any:
    import argparse

    parser = argparse.ArgumentParser(
        description="V2.1 strategy classification helper"
    )
    parser.add_argument("--seed", action="store_true")
    parser.add_argument("--as-of", dest="classification_as_of")
    parser.add_argument("--db", type=Path, default=OUT_DB)
    return parser


def main() -> None:
    args = _parser().parse_args()
    if not args.seed:
        _parser().error("choose --seed")
    result = seed_strategy_classifications(
        classification_as_of=args.classification_as_of,
        db=args.db,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
