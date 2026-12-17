"""C3-2-2 read-only consistency and factor-catalog drift tests (T414/T416)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from portfolio_system.factor_quality_rating import (
    RATING_RULE_VERSION,
    build_factor_rating_input_digest,
)
from portfolio_system.factor_quality_rating_store import (
    create_factor_quality_rating_run,
    verify_factor_quality_rating_run_consistency,
)
from portfolio_system.tests.factor_rating_fault_support import (
    insert_catalog_factor,
)
from portfolio_system.tests.factor_rating_support import (
    add_single_factor_quality_run,
    fresh_case,
    rating_template,
)


def _open(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(db))


class RatingConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.template = rating_template()
        self.db = fresh_case(Path(self.tmp.name))
        self.as_of = self.template.as_of
        self.quality_run_id = self.template.quality_run_id

    def create(self) -> dict:
        return create_factor_quality_rating_run(
            self.quality_run_id,
            self.as_of,
            db=self.db,
        )

    def _empty_input_digest(self) -> str:
        return build_factor_rating_input_digest(
            as_of_date=self.as_of,
            quality_run_id=self.quality_run_id,
            quality_rule_version="2.1.4",
            rating_rule_version=RATING_RULE_VERSION,
            results=[],
        )

    def test_t414_valid_run_has_clean_integrity_report(self) -> None:
        created = self.create()
        report = verify_factor_quality_rating_run_consistency(
            created["rating_run_id"],
            db=self.db,
        )
        self.assertTrue(report["integrity_ok"])
        self.assertFalse(report["catalog_drift"])
        self.assertFalse(report["quality_run_scope_mismatch"])
        self.assertEqual(report["issues"], [])
        self.assertTrue(report["data_digests_ok"])
        self.assertTrue(report["input_digest_ok"])

    def test_t414_success_without_results_is_integrity_error(self) -> None:
        conn = _open(self.db)
        try:
            conn.execute(
                """
                INSERT INTO factor_quality_rating_runs(
                  as_of_date, quality_run_id, rating_rule_version,
                  quality_rule_version, generated_at, input_digest,
                  run_status, error_summary
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    self.as_of,
                    self.quality_run_id,
                    RATING_RULE_VERSION,
                    "2.1.4",
                    "2026-12-17T00:00:00+08:00",
                    self._empty_input_digest(),
                    "SUCCESS",
                    None,
                ),
            )
            rating_run_id = conn.execute(
                "SELECT last_insert_rowid()"
            ).fetchone()[0]
            conn.commit()
        finally:
            conn.close()
        report = verify_factor_quality_rating_run_consistency(
            rating_run_id,
            db=self.db,
        )
        codes = {issue["code"] for issue in report["issues"]}
        self.assertFalse(report["integrity_ok"])
        self.assertIn("SUCCESS_WITHOUT_RESULTS", codes)
        self.assertFalse(report["catalog_drift"])

    def test_t414_failed_with_results_is_integrity_error(self) -> None:
        conn = _open(self.db)
        try:
            conn.execute(
                """
                INSERT INTO factor_quality_rating_runs(
                  as_of_date, quality_run_id, rating_rule_version,
                  quality_rule_version, generated_at, input_digest,
                  run_status, error_summary
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    self.as_of,
                    self.quality_run_id,
                    RATING_RULE_VERSION,
                    "2.1.4",
                    "2026-12-17T00:00:00+08:00",
                    self._empty_input_digest(),
                    "FAILED",
                    "forced failed run with result",
                ),
            )
            rating_run_id = conn.execute(
                "SELECT last_insert_rowid()"
            ).fetchone()[0]
            conn.execute(
                """
                DROP TRIGGER trg_factor_quality_rating_results_failed_run_guard
                """
            )
            conn.execute(
                """
                INSERT INTO factor_quality_rating_results(
                  rating_run_id, factor_id, quality_run_id, rating,
                  data_digest, factor_series_status
                ) VALUES(?,?,?,?,?,?)
                """,
                (
                    rating_run_id,
                    "MARKET",
                    self.quality_run_id,
                    "UNASSESSED",
                    "sha256:" + "0" * 64,
                    "GENERATED",
                ),
            )
            conn.commit()
        finally:
            conn.close()
        report = verify_factor_quality_rating_run_consistency(
            rating_run_id,
            db=self.db,
        )
        codes = {issue["code"] for issue in report["issues"]}
        self.assertFalse(report["integrity_ok"])
        self.assertIn("FAILED_WITH_RESULTS", codes)

    def test_t414_quality_run_scope_mismatch_is_detected(self) -> None:
        single_quality = add_single_factor_quality_run(self.db, "MARKET")
        created = create_factor_quality_rating_run(
            single_quality,
            self.as_of,
            db=self.db,
        )
        conn = _open(self.db)
        try:
            conn.execute(
                "UPDATE factor_quality_runs SET factor_code='BOND' WHERE id=?",
                (single_quality,),
            )
            conn.commit()
        finally:
            conn.close()
        report = verify_factor_quality_rating_run_consistency(
            created["rating_run_id"],
            db=self.db,
        )
        codes = {issue["code"] for issue in report["issues"]}
        self.assertFalse(report["integrity_ok"])
        self.assertTrue(report["quality_run_scope_mismatch"])
        self.assertIn("QUALITY_RUN_SCOPE_MISMATCH", codes)

    def test_t416_catalog_factor_addition_is_reported_as_drift(self) -> None:
        created = self.create()
        insert_catalog_factor(self.db, "TEST_DRIFT")
        report = verify_factor_quality_rating_run_consistency(
            created["rating_run_id"],
            db=self.db,
        )
        codes = {issue["code"] for issue in report["issues"]}
        self.assertTrue(report["integrity_ok"])
        self.assertTrue(report["catalog_drift"])
        self.assertIn("FACTOR_CATALOG_DRIFT", codes)
        self.assertTrue(report["input_digest_ok"])
        self.assertTrue(report["data_digests_ok"])
        self.assertFalse(report["quality_run_scope_mismatch"])

    def test_t416_series_status_change_is_reported_as_drift(self) -> None:
        created = self.create()
        conn = _open(self.db)
        try:
            conn.execute(
                """
                UPDATE factor_catalog SET series_status='VERIFIED'
                WHERE factor_code='MARKET'
                """
            )
            conn.commit()
        finally:
            conn.close()
        report = verify_factor_quality_rating_run_consistency(
            created["rating_run_id"],
            db=self.db,
        )
        codes = {issue["code"] for issue in report["issues"]}
        self.assertTrue(report["integrity_ok"])
        self.assertTrue(report["catalog_drift"])
        self.assertIn("FACTOR_CATALOG_DRIFT", codes)
        self.assertTrue(report["data_digests_ok"])


if __name__ == "__main__":
    unittest.main()
