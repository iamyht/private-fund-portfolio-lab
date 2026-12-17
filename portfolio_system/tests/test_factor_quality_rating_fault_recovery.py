"""C3-2-2 fault recovery and transaction boundary tests (T406-T412/T415/T418)."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import portfolio_system.factor_quality_rating_store as store
from portfolio_system.factor_quality_rating_store import (
    COMMIT_OUTCOME_UNKNOWN,
    RATING_AUDIT_PERSISTENCE_FAILED,
    RATING_PERSISTENCE_FAILED,
    RatingRunError,
    create_factor_quality_rating_run,
)
from portfolio_system.tests.factor_rating_fault_support import (
    FaultyConnection,
)
from portfolio_system.tests.factor_rating_support import (
    fresh_case,
    rating_template,
)


REPO_ROOT = Path(__file__).resolve().parents[2]


def _open(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


class RatingFaultRecoveryTests(unittest.TestCase):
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

    def add_result_trigger(self) -> None:
        conn = _open(self.db)
        try:
            conn.execute(
                """
                CREATE TRIGGER test_fail_results
                BEFORE INSERT ON factor_quality_rating_results
                BEGIN
                  SELECT RAISE(ABORT, 'forced result insert failure');
                END
                """
            )
            conn.commit()
        finally:
            conn.close()

    def drop_result_trigger(self) -> None:
        conn = _open(self.db)
        try:
            conn.execute("DROP TRIGGER test_fail_results")
            conn.commit()
        finally:
            conn.close()

    def _first_connection_proxy(self, factory):
        original = store._connect_write
        calls = {"count": 0}

        def wrapped(path):
            conn = original(path)
            calls["count"] += 1
            if calls["count"] == 1:
                return factory(conn)
            return conn

        return patch.object(store, "_connect_write", side_effect=wrapped)

    def _second_connection_proxy(self, factory):
        original = store._connect_write
        calls = {"count": 0}

        def wrapped(path):
            conn = original(path)
            calls["count"] += 1
            if calls["count"] == 2:
                return factory(conn)
            return conn

        return patch.object(store, "_connect_write", side_effect=wrapped)

    def test_t406_crash_before_commit_leaves_no_rows(self) -> None:
        script = f"""
import os
import portfolio_system.factor_quality_rating_store as store
original = store._insert_prepared
def crash(conn, prepared):
    original(conn, prepared)
    os._exit(9)
store._insert_prepared = crash
store.create_factor_quality_rating_run(
    {self.quality_run_id!r}, {self.as_of!r}, db={str(self.db)!r}
)
"""
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(completed.returncode, 9, completed.stderr)
        conn = _open(self.db)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM factor_quality_rating_runs"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM factor_quality_rating_results"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_t407_crash_after_commit_keeps_complete_run(self) -> None:
        script = f"""
import os
import portfolio_system.factor_quality_rating_store as store
original = store._connect_write
count = {{"n": 0}}
class CrashAfterCommit:
    def __init__(self, inner):
        self._inner = inner
    def __getattr__(self, name):
        return getattr(self._inner, name)
    def commit(self):
        self._inner.commit()
        os._exit(9)
def wrapped(path):
    conn = original(path)
    count["n"] += 1
    if count["n"] == 1:
        return CrashAfterCommit(conn)
    return conn
