"""C3-1 rating core, contract, batch and no-side-effect tests."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from portfolio_system import factor_quality_rating as rating_module
from portfolio_system.factor_quality_rating import (
    RatingRequestError,
    calculate_all_factor_quality_ratings,
    calculate_factor_quality_rating,
)
from portfolio_system.tests.factor_rating_support import (
    add_review,
    clear_factor_versions,
    count_rows,
    delete_all_checks,
    delete_check,
    fresh_case,
    generated_factor_codes,
    get_check_details,
    insert_check,
    mutate_report_factor_count,
    rating_template,
    set_asof_evidence,
    set_quality_rule_version,
    set_quality_run_factor_code,
    update_check,
)


MARKET = "MARKET"
REQUIRED_RESULT_FIELDS = {
    "factor_id",
    "rating",
    "as_of_date",
    "rating_rule_version",
    "quality_rule_version",
    "quality_run_id",
    "data_digest",
    "hard_failures",
    "evidence_gaps",
    "warnings",
    "passed_checks",
    "warning_checks",
    "failed_checks",
    "unassessed_checks",
    "na_checks",
    "rating_reasons",
    "generated_at",
    "system_replay_available",
    "source_asof_evidence_complete",
    "factor_definition_version",
    "construction_version",
}


def _without_generated_at(value):
    if isinstance(value, dict):
        return {
            key: _without_generated_at(item)
            for key, item in value.items()
            if key != "generated_at"
        }
    if isinstance(value, list):
        return [_without_generated_at(item) for item in value]
    return value


class RatingBasicTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.template = rating_template()
        self.db = fresh_case(Path(self._tmp.name))
        self.as_of = self.template.as_of
        self.run_id = self.template.quality_run_id

    def rating(
        self,
        factor_code: str = MARKET,
        *,
        expected_data_digest: str | None = None,
    ) -> dict:
        return calculate_factor_quality_rating(
            factor_code,
            self.as_of,
            self.run_id,
            db=self.db,
            expected_data_digest=expected_data_digest,
        )

    def silence_anomalies(self, factor_code: str = MARKET) -> None:
        update_check(
            self.db,
            factor_code,
            "ANOM002",
            status="PASS",
            details={
                "candidate_anomalies": [],
                "candidate_error_count": 0,
            },
        )

    def standard_check(self, result: dict, check_code: str) -> dict:
        return next(
            item
            for item in result["checks"]
            if item["check_code"] == check_code
        )

    # T301 ---------------------------------------------------------------
    def test_t301_all_checks_pass(self) -> None:
        self.silence_anomalies()
        result = self.rating()
        self.assertTrue(REQUIRED_RESULT_FIELDS.issubset(result))
        self.assertEqual(result["rating"], "PASS")
        self.assertEqual(result["factor_id"], MARKET)
        self.assertEqual(result["as_of_date"], self.as_of)
        self.assertEqual(result["rating_rule_version"], "2.1.5")
        self.assertEqual(result["quality_rule_version"], "2.1.4")
        self.assertIsInstance(result["quality_run_id"], int)
        self.assertEqual(result["quality_run_id"], self.run_id)
        self.assertTrue(result["data_digest"].startswith("sha256:"))
        self.assertEqual(result["passed_checks"], 24)
        self.assertEqual(result["warning_checks"], 0)
        self.assertEqual(result["failed_checks"], 0)
        self.assertEqual(result["unassessed_checks"], 0)
        self.assertEqual(result["na_checks"], 0)
        self.assertEqual(result["hard_failures"], [])
        self.assertEqual(result["evidence_gaps"], [])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["rating_reasons"], [])
        self.assertIs(result["system_replay_available"], True)
        self.assertIs(result["source_asof_evidence_complete"], True)
        self.assertTrue(result["factor_definition_version"])
        self.assertTrue(result["construction_version"])
        self.assertEqual(result["review_evidence"], [])
        self.assertEqual(len(result["checks"]), 24)
        self.assertTrue(
            all(
                isinstance(item, dict)
                and set(item) == {"reason_code", "message"}
                for item in result["rating_reasons"]
            )
        )

    # T302 ---------------------------------------------------------------
    def test_t302_coverage_warning_with_complete_evidence(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db, MARKET, "COV001", status="WARNING"
        )
        result = self.rating()
        self.assertEqual(result["rating"], "WARNING")
        self.assertEqual(result["passed_checks"], 23)
        self.assertEqual(result["warning_checks"], 1)
        self.assertEqual(result["failed_checks"], 0)
        self.assertEqual(result["evidence_gaps"], [])
        self.assertEqual(
            [item["rule_id"] for item in result["warnings"]],
            ["W-COV001"],
        )
        self.assertIn(
            "COVERAGE_WARNING",
            {item["reason_code"] for item in result["rating_reasons"]},
        )

    # T303 ---------------------------------------------------------------
    def test_t303_deterministic_sequence_failure(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "CON002",
            status="FAIL",
            details={
                "conflict_groups": [
                    {
                        "period_label": "2022-01-07",
                        "duplicate_count": 2,
                    }
                ]
            },
        )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        self.assertEqual(result["passed_checks"], 23)
        self.assertEqual(result["failed_checks"], 1)
        self.assertEqual(
            [item["rule_id"] for item in result["hard_failures"]],
            ["QF006"],
        )
        self.assertEqual(result["hard_failures"][0]["check_code"], "CON002")
        self.assertIn(
            "SEQUENCE_INTEGRITY_HARD_FAIL",
            {item["reason_code"] for item in result["rating_reasons"]},
        )

    # T304 ---------------------------------------------------------------
    def test_t304_unverifiable_check_is_not_accepted_as_pass(self) -> None:
        self.silence_anomalies()
        # ASOF001 is FAIL-shaped, but its required violation evidence is
        # absent.  It must fall through to QF007 rather than become a hard
        # ASOF failure or a default PASS.
        update_check(
            self.db,
            MARKET,
            "ASOF001",
            status="FAIL",
            details={"violations": []},
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertEqual(result["hard_failures"], [])
        self.assertTrue(
            any(
                item["rule_id"] == "QF007"
                for item in result["evidence_gaps"]
            )
        )
        outcome = self.standard_check(result, "ASOF001")
        self.assertEqual(outcome["result_status"], "FAIL")
        self.assertEqual(outcome["effective_status"], "UNASSESSED")
        self.assertEqual(outcome["matched_rule_id"], "QF007")

    # T305 ---------------------------------------------------------------
    def test_t305_missing_required_check_is_qf009(self) -> None:
        self.silence_anomalies()
        delete_check(self.db, MARKET, "VAL001")
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        missing = [
            item
            for item in result["evidence_gaps"]
            if item["rule_id"] == "QF009"
            and item["reason_code"] == "MISSING_REQUIRED_CHECK"
        ]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["check_code"], "VAL001")
        # Missing quality rows are not fabricated into the five counts.
        self.assertEqual(
            result["passed_checks"]
            + result["warning_checks"]
            + result["failed_checks"]
            + result["unassessed_checks"]
            + result["na_checks"],
            23,
        )
        self.assertEqual(result["passed_checks"], 23)
        self.assertNotIn(
            "VAL001",
            [item["check_code"] for item in result["checks"]],
        )

    # T306 ---------------------------------------------------------------
    def test_t306_na_without_reason_is_qf007(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "SRC001",
            status="NOT_APPLICABLE",
            details={
                "comparison_type": "REFERENCE_COMPARISON",
                "reason": "",
            },
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF007"
                and item["reason_code"] == "NA_REASON_MISSING"
                for item in result["evidence_gaps"]
            )
        )
        self.assertEqual(
            self.standard_check(result, "SRC001")["effective_status"],
            "UNASSESSED",
        )

    # T307 ---------------------------------------------------------------
    def test_t307_legal_reference_na_is_not_a_gap(self) -> None:
        self.silence_anomalies()
        for check_code in ("SRC001", "SRC002", "SRC003"):
            update_check(
                self.db,
                MARKET,
                check_code,
                status="NOT_APPLICABLE",
                details={
                    "comparison_type": "REFERENCE_COMPARISON",
                    "reason": "测试：参考来源不可用于严格对照判定",
                },
            )
        result = self.rating()
        self.assertEqual(result["rating"], "PASS")
        self.assertEqual(result["na_checks"], 3)
        self.assertEqual(result["passed_checks"], 21)
        self.assertEqual(result["evidence_gaps"], [])
        for check_code in ("SRC001", "SRC002", "SRC003"):
            outcome = self.standard_check(result, check_code)
            self.assertEqual(outcome["effective_status"], "NA")
            self.assertEqual(outcome["matched_rule_id"], "NA_LEGAL_REFERENCE")

    # T308 ---------------------------------------------------------------
    def test_t308_unknown_check_code_is_qf009(self) -> None:
        self.silence_anomalies()
        insert_check(
            self.db,
            MARKET,
            "TEST999",
            status="PASS",
            severity="WARNING",
            details={"test": True},
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertEqual(result["passed_checks"], 24)
        self.assertEqual(result["unassessed_checks"], 1)
        unknown = [
            item
            for item in result["evidence_gaps"]
            if item["rule_id"] == "QF009"
            and item["reason_code"] == "UNKNOWN_CHECK_RULE"
        ]
        self.assertEqual(len(unknown), 1)
        self.assertEqual(unknown[0]["check_code"], "TEST999")
        outcome = self.standard_check(result, "TEST999")
        self.assertEqual(outcome["effective_status"], "UNASSESSED")

    # T309 ---------------------------------------------------------------
    def test_t309_generated_factor_without_checks_is_qf009(self) -> None:
        delete_all_checks(self.db, MARKET)
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertEqual(result["checks"], [])
        self.assertEqual(
            sum(
                result[key]
                for key in (
                    "passed_checks",
                    "warning_checks",
                    "failed_checks",
                    "unassessed_checks",
                    "na_checks",
                )
            ),
            0,
        )
        self.assertTrue(
            any(
                item["rule_id"] == "QF009"
                and item["reason_code"] == "NO_QUALITY_CHECKS"
                for item in result["evidence_gaps"]
            )
        )
        self.assertIsNone(result["system_replay_available"])
        self.assertIsNone(result["source_asof_evidence_complete"])

    # T310 / T366 --------------------------------------------------------
    def test_t310_missing_quality_run_is_rejected(self) -> None:
        with self.assertRaises(RatingRequestError) as context:
            calculate_factor_quality_rating(
                MARKET,
                self.as_of,
                999999,
                db=self.db,
            )
        self.assertEqual(context.exception.code, "QUALITY_RUN_NOT_FOUND")
        with self.assertRaises(RatingRequestError) as context:
            calculate_factor_quality_rating(
                MARKET,
                self.as_of,
                "not-an-integer",  # type: ignore[arg-type]
                db=self.db,
            )
        self.assertEqual(context.exception.code, "INVALID_QUALITY_RUN_ID")

    def test_t366_quality_run_scope_and_factor_association(self) -> None:
        set_quality_run_factor_code(self.db, "LOW_VOL")
        with self.assertRaises(RatingRequestError) as context:
            self.rating()
        self.assertEqual(
            context.exception.code, "QUALITY_RUN_FACTOR_MISMATCH"
        )
        set_quality_run_factor_code(self.db, MARKET)
        with self.assertRaises(RatingRequestError) as context:
            calculate_all_factor_quality_ratings(
                self.as_of,
                self.run_id,
                db=self.db,
            )
        self.assertEqual(
            context.exception.code, "QUALITY_RUN_SCOPE_MISMATCH"
        )

    # T347 / T348 / T349 / T350 ------------------------------------------
    def test_t347_mixed_check_rule_version_is_qf010_unassessed(self) -> None:
        self.silence_anomalies()
        update_check(
            self.db,
            MARKET,
            "VAL001",
            rule_version="2.1.3",
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF010"
                and item["reason_code"] == "CHECK_RULE_VERSION_MISMATCH"
                and item["check_code"] == "VAL001"
                for item in result["evidence_gaps"]
            )
        )

    def test_t348_report_summary_mismatch_is_qf010(self) -> None:
        self.silence_anomalies()
        mutate_report_factor_count(
            self.db,
            MARKET,
            "passed_checks",
            23,
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF010"
                and item["reason_code"]
                == "QUALITY_RUN_REPORT_CHECK_MISMATCH"
                for item in result["evidence_gaps"]
            )
        )

    def test_t349_provenance_missing_is_qf010(self) -> None:
        self.silence_anomalies()
        clear_factor_versions(self.db)
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        reasons = {
            item["reason_code"]
            for item in result["evidence_gaps"]
            if item["rule_id"] == "QF010"
        }
        self.assertIn("FACTOR_DEFINITION_VERSION_MISSING", reasons)
        self.assertIn("CONSTRUCTION_VERSION_MISSING", reasons)
        self.assertIsNone(result["factor_definition_version"])
        self.assertIsNone(result["construction_version"])

    def test_t350_quality_rule_version_unknown_and_future(self) -> None:
        self.silence_anomalies()
        set_quality_rule_version(self.db, "2.0.9")
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF010"
                and item["reason_code"]
                == "UNSUPPORTED_QUALITY_RULE_VERSION"
                for item in result["evidence_gaps"]
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            future_db = fresh_case(Path(tmp))
            set_quality_rule_version(future_db, "2.2.0")
            with self.assertRaises(RatingRequestError) as context:
                calculate_factor_quality_rating(
                    MARKET,
                    self.as_of,
                    self.run_id,
                    db=future_db,
                )
            self.assertEqual(
                context.exception.code,
                "FUTURE_INCOMPATIBLE_QUALITY_RULE_VERSION",
            )

    def test_t351_missing_rule_file_is_unassessed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "factor_quality_rating_rules_missing.json"
            result = calculate_factor_quality_rating(
                MARKET,
                self.as_of,
                self.run_id,
                db=self.db,
                rules_path=missing,
            )
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertEqual(result["hard_failures"], [])
        self.assertTrue(
            any(
                item["rule_id"] == "QF010"
                and item["reason_code"] == "RATING_RULE_FILE_MISSING"
                for item in result["evidence_gaps"]
            )
        )
        self.assertIn(
            "RATING_INPUT_CONSISTENCY_FAILURE",
            {item["reason_code"] for item in result["rating_reasons"]},
        )
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "factor_quality_rating_rules_missing.json"
            batch = calculate_all_factor_quality_ratings(
                self.as_of,
                self.run_id,
                db=self.db,
                rules_path=missing,
            )
        self.assertEqual(batch["run_status"], "PARTIAL")
        self.assertIn("QUALITY_RATING_RULES_UNAVAILABLE", batch["error_summary"])
        self.assertEqual(len(batch["results"]), 13)
        self.assertTrue(
            all(item["rating"] == "UNASSESSED" for item in batch["results"])
        )

    # T352 ---------------------------------------------------------------
    def test_t352_batch_identifies_all_catalog_factors(self) -> None:
        batch = calculate_all_factor_quality_ratings(
            self.as_of,
            self.run_id,
            db=self.db,
        )
        self.assertEqual(batch["run_status"], "SUCCESS")
        self.assertEqual(len(batch["results"]), 13)
        self.assertTrue(batch["input_digest"].startswith("sha256:"))
        self.assertIsNone(batch["rating_run_id"])
        self.assertIsNone(batch["error_summary"])
        by_factor = {
            item["factor_id"]: item for item in batch["results"]
        }
        generated = set(generated_factor_codes(self.db))
        self.assertEqual(len(generated), 5)
        for factor_code, result in by_factor.items():
            if factor_code in generated:
                self.assertEqual(result["rating"], "WARNING")
                self.assertEqual(len(result["checks"]), 24)
                self.assertEqual(result["unassessed_checks"], 0)
            else:
                self.assertEqual(result["rating"], "UNASSESSED")
                self.assertEqual(result["checks"], [])
                self.assertTrue(
                    any(
                        item["rule_id"] == "QF009"
                        and item["reason_code"] == "NO_GENERATED_SERIES"
                        for item in result["evidence_gaps"]
                    )
                )

    # T353 ---------------------------------------------------------------
    def test_t353_factor_evidence_mutation_is_isolated(self) -> None:
        before = {
            factor: self.rating(factor)
            for factor in ("BOND", "LOW_VOL")
        }
        update_check(
            self.db,
            MARKET,
            "FRESH001",
            status="FAIL",
            details={"expected_periods_late": 5},
        )
        after = {
            factor: self.rating(factor)
            for factor in ("BOND", "LOW_VOL")
        }
        for factor in before:
            self.assertEqual(
                _without_generated_at(before[factor]),
                _without_generated_at(after[factor]),
            )
        self.assertEqual(self.rating(MARKET)["rating"], "FAIL")

    # T354 ---------------------------------------------------------------
    def test_t354_batch_partial_calculation_error_is_explicit(self) -> None:
        original = rating_module._calculate_factor_rating

        def side_effect(**kwargs):
            if kwargs["factor_code"] == MARKET:
                raise RuntimeError("synthetic factor calculation error")
            return original(**kwargs)

        with mock.patch.object(
            rating_module,
            "_calculate_factor_rating",
            side_effect=side_effect,
        ):
            batch = calculate_all_factor_quality_ratings(
                self.as_of,
                self.run_id,
                db=self.db,
            )
        self.assertEqual(batch["run_status"], "PARTIAL")
        self.assertIn("MARKET", batch["error_summary"])
        market = next(
            item
            for item in batch["results"]
            if item["factor_id"] == MARKET
        )
        self.assertEqual(market["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF009"
                and item["reason_code"] == "RATING_CALCULATION_ERROR"
                for item in market["evidence_gaps"]
            )
        )
        others = [
            item
            for item in batch["results"]
            if item["factor_id"] != MARKET
        ]
        self.assertTrue(all(item["rating"] in {"PASS", "WARNING", "UNASSESSED", "FAIL"} for item in others))

    # T356 ---------------------------------------------------------------
    def test_t356_rating_has_no_database_side_effects(self) -> None:
        add_review(
            self.db,
            factor_code=MARKET,
            review_status="CONFIRMED_MARKET_EVENT",
            reviewed_at="2023-12-01T10:00:00+08:00",
            quality_run_id=self.run_id,
        )

        def digest(query: str) -> str:
            conn = sqlite3.connect(self.db)
            try:
                rows = [
                    tuple(row)
                    for row in conn.execute(query).fetchall()
                ]
            finally:
                conn.close()
            payload = json.dumps(
                rows,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            return hashlib.sha256(payload.encode("utf-8")).hexdigest()

        queries = {
            "return_series": (
                "SELECT * FROM factor_return_series "
                "ORDER BY factor_code, observation_date"
            ),
            "catalog_quality": (
                "SELECT factor_code, quality_status FROM factor_catalog "
                "ORDER BY factor_code"
            ),
            "quality_checks": (
                "SELECT * FROM factor_quality_checks ORDER BY id"
            ),
            "quality_runs": (
                "SELECT * FROM factor_quality_runs ORDER BY id"
            ),
            "reviews": (
                "SELECT * FROM factor_quality_anomaly_reviews ORDER BY id"
            ),
        }
        before = {name: digest(query) for name, query in queries.items()}
        before_snapshots = count_rows(self.db, "factor_quality_snapshots")
        self.rating()
        calculate_all_factor_quality_ratings(
            self.as_of,
            self.run_id,
            db=self.db,
        )
        after = {name: digest(query) for name, query in queries.items()}
        self.assertEqual(before, after)
        self.assertEqual(
            count_rows(self.db, "factor_quality_snapshots"),
            before_snapshots,
        )

    def test_t328_stale_data_digest_is_qf010(self) -> None:
        baseline = self.rating()
        old_digest = baseline["data_digest"]
        add_review(
            self.db,
            factor_code=MARKET,
            review_status="CONFIRMED_MARKET_EVENT",
            reviewed_at="2023-12-01T10:00:00+08:00",
            quality_run_id=self.run_id,
        )
        stale = self.rating(expected_data_digest=old_digest)
        self.assertNotEqual(stale["data_digest"], old_digest)
        self.assertEqual(stale["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF010"
                and item["reason_code"] == "DATA_DIGEST_MISMATCH"
                for item in stale["evidence_gaps"]
            )
        )
        matching = self.rating(expected_data_digest=stale["data_digest"])
        self.assertEqual(matching["rating"], "WARNING")
        self.assertFalse(
            any(
                item["reason_code"] == "DATA_DIGEST_MISMATCH"
                for item in matching["evidence_gaps"]
            )
        )

    def test_t355_counts_actual_check_rows_only(self) -> None:
        self.silence_anomalies()
        delete_check(self.db, MARKET, "VAL001")
        insert_check(
            self.db,
            MARKET,
            "TEST999",
            status="PASS",
            severity="WARNING",
            details={"test": True},
        )
        result = self.rating()
        total_counted = (
            result["passed_checks"]
            + result["warning_checks"]
            + result["failed_checks"]
            + result["unassessed_checks"]
            + result["na_checks"]
        )
        self.assertEqual(total_counted, 24)
        self.assertEqual(len(result["checks"]), 24)
        self.assertEqual(result["passed_checks"], 23)
        self.assertEqual(result["unassessed_checks"], 1)
        self.assertEqual(
            {
                item["reason_code"]
                for item in result["evidence_gaps"]
                if item["rule_id"] == "QF009"
            },
            {"MISSING_REQUIRED_CHECK", "UNKNOWN_CHECK_RULE"},
        )

    # T357 ---------------------------------------------------------------
    def test_t357_rating_is_deterministic(self) -> None:
        add_review(
            self.db,
            factor_code=MARKET,
            review_status="CONFIRMED_MARKET_EVENT",
            reviewed_at="2023-12-01T10:00:00+08:00",
            quality_run_id=self.run_id,
        )
        first = self.rating()
        second = self.rating()
        self.assertEqual(first["data_digest"], second["data_digest"])
        self.assertEqual(
            _without_generated_at(first),
            _without_generated_at(second),
        )

    def test_t357_digests_exclude_generated_at(self) -> None:
        with mock.patch.object(
            rating_module,
            "_now_iso",
            return_value="2000-01-01T00:00:00+00:00",
        ):
            first = self.rating()
        with mock.patch.object(
            rating_module,
            "_now_iso",
            return_value="2001-01-01T00:00:00+00:00",
        ):
            second = self.rating()
        self.assertNotEqual(first["generated_at"], second["generated_at"])
        self.assertEqual(first["data_digest"], second["data_digest"])
        self.assertEqual(
            _without_generated_at(first),
            _without_generated_at(second),
        )
        with mock.patch.object(
            rating_module,
            "_now_iso",
            return_value="2002-01-01T00:00:00+00:00",
        ):
            batch_first = calculate_all_factor_quality_ratings(
                self.as_of,
                self.run_id,
                db=self.db,
            )
        with mock.patch.object(
            rating_module,
            "_now_iso",
            return_value="2003-01-01T00:00:00+00:00",
        ):
            batch_second = calculate_all_factor_quality_ratings(
                self.as_of,
                self.run_id,
                db=self.db,
            )
        self.assertNotEqual(
            batch_first["generated_at"], batch_second["generated_at"]
        )
        self.assertEqual(
            batch_first["input_digest"], batch_second["input_digest"]
        )

    def test_t357_digests_exclude_runtime_paths_and_check_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_a = fresh_case(root / "a")
            db_b = fresh_case(root / "b")
            details = get_check_details(db_b, MARKET, "ASOF002")
            source = dict(details.get("candidate_reference_source") or {})
            source["path"] = str(root / "another-benchmark.db")
            update_check(
                db_b,
                MARKET,
                "ASOF002",
                details={"candidate_reference_source": source},
            )
            conn = sqlite3.connect(db_b)
            try:
                conn.execute(
                    """
                    UPDATE factor_quality_checks SET id = id + 100000
                    WHERE quality_run_id=?
                    """,
                    (self.run_id,),
                )
                conn.commit()
            finally:
                conn.close()
            rating_a = calculate_factor_quality_rating(
                MARKET,
                self.as_of,
                self.run_id,
                db=db_a,
            )
            rating_b = calculate_factor_quality_rating(
                MARKET,
                self.as_of,
                self.run_id,
                db=db_b,
            )
            self.assertEqual(
                rating_a["data_digest"], rating_b["data_digest"]
            )
            self.assertEqual(
                _without_generated_at(rating_a),
                _without_generated_at(rating_b),
            )
            batch_a = calculate_all_factor_quality_ratings(
                self.as_of,
                self.run_id,
                db=db_a,
            )
            batch_b = calculate_all_factor_quality_ratings(
                self.as_of,
                self.run_id,
                db=db_b,
            )
            self.assertEqual(
                batch_a["input_digest"], batch_b["input_digest"]
            )

    # T368 ---------------------------------------------------------------
    def test_t368_current_five_generated_factors_derive_fail(self) -> None:
        for factor_code in generated_factor_codes(self.db):
            set_asof_evidence(
                self.db,
                factor_code,
                status="WARNING",
                system_replay_available=False,
                source_asof_evidence_complete=False,
            )
            update_check(
                self.db,
                factor_code,
                "FRESH001",
                status="FAIL",
                details={"expected_periods_late": 5},
            )
        batch = calculate_all_factor_quality_ratings(
            self.as_of,
            self.run_id,
            db=self.db,
        )
        generated = set(generated_factor_codes(self.db))
        for item in batch["results"]:
            if item["factor_id"] not in generated:
                self.assertEqual(item["rating"], "UNASSESSED")
                continue
            self.assertEqual(item["rating"], "FAIL")
            self.assertTrue(
                any(
                    failure["rule_id"] == "QF002"
                    for failure in item["hard_failures"]
                )
            )
            self.assertTrue(
                any(
                    warning["rule_id"] == "AR-PENDING-REVIEW"
                    for warning in item["warnings"]
                )
            )
            self.assertTrue(
                any(
                    gap["rule_id"] == "QF008"
                    for gap in item["evidence_gaps"]
                )
            )


if __name__ == "__main__":
    unittest.main()
