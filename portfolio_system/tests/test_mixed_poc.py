import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from portfolio_system.analytics import MetricConfig, series_metrics
from portfolio_system.mixed_poc import (
    PUBLIC,
    MixedLimits,
    allocate_strata,
    fund_family_key,
    global_id,
    normalize_to_weekly,
    run_poc,
    validate_mixed_weights,
)


class MixedPocUnitTests(unittest.TestCase):
    def test_domain_prefixed_ids_do_not_collide(self):
        self.assertEqual(global_id(PUBLIC, "000001"), "OF:000001")
        self.assertEqual(global_id("private", "000001"), "PF:000001")
        self.assertNotEqual(
            global_id(PUBLIC, "000001"),
            global_id("private", "000001"),
        )

    def test_family_key_removes_share_class_only(self):
        self.assertEqual(
            fund_family_key("测试中证500指数A类份额"),
            "测试中证500指数",
        )
        self.assertEqual(
            fund_family_key("测试稳健私募证券投资基金C"),
            "测试稳健",
        )
        self.assertEqual(fund_family_key("测试500增强"), "测试500增强")

    def test_allocate_strata_is_deterministic_and_exact(self):
        quotas = allocate_strata({"A": 100, "B": 20, "C": 5}, 20)
        self.assertEqual(sum(quotas.values()), 20)
        self.assertEqual(quotas, allocate_strata({"A": 100, "B": 20, "C": 5}, 20))
        self.assertTrue(all(value >= 1 for value in quotas.values()))
        self.assertLessEqual(quotas["A"], 100)

    def test_weekly_conversion_does_not_zero_fill_gaps(self):
        index = pd.to_datetime(
            ["2026-01-02", "2026-01-03", "2026-01-16", "2026-01-30"]
        )
        series = pd.Series([1.0, 1.01, 1.02, 1.03], index=index)
        nav, returns = normalize_to_weekly(series, MetricConfig())
        self.assertEqual(len(nav), 4)
        self.assertNotIn(pd.Timestamp("2026-01-23"), returns.index)
        self.assertEqual(len(returns), 3)
        self.assertAlmostEqual(float(returns.iloc[0]), 0.01)

    def test_mixed_constraints_accept_valid_and_reject_breach(self):
        limits = MixedLimits(
            public_min=0.3,
            public_max=0.7,
            single_max=0.40,
            family_max=0.5,
            manager_max=0.6,
        )
        weights = np.array([0.2, 0.2, 0.2, 0.4])
        classes = [PUBLIC, PUBLIC, "private", "private"]
        families = ["A", "B", "C", "D"]
        managers = ["甲", "乙", "丙", "丁"]
        result = validate_mixed_weights(
            weights,
            classes,
            families,
            managers,
            limits,
        )
        self.assertAlmostEqual(result["public_weight"], 0.4)
        with self.assertRaises(ValueError):
            validate_mixed_weights(
                np.array([0.4, 0.4, 0.1, 0.1]),
                classes,
                families,
                managers,
                limits,
            )


class MixedPocIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.public_db = self.root / "public.db"
        self.private_db = self.root / "private.db"
        self.out_db = self.root / "out.db"
        self.report = self.root / "report.md"
        self.summary = self.root / "summary.json"
        self._build_public_db()
        self._build_private_db()

    def tearDown(self):
        self.tmp.cleanup()

    def _build_public_db(self):
        dates = pd.bdate_range("2021-01-01", "2026-11-30")
        conn = sqlite3.connect(self.public_db)
        conn.executescript(
            """
            CREATE TABLE fund(
              fund_id TEXT PRIMARY KEY,
              fund_code TEXT UNIQUE NOT NULL,
              fund_name TEXT NOT NULL,
              manager TEXT,
              fund_company TEXT,
              inception_date DATE,
              fund_type TEXT,
              strategy_type TEXT,
              benchmark TEXT,
              status TEXT,
              aum_billion REAL
            );
            CREATE TABLE fund_nav(
              fund_id TEXT NOT NULL,
              date DATE NOT NULL,
              nav REAL,
              acc_nav REAL,
              adj_nav REAL,
              PRIMARY KEY(fund_id,date)
            );
            """
        )
        for i, fund_type in enumerate(("股票型", "债券型", "指数型-股票"), 1):
            code = f"{i:06d}"
            conn.execute(
                """
                INSERT INTO fund VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    code,
                    code,
                    f"公募测试{fund_type}{i}",
                    f"经理{i}",
                    f"公司{i}",
                    "2021-01-01",
                    fund_type,
                    fund_type,
                    "测试基准",
                    "active",
                    1.0,
                ),
            )
            values = np.cumprod(
                1 + np.tile([0.0003, -0.0001, 0.0002], len(dates) // 3 + 1)[
                    : len(dates)
                ]
                + i * 0.00001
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

    def _build_private_db(self):
        dates = pd.date_range(
            "2021-01-08",
            "2026-11-27",
            freq="W-FRI",
        )
        conn = sqlite3.connect(self.private_db)
        conn.executescript(
            """
            CREATE TABLE products(
              canonical_id TEXT PRIMARY KEY,
              display_name TEXT,
              strategy TEXT,
              company TEXT,
              manager TEXT,
              primary_source TEXT,
              primary_source_id TEXT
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
            CREATE TABLE product_metrics(
              canonical_id TEXT PRIMARY KEY,
              display_name TEXT,
              strategy TEXT,
              company TEXT,
              manager TEXT,
              primary_source TEXT,
              primary_quality TEXT,
              nav_count INTEGER,
              analysis_obs INTEGER,
              start_date TEXT,
              end_date TEXT,
              years REAL,
              annual_return REAL,
              annual_vol REAL,
              max_drawdown REAL,
              es95_loss REAL,
              frequency_class TEXT,
              data_quality_grade TEXT,
              smoothing_flag INTEGER
            );
            """
        )
        config = MetricConfig()
        for i, strategy in enumerate(("主观股多", "CTA", "纯债"), 1):
            canonical = f"PF{i:06d}"
            values = np.cumprod(
                1 + np.tile([0.0015, -0.0005, 0.0010, 0.0002], len(dates) // 4 + 1)[
                    : len(dates)
                ]
                + i * 0.00005
            )
            series = pd.Series(values, index=dates)
            metrics = series_metrics(series, config=config)
            conn.execute(
                "INSERT INTO products VALUES(?,?,?,?,?,?,?)",
                (
                    canonical,
                    f"私募测试{strategy}{i}",
                    strategy,
                    f"私募公司{i}",
                    f"私募经理{i}",
                    "test",
                    str(i),
                ),
            )
            conn.executemany(
                "INSERT INTO nav_history VALUES(?,?,?,?,?,?,?)",
                [
                    (
                        "test",
                        str(i),
                        date.strftime("%Y-%m-%d"),
                        float(value),
                        float(value),
                        float(value),
                        "adjusted",
                    )
                    for date, value in series.items()
                ],
            )
            conn.execute(
                """
                INSERT INTO product_metrics VALUES(
                  ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                )
                """,
                (
                    canonical,
                    f"私募测试{strategy}{i}",
                    strategy,
                    f"私募公司{i}",
                    f"私募经理{i}",
                    "test",
                    "test_adjusted",
                    len(series),
                    metrics["analysis_obs"],
                    metrics["start_date"],
                    metrics["end_date"],
                    metrics["years"],
                    metrics["annual_return"],
                    metrics["annual_vol"],
                    metrics["max_drawdown"],
                    metrics["es95_loss"],
                    metrics["frequency_class"],
                    "A",
                    0,
                ),
            )
        conn.commit()
        conn.close()

    def test_end_to_end_outputs_pass_and_are_stored(self):
        limits = MixedLimits(
            public_min=0.2,
            public_max=0.8,
            single_max=0.4,
            family_max=1.0,
            manager_max=1.0,
        )
        result = run_poc(
            public_db=self.public_db,
            private_db=self.private_db,
            out_db=self.out_db,
            report_path=self.report,
            summary_path=self.summary,
            public_count=3,
            private_count=3,
            public_target=0.5,
            limits=limits,
        )
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["selected"], {"public": 3, "private": 3})
        self.assertGreaterEqual(result["common_weeks"], 104)
        self.assertTrue(self.out_db.exists())
        self.assertTrue(self.report.exists())
        self.assertTrue(self.summary.exists())
        conn = sqlite3.connect(self.out_db)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM poc_instruments"
                ).fetchone()[0],
                6,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM poc_validation WHERE status='fail'"
                ).fetchone()[0],
                0,
            )
            total = conn.execute(
                "SELECT SUM(weight) FROM poc_portfolio_weights"
            ).fetchone()[0]
            self.assertAlmostEqual(total, 1.0, places=12)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
