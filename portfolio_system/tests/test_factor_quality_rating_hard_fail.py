"""C3-1 hard-rule and evidence-condition tests (T311-T346)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from portfolio_system.factor_quality_rating import (
    calculate_factor_quality_rating,
)
from portfolio_system.tests.factor_rating_support import (
    fresh_case,
    rating_template,
    set_asof_evidence,
    update_check,
)


MARKET = "MARKET"


class HardRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.template = rating_template()
        self.db = fresh_case(Path(self._tmp.name))
        self.as_of = self.template.as_of
        self.run_id = self.template.quality_run_id

    def rating(self, db: Path | None = None) -> dict:
        return calculate_factor_quality_rating(
            MARKET,
            self.as_of,
            self.run_id,
            db=db or self.db,
        )

    def silence_anomalies(self, db: Path | None = None) -> None:
        update_check(
            db or self.db,
            MARKET,
            "ANOM002",
            status="PASS",
            details={
                "candidate_anomalies": [],
                "candidate_error_count": 0,
            },
        )

    # T311 ---------------------------------------------------------------
    def test_t311_asof_filter_failure(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "ASOF001",
            status="FAIL",
            details={
                "violations": [
                    {
                        "observation_date": "2023-12-05",
                        "reason": "observation after as_of",
                    }
                ]
            },
        )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        self.assertEqual(
            [item["rule_id"] for item in result["hard_failures"]],
            ["QF001"],
        )
        self.assertEqual(result["passed_checks"], 23)
        self.assertEqual(result["failed_checks"], 1)

    # T312 ---------------------------------------------------------------
    def test_t312_freshness_hard_fail(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "FRESH001",
            status="FAIL",
            details={"expected_periods_late": 5},
        )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        self.assertEqual(
            [item["rule_id"] for item in result["hard_failures"]],
            ["QF002"],
        )
        self.assertEqual(
            result["hard_failures"][0]["reason_code"],
            "FRESHNESS_HARD_FAIL",
        )

    # T313 ---------------------------------------------------------------
    def test_t313_return_reconstruction_failure(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "VAL001",
            status="FAIL",
            details={
                "mismatches": [
                    {
                        "period_label": "2022-01-07",
                        "absolute_difference": 0.01,
                    }
                ]
            },
        )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        self.assertEqual(
            [item["rule_id"] for item in result["hard_failures"]],
            ["QF003"],
        )

    # T314 ---------------------------------------------------------------
    def test_t314_return_basis_failure(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "VAL002",
            status="FAIL",
            details={
                "failures": [
                    {
                        "series_id": "WIND::H00985.CSI",
                        "reason": "return basis mismatch",
                    }
                ]
            },
        )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        self.assertEqual(
            [item["rule_id"] for item in result["hard_failures"]],
            ["QF003"],
        )
        self.assertEqual(
            result["hard_failures"][0]["check_code"], "VAL002"
        )

    # T337 ---------------------------------------------------------------
    def test_t316_passes_do_not_outvote_a_hard_failure(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "FRESH001",
            status="FAIL",
            details={"expected_periods_late": 5},
        )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        self.assertEqual(result["passed_checks"], 23)
        self.assertEqual(result["failed_checks"], 1)
        self.assertEqual(
            [item["rule_id"] for item in result["hard_failures"]],
            ["QF002"],
        )

    def test_t317_hard_failure_wins_over_asof_evidence_gap(self) -> None:
        self.silence_anomalies()
        set_asof_evidence(
            self.db,
            MARKET,
            status="WARNING",
            system_replay_available=False,
            source_asof_evidence_complete=False,
        )
        update_check(
            self.db,
            MARKET,
            "FRESH001",
            status="FAIL",
            details={"expected_periods_late": 5},
        )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        self.assertTrue(
            any(
                item["rule_id"] == "QF002"
                for item in result["hard_failures"]
            )
        )
        self.assertTrue(
            any(
                item["rule_id"] == "QF008"
                for item in result["evidence_gaps"]
            )
        )

    def test_t340_coverage_warning_uses_warning_rule(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "COV002",
            status="WARNING",
        )
        result = self.rating()
        self.assertEqual(result["rating"], "WARNING")
        self.assertEqual(result["passed_checks"], 23)
        self.assertEqual(
            [item["rule_id"] for item in result["warnings"]],
            ["W-COV002"],
        )

    # T337 ---------------------------------------------------------------
    def test_t337_con001_duplicate_requires_complete_evidence(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "CON001",
            status="WARNING",
            details={
                "duplicate_groups": [
                    {"period_label": "2022-01-07", "count": 2}
                ]
            },
        )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        self.assertEqual(
            [item["rule_id"] for item in result["hard_failures"]],
            ["QF006"],
        )
        self.assertEqual(result["hard_failures"][0]["check_code"], "CON001")

        with tempfile.TemporaryDirectory() as tmp:
            db = fresh_case(Path(tmp))
            self.silence_anomalies(db)
            update_check(
                db,
                MARKET,
                "CON001",
                status="WARNING",
                details={"duplicate_groups": []},
            )
            incomplete = self.rating(db)
            self.assertEqual(incomplete["rating"], "UNASSESSED")
            self.assertEqual(incomplete["hard_failures"], [])
            self.assertTrue(
                any(
                    item["rule_id"] == "QF007"
                    and item["check_code"] == "CON001"
                    for item in incomplete["evidence_gaps"]
                )
            )
            self.assertFalse(
                any(
                    item["rule_id"] == "QF006"
                    for item in incomplete["hard_failures"]
                )
            )

    # T338 ---------------------------------------------------------------
    def test_t338_sequence_failures_are_qf006(self) -> None:
        cases = {
            "CON002": "conflict_groups",
            "CON003": "date_order_failures",
            "CON004": "frequency_failures",
            "CON005": "invalid_dates",
            "CON006": "range_failures",
        }
        for check_code, key in cases.items():
            with self.subTest(check_code=check_code):
                with tempfile.TemporaryDirectory() as tmp:
                    db = fresh_case(Path(tmp))
                    self.silence_anomalies(db)
                    update_check(
                        db,
                        MARKET,
                        check_code,
                        status="FAIL",
                        details={key: [{"period_label": "2022-01-07"}]},
                    )
                    result = self.rating(db)
                    self.assertEqual(result["rating"], "FAIL")
                    self.assertTrue(
                        any(
                            item["rule_id"] == "QF006"
                            and item["check_code"] == check_code
                            for item in result["hard_failures"]
                        )
                    )

    def _assert_coverage_hard_fail(self, check_code: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = fresh_case(Path(tmp))
            self.silence_anomalies(db)
            update_check(db, MARKET, check_code, status="FAIL")
            result = self.rating(db)
            self.assertEqual(result["rating"], "FAIL")
            self.assertTrue(
                any(
                    item["rule_id"] == "QF011"
                    and item["check_code"] == check_code
                    for item in result["hard_failures"]
                )
            )

    def _assert_coverage_missing_reference(self, check_code: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = fresh_case(Path(tmp))
            self.silence_anomalies(db)
            update_check(
                db,
                MARKET,
                check_code,
                status="FAIL",
                replace_details=True,
                details={"reason": "reference calendar unavailable"},
            )
            result = self.rating(db)
            self.assertEqual(result["rating"], "UNASSESSED")
            self.assertTrue(
                any(
                    item["rule_id"] == "QF007"
                    and item["check_code"] == check_code
                    for item in result["evidence_gaps"]
                )
            )
            self.assertFalse(
                any(
                    item["rule_id"] == "QF011"
                    for item in result["hard_failures"]
                )
            )

    # T339 / T342 --------------------------------------------------------
    def test_t339_coverage_hard_fail_cov001(self) -> None:
        self._assert_coverage_hard_fail("COV001")

    def test_t342_coverage_hard_fail_cov006(self) -> None:
        self._assert_coverage_hard_fail("COV006")

    # T341 / T343 --------------------------------------------------------
    def test_t341_coverage_missing_reference_cov001(self) -> None:
        self._assert_coverage_missing_reference("COV001")

    def test_t343_coverage_missing_reference_cov006(self) -> None:
        self._assert_coverage_missing_reference("COV006")

    # T344 ---------------------------------------------------------------
    def test_t344_freshness_warning_requires_explainable_evidence(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "FRESH001",
            status="WARNING",
            details={
                "cause_evidence_completeness": "PARTIAL",
                "cause_confidence": "LOW",
                "freshness_cause_code": "UNKNOWN_CAUSE",
            },
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF007"
                and item["check_code"] == "FRESH001"
                for item in result["evidence_gaps"]
            )
        )
        self.assertFalse(
            any(
                item["rule_id"] == "W-FRESH001"
                for item in result["warnings"]
            )
        )

    # T345 ---------------------------------------------------------------
    def test_t345_val003_warning_requires_source_evidence(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "VAL003",
            status="WARNING",
            details={
                "missing_reconstruction_coverage": [
                    {"period_label": "2022-01-07"}
                ],
                "inputs": [],
                "reason": "source unavailable",
            },
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF007"
                and item["check_code"] == "VAL003"
                for item in result["evidence_gaps"]
            )
        )

    # T346 ---------------------------------------------------------------
    def test_t346_reference_warning_requires_complete_evidence(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "SRC002",
            status="WARNING",
            details={
                "definition_status": "SAME",
                "mismatches": [{"period_label": "2022-01-07"}],
                "missing_factor_labels_in_candidate": [],
            },
        )
        positive = self.rating()
        self.assertEqual(positive["rating"], "WARNING")
        self.assertTrue(
            any(
                item["rule_id"] == "W-SRC002"
                for item in positive["warnings"]
            )
        )
        self.assertEqual(positive["evidence_gaps"], [])

        update_check(
            self.db,
            MARKET,
            "SRC002",
            details={"mismatches": [], "missing_factor_labels_in_candidate": []},
        )
        negative = self.rating()
        self.assertEqual(negative["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF007"
                and item["check_code"] == "SRC002"
                for item in negative["evidence_gaps"]
            )
        )


if __name__ == "__main__":
    unittest.main()