store._connect_write = wrapped
store.create_factor_quality_rating_run(
    {self.quality_run_id!r}, {self.as_of!r}, db={str(self.db)!r}
)
"""
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(completed.returncode, 9, completed.stderr)
        conn = _open(self.db)
        try:
            rows = conn.execute(
                """
                SELECT rating_run_id, run_status
                FROM factor_quality_rating_runs
                """
            ).fetchall()
            result_count = conn.execute(
                """
                SELECT COUNT(*) FROM factor_quality_rating_results
                WHERE rating_run_id=?
                """,
                (rows[0]["rating_run_id"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run_status"], "SUCCESS")
        self.assertEqual(result_count, 13)

    def test_t408_write_lock_contention_fails_cleanly(self) -> None:
        blocker = sqlite3.connect(str(self.db), isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            original = store._connect_write

            def short(path):
                conn = original(path)
                conn.execute("PRAGMA busy_timeout=100")
                return conn

            with patch.object(store, "_connect_write", side_effect=short):
                with self.assertRaises(RatingRunError) as caught:
                    self.create()
            failure = caught.exception
            self.assertEqual(
                failure.failure_type,
                RATING_PERSISTENCE_FAILED,
            )
            self.assertIsNone(failure.rating_run_id)
            self.assertFalse(failure.audit_attempted)
            self.assertIsInstance(
                failure.cause,
                sqlite3.OperationalError,
            )
            count_conn = _open(self.db)
            try:
                self.assertEqual(
                    count_conn.execute(
                        "SELECT COUNT(*) FROM factor_quality_rating_runs"
                    ).fetchone()[0],
                    0,
                )
            finally:
                count_conn.close()
            blocker.rollback()
        finally:
            blocker.close()
        created = self.create()
        self.assertEqual(created["run_status"], "SUCCESS")
        self.assertEqual(len(created["results"]), 13)

    def test_t409_commit_exception_after_success_returns_success(self) -> None:
        def commit_then_raise(inner):
            inner.commit()
            raise sqlite3.OperationalError("forced commit exception after commit")

        with self._first_connection_proxy(
            lambda conn: FaultyConnection(conn, commit=commit_then_raise)
        ):
            created = self.create()
        self.assertEqual(created["run_status"], "SUCCESS")
        conn = _open(self.db)
        try:
            rows = conn.execute(
                """
                SELECT rating_run_id, run_status FROM factor_quality_rating_runs
                """
            ).fetchall()
            result_count = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_results"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run_status"], "SUCCESS")
        self.assertEqual(result_count, 13)

    def test_t409_commit_exception_before_commit_audits_failed(self) -> None:
        def commit_fail(inner):
            raise sqlite3.OperationalError("forced commit before commit")

        with self._first_connection_proxy(
            lambda conn: FaultyConnection(conn, commit=commit_fail)
        ):
            with self.assertRaises(RatingRunError) as caught:
                self.create()
        failure = caught.exception
        self.assertEqual(failure.failure_type, RATING_PERSISTENCE_FAILED)
        self.assertIsNotNone(failure.rating_run_id)
        self.assertEqual(failure.audit_outcome, "WRITTEN")
        self.assertIsInstance(failure.cause, sqlite3.OperationalError)
        conn = _open(self.db)
        try:
            rows = conn.execute(
                """
                SELECT rating_run_id, run_status FROM factor_quality_rating_runs
                """
            ).fetchall()
            result_count = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_results"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run_status"], "FAILED")
        self.assertEqual(rows[0]["rating_run_id"], failure.rating_run_id)
        self.assertEqual(result_count, 0)

    def test_t409_commit_outcome_unknown_does_not_write_failed(self) -> None:
        def commit_then_raise(inner):
            inner.commit()
            raise sqlite3.OperationalError("forced commit result unknown")

        with self._first_connection_proxy(
            lambda conn: FaultyConnection(conn, commit=commit_then_raise)
        ), patch.object(
            store,
            "_verify_main_commit",
            return_value=(None, "forced verification unknown", RuntimeError("verify")),
        ):
            with self.assertRaises(RatingRunError) as caught:
                self.create()
        failure = caught.exception
        self.assertEqual(failure.failure_type, COMMIT_OUTCOME_UNKNOWN)
        self.assertIsNone(failure.rating_run_id)
        self.assertFalse(failure.audit_attempted)
        self.assertEqual(failure.audit_outcome, "NOT_ATTEMPTED")
        conn = _open(self.db)
        try:
            rows = conn.execute(
                """
                SELECT rating_run_id, run_status FROM factor_quality_rating_runs
                """
            ).fetchall()
            result_count = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_results"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run_status"], "SUCCESS")
        self.assertEqual(result_count, 13)

    def test_t410_rollback_close_and_audit_errors_are_preserved(self) -> None:
        def commit_fail(inner):
            raise sqlite3.OperationalError("forced commit failure")

        def rollback_fail(inner):
            raise sqlite3.OperationalError("forced rollback failure")

        def close_fail(inner):
            inner.close()
            raise sqlite3.OperationalError("forced close failure")

        with self._first_connection_proxy(
            lambda conn: FaultyConnection(
                conn,
                commit=commit_fail,
                rollback=rollback_fail,
                close=close_fail,
            )
        ):
            with self.assertRaises(RatingRunError) as caught:
                self.create()
        failure = caught.exception
        self.assertEqual(failure.failure_type, RATING_PERSISTENCE_FAILED)
        self.assertIsInstance(failure.cause, sqlite3.OperationalError)
        self.assertIsInstance(failure.rollback_error, sqlite3.OperationalError)
        self.assertIsInstance(failure.close_error, sqlite3.OperationalError)
        self.assertEqual(failure.audit_outcome, "WRITTEN")
        self.assertIsNotNone(failure.rating_run_id)
        conn = _open(self.db)
        try:
            rows = conn.execute(
                """
                SELECT rating_run_id, run_status, error_summary
                FROM factor_quality_rating_runs
                """
            ).fetchall()
            result_count = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_results"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run_status"], "FAILED")
        self.assertIn("rollback_error=", rows[0]["error_summary"])
        self.assertIn("close_error=", rows[0]["error_summary"])
        self.assertEqual(result_count, 0)

    def test_t411_response_construction_failure_is_precommit(self) -> None:
        with patch.object(
            store,
            "_public_run",
            side_effect=RuntimeError("forced response construction failure"),
        ):
            with self.assertRaises(RatingRunError) as caught:
                self.create()
        failure = caught.exception
        self.assertEqual(failure.failure_type, RATING_PERSISTENCE_FAILED)
        self.assertEqual(failure.audit_outcome, "WRITTEN")
        self.assertIsNotNone(failure.rating_run_id)
        conn = _open(self.db)
        try:
            rows = conn.execute(
                """
                SELECT rating_run_id, run_status FROM factor_quality_rating_runs
                """
            ).fetchall()
            result_count = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_results"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run_status"], "FAILED")
        self.assertEqual(result_count, 0)

    def test_t412_audit_commit_exception_after_success_is_verified(self) -> None:
        self.add_result_trigger()

        def commit_then_raise(inner):
            inner.commit()
            raise sqlite3.OperationalError("forced audit commit after success")

        with self._second_connection_proxy(
            lambda conn: FaultyConnection(conn, commit=commit_then_raise)
        ):
            with self.assertRaises(RatingRunError) as caught:
                self.create()
        failure = caught.exception
        self.assertEqual(failure.failure_type, RATING_PERSISTENCE_FAILED)
        self.assertEqual(failure.audit_outcome, "WRITTEN")
        self.assertIsNotNone(failure.rating_run_id)
        conn = _open(self.db)
        try:
            rows = conn.execute(
                """
                SELECT rating_run_id, run_status FROM factor_quality_rating_runs
                """
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run_status"], "FAILED")

    def test_t412_audit_commit_outcome_unknown_is_not_misreported(self) -> None:
        self.add_result_trigger()

        def commit_fail(inner):
            raise sqlite3.OperationalError("forced audit commit unknown")

        with self._second_connection_proxy(
            lambda conn: FaultyConnection(conn, commit=commit_fail)
        ), patch.object(
            store,
            "_verify_audit_commit",
            return_value=(None, "forced audit verification unknown", RuntimeError("verify")),
        ):
            with self.assertRaises(RatingRunError) as caught:
                self.create()
        failure = caught.exception
        self.assertEqual(failure.failure_type, COMMIT_OUTCOME_UNKNOWN)
        self.assertEqual(failure.audit_outcome, "UNKNOWN")
        self.assertTrue(failure.audit_attempted)
        self.assertIsNone(failure.rating_run_id)
        self.assertIsNotNone(failure.attempted_audit_run_id)
        conn = _open(self.db)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM factor_quality_rating_runs"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_t415_retry_after_failure_adds_new_run_without_overwrite(self) -> None:
        self.add_result_trigger()
        with self.assertRaises(RatingRunError) as caught:
            self.create()
        self.assertEqual(caught.exception.failure_type, RATING_PERSISTENCE_FAILED)
        self.drop_result_trigger()
        created = self.create()
        self.assertEqual(created["run_status"], "SUCCESS")
        conn = _open(self.db)
        try:
            rows = conn.execute(
                """
                SELECT rating_run_id, run_status FROM factor_quality_rating_runs
                ORDER BY rating_run_id
                """
            ).fetchall()
            success_count = conn.execute(
                """
                SELECT COUNT(*) FROM factor_quality_rating_results
                WHERE rating_run_id=?
                """,
                (created["rating_run_id"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(
            [row["run_status"] for row in rows],
            ["FAILED", "SUCCESS"],
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(success_count, 13)
        self.assertNotEqual(rows[0]["rating_run_id"], rows[1]["rating_run_id"])

    def test_t418_unavailable_connection_fails_without_partial_rows(self) -> None:
        missing = Path(self.tmp.name) / "missing.db"
        with self.assertRaises(FileNotFoundError):
            create_factor_quality_rating_run(
                self.quality_run_id,
                self.as_of,
                db=missing,
            )
        self.assertFalse(missing.exists())
        with patch.object(
            store,
            "_connect_write",
            side_effect=sqlite3.OperationalError("forced database unavailable"),
        ):
            with self.assertRaises(RatingRunError) as caught:
                self.create()
        failure = caught.exception
        self.assertEqual(failure.failure_type, RATING_PERSISTENCE_FAILED)
        self.assertIsNone(failure.rating_run_id)
        self.assertIsInstance(failure.cause, sqlite3.OperationalError)
        conn = _open(self.db)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM factor_quality_rating_runs"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
