import sqlite3
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from portfolio_system.factor_return_validation import (
    run_return_validation_checks,
)
from portfolio_system.factor_series import build_core_factor_series
from portfolio_system.tests.test_factor_series import (
    create_database,
    insert_market_data,
)


FACTOR_CODES = ("MARKET", "BOND", "SIZE", "MICROCAP", "LOW_VOL")


def by_code(results):
    return {item.check_code: item for item in results}


class FactorReturnValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "validation.db"
        create_database(self.db)
        self.dates = list(
            pd.date_range("2021-06-04", periods=80, freq="W-FRI")
        )
        conn = sqlite3.connect(self.db)
        insert_market_data(conn, self.dates, self.dates)
        conn.close()
        build_core_factor_series(db=self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _rows_and_catalog(self, factor_code):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            rows = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT observation_date,period_start,period_end,
                           available_at,return_value,return_type,frequency,
                           source,source_series_id
                    FROM factor_return_series
                    WHERE factor_code=? AND is_primary=1
                    ORDER BY rowid
                    """,
                    (factor_code,),
                )
            ]
            factor_row = dict(
                conn.execute(
                    "SELECT * FROM factor_catalog WHERE factor_code=?",
                    (factor_code,),
                ).fetchone()
            )
        except Exception:
            conn.close()
            raise
        return conn, rows, factor_row

    def test_independent_recomputation_passes_all_five(self):
        for factor_code in FACTOR_CODES:
            conn, rows, factor_row = self._rows_and_catalog(factor_code)
            try:
                checks = by_code(
                    run_return_validation_checks(
                        conn,
                        factor_code,
                        rows,
                        factor_row,
                        pd.Timestamp("2026-12-17"),
                    )
                )
            finally:
                conn.close()
            self.assertEqual(
                {code: item.result_status for code, item in checks.items()},
                {"VAL001": "PASS", "VAL002": "PASS", "VAL003": "PASS"},
                factor_code,
            )

    def test_mutated_return_value_fails_val001(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                """
                UPDATE factor_return_series
                SET return_value=return_value+0.123
                WHERE rowid=(
                  SELECT MIN(rowid) FROM factor_return_series
                  WHERE factor_code='MARKET' AND is_primary=1
                )
                """
            )
            conn.commit()
        finally:
            conn.close()
        conn, rows, factor_row = self._rows_and_catalog("MARKET")
        try:
            checks = by_code(
                run_return_validation_checks(
                    conn,
                    "MARKET",
                    rows,
                    factor_row,
                    pd.Timestamp("2026-12-17"),
                )
            )
        finally:
            conn.close()
        self.assertEqual(checks["VAL001"].result_status, "FAIL")
        self.assertEqual(checks["VAL001"].affected_count, 1)
        self.assertEqual(checks["VAL003"].result_status, "PASS")

    def test_price_index_instead_of_total_return_fails_basis_check(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                """
                UPDATE market_series_catalog SET return_type='PR'
                WHERE series_id='WIND::H00985.CSI'
                """
            )
            conn.commit()
        finally:
            conn.close()
        conn, rows, factor_row = self._rows_and_catalog("MARKET")
        try:
            checks = by_code(
                run_return_validation_checks(
                    conn,
                    "MARKET",
                    rows,
                    factor_row,
                    pd.Timestamp("2026-12-17"),
                )
            )
        finally:
            conn.close()
        self.assertEqual(checks["VAL002"].result_status, "FAIL")
        self.assertTrue(
            any(
                item.get("issue") == "input_return_basis_mismatch"
                for item in checks["VAL002"].details["failures"]
            )
        )

    def test_missing_raw_input_makes_recomputation_unverifiable(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "DELETE FROM market_series WHERE series_id='WIND::H00985.CSI'"
            )
            conn.commit()
        finally:
            conn.close()
        conn, rows, factor_row = self._rows_and_catalog("MARKET")
        try:
            checks = by_code(
                run_return_validation_checks(
                    conn,
                    "MARKET",
                    rows,
                    factor_row,
                    pd.Timestamp("2026-12-17"),
                )
            )
        finally:
            conn.close()
        self.assertEqual(checks["VAL001"].result_status, "NOT_APPLICABLE")
        self.assertEqual(checks["VAL003"].result_status, "WARNING")
        self.assertEqual(checks["VAL003"].affected_count, len(rows))

    def test_no_rows_returns_not_applicable(self):
        conn, rows, factor_row = self._rows_and_catalog("MARKET")
        try:
            checks = by_code(
                run_return_validation_checks(
                    conn,
                    "MARKET",
                    [],
                    factor_row,
                    pd.Timestamp("2026-12-17"),
                )
            )
        finally:
            conn.close()
        self.assertTrue(
            all(item.result_status == "NOT_APPLICABLE" for item in checks.values())
        )

    def test_recomputation_modules_do_not_import_factor_builder(self):
        root = Path(__file__).resolve().parents[1]
        for filename in (
            "factor_return_validation.py",
            "factor_reconstruction.py",
        ):
            text = (root / filename).read_text(encoding="utf-8")
            self.assertNotIn("from .factor_series", text, filename)
            self.assertNotIn("import factor_series", text, filename)


if __name__ == "__main__":
    unittest.main()
