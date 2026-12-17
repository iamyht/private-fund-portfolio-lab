"""Shared models and thresholds for factor data quality checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

QUALITY_RULE_VERSION = "2.1.3"
QUALITY_CHECK_TYPES = ("FULL", "INCREMENTAL", "SINGLE_FACTOR")
QUALITY_RUN_STATUSES = ("RUNNING", "SUCCESS", "FAILED")
QUALITY_RESULT_STATUSES = ("PASS", "WARNING", "FAIL", "NOT_APPLICABLE")
QUALITY_SEVERITIES = ("INFO", "WARNING", "ERROR")
QUALITY_CATEGORIES = (
    "COVERAGE",
    "CONTINUITY",
    "ANOMALY",
    "RETURN_VALIDATION",
    "FRESHNESS",
    "SOURCE_RECONCILIATION",
    "AS_OF",
)

# Each factor's expected weekly observation calendar is anchored to a governed
# reference market series.  A-share factors use the all-share total-return
# series; the bond factor uses the composite bond total-return series.
REFERENCE_CALENDAR_BY_FACTOR = {
    "MARKET": "WIND::H00985.CSI",
    "BOND": "NEODATA::CBA00201.CS",
    "SIZE": "WIND::H00985.CSI",
    "MICROCAP": "WIND::H00985.CSI",
    "LOW_VOL": "WIND::H00985.CSI",
}
REFERENCE_CALENDAR_RULE = (
    "参考序列按发布日截断后生成周频收益日期（W-FRI 标签，实际周最后交易日）；"
    "因子质量检查以该日期序列作为预期观测日历，节假日本身不构成缺失。"
)

# First-version engineering defaults.  They are intentionally centralised so
# later phases can make them factor-type-specific without scattering them.
@dataclass(frozen=True)
class QualityThresholds:
    coverage_pass: float = 0.98
    coverage_warning: float = 0.95
    annual_coverage_pass: float = 0.98
    missing_periods_warning: int = 4
    missing_periods_fail: int = 12
    sample_weeks_pass: int = 104
    sample_weeks_warning: int = 52
    source_trailing_warning: int = 1
    # B1 anomaly-detection defaults (engineering defaults, not statistical
    # standards; anomaly flags remain candidates for human review).
    fixed_return_warning: float = 0.20
    fixed_return_candidate_error: float = 0.35
    mad_window: int = 52
    mad_min_periods: int = 26
    mad_zero_tolerance: float = 1e-15
    mad_z_warning: float = 5.0
    mad_z_candidate_error: float = 8.0
    vol_short_window: int = 13
    vol_long_window: int = 52
    vol_zero_tolerance: float = 1e-15
    vol_ratio_warning: float = 2.0
    vol_ratio_candidate_error: float = 3.0
    # B2 independent-return comparison.
    return_validation_tolerance: float = 1e-8
    # B3 weekly freshness thresholds, measured in expected W-FRI periods.
    freshness_weekly_warning: int = 2
    freshness_weekly_fail: int = 4


QUALITY_THRESHOLDS = QualityThresholds()


@dataclass
class QualityCheckResult:
    factor_code: str
    check_code: str
    check_category: str
    result_status: str
    severity: str
    actual_value: float | None = None
    expected_value: float | None = None
    affected_count: int = 0
    affected_dates: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    rule_version: str = QUALITY_RULE_VERSION

    def to_payload(self) -> dict[str, Any]:
        return {
            "factor_code": self.factor_code,
            "check_code": self.check_code,
            "check_category": self.check_category,
            "result_status": self.result_status,
            "severity": self.severity,
            "actual_value": self.actual_value,
            "expected_value": self.expected_value,
            "affected_count": self.affected_count,
            "affected_dates": list(self.affected_dates),
            "details": dict(self.details),
            "rule_version": self.rule_version,
        }


def severity_for_status(result_status: str) -> str:
    if result_status == "FAIL":
        return "ERROR"
    if result_status == "WARNING":
        return "WARNING"
    return "INFO"


def make_result(
    factor_code: str,
    check_code: str,
    check_category: str,
    result_status: str,
    *,
    actual_value: float | None = None,
    expected_value: float | None = None,
    affected_count: int = 0,
    affected_dates: list[str] | None = None,
    details: dict[str, Any] | None = None,
    rule_version: str = QUALITY_RULE_VERSION,
) -> QualityCheckResult:
    return QualityCheckResult(
        factor_code=factor_code,
        check_code=check_code,
        check_category=check_category,
        result_status=result_status,
        severity=severity_for_status(result_status),
        actual_value=actual_value,
        expected_value=expected_value,
        affected_count=affected_count,
        affected_dates=list(affected_dates or []),
        details=dict(details or {}),
        rule_version=rule_version,
    )
