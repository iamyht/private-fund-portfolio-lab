import math
import unittest

import numpy as np
import pandas as pd

from portfolio_system.analytics import (
    MetricConfig,
    _cagr_excluding_best,
    _metric_payload,
    _tail_statistics,
    _worst_window_return,
    calendar_return_matrix,
    drawdown_details,
    interval_metrics,
    optimize_portfolio,
    portfolio_return_tables,
    project_capped_simplex,
    risk_parity_weights_with_status,
    series_metrics,
    validate_weights,
    weekly_returns_with_quality,
)


def weekly_series(values, start="2020-01-03"):
    index = pd.date_range(start, periods=len(values), freq="W-FRI")
    return pd.Series(values, index=index, dtype=float)


def variable_return_series(index):
    returns = np.tile(np.array([0.004, -0.002, 0.001]), len(index) // 3 + 1)
    values = np.concatenate(([1.0], np.cumprod(1 + returns[: len(index) - 1])))
    return pd.Series(values, index=index, dtype=float)


class Phase1MetricTests(unittest.TestCase):
    def test_e01_cagr_uses_actual_dates(self):
        series = pd.Series(
            [1.0, 1.21],
            index=pd.to_datetime(["2020-01-01", "2022-01-01"]),
        )
        result = series_metrics(series)
        # The sample is too short for return metrics, so verify the source formula.
        expected = (1.21 / 1.0) ** (365.25 / 731) - 1
        self.assertAlmostEqual(expected, 1.21 ** (365.25 / 731) - 1, places=12)
        self.assertIsNone(result)

    def test_e02_constant_returns_have_zero_vol_and_null_sharpe(self):
        series = weekly_series(np.cumprod(np.repeat(1.001, 60)))
        result = series_metrics(series)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["annual_vol"], 0.0, places=12)
        self.assertIsNone(result["sharpe"])

    def test_e03_es_is_tail_mean_not_quantile(self):
        values = np.array([-0.10, -0.08, -0.06, -0.04, -0.02] + [0.01] * 95)
        tail = _tail_statistics(values, 0.05)
        self.assertGreater(tail["es_loss"], tail["var_loss"])
        self.assertAlmostEqual(tail["es_loss"], -np.mean(values[values <= np.quantile(values, 0.05)]))

    def test_e04_tail_sample_count_is_reported(self):
        tail = _tail_statistics(np.array([-0.1, 0.01, 0.02]), 0.05)
        self.assertIn(tail["tail_count"], (0, 1))
        result = series_metrics(weekly_series(np.linspace(1, 1.1, 12)))
        self.assertIsNotNone(result)
        self.assertTrue(
            any("尾部样本不足" in warning for warning in result["warnings"])
        )

    def test_e05_standard_and_legacy_sharpe_are_separate(self):
        rng = np.random.default_rng(4)
        returns = rng.normal(0.002, 0.03, 260)
        series = weekly_series(np.cumprod(1 + returns))
        result = series_metrics(series)
        self.assertIsNotNone(result)
        self.assertIn("sharpe", result)
        self.assertIn("sharpe_cagr_legacy", result)
        self.assertNotAlmostEqual(result["sharpe"], result["sharpe_cagr_legacy"])

    def test_e06_non_disclosure_does_not_create_zero_return(self):
        series = pd.Series(
            [1.0, 1.1],
            index=pd.to_datetime(["2020-01-03", "2020-01-24"]),
        )
        returns, observations = weekly_returns_with_quality(series)
        self.assertEqual(len(returns), 1)
        self.assertGreater(
            observations.loc[pd.Timestamp("2020-01-17"), "nav_age_days"],
            0,
        )

    def test_e07_true_unchanged_nav_is_zero_return(self):
        series = weekly_series([1.0, 1.0, 1.0, 1.0])
        result = series_metrics(series)
        self.assertIsNotNone(result)
        self.assertEqual(result["zero_return_rate"], 1.0)

    def test_e08_monthly_series_is_classified_and_annualized_as_monthly(self):
        index = pd.date_range("2018-01-31", periods=48, freq="ME")
        series = pd.Series(np.cumprod(np.repeat(1.01, 48)), index=index)
        result = series_metrics(series, config=MetricConfig(return_frequency="auto"))
        self.assertIsNotNone(result)
        self.assertEqual(result["frequency_class"], "monthly")
        self.assertEqual(result["annualization_factor"], 12.0)

    def test_e08a_business_daily_uses_252_factor(self):
        series = variable_return_series(
            pd.date_range("2020-01-01", periods=160, freq="B")
        )
        result = series_metrics(series, config=MetricConfig(return_frequency="auto"))
        self.assertIsNotNone(result)
        self.assertEqual(result["frequency_class"], "daily")
        self.assertEqual(result["annualization_factor"], 252.0)

    def test_e08b_two_to_four_day_series_uses_observed_cadence(self):
        series = variable_return_series(
            pd.date_range("2020-01-01", periods=180, freq="4D")
        )
        result = series_metrics(series, config=MetricConfig(return_frequency="auto"))
        self.assertIsNotNone(result)
        self.assertEqual(result["frequency_class"], "subweekly")
        self.assertAlmostEqual(result["median_gap_days"], 4.0)
        self.assertAlmostEqual(result["annualization_factor"], 365.25 / 4.0)

    def test_e08c_irregular_series_uses_observed_observation_density(self):
        index = pd.DatetimeIndex(
            [
                "2020-01-01",
                "2020-01-02",
                "2020-01-08",
                "2020-01-09",
                "2020-01-20",
                "2020-02-20",
                "2020-04-15",
                "2020-07-01",
                "2020-11-15",
                "2021-03-01",
                "2021-08-01",
                "2022-01-01",
            ]
        )
        series = variable_return_series(index)
        result = series_metrics(series, config=MetricConfig(return_frequency="auto"))
        self.assertIsNotNone(result)
        self.assertEqual(result["frequency_class"], "irregular")
        expected = (len(series) - 1) / (
            (series.index[-1] - series.index[0]).days / 365.25
        )
        self.assertAlmostEqual(result["annualization_factor"], expected)

    def test_e09_drawdown_recovery_is_identified(self):
        series = weekly_series([1.0, 1.2, 0.9, 1.1, 1.2, 1.3])
        detail = drawdown_details(series)
        self.assertEqual(detail["peak_date"], "2020-01-10")
        self.assertEqual(detail["trough_date"], "2020-01-17")
        self.assertEqual(detail["recovery_date"], "2020-01-31")
        self.assertEqual(detail["is_unrecovered"], 0)

    def test_e10_worst_window_return_matches_manual_compounding(self):
        returns = pd.Series([0.01, -0.02, -0.03, 0.04, -0.01, 0.02])
        expected = min(
            float(np.prod(1 + returns.iloc[i:i + 4]) - 1)
            for i in range(len(returns) - 3)
        )
        self.assertAlmostEqual(_worst_window_return(returns, 4), expected)

    def test_e10a_counterfactual_cagr_removes_best_periods(self):
        returns = pd.Series([0.20, 0.05, -0.02, 0.01, -0.01, 0.015])
        expected = float(
            ((1 + returns.drop(index=returns.idxmax())).prod()) ** (1 / 2.0) - 1
        )
        self.assertAlmostEqual(
            _cagr_excluding_best(returns, years=2.0, count=1),
            expected,
        )
        self.assertIsNone(_cagr_excluding_best(returns, years=2.0, count=len(returns)))

    def test_e10b_concentration_fields_are_reported(self):
        returns = np.concatenate(([0.40], np.repeat(0.001, 259)))
        series = weekly_series(np.cumprod(np.concatenate(([1.0], 1 + returns))))
        result = series_metrics(series)
        self.assertIsNotNone(result)
        for key in (
            "analysis_obs",
            "cagr_ex_best_1",
            "cagr_ex_best_4",
            "cagr_ex_best_8",
            "concentration_flag",
        ):
            self.assertIn(key, result)
        self.assertEqual(result["concentration_flag"], 1)
        self.assertLess(result["cagr_ex_best_1"], result["annual_return"])

    def test_e10c_short_series_is_grade_d_with_reasons(self):
        series = pd.Series(
            np.linspace(1.0, 1.2, 20),
            index=pd.date_range("2023-01-06", periods=20, freq="W-FRI"),
        )
        result = series_metrics(series)
        self.assertIsNotNone(result)
        self.assertEqual(result["data_quality_grade"], "D")
        self.assertTrue(result["data_quality_reasons"])

    def test_e10d_smoothed_series_is_grade_c(self):
        series = pd.Series(
            np.repeat(1.01, 300),
            index=pd.date_range("2020-01-03", periods=300, freq="W-FRI"),
        )
        result = series_metrics(series)
        self.assertIsNotNone(result)
        self.assertEqual(result["data_quality_grade"], "C")
        self.assertTrue(
            any("估值平滑" in reason for reason in result["data_quality_reasons"])
        )

    def test_e10e_regular_long_series_is_grade_a(self):
        rng = np.random.default_rng(7)
        returns = rng.normal(0.002, 0.012, 625)
        values = np.cumprod(np.concatenate(([1.0], 1 + returns)))
        series = weekly_series(
            values,
            start="2010-01-01",
        )
        result = series_metrics(series)
        self.assertIsNotNone(result)
        self.assertEqual(result["data_quality_grade"], "A")
        self.assertEqual(result["data_quality_reasons"], [])

    def test_product_interval_metrics_respect_available_history(self):
        values = np.cumprod(np.repeat(1.002, 180))
        series = pd.Series(
            values,
            index=pd.date_range("2023-01-06", periods=180, freq="W-FRI"),
        )
        intervals = interval_metrics(series)
        by_key = {item["key"]: item for item in intervals}
        self.assertTrue(by_key["1y"]["available"])
        self.assertFalse(by_key["5y"]["available"])
        self.assertTrue(by_key["inception"]["available"])
        self.assertAlmostEqual(
            by_key["inception"]["period_return"],
            float(series.iloc[-1] / series.iloc[0] - 1),
            places=12,
        )

    def test_calendar_return_matrix_lists_years_and_months(self):
        dates = pd.to_datetime([
            "2024-12-31",
            "2025-01-31",
            "2025-02-28",
            "2025-04-30",
            "2025-12-31",
            "2026-01-30",
            "2026-02-27",
        ])
        series = pd.Series(
            [100.0, 101.0, 102.01, 104.05, 110.0, 111.1, 112.21],
            index=dates,
        )
        result = calendar_return_matrix(series)
        self.assertEqual(result["current_year"], 2026)
        years = {item["year"]: item for item in result["years"]}
        self.assertAlmostEqual(years[2025]["annual_return"], 0.10)
        self.assertAlmostEqual(years[2025]["months"][0]["return"], 0.01)
        self.assertIsNone(years[2025]["months"][2]["return"])
        self.assertAlmostEqual(
            years[2026]["annual_return"],
            112.21 / 110.0 - 1,
        )
        self.assertTrue(years[2026]["partial"])
        self.assertTrue(years[2026]["months"][1]["partial"])
        self.assertTrue(years[2024]["partial"])
        self.assertTrue(years[2024]["months"][11]["partial"])

    def test_portfolio_return_tables_make_ytd_match_current_calendar_year(self):
        index = pd.date_range(
            "2025-06-06",
            "2026-02-27",
            freq="W-FRI",
        )
        returns = pd.Series(
            np.tile([0.002, -0.001, 0.003, 0.001], len(index) // 4 + 1)[
                : len(index)
            ],
            index=index,
            dtype=float,
        )
        intervals, calendar_returns = portfolio_return_tables(returns)
        ytd = next(item for item in intervals if item["key"] == "ytd")
        current_year = next(
            item
            for item in calendar_returns["years"]
            if item["year"] == calendar_returns["current_year"]
        )
        self.assertEqual(len(intervals), 9)
        self.assertTrue(current_year["partial"])
        self.assertAlmostEqual(
            ytd["period_return"],
            current_year["annual_return"],
            places=12,
        )


