"""C3-1 rating evidence and historical-review tests (T358-T365)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

import pandas as pd

from portfolio_system.factor_quality_engine import run_quality_checks
from portfolio_system.factor_quality_rating import (
    calculate_factor_quality_rating,
)
from portfolio_system.factor_quality_rating_reviews import (
    resolve_anomaly_review,
)
from portfolio_system.tests.factor_rating_support import (
    add_review,
    candidate_identity,
    complete_review_evidence,
    count_rows,
    fresh_case,
    insert_review_raw,
    rating_template,
    set_anomaly_classification,
    set_asof_evidence,
)
from portfolio_system.tests.factor_perturbation_support import (
    build_fixture,
    copy_case,
)


MARKET = "MARKET"
ANOM = "ANOM002"
REVIEW_VERSION = "v2.1-anomaly-review-1.0"


def _without_generated_at(result: dict) -> dict:
    return {
        key: value
        for key, value in result.items()
        if key != "generated_at"
    }


class HistoricalReviewAsOfTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.template = rating_template()
        self.db = fresh_case(Path(self._tmp.name))
        self.as_of = self.template.as_of
        self.run_id = self.template.quality_run_id

    def rating(self) -> dict:
        return calculate_factor_quality_rating(
            MARKET,
            self.as_of,
            self.run_id,
            db=self.db,
        )

    def resolve(self, candidate_index: int, as_of: str | None = None):
        identity = candidate_identity(
            self.db,
            factor_code=MARKET,
            check_code=ANOM,
            candidate_index=candidate_index,
            quality_run_id=self.run_id,
        )
        return resolve_anomaly_review(
            identity["anomaly_fingerprint"],
            as_of or self.as_of,
            db=self.db,
            factor_code=MARKET,
        )

    def review(
        self,
        candidate_index: int,
        *,
        status: str = "CONFIRMED_MARKET_EVENT",
        reviewed_at: str,
        reviewer: str | None = "reviewer-1",
        evidence=complete_review_evidence(),
    ):
        return add_review(
            self.db,
            factor_code=MARKET,
            check_code=ANOM,
            candidate_index=candidate_index,
            review_status=status,
            reviewed_at=reviewed_at,
            reviewer=reviewer,
            evidence=evidence,
            quality_run_id=self.run_id,
        )

    def assert_pending_warning(self, result: dict, *, count: int = 2) -> None:
        self.assertEqual(result["rating"], "WARNING")
        pending = [
            item
            for item in result["warnings"]
            if item["rule_id"] == "AR-PENDING-REVIEW"
        ]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["pending_count"], count)
        self.assertEqual(
            [item["rule_id"] for item in result["warnings"]],
            ["AR-PENDING-REVIEW"],
        )
        self.assertEqual(result["evidence_gaps"], [])

    # T358 ---------------------------------------------------------------
    def test_t318_pending_anomaly_is_a_warning_with_count(self) -> None:
        result = self.rating()
        self.assert_pending_warning(result)
        self.assertIn(
            "ANOMALY_PENDING_REVIEW",
            {item["reason_code"] for item in result["rating_reasons"]},
        )

    def test_t320_unclassified_candidate_is_unknown_cause(self) -> None:
        set_anomaly_classification(
            self.db,
            MARKET,
            ANOM,
            "UNCLASSIFIED",
            quality_run_id=self.run_id,
        )
        result = self.rating()
        self.assertEqual(result["rating"], "WARNING")
        self.assertEqual(result["evidence_gaps"], [])
        self.assertEqual(
            [item["rule_id"] for item in result["warnings"]],
            ["AR-UNKNOWN-CAUSE"],
        )
        self.assertEqual(result["warnings"][0]["unknown_cause_count"], 2)
        self.assertIn(
            "ANOMALY_UNKNOWN_CAUSE",
            {item["reason_code"] for item in result["rating_reasons"]},
        )
        for item in result["review_evidence"]:
            self.assertEqual(item["resolution"], "PRECLASSIFIED")
            self.assertEqual(item["semantic_status"], "UNKNOWN_CAUSE")
            self.assertEqual(
                item["preclassification_default"], "UNKNOWN_CAUSE"
            )

    def test_t321_asof002_warning_without_hard_failure_is_unassessed(self) -> None:
        set_asof_evidence(
            self.db,
            MARKET,
            status="WARNING",
            system_replay_available=False,
            source_asof_evidence_complete=False,
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertEqual(result["hard_failures"], [])
        self.assertTrue(
            any(
                item["rule_id"] == "QF008"
                and item["check_code"] == "ASOF002"
                for item in result["evidence_gaps"]
            )
        )

    def test_t315_confirmed_data_error_is_qf004(self) -> None:
        for candidate_index in (0, 1):
            self.review(
                candidate_index,
                status="CONFIRMED_DATA_ERROR",
                reviewed_at="2023-12-01T10:00:00+08:00",
                evidence=complete_review_evidence(
                    reason_code="CONFIRMED_DATA_ERROR"
                ),
            )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        self.assertTrue(
            any(
                item["rule_id"] == "QF004"
                for item in result["hard_failures"]
            )
        )
        self.assertFalse(
            any(
                item["rule_id"] == "QF005"
                for item in result["hard_failures"]
            )
        )

    def test_t319_confirmed_market_event_does_not_downgrade(self) -> None:
        for candidate_index in (0, 1):
            self.review(
                candidate_index,
                reviewed_at="2023-12-01T10:00:00+08:00",
            )
        result = self.rating()
        self.assertEqual(result["rating"], "PASS")
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["evidence_gaps"], [])
        self.assertEqual(result["hard_failures"], [])
        self.assertIn(
            "ANOMALY_CONFIRMED_VALID",
            {item["reason_code"] for item in result["rating_reasons"]},
        )

    def test_t322_system_available_source_incomplete_is_qf008(self) -> None:
        set_asof_evidence(
            self.db,
            MARKET,
            status="PASS",
            system_replay_available=True,
            source_asof_evidence_complete=False,
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertIs(result["system_replay_available"], True)
        self.assertIs(result["source_asof_evidence_complete"], False)
        self.assertTrue(
            any(
                item["rule_id"] == "QF008"
                for item in result["evidence_gaps"]
            )
        )

    def test_t323_source_complete_system_unavailable_is_qf008(self) -> None:
        set_asof_evidence(
            self.db,
            MARKET,
            status="PASS",
            system_replay_available=False,
            source_asof_evidence_complete=True,
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertIs(result["system_replay_available"], False)
        self.assertIs(result["source_asof_evidence_complete"], True)
        self.assertTrue(
            any(
                item["rule_id"] == "QF008"
                for item in result["evidence_gaps"]
            )
        )

    def test_t324_both_strict_evidence_fields_allow_rating(self) -> None:
        for candidate_index in (0, 1):
            self.review(
                candidate_index,
                reviewed_at="2023-12-01T10:00:00+08:00",
            )
        result = self.rating()
        self.assertEqual(result["rating"], "PASS")
        self.assertIs(result["system_replay_available"], True)
        self.assertIs(result["source_asof_evidence_complete"], True)
        self.assertFalse(
            any(
                item["rule_id"] == "QF008"
                for item in result["evidence_gaps"]
            )
        )

    def test_t325_missing_available_at_evidence_is_qf008(self) -> None:
        set_asof_evidence(
            self.db,
            MARKET,
            status="WARNING",
            system_replay_available=True,
            source_asof_evidence_complete=False,
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF008"
                and item["check_code"] == "ASOF002"
                for item in result["evidence_gaps"]
            )
        )

    def test_t326_missing_revision_evidence_is_qf008(self) -> None:
        set_asof_evidence(
            self.db,
            MARKET,
            status="WARNING",
            system_replay_available=True,
            source_asof_evidence_complete=False,
        )
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF008"
                for item in result["evidence_gaps"]
            )
        )

    def test_t336_qf005_requires_complete_source_reason_evidence(self) -> None:
        self.review(
            0,
            status="CONFIRMED_DATA_ERROR",
            reviewed_at="2023-12-01T10:00:00+08:00",
            evidence=complete_review_evidence(
                reason_code="CRITICAL_SOURCE_MISSING"
            ),
        )
        self.review(
            1,
            reviewed_at="2023-12-01T10:00:00+08:00",
        )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        qf005 = [
            item
            for item in result["hard_failures"]
            if item["rule_id"] == "QF005"
        ]
        self.assertEqual(len(qf005), 1)
        self.assertEqual(qf005[0]["count"], 1)

    def test_t327_future_revision_does_not_allow_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = build_fixture(root / "fixture")
            db, benchmark = copy_case(fixture, root / "case")
            conn = sqlite3.connect(db)
            try:
                columns = [
                    row[1]
                    for row in conn.execute(
                        "PRAGMA table_info(factor_return_series)"
                    ).fetchall()
                ]
                if "revision_at" not in columns:
                    conn.execute(
                        "ALTER TABLE factor_return_series "
                        "ADD COLUMN revision_at TEXT"
                    )
                conn.execute(
                    "UPDATE factor_return_series SET revision_at=?",
                    ("2020-01-01",),
                )
                target_date = fixture.dates[100].strftime("%Y-%m-%d")
                revision_date = (
                    fixture.as_of + pd.Timedelta(days=1)
                ).strftime("%Y-%m-%d")
                conn.execute(
                    """
                    UPDATE factor_return_series
                    SET return_value=9.87654321, revision_at=?
                    WHERE factor_code='MARKET' AND observation_date=?
                      AND is_primary=1
                    """,
                    (revision_date, target_date),
                )
                conn.commit()
            finally:
                conn.close()
            quality = run_quality_checks(
                as_of_date=fixture.as_of.strftime("%Y-%m-%d"),
                db=db,
                benchmark_db=benchmark,
            )
            result = calculate_factor_quality_rating(
                MARKET,
                fixture.as_of,
                quality["quality_run_id"],
                db=db,
            )
        self.assertNotEqual(result["rating"], "PASS")
        self.assertTrue(
            any(
                item["rule_id"] in {"QF001", "QF008"}
                for item in result["evidence_gaps"]
            )
        )

    # T358 ---------------------------------------------------------------
    def test_t358_future_review_is_ignored_for_historical_rating(self) -> None:
        future = "2023-12-02T09:00:00+08:00"
        self.review(0, reviewed_at=future)
        self.review(1, reviewed_at=future)
        result = self.rating()
        self.assert_pending_warning(result)
        for item in result["review_evidence"]:
            self.assertEqual(item["resolution"], "DEFAULT_PENDING")
            self.assertIsNone(item["review_id"])
            self.assertEqual(item["semantic_status"], "PENDING_REVIEW")
        direct = self.resolve(0)
        self.assertTrue(direct.is_default_pending)
        self.assertFalse(direct.has_eligible_review)
        self.assertEqual(direct.semantic_status, "PENDING_REVIEW")

    # T359 ---------------------------------------------------------------
    def test_t359_review_at_end_of_asof_day_is_visible(self) -> None:
        self.review(0, reviewed_at="2023-12-01T23:59:59+08:00")
        self.review(1, reviewed_at="2023-12-01T23:59:59+08:00")
        # Exactly the next-day cutoff must not be visible at T.
        self.review(
            0,
            status="CONFIRMED_DATA_ERROR",
            reviewed_at="2023-12-02T00:00:00+08:00",
            evidence=complete_review_evidence(
                reason_code="CONFIRMED_DATA_ERROR"
            ),
        )
        result = self.rating()
        self.assertEqual(result["rating"], "PASS")
        resolved = [
            item
            for item in result["review_evidence"]
            if item["resolution"] == "VALID_REVIEW"
        ]
        self.assertEqual(len(resolved), 2)
        self.assertEqual(
            {item["review_status"] for item in result["review_evidence"]},
            {"CONFIRMED_MARKET_EVENT"},
        )
        self.assertEqual(
            self.resolve(0).review_status, "CONFIRMED_MARKET_EVENT"
        )

    def test_t359_date_asof_includes_full_shanghai_day(self) -> None:
        for candidate_index in (0, 1):
            self.review(
                candidate_index,
                reviewed_at="2023-12-01T23:59:59.999999+08:00",
            )
        self.review(
            0,
            status="CONFIRMED_DATA_ERROR",
            reviewed_at="2023-12-02T00:00:00+08:00",
            evidence=complete_review_evidence(
                reason_code="CONFIRMED_DATA_ERROR"
            ),
        )
        result = calculate_factor_quality_rating(
            MARKET,
            date(2023, 12, 1),
            self.run_id,
            db=self.db,
        )
        self.assertEqual(result["rating"], "PASS")
        resolved = self.resolve(0, as_of=date(2023, 12, 1))
        self.assertTrue(resolved.valid)
        self.assertEqual(resolved.review_status, "CONFIRMED_MARKET_EVENT")

    # T360 ---------------------------------------------------------------
    def test_t360_latest_eligible_order_and_future_records(self) -> None:
        a = self.review(0, reviewed_at="2023-12-01T12:00:00+08:00")
        # B is inserted later (higher id) but has an older reviewed_at.
        b = self.review(
            0,
            status="CONFIRMED_DATA_ERROR",
            reviewed_at="2023-11-30T10:00:00+08:00",
            evidence=complete_review_evidence(
                reason_code="CONFIRMED_DATA_ERROR"
            ),
        )
        c = self.review(
            0,
            status="CONFIRMED_DATA_ERROR",
            reviewed_at="2023-12-01T12:00:00+08:00",
            evidence=complete_review_evidence(
                reason_code="CONFIRMED_DATA_ERROR"
            ),
        )
        future = self.review(0, reviewed_at="2023-12-02T10:00:00+08:00")
        self.assertLess(a["id"], b["id"])
        self.assertLess(b["id"], c["id"])
        self.assertLess(c["id"], future["id"])
        resolved = self.resolve(0)
        self.assertEqual(resolved.review_id, c["id"])
        self.assertTrue(resolved.valid)
        self.assertEqual(resolved.semantic_status, "CONFIRMED_DATA_ERROR")
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        evidence = [
            item
            for item in result["review_evidence"]
            if item["review_id"] == c["id"]
        ]
        self.assertEqual(len(evidence), 1)
        self.assertNotIn(
            future["id"],
            [item["review_id"] for item in result["review_evidence"]],
        )

    # T361 ---------------------------------------------------------------
    def test_t361_future_reviews_do_not_change_historical_result(self) -> None:
        before = self.rating()
        future = "2023-12-02T09:00:00+08:00"
        self.review(
            0,
            status="CONFIRMED_DATA_ERROR",
            reviewed_at=future,
            evidence=complete_review_evidence(
                reason_code="CONFIRMED_DATA_ERROR"
            ),
        )
        self.review(
            1,
            status="CONFIRMED_DATA_ERROR",
            reviewed_at=future,
            evidence=complete_review_evidence(
                reason_code="CONFIRMED_DATA_ERROR"
            ),
        )
        after = self.rating()
        self.assertEqual(
            _without_generated_at(before),
            _without_generated_at(after),
        )
        # The future review becomes usable only for a later as-of.
        later = self.resolve(0, as_of="2023-12-03")
        self.assertTrue(later.valid)
        self.assertEqual(later.semantic_status, "CONFIRMED_DATA_ERROR")

    # T362 ---------------------------------------------------------------
    def test_t362_latest_invalid_review_does_not_fall_back(self) -> None:
        self.review(0, reviewed_at="2023-11-30T10:00:00+08:00")
        invalid = self.review(
            0,
            reviewed_at="2023-12-01T10:00:00+08:00",
            evidence={},
        )
        resolved = self.resolve(0)
        self.assertFalse(resolved.valid)
        self.assertEqual(resolved.review_id, invalid["id"])
        self.assertIn("evidence_reference", resolved.missing_fields)
        self.assertIn("reason_code", resolved.missing_fields)
        self.assertIn("review_version", resolved.missing_fields)
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        gaps = [
            item
            for item in result["evidence_gaps"]
            if item["rule_id"] == "QF007"
            and item["reason_code"] == "ANOMALY_REVIEW_EVIDENCE_INCOMPLETE"
        ]
        self.assertTrue(gaps)
        self.assertFalse(
            any(item["rule_id"] == "QF004" for item in result["hard_failures"])
        )

    def test_t362_latest_review_missing_reviewer_is_invalid(self) -> None:
        older = self.review(1, reviewed_at="2023-11-30T10:00:00+08:00")
        newer = insert_review_raw(
            self.db,
            factor_code=MARKET,
            check_code=ANOM,
            candidate_index=1,
            review_status="CONFIRMED_MARKET_EVENT",
            reviewed_at="2023-12-01T10:00:00+08:00",
            reviewer=None,
            previous_review_id=older["id"],
            quality_run_id=self.run_id,
        )
        resolved = self.resolve(1)
        self.assertFalse(resolved.valid)
        self.assertEqual(resolved.review_id, newer["id"])
        self.assertIn("reviewer", resolved.missing_fields)
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")

    # T363 ---------------------------------------------------------------
    def test_t363_broken_previous_review_chain_is_invalid(self) -> None:
        self.review(0, reviewed_at="2023-11-30T10:00:00+08:00")
        unrelated = self.review(1, reviewed_at="2023-11-30T10:00:00+08:00")
        newer = insert_review_raw(
            self.db,
            factor_code=MARKET,
            check_code=ANOM,
            candidate_index=0,
            review_status="CONFIRMED_MARKET_EVENT",
            reviewed_at="2023-12-01T10:00:00+08:00",
            previous_review_id=unrelated["id"],
            quality_run_id=self.run_id,
        )
        resolved = self.resolve(0)
        self.assertFalse(resolved.valid)
        self.assertEqual(resolved.review_id, newer["id"])
        self.assertIn("previous_review_chain", resolved.missing_fields)
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")

    def test_t363_invalid_quality_run_association_is_invalid(self) -> None:
        review = insert_review_raw(
            self.db,
            factor_code=MARKET,
            check_code=ANOM,
            candidate_index=0,
            review_status="CONFIRMED_MARKET_EVENT",
            reviewed_at="2023-12-01T10:00:00+08:00",
            quality_run_id=self.run_id,
            stored_quality_run_id=999999,
        )
        resolved = self.resolve(0)
        self.assertFalse(resolved.valid)
        self.assertEqual(resolved.review_id, review["id"])
        self.assertIn("quality_run_id", resolved.missing_fields)
        self.assertEqual(self.rating()["rating"], "UNASSESSED")

    def test_t363_review_from_another_factor_is_not_reused(self) -> None:
        low_vol_review = add_review(
            self.db,
            factor_code="LOW_VOL",
            check_code=ANOM,
            candidate_index=0,
            review_status="CONFIRMED_MARKET_EVENT",
            reviewed_at="2023-12-01T10:00:00+08:00",
            reviewer="reviewer-1",
            evidence=complete_review_evidence(),
            quality_run_id=self.run_id,
        )
        resolved = self.resolve(0)
        self.assertFalse(resolved.has_eligible_review)
        self.assertTrue(resolved.is_default_pending)
        result = self.rating()
        self.assertEqual(result["rating"], "WARNING")
        self.assertNotIn(
            low_vol_review["id"],
            [item["review_id"] for item in result["review_evidence"]],
        )

    def test_t363_corrupt_factor_association_is_invalid(self) -> None:
        review = insert_review_raw(
            self.db,
            factor_code=MARKET,
            check_code=ANOM,
            candidate_index=0,
            review_status="CONFIRMED_MARKET_EVENT",
            reviewed_at="2023-12-01T10:00:00+08:00",
            reviewer="reviewer-1",
            evidence=complete_review_evidence(),
            quality_run_id=self.run_id,
            stored_factor_code="LOW_VOL",
        )
        resolved = self.resolve(0)
        self.assertFalse(resolved.valid)
        self.assertEqual(resolved.review_id, review["id"])
        self.assertIn("factor_code", resolved.missing_fields)
        self.assertEqual(self.rating()["rating"], "UNASSESSED")

    # T364 ---------------------------------------------------------------
    def test_t364_qf005_requires_complete_structured_source_evidence(self) -> None:
        self.review(
            0,
            status="CONFIRMED_DATA_ERROR",
            reviewed_at="2023-12-01T10:00:00+08:00",
            evidence=complete_review_evidence(
                reason_code="CRITICAL_SOURCE_MISSING"
            ),
        )
        self.review(
            1,
            status="CONFIRMED_DATA_ERROR",
            reviewed_at="2023-12-01T10:00:00+08:00",
            evidence=complete_review_evidence(
                reason_code="CRITICAL_SOURCE_UNVERIFIABLE"
            ),
        )
        result = self.rating()
        self.assertEqual(result["rating"], "FAIL")
        qf004 = [
            item for item in result["hard_failures"] if item["rule_id"] == "QF004"
        ]
        qf005 = [
            item for item in result["hard_failures"] if item["rule_id"] == "QF005"
        ]
        self.assertEqual(len(qf004), 1)
        self.assertEqual(len(qf005), 1)
        self.assertEqual(qf005[0]["count"], 2)
        required = {
            "fingerprint",
            "review_id",
            "review_status",
            "reviewer",
            "reviewed_at",
            "evidence_reference",
            "reason_code",
            "review_version",
        }
        for evidence in qf005[0]["review_evidence"]:
            self.assertTrue(required.issubset(evidence))
            self.assertTrue(
                all(evidence[field] not in (None, "") for field in required)
            )
            self.assertEqual(evidence["review_status"], "CONFIRMED_DATA_ERROR")
            self.assertIn(
                evidence["reason_code"],
                {"CRITICAL_SOURCE_MISSING", "CRITICAL_SOURCE_UNVERIFIABLE"},
            )

    def test_t364_incomplete_review_evidence_does_not_create_qf005(self) -> None:
        review = self.review(
            0,
            status="CONFIRMED_DATA_ERROR",
            reviewed_at="2023-12-01T10:00:00+08:00",
            evidence={},
        )
        self.assertEqual(review["review_status"], "CONFIRMED_DATA_ERROR")
        result = self.rating()
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertFalse(
            any(item["rule_id"] == "QF005" for item in result["hard_failures"])
        )
        self.assertTrue(
            any(
                item["rule_id"] == "QF007"
                and item["reason_code"] == "ANOMALY_REVIEW_EVIDENCE_INCOMPLETE"
                for item in result["evidence_gaps"]
            )
        )

    def test_t364_pending_review_may_omit_reviewer(self) -> None:
        review = self.review(
            0,
            status="PENDING_REVIEW",
            reviewed_at="2023-12-01T10:00:00+08:00",
            reviewer=None,
            evidence=None,
        )
        resolved = self.resolve(0)
        self.assertTrue(resolved.valid)
        self.assertTrue(resolved.has_eligible_review)
        self.assertEqual(resolved.review_id, review["id"])
        self.assertEqual(resolved.review_status, "PENDING_REVIEW")
        self.assertEqual(resolved.semantic_status, "PENDING_REVIEW")
        self.assertIsNone(resolved.reviewer)
        self.assertEqual(self.rating()["rating"], "WARNING")

    # T365 ---------------------------------------------------------------
    def test_t365_direct_resolver_boundary_ordering_is_read_only(self) -> None:
        older = self.review(
            0, reviewed_at="2023-11-30T10:00:00+08:00"
        )
        on_day = self.review(
            0, reviewed_at="2023-12-01T23:59:59+08:00"
        )
        future = self.review(
            0, reviewed_at="2023-12-02T00:00:00+08:00"
        )
        # Keep the second ANOM002 candidate resolved so the rating itself is
        # PASS; the direct-resolver boundary is verified on candidate 0.
        self.review(1, reviewed_at="2023-12-01T23:59:59+08:00")
        before_count = count_rows(self.db, "factor_quality_anomaly_reviews")
        at_previous = self.resolve(0, as_of="2023-11-30")
        at_current = self.resolve(0, as_of="2023-12-01")
        at_next = self.resolve(0, as_of="2023-12-02")
        self.assertEqual(at_previous.review_id, older["id"])
        self.assertEqual(at_current.review_id, on_day["id"])
        self.assertEqual(at_next.review_id, future["id"])
        self.assertEqual(
            at_current.to_dict(),
            self.resolve(0, as_of="2023-12-01").to_dict(),
        )
        result = self.rating()
        self.assertEqual(result["rating"], "PASS")
        after_count = count_rows(self.db, "factor_quality_anomaly_reviews")
        self.assertEqual(before_count, after_count)
        self.assertNotIn(
            "CONFIRMED_VALID",
            {
                item["review_status"]
                for item in result["review_evidence"]
            },
        )

    # T367 ---------------------------------------------------------------
    def test_t367_independent_historical_evidence_flags(self) -> None:
        set_asof_evidence(
            self.db,
            MARKET,
            status="PASS",
            system_replay_available=True,
            source_asof_evidence_complete=False,
        )
        result = self.rating()
        self.assertEqual(result["system_replay_available"], True)
        self.assertEqual(result["source_asof_evidence_complete"], False)
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                item["rule_id"] == "QF008"
                for item in result["evidence_gaps"]
            )
        )
        set_asof_evidence(
            self.db,
            MARKET,
            status="PASS",
            system_replay_available=False,
            source_asof_evidence_complete=True,
        )
        result = self.rating()
        self.assertEqual(result["system_replay_available"], False)
        self.assertEqual(result["source_asof_evidence_complete"], True)
        self.assertEqual(result["rating"], "UNASSESSED")
        self.assertEqual(result["quality_rule_version"], "2.1.4")


if __name__ == "__main__":
    unittest.main()
