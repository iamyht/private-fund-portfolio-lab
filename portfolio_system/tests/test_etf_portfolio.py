import unittest

import numpy as np
import pandas as pd

from portfolio_system.etf_portfolio import (
    _daily_weights,
    _weighted_metrics,
    _search_items,
    normalize_search_parameters,
)


def _item(global_id, asset, tracking, issuer):
    return {
        "global_id": global_id,
        "fund_code": global_id.split(":")[-1],
        "display_name": global_id,
        "underlying_asset": asset,
        "volatility_layer": "mid",
        "tracking_index_id": tracking,
        "tracking_index_name": tracking,
        "issuer": issuer,
        "fund_family": issuer,
        "metrics": {"management_fee": 0.005, "custody_fee": 0.001},
    }


class ETFEqualWeightSearchTests(unittest.TestCase):
    def test_equal_weight_search_finds_diversified_subset(self):
        index = pd.bdate_range("2024-01-02", periods=320)
        rng = np.random.default_rng(7)
        returns = pd.DataFrame(
            {
                "OF:A": rng.normal(0.0020, 0.008, len(index)),
                "OF:B": rng.normal(0.0015, 0.006, len(index)),
                "OF:C": rng.normal(0.0010, 0.003, len(index)),
            },
            index=index,
        )
        items = [
            _item("OF:A", "equity", "TRK:A", "甲基金"),
            _item("OF:B", "overseas", "TRK:B", "乙基金"),
            _item("OF:C", "bond", "TRK:C", "丙基金"),
        ]
        params = normalize_search_parameters(
            {
                "target_return": 0.01,
                "target_max_drawdown": 0.50,
                "target_volatility": 0.50,
                "min_products": 2,
                "max_products": 3,
                "min_observations": 252,
                "min_underlying_assets": 2,
                "search_mode": "exhaustive",
            }
        )
        solutions, _, method = _search_items(items, returns, params)
        self.assertTrue(solutions)
        self.assertGreater(method["evaluated"], 0)
        first = solutions[0]
        self.assertTrue(first["feasible"])
        self.assertAlmostEqual(
            sum(product["weight"] for product in first["products"]),
            1.0,
        )
        self.assertGreaterEqual(
            len({product["underlying_asset"] for product in first["products"]}),
            2,
        )

    def test_tracking_index_constraint_rejects_duplicates(self):
        index = pd.bdate_range("2024-01-02", periods=300)
        returns = pd.DataFrame(
            {
                "OF:A": np.repeat(0.0004, len(index)),
                "OF:B": np.repeat(0.0003, len(index)),
            },
            index=index,
        )
        items = [
            _item("OF:A", "equity", "SAME", "甲基金"),
            _item("OF:B", "overseas", "SAME", "乙基金"),
        ]
        params = normalize_search_parameters(
            {
                "target_return": 0.0,
                "target_max_drawdown": 0.50,
                "target_volatility": 0.50,
                "min_products": 2,
                "max_products": 2,
                "min_observations": 252,
                "min_underlying_assets": 2,
                "max_per_tracking_index": 1,
                "search_mode": "exhaustive",
            }
        )
        solutions, conflicts, _ = _search_items(items, returns, params)
        self.assertFalse(solutions)
        self.assertTrue(
            any("同一跟踪指数" in value for value in conflicts[0]["violations"])
        )

    def test_risk_budget_weights_satisfy_asset_and_weight_caps(self):
        index = pd.bdate_range("2023-01-02", periods=520)
        rng = np.random.default_rng(11)
        returns = pd.DataFrame(
            {
                "A": rng.normal(0.0005, 0.012, len(index)),
                "B": rng.normal(0.0003, 0.006, len(index)),
                "C": rng.normal(0.0001, 0.002, len(index)),
            },
            index=index,
        )
        weights = _daily_weights(
            returns,
            ["equity", "equity", "bond"],
            "risk_parity",
            max_weight=0.60,
            max_asset_weight=0.70,
        )
        self.assertAlmostEqual(float(weights.sum()), 1.0, places=8)
        self.assertLessEqual(float(weights.max()), 0.60 + 1e-8)
        self.assertLessEqual(float(weights[:2].sum()), 0.70 + 1e-8)

    def test_weighted_metrics_use_net_portfolio_path(self):
        index = pd.bdate_range("2024-01-02", periods=300)
        returns = pd.DataFrame(
            {
                "A": np.repeat(0.001, len(index)),
                "B": np.repeat(0.0005, len(index)),
            },
            index=index,
        )
        metrics = _weighted_metrics(returns, np.array([0.5, 0.5]))
        self.assertGreater(metrics["cagr"], 0)
        self.assertEqual(metrics["max_drawdown"], 0.0)


if __name__ == "__main__":
    unittest.main()
