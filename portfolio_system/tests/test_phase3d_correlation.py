import unittest

import numpy as np
import pandas as pd

from portfolio_system.correlation_engine import pairwise_change_diagnostics


class CorrelationChangeTests(unittest.TestCase):
    def test_recent_correlation_increase_is_flagged(self):
        rng = np.random.default_rng(17)
        index = pd.date_range("2022-01-07", periods=120, freq="W-FRI")
        left = rng.normal(0, 0.01, 120)
        noise = rng.normal(0, 0.01, 120)
        right = np.concatenate(
            (
                noise[:60],
                left[60:] * 0.95 + noise[60:] * 0.10,
            )
        )
        returns = pd.DataFrame({"A": left, "B": right}, index=index)
        result = pairwise_change_diagnostics(returns)
        delta = result["delta_52w"].loc["A", "B"]
        self.assertGreater(delta, 0.25)
        self.assertEqual(result["change_flag"].loc["A", "B"], 1)
        self.assertEqual(
            result["change_flag"].loc["A", "B"],
            result["change_flag"].loc["B", "A"],
        )

    def test_stress_period_correlation_gap_is_reported(self):
        rng = np.random.default_rng(23)
        index = pd.date_range("2021-01-01", periods=100, freq="W-FRI")
        left = rng.normal(0, 0.01, 100)
        independent = rng.normal(0, 0.01, 100)
        right = independent.copy()
        right[-20:] = left[-20:] * 0.9 + independent[-20:] * 0.05
        returns = pd.DataFrame({"A": left, "B": right}, index=index)
        stress_dates = set(index[-20:].strftime("%Y-%m-%d"))
        result = pairwise_change_diagnostics(returns, stress_dates)
        self.assertGreater(
            result["stress_minus_normal"].loc["A", "B"],
            0.25,
        )
        self.assertEqual(result["change_flag"].loc["A", "B"], 1)

    def test_short_series_returns_na_instead_of_fake_zero(self):
        index = pd.date_range("2024-01-05", periods=8, freq="W-FRI")
        returns = pd.DataFrame(
            {"A": np.linspace(-0.01, 0.01, 8), "B": np.linspace(0.01, -0.01, 8)},
            index=index,
        )
        result = pairwise_change_diagnostics(returns)
        self.assertTrue(pd.isna(result["current_52w"].loc["A", "B"]))
        self.assertEqual(result["change_flag"].loc["A", "B"], 0)


if __name__ == "__main__":
    unittest.main()