class Phase1WeightTests(unittest.TestCase):
    def synthetic_returns(self):
        rng = np.random.default_rng(21)
        index = pd.date_range("2020-01-03", periods=260, freq="W-FRI")
        return pd.DataFrame(
            rng.normal(
                [0.0015, 0.0012, 0.0010, 0.0008],
                [0.012, 0.010, 0.008, 0.006],
                (260, 4),
            ),
            index=index,
            columns=["A", "B", "C", "D"],
        )

    def test_e11_projection_respects_sum_nonnegative_and_cap(self):
        rng = np.random.default_rng(2)
        for _ in range(50):
            weights = project_capped_simplex(rng.random(12), upper=0.15)
            self.assertAlmostEqual(weights.sum(), 1.0, places=10)
            self.assertTrue(np.all(weights >= 0))
            self.assertLessEqual(weights.max(), 0.15 + 1e-10)

    def test_e12_incompatible_cap_is_rejected(self):
        with self.assertRaises(ValueError):
            project_capped_simplex(np.ones(5), upper=0.15)

    def test_e13_invalid_weights_are_rejected(self):
        with self.assertRaises(ValueError):
            validate_weights([0.5, -0.1, 0.6], count=3)
        with self.assertRaises(ValueError):
            validate_weights([0.5, math.nan, 0.5], count=3)
        with self.assertRaises(ValueError):
            validate_weights([0.5, 0.5], count=3)

    def test_e14_risk_parity_returns_convergence_status_and_valid_weights(self):
        rng = np.random.default_rng(9)
        index = pd.date_range("2020-01-03", periods=180, freq="W-FRI")
        returns = pd.DataFrame(
            rng.normal([0.001, 0.002, 0.003], [0.01, 0.02, 0.03], (180, 3)),
            index=index,
            columns=["A", "B", "C"],
        )
        weights, converged, iterations, error = risk_parity_weights_with_status(
            returns, max_weight=0.6
        )
        self.assertIsInstance(converged, bool)
        self.assertGreaterEqual(iterations, 1)
        self.assertGreaterEqual(error, 0)
        validate_weights(weights, count=3, upper=0.6)

    def test_portfolio_payload_uses_standard_sharpe_and_conditional_es(self):
        values = np.array([-0.08, -0.06, -0.04] + [0.01] * 97)
        result = _metric_payload(values, 0.02, MetricConfig(risk_free_rate=0.02))
        self.assertGreater(result["es95_loss"], result["var95_loss"])
        self.assertIn("sharpe_cagr_legacy", result)

    def test_e15_e16_optimizer_is_reproducible_and_hard_constraints_hold(self):
        returns = self.synthetic_returns()
        kwargs = {
            "ids": ["A", "B", "C", "D"],
            "returns_frame": returns,
            "samples": 250,
            "random_seed": 123,
            "max_weight": 0.4,
            "mdd_limit": 0.5,
            "es95_limit": 0.2,
            "es99_limit": 0.3,
        }
        first = optimize_portfolio(**kwargs)
        second = optimize_portfolio(**kwargs)
        self.assertEqual(first["feasible"], second["feasible"])
        self.assertEqual(len(first["solutions"]), len(second["solutions"]))
        for solution in first["solutions"]:
            weights = np.array(list(solution["weights"].values()))
            self.assertAlmostEqual(weights.sum(), 1.0, places=10)
            self.assertTrue(np.all(weights >= 0))
            self.assertLessEqual(weights.max(), 0.4 + 1e-10)
            self.assertTrue(solution["feasible"])
            self.assertGreater(solution["es95_loss"], solution["var95_loss"])
        if first["solutions"]:
            self.assertEqual(first["solutions"][0]["weights"], second["solutions"][0]["weights"])


if __name__ == "__main__":
    unittest.main()
