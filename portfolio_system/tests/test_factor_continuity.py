import unittest

import pandas as pd

from portfolio_system.factor_continuity import run_continuity_checks


def by_code(results):
    return {item.check_code: item for item in results}


def reference_dates(periods=12):
    return list(pd.date_range("2021-01-01", periods=periods, freq="W-FRI"))


def make_rows(reference):
    rows = []
    for index in range(1, len(reference)):
        rows.append(
            {
                "row_order": index,
                "observation_date": reference[index],
                "period_start": reference[index - 1],
                "period_end": reference[index],
                "available_at": reference[index],
                "return_value": 0.01,
            }
        )
    return rows


class FactorContinuityTests(unittest.TestCase):
    def test_clean_rows_pass_all(self):
        reference = reference_dates()
        results = run_continuity_checks(
            "MARKET", make_rows(reference), reference
        )
        self.assertTrue(all(item.result_status == "PASS" for item in results))
        self.assertEqual(
            [item.check_code for item in results],
            ["CON001", "CON002", "CON003", "CON004", "CON005", "CON006"],
        )

    def test_duplicate_same_value_warns_but_does_not_conflict(self):
        reference = reference_dates()
        rows = make_rows(reference)
        duplicate = dict(rows[3])
        duplicate["return_value"] = rows[3]["return_value"]
        rows.insert(4, duplicate)
        checks = by_code(run_continuity_checks("MARKET", rows, reference))
        self.assertEqual(checks["CON001"].result_status, "WARNING")
        self.assertEqual(checks["CON002"].result_status, "PASS")
        self.assertEqual(checks["CON001"].affected_count, 1)

    def test_duplicate_different_value_is_conflict(self):
        reference = reference_dates()
        rows = make_rows(reference)
        duplicate = dict(rows[3])
        duplicate["return_value"] = 0.99
        rows.insert(4, duplicate)
        checks = by_code(run_continuity_checks("MARKET", rows, reference))
        self.assertEqual(checks["CON001"].result_status, "WARNING")
        self.assertEqual(checks["CON002"].result_status, "FAIL")
        self.assertEqual(checks["CON002"].affected_count, 1)

    def test_reversed_storage_dates_fail_order(self):
        reference = reference_dates()
        rows = list(reversed(make_rows(reference)))
        checks = by_code(run_continuity_checks("MARKET", rows, reference))
        self.assertEqual(checks["CON003"].result_status, "FAIL")

    def test_frequency_gap_fails_period_start_check(self):
        reference = reference_dates()
        rows = make_rows(reference)
        # Simulate the builder emitting a multi-week return after a missing
        # week: the return starts at the previous observed week, not the
        # previous reference week.
        rows = [item for item in rows if item["observation_date"] != reference[4]]
        for item in rows:
            if item["observation_date"] == reference[5]:
                item["period_start"] = reference[3]
        checks = by_code(run_continuity_checks("MARKET", rows, reference))
        self.assertEqual(checks["CON004"].result_status, "FAIL")

    def test_holiday_gap_is_allowed(self):
        full = reference_dates()
        reference = [item for index, item in enumerate(full) if index != 5]
        checks = by_code(
            run_continuity_checks(
                "MARKET", make_rows(reference), reference
            )
        )
        self.assertEqual(checks["CON004"].result_status, "PASS")
        self.assertEqual(checks["CON005"].result_status, "PASS")

    def test_friday_and_sunday_period_ends_are_distinct_weeks(self):
        reference = list(
            pd.to_datetime(
                [
                    "2008-09-26",
                    "2008-09-28",
                    "2008-10-10",
                    "2008-10-17",
                ]
            )
        )
        checks = by_code(
            run_continuity_checks(
                "BOND", make_rows(reference), reference
            )
        )
        self.assertEqual(checks["CON004"].result_status, "PASS")

    def test_trading_day_inside_week_is_not_invalid_when_daily_calendar_given(self):
        reference = list(
            pd.to_datetime(["2021-01-08", "2021-01-15"])
        )
        rows = [
            {
                "row_order": 1,
                "observation_date": pd.Timestamp("2021-01-14"),
                "period_start": pd.Timestamp("2021-01-08"),
                "period_end": pd.Timestamp("2021-01-14"),
                "available_at": pd.Timestamp("2021-01-14"),
                "return_value": 0.01,
            }
        ]
        checks = by_code(
            run_continuity_checks(
                "MICROCAP",
                rows,
                reference,
                trading_dates=[
                    pd.Timestamp("2021-01-08"),
                    pd.Timestamp("2021-01-14"),
                    pd.Timestamp("2021-01-15"),
                ],
            )
        )
        self.assertEqual(checks["CON004"].result_status, "PASS")
        self.assertEqual(checks["CON005"].result_status, "PASS")

    def test_nontrading_date_fails(self):
        reference = reference_dates()
        rows = make_rows(reference)
        rows[2]["observation_date"] = reference[2] + pd.Timedelta(days=1)
        rows[2]["period_end"] = rows[2]["observation_date"]
        checks = by_code(run_continuity_checks("MARKET", rows, reference))
        self.assertEqual(checks["CON005"].result_status, "FAIL")

    def test_date_before_history_start_fails_range(self):
        reference = reference_dates()
        rows = make_rows(reference)
        checks = by_code(
            run_continuity_checks(
                "MARKET",
                rows,
                reference,
                history_start=reference[2],
            )
        )
        self.assertEqual(checks["CON006"].result_status, "FAIL")

    def test_no_rows_returns_not_applicable(self):
        reference = reference_dates()
        checks = by_code(run_continuity_checks("MARKET", [], reference))
        self.assertTrue(
            all(item.result_status == "NOT_APPLICABLE" for item in checks.values())
        )

    def test_missing_reference_calendar_marks_reference_checks_na(self):
        reference = reference_dates()
        rows = make_rows(reference)
        checks = by_code(run_continuity_checks("MARKET", rows, []))
        self.assertEqual(checks["CON001"].result_status, "PASS")
        for code in ("CON004", "CON005", "CON006"):
            self.assertEqual(checks[code].result_status, "NOT_APPLICABLE")


if __name__ == "__main__":
    unittest.main()
