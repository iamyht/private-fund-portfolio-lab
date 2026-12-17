import unittest

import pandas as pd

from portfolio_system.time_availability import (
    weekly_period_label,
    weekly_period_labels,
)


class WeeklyPeriodLabelTests(unittest.TestCase):
    def test_friday_label_is_same_day(self):
        self.assertEqual(weekly_period_label("2026-10-30"), "2026-10-30")

    def test_thursday_uses_next_friday_label(self):
        self.assertEqual(weekly_period_label("2026-10-29"), "2026-10-30")

    def test_sunday_rolls_into_next_wfri_period(self):
        self.assertEqual(weekly_period_label("2008-09-28"), "2008-10-03")

    def test_vectorised_labels_preserve_series_index(self):
        values = pd.Series(
            ["2026-10-29", "2026-10-30", "2008-09-28"],
            index=["thu", "fri", "sun"],
        )
        labels = weekly_period_labels(values)
        self.assertEqual(list(labels.index), ["thu", "fri", "sun"])
        self.assertEqual(
            list(labels),
            ["2026-10-30", "2026-10-30", "2008-10-03"],
        )


if __name__ == "__main__":
    unittest.main()
