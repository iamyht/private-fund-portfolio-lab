import unittest
from pathlib import Path

import pandas as pd

from portfolio_system.factor_coverage import run_coverage_checks


def by_code(results):
    return {item.check_code: item for item in results}


class FactorCoverageTests(unittest.TestCase):
    def test_full_coverage_passes_all(self):
        dates = list(pd.date_range("2021-01-01", periods=120, freq="W-FRI"))
        results = run_coverage_checks(
            "MARKET", dates, dates, reference_series_id="REF"
        )
        checks = by_code(results)
        self.assertEqual(
            set(checks),
            {"COV001", "COV002", "COV003", "COV004", "COV005", "COV006"},
        )
        self.assertTrue(all(item.result_status == "PASS" for item in results))
        self.assertAlmostEqual(checks["COV001"].actual_value, 1.0)
        self.assertEqual(checks["COV003"].affected_count, 0)
        self.assertEqual(checks["COV004"].actual_value, 120)

    def test_one_missing_period_does_not_fail_overall(self):
        expected = list(pd.date_range("2021-01-01", periods=120, freq="W-FRI"))
        observed = expected[:60] + expected[61:]
        checks = by_code(
            run_coverage_checks("MARKET", observed, expected)
        )
        self.assertEqual(checks["COV001"].result_status, "PASS")
        self.assertEqual(checks["COV003"].result_status, "PASS")
        self.assertEqual(checks["COV003"].actual_value, 1.0)
        self.assertEqual(checks["COV001"].affected_count, 1)

    def test_consecutive_missing_periods_warning_and_failure(self):
        expected = list(pd.date_range("2021-01-01", periods=160, freq="W-FRI"))
        missing_five = expected[:20] + expected[25:]
        five = by_code(
            run_coverage_checks("MARKET", missing_five, expected)
        )
        self.assertEqual(five["COV003"].result_status, "WARNING")
        self.assertEqual(five["COV003"].actual_value, 5.0)
        self.assertEqual(five["COV001"].affected_count, 5)

        missing_thirteen = expected[:20] + expected[33:]
        thirteen = by_code(
            run_coverage_checks("MARKET", missing_thirteen, expected)
        )
        self.assertEqual(thirteen["COV003"].result_status, "FAIL")
        self.assertEqual(thirteen["COV003"].actual_value, 13.0)

    def test_holiday_week_gap_is_not_missing(self):
        dates = list(pd.date_range("2021-01-01", periods=120, freq="W-FRI"))
        holiday_dates = [
            item for index, item in enumerate(dates) if index != 30
        ]
        checks = by_code(
            run_coverage_checks(
                "MARKET", holiday_dates, holiday_dates
            )
        )
        self.assertEqual(checks["COV001"].result_status, "PASS")
        self.assertEqual(checks["COV003"].affected_count, 0)
        self.assertAlmostEqual(checks["COV001"].actual_value, 1.0)

    def test_short_history_is_separate_from_coverage(self):
        expected = list(pd.date_range("2022-01-07", periods=60, freq="W-FRI"))
        checks = by_code(
            run_coverage_checks("MICROCAP", expected, expected)
        )
        self.assertEqual(checks["COV001"].result_status, "PASS")
        self.assertAlmostEqual(checks["COV001"].actual_value, 1.0)
        self.assertEqual(checks["COV004"].result_status, "WARNING")
        self.assertEqual(checks["COV004"].actual_value, 60.0)
        short_expected = list(
            pd.date_range("2022-01-07", periods=30, freq="W-FRI")
        )
        short = by_code(
            run_coverage_checks("MICROCAP", short_expected, short_expected)
        )
        self.assertEqual(short["COV004"].result_status, "FAIL")

    def test_trailing_missing_periods_warn_source_coverage(self):
        expected = list(pd.date_range("2021-01-01", periods=120, freq="W-FRI"))
        checks = by_code(
            run_coverage_checks("MICROCAP", expected[:110], expected)
        )
        self.assertEqual(checks["COV006"].result_status, "WARNING")
        self.assertEqual(checks["COV006"].affected_count, 10)

    def test_empty_reference_window_returns_not_applicable(self):
        results = run_coverage_checks("MARKET", [], [])
        checks = by_code(results)
        self.assertTrue(
            all(item.result_status == "NOT_APPLICABLE" for item in results)
        )
        self.assertTrue(all(item.actual_value is None for item in results))

    def test_observed_before_history_start_fails_start_check(self):
        dates = list(pd.date_range("2021-01-01", periods=120, freq="W-FRI"))
        checks = by_code(
            run_coverage_checks(
                "MARKET",
                dates,
                dates,
                history_start=dates[0] + pd.Timedelta(days=7),
            )
        )
        self.assertEqual(checks["COV005"].result_status, "FAIL")

    def test_annual_and_quarterly_details_exist(self):
        dates = list(pd.date_range("2021-01-01", periods=120, freq="W-FRI"))
        checks = by_code(run_coverage_checks("MARKET", dates, dates))
        self.assertIn("annual_coverage", checks["COV002"].details)
        self.assertIn("quarter_coverage", checks["COV002"].details)


if __name__ == "__main__":
    unittest.main()
