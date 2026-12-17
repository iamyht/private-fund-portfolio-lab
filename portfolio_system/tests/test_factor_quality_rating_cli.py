"""C3-2-4 explicit rating management CLI tests (T432-T436)."""

from __future__ import annotations

import inspect
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import portfolio_system.factor_quality_rating_cli as cli
import portfolio_system.factor_quality_rating_store as store
from portfolio_system.factor_quality_rating_store import (
    RATING_AUDIT_PERSISTENCE_FAILED,
    RATING_COMPUTATION_FAILED,
    RATING_PERSISTENCE_FAILED,
    RatingRunError,
)
from portfolio_system.tests.factor_rating_support import (
    add_single_factor_quality_run,
    fresh_case,
    rating_template,
)


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue(), err.getvalue()


class RatingCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.template = rating_template()
        self.db = fresh_case(Path(self.tmp.name))
        self.as_of = self.template.as_of
        self.quality_run_id = self.template.quality_run_id

    def _args(self, *extra: str) -> list[str]:
        return [
            "--run",
            "--quality-run-id",
            str(self.quality_run_id),
            "--as-of",
            self.as_of,
            "--db",
            str(self.db),
            *extra,
        ]

    def test_t432_parameter_parsing_help_and_required_values(self) -> None:
        code, out, _err = _run_cli(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("usage:", out.lower())
        self.assertIn("--run", out)
        self.assertIn("--quality-run-id", out)

        code, _out, err = _run_cli(
            ["--quality-run-id", "1", "--as-of", self.as_of]
        )
        self.assertEqual(code, 2)
        self.assertIn("--run", err)

        code, _out, err = _run_cli(
            [
                "--run",
                "--quality-run-id",
                "not-an-int",
                "--as-of",
                self.as_of,
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("invalid int", err.lower())

        code, _out, err = _run_cli(["--run", "--quality-run-id", "1"])
        self.assertEqual(code, 2)
        self.assertIn("--as-of", err)

        code, _out, err = _run_cli(self._args("--json", "--as-of", "bad-date"))
        self.assertEqual(code, 2)
        self.assertIn("invalid date", err.lower())

        code, out, err = _run_cli(
            [
                "--run",
                "--quality-run-id",
                "999999",
                "--as-of",
                self.as_of,
                "--db",
                str(self.db),
                "--json",
            ]
        )
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        payload = json.loads(err)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error_type"], "RatingRequestError")

    def test_t433_cli_calls_write_service_and_returns_summary(self) -> None:
        code, out, err = _run_cli(self._args("--json"))
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["run_status"], "SUCCESS")
        self.assertEqual(payload["result_count"], 13)
        self.assertEqual(payload["quality_run_id"], self.quality_run_id)
        self.assertEqual(payload["as_of_date"], self.as_of)
        created_id = payload["rating_run_id"]
        conn = sqlite3.connect(str(self.db))
        try:
            stored = conn.execute(
                """
                SELECT rating_run_id, run_status, quality_run_id
                FROM factor_quality_rating_runs
                WHERE rating_run_id=?
                """,
                (created_id,),
            ).fetchone()
            result_count = conn.execute(
                """
                SELECT COUNT(*) FROM factor_quality_rating_results
                WHERE rating_run_id=?
                """,
                (created_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertIsNotNone(stored)
        self.assertEqual(stored[1], "SUCCESS")
        self.assertEqual(result_count, 13)

        single_quality = add_single_factor_quality_run(self.db, "MARKET")
        code, out, err = _run_cli(
            [
                "--run",
                "--quality-run-id",
                str(single_quality),
                "--as-of",
                self.as_of,
                "--db",
                str(self.db),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        single = json.loads(out)
        self.assertEqual(single["result_count"], 1)
        self.assertEqual(single["run_status"], "SUCCESS")

    def test_t434_failure_types_and_audit_failure_are_not_hidden(self) -> None:
        cases = [
            (
                RATING_COMPUTATION_FAILED,
                RatingRunError(
                    "computation failed",
                    failure_type=RATING_COMPUTATION_FAILED,
                    rating_run_id=10,
                    error_summary="forced computation failure",
                    cause=RuntimeError("calc"),
                    audit_attempted=True,
                    audit_outcome="WRITTEN",
                    attempted_audit_run_id=10,
                ),
            ),
            (
                RATING_PERSISTENCE_FAILED,
                RatingRunError(
                    "persistence failed",
                    failure_type=RATING_PERSISTENCE_FAILED,
                    rating_run_id=11,
                    error_summary="forced persistence failure",
                    cause=RuntimeError("commit"),
                    audit_attempted=True,
                    audit_outcome="WRITTEN",
                    attempted_audit_run_id=11,
                ),
            ),
            (
                RATING_AUDIT_PERSISTENCE_FAILED,
                RatingRunError(
                    "audit failed",
                    failure_type=RATING_AUDIT_PERSISTENCE_FAILED,
                    rating_run_id=None,
                    error_summary="forced primary failure",
                    cause=RuntimeError("primary"),
                    audit_error=RuntimeError("audit write failed"),
                    audit_attempted=True,
                    audit_outcome="NOT_WRITTEN",
                    attempted_audit_run_id=None,
                ),
            ),
        ]
        for failure_type, error in cases:
            with self.subTest(failure_type=failure_type):
                with patch.object(
                    cli,
                    "create_factor_quality_rating_run",
                    side_effect=error,
                ):
                    code, out, err = _run_cli(self._args("--json"))
                self.assertEqual(code, 4)
                self.assertEqual(out, "")
                payload = json.loads(err)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error_type"], "RatingRunError")
                self.assertEqual(payload["failure_type"], failure_type)
                if failure_type == RATING_AUDIT_PERSISTENCE_FAILED:
                    self.assertIsNone(payload["rating_run_id"])
                    self.assertEqual(payload["audit_outcome"], "NOT_WRITTEN")
                else:
                    self.assertIsNotNone(payload["rating_run_id"])

    def test_t435_no_bypass_no_independent_calculation_no_migration(self) -> None:
        source = inspect.getsource(cli).lower()
        for forbidden in (
            "sqlite3",
            "insert into",
            "update factor_quality_rating",
            "delete from",
            "ensure_schema",
            "calculate_all_factor_quality_ratings",
            "calculate_factor_quality_rating",
        ):
            self.assertNotIn(forbidden, source)
        self.assertIs(
            cli.create_factor_quality_rating_run,
            store.create_factor_quality_rating_run,
        )
        self.assertFalse(hasattr(store, "main"))

        schema17 = self._schema17_case()
        conn = sqlite3.connect(str(schema17))
        try:
            before = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(before, 17)
        code, _out, err = _run_cli(
            [
                "--run",
                "--quality-run-id",
                str(self.quality_run_id),
                "--as-of",
                self.as_of,
                "--db",
                str(schema17),
            ]
        )
        self.assertEqual(code, 4)
        self.assertIn("RATING_", err)
        conn = sqlite3.connect(str(schema17))
        try:
            after = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        finally:
            conn.close()
        self.assertEqual(after, 17)
        self.assertNotIn("factor_quality_rating_runs", tables)
        self.assertNotIn("factor_quality_rating_results", tables)

    def test_t436_repeated_execution_appends_and_never_retries(self) -> None:
        first_code, first_out, first_err = _run_cli(self._args("--json"))
        second_code, second_out, second_err = _run_cli(self._args("--json"))
        self.assertEqual(first_code, 0, first_err)
        self.assertEqual(second_code, 0, second_err)
        first = json.loads(first_out)
        second = json.loads(second_out)
        self.assertNotEqual(first["rating_run_id"], second["rating_run_id"])
        conn = sqlite3.connect(str(self.db))
        try:
            runs_before = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_runs"
            ).fetchone()[0]
            conn.execute(
                """
                CREATE TRIGGER test_fail_cli_results
                BEFORE INSERT ON factor_quality_rating_results
                BEGIN
                  SELECT RAISE(ABORT, 'forced CLI failure');
                END
                """
            )
            conn.commit()
        finally:
            conn.close()
        failed_code, _out, failed_err = _run_cli(self._args("--json"))
        self.assertEqual(failed_code, 4)
        failure = json.loads(failed_err)
        self.assertEqual(failure["failure_type"], RATING_PERSISTENCE_FAILED)
        conn = sqlite3.connect(str(self.db))
        try:
            runs_after = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_runs"
            ).fetchone()[0]
            failed_runs = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_rating_runs "
                "WHERE run_status='FAILED'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(runs_after, runs_before + 1)
        self.assertEqual(failed_runs, 1)

    def _schema17_case(self) -> Path:
        target = Path(self.tmp.name) / "schema17"
        db = fresh_case(target)
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("DROP TABLE factor_quality_rating_results")
            conn.execute("DROP TABLE factor_quality_rating_runs")
            conn.execute("PRAGMA user_version=17")
            conn.commit()
        finally:
            conn.close()
        return db


if __name__ == "__main__":
    unittest.main()
