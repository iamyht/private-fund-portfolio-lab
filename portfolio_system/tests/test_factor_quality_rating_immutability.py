"""C3-2-2 indirect-write and immutability tests (T413/T417)."""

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
    rating_tables_snapshot,
)
from portfolio_system.tests.factor_rating_support import (
    fresh_case,
    rating_template,
)


def _open(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db))
    return conn


class RatingImmutabilityTests(unittest.TestCase):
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

    def test_t413_direct_append_is_detected_without_non_mutation(self) -> None:
        created = self.create()
        insert_catalog_factor(self.db, "TEST_APPEND")
        conn = _open(self.db)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                """
                INSERT INTO factor_quality_rating_results(
                  rating_run_id, factor_id, quality_run_id, rating,
                  data_digest, factor_series_status
                ) VALUES(?,?,?,?,?,?)
                """,
                (
                    created["rating_run_id"],
                    "TEST_APPEND",
                    self.quality_run_id,
                    "UNASSESSED",
                    "sha256:" + "0" * 64,
                    "GENERATED",
                ),
            )
            conn.commit()
        finally:
            conn.close()
        before = rating_tables_snapshot(self.db)
        verify = verify_factor_quality_rating_run_consistency(
            created["rating_run_id"],
            db=self.db,
        )
        after = rating_tables_snapshot(self.db)
        self.assertEqual(after, before)
        self.assertFalse(verify["integrity_ok"])
        self.assertFalse(verify["input_digest_ok"])
        codes = {issue["code"] for issue in verify["issues"]}
        self.assertIn("INPUT_DIGEST_MISMATCH", codes)
        self.assertIn("DATA_DIGEST_MISMATCH", codes)
        self.assertFalse(verify["catalog_drift"])

    def test_t417_replace_upsert_and_recursive_triggers_preserve_final_rows(self) -> None:
        created = self.create()
        before = rating_tables_snapshot(self.db)
        conn = _open(self.db)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            for recursive in (0, 1):
                conn.execute(f"PRAGMA recursive_triggers={recursive}")
                operations = (
                    (
                        """
                        INSERT OR REPLACE INTO factor_quality_rating_runs
                        SELECT * FROM factor_quality_rating_runs
                        WHERE rating_run_id=?
                        """,
                        (created["rating_run_id"],),
                        True,
                    ),
                    (
                        """
                        INSERT OR REPLACE INTO factor_quality_rating_results
                        SELECT * FROM factor_quality_rating_results
                        WHERE rating_run_id=? AND factor_id='MARKET'
                        """,
                        (created["rating_run_id"],),
                        True,
                    ),
                    (
                        """
                        INSERT INTO factor_quality_rating_results(
                          rating_run_id, factor_id, quality_run_id,
                          rating, data_digest
                        ) VALUES(?,?,?,?,?)
                        ON CONFLICT(rating_run_id, factor_id) DO UPDATE
                        SET rating='FAIL'
                        """,
                        (
                            created["rating_run_id"],
                            "MARKET",
                            self.quality_run_id,
                            "UNASSESSED",
                            "sha256:" + "0" * 64,
                        ),
                        True,
                    ),
                    (
                        """
                        INSERT OR IGNORE INTO factor_quality_rating_runs
                        SELECT * FROM factor_quality_rating_runs
                        WHERE rating_run_id=?
                        """,
                        (created["rating_run_id"],),
                        False,
                    ),
                    (
                        """
                        INSERT OR IGNORE INTO factor_quality_rating_results
                        SELECT * FROM factor_quality_rating_results
                        WHERE rating_run_id=? AND factor_id='MARKET'
                        """,
                        (created["rating_run_id"],),
                        False,
                    ),
                )
                for sql, params, must_fail in operations:
                    if must_fail:
                        with self.assertRaises(sqlite3.IntegrityError):
                            conn.execute(sql, params)
                    else:
                        try:
                            conn.execute(sql, params)
                        except sqlite3.IntegrityError:
                            pass
                    self.assertEqual(
                        rating_tables_snapshot(self.db),
                        before,
                    )
        finally:
            conn.close()
        self.assertEqual(rating_tables_snapshot(self.db), before)

    def test_t417_ignore_check_constraints_invalid_state_is_detected(self) -> None:
        quality_rule_version = "2.1.4"
        empty_input = build_factor_rating_input_digest(
            as_of_date=self.as_of,
            quality_run_id=self.quality_run_id,
            quality_rule_version=quality_rule_version,
            rating_rule_version=RATING_RULE_VERSION,
            results=[],
        )
        conn = _open(self.db)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA ignore_check_constraints=ON")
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
                    quality_rule_version,
                    "2026-12-17T00:00:00+08:00",
                    empty_input,
                    "SUCCESS",
                    None,
                ),
            )
            rating_run_id = conn.execute(
                "SELECT last_insert_rowid()"
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO factor_quality_rating_results(
                  rating_run_id, factor_id, quality_run_id, rating,
                  passed_checks, data_digest, factor_series_status
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    rating_run_id,
                    "MARKET",
                    self.quality_run_id,
                    "BOGUS",
                    -1,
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
        self.assertIn("INVALID_RATING", codes)
        self.assertIn("INVALID_CHECK_COUNT", codes)

    def test_t417_foreign_keys_off_parent_delete_keeps_rating_rows_but_is_detected(self) -> None:
        created = self.create()
        before = rating_tables_snapshot(self.db)
        conn = _open(self.db)
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "DELETE FROM factor_quality_runs WHERE id=?",
                (self.quality_run_id,),
            )
            conn.commit()
        finally:
            conn.close()
        after = rating_tables_snapshot(self.db)
        self.assertEqual(after, before)
        report = verify_factor_quality_rating_run_consistency(
            created["rating_run_id"],
            db=self.db,
        )
        self.assertFalse(report["integrity_ok"])
        codes = {issue["code"] for issue in report["issues"]}
        self.assertIn("PARENT_QUALITY_RUN_MISSING", codes)


if __name__ == "__main__":
    unittest.main()
