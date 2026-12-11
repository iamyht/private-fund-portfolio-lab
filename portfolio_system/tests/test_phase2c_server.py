import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from portfolio_system import server


class Phase2CFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "metrics.db"
        conn = sqlite3.connect(self.db)
        conn.executescript(
            """
            CREATE TABLE products(
              canonical_id TEXT PRIMARY KEY,
              source_count INTEGER
            );
            CREATE TABLE product_metrics(
              canonical_id TEXT PRIMARY KEY,
              display_name TEXT,
              strategy TEXT,
              company TEXT,
              manager TEXT,
              primary_source TEXT,
              years REAL,
              weekly_obs INTEGER,
              analysis_obs INTEGER,
              sharpe REAL,
              annual_vol REAL,
              annual_return REAL,
              max_drawdown REAL,
              autocorr1 REAL,
              smoothing_flag INTEGER,
              data_quality_grade TEXT,
              concentration_flag INTEGER,
              cagr_ex_best_1 REAL,
              best_1w_share REAL,
              skew REAL,
              excess_kurtosis REAL
            );
            """
        )
        rows = [
            ("A1", "优质甲", "股票策略", "甲基金", "", "ppw",
             4.0, 208, 208, 1.2, 0.10, 0.14, -0.08, 0.05, 0, "A", 0, 0.10, 0.10, 0.1, 2.0),
            ("B1", "基本乙", "CTA", "乙基金", "", "ppw",
             4.0, 208, 208, 1.0, 0.12, 0.12, -0.09, 0.08, 0, "B", 0, 0.07, 0.20, -0.8, 7.0),
            ("C1", "谨慎丙", "债券策略", "丙基金", "", "ppw",
             4.0, 208, 208, 1.1, 0.08, 0.10, -0.05, 0.31, 1, "C", 0, 0.04, 0.40, 0.4, 1.0),
            ("D1", "不足丁", "多资产策略", "丁基金", "", "ppw",
             0.5, 20, 20, 0.9, 0.09, 0.08, -0.04, 0.10, 0, "D", 1, -0.02, 0.80, -1.2, 9.0),
        ]
        conn.executemany(
            "INSERT INTO product_metrics VALUES(" + ",".join("?" for _ in range(21)) + ")",
            rows,
        )
        conn.executemany(
            "INSERT INTO products VALUES(?,?)",
            [(row[0], 1) for row in rows],
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _connect(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        return conn

    def test_ab_candidates_exclude_concentration(self):
        params = {
            "grades": ["A,B"],
            "exclude_concentration": ["1"],
            "min_analysis_obs": ["12"],
        }
        with patch.object(server, "connect", self._connect):
            result = server.query_products(params)
        self.assertEqual(result["total"], 2)
        self.assertEqual(
            {row["data_quality_grade"] for row in result["rows"]},
            {"A", "B"},
        )
        self.assertTrue(
            all(row["concentration_flag"] == 0 for row in result["rows"])
        )

    def test_cd_cautious_pool(self):
        params = {"grades": ["C,D"]}
        with patch.object(server, "connect", self._connect):
            result = server.query_products(params)
        self.assertEqual(result["total"], 2)
        self.assertEqual(
            {row["data_quality_grade"] for row in result["rows"]},
            {"C", "D"},
        )

    def test_skew_kurtosis_filters_and_flags(self):
        params = {
            "min_skew": ["-0.5"],
            "max_kurtosis": ["5"],
            "exclude_negative_skew": ["1"],
            "exclude_fat_tail": ["1"],
        }
        with patch.object(server, "connect", self._connect):
            result = server.query_products(params)
        self.assertEqual(result["total"], 2)
        self.assertEqual(
            {row["canonical_id"] for row in result["rows"]},
            {"A1", "C1"},
        )


if __name__ == "__main__":
    unittest.main()
