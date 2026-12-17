import unittest

import pandas as pd

from portfolio_system.factor_anomaly import run_anomaly_checks
from portfolio_system.factor_quality_common import QualityThresholds


def make_rows(values):
    dates = pd.date_range("2021-06-04", periods=len(values), freq="W-FRI")
    return [
        {
            "row_order": index + 1,
            "observation_date": date.strftime("%Y-%m-%d"),
            "period_label": date.strftime("%Y-%m-%d"),
            "available_at": date.strftime("%Y-%m-%d"),
            "return_value": float(value),
            "source_series_id": "WIND::H00985.CSI",
        }
        for index, (date, value) in enumerate(zip(dates, values))
    ]


def by_code(results):
    return {item.check_code: item for item in results}


class FactorAnomalyTests(unittest.TestCase):
    def test_fixed_threshold_flags_without_mutation(self):
        rows = make_rows([0.01, 0.25, 0.36, -0.01])
        original = [dict(row) for row in rows]
        checks = by_code(run_anomaly_checks("MARKET", rows))
        self.assertEqual(checks["ANOM001"].result_status, "WARNING")
        self.assertEqual(checks["ANOM001"].affected_count, 2)
        self.assertEqual(
            checks["ANOM001"].details["candidate_error_count"], 1
        )
        self.assertEqual(rows, original)

    def test_rolling_mad_uses_only_prior_observations(self):
        thresholds = QualityThresholds(
            mad_window=20,
            mad_min_periods=10,
        )
        base = [0.01 if index % 2 == 0 else -0.01 for index in range(25)]
        base.append(0.25)
        target_date = pd.date_range(
            "2021-06-04", periods=len(base), freq="W-FRI"
        )[-1].strftime("%Y-%m-%d")
        base_checks = by_code(
            run_anomaly_checks(
                "MARKET", make_rows(base), thresholds=thresholds
            )
        )
        self.assertEqual(base_checks["ANOM002"].result_status, "WARNING")
        self.assertIn(
            target_date, base_checks["ANOM002"].affected_dates
        )

        extended = base + [0.5, -0.5, 0.7]
        extended_checks = by_code(
            run_anomaly_checks(
                "MARKET", make_rows(extended), thresholds=thresholds
            )
        )
        earlier_dates = {
            date
            for date in extended_checks["ANOM002"].affected_dates
            if date <= target_date
        }
        self.assertEqual(
            earlier_dates, set(base_checks["ANOM002"].affected_dates)
        )
        self.assertTrue(extended_checks["ANOM002"].details["no_future_data"])

    def test_mad_zero_returns_not_applicable(self):
        thresholds = QualityThresholds(
            mad_window=20,
            mad_min_periods=5,
        )
        checks = by_code(
            run_anomaly_checks(
                "BOND",
                make_rows([0.001] * 30),
                thresholds=thresholds,
            )
        )
        self.assertEqual(checks["ANOM002"].result_status, "NOT_APPLICABLE")
        self.assertGreaterEqual(
            checks["ANOM002"].details["mad_zero_count"], 1
        )

    def test_volatility_jump_detected(self):
        values = [0.0001 if index % 2 == 0 else -0.0001 for index in range(25)]
        values.extend([0.03 if index % 2 == 0 else -0.03 for index in range(3)])
        thresholds = QualityThresholds(
            vol_short_window=3,
            vol_long_window=20,
            vol_ratio_warning=1.8,
        )
        checks = by_code(
            run_anomaly_checks(
                "MARKET", make_rows(values), thresholds=thresholds
            )
        )
        self.assertEqual(checks["ANOM003"].result_status, "WARNING")
        self.assertGreater(checks["ANOM003"].affected_count, 0)

    def test_anomaly_evidence_classifies_arithmetic_outliers(self):
        rows = make_rows([0.25, 0.25])

        def lookup(row):
            if row["observation_date"] == rows[0]["observation_date"]:
                end = 125.0
            else:
                end = 110.0
            return [
                {
                    "series_id": "WIND::H00985.CSI",
                    "sign": 1.0,
                    "close_start": 100.0,
                    "close_end": end,
                }
            ]

        checks = by_code(
            run_anomaly_checks("MARKET", rows, raw_evidence=lookup)
        )
        anomalies = checks["ANOM001"].details["candidate_anomalies"]
        self.assertEqual(
            anomalies[0]["preliminary_classification"],
            "EXTREME_MOVE_CANDIDATE",
        )
        self.assertEqual(
            anomalies[1]["preliminary_classification"],
            "FACTOR_ARITHMETIC_ERROR_CANDIDATE",
        )

    def test_empty_rows_are_not_applicable(self):
        checks = by_code(run_anomaly_checks("MARKET", []))
        self.assertEqual(len(checks), 3)
        self.assertTrue(
            all(item.result_status == "NOT_APPLICABLE" for item in checks.values())
        )


if __name__ == "__main__":
    unittest.main()
