"""Phase 2B-3C-3 C3-1 factor quality rating calculation engine.

The module is intentionally calculation-only: it reads an existing quality
run, its checks, the frozen rating rule file and append-only anomaly reviews;
it never writes quality results, changes factor catalog status, writes
snapshots or migrates a database.  C3-2 persistence/API are separate stages.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import pandas as pd

from .factor_quality_engine import get_quality_run
from .factor_quality_rating_reviews import (
    AnomalyReviewResult,
    candidate_review_identity,
    resolve_anomaly_review,
)
from .integrate import OUT_DB


RATING_RULE_VERSION = "2.1.5"
RATING_RULES_DIR = Path(__file__).resolve().parent / "config"
_RULE_FILENAME_PATTERN = (
    "factor_quality_rating_rules_v{version}.json"
)
_ELIGIBLE_SERIES_STATUSES = {"GENERATED", "VERIFIED"}


class RatingRequestError(ValueError):
    """The request cannot produce a rating result at all."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})


class RatingRuleConfigError(ValueError):
    """The rating rule file is missing, malformed or inconsistent."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "RATING_RULE_CONFIG_ERROR",
    ) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RatingRuleSet:
    path: Path
    data: Mapping[str, Any]
    rule_by_id: Mapping[str, Mapping[str, Any]]
    rating_rule_version: str

    def rules(self, section: str) -> list[Mapping[str, Any]]:
        return list(self.data.get(section) or [])

    def policy(self, name: str) -> Mapping[str, Any]:
        value = self.data.get(name)
        if not isinstance(value, Mapping):
            raise RatingRuleConfigError(f"评级规则缺少配置段: {name}")
        return value

    def standard_rule(self, rule_id: str) -> Mapping[str, Any]:
        rule = self.rule_by_id.get(rule_id)
        if rule is None:
            raise RatingRuleConfigError(f"评级规则缺少规则: {rule_id}")
        return rule


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _date_only(value: Any, *, label: str = "as_of_date") -> date:
    if value is None or value == "":
        raise RatingRequestError(
            f"{label} 不能为空", code="INVALID_AS_OF_DATE"
        )
    parsed = pd.Timestamp(value)
    if pd.isna(parsed):
        raise RatingRequestError(
            f"{label} 无效: {value!r}", code="INVALID_AS_OF_DATE"
        )
    if parsed.tzinfo is not None:
        parsed = parsed.tz_convert("Asia/Shanghai")
    return parsed.date()


def _normalise_factor_id(value: Any) -> str:
    factor_id = str(value or "").strip().upper()
    if not factor_id:
        raise RatingRequestError("factor_id 不能为空", code="FACTOR_NOT_FOUND")
    return factor_id


def _normalise_quality_run_id(value: Any) -> int:
    if isinstance(value, bool):
        raise RatingRequestError(
            "quality_run_id 必须是整数", code="INVALID_QUALITY_RUN_ID"
        )
    if isinstance(value, int):
        run_id = value
    elif isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
        run_id = int(value.strip())
    else:
        raise RatingRequestError(
            "quality_run_id 必须是整数主键",
            code="INVALID_QUALITY_RUN_ID",
        )
    if run_id <= 0:
        raise RatingRequestError(
            "quality_run_id 必须是正整数主键",
            code="INVALID_QUALITY_RUN_ID",
        )
    return run_id


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _digest_with_prefix(value: Any) -> str:
    return "sha256:" + _sha256(value)


def _strip_runtime_paths(value: Any) -> Any:
    """Drop database path fields from a canonical digest payload."""

    if isinstance(value, Mapping):
        return {
            key: _strip_runtime_paths(item)
            for key, item in value.items()
            if str(key).lower() not in {"path", "db_path", "database_path"}
        }
    if isinstance(value, list):
        return [_strip_runtime_paths(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_runtime_paths(item) for item in value]
    return value


def _version_tuple(value: Any) -> tuple[int, ...] | None:
    text = str(value or "").strip()
    if not text or not re.fullmatch(r"\d+(?:\.\d+)*", text):
        return None
    return tuple(int(part) for part in text.split("."))


def _version_greater(left: Any, right: Any) -> bool:
    left_tuple = _version_tuple(left)
    right_tuple = _version_tuple(right)
    if left_tuple is None or right_tuple is None:
        return False
    length = max(len(left_tuple), len(right_tuple))
    padded_left = left_tuple + (0,) * (length - len(left_tuple))
    padded_right = right_tuple + (0,) * (length - len(right_tuple))
    return padded_left > padded_right


def _default_rule_path(rating_rule_version: str) -> Path:
    version = str(rating_rule_version or "").strip()
    if not re.fullmatch(r"\d+(?:\.\d+)*", version):
        raise RatingRuleConfigError(
            f"评级规则版本无效: {rating_rule_version!r}",
            code="RATING_RULE_FILE_MISSING",
        )
    return RATING_RULES_DIR / _RULE_FILENAME_PATTERN.format(
        version=version.replace(".", "_")
    )


def _load_rule_data(path: Path) -> Mapping[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RatingRuleConfigError(
            f"评级规则文件不存在: {path}",
            code="RATING_RULE_FILE_MISSING",
        ) from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RatingRuleConfigError(
            f"评级规则文件无法读取: {path}: {exc}",
            code="RATING_RULE_FILE_MISSING",
        ) from exc
    if not isinstance(payload, Mapping):
        raise RatingRuleConfigError("评级规则文件根节点必须是对象")
    return payload


def _build_rule_set(
    data: Mapping[str, Any],
    *,
    path: Path,
    requested_version: str,
) -> RatingRuleSet:
    actual_version = str(data.get("rating_rule_version") or "")
    if actual_version != str(requested_version):
        raise RatingRuleConfigError(
            f"评级规则版本不匹配: 文件={actual_version!r}, 请求={requested_version!r}",
            code="RATING_RULE_VERSION_MISMATCH",
        )
    sections = (
        "hard_fail_rules",
        "evidence_rules",
        "warning_rules",
        "pass_rules",
        "na_rules",
    )
    rule_by_id: dict[str, Mapping[str, Any]] = {}
    required_fields = {
        "rule_id",
        "rule_family",
        "check_code",
        "result_status",
        "severity",
        "evidence_condition",
        "reason_code",
        "rating_effect",
        "effective_status",
        "evidence_status",
        "research_mode",
        "effective_from",
        "effective_to",
        "message",
    }
    for section in sections:
        values = data.get(section)
        if not isinstance(values, list):
            raise RatingRuleConfigError(f"评级规则缺少列表: {section}")
        for rule in values:
            if not isinstance(rule, Mapping):
                raise RatingRuleConfigError(f"{section} 中存在非对象规则")
            missing = required_fields - set(rule)
            if missing:
                raise RatingRuleConfigError(
                    f"{section} 规则 {rule.get('rule_id')!r} 缺少字段: "
                    + ", ".join(sorted(missing))
                )
            rule_id = str(rule["rule_id"])
            if rule_id in rule_by_id:
                raise RatingRuleConfigError(f"规则 ID 重复: {rule_id}")
            rule_by_id[rule_id] = rule

    condition_catalog = data.get("condition_catalog")
    if not isinstance(condition_catalog, Mapping):
        raise RatingRuleConfigError("评级规则缺少 condition_catalog")
    check_catalog = data.get("check_catalog")
    matrix = data.get("check_status_matrix")
    if not isinstance(check_catalog, Mapping) or not isinstance(matrix, Mapping):
        raise RatingRuleConfigError("评级规则缺少检查目录或状态矩阵")
    if set(check_catalog) != set(matrix):
        raise RatingRuleConfigError("检查目录与状态矩阵键不一致")
    for check_code, mapping in matrix.items():
        if not isinstance(mapping, Mapping):
            raise RatingRuleConfigError(f"{check_code} 状态矩阵无效")
        possible = check_catalog[check_code].get("possible_result_statuses")
        if not isinstance(possible, list) or set(mapping) != set(possible):
            raise RatingRuleConfigError(
                f"{check_code} 状态矩阵未覆盖全部允许状态"
            )
        for refs in mapping.values():
            if not isinstance(refs, list):
                raise RatingRuleConfigError(
                    f"{check_code} 状态规则必须是列表"
                )
            for rule_id in refs:
                if rule_id not in rule_by_id and rule_id != "ANOMALY_REVIEW_POLICY":
                    raise RatingRuleConfigError(
                        f"{check_code} 引用了不存在的规则: {rule_id}"
                    )
    for rule in rule_by_id.values():
        condition = rule.get("evidence_condition")
        if condition not in condition_catalog:
            raise RatingRuleConfigError(
                f"规则 {rule['rule_id']} 引用了未知证据条件: {condition}"
            )
    anomaly = data.get("anomaly_review_policy")
    if not isinstance(anomaly, Mapping):
        raise RatingRuleConfigError("评级规则缺少 anomaly_review_policy")
    for effect in (anomaly.get("semantic_status_effects") or {}).values():
        if not isinstance(effect, Mapping):
            raise RatingRuleConfigError("异常语义效果必须是对象")
        condition = effect.get("evidence_condition")
        if condition and condition not in condition_catalog:
            raise RatingRuleConfigError(
                f"异常语义效果引用了未知证据条件: {condition}"
            )
    return RatingRuleSet(
        path=path,
        data=data,
        rule_by_id=rule_by_id,
        rating_rule_version=actual_version,
    )


def load_rating_rules(
    rating_rule_version: str = RATING_RULE_VERSION,
    *,
    rules_path: str | Path | None = None,
) -> RatingRuleSet:
    """Load and structurally validate the frozen rating rule file."""

    version = str(rating_rule_version or "").strip()
    path = Path(rules_path) if rules_path is not None else _default_rule_path(version)
    data = _load_rule_data(path)
    return _build_rule_set(data, path=path, requested_version=version)


def _check_details(check: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """Return parsed check details and whether the original details were valid."""

    details = check.get("details")
    if isinstance(details, Mapping):
        return dict(details), True
    raw = check.get("details_json")
    if raw in (None, ""):
        return {}, False
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}, False
    if isinstance(parsed, Mapping):
        return dict(parsed), True
    return {}, False


def _raw_status(
    check: Mapping[str, Any],
    rules: RatingRuleSet,
) -> str:
    aliases = rules.data.get("result_status_aliases") or {}
    raw = str(check.get("result_status") or "").strip().upper()
    return str(aliases.get(raw, raw))


def _nested_get(value: Any, path: str) -> Any:
    current = value
    for part in str(path or "").split("."):
        if not part:
            continue
        if not isinstance(current, Mapping):
            return None
        current = current.get(part)
    return current


def _rule_reason_code(
    rule: Mapping[str, Any],
    *,
    check_code: str,
    details: Mapping[str, Any],
) -> str:
    reason_map = rule.get("reason_code_map")
    if isinstance(reason_map, Mapping) and check_code in reason_map:
        return str(reason_map[check_code])
    field = rule.get("reason_code_field")
    if field:
        value = _nested_get({"details": details}, str(field))
        if value not in (None, ""):
            return str(value)
    return str(rule.get("reason_code") or "")


def _numeric(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _nonempty_list(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and len(value) > 0


def _coverage_evidence_complete(
    check_code: str,
    details: Mapping[str, Any],
) -> bool:
    if not details:
        return False
    expected = _numeric(details.get("expected_observations"))
    if expected is None or expected <= 0:
        return False
    if check_code == "COV001":
        return details.get("observed_expected_observations") is not None
    if check_code == "COV002":
        return isinstance(details.get("annual_coverage"), Mapping)
    if check_code == "COV003":
        return details.get("max_consecutive_missing_periods") is not None
    if check_code == "COV004":
        return details.get("history_length_weeks") is not None
    if check_code == "COV005":
        return isinstance(details.get("failures"), list)
    if check_code == "COV006":
        return (
            details.get("reference_end") is not None
            and details.get("trailing_missing_periods") is not None
        )
    return False


def _continuity_details_complete(
    check_code: str,
    details: Mapping[str, Any],
) -> bool:
    if not details:
        return False
    key = {
        "CON001": "duplicate_groups",
        "CON002": "conflict_groups",
        "CON003": "date_order_failures",
        "CON004": "frequency_failures",
        "CON005": "invalid_dates",
        "CON006": "range_failures",
    }.get(check_code)
    if key is None:
        return False
    if check_code == "CON005":
        return isinstance(details.get("invalid_dates"), list) and isinstance(
            details.get("invalid_row_dates", 0), (int, float)
        )
    return isinstance(details.get(key), list)


def _continuity_deterministic_failure(
    check_code: str,
    raw_status: str,
    details: Mapping[str, Any],
) -> bool:
    if not _continuity_details_complete(check_code, details):
        return False
    if check_code == "CON001":
        return raw_status == "WARNING" and _nonempty_list(
            details.get("duplicate_groups")
        )
    if raw_status != "FAIL":
        return False
    if check_code == "CON002":
        return _nonempty_list(details.get("conflict_groups"))
    if check_code == "CON003":
        return _nonempty_list(details.get("date_order_failures"))
    if check_code == "CON004":
        return _nonempty_list(details.get("frequency_failures"))
    if check_code == "CON005":
        return _nonempty_list(details.get("invalid_dates"))
    if check_code == "CON006":
        return _nonempty_list(details.get("range_failures"))
    return False


def _freshness_fields_complete(details: Mapping[str, Any]) -> bool:
    return bool(
        details
        and details.get("expected_periods_late") is not None
        and isinstance(details.get("thresholds"), Mapping)
    )


def _reference_comparison_pass_evidence(
    check_code: str,
    details: Mapping[str, Any],
) -> bool:
    if details.get("comparison_type") != "REFERENCE_COMPARISON":
        return False
    if check_code == "SRC001":
        return details.get("warning_found") is False
    if check_code == "SRC002":
        return (
            details.get("definition_status") == "SAME"
            and isinstance(details.get("mismatches"), list)
            and isinstance(
                details.get("missing_factor_labels_in_candidate"), list
            )
        )
    if check_code == "SRC003":
        return (
            isinstance(details.get("inputs"), list)
            and isinstance(details.get("difference_reason_codes"), list)
        )
    return False


def _reference_comparison_warning_evidence(
    check_code: str,
    details: Mapping[str, Any],
) -> bool:
    if details.get("comparison_type") != "REFERENCE_COMPARISON":
        return False
    if check_code == "SRC001":
        return details.get("warning_found") is True
    if check_code == "SRC002":
        mismatches = details.get("mismatches")
        missing = details.get("missing_factor_labels_in_candidate")
        return (
            details.get("definition_status") == "SAME"
            and isinstance(mismatches, list)
            and isinstance(missing, list)
            and (bool(mismatches) or bool(missing))
        )
    if check_code == "SRC003":
        inputs = details.get("inputs")
        reason_codes = details.get("difference_reason_codes")
        return (
            isinstance(inputs, list)
            and bool(inputs)
            and isinstance(reason_codes, list)
            and bool(reason_codes)
        )
    return False


def _pass_details_complete(
    check_code: str,
    details: Mapping[str, Any],
    raw_details_valid: bool,
) -> bool:
    if not raw_details_valid or not details:
        return False
    if check_code in {"COV001", "COV002", "COV003", "COV004", "COV005", "COV006"}:
        return _coverage_evidence_complete(check_code, details)
    if check_code in {"CON001", "CON002", "CON003", "CON004", "CON005", "CON006"}:
        return _continuity_details_complete(check_code, details)
    if check_code == "ANOM001" or check_code == "ANOM002" or check_code == "ANOM003":
        return (
            isinstance(details.get("method"), str)
            and isinstance(details.get("candidate_anomalies", []), list)
        )
    if check_code == "VAL001":
        return isinstance(details.get("mismatches"), list)
    if check_code == "VAL002":
        return isinstance(details.get("failures"), list)
    if check_code == "VAL003":
        return isinstance(details.get("missing_reconstruction_coverage"), list)
    if check_code == "FRESH001":
        return _freshness_fields_complete(details)
    if check_code in {"SRC001", "SRC002", "SRC003"}:
        return _reference_comparison_pass_evidence(check_code, details)
    if check_code == "ASOF001":
        return isinstance(details.get("violations"), list)
    if check_code == "ASOF002":
        return (
            bool(details.get("system_replay_available"))
            and bool(details.get("source_asof_evidence_complete"))
        )
    return True


def _condition_matches(
    condition: str,
    *,
    check_code: str,
    raw_status: str,
    details: Mapping[str, Any],
    raw_details_valid: bool,
) -> bool:
    if condition == "check_result_available_and_valid":
        if check_code == "ASOF001" and raw_status == "FAIL":
            return raw_status == "FAIL" and _nonempty_list(details.get("violations"))
        if raw_status == "PASS":
            return _pass_details_complete(check_code, details, raw_details_valid)
        return False
    if condition == "coverage_warning_evidence_complete":
        return raw_status == "WARNING" and _coverage_evidence_complete(
            check_code, details
        )
    if condition == "coverage_hard_failure_with_complete_evidence":
        return raw_status == "FAIL" and _coverage_evidence_complete(
            check_code, details
        )
    if condition == "sequence_integrity_deterministic_failure":
        return _continuity_deterministic_failure(
            check_code, raw_status, details
        )
    if condition == "freshness_hard_fail_result":
        return raw_status == "FAIL" and _freshness_fields_complete(details)
    if condition == "freshness_warning_with_explainable_evidence":
        if raw_status != "WARNING" or not details:
            return False
        return (
            details.get("cause_evidence_completeness") == "COMPLETE"
            and details.get("cause_confidence") in {"HIGH", "MEDIUM"}
            and details.get("freshness_cause_code")
            not in {None, "", "UNKNOWN_CAUSE"}
        )
    if condition == "return_validation_hard_failure":
        if raw_status != "FAIL":
            return False
        if check_code == "VAL001":
            return _nonempty_list(details.get("mismatches"))
        if check_code == "VAL002":
            return _nonempty_list(details.get("failures"))
        return False
    if condition == "minor_reconstruction_coverage_gap":
        return (
            raw_status == "WARNING"
            and _nonempty_list(details.get("missing_reconstruction_coverage"))
            and isinstance(details.get("inputs"), list)
            and bool(details.get("inputs"))
            and not details.get("reason")
        )
    if condition == "reference_comparison_warning_evidence_complete":
        return (
            raw_status == "WARNING"
            and _reference_comparison_warning_evidence(
                check_code, details
            )
        )
    if condition == "documented_reference_comparison_not_applicable":
        return (
            raw_status == "NA"
            and details.get("comparison_type") == "REFERENCE_COMPARISON"
            and bool(str(details.get("reason") or "").strip())
        )
    if condition == "strict_historical_evidence_complete":
        return (
            raw_status == "PASS"
            and details.get("system_replay_available") is True
            and details.get("source_asof_evidence_complete") is True
        )
    if condition == "asof002_evidence_incomplete":
        if raw_status == "WARNING":
            return True
        return raw_status == "PASS" and not (
            details.get("system_replay_available") is True
            and details.get("source_asof_evidence_complete") is True
        )
    if condition == "critical_check_unverifiable":
        # The engine reaches this fallback only after primary evidence
        # conditions have failed, or for a check with no primary mapping.
        return True
    # Anomaly review conditions are handled by the anomaly policy resolver.
    if condition.startswith("anomaly_review_"):
        return False
    raise RatingRuleConfigError(
        f"评级引擎未实现证据条件: {condition}",
        code="UNIMPLEMENTED_EVIDENCE_CONDITION",
    )


_STATUS_TO_COUNT = {
    "PASS": "passed_checks",
    "WARNING": "warning_checks",
    "FAIL": "failed_checks",
    "UNASSESSED": "unassessed_checks",
    "NA": "na_checks",
}


def _make_item(
    *,
    rule_id: str,
    check_code: str | None,
    reason_code: str,
    severity: str,
    message: str,
    rating_reason_code: str | None,
    count: int | None = None,
    count_field: str | None = None,
    review_evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "rule_id": rule_id,
        "check_code": check_code,
        "reason_code": reason_code,
        "severity": severity,
        "message": message,
        "rating_reason_code": rating_reason_code,
    }
    if count is not None:
        item["count"] = int(count)
        if count_field:
            item[count_field] = int(count)
    if review_evidence is not None:
        item["review_evidence"] = list(review_evidence)
    return item


def _make_rule_item(
    rule: Mapping[str, Any],
    *,
    check_code: str,
    reason_code: str,
    count: int | None = None,
    count_field: str | None = None,
    review_evidence: list[dict[str, Any]] | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    return _make_item(
        rule_id=str(rule["rule_id"]),
        check_code=check_code,
        reason_code=reason_code,
        severity=str(rule["severity"]),
        message=message or str(rule.get("message") or ""),
        rating_reason_code=(
            str(rule["rating_reason_code"])
            if rule.get("rating_reason_code") is not None
            else None
        ),
        count=count,
        count_field=count_field,
        review_evidence=review_evidence,
    )


def _policy_value(
    rules: RatingRuleSet,
    policy_key: str,
) -> Mapping[str, Any]:
    policy = rules.policy("quality_run_policy")
    value = policy.get(policy_key)
    if not isinstance(value, Mapping):
        raise RatingRuleConfigError(
            f"quality_run_policy 缺少配置: {policy_key}"
        )
    return value


def _make_policy_gap(
    rules: RatingRuleSet,
    policy_key: str,
    *,
    check_code: str | None = None,
    count: int | None = None,
    count_field: str | None = None,
) -> dict[str, Any]:
    policy = _policy_value(rules, policy_key)
    rule_id = str(policy.get("rule_id") or "")
    if rule_id not in rules.rule_by_id:
        raise RatingRuleConfigError(
            f"{policy_key} 引用未知规则: {rule_id}"
        )
    rule = rules.standard_rule(rule_id)
    return _make_rule_item(
        rule,
        check_code=check_code,
        reason_code=str(policy.get("reason_code") or ""),
        count=count,
        count_field=count_field,
        message=str(policy.get("message") or rule.get("message") or ""),
    )


def _make_standard_check(
    *,
    factor_id: str,
    check: Mapping[str, Any],
    raw_status: str,
    effective_status: str,
    severity: str,
    evidence_status: str,
    reason_code: str,
    matched_rule_id: str,
    evidence_condition: str | None,
    as_of_date: str,
) -> dict[str, Any]:
    return {
        "factor_id": factor_id,
        "check_code": check.get("check_code"),
        "check_category": check.get("check_category"),
        "result_status": raw_status,
        "raw_result_status": check.get("result_status"),
        "raw_severity": check.get("severity"),
        "severity": severity,
        "evidence_status": evidence_status,
        "reason_code": reason_code,
        "observed_value": check.get("actual_value"),
        "expected_value": check.get("expected_value"),
        "rule_version": check.get("rule_version"),
        "as_of_date": as_of_date,
        "effective_status": effective_status,
        "matched_rule_id": matched_rule_id,
        "evidence_condition": evidence_condition,
    }


def _check_source_status(
    rules: RatingRuleSet,
    check: Mapping[str, Any],
) -> tuple[str, dict[str, Any], bool]:
    details, valid = _check_details(check)
    return _raw_status(check, rules), details, valid


@dataclass
class _CheckOutcome:
    standard_check: dict[str, Any]
    hard_failures: list[dict[str, Any]]
    evidence_gaps: list[dict[str, Any]]
    warnings: list[dict[str, Any]]
    extra_rating_reasons: list[tuple[str, str]]
    review_evidence: list[dict[str, Any]]
    effective_status: str

    def items(self) -> Iterable[tuple[str, dict[str, Any]]]:
        for item in self.hard_failures:
            yield "hard_failures", item
        for item in self.evidence_gaps:
            yield "evidence_gaps", item
        for item in self.warnings:
            yield "warnings", item


def _empty_outcome(
    *,
    standard_check: dict[str, Any],
    effective_status: str,
) -> _CheckOutcome:
    return _CheckOutcome(
        standard_check=standard_check,
        hard_failures=[],
        evidence_gaps=[],
        warnings=[],
        extra_rating_reasons=[],
        review_evidence=[],
        effective_status=effective_status,
    )


def _put_item(outcome: _CheckOutcome, bucket: str, item: dict[str, Any]) -> None:
    if bucket == "hard_failures":
        outcome.hard_failures.append(item)
    elif bucket == "warnings":
        outcome.warnings.append(item)
    elif bucket == "evidence_gaps":
        outcome.evidence_gaps.append(item)
    else:
        raise RatingRuleConfigError(
            f"未知结果归类: {bucket}"
        )


def _regular_fallback_item(
    rules: RatingRuleSet,
    *,
    policy_key: str,
    check_code: str,
    use_message_from_policy: bool = True,
) -> tuple[dict[str, Any], Mapping[str, Any]]:
    policy = _policy_value(rules, policy_key)
    rule = rules.standard_rule(str(policy["rule_id"]))
    return (
        _make_rule_item(
            rule,
            check_code=check_code,
            reason_code=str(policy["reason_code"]),
            message=(
                str(policy.get("message") or rule.get("message") or "")
                if use_message_from_policy
                else None
            ),
        ),
        rule,
    )


def _resolve_regular_check(
    *,
    check: Mapping[str, Any],
    rules: RatingRuleSet,
    factor_id: str,
    as_of_date: str,
) -> _CheckOutcome:
    """Resolve one non-anomaly-policy check through the frozen matrix."""

    raw_status, details, details_valid = _check_source_status(rules, check)
    check_code = str(check.get("check_code") or "")
    catalog = rules.data.get("check_catalog") or {}
    matrix = rules.data.get("check_status_matrix") or {}

    if check_code not in catalog or check_code not in matrix:
        policy = _policy_value(rules, "unknown_check_code")
        qf009 = rules.standard_rule(str(policy["rule_id"]))
        item = _make_rule_item(
            qf009,
            check_code=check_code or None,
            reason_code=str(policy["reason_code"]),
            message=str(policy.get("message") or qf009.get("message") or ""),
        )
        standard = _make_standard_check(
            factor_id=factor_id,
            check=check,
            raw_status=raw_status,
            effective_status="UNASSESSED",
            severity=str(qf009["severity"]),
            evidence_status=str(qf009["evidence_status"]),
            reason_code=str(policy["reason_code"]),
            matched_rule_id=str(qf009["rule_id"]),
            evidence_condition=str(
                qf009.get("evidence_condition") or ""
            ) or None,
            as_of_date=as_of_date,
        )
        outcome = _empty_outcome(
            standard_check=standard, effective_status="UNASSESSED"
        )
        _put_item(outcome, "evidence_gaps", item)
        return outcome

    possible_statuses = catalog[check_code].get("possible_result_statuses") or []
    if raw_status not in possible_statuses:
        policy = _policy_value(rules, "unexpected_result_status")
        qf010 = rules.standard_rule(str(policy["rule_id"]))
        item = _make_rule_item(
            qf010,
            check_code=check_code,
            reason_code=str(policy["reason_code"]),
            message=str(policy.get("message") or qf010.get("message") or ""),
        )
        standard = _make_standard_check(
            factor_id=factor_id,
            check=check,
            raw_status=raw_status,
            effective_status="UNASSESSED",
            severity=str(qf010["severity"]),
            evidence_status=str(qf010["evidence_status"]),
            reason_code=str(policy["reason_code"]),
            matched_rule_id=str(qf010["rule_id"]),
            evidence_condition=str(
                qf010.get("evidence_condition") or ""
            ) or None,
            as_of_date=as_of_date,
        )
        outcome = _empty_outcome(
            standard_check=standard, effective_status="UNASSESSED"
        )
        _put_item(outcome, "evidence_gaps", item)
        return outcome

    refs = matrix[check_code].get(raw_status) or []
    matched_rule: Mapping[str, Any] | None = None
    matched_condition_reason = False
    condition_not_met = False
    for rule_id in refs:
        if rule_id == "ANOMALY_REVIEW_POLICY":
            # Caller handles anomaly WARNING before entering this function.
            continue
        rule = rules.standard_rule(str(rule_id))
        if rule_id == "QF007":
            matched_rule = rule
            break
        if _condition_matches(
            str(rule["evidence_condition"]),
            check_code=check_code,
            raw_status=raw_status,
            details=details,
            raw_details_valid=details_valid,
        ):
            matched_rule = rule
            matched_condition_reason = True
            break
    if matched_rule is None:
        matched_rule = rules.standard_rule("QF007")
        condition_not_met = True

    if matched_rule.get("rule_id") == "QF007":
        if raw_status == "NA" and not str(details.get("reason") or "").strip():
            policy = _policy_value(rules, "na_without_reason")
        elif condition_not_met:
            policy = _policy_value(rules, "condition_not_met")
        else:
            policy = None
        if policy is not None:
            reason_code = str(policy["reason_code"])
            message = str(policy.get("message") or matched_rule.get("message") or "")
        else:
            reason_code = _rule_reason_code(
                matched_rule, check_code=check_code, details=details
            )
            if not reason_code and not matched_condition_reason:
                reason_code = str(matched_rule.get("reason_code") or "")
            message = str(matched_rule.get("message") or "")
    else:
        reason_code = _rule_reason_code(
            matched_rule, check_code=check_code, details=details
        )
        message = str(matched_rule.get("message") or "")

    effective_status = str(matched_rule["effective_status"])
    rating_effect = str(matched_rule["rating_effect"])
    severity = str(matched_rule["severity"])
    evidence_status = str(matched_rule["evidence_status"])
    evidence_condition = str(matched_rule.get("evidence_condition") or "") or None
    item = _make_rule_item(
        matched_rule,
        check_code=check_code,
        reason_code=reason_code,
        message=message,
    )
    standard = _make_standard_check(
        factor_id=factor_id,
        check=check,
        raw_status=raw_status,
        effective_status=effective_status,
        severity=severity,
        evidence_status=evidence_status,
        reason_code=reason_code,
        matched_rule_id=str(matched_rule["rule_id"]),
        evidence_condition=evidence_condition,
        as_of_date=as_of_date,
    )
    outcome = _empty_outcome(
        standard_check=standard, effective_status=effective_status
    )
    if rating_effect == "FAIL":
        _put_item(outcome, "hard_failures", item)
    elif rating_effect == "WARNING":
        _put_item(outcome, "warnings", item)
    elif rating_effect == "UNASSESSED":
        _put_item(outcome, "evidence_gaps", item)
    elif rating_effect == "NONE":
        pass
    else:
        raise RatingRuleConfigError(
            f"规则 {matched_rule['rule_id']} 的 rating_effect 无效: {rating_effect}"
        )
    return outcome


def _candidate_profile(
    *,
    check_code: str,
    factor_code: str,
    fingerprint: str | None,
    resolution: str,
    semantic_status: str | None,
    review_valid: bool | None,
    is_default_pending: bool,
    preliminary_classification: str | None,
    review: AnomalyReviewResult | None,
    missing_fields: Sequence[str] = (),
    identity_error: str | None = None,
) -> dict[str, Any]:
    if review is not None:
        evidence = review.evidence()
        quality_run_id = review.quality_run_id
        previous_review_id = review.previous_review_id
        review_factor_code = review.factor_code
    else:
        evidence = {
            "fingerprint": fingerprint,
            "review_id": None,
            "review_status": None,
            "reviewer": None,
            "reviewed_at": None,
            "evidence_reference": None,
            "reason_code": None,
            "review_version": None,
        }
        quality_run_id = None
        previous_review_id = None
        review_factor_code = None
    profile: dict[str, Any] = {
        "check_code": check_code,
        "factor_code": factor_code,
        "resolution": resolution,
        "semantic_status": semantic_status,
        "review_valid": review_valid,
        "is_default_pending": is_default_pending,
        "preliminary_classification": preliminary_classification,
        "review_factor_code": review_factor_code,
        "quality_run_id": quality_run_id,
        "previous_review_id": previous_review_id,
        "missing_fields": sorted(dict.fromkeys(str(value) for value in missing_fields)),
        **evidence,
    }
    if identity_error:
        profile["identity_error"] = identity_error
    return profile


def _resolve_anomaly_check(
    *,
    check: Mapping[str, Any],
    rules: RatingRuleSet,
    factor_code: str,
    quality_run: Mapping[str, Any],
    factor_definition_version: str | None,
    construction_version: str | None,
    as_of_date: date,
    as_of_text: str,
    conn: sqlite3.Connection,
) -> _CheckOutcome:
    raw_status, details, _ = _check_source_status(rules, check)
    check_code = str(check.get("check_code") or "")
    candidates = details.get("candidate_anomalies")
    candidate_list = candidates if isinstance(candidates, list) else []
    anomaly_policy = rules.policy("anomaly_review_policy")

    if raw_status == "PASS" and candidate_list:
        policy = anomaly_policy["candidate_present_on_pass"]
        rule = rules.standard_rule(str(policy["rule_id"]))
        item = _make_rule_item(
            rule,
            check_code=check_code,
            reason_code=str(policy["reason_code"]),
            message=str(rule.get("message") or ""),
        )
        standard = _make_standard_check(
            factor_id=factor_code,
            check=check,
            raw_status=raw_status,
            effective_status="UNASSESSED",
            severity=str(rule["severity"]),
            evidence_status=str(rule["evidence_status"]),
            reason_code=str(policy["reason_code"]),
            matched_rule_id=str(rule["rule_id"]),
            evidence_condition=str(rule.get("evidence_condition") or "") or None,
            as_of_date=as_of_text,
        )
        outcome = _empty_outcome(
            standard_check=standard, effective_status="UNASSESSED"
        )
        _put_item(outcome, "evidence_gaps", item)
        return outcome

    if raw_status == "WARNING" and not candidate_list:
        policy = anomaly_policy["candidate_absence_on_warning"]
        rule = rules.standard_rule(str(policy["rule_id"]))
        item = _make_rule_item(
            rule,
            check_code=check_code,
            reason_code=str(policy["reason_code"]),
            message=str(rule.get("message") or ""),
        )
        standard = _make_standard_check(
            factor_id=factor_code,
            check=check,
            raw_status=raw_status,
            effective_status="UNASSESSED",
            severity=str(rule["severity"]),
            evidence_status=str(rule["evidence_status"]),
            reason_code=str(policy["reason_code"]),
            matched_rule_id=str(rule["rule_id"]),
            evidence_condition=str(rule.get("evidence_condition") or "") or None,
            as_of_date=as_of_text,
        )
        outcome = _empty_outcome(
            standard_check=standard, effective_status="UNASSESSED"
        )
        _put_item(outcome, "evidence_gaps", item)
        return outcome

    if raw_status != "WARNING" or not candidate_list:
        return _resolve_regular_check(
            check=check,
            rules=rules,
            factor_id=factor_code,
            as_of_date=as_of_text,
        )

    # WARNING with candidates: resolve human review by historical as-of.
    preclassification_defaults = (
        anomaly_policy.get("preclassification_defaults") or {}
    )
    invalid_effect = anomaly_policy["invalid_review_effect"]
    qf004_rule = rules.standard_rule("QF004")
    qf005_rule = rules.standard_rule("QF005")
    qf007_rule = rules.standard_rule("QF007")
    source_reason_codes = set(
        (
            anomaly_policy.get("qf005_evidence_contract") or {}
        ).get("source_reason_codes")
        or []
    )
    semantic_effects = anomaly_policy.get("semantic_status_effects") or {}
    profiles: list[dict[str, Any]] = []
    for candidate in candidate_list:
        preliminary_classification = None
        if isinstance(candidate, Mapping):
            preliminary_classification = (
                str(candidate.get("preliminary_classification"))
                if candidate.get("preliminary_classification") is not None
                else None
            )
        guessed_classification = preliminary_classification or "UNCLASSIFIED"
        try:
            identity = candidate_review_identity(
                factor_code=factor_code,
                check_code=check_code,
                check_details=details,
                candidate=candidate if isinstance(candidate, Mapping) else {},
                rule_version=str(quality_run.get("rule_version") or ""),
                construction_version=construction_version,
                factor_definition_version=factor_definition_version,
            )
        except (TypeError, ValueError) as exc:
            profiles.append(
                _candidate_profile(
                    check_code=check_code,
                    factor_code=factor_code,
                    fingerprint=None,
                    resolution="INVALID_CANDIDATE",
                    semantic_status=None,
                    review_valid=False,
                    is_default_pending=False,
                    preliminary_classification=preliminary_classification,
                    review=None,
                    missing_fields=("candidate_identity",),
                    identity_error=str(exc),
                )
            )
            continue

        fingerprint = str(identity["anomaly_fingerprint"])
        resolved = resolve_anomaly_review(
            fingerprint,
            as_of_date,
            conn=conn,
            factor_code=factor_code,
        )
        if not resolved.valid:
            profiles.append(
                _candidate_profile(
                    check_code=check_code,
                    factor_code=factor_code,
                    fingerprint=fingerprint,
                    resolution="INVALID_REVIEW",
                    semantic_status=None,
                    review_valid=False,
                    is_default_pending=False,
                    preliminary_classification=preliminary_classification,
                    review=resolved,
                    missing_fields=resolved.missing_fields,
                )
            )
            continue
        if resolved.has_eligible_review:
            profiles.append(
                _candidate_profile(
                    check_code=check_code,
                    factor_code=factor_code,
                    fingerprint=fingerprint,
                    resolution="VALID_REVIEW",
                    semantic_status=resolved.semantic_status,
                    review_valid=True,
                    is_default_pending=False,
                    preliminary_classification=preliminary_classification,
                    review=resolved,
                )
            )
            continue

        semantic = str(
            preclassification_defaults.get(
                guessed_classification, "PENDING_REVIEW"
            )
        )
        profiles.append(
            _candidate_profile(
                check_code=check_code,
                factor_code=factor_code,
                fingerprint=fingerprint,
                resolution=(
                    "PRECLASSIFIED"
                    if semantic == "UNKNOWN_CAUSE"
                    else "DEFAULT_PENDING"
                ),
                semantic_status=semantic,
                review_valid=None,
                is_default_pending=True,
                preliminary_classification=preliminary_classification,
                review=resolved,
            )
        )

    confirmed_errors = [
        profile
        for profile in profiles
        if profile.get("semantic_status") == "CONFIRMED_DATA_ERROR"
    ]
    invalid_profiles = [
        profile
        for profile in profiles
        if profile.get("resolution") in {"INVALID_REVIEW", "INVALID_CANDIDATE"}
        or profile.get("review_valid") is False
    ]
    warning_groups: dict[str, list[dict[str, Any]]] = {
        semantic: [
            profile
            for profile in profiles
            if profile.get("semantic_status") == semantic
        ]
        for semantic in ("UNKNOWN_CAUSE", "UNRESOLVED", "PENDING_REVIEW")
    }
    confirmed_valid = [
        profile
        for profile in profiles
        if profile.get("semantic_status") == "CONFIRMED_MARKET_EVENT"
    ]

    source_errors = [
        profile
        for profile in confirmed_errors
        if profile.get("resolution") == "VALID_REVIEW"
        and str(profile.get("reason_code") or "") in source_reason_codes
    ]

    if confirmed_errors:
        effective_status = "FAIL"
    elif invalid_profiles:
        effective_status = "UNASSESSED"
    elif any(warning_groups.values()):
        effective_status = "WARNING"
    elif confirmed_valid and len(confirmed_valid) == len(profiles):
        effective_status = "PASS"
    else:
        effective_status = "UNASSESSED"

    outcome = _empty_outcome(
        standard_check={}, effective_status=effective_status
    )

    if confirmed_errors:
        data_effect = semantic_effects["CONFIRMED_DATA_ERROR"]
        outcome.hard_failures.append(
            _make_rule_item(
                qf004_rule,
                check_code=check_code,
                reason_code=str(qf004_rule.get("reason_code") or ""),
                count=len(confirmed_errors),
                count_field=str(data_effect.get("count_field") or ""),
                review_evidence=confirmed_errors,
            )
        )
        if source_errors:
            outcome.hard_failures.append(
                _make_rule_item(
                    qf005_rule,
                    check_code=check_code,
                    reason_code=str(qf005_rule.get("reason_code") or ""),
                    count=len(source_errors),
                    review_evidence=source_errors,
                )
            )

    if invalid_profiles:
        outcome.evidence_gaps.append(
            _make_rule_item(
                qf007_rule,
                check_code=check_code,
                reason_code=str(invalid_effect["reason_code"]),
                count=len(invalid_profiles),
                review_evidence=invalid_profiles,
                message=str(
                    invalid_effect.get("message")
                    or qf007_rule.get("message")
                    or ""
                ),
            )
        )

    primary_warning_semantic: str | None = None
    for semantic in ("UNKNOWN_CAUSE", "UNRESOLVED", "PENDING_REVIEW"):
        group = warning_groups[semantic]
        if not group:
            continue
        if primary_warning_semantic is None:
            primary_warning_semantic = semantic
        effect = semantic_effects[semantic]
        outcome.warnings.append(
            _make_item(
                rule_id=str(effect["rule_id"]),
                check_code=check_code,
                reason_code=str(effect["reason_code"]),
                severity=str(effect["severity"]),
                message=str(effect["message"]),
                rating_reason_code=str(
                    effect.get("rating_reason_code") or ""
                ),
                count=len(group),
                count_field=str(effect.get("count_field") or ""),
                review_evidence=group,
            )
        )

    if confirmed_valid:
        valid_effect = semantic_effects["CONFIRMED_MARKET_EVENT"]
        outcome.extra_rating_reasons.append(
            (
                str(valid_effect["rating_reason_code"]),
                str(valid_effect["message"]),
            )
        )

    if effective_status == "FAIL":
        primary_reason = str(qf004_rule.get("reason_code") or "")
        primary_severity = str(qf004_rule["severity"])
        primary_evidence = str(qf004_rule["evidence_status"])
        primary_condition = str(qf004_rule.get("evidence_condition") or "") or None
    elif effective_status == "UNASSESSED":
        primary_reason = str(invalid_effect["reason_code"])
        primary_severity = str(qf007_rule["severity"])
        primary_evidence = str(qf007_rule["evidence_status"])
        primary_condition = str(invalid_effect.get("evidence_condition") or "") or None
    elif effective_status == "WARNING" and primary_warning_semantic:
        effect = semantic_effects[primary_warning_semantic]
        primary_reason = str(effect["reason_code"])
        primary_severity = str(effect["severity"])
        primary_evidence = "COMPLETE"
        primary_condition = str(effect.get("evidence_condition") or "") or None
    else:
        effect = semantic_effects["CONFIRMED_MARKET_EVENT"]
        primary_reason = str(effect["reason_code"])
        primary_severity = str(effect["severity"])
        primary_evidence = "COMPLETE"
        primary_condition = str(effect.get("evidence_condition") or "") or None

    if effective_status == "FAIL":
        matched_rule_id = "QF004"
    elif effective_status == "UNASSESSED":
        matched_rule_id = "QF007"
    elif primary_warning_semantic:
        matched_rule_id = str(
            semantic_effects[primary_warning_semantic]["rule_id"]
        )
    else:
        matched_rule_id = str(
            semantic_effects["CONFIRMED_MARKET_EVENT"]["rule_id"]
        )

    outcome.standard_check = _make_standard_check(
        factor_id=factor_code,
        check=check,
        raw_status=raw_status,
        effective_status=effective_status,
        severity=primary_severity,
        evidence_status=primary_evidence,
        reason_code=primary_reason,
        matched_rule_id=matched_rule_id,
        evidence_condition=primary_condition,
        as_of_date=as_of_text,
    )
    cutoff_used = (
        f"{(as_of_date + timedelta(days=1)).isoformat()}T00:00:00+08:00"
    )
    for profile in profiles:
        profile["as_of_date"] = as_of_text
        profile["reviewed_at_cutoff_used"] = cutoff_used
        profile["eligible_review_id"] = profile.get("review_id")
        profile["preclassification_default"] = (
            profile.get("semantic_status")
            if profile.get("is_default_pending")
            else None
        )
    outcome.review_evidence = profiles
    return outcome


@dataclass
class _RatingContext:
    conn: sqlite3.Connection
    run: Mapping[str, Any]
    report: Mapping[str, Any] | None
    checks_by_factor: Mapping[str, list[Mapping[str, Any]]]
    factors: Mapping[str, Mapping[str, Any]]
    as_of: date
    as_of_text: str
    rating_rule_version: str
    quality_rule_version: str
    factor_definition_version: str | None
    construction_version: str | None
    run_gap_keys: list[str]


def _quality_version_gap(
    rules: RatingRuleSet,
    run_version: str,
) -> str | None:
    known = {
        str(value)
        for value in (rules.data.get("known_quality_rule_versions") or [])
    }
    compatible = {
        str(value)
        for value in (rules.data.get("compatible_quality_rule_versions") or [])
    }
    if run_version in compatible:
        return None
    if run_version not in known:
        max_known = str(
            rules.data.get("max_known_quality_rule_version")
            or (max(known) if known else "")
        )
        if _version_greater(run_version, max_known):
            policy = _policy_value(
                rules, "future_incompatible_quality_rule_version"
            )
            raise RatingRequestError(
                str(policy.get("message") or "质量规则版本高于已登记版本"),
                code=str(
                    policy.get("reason_code")
                    or "FUTURE_INCOMPATIBLE_QUALITY_RULE_VERSION"
                ),
            )
    return "unknown_quality_rule_version"


def _parse_saved_date(value: Any) -> date | None:
    try:
        return _date_only(value)
    except RatingRequestError:
        return None


def _load_catalog(
    conn: sqlite3.Connection,
) -> dict[str, Mapping[str, Any]]:
    rows = conn.execute(
        """
        SELECT factor_code, series_status
        FROM factor_catalog ORDER BY factor_code
        """
    ).fetchall()
    return {
        str(row["factor_code"]).upper(): {key: row[key] for key in row.keys()}
        for row in rows
    }


def _load_provenance(
    conn: sqlite3.Connection,
    *,
    run: Mapping[str, Any],
    report: Mapping[str, Any] | None,
) -> tuple[str | None, str | None, list[str], bool]:
    """Return versions, provenance gap keys and report-placeholder flag."""

    run_id = run.get("run_id")
    report_build_id = report.get("build_run_id") if report else None
    report_mismatch = False
    if run_id is not None and report_build_id is not None:
        if str(run_id) != str(report_build_id):
            report_mismatch = True
    build_id = run_id if run_id is not None else report_build_id
    gaps: list[str] = []
    if build_id is None:
        gaps.extend(
            [
                "factor_definition_provenance_missing",
                "construction_version_provenance_missing",
            ]
        )
        return None, None, gaps, report_mismatch
    row = conn.execute(
        """
        SELECT catalog_version, construction_version
        FROM factor_data_runs WHERE run_id=?
        """,
        (build_id,),
    ).fetchone()
    if row is None:
        gaps.extend(
            [
                "factor_definition_provenance_missing",
                "construction_version_provenance_missing",
            ]
        )
        return None, None, gaps, report_mismatch
    factor_definition_version = (
        str(row["catalog_version"])
        if row["catalog_version"] not in (None, "")
        else None
    )
    construction_version = (
        str(row["construction_version"])
        if row["construction_version"] not in (None, "")
        else None
    )
    if factor_definition_version is None:
        gaps.append("factor_definition_provenance_missing")
    if construction_version is None:
        gaps.append("construction_version_provenance_missing")
    return factor_definition_version, construction_version, gaps, report_mismatch


def _build_rating_context(
    *,
    conn: sqlite3.Connection,
    run: Mapping[str, Any],
    factors: Mapping[str, Mapping[str, Any]],
    as_of: date,
    rating_rule_version: str,
    rules: RatingRuleSet,
) -> _RatingContext:
    report_value = run.get("report_json")
    report: Mapping[str, Any] | None = (
        report_value if isinstance(report_value, Mapping) else None
    )
    checks_by_factor = _group_checks(run)

    run_gap_keys: list[str] = []
    quality_rule_version = str(run.get("rule_version") or "")
    version_gap = _quality_version_gap(rules, quality_rule_version)
    if version_gap:
        run_gap_keys.append(version_gap)
    if str(run.get("status") or "").upper() != "SUCCESS":
        run_gap_keys.append("quality_run_not_success")

    run_as_of = _parse_saved_date(run.get("as_of_date"))
    if run_as_of is None or run_as_of != as_of:
        run_gap_keys.append("quality_run_as_of_mismatch")
    if report is None:
        run_gap_keys.append("report_check_mismatch")
    else:
        report_rule_version = str(report.get("rule_version") or "")
        if report_rule_version != quality_rule_version:
            run_gap_keys.append("report_check_mismatch")
        report_as_of = _parse_saved_date(report.get("as_of_date"))
        if run_as_of is not None and report_as_of != run_as_of:
            run_gap_keys.append("report_check_mismatch")

    factor_definition_version, construction_version, provenance_gaps, report_mismatch = (
        _load_provenance(conn, run=run, report=report)
    )
    run_gap_keys.extend(provenance_gaps)
    if report_mismatch:
        run_gap_keys.append("report_check_mismatch")

    if any(code not in factors for code in checks_by_factor):
        run_gap_keys.append("duplicate_or_orphan_checks")
    run_factor = run.get("factor_code")
    if run_factor is not None:
        expected_run_factor = str(run_factor).strip().upper()
        if any(
            code != expected_run_factor for code in checks_by_factor
        ):
            run_gap_keys.append("duplicate_or_orphan_checks")

    return _RatingContext(
        conn=conn,
        run=run,
        report=report,
        checks_by_factor=dict(checks_by_factor),
        factors=factors,
        as_of=as_of,
        as_of_text=as_of.isoformat(),
        rating_rule_version=rating_rule_version,
        quality_rule_version=quality_rule_version,
        factor_definition_version=factor_definition_version,
        construction_version=construction_version,
        run_gap_keys=list(dict.fromkeys(run_gap_keys)),
    )


def _group_checks(
    run: Mapping[str, Any],
) -> dict[str, list[Mapping[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for check in run.get("checks") or []:
        factor_code = str(check.get("factor_code") or "").upper()
        grouped[factor_code].append(check)
    return dict(grouped)


def _report_factor_counts_mismatch(
    context: _RatingContext,
    *,
    factor_code: str,
    checks: Sequence[Mapping[str, Any]],
    rules: RatingRuleSet,
) -> bool:
    if not isinstance(context.report, Mapping):
        return False
    factors = context.report.get("factors")
    if not isinstance(factors, Mapping):
        return bool(checks)
    summary = factors.get(factor_code)
    if summary is None:
        return bool(checks)
    if not isinstance(summary, Mapping):
        return True
    raw_counts = {
        "passed_checks": 0,
        "warning_checks": 0,
        "failed_checks": 0,
        "not_applicable_checks": 0,
    }
    for check in checks:
        raw_status = _raw_status(check, rules)
        if raw_status == "PASS":
            raw_counts["passed_checks"] += 1
        elif raw_status == "WARNING":
            raw_counts["warning_checks"] += 1
        elif raw_status == "FAIL":
            raw_counts["failed_checks"] += 1
        elif raw_status == "NA":
            raw_counts["not_applicable_checks"] += 1
    expected = {
        "total_checks": len(checks),
        **raw_counts,
    }
    for key, expected_value in expected.items():
        try:
            actual_value = int(summary.get(key))
        except (TypeError, ValueError):
            return True
        if actual_value != expected_value:
            return True
    return False


def _dedupe_and_sort_items(
    items: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in items:
        key = (
            str(item.get("rule_id") or ""),
            str(item.get("reason_code") or ""),
            str(item.get("check_code") or ""),
        )
        if key not in unique:
            unique[key] = dict(item)
    return sorted(
        unique.values(),
        key=lambda item: (
            str(item.get("check_code") or ""),
            str(item.get("rule_id") or ""),
            str(item.get("reason_code") or ""),
        ),
    )


def build_factor_rating_data_digest(
    *,
    factor_id: str,
    as_of_date: str,
    quality_run_id: int,
    quality_rule_version: str,
    rating_rule_version: str,
    factor_definition_version: str | None,
    construction_version: str | None,
    factor_series_status: Any,
    checks: Sequence[Mapping[str, Any]],
    review_evidence: Sequence[Mapping[str, Any]],
) -> str:
    """Build the canonical C3-1 data digest from stored evidence.

    This is a pure digest helper used by C3-2 write-time and read-time
    verification.  It deliberately accepts the stored review evidence rather
    than resolving the current review table, so later reviews cannot change a
    historical rating's digest.
    """

    check_payload: list[dict[str, Any]] = []
    for check in checks:
        details, valid = _check_details(check)
        if not valid:
            raw_details = check.get("details_json")
            try:
                fallback = (
                    json.loads(raw_details)
                    if raw_details not in (None, "")
                    else {}
                )
            except (TypeError, ValueError):
                fallback = {}
            details = fallback if isinstance(fallback, Mapping) else {}
        affected_dates = check.get("affected_dates")
        check_payload.append(
            {
                "factor_code": str(check.get("factor_code") or factor_id),
                "check_code": check.get("check_code"),
                "check_category": check.get("check_category"),
                "severity": check.get("severity"),
                "result_status": check.get("result_status"),
                "actual_value": check.get("actual_value"),
                "expected_value": check.get("expected_value"),
                "affected_count": check.get("affected_count"),
                "affected_dates": (
                    list(affected_dates)
                    if isinstance(affected_dates, (list, tuple))
                    else affected_dates
                ),
                "details": _strip_runtime_paths(details),
                "rule_version": check.get("rule_version"),
            }
        )
    check_payload.sort(key=_canonical_json)
    review_payload = [dict(item) for item in review_evidence]
    review_payload.sort(
        key=lambda item: (
            str(item.get("check_code") or ""),
            str(item.get("fingerprint") or ""),
            str(item.get("resolution") or ""),
            int(item.get("review_id") or 0),
            _canonical_json(item.get("missing_fields") or []),
        )
    )
    payload = {
        "factor_id": factor_id,
        "as_of_date": as_of_date,
        "quality_run_id": int(quality_run_id),
        "quality_rule_version": quality_rule_version,
        "rating_rule_version": rating_rule_version,
        "factor_definition_version": factor_definition_version,
        "construction_version": construction_version,
        "factor_series_status": factor_series_status,
        "checks": check_payload,
        "anomaly_review_evidence": review_payload,
    }
    return _digest_with_prefix(payload)


def build_factor_rating_input_digest(
    *,
    as_of_date: str,
    quality_run_id: int,
    quality_rule_version: str,
    rating_rule_version: str,
    results: Sequence[Mapping[str, Any]],
) -> str:
    """Build the C3-1 run-level input digest from factor data digests.

    The accepted batch envelope uses this exact payload.  C3-2 also uses it for
    a single-factor quality run with a one-element result list, and for no-result
    failure runs.
    """

    payload = {
        "as_of_date": as_of_date,
        "quality_run_id": int(quality_run_id),
        "quality_rule_version": quality_rule_version,
        "rating_rule_version": rating_rule_version,
        "factor_data_digests_sorted": sorted(
            [
                {
                    "factor_id": str(result["factor_id"]),
                    "data_digest": str(result["data_digest"]),
                }
                for result in results
            ],
            key=lambda item: item["factor_id"],
        ),
    }
    return _digest_with_prefix(payload)


def _factor_data_digest(
    *,
    context: _RatingContext,
    factor_code: str,
    rules: RatingRuleSet,
    checks: Sequence[Mapping[str, Any]],
    review_evidence: Sequence[Mapping[str, Any]],
    factor_row: Mapping[str, Any],
) -> str:
    return build_factor_rating_data_digest(
        factor_id=factor_code,
        as_of_date=context.as_of_text,
        quality_run_id=int(context.run["id"]),
        quality_rule_version=context.quality_rule_version,
        rating_rule_version=context.rating_rule_version,
        factor_definition_version=context.factor_definition_version,
        construction_version=context.construction_version,
        factor_series_status=factor_row.get("series_status"),
        checks=checks,
        review_evidence=review_evidence,
    )


def _final_rating(
    *,
    hard_failures: Sequence[Mapping[str, Any]],
    evidence_gaps: Sequence[Mapping[str, Any]],
    warnings: Sequence[Mapping[str, Any]],
) -> str:
    if hard_failures:
        return "FAIL"
    if evidence_gaps:
        return "UNASSESSED"
    if warnings:
        return "WARNING"
    return "PASS"


def _rating_reasons(
    items: Iterable[Mapping[str, Any]],
    extra: Iterable[tuple[str, str]],
) -> list[dict[str, str]]:
    reasons: dict[str, str] = {}
    for item in items:
        code = str(item.get("rating_reason_code") or "").strip()
        if not code:
            continue
        if code not in reasons:
            reasons[code] = str(item.get("message") or "")
    for code, message in extra:
        code = str(code or "").strip()
        if code and code not in reasons:
            reasons[code] = str(message or "")
    return [
        {"reason_code": code, "message": reasons[code]}
        for code in sorted(reasons)
    ]


def _sort_checks(checks: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    items = [dict(check) for check in checks]
    items.sort(
        key=lambda item: (
            str(item.get("check_code") or ""),
            str(item.get("result_status") or ""),
            str(item.get("effective_status") or ""),
            str(item.get("matched_rule_id") or ""),
            str(item.get("reason_code") or ""),
            str(item.get("rule_version") or ""),
        )
    )
    return items


def _sort_review_evidence(
    profiles: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    items = [dict(profile) for profile in profiles]
    items.sort(
        key=lambda item: (
            str(item.get("check_code") or ""),
            str(item.get("fingerprint") or ""),
            str(item.get("resolution") or ""),
            int(item.get("review_id") or 0),
            _canonical_json(item.get("missing_fields") or []),
        )
    )
    return items


def _asof_evidence_flags(
    checks: Sequence[Mapping[str, Any]],
) -> tuple[bool | None, bool | None]:
    for check in checks:
        if str(check.get("check_code") or "") != "ASOF002":
            continue
        details, valid = _check_details(check)
        if not valid:
            return None, None
        system = details.get("system_replay_available")
        source = details.get("source_asof_evidence_complete")
        return (
            system if isinstance(system, bool) else None,
            source if isinstance(source, bool) else None,
        )
    return None, None


def _calculate_factor_rating(
    *,
    context: _RatingContext,
    rules: RatingRuleSet,
    factor_code: str,
    generated_at: str,
) -> dict[str, Any]:
    factor_row = context.factors[factor_code]
    checks = list(context.checks_by_factor.get(factor_code, []))
    series_status = str(factor_row.get("series_status") or "").upper()
    generated = series_status in _ELIGIBLE_SERIES_STATUSES
    anomaly_codes = {
        str(value)
        for value in (
            rules.data.get("anomaly_review_policy", {}).get(
                "applies_to_check_codes"
            )
            or []
        )
    }

    hard_failures: list[dict[str, Any]] = []
    evidence_gaps: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    extra_rating_reasons: list[tuple[str, str]] = []
    standard_checks: list[dict[str, Any]] = []
    review_evidence: list[dict[str, Any]] = []
    counts = {
        "passed_checks": 0,
        "warning_checks": 0,
        "failed_checks": 0,
        "unassessed_checks": 0,
        "na_checks": 0,
    }

    for gap_key in context.run_gap_keys:
        evidence_gaps.append(_make_policy_gap(rules, gap_key))

    if not generated:
        evidence_gaps.append(
            _make_policy_gap(
                rules,
                "factor_without_generated_series",
            )
        )
    else:
        if not checks:
            evidence_gaps.append(
                _make_policy_gap(rules, "factor_without_quality_checks")
            )
        else:
            expected_codes = set(
                (rules.data.get("check_catalog") or {}).keys()
            )
            actual_codes = {
                str(check.get("check_code") or "") for check in checks
            }
            for missing_code in sorted(expected_codes - actual_codes):
                evidence_gaps.append(
                    _make_policy_gap(
                        rules,
                        "missing_required_check",
                        check_code=missing_code,
                    )
                )
            code_counts: dict[str, int] = defaultdict(int)
            for check in checks:
                code = str(check.get("check_code") or "")
                code_counts[code] += 1
            for duplicate_code in sorted(
                code for code, count in code_counts.items() if count > 1
            ):
                evidence_gaps.append(
                    _make_policy_gap(
                        rules,
                        "duplicate_check_code",
                        check_code=duplicate_code,
                    )
                )

            for check in checks:
                if (
                    str(check.get("rule_version") or "")
                    != context.quality_rule_version
                ):
                    evidence_gaps.append(
                        _make_policy_gap(
                            rules,
                            "check_rule_version_mismatch",
                            check_code=str(check.get("check_code") or "") or None,
                        )
                    )

        checks_to_resolve = sorted(
            checks,
            key=lambda check: (
                str(check.get("check_code") or ""),
                str(check.get("result_status") or ""),
                str(check.get("rule_version") or ""),
                str(check.get("id") or ""),
            ),
        )
        for check in checks_to_resolve:
            check_code = str(check.get("check_code") or "")
            if check_code in anomaly_codes:
                outcome = _resolve_anomaly_check(
                    check=check,
                    rules=rules,
                    factor_code=factor_code,
                    quality_run=context.run,
                    factor_definition_version=context.factor_definition_version,
                    construction_version=context.construction_version,
                    as_of_date=context.as_of,
                    as_of_text=context.as_of_text,
                    conn=context.conn,
                )
            else:
                outcome = _resolve_regular_check(
                    check=check,
                    rules=rules,
                    factor_id=factor_code,
                    as_of_date=context.as_of_text,
                )
            standard_checks.append(outcome.standard_check)
            hard_failures.extend(outcome.hard_failures)
            evidence_gaps.extend(outcome.evidence_gaps)
            warnings.extend(outcome.warnings)
            extra_rating_reasons.extend(outcome.extra_rating_reasons)
            review_evidence.extend(outcome.review_evidence)
            count_key = _STATUS_TO_COUNT.get(outcome.effective_status)
            if count_key is None:
                raise RatingRuleConfigError(
                    f"检查有效状态无法计数: {outcome.effective_status}"
                )
            counts[count_key] += 1

        if _report_factor_counts_mismatch(
            context,
            factor_code=factor_code,
            checks=checks,
            rules=rules,
        ):
            evidence_gaps.append(
                _make_policy_gap(
                    rules,
                    "report_check_mismatch",
                )
            )

    hard_failures = _dedupe_and_sort_items(hard_failures)
    evidence_gaps = _dedupe_and_sort_items(evidence_gaps)
    warnings = _dedupe_and_sort_items(warnings)
    standard_checks = _sort_checks(standard_checks)
    review_evidence = _sort_review_evidence(review_evidence)

    rating = _final_rating(
        hard_failures=hard_failures,
        evidence_gaps=evidence_gaps,
        warnings=warnings,
    )
    reasons = _rating_reasons(
        list(hard_failures) + list(evidence_gaps) + list(warnings),
        extra_rating_reasons,
    )
    system_replay_available, source_asof_evidence_complete = (
        _asof_evidence_flags(checks)
    )
    data_digest = _factor_data_digest(
        context=context,
        factor_code=factor_code,
        rules=rules,
        checks=checks,
        review_evidence=review_evidence,
        factor_row=factor_row,
    )
    return {
        "factor_id": factor_code,
        "rating": rating,
        "as_of_date": context.as_of_text,
        "rating_rule_version": context.rating_rule_version,
        "quality_rule_version": context.quality_rule_version,
        "quality_run_id": int(context.run["id"]),
        "data_digest": data_digest,
        "hard_failures": hard_failures,
        "evidence_gaps": evidence_gaps,
        "warnings": warnings,
        "passed_checks": counts["passed_checks"],
        "warning_checks": counts["warning_checks"],
        "failed_checks": counts["failed_checks"],
        "unassessed_checks": counts["unassessed_checks"],
        "na_checks": counts["na_checks"],
        "rating_reasons": reasons,
        "generated_at": generated_at,
        "system_replay_available": system_replay_available,
        "source_asof_evidence_complete": source_asof_evidence_complete,
        "factor_definition_version": context.factor_definition_version,
        "construction_version": context.construction_version,
        # Additional C3-1 audit fields (the required fields above remain
        # indexed by the frozen output contract).
        "checks": standard_checks,
        "review_evidence": review_evidence,
    }


def _calculation_error_result(
    *,
    context: _RatingContext,
    rules: RatingRuleSet,
    factor_code: str,
    generated_at: str,
    error: Exception,
) -> dict[str, Any]:
    factor_row = context.factors[factor_code]
    checks = list(context.checks_by_factor.get(factor_code, []))
    gaps: list[dict[str, Any]] = [
        _make_policy_gap(rules, gap_key)
        for gap_key in context.run_gap_keys
    ]
    calculation_gap = _make_policy_gap(
        rules, "factor_calculation_error"
    )
    calculation_gap["message"] = (
        f"{calculation_gap.get('message') or ''} ({error})"
    ).strip()
    gaps.append(calculation_gap)
    gaps = _dedupe_and_sort_items(gaps)
    system_flags, source_flags = _asof_evidence_flags(checks)
    data_digest = _factor_data_digest(
        context=context,
        factor_code=factor_code,
        rules=rules,
        checks=checks,
        review_evidence=[],
        factor_row=factor_row,
    )
    return {
        "factor_id": factor_code,
        "rating": "UNASSESSED",
        "as_of_date": context.as_of_text,
        "rating_rule_version": context.rating_rule_version,
        "quality_rule_version": context.quality_rule_version,
        "quality_run_id": int(context.run["id"]),
        "data_digest": data_digest,
        "hard_failures": [],
        "evidence_gaps": gaps,
        "warnings": [],
        "passed_checks": 0,
        "warning_checks": 0,
        "failed_checks": 0,
        "unassessed_checks": 0,
        "na_checks": 0,
        "rating_reasons": _rating_reasons(gaps, []),
        "generated_at": generated_at,
        "system_replay_available": system_flags,
        "source_asof_evidence_complete": source_flags,
        "factor_definition_version": context.factor_definition_version,
        "construction_version": context.construction_version,
        "checks": [],
        "review_evidence": [],
    }


def _batch_input_digest(
    *,
    context: _RatingContext,
    results: Sequence[Mapping[str, Any]],
) -> str:
    return build_factor_rating_input_digest(
        as_of_date=context.as_of_text,
        quality_run_id=int(context.run["id"]),
        quality_rule_version=context.quality_rule_version,
        rating_rule_version=context.rating_rule_version,
        results=results,
    )


def _rules_unavailable_context(
    *,
    conn: sqlite3.Connection,
    run: Mapping[str, Any],
    factors: Mapping[str, Mapping[str, Any]],
    as_of: date,
    rating_rule_version: str,
) -> _RatingContext:
    report_value = run.get("report_json")
    report = report_value if isinstance(report_value, Mapping) else None
    factor_definition_version, construction_version, _, _ = _load_provenance(
        conn, run=run, report=report
    )
    return _RatingContext(
        conn=conn,
        run=run,
        report=report,
        checks_by_factor=_group_checks(run),
        factors=factors,
        as_of=as_of,
        as_of_text=as_of.isoformat(),
        rating_rule_version=rating_rule_version,
        quality_rule_version=str(run.get("rule_version") or ""),
        factor_definition_version=factor_definition_version,
        construction_version=construction_version,
        run_gap_keys=[],
    )


def _rules_unavailable_result(
    *,
    context: _RatingContext,
    factor_code: str,
    rating_rule_version: str,
    generated_at: str,
) -> dict[str, Any]:
    factor_row = context.factors[factor_code]
    checks = list(context.checks_by_factor.get(factor_code, []))
    gap = {
        "rule_id": "QF010",
        "check_code": None,
        "reason_code": "RATING_RULE_FILE_MISSING",
        "severity": "HIGH",
        "message": "评级规则文件缺失或无法读取。",
        "rating_reason_code": "RATING_INPUT_CONSISTENCY_FAILURE",
    }
    data_digest = _factor_data_digest(
        context=context,
        factor_code=factor_code,
        rules=None,  # type: ignore[arg-type]
        checks=checks,
        review_evidence=[],
        factor_row=factor_row,
    )
    system_replay_available, source_asof_evidence_complete = (
        _asof_evidence_flags(checks)
    )
    return {
        "factor_id": factor_code,
        "rating": "UNASSESSED",
        "as_of_date": context.as_of_text,
        "rating_rule_version": rating_rule_version,
        "quality_rule_version": context.quality_rule_version,
        "quality_run_id": int(context.run["id"]),
        "data_digest": data_digest,
        "hard_failures": [],
        "evidence_gaps": [gap],
        "warnings": [],
        "passed_checks": 0,
        "warning_checks": 0,
        "failed_checks": 0,
        "unassessed_checks": 0,
        "na_checks": 0,
        "rating_reasons": _rating_reasons([gap], []),
        "generated_at": generated_at,
        "system_replay_available": system_replay_available,
        "source_asof_evidence_complete": source_asof_evidence_complete,
        "factor_definition_version": context.factor_definition_version,
        "construction_version": context.construction_version,
        "checks": [],
        "review_evidence": [],
    }


def _apply_expected_digest_mismatch(
    result: dict[str, Any],
    *,
    rules: RatingRuleSet,
    expected_data_digest: str,
) -> dict[str, Any]:
    if str(result.get("data_digest") or "") == str(expected_data_digest):
        return result
    gap = _make_policy_gap(rules, "data_digest_mismatch")
    result["evidence_gaps"] = _dedupe_and_sort_items(
        [*result.get("evidence_gaps", []), gap]
    )
    result["rating"] = _final_rating(
        hard_failures=result.get("hard_failures", []),
        evidence_gaps=result["evidence_gaps"],
        warnings=result.get("warnings", []),
    )
    reasons: dict[str, str] = {
        str(item.get("reason_code")): str(item.get("message") or "")
        for item in result.get("rating_reasons", [])
        if item.get("reason_code")
    }
    code = str(gap.get("rating_reason_code") or "")
    if code and code not in reasons:
        reasons[code] = str(gap.get("message") or "")
    result["rating_reasons"] = [
        {"reason_code": reason_code, "message": reasons[reason_code]}
        for reason_code in sorted(reasons)
    ]
    return result


def _open_readonly(db: str | Path) -> sqlite3.Connection:
    path = Path(db).resolve()
    if not path.is_file():
        raise RatingRequestError(
            f"数据库不存在: {path}", code="DATABASE_NOT_FOUND"
        )
    conn = sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=30
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _check_quality_run_scope(
    run: Mapping[str, Any],
    *,
    factor_id: str | None,
) -> None:
    if factor_id is None:
        if run.get("factor_code") is not None:
            raise RatingRequestError(
                "全目录批量评级要求多因子质量运行",
                code="QUALITY_RUN_SCOPE_MISMATCH",
            )
        return
    run_factor = run.get("factor_code")
    if (
        run_factor is not None
        and str(run_factor).strip().upper() != factor_id
    ):
        raise RatingRequestError(
            "质量运行属于其他因子，不能用于当前因子",
            code="QUALITY_RUN_FACTOR_MISMATCH",
        )


def calculate_factor_quality_rating(
    factor_id: str,
    as_of_date: Any,
    quality_run_id: int,
    rating_rule_version: str = RATING_RULE_VERSION,
    *,
    db: str | Path = OUT_DB,
    rules_path: str | Path | None = None,
    expected_data_digest: str | None = None,
) -> dict[str, Any]:
    """Calculate one factor's rating from an existing quality run.

    This is a read-only calculation function.  It does not persist a rating
    run or snapshot.
    """

    factor_code = _normalise_factor_id(factor_id)
    as_of = _date_only(as_of_date)
    run_id = _normalise_quality_run_id(quality_run_id)
    run = get_quality_run(run_id, db=Path(db))
    if run is None:
        raise RatingRequestError(
            "指定的质量运行不存在，不能产生可追溯评级",
            code="QUALITY_RUN_NOT_FOUND",
        )
    _check_quality_run_scope(run, factor_id=factor_code)
    conn = _open_readonly(db)
    try:
        factors = _load_catalog(conn)
        if factor_code not in factors:
            raise RatingRequestError(
                "因子不在 factor_catalog 中",
                code="FACTOR_NOT_FOUND",
            )
        generated_at = _now_iso()
        try:
            rules = load_rating_rules(
                rating_rule_version, rules_path=rules_path
            )
        except RatingRuleConfigError as rules_error:
            context = _rules_unavailable_context(
                conn=conn,
                run=run,
                factors=factors,
                as_of=as_of,
                rating_rule_version=str(rating_rule_version),
            )
            return _rules_unavailable_result(
                context=context,
                factor_code=factor_code,
                rating_rule_version=str(rating_rule_version),
                generated_at=generated_at,
            )
        context = _build_rating_context(
            conn=conn,
            run=run,
            factors=factors,
            as_of=as_of,
            rating_rule_version=rules.rating_rule_version,
            rules=rules,
        )
        result = _calculate_factor_rating(
            context=context,
            rules=rules,
            factor_code=factor_code,
            generated_at=generated_at,
        )
        if expected_data_digest is not None:
            result = _apply_expected_digest_mismatch(
                result,
                rules=rules,
                expected_data_digest=expected_data_digest,
            )
        return result
    finally:
        conn.close()


def calculate_all_factor_quality_ratings(
    as_of_date: Any,
    quality_run_id: int,
    rating_rule_version: str = RATING_RULE_VERSION,
    *,
    db: str | Path = OUT_DB,
    rules_path: str | Path | None = None,
    expected_data_digests: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Calculate ratings for all factor-catalog factors in one quality run."""

    as_of = _date_only(as_of_date)
    run_id = _normalise_quality_run_id(quality_run_id)
    run = get_quality_run(run_id, db=Path(db))
    if run is None:
        raise RatingRequestError(
            "指定的质量运行不存在，不能产生可追溯评级",
            code="QUALITY_RUN_NOT_FOUND",
        )
    _check_quality_run_scope(run, factor_id=None)
    conn = _open_readonly(db)
    try:
        factors = _load_catalog(conn)
        generated_at = _now_iso()
        try:
            rules = load_rating_rules(
                rating_rule_version, rules_path=rules_path
            )
        except RatingRuleConfigError as rules_error:
            context = _rules_unavailable_context(
                conn=conn,
                run=run,
                factors=factors,
                as_of=as_of,
                rating_rule_version=str(rating_rule_version),
            )
            results = [
                _rules_unavailable_result(
                    context=context,
                    factor_code=factor_code,
                    rating_rule_version=str(rating_rule_version),
                    generated_at=generated_at,
                )
                for factor_code in sorted(factors)
            ]
            return {
                "rating_run_id": None,
                "as_of_date": context.as_of_text,
                "quality_run_id": int(context.run["id"]),
                "rating_rule_version": str(rating_rule_version),
                "quality_rule_version": context.quality_rule_version,
                "generated_at": generated_at,
                "input_digest": _batch_input_digest(
                    context=context,
                    results=results,
                ),
                "run_status": "PARTIAL" if results else "FAILED",
                "error_summary": (
                    "QUALITY_RATING_RULES_UNAVAILABLE: "
                    f"{rules_error}"
                ),
                "results": results,
            }
        context = _build_rating_context(
            conn=conn,
            run=run,
            factors=factors,
            as_of=as_of,
            rating_rule_version=rules.rating_rule_version,
            rules=rules,
        )
        results: list[dict[str, Any]] = []
        errors: list[str] = []
        for factor_code in sorted(factors):
            try:
                result = _calculate_factor_rating(
                    context=context,
                    rules=rules,
                    factor_code=factor_code,
                    generated_at=generated_at,
                )
            except Exception as exc:  # noqa: BLE001 - partial batch contract
                errors.append(f"{factor_code}: {exc}")
                result = _calculation_error_result(
                    context=context,
                    rules=rules,
                    factor_code=factor_code,
                    generated_at=generated_at,
                    error=exc,
                )
            results.append(result)
        if expected_data_digests:
            normalized_expected = {
                str(key).strip().upper(): value
                for key, value in expected_data_digests.items()
            }
            for result in results:
                expected = normalized_expected.get(
                    str(result.get("factor_id") or "").upper()
                )
                if expected is not None:
                    _apply_expected_digest_mismatch(
                        result,
                        rules=rules,
                        expected_data_digest=expected,
                    )
        run_status = "PARTIAL" if errors else "SUCCESS"
        if not results:
            run_status = "FAILED"
        return {
            "rating_run_id": None,
            "as_of_date": context.as_of_text,
            "quality_run_id": int(context.run["id"]),
            "rating_rule_version": context.rating_rule_version,
            "quality_rule_version": context.quality_rule_version,
            "generated_at": generated_at,
            "input_digest": _batch_input_digest(
                context=context,
                results=results,
            ),
            "run_status": run_status,
            "error_summary": "; ".join(errors) if errors else None,
            "results": results,
        }
    finally:
        conn.close()
