"""C3-2-4 full C3-2 acceptance tests (T401-T405 and migration protection)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import portfolio_system.factor_quality_rating_api as api
from portfolio_system.factor_quality_rating_store import (
    RatingRunError,
    create_factor_quality_rating_run,
    get_factor_quality_rating_run,
)
from portfolio_system.migrations import CURRENT_SCHEMA_VERSION, ensure_schema
from portfolio_system.tests.factor_rating_fault_support import (
    rating_tables_snapshot,
)
from portfolio_system.tests.factor_rating_support import (
    add_review,
    fresh_case,
    rating_template,
)


def _open(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


def _non_rating_snapshot(db: Path) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(str(db))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type='table' ORDER BY name
                """
            )
            if not row[0].startswith("factor_quality_rating_")
            and row[0] != "sqlite_sequence"
        ]
        return {
            table: sorted(
                [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"')],
                key=repr,
            )
            for table in tables
        }
    finally:
        conn.close()


class C32AcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.template = rating_template()
        self.db = fresh_case(Path(self.tmp.name))
        self.as_of = self.template.as_of
        self.quality_run_id = self.template.quality_run_id

    def _create(self) -> dict:
        return create_factor_quality_rating_run(
            self.quality_run_id,
            self.as_of,
            db=self.db,
        )

    def test_t401_append_only_history_end_to_end(self) -> None:
        created = self._create()
        before = rating_tables_snapshot(self.db)
        conn = _open(self.db)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            operations = (
                (
                    "UPDATE factor_quality_rating_runs SET input_digest=?",
                    ("sha256:" + "0" * 64,),
                ),
                (
                    "UPDATE factor_quality_rating_results SET rating='FAIL'",
                    (),
                ),
                (
                    "DELETE FROM factor_quality_rating_results",
                    (),
                ),
                (
                    "DELETE FROM factor_quality_rating_runs",
                    (),
                ),
                (
                    "INSERT OR REPLACE INTO factor_quality_rating_runs "
                    "SELECT * FROM factor_quality_rating_runs "
                    "WHERE rating_run_id=?",
                    (created["rating_run_id"],),
                ),
                (
                    "INSERT OR REPLACE INTO factor_quality_rating_results "
                    "SELECT * FROM factor_quality_rating_results "
                    "WHERE rating_run_id=? LIMIT 1",
                    (created["rating_run_id"],),
                ),
            )
            for sql, params in operations:
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(sql, params)
                self.assertEqual(
                    rating_tables_snapshot(self.db),
                    before,
                )
        finally:
            conn.close()
        stored = get_factor_quality_rating_run(
            created["rating_run_id"],
            db=self.db,
        )
        self.assertIsNotNone(stored)
        self.assertEqual(stored["run_status"], "SUCCESS")
        self.assertEqual(len(stored["results"]), 13)

    def test_t402_new_review_and_new_run_do_not_rewrite_old_run(self) -> None:
        first = self._create()
        old_run_id = first["rating_run_id"]
        old_before = get_factor_quality_rating_run(old_run_id, db=self.db)
        add_review(
            self.db,
            factor_code="MARKET",
            check_code="ANOM002",
            review_status="PENDING_REVIEW",
            reviewed_at="2024-01-01T00:00:00+08:00",
        )
        second = self._create()
        old_after = get_factor_quality_rating_run(old_run_id, db=self.db)
        self.assertEqual(old_after, old_before)
        self.assertNotEqual(
            second["rating_run_id"],
            old_run_id,
        )
        exact = api.get_factor_quality_rating(
            "MARKET",
            rating_run_id=old_run_id,
            db=self.db,
        )
        old_market = next(
            item
            for item in old_before["results"]
            if item["factor_id"] == "MARKET"
        )
        self.assertEqual(
            exact["result"]["stored_rating"],
            old_market["rating"],
        )
        self.assertEqual(
            exact["result"]["review_evidence"],
            old_market["review_evidence"],
        )

    def test_t403_failure_is_audited_without_partial_success(self) -> None:
        first = self._create()
        conn = _open(self.db)
        try:
            conn.execute(
                """
                CREATE TRIGGER test_accept_failure
                BEFORE INSERT ON factor_quality_rating_results
                BEGIN
                  SELECT RAISE(ABORT, 'forced acceptance failure');
                END
                """
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(RatingRunError) as caught:
            self._create()
        audit_id = caught.exception.rating_run_id
        self.assertIsNotNone(audit_id)
        runs = api.list_factor_quality_rating_runs(db=self.db)
        self.assertEqual(runs["total"], 2)
        failed = next(
            row for row in runs["rows"] if row["rating_run_id"] == audit_id
        )
        self.assertEqual(failed["run_status"], "FAILED")
        self.assertEqual(failed["result_count"], 0)
        conn = _open(self.db)
        try:
            failed_results = conn.execute(
                """
                SELECT COUNT(*) FROM factor_quality_rating_results
                WHERE rating_run_id=?
                """,
                (audit_id,),
            ).fetchone()[0]
            success_results = conn.execute(
                """
                SELECT COUNT(*) FROM factor_quality_rating_results
                WHERE rating_run_id=?
                """,
                (first["rating_run_id"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(failed_results, 0)
        self.assertEqual(success_results, 13)

    def test_t404_api_and_database_consistency_end_to_end(self) -> None:
        created = self._create()
        db_run = get_factor_quality_rating_run(
            created["rating_run_id"],
            db=self.db,
        )
        detail = api.get_factor_quality_rating_run_detail(
            created["rating_run_id"],
            db=self.db,
        )
        self.assertEqual(
            detail["run"]["rating_run_id"],
            db_run["rating_run_id"],
        )
        self.assertEqual(detail["run"]["result_count"], len(db_run["results"]))
        db_market = next(
            item
            for item in db_run["results"]
            if item["factor_id"] == "MARKET"
        )
        api_market = next(
            item
            for item in detail["results"]
            if item["factor_id"] == "MARKET"
        )
        self.assertEqual(api_market["stored_rating"], db_market["rating"])
        self.assertEqual(api_market["effective_rating"], db_market["rating"])
        single = api.get_factor_quality_rating(
            "MARKET",
            rating_run_id=created["rating_run_id"],
            db=self.db,
        )
        self.assertEqual(
            single["result"]["stored_rating"],
            db_market["rating"],
        )
        current = api.list_current_factor_quality_ratings(db=self.db)
        current_market = next(
            row for row in current["rows"] if row["factor_id"] == "MARKET"
        )
        self.assertEqual(
            current_market["rating_run_id"],
            created["rating_run_id"],
        )

    def test_t405_rating_write_has_no_non_rating_side_effects(self) -> None:
        before = _non_rating_snapshot(self.db)
        self._create()
        after = _non_rating_snapshot(self.db)
        self.assertEqual(after, before)

    def test_schema18_remigration_preserves_rating_history(self) -> None:
        created = self._create()
        before = rating_tables_snapshot(self.db)
        conn = _open(self.db)
        try:
            schema = ensure_schema(conn)
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(schema, CURRENT_SCHEMA_VERSION)
        self.assertEqual(version, 18)
        self.assertEqual(rating_tables_snapshot(self.db), before)
        self.assertIsNotNone(
            get_factor_quality_rating_run(
                created["rating_run_id"],
                db=self.db,
            )
        )


if __name__ == "__main__":
    unittest.main()
