import unittest

import numpy as np
import pandas as pd

from portfolio_system.analytics import (
    inverse_volatility_weights,
    risk_parity_weights,
    series_metrics,
)
from portfolio_system.integrate import (
    normalize_date,
    normalize_name,
    normalize_strategy,
)


class NormalizationTests(unittest.TestCase):
    def test_normalize_name_strips_legal_suffix_and_spacing(self):
        left = normalize_name("  测试 精选一号私募证券投资基金 ")
        right = normalize_name("测试精选一号")
        self.assertEqual(left, right)

    def test_normalize_date(self):
        self.assertEqual(normalize_date("20261204"), "2026-12-04")
        self.assertEqual(normalize_date("2026/1/2"), "2026-01-02")

    def test_strategy_mapping(self):
        self.assertEqual(normalize_strategy("股票策略", "量化多头")[0], "量化股多")
        self.assertEqual(normalize_strategy("期货衍生品策略", "量化CTA")[0], "CTA")
        self.assertEqual(normalize_strategy("多资产策略", "宏观策略")[0], "宏观策略")
        self.assertEqual(normalize_strategy("组合基金", "FOF")[0], "组合基金")


class AnalyticsTests(unittest.TestCase):
    def make_series(self):
        index = pd.date_range("2020-01-03", periods=260, freq="W-FRI")
        rng = np.random.default_rng(7)
        weekly = rng.normal(0.002, 0.005, len(index))
        values = np.cumprod(1 + weekly)
        return pd.Series(values, index=index)

    def test_series_metrics(self):
        series = self.make_series()
        result = series_metrics(series)
        self.assertIsNotNone(result)
        self.assertGreater(result["annual_return"], 0)
        self.assertGreater(result["sharpe"], 0)
        self.assertLessEqual(result["max_drawdown"], 0)
        self.assertGreater(result["positive_rate"], 0.5)

    def test_weight_schemes(self):
        index = pd.date_range("2020-01-03", periods=200, freq="W-FRI")
        rng = np.random.default_rng(42)
        returns = pd.DataFrame(
            rng.normal([0.001, 0.002, 0.003], [0.01, 0.02, 0.04], size=(200, 3)),
            index=index,
            columns=["A", "B", "C"],
        )
        inverse = inverse_volatility_weights(returns)
        parity = risk_parity_weights(returns)
        self.assertAlmostEqual(float(inverse.sum()), 1.0, places=8)
        self.assertAlmostEqual(float(parity.sum()), 1.0, places=8)
        self.assertTrue(np.all(inverse >= 0))
        self.assertTrue(np.all(parity >= 0))


if __name__ == "__main__":
    unittest.main()

