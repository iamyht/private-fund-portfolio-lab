import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from portfolio_system import analytics
from portfolio_system.analytics import _return_contributions
from portfolio_system.migrations import ensure_schema
from portfolio_system.walk_forward import run_walk_forward


class StrictOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "test.db"
        conn = sqlite3.connect(self.db)
        conn.executescript(analytics.METRICS_SCHEMA)
        ensure_schema(conn)
        conn.executemany(
            """
            INSERT INTO product_metrics(
              canonical_id,display_name,strategy,manager,primary_source,
              annual_vol,metric_version
            ) VALUES(?,?,?,?,?,?,?)
            """,
            [
                ("A", "A", "股票策略", "经理甲", "src1", 0.10, "1.5.0"),
                ("B", "B", "股票策略", "经理乙", "src1", 0.12, "1.5.0"),
                ("C", "C", "CTA", "经理丙", "src2", 0.15, "1.5.0"),
            ],
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _connect(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        return conn

    def _returns(self, count=220, equal=False):
        rng = np.random.default_rng(7)
        index = pd.date_range("2020-01-03", periods=count, freq="W-FRI")
        if equal:
            values = np.tile(rng.normal(0.002, 0.01, count)[:, None], (1, 3))
        else:
            values = rng.normal(0.002, [0.01, 0.015, 0.02], (count, 3))
        return pd.DataFrame(values, index=index, columns=["A", "B", "C"])

    def test_risk_contributions_sum_to_one_and_concentration_holds(self):
        with patch.object(analytics, "connect", self._connect):
            result = analytics.optimize_portfolio(
                ["A", "B", "C"],
                max_weight=0.6,
                max_strategy_weight=0.6,
                max_manager_weight=0.7,
                max_source_weight=0.7,
                mdd_limit=0.8,
                es95_limit=0.5,
                es99_limit=0.8,
                samples=500,
                returns_frame=self._returns(),
            )
        self.assertTrue(result["feasible"])
        for solution in result["solutions"]:
            self.assertAlmostEqual(solution["risk_contribution_sum"], 1.0, places=8)
            self.assertLessEqual(
                solution["concentration"]["strategy"].get("股票策略", 0),
                0.6 + 1e-8,
            )
        self.assertTrue(result["pareto_front"])

    def test_fully_correlated_portfolio_has_one_effective_risk_bet(self):
        with patch.object(analytics, "connect", self._connect):
            result = analytics.optimize_portfolio(
                ["A", "B", "C"],
                max_weight=0.6,
                max_strategy_weight=1.0,
                max_manager_weight=1.0,
                max_source_weight=1.0,
                mdd_limit=0.8,
                es95_limit=0.5,
                es99_limit=0.8,
                samples=100,
                returns_frame=self._returns(equal=True),
            )
        self.assertAlmostEqual(
            result["solutions"][0]["effective_risk_n"], 1.0, places=8
        )

    def test_portfolio_payload_includes_rebased_holding_curves(self):
        returns = self._returns()
        weights = [0.5, 0.3, 0.2]
        with (
            patch.object(analytics, "connect", self._connect),
            patch.object(
                analytics,
                "primary_weekly_returns",
                return_value=returns,
            ),
        ):
            result = analytics.analyze_portfolio(
                ["A", "B", "C"],
                weights=weights,
                missing_policy="strict",
            )
        self.assertEqual(set(result["holding_curves"]), {"A", "B", "C"})
        self.assertEqual(
            len(result["curve"]),
            len(result["holding_curves"]["A"]["curve"]),
        )
        for index, key in enumerate(("A", "B", "C")):
            holding = result["holding_curves"][key]
            self.assertAlmostEqual(holding["weight"], weights[index])
            self.assertEqual(
                holding["observations"],
                result["observations"],
            )
            self.assertAlmostEqual(
                holding["curve"][0]["wealth"],
                1 + returns[key].iloc[0],
                places=12,
            )
            self.assertAlmostEqual(
                holding["curve"][-1]["wealth"],
                1 + holding["total_return"],
                places=12,
            )
        first_date = result["curve"][0]["date"]
        weighted_first = sum(
            weight
            * next(
                point["wealth"]
                for point in result["holding_curves"][key]["curve"]
                if point["date"] == first_date
            )
            for weight, key in zip(weights, ("A", "B", "C"))
        )
        self.assertAlmostEqual(
            result["curve"][0]["wealth"],
            weighted_first,
            places=12,
        )

    def test_walk_forward_produces_sample_out_folds_and_baselines(self):
        returns = self._returns()
        with patch.object(analytics, "connect", self._connect):
            result = run_walk_forward(
                ["A", "B", "C"],
                train_weeks=156,
                test_weeks=26,
                step_weeks=26,
                embargo_weeks=2,
                mdd_limit=0.8,
                es95_limit=0.5,
                es99_limit=0.8,
                samples=300,
                db=self.db,
                returns_frame=returns,
            )
        self.assertEqual(result["status"], "success")
        self.assertGreaterEqual(result["folds_complete"], 2)
        self.assertIn(result["verdict"], {"pass", "warning", "fail"})
        complete = [f for f in result["folds"] if f["status"] == "complete"]
        self.assertTrue(complete)
        self.assertIn("equal", complete[0]["baselines"])
        self.assertIn("test_metrics", complete[0])

    def test_return_contributions_sum_to_portfolio_arithmetic_return(self):
        returns = self._returns()
        weights = np.array([0.3, 0.3, 0.4])
        stress_dates = set(returns.index[:10].strftime("%Y-%m-%d"))
        result = _return_contributions(returns, weights, stress_dates)
        contribution_sum = sum(
            item["annualized_arithmetic_contribution"]
            for item in result["by_product"].values()
        )
        self.assertAlmostEqual(
            contribution_sum,
            result["portfolio_annual_arithmetic_return"],
            places=10,
        )
        self.assertEqual(result["stress_observations"], 10)


if __name__ == "__main__":
    unittest.main()
