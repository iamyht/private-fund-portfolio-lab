"""C3-2-1 rating persistence, failure recovery and immutability tests."""

from __future__ import annotations

import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from portfolio_system import factor_quality_rating as rating
from portfolio_system.factor_quality_engine import get_quality_run
from portfolio_system.factor_quality_rating import (
    RATING_RULE_VERSION,
    build_factor_rating_input_digest,
    calculate_all_factor_quality_ratings,
    calculate_factor_quality_rating,
)
from portfolio_system.factor_quality_rating_store import (
    RATING_AUDIT_PERSISTENCE_FAILED,
    RATING_COMPUTATION_FAILED,
    RATING_PERSISTENCE_FAILED,
    RatingRunError,
    create_factor_quality_rating_run,
    get_factor_quality_rating_run,
    verify_factor_quality_rating_run_digests,
)
from portfolio_system.tests.factor_rating_support import (
    add_quality_run,
    add_review,
    add_single_factor_quality_run,
    fresh_case,
    rating_template,
)


def _open(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


class FactorQualityRatingPersistenceTests(unittest.TestCase):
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

    def add_trigger(self, name: str, sql: str) -> None:
        conn = _open(self.db)
        try:
            conn.execute(sql)
            conn.commit()
        finally:
            conn.close()

    def add_result_failure_trigger(self) -> None:
        self.add_trigger(
            "test_fail_results",
            """
            CREATE TRIGGER test_fail_results
            BEFORE INSERT ON factor_quality_rating_results
            BEGIN
              SELECT RAISE(ABORT, 'forced result insert failure');
            END
            """,
        )

    def add_failed_run_failure_trigger(self) -> None:
        self.add_trigger(
            "test_fail_failed_runs",
            """
            CREATE TRIGGER test_fail_failed_runs
            BEFORE INSERT ON factor_quality_rating_runs
            WHEN NEW.run_status='FAILED'
            BEGIN
              SELECT RAISE(ABORT, 'forced failed audit insert failure');
            END
            """,
        )

    def _market_result(self, run: dict) -> dict:
        return next(
            item for item in run["results"] if item["factor_id"] == "MARKET"
        )

    def test_same_input_digest_creates_two_independent_runs(self) -> None:
        first = self.create()
        second = self.create()
        self.assertNotEqual(first["rating_run_id"], second["rating_run_id"])
        self.assertEqual(first["input_digest"], second["input_digest"])
        self.assertEqual(first["run_status"], "SUCCESS")
        self.assertEqual(len(first["results"]), 13)
        self.assertEqual(len(second["results"]), 13)

        verification = verify_factor_quality_rating_run_digests(
            first["rating_run_id"],
            db=self.db,
        )
        self.assertTrue(verification["data_digests_ok"])
        self.assertTrue(verification["input_digest_ok"])
        self.assertTrue(verification["input_digest_verifiable"])

        conn = _open(self.db)
        try:
            runs = conn.execute(
                """
                SELECT rating_run_id, input_digest, run_status
                FROM factor_quality_rating_runs ORDER BY rating_run_id
                """
            ).fetchall()
            counts = {
                int(row[0]): int(row[1])
                for row in conn.execute(
                    """
                    SELECT rating_run_id, COUNT(*)
                    FROM factor_quality_rating_results
                    GROUP BY rating_run_id
                    """
                ).fetchall()
            }
        finally:
            conn.close()
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]["input_digest"], runs[1]["input_digest"])
        self.assertEqual(counts[first["rating_run_id"]], 13)
        self.assertEqual(counts[second["rating_run_id"]], 13)

    def test_partial_batch_preserves_all_13_results(self) -> None:
        original = rating._calculate_factor_rating

        def fail_market(*, context, rules, factor_code, generated_at):
            if factor_code == "MARKET":
                raise RuntimeError("simulated market factor failure")
            return original(
                context=context,
                rules=rules,
                factor_code=factor_code,
                generated_at=generated_at,
            )

        with patch.object(
            rating,
            "_calculate_factor_rating",
            side_effect=fail_market,
        ):
            run = self.create()
        self.assertEqual(run["run_status"], "PARTIAL")
        self.assertEqual(len(run["results"]), 13)
        market = self._market_result(run)
        self.assertEqual(market["rating"], "UNASSESSED")
        self.assertTrue(
            any(
                "simulated market factor failure" in str(item.get("message"))
                for item in market["evidence_gaps"]
            )
        )
        conn = _open(self.db)
        try:
            stored_count = conn.execute(
                """
                SELECT COUNT(*) FROM factor_quality_rating_results
                WHERE rating_run_id=?
                """,
                (run["rating_run_id"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(stored_count, 13)

    def test_result_insert_failure_rolls_back_and_writes_failed_audit(self) -> None:
        self.add_result_failure_trigger()
        with self.assertRaises(RatingRunError) as caught:
            self.create()
        failure = caught.exception
        self.assertEqual(failure.failure_type, RATING_PERSISTENCE_FAILED)
        self.assertIsNotNone(failure.rating_run_id)
        self.assertIsInstance(failure.cause, sqlite3.IntegrityError)

        conn = _open(self.db)
        try:
            runs = conn.execute(
                """
                SELECT rating_run_id, run_status, error_summary
                FROM factor_quality_rating_runs ORDER BY rating_run_id
                """
            ).fetchall()
            result_count = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_results"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["rating_run_id"], failure.rating_run_id)
        self.assertEqual(runs[0]["run_status"], "FAILED")
        self.assertTrue(
            str(runs[0]["error_summary"]).startswith(
                RATING_PERSISTENCE_FAILED
            )
        )
        self.assertEqual(result_count, 0)

        verification = verify_factor_quality_rating_run_digests(
            failure.rating_run_id,
            db=self.db,
        )
        self.assertEqual(verification["run_status"], "FAILED")
        self.assertFalse(verification["input_digest_verifiable"])
        self.assertIsNone(verification["input_digest_ok"])

    def test_failed_audit_write_is_not_reported_as_persisted(self) -> None:
        self.add_result_failure_trigger()
        self.add_failed_run_failure_trigger()
        with self.assertRaises(RatingRunError) as caught:
            self.create()
        failure = caught.exception
        self.assertEqual(
            failure.failure_type,
            RATING_AUDIT_PERSISTENCE_FAILED,
        )
        self.assertIsNone(failure.rating_run_id)
        self.assertIsInstance(failure.cause, sqlite3.IntegrityError)
        self.assertIsInstance(failure.audit_error, sqlite3.IntegrityError)

        conn = _open(self.db)
        try:
            runs = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_runs"
            ).fetchone()[0]
            results = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_results"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(runs, 0)
        self.assertEqual(results, 0)

    def test_parent_child_quality_run_mismatch_is_rejected_by_db(self) -> None:
        second_quality_run = add_quality_run(self.db)
        self.assertNotEqual(second_quality_run, self.quality_run_id)
        quality_payload = get_quality_run(
            self.quality_run_id,
            db=self.db,
        )
        quality_rule_version = str(quality_payload["rule_version"])
        conn = _open(self.db)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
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
                    "2026-12-17T20:00:00+08:00",
                    build_factor_rating_input_digest(
                        as_of_date=self.as_of,
                        quality_run_id=self.quality_run_id,
                        quality_rule_version=quality_rule_version,
                        rating_rule_version=RATING_RULE_VERSION,
                        results=[],
                    ),
                    "SUCCESS",
                    None,
                ),
            )
            rating_run_id = conn.execute(
                "SELECT last_insert_rowid()"
            ).fetchone()[0]
            foreign_keys = conn.execute(
                "PRAGMA foreign_key_list(factor_quality_rating_results)"
            ).fetchall()
            composite = {
                str(row["from"])
                for row in foreign_keys
                if str(row["table"]) == "factor_quality_rating_runs"
            }
            self.assertEqual(composite, {"rating_run_id", "quality_run_id"})
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO factor_quality_rating_results(
                      rating_run_id, factor_id, quality_run_id,
                      rating, data_digest
                    ) VALUES(?,?,?,?,?)
                    """,
                    (
                        rating_run_id,
                        "MARKET",
                        second_quality_run,
                        "UNASSESSED",
                        "sha256:" + "0" * 64,
                    ),
                )
            self.assertEqual(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM factor_quality_rating_results
                    WHERE rating_run_id=?
                    """,
                    (rating_run_id,),
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_rating_rows_block_direct_replace_and_parent_deletion(self) -> None:
        run = self.create()
        rating_run_id = run["rating_run_id"]
        conn = _open(self.db)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            blocked = [
                (
                    "UPDATE factor_quality_rating_runs "
                    "SET run_status='PARTIAL', error_summary='x' "
                    "WHERE rating_run_id=?",
                    (rating_run_id,),
                ),
                (
                    "DELETE FROM factor_quality_rating_runs "
                    "WHERE rating_run_id=?",
                    (rating_run_id,),
                ),
                (
                    "UPDATE factor_quality_rating_results SET rating='FAIL' "
                    "WHERE rating_run_id=? AND factor_id='MARKET'",
                    (rating_run_id,),
                ),
                (
                    "DELETE FROM factor_quality_rating_results "
                    "WHERE rating_run_id=? AND factor_id='MARKET'",
                    (rating_run_id,),
                ),
                (
                    "INSERT OR REPLACE INTO factor_quality_rating_runs "
                    "SELECT * FROM factor_quality_rating_runs "
                    "WHERE rating_run_id=?",
                    (rating_run_id,),
                ),
                (
                    "INSERT OR REPLACE INTO factor_quality_rating_results "
                    "SELECT * FROM factor_quality_rating_results "
                    "WHERE rating_run_id=? AND factor_id='MARKET'",
                    (rating_run_id,),
                ),
                (
                    "DELETE FROM factor_quality_runs WHERE id=?",
                    (self.quality_run_id,),
                ),
                (
                    "DELETE FROM factor_catalog WHERE factor_code='MARKET'",
                    (),
                ),
            ]
            for sql, params in blocked:
                with self.subTest(sql=sql):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(sql, params)
            for row in conn.execute(
                "PRAGMA foreign_key_list(factor_quality_rating_results)"
            ).fetchall():
                self.assertEqual(str(row["on_delete"]), "NO ACTION")
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM factor_quality_rating_runs"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM factor_quality_rating_results"
                ).fetchone()[0],
                13,
            )
            run_status = conn.execute(
                "SELECT run_status FROM factor_quality_rating_runs "
                "WHERE rating_run_id=?",
                (rating_run_id,),
            ).fetchone()[0]
            market = conn.execute(
                """
                SELECT rating FROM factor_quality_rating_results
                WHERE rating_run_id=? AND factor_id='MARKET'
                """,
                (rating_run_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(run_status, "SUCCESS")
        self.assertEqual(market, "WARNING")

    def test_old_rating_read_is_independent_of_later_reviews(self) -> None:
        created = self.create()
        before = get_factor_quality_rating_run(
            created["rating_run_id"],
            db=self.db,
        )
        market_before = self._market_result(before)

        add_review(
            self.db,
            factor_code="MARKET",
            check_code="ANOM002",
            candidate_index=0,
            review_status="CONFIRMED_DATA_ERROR",
            reviewed_at=self.as_of,
            quality_run_id=self.quality_run_id,
        )
        fresh = calculate_factor_quality_rating(
            "MARKET",
            self.as_of,
            self.quality_run_id,
            db=self.db,
        )
        self.assertNotEqual(fresh["rating"], market_before["rating"])
        after = get_factor_quality_rating_run(
            created["rating_run_id"],
            db=self.db,
        )
        market_after = self._market_result(after)
        self.assertEqual(market_after["rating"], market_before["rating"])
        self.assertEqual(
            market_after["review_evidence"],
            market_before["review_evidence"],
        )
        self.assertEqual(
            market_after["data_digest"],
            market_before["data_digest"],
        )
        verification = verify_factor_quality_rating_run_digests(
            created["rating_run_id"],
            db=self.db,
        )
        self.assertTrue(verification["data_digests_ok"])
        self.assertTrue(verification["input_digest_ok"])
        self.assertTrue(verification["input_digest_verifiable"])

    def test_single_factor_quality_run_writes_one_result_and_blocks_other_factor(self) -> None:
        single_quality_run = add_single_factor_quality_run(
            self.db,
            "MARKET",
        )
        run = create_factor_quality_rating_run(
            single_quality_run,
            self.as_of,
            db=self.db,
        )
        self.assertEqual(run["run_status"], "SUCCESS")
        self.assertEqual(len(run["results"]), 1)
        self.assertEqual(run["results"][0]["factor_id"], "MARKET")
        data_digest = "sha256:" + "0" * 64
        conn = _open(self.db)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO factor_quality_rating_results(
                      rating_run_id, factor_id, quality_run_id,
                      rating, data_digest
                    ) VALUES(?,?,?,?,?)
                    """,
                    (
                        run["rating_run_id"],
                        "BOND",
                        single_quality_run,
                        "UNASSESSED",
                        data_digest,
                    ),
                )
            stored = conn.execute(
                """
                SELECT COUNT(*) FROM factor_quality_rating_results
                WHERE rating_run_id=?
                """,
                (run["rating_run_id"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(stored, 1)
        verification = verify_factor_quality_rating_run_digests(
            run["rating_run_id"],
            db=self.db,
        )
        self.assertTrue(verification["data_digests_ok"])
        self.assertTrue(verification["input_digest_ok"])

    def test_computation_failed_run_is_zero_result_and_audited(self) -> None:
        quality_payload = get_quality_run(
            self.quality_run_id,
            db=self.db,
        )
        quality_rule_version = str(quality_payload["rule_version"])
        wrapper = {
            "rating_run_id": None,
            "as_of_date": self.as_of,
            "quality_run_id": self.quality_run_id,
            "rating_rule_version": RATING_RULE_VERSION,
            "quality_rule_version": quality_rule_version,
            "generated_at": "2026-12-17T20:00:00+08:00",
            "input_digest": build_factor_rating_input_digest(
                as_of_date=self.as_of,
                quality_run_id=self.quality_run_id,
                quality_rule_version=quality_rule_version,
                rating_rule_version=RATING_RULE_VERSION,
                results=[],
            ),
            "run_status": "FAILED",
            "error_summary": "simulated engine-level failure",
            "results": [],
        }
        with patch(
            "portfolio_system.factor_quality_rating_store."
            "calculate_all_factor_quality_ratings",
            return_value=wrapper,
        ):
            with self.assertRaises(RatingRunError) as caught:
                self.create()
        failure = caught.exception
        self.assertEqual(failure.failure_type, RATING_COMPUTATION_FAILED)
        self.assertIsNotNone(failure.rating_run_id)
        conn = _open(self.db)
        try:
            row = conn.execute(
                """
                SELECT run_status, error_summary
                FROM factor_quality_rating_runs WHERE rating_run_id=?
                """,
                (failure.rating_run_id,),
            ).fetchone()
            count = conn.execute(
                """
                SELECT COUNT(*) FROM factor_quality_rating_results
                WHERE rating_run_id=?
                """,
                (failure.rating_run_id,),
            ).fetchone()[0]
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO factor_quality_rating_results(
                      rating_run_id, factor_id, quality_run_id,
                      rating, data_digest
                    ) VALUES(?,?,?,?,?)
                    """,
                    (
                        failure.rating_run_id,
                        "MARKET",
                        self.quality_run_id,
                        "UNASSESSED",
                        "sha256:" + "0" * 64,
                    ),
                )
        finally:
            conn.close()
        self.assertEqual(row["run_status"], "FAILED")
        self.assertTrue(
            str(row["error_summary"]).startswith(
                RATING_COMPUTATION_FAILED
            )
        )
        self.assertEqual(count, 0)

    def test_save_time_digest_mismatch_is_rejected_and_audited(self) -> None:
        wrapper = calculate_all_factor_quality_ratings(
            self.as_of,
            self.quality_run_id,
            db=self.db,
        )
        tampered = copy.deepcopy(wrapper)
        market = next(
            item
            for item in tampered["results"]
            if item["factor_id"] == "MARKET"
        )
        market["data_digest"] = "sha256:" + "f" * 64
        with patch(
            "portfolio_system.factor_quality_rating_store."
            "calculate_all_factor_quality_ratings",
            return_value=tampered,
        ):
            with self.assertRaises(RatingRunError) as caught:
                self.create()
        failure = caught.exception
        self.assertEqual(failure.failure_type, RATING_PERSISTENCE_FAILED)
        self.assertIsNotNone(failure.rating_run_id)
        conn = _open(self.db)
        try:
            runs = conn.execute(
                """
                SELECT run_status, error_summary
                FROM factor_quality_rating_runs WHERE rating_run_id=?
                """,
                (failure.rating_run_id,),
            ).fetchall()
            results = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_results"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["run_status"], "FAILED")
        self.assertTrue(
            str(runs[0]["error_summary"]).startswith(
                RATING_PERSISTENCE_FAILED
            )
        )
        self.assertEqual(results, 0)

    def test_service_refuses_schema17_without_auto_migration(self) -> None:
        conn = _open(self.db)
        try:
            conn.execute("DROP TABLE factor_quality_rating_results")
            conn.execute("DROP TABLE factor_quality_rating_runs")
            conn.execute("DELETE FROM schema_version WHERE version=18")
            conn.execute("DELETE FROM migration_log WHERE version=18")
            conn.execute("PRAGMA user_version=17")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(RatingRunError) as caught:
            self.create()
        self.assertEqual(
            caught.exception.failure_type,
            RATING_PERSISTENCE_FAILED,
        )
        conn = _open(self.db)
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            version = conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()[0]
            user_version = conn.execute(
                "PRAGMA user_version"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertNotIn("factor_quality_rating_runs", tables)
        self.assertNotIn("factor_quality_rating_results", tables)
        self.assertEqual(version, 17)
        self.assertEqual(user_version, 17)

    def test_persistence_does_not_change_source_tables(self) -> None:
        def snapshot() -> tuple:
            conn = _open(self.db)
            try:
                quality_status = conn.execute(
                    """
                    SELECT factor_code, quality_status
                    FROM factor_catalog ORDER BY factor_code
                    """
                ).fetchall()
                counts = {
                    table: conn.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0]
                    for table in (
                        "factor_return_series",
                        "factor_quality_runs",
                        "factor_quality_checks",
                        "factor_quality_anomaly_reviews",
                        "factor_quality_snapshots",
                    )
                }
                return tuple(
                    (row["factor_code"], row["quality_status"])
                    for row in quality_status
                ), counts
            finally:
                conn.close()

        before = snapshot()
        self.create()
        after = snapshot()
        self.assertEqual(after, before)

    def test_c3_rating_connections_enable_foreign_keys(self) -> None:
        from portfolio_system.factor_quality_engine import (
            _connect as engine_connect,
        )
        from portfolio_system.factor_quality_rating import (
            _open_readonly as rating_readonly,
        )
        from portfolio_system.factor_quality_rating_reviews import (
            _connect_ro,
        )
        from portfolio_system.factor_quality_rating_store import (
            _connect_readonly,
            _connect_write,
        )

        openers = (
            ("store-write", lambda: _connect_write(self.db)),
            ("store-read", lambda: _connect_readonly(self.db)),
            ("engine-write", lambda: engine_connect(self.db)),
            (
                "engine-read",
                lambda: engine_connect(self.db, readonly=True),
            ),
            ("rating-read", lambda: rating_readonly(self.db)),
            ("review-read", lambda: _connect_ro(self.db)),
        )
        for label, opener in openers:
            with self.subTest(connection=label):
                conn = opener()
                try:
                    self.assertEqual(
                        conn.execute("PRAGMA foreign_keys").fetchone()[0],
                        1,
                    )
                finally:
                    conn.close()


if __name__ == "__main__":
    unittest.main()
