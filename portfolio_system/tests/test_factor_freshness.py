import unittest
from unittest.mock import patch

import pandas as pd

from portfolio_system.factor_freshness import run_freshness_checks


def reference_frame(last="2026-11-06"):
    dates = pd.date_range(end=last, periods=10, freq="W-FRI")
    return pd.DataFrame(
        {
            "period_end": dates,
            "period_label": [date.strftime("%Y-%m-%d") for date in dates],
        }
    )


def factor_rows(last_observation):
    return [
        {
            "observation_date": "2026-10-30",
            "available_at": "2026-10-30",
        },
        {
            "observation_date": last_observation,
            "available_at": last_observation,
        },
    ]


class FactorFreshnessTests(unittest.TestCase):
    def _run(
        self,
        factor_code,
        latest_observation,
        as_of,
        series_map,
        candidate_labels=None,
    ):
        def loader(conn, series_id, as_of_date=None):
            return series_map[series_id]

        with patch(
            "portfolio_system.factor_freshness.load_governed_series",
            side_effect=loader,
        ), patch(
            "portfolio_system.factor_freshness.latest_candidate_input_labels",
            return_value=candidate_labels or {},
        ):
            return run_freshness_checks(
                None,
                factor_code,
                {"frequency": "weekly"},
                factor_rows(latest_observation),
                "WIND::H00985.CSI",
                reference_frame(),
                as_of,
            )[0]

    def test_fresh_market_factor_passes(self):
        series = {
            "WIND::H00985.CSI": pd.Series(
                [1.0, 2.0],
                index=pd.to_datetime(["2026-10-30", "2026-11-06"]),
            )
        }
        check = self._run("MARKET", "2026-11-06", "2026-11-06", series)
        self.assertEqual(check.result_status, "PASS")
        self.assertEqual(check.details["lag_classification"], "FRESH")
        self.assertIsNone(check.details["freshness_cause_code"])
        self.assertFalse(check.details["current_period_incomplete"])

    def test_expected_periods_lag_and_natural_days_are_separate(self):
        series = {
            "WIND::H00985.CSI": pd.Series(
                [1.0, 2.0],
                index=pd.to_datetime(["2026-10-30", "2026-11-06"]),
            )
        }
        check = self._run(
            "MARKET",
            "2026-11-06",
            "2026-11-27",
            series,
            candidate_labels={"WIND::H00985.CSI": "2026-11-06"},
        )
        self.assertEqual(check.result_status, "WARNING")
        self.assertEqual(check.details["natural_day_lag"], 21)
        self.assertEqual(check.details["expected_periods_late"], 3)
        self.assertEqual(check.details["lag_classification"], "DATA_LAG")
        self.assertEqual(
            check.details["freshness_cause_code"], "SOURCE_NOT_UPDATED"
        )
        self.assertEqual(check.details["cause_confidence"], "MEDIUM")
        self.assertEqual(
            check.details["cause_evidence_completeness"], "COMPLETE"
        )

    def test_freshness_fail_threshold(self):
        series = {
            "WIND::H00985.CSI": pd.Series(
                [1.0, 2.0],
                index=pd.to_datetime(["2026-10-30", "2026-11-06"]),
            )
        }
        check = self._run(
            "MARKET",
            "2026-11-06",
            "2026-12-17",
            series,
            candidate_labels={"WIND::H00985.CSI": "2026-11-06"},
        )
        self.assertEqual(check.result_status, "FAIL")
        self.assertEqual(check.details["expected_periods_late"], 5)
        self.assertTrue(check.details["current_period_incomplete"])
        self.assertEqual(
            check.details["freshness_cause_code"], "SOURCE_NOT_UPDATED"
        )

    def test_source_gap_is_classified_with_input_evidence(self):
        series = {
            "WIND::8841431.WI": pd.Series(
                [1.0, 2.0],
                index=pd.to_datetime(["2026-10-22", "2026-10-29"]),
            ),
            "WIND::H00985.CSI": pd.Series(
                [1.0, 2.0],
                index=pd.to_datetime(["2026-10-30", "2026-11-06"]),
            ),
        }
        check = self._run(
            "MICROCAP", "2026-10-29", "2026-12-17", series
        )
        self.assertEqual(check.details["lag_classification"], "SOURCE_GAP")
        self.assertEqual(
            check.details["freshness_cause_code"], "UNKNOWN_CAUSE"
        )
        self.assertEqual(check.details["cause_confidence"], "LOW")
        self.assertEqual(
            check.details["limiting_inputs"], ["WIND::8841431.WI"]
        )
        self.assertEqual(
            check.details["limiting_input_vs_reference_periods"], 1
        )

    def test_candidate_source_evidence_reclassifies_governed_gap_as_data_lag(self):
        series = {
            "WIND::8841431.WI": pd.Series(
                [1.0, 2.0],
                index=pd.to_datetime(["2026-10-22", "2026-10-29"]),
            ),
            "WIND::H00985.CSI": pd.Series(
                [1.0, 2.0],
                index=pd.to_datetime(["2026-10-30", "2026-11-06"]),
            ),
        }
        check = self._run(
            "MICROCAP",
            "2026-10-29",
            "2026-12-17",
            series,
            candidate_labels={
                "WIND::8841431.WI": "2026-12-11",
                "WIND::H00985.CSI": "2026-11-06",
            },
        )
        self.assertEqual(check.details["lag_classification"], "DATA_LAG")
        self.assertEqual(
            check.details["freshness_cause_code"], "INGESTION_LAG"
        )
        self.assertEqual(check.details["cause_confidence"], "HIGH")
        self.assertEqual(
            check.details["cause_evidence_completeness"], "COMPLETE"
        )
        self.assertTrue(
            check.details["candidate_later_data_for_limiting_inputs"]
        )

    def test_factor_build_lag_is_distinct_from_source_gap(self):
        series = {
            "WIND::8841431.WI": pd.Series(
                [1.0, 2.0],
                index=pd.to_datetime(["2026-10-30", "2026-11-06"]),
            ),
            "WIND::H00985.CSI": pd.Series(
                [1.0, 2.0],
                index=pd.to_datetime(["2026-10-30", "2026-11-06"]),
            ),
        }
        check = self._run(
            "MICROCAP", "2026-10-29", "2026-12-17", series
        )
        self.assertEqual(
            check.details["lag_classification"], "FACTOR_BUILD_LAG"
        )
        self.assertEqual(
            check.details["factor_vs_limiting_input_periods"], 1
        )
        self.assertEqual(
            check.details["freshness_cause_code"], "TRANSFORM_LAG"
        )

    def test_incomplete_current_period_has_no_missing_completed_week(self):
        series = {
            "WIND::H00985.CSI": pd.Series(
                [1.0, 2.0],
                index=pd.to_datetime(["2026-10-30", "2026-11-06"]),
            )
        }
        check = self._run(
            "MARKET",
            "2026-11-06",
            "2026-11-11",
            series,
            candidate_labels={"WIND::H00985.CSI": "2026-11-06"},
        )
        self.assertEqual(check.result_status, "PASS")
        self.assertEqual(check.details["expected_periods_late"], 0)
        self.assertTrue(check.details["current_period_incomplete"])
        self.assertEqual(
            check.details["freshness_cause_code"], "INCOMPLETE_PERIOD"
        )


if __name__ == "__main__":
    unittest.main()
