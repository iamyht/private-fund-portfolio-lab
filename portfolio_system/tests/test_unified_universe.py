import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from portfolio_system import analytics
from portfolio_system.migrations import CURRENT_SCHEMA_VERSION, ensure_schema
from portfolio_system.unified_universe import (
    PUBLIC,
    global_id_for,
    instrument_detail,
    load_weekly_returns,
    query_instruments,
    refresh_unified_universe,
    universe_stats,
)


class UnifiedUniverseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.private_db = self.root / "private.db"
        self.public_db = self.root / "public.db"
        self._build_private()
        self._build_public()

    def tearDown(self):
        self.tmp.cleanup()

    def _build_private(self):
        conn = sqlite3.connect(self.private_db)
        conn.executescript(
            """
            CREATE TABLE products(
              canonical_id TEXT PRIMARY KEY,
              display_name TEXT,
              full_name TEXT,
              strategy TEXT,
              strategy_l1 TEXT,
              strategy_l2 TEXT,
              company TEXT,
              manager TEXT,
              inception_date TEXT,
              status TEXT,
              is_sale TEXT,
              reg_number TEXT,
              sources TEXT,
              source_count INTEGER,
              primary_source TEXT,
              primary_source_id TEXT,
              primary_quality TEXT,
              nav_count INTEGER,
              first_date TEXT,
              last_date TEXT
            );
            CREATE TABLE nav_history(
              source TEXT,
              source_id TEXT,
              nav_date TEXT,
              unit_nav REAL,
              acc_nav REAL,
              adj_nav REAL,
              quality TEXT,
              PRIMARY KEY(source,source_id,nav_date)
            );
            """
        )
        conn.executescript(analytics.METRICS_SCHEMA)
        ensure_schema(conn)
        dates = pd.date_range("2021-01-08", "2026-11-27", freq="W-FRI")
        for index, strategy in enumerate(("主观股多", "CTA"), 1):
            canonical = f"PF{index:06d}"
            values = np.cumprod(
                1
                + np.tile(
                    [0.001 + index * 0.0001, -0.0004, 0.0008],
                    len(dates) // 3 + 1,
                )[: len(dates)]
            )
            conn.execute(
                "INSERT INTO products VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    canonical,
                    f"私募{strategy}{index}",
                    f"私募{strategy}{index}私募证券投资基金",
                    strategy,
                    "20",
                    strategy,
                    f"公司{index}",
                    f"经理{index}",
                    "2021-01-08",
                    "运行中",
                    None,
                    None,
                    "test",
                    1,
                    "test",
                    str(index),
                    "adjusted",
                    len(dates),
                    dates[0].strftime("%Y-%m-%d"),
                    dates[-1].strftime("%Y-%m-%d"),
                ),
            )
            conn.executemany(
                "INSERT INTO nav_history VALUES(?,?,?,?,?,?,?)",
                [
                    (
                        "test",
                        str(index),
                        date.strftime("%Y-%m-%d"),
                        float(value),
                        float(value),
                        float(value),
                        "adjusted",
                    )
                    for date, value in zip(dates, values)
                ],
            )
            conn.execute(
                """
                INSERT INTO product_metrics(
                  canonical_id,display_name,strategy,company,manager,
                  primary_source,primary_quality,nav_count,weekly_obs,
                  analysis_obs,start_date,end_date,years,annual_return,
                  annual_vol,sharpe,max_drawdown,es95_loss,skew,
                  excess_kurtosis,smoothing_flag,concentration_flag,
                  data_quality_grade,metric_version
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    canonical,
                    f"私募{strategy}{index}",
                    strategy,
                    f"公司{index}",
                    f"经理{index}",
                    "test",
                    "adjusted",
                    len(dates),
                    len(dates) - 1,
                    len(dates) - 1,
                    dates[0].strftime("%Y-%m-%d"),
                    dates[-1].strftime("%Y-%m-%d"),
                    5.9,
                    0.05,
                    0.08,
                    0.6,
                    -0.10,
                    0.02,
                    -0.2,
                    2.0,
                    0,
                    0,
                    "A",
                    analytics.METRIC_VERSION,
                ),
            )
        conn.commit()
        conn.close()

    def _build_public(self):
        conn = sqlite3.connect(self.public_db)
        conn.executescript(
            """
            CREATE TABLE fund(
              fund_code TEXT PRIMARY KEY,
              fund_name TEXT,
              manager TEXT,
              fund_company TEXT,
              inception_date TEXT,
              fund_type TEXT,
              strategy_type TEXT,
              benchmark TEXT,
              status TEXT,
              aum_billion REAL
            );
            CREATE TABLE fund_nav(
              fund_id TEXT,
              date TEXT,
              nav REAL,
              acc_nav REAL,
              adj_nav REAL,
              PRIMARY KEY(fund_id,date)
            );
            """
        )
        dates = pd.bdate_range("2021-01-01", "2026-11-30")
        for index, fund_type in enumerate(("股票型", "债券型"), 1):
            code = f"{index:06d}"
            conn.execute(
                "INSERT INTO fund VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    code,
                    f"公募{fund_type}{index}",
                    f"公募经理{index}",
                    f"公募公司{index}",
                    "2021-01-01",
                    fund_type,
                    fund_type,
                    "测试基准",
                    "active",
                    1.0,
                ),
            )
            values = np.cumprod(
                1
                + np.tile(
                    [0.0002, -0.0001, 0.0003],
                    len(dates) // 3 + 1,
                )[: len(dates)]
                + index * 0.00002
            )
            conn.executemany(
                "INSERT INTO fund_nav VALUES(?,?,?,?,?)",
                [
                    (
                        code,
                        date.strftime("%Y-%m-%d"),
                        float(value),
                        float(value),
                        float(value),
                    )
                    for date, value in zip(dates, values)
                ],
            )
        conn.commit()
        conn.close()

    def test_refresh_query_detail_and_mixed_returns(self):
        result = refresh_unified_universe(
            private_db=self.private_db,
            public_db=self.public_db,
            include_public_metrics=True,
            hash_sources=False,
        )
        self.assertEqual(result["schema_version"], CURRENT_SCHEMA_VERSION)
        self.assertEqual(result["private"]["catalog_rows"], 2)
        self.assertEqual(result["public"]["catalog_rows"], 2)
        self.assertEqual(result["public"]["metric_rows"], 2)
        stats = universe_stats(self.private_db)
        self.assertEqual(stats["classes"][PUBLIC]["catalog"], 2)
        rows = query_instruments(
            {"universe": ["all"], "size": ["50"], "sort": ["sharpe"]},
            self.private_db,
        )
        self.assertEqual(rows["total"], 4)
        self.assertEqual(
            {row["asset_class"] for row in rows["rows"]},
            {"public", "private"},
        )
        public_id = global_id_for(PUBLIC, "000001")
        detail = instrument_detail(public_id, self.private_db)
        self.assertEqual(detail["product"]["asset_class"], PUBLIC)
        self.assertGreater(detail["summary"]["annual_vol"], 0)
        returns = load_weekly_returns(
            ["PF000001", "PF000002", public_id],
            self.private_db,
        )
        self.assertEqual(set(returns.columns), {"PF000001", "PF000002", public_id})
        self.assertGreaterEqual(len(returns.dropna()), 104)

    def test_universe_filter_and_missing_detail(self):
        refresh_unified_universe(
            private_db=self.private_db,
            public_db=self.public_db,
            include_public_metrics=True,
            hash_sources=False,
        )
        public_rows = query_instruments(
            {"universe": ["public"], "size": ["50"]},
            self.private_db,
        )
        private_rows = query_instruments(
            {"universe": ["private"], "size": ["50"]},
            self.private_db,
        )
        self.assertEqual(public_rows["total"], 2)
        self.assertEqual(private_rows["total"], 2)
        with self.assertRaises(ValueError):
            query_instruments(
                {"universe": ["invalid"]},
                self.private_db,
            )
        with self.assertRaises(KeyError):
            instrument_detail("OF:999999", self.private_db)


if __name__ == "__main__":
    unittest.main()
