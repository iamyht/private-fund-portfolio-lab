"""Phase 2B-3C quality-governance models and reason classification.

This module defines the shared status vocabularies used by quality ratings,
research admission and anomaly-review audit.  It deliberately contains no
factor-return calculation and does not change factor status fields.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


QUALITY_GOVERNANCE_VERSION = "v21-quality-governance-1.0"

FRESHNESS_CAUSE_CODES = (
    "SOURCE_NOT_UPDATED",
    "INGESTION_LAG",
    "TRANSFORM_LAG",
    "SOURCE_UNAVAILABLE",
    "INCOMPLETE_PERIOD",
    "UNKNOWN_CAUSE",
)
FRESHNESS_CAUSE_PRECEDENCE = (
    "SOURCE_UNAVAILABLE",
    "TRANSFORM_LAG",
    "INGESTION_LAG",
    "INCOMPLETE_PERIOD",
    "SOURCE_NOT_UPDATED",
    "UNKNOWN_CAUSE",
)
CAUSE_CONFIDENCE_LEVELS = ("HIGH", "MEDIUM", "LOW")
EVIDENCE_COMPLETENESS_LEVELS = ("COMPLETE", "PARTIAL", "INSUFFICIENT")

ANOMALY_REVIEW_STATUSES = (
    "PENDING_REVIEW",
    "CONFIRMED_MARKET_EVENT",
    "CONFIRMED_DATA_ERROR",
    "UNRESOLVED",
)
DEFAULT_ANOMALY_REVIEW_STATUS = "PENDING_REVIEW"

CROSS_SOURCE_DIFFERENCE_CODES = (
    "SOURCE_COVERAGE_MISMATCH",
    "PERIOD_BOUNDARY_MISMATCH",
    "RETURN_DEFINITION_MISMATCH",
    "PRICE_REVISION",
    "UNEXPLAINED_DIFFERENCE",
)
CROSS_SOURCE_DIFFERENCE_PRECEDENCE = (
    "RETURN_DEFINITION_MISMATCH",
    "PRICE_REVISION",
    "PERIOD_BOUNDARY_MISMATCH",
    "SOURCE_COVERAGE_MISMATCH",
    "UNEXPLAINED_DIFFERENCE",
)

RESEARCH_MODES = ("FORMAL", "EXPLORATORY")
RESEARCH_ADMISSION_STATUSES = (
    "FORMAL",
    "RESTRICTED",
    "PROHIBITED",
    "UNASSESSED",
)
AS_OF_EVIDENCE_STATUSES = (
    "VERIFIED",
    "PARTIAL",
    "INSUFFICIENT_ASOF_EVIDENCE",
    "NOT_AVAILABLE",
)
INSUFFICIENT_ASOF_EVIDENCE = "INSUFFICIENT_ASOF_EVIDENCE"


@dataclass(frozen=True)
class WarningWhitelistEntry:
    """One evidence-conditioned WARNING allowance for exploratory research.

    A check code alone never authorizes research.  The rating/admission layer
    must match rule_code, result_status, severity, evidence_condition and
    research_mode together.  Entries are intentionally narrow and never grant
    FORMAL access.
    """

    rule_code: str
    result_status: str
    severity: str
    evidence_condition: str
    research_mode: str
    description: str = ""

    def __post_init__(self) -> None:
        if self.result_status != "WARNING":
            raise ValueError("白名单仅适用于 WARNING")
        if self.research_mode != "EXPLORATORY":
            raise ValueError("白名单只能用于 EXPLORATORY")
        if self.severity != "WARNING":
            raise ValueError("白名单仅适用于 WARNING 严重度")


# Initial formal policy: every entry is evidence-conditioned.  There is no
# code-only allowance and no anomaly entry: PENDING_REVIEW must be judged
# separately and is prohibited for EXPLORATORY until a narrower entry exists.
WARNING_WHITELIST_POLICIES = (
    WarningWhitelistEntry(
        "FRESH001",
        "WARNING",
        "WARNING",
        "FRESH001_WARNING_SOFT_LAG_COMPLETE_EVIDENCE_CONFIDENCE_HIGH_OR_MEDIUM",
        "EXPLORATORY",
        "轻微周频滞后（WARNING 阈值内，非 FAIL），原因证据完整且置信度为 HIGH/MEDIUM",
    ),
    WarningWhitelistEntry(
        "VAL003",
        "WARNING",
        "WARNING",
        "VAL003_MINOR_GAP_LE_1PCT_AND_NO_INPUT_ERROR",
        "EXPLORATORY",
        "原始数据缺失导致的重建覆盖差异不超过 1%，且无输入错误",
    ),
    WarningWhitelistEntry(
        "SRC002",
        "WARNING",
        "WARNING",
        "SRC002_PERIOD_BOUNDARY_OR_SOURCE_COVERAGE_ONLY_NO_UNEXPLAINED",
        "EXPLORATORY",
        "差异主因/相关原因仅限周期边界或来源覆盖，不含未解释差异",
    ),
)


@dataclass(frozen=True)
class ResearchAdmissionRequest:
    """Inputs for the read-only research-admission service (implemented in C5)."""

    factor_code: str
    as_of_date: str
    research_mode: str = "FORMAL"

    def __post_init__(self) -> None:
        if not str(self.factor_code).strip():
            raise ValueError("factor_code 不能为空")
        if not str(self.as_of_date).strip():
            raise ValueError("as_of_date 不能为空")
        mode = str(self.research_mode).strip().upper()
        if mode not in RESEARCH_MODES:
            raise ValueError(
                "research_mode 无效，允许: " + ", ".join(RESEARCH_MODES)
            )
        object.__setattr__(self, "research_mode", mode)


@dataclass(frozen=True)
class ResearchAdmissionResult:
    """Traceable, derived research-admission decision."""

    admission_status: str
    quality_status: str
    reason_codes: tuple[str, ...]
    as_of_date: str
    quality_snapshot_id: int | None
    rule_version: str
    factor_type: str | None
    definition_status: str | None
    series_status: str | None
    research_mode: str
    source_status: str | None = None
    as_of_evidence_status: str = "NOT_AVAILABLE"
    evidence_completeness: str = "INSUFFICIENT"
    factor_definition_version: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "admission_status": self.admission_status,
            "quality_status": self.quality_status,
            "reason_codes": list(self.reason_codes),
            "as_of_date": self.as_of_date,
            "quality_snapshot_id": self.quality_snapshot_id,
            "rule_version": self.rule_version,
            "factor_type": self.factor_type,
            "definition_status": self.definition_status,
            "series_status": self.series_status,
            "research_mode": self.research_mode,
            "source_status": self.source_status,
            "as_of_evidence_status": self.as_of_evidence_status,
            "evidence_completeness": self.evidence_completeness,
            "factor_definition_version": self.factor_definition_version,
        }


def _canonical(value: Any) -> Any:
    """Create a deterministic JSON-compatible representation."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return str(value)
        return float(format(value, ".17g"))
    if isinstance(value, Mapping):
        return {
            str(key): _canonical(value[key])
            for key in sorted(value, key=lambda item: str(item))
        }
    if isinstance(value, (list, tuple)):
        items = [_canonical(item) for item in value]
        return sorted(
            items,
            key=lambda item: json.dumps(
                item,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
    return str(value)


def build_anomaly_fingerprint(
    *,
    factor_code: str,
    construction_version: str | None,
    factor_definition_version: str | None,
    rule_version: str,
    check_code: str,
    detection_method: str | None,
    observation_date: str,
    period_label: str | None,
    original_return: float,
    detection_parameters: Mapping[str, Any] | None = None,
    raw_evidence: Sequence[Mapping[str, Any]] | None = None,
    metric_name: str | None = None,
    metric_value: float | None = None,
) -> str:
    """Return a stable fingerprint tied to data, definition and rule version.

    The quality run ID is deliberately excluded: rerunning the same audit must
    not create a different anomaly identity.  Any change to the original return,
    construction/definition version, rule version, detection method, metric or
    boundary evidence creates a new fingerprint.
    """
    payload = {
        "fingerprint_schema": "v21-anomaly-fingerprint-1.0",
        "factor_code": str(factor_code),
        "construction_version": construction_version,
        "factor_definition_version": factor_definition_version,
        "rule_version": rule_version,
        "check_code": check_code,
        "detection_method": detection_method,
        "observation_date": observation_date,
        "period_label": period_label,
        "original_return": float(original_return),
        "metric_name": metric_name,
        "metric_value": metric_value,
        "detection_parameters": _canonical(detection_parameters or {}),
        "raw_evidence": _canonical(list(raw_evidence or [])),
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def classify_freshness_cause(
    *,
    input_error: bool,
    expected_periods_late: int,
    current_period_incomplete: bool,
    factor_vs_input_gap: int,
    candidate_later_for_limiting: bool,
    candidate_source_complete: bool,
) -> tuple[str | None, str | None, str]:
    """Classify freshness cause with confidence and evidence completeness.

    This function is intentionally conservative.  Without a complete
    candidate-source picture it does not claim that an upstream source is
    updated or not updated.
    """
    if input_error:
        return "SOURCE_UNAVAILABLE", "HIGH", "INSUFFICIENT"
    if factor_vs_input_gap > 0:
        completeness = "COMPLETE" if candidate_source_complete else "PARTIAL"
        return "TRANSFORM_LAG", "HIGH", completeness
    if expected_periods_late > 0:
        if candidate_later_for_limiting:
            completeness = "COMPLETE" if candidate_source_complete else "PARTIAL"
            return "INGESTION_LAG", "HIGH", completeness
        if candidate_source_complete:
            return "SOURCE_NOT_UPDATED", "MEDIUM", "COMPLETE"
        return "UNKNOWN_CAUSE", "LOW", "PARTIAL"
    if current_period_incomplete:
        completeness = "COMPLETE" if candidate_source_complete else "PARTIAL"
        return "INCOMPLETE_PERIOD", "HIGH", completeness
    return None, None, "COMPLETE" if candidate_source_complete else "PARTIAL"


def classify_cross_source_difference(
    *,
    definition_mismatch: bool,
    price_mismatch: bool,
    period_boundary_mismatch: bool,
    coverage_mismatch: bool,
) -> tuple[str, tuple[str, ...]]:
    """Return primary and related difference reason codes."""
    related: list[str] = []
    if coverage_mismatch:
        related.append("SOURCE_COVERAGE_MISMATCH")
    if period_boundary_mismatch:
        related.append("PERIOD_BOUNDARY_MISMATCH")
    if price_mismatch:
        related.append("PRICE_REVISION")
    if definition_mismatch:
        return "RETURN_DEFINITION_MISMATCH", tuple(
            code
            for code in related
            if code != "RETURN_DEFINITION_MISMATCH"
        )
    if price_mismatch:
        primary = "PRICE_REVISION"
    elif period_boundary_mismatch:
        primary = "PERIOD_BOUNDARY_MISMATCH"
    elif coverage_mismatch:
        primary = "SOURCE_COVERAGE_MISMATCH"
    else:
        return "UNEXPLAINED_DIFFERENCE", ()
    return primary, tuple(
        code for code in related if code != primary
    )
