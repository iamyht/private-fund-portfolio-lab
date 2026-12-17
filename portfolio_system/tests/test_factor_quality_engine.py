import sqlite3
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from portfolio_system.factor_quality_engine import (
    get_quality_run,
    run_quality_checks,
)
from portfolio_system.factor_series import build_core_factor_series
from portfolio_system.migrations import CURRENT_SCHEMA_VERSION, ensure_schema
from portfolio_system.tests.test_factor_series import (
    create_database,
    insert_market_data,
)


class FactorQualityEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "factor_quality.db"
        create_database(self.db)
        self.dates = list(
            pd.date_range("2021-06-04", periods=120, freq="W-FRI")
        )
        conn = sqlite3.connect(self.db)
        insert_market_data(conn, self.dates, self.dates)
        conn.close()
        self.build = build_core_factor_series(db=self.db)
        self.factor_rows = self._count("factor_return_series")
        self.benchmark_db = Path(self.tmp.name) / "missing_benchmark.db"

    def tearDown(self):
        self.tmp.cleanup()

    def _count(self, table: str) -> int:
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        finally:
            conn.close()

    def test_full_quality_run_persists_checks_without_changing_factor_data(self):
        result = run_quality_checks(
            as_of_date=self.dates[-1].strftime("%Y-%m-%d"),
            db=self.db,
            benchmark_db=self.benchmark_db,
        )
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["total_checks"], 120)
        self.assertEqual(result["failed_checks"], 0)
        self.assertEqual(result["warning_checks"], 5)
        self.assertEqual(result["passed_checks"], 90)
        self.assertEqual(result["not_applicable_checks"], 25)
        self.assertEqual(result["report"]["quality_status_changed"], False)
        self.assertEqual(
            result["report"]["as_of_evidence_status"],
            "INSUFFICIENT_ASOF_EVIDENCE",
        )

        run = get_quality_run(result["quality_run_id"], db=self.db)
        self.assertEqual(run["status"], "SUCCESS")
        self.assertEqual(run["run_id"], self.build["run_id"])
        self.assertEqual(run["factor_code"], None)
        self.assertEqual(run["check_type"], "FULL")
        self.assertEqual(len(run["checks"]), 120)
        self.assertEqual(
            {item["check_category"] for item in run["checks"]},
            {
                "COVERAGE",
                "CONTINUITY",
                "ANOMALY",
                "RETURN_VALIDATION",
                "FRESHNESS",
                "SOURCE_RECONCILIATION",
                "AS_OF",
            },
        )
        self.assertEqual(
            {item["rule_version"] for item in run["checks"]},
            {"2.1.4"},
        )
        self.assertTrue(run["report_json"]["factors"]["MARKET"])

        self.assertEqual(self._count("factor_return_series"), self.factor_rows)
        self.assertEqual(self._count("factor_quality_snapshots"), 0)
        conn = sqlite3.connect(self.db)
        try:
            quality_statuses = {
                row[0]
                for row in conn.execute(
                    "SELECT quality_status FROM factor_catalog"
                )
            }
            series_statuses = {
                row[0]
                for row in conn.execute(
                    "SELECT series_status FROM factor_catalog"
                    " WHERE factor_code IN "
                    "('MARKET','BOND','SIZE','MICROCAP','LOW_VOL')"
                )
            }
        finally:
            conn.close()
        self.assertEqual(quality_statuses, {"UNASSESSED"})
        self.assertEqual(series_statuses, {"GENERATED"})

    def test_single_factor_as_of_run_filters_observation_history(self):
        cutoff = self.dates[60]
        result = run_quality_checks(
            check_type="SINGLE_FACTOR",
            factor_codes=["MARKET"],
            as_of_date=cutoff,
            db=self.db,
            benchmark_db=self.benchmark_db,
        )
        self.assertEqual(result["total_checks"], 24)
        self.assertEqual(result["warning_checks"], 2)  # sample length + as-of evidence
        self.assertEqual(result["failed_checks"], 0)
        self.assertEqual(result["passed_checks"], 17)
        self.assertEqual(result["not_applicable_checks"], 5)
        run = get_quality_run(result["quality_run_id"], db=self.db)
        self.assertEqual(run["factor_code"], "MARKET")
        self.assertEqual(run["check_type"], "SINGLE_FACTOR")
        summary = run["report_json"]["factors"]["MARKET"]
        self.assertEqual(summary["latest_observation_date"], cutoff.strftime("%Y-%m-%d"))
        self.assertEqual(summary["observation_count"], 60)
        self.assertTrue(
            pd.Timestamp(summary["latest_observation_date"]) <= cutoff
        )

    def test_quality_runs_are_append_only_and_idempotent_per_call(self):
        first = run_quality_checks(
            as_of_date=self.dates[-1].strftime("%Y-%m-%d"),
            db=self.db,
            benchmark_db=self.benchmark_db,
        )
        second = run_quality_checks(
            as_of_date=self.dates[-1].strftime("%Y-%m-%d"),
            db=self.db,
            benchmark_db=self.benchmark_db,
        )
        self.assertNotEqual(
            first["quality_run_id"], second["quality_run_id"]
        )
        self.assertEqual(self._count("factor_quality_runs"), 2)
        self.assertEqual(self._count("factor_quality_checks"), 240)
        self.assertEqual(self._count("factor_return_series"), self.factor_rows)

    def test_thursday_observation_in_weekly_period_uses_week_label(self):
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute(
                """
                SELECT observation_date FROM factor_return_series
                WHERE factor_code='MARKET' AND is_primary=1
                ORDER BY observation_date DESC LIMIT 1
                """
            ).fetchone()
            original = pd.Timestamp(row[0])
            thursday = original - pd.Timedelta(days=1)
            # Make Thursday a governed reference trading day without changing
            # the last Friday observation used by the weekly reference calendar.
            conn.execute(
                """
                INSERT INTO market_series(
                  series_id,trade_date,return_value,close_value,source,
                  frequency,metadata_json
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    "WIND::H00985.CSI",
                    thursday.strftime("%Y-%m-%d"),
                    None,
                    1.0,
                    "TEST",
                    "weekly",
                    "{}",
                ),
            )
            conn.execute(
                """
                UPDATE factor_return_series
                SET observation_date=?,period_end=?,available_at=?
                WHERE factor_code='MARKET' AND observation_date=?
                  AND is_primary=1
                """,
                (
                    thursday.strftime("%Y-%m-%d"),
                    thursday.strftime("%Y-%m-%d"),
                    thursday.strftime("%Y-%m-%d"),
                    original.strftime("%Y-%m-%d"),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        result = run_quality_checks(
            factor_codes=["MARKET"],
            as_of_date=original.strftime("%Y-%m-%d"),
            db=self.db,
            benchmark_db=self.benchmark_db,
        )
        self.assertEqual(result["failed_checks"], 0)
        self.assertEqual(result["warning_checks"], 1)
        summary = result["report"]["factors"]["MARKET"]
        self.assertEqual(
            summary["latest_observation_date"],
            thursday.strftime("%Y-%m-%d"),
        )
        self.assertEqual(
            summary["latest_period_label"],
            original.strftime("%Y-%m-%d"),
        )

    def test_invalid_factor_codes_and_check_type_are_rejected(self):
        with self.assertRaises(ValueError):
            run_quality_checks(factor_codes=["NOPE"], db=self.db)
        with self.assertRaises(ValueError):
            run_quality_checks(check_type="BOGUS", db=self.db)
        with self.assertRaises(ValueError):
            run_quality_checks(
                check_type="SINGLE_FACTOR",
                factor_codes=["MARKET", "BOND"],
                db=self.db,
            )
        with self.assertRaises(NotImplementedError):
            run_quality_checks(check_type="INCREMENTAL", db=self.db)

    def test_failed_check_write_marks_run_failed_and_rolls_back_checks(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS simulate_quality_insert_failure
                BEFORE INSERT ON factor_quality_checks
                BEGIN
                  SELECT RAISE(ABORT, 'simulated quality insert failure');
                END
                """
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(sqlite3.IntegrityError):
            run_quality_checks(
                as_of_date="2026-12-17",
                db=self.db,
                benchmark_db=self.benchmark_db,
            )
        conn = sqlite3.connect(self.db)
        try:
            conn.row_factory = sqlite3.Row
            run = conn.execute(
                """
                SELECT id,status,error_message FROM factor_quality_runs
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
            check_count = conn.execute(
                "SELECT COUNT(*) FROM factor_quality_checks "
                "WHERE quality_run_id=?",
                (run["id"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(run["status"], "FAILED")
        self.assertIn("simulated quality insert failure", run["error_message"])
        self.assertEqual(check_count, 0)
        self.assertEqual(self._count("factor_return_series"), self.factor_rows)

    def test_schema18_migration_preserves_factor_rows(self):
        conn = sqlite3.connect(self.db)
        try:
            for table in (
                "factor_quality_rating_results",
                "factor_quality_rating_runs",
                "factor_quality_anomaly_reviews",
                "factor_quality_snapshots",
                "factor_quality_checks",
                "factor_quality_runs",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.execute(
                "DELETE FROM schema_version WHERE version IN (16,17,18)"
            )
            conn.execute(
                "DELETE FROM migration_log WHERE version IN (16,17,18)"
            )
            conn.execute("PRAGMA user_version=15")
            conn.commit()
        finally:
            conn.close()
        conn = sqlite3.connect(self.db)
        try:
            schema = ensure_schema(conn)
            schema_repeat = ensure_schema(conn)
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            schema_max = conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()[0]
            snapshot_columns = {
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(factor_quality_snapshots)"
                )
            }
            catalog_columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(factor_catalog)")
            }
            rating_tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name LIKE 'factor_quality_rating_%'"
                )
            }
            factor_rows = conn.execute(
                "SELECT COUNT(*) FROM factor_return_series"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(schema, CURRENT_SCHEMA_VERSION)
        self.assertEqual(schema_repeat, CURRENT_SCHEMA_VERSION)
        self.assertEqual(schema_max, 18)
        self.assertTrue(
            {
                "factor_quality_runs",
                "factor_quality_checks",
                "factor_quality_snapshots",
                "factor_quality_anomaly_reviews",
            }.issubset(tables)
        )
        self.assertEqual(
            rating_tables,
            {
                "factor_quality_rating_runs",
                "factor_quality_rating_results",
            },
        )
        self.assertTrue(
            {"as_of_date", "rule_version", "data_digest"}.issubset(
                snapshot_columns
            )
        )
        self.assertIn("latest_quality_snapshot_id", catalog_columns)
        self.assertEqual(factor_rows, self.factor_rows)


if __name__ == "__main__":
    unittest.main()
