import sqlite3
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from portfolio_system.factor_series import build_core_factor_series
from portfolio_system.factor_source_reconciliation import (
    run_source_reconciliation_checks,
)
from portfolio_system.tests.test_factor_series import (
    create_database,
    insert_market_data,
)


def by_code(results):
    return {item.check_code: item for item in results}


def create_reference_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE index_instrument(
          instrument_id TEXT PRIMARY KEY,
          canonical_code TEXT NOT NULL,
          return_type TEXT NOT NULL
        );
        CREATE TABLE index_daily(
          instrument_id TEXT NOT NULL,
          trade_date TEXT NOT NULL,
          close REAL,
          PRIMARY KEY(instrument_id, trade_date)
        );
        CREATE TABLE index_daily_raw(
          instrument_id TEXT NOT NULL,
          source_id TEXT NOT NULL,
          trade_date TEXT NOT NULL,
          close REAL
        );
        """
    )
    return conn


class FactorSourceReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "factor.db"
        create_database(self.db)
        self.dates = list(
            pd.date_range("2021-06-04", periods=60, freq="W-FRI")
        )
        conn = sqlite3.connect(self.db)
        insert_market_data(conn, self.dates, self.dates)
        conn.close()
        build_core_factor_series(db=self.db)
        self.benchmark_db = Path(self.tmp.name) / "benchmark.db"
        self._create_reference()

    def tearDown(self):
        self.tmp.cleanup()

    def _create_reference(self):
        conn = sqlite3.connect(self.db)
        rows = conn.execute(
            """
            SELECT trade_date,close_value FROM market_series
            WHERE series_id='WIND::H00985.CSI' ORDER BY trade_date
            """
        ).fetchall()
        conn.close()
        reference = create_reference_db(self.benchmark_db)
        reference.execute(
            """
            INSERT INTO index_instrument(
              instrument_id,canonical_code,return_type
            ) VALUES(?,?,?)
            """,
            ("H00985.CSI::point", "H00985.CSI", "TR"),
        )
        for trade_date, close in rows:
            reference.execute(
                """
                INSERT INTO index_daily(instrument_id,trade_date,close)
                VALUES(?,?,?)
                """,
                ("H00985.CSI::point", trade_date, close),
            )
            reference.execute(
                """
                INSERT INTO index_daily_raw(
                  instrument_id,source_id,trade_date,close
                ) VALUES(?,?,?,?)
                """,
                ("H00985.CSI::point", "TEST", trade_date, close),
            )
        reference.commit()
        reference.close()

    def _run_market(self, benchmark_db=None):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT observation_date,period_start,period_end,
                       available_at,return_value,return_type,frequency,
                       source,source_series_id
                FROM factor_return_series
                WHERE factor_code='MARKET' AND is_primary=1
                ORDER BY rowid
                """
            )
        ]
        factor_row = dict(
            conn.execute(
                "SELECT * FROM factor_catalog WHERE factor_code='MARKET'"
            ).fetchone()
        )
        try:
            results = run_source_reconciliation_checks(
                conn,
                "MARKET",
                factor_row,
                rows,
                self.dates[-1],
                benchmark_db=(
                    benchmark_db
                    if benchmark_db is not None
                    else self.benchmark_db
                ),
            )
        finally:
            conn.close()
        return by_code(results)

    def test_exact_reference_match_passes_all_checks(self):
        checks = self._run_market()
        self.assertEqual(
            {code: item.result_status for code, item in checks.items()},
            {"SRC001": "PASS", "SRC002": "PASS", "SRC003": "PASS"},
        )
        self.assertEqual(
            checks["SRC001"].details["comparison_type"],
            "REFERENCE_COMPARISON",
        )

    def test_definition_difference_is_not_reported_as_data_failure(self):
        conn = sqlite3.connect(self.benchmark_db)
        conn.execute(
            """
            UPDATE index_instrument SET return_type='PR'
            WHERE instrument_id='H00985.CSI::point'
            """
        )
        conn.commit()
        conn.close()
        checks = self._run_market()
        self.assertEqual(checks["SRC001"].result_status, "NOT_APPLICABLE")
        self.assertEqual(checks["SRC002"].result_status, "NOT_APPLICABLE")
        self.assertEqual(
            checks["SRC001"].details["definition_status"], "DIFFERENT"
        )
        self.assertEqual(
            checks["SRC001"].details["difference_reason_code"],
            "RETURN_DEFINITION_MISMATCH",
        )
        self.assertEqual(
            checks["SRC002"].details["comparison_type"],
            "REFERENCE_COMPARISON",
        )
        self.assertEqual(
            checks["SRC002"].details["difference_reason_code"],
            "RETURN_DEFINITION_MISMATCH",
        )

    def test_candidate_value_difference_warns_without_rewriting_factor(self):
        conn = sqlite3.connect(self.benchmark_db)
        date = self.dates[-2].strftime("%Y-%m-%d")
        conn.execute(
            """
            UPDATE index_daily SET close=close*1.01
            WHERE instrument_id='H00985.CSI::point' AND trade_date=?
            """,
            (date,),
        )
        conn.commit()
        conn.close()
        before = self._factor_count()
        checks = self._run_market()
        self.assertEqual(checks["SRC001"].result_status, "WARNING")
        self.assertEqual(checks["SRC002"].result_status, "WARNING")
        self.assertEqual(
            checks["SRC001"].details["difference_reason_code"],
            "PRICE_REVISION",
        )
        self.assertEqual(
            checks["SRC002"].details["difference_reason_code"],
            "PRICE_REVISION",
        )
        self.assertEqual(self._factor_count(), before)

    def test_raw_revision_conflict_warns_src003(self):
        conn = sqlite3.connect(self.benchmark_db)
        date = self.dates[-2].strftime("%Y-%m-%d")
        conn.execute(
            """
            INSERT INTO index_daily_raw(
              instrument_id,source_id,trade_date,close
            ) VALUES(?,?,?,?)
            """,
            ("H00985.CSI::point", "OTHER", date, 999999.0),
        )
        conn.commit()
        conn.close()
        checks = self._run_market()
        self.assertEqual(checks["SRC003"].result_status, "WARNING")
        self.assertEqual(
            checks["SRC003"].details["difference_reason_code"],
            "PRICE_REVISION",
        )

    def test_future_candidate_observations_do_not_change_as_of_results(self):
        baseline = self._run_market()
        future = (self.dates[-1] + pd.Timedelta(days=7)).strftime("%Y-%m-%d")
        conn = sqlite3.connect(self.benchmark_db)
        try:
            conn.execute(
                """
                INSERT INTO index_daily(instrument_id,trade_date,close)
                VALUES(?,?,?)
                """,
                ("H00985.CSI::point", future, 999999.0),
            )
            conn.execute(
                """
                INSERT INTO index_daily_raw(
                  instrument_id,source_id,trade_date,close
                ) VALUES(?,?,?,?)
                """,
                ("H00985.CSI::point", "TEST", future, 999999.0),
            )
            conn.commit()
        finally:
            conn.close()
        after = self._run_market()
        self.assertEqual(
            {code: item.result_status for code, item in baseline.items()},
            {code: item.result_status for code, item in after.items()},
        )
        self.assertNotIn(
            future,
            after["SRC001"].details["inputs"][0]["close_mismatch_dates"],
        )

    def test_missing_reference_database_is_not_applicable(self):
        checks = self._run_market(
            Path(self.tmp.name) / "does_not_exist.db"
        )
        self.assertTrue(
            all(item.result_status == "NOT_APPLICABLE" for item in checks.values())
        )
        self.assertEqual(
            checks["SRC001"].details["comparison_type"],
            "REFERENCE_COMPARISON",
        )

    def _factor_count(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM factor_return_series"
            ).fetchone()[0]
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
