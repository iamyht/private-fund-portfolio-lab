import sqlite3
import tempfile
import unittest
from pathlib import Path

from portfolio_system.market_data_engine import (
    CoreSeries,
    import_market_series,
    market_summary,
    refresh_independent_market_regimes,
)
from portfolio_system.migrations import ensure_schema
import pandas as pd
from portfolio_system.analytics import _pair_matrices


class MarketDataEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.source = root / "source.db"
        self.target = root / "target.db"
        source = sqlite3.connect(self.source)
        source.executescript(
            """
            CREATE TABLE series(
              series_id TEXT PRIMARY KEY,
              source TEXT,code TEXT,name TEXT,list_no TEXT,asset_class TEXT,
              return_type TEXT,currency TEXT,weighting TEXT,publish_date TEXT,
              base_date TEXT,first_available_date TEXT,backtest_start_date TEXT,
              eligible_for_optimizer INTEGER,comparable_to_standard_tr INTEGER,
              status TEXT,semantic_verified_by TEXT,quality_flag TEXT,
              origin_file TEXT,notes TEXT
            );
            CREATE TABLE index_daily(
              series_id TEXT,source TEXT,code TEXT,date TEXT,
              open REAL,high REAL,low REAL,close REAL,prev_close REAL,
              pct_change REAL,volume REAL,turnover REAL,turnover_rate REAL,
              avg_price REAL
            );
            """
        )
        source.execute(
            "INSERT INTO series VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "SRC::A", "SRC", "A", "测试指数A", "", "股票-A股宽基",
                "TR", "CNY", "", None, None, "2020-01-01", None,
                1, 1, "ACTIVE", None, None, None, "",
            ),
        )
        source.executemany(
            "INSERT INTO index_daily(series_id,date,close) VALUES(?,?,?)",
            [
                ("SRC::A", "2020-01-01", 100.0),
                ("SRC::A", "2020-01-02", 110.0),
                ("SRC::A", "2020-01-03", 99.0),
            ],
        )
        source.commit()
        source.close()

        target = sqlite3.connect(self.target)
        target.execute("CREATE TABLE product_metrics(canonical_id TEXT PRIMARY KEY)")
        target.commit()
        target.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_import_is_idempotent_and_derives_returns(self):
        config = [CoreSeries("SRC::A", "large_cap")]
        first = import_market_series(self.source, self.target, config)
        second = import_market_series(self.source, self.target, config)
        self.assertEqual(first["total_rows"], 3)
        self.assertEqual(second["total_rows"], 3)

        conn = sqlite3.connect(self.target)
        rows = conn.execute(
            """
            SELECT trade_date,return_value,close_value
            FROM market_series ORDER BY trade_date
            """
        ).fetchall()
        conn.close()
        self.assertEqual(len(rows), 3)
        self.assertIsNone(rows[0][1])
        self.assertAlmostEqual(rows[1][1], 0.10)
        self.assertAlmostEqual(rows[2][1], -0.10)

        summary = market_summary(self.target)
        self.assertEqual(summary["series_count"], 1)
        self.assertEqual(summary["series"][0]["rows"], 3)
        self.assertEqual(summary["series"][0]["market_role"], "large_cap")

    def test_missing_source_series_is_recorded(self):
        result = import_market_series(
            self.source,
            self.target,
            [CoreSeries("MISSING", "mid_cap")],
        )
        self.assertEqual(result["series"][0]["status"], "missing")
        conn = sqlite3.connect(self.target)
        status = conn.execute(
            "SELECT status FROM market_import_runs ORDER BY run_id DESC LIMIT 1"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(status, "missing")

    def test_independent_regime_uses_trailing_history(self):
        conn = sqlite3.connect(self.target)
        ensure_schema(conn)
        dates = pd.date_range("2020-01-03", periods=120, freq="W-FRI")
        closes = []
        value = 100.0
        for index in range(len(dates)):
            value *= 1.01 if index % 5 == 0 else 1.001
            closes.append((dates[index].strftime("%Y-%m-%d"), value))
        conn.executemany(
            """
            INSERT INTO market_series(
              series_id,trade_date,return_value,close_value,source,
              frequency,metadata_json
            ) VALUES('WIND::H00985.CSI',?,NULL,?,'TEST','daily','{}')
            """,
            closes,
        )
        conn.commit()
        result = refresh_independent_market_regimes(conn)
        self.assertEqual(result["status"], "success")
        self.assertGreater(result["rows"], 0)
        regimes = conn.execute(
            """
            SELECT regime,is_proxy,details_json
            FROM market_regimes
            WHERE method='independent_all_share_trailing_104w_q20'
            ORDER BY trade_date
            """
        ).fetchall()
        conn.close()
        self.assertTrue(regimes)
        self.assertTrue(all(row[1] == 0 for row in regimes))

    def test_pair_matrices_separate_market_stress_from_proxy(self):
        index = pd.date_range("2020-01-03", periods=30, freq="W-FRI")
        returns = pd.DataFrame(
            {
                "A": [0.01 if i % 3 else -0.02 for i in range(30)],
                "B": [0.008 if i % 4 else -0.015 for i in range(30)],
            },
            index=index,
        )
        proxy = pd.DataFrame({
            "trade_date": index.strftime("%Y-%m-%d"),
            "regime": ["normal"] * 30,
        })
        stress_dates = set(index[:8].strftime("%Y-%m-%d"))
        matrices = _pair_matrices(returns, proxy, stress_dates)
        self.assertIn("market_stress", matrices)
        self.assertAlmostEqual(
            matrices["market_stress"].loc["A", "A"],
            1.0,
        )
        self.assertTrue(
            pd.isna(matrices["crisis_proxy"].loc["A", "B"])
            or abs(matrices["crisis_proxy"].loc["A", "B"]) <= 1
        )


if __name__ == "__main__":
    unittest.main()
