import json
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from portfolio_system.analytics import MetricConfig, series_metrics
from portfolio_system.metric_definitions import metric_definition_catalog


class MetricGoldenMasterTests(unittest.TestCase):
    def test_core_metrics_match_versioned_golden_master(self):
        fixture_path = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "metric_golden_master.json"
        )
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        spec = fixture["input"]
        returns = np.tile(
            np.array(spec["return_pattern"], dtype=float),
            spec["repeat"],
        )
        dates = pd.date_range(
            spec["start_date"],
            periods=len(returns),
            freq=spec["frequency"],
        )
        series = pd.Series(
            spec["starting_nav"] * np.cumprod(1 + returns),
            index=dates,
        )
        actual = series_metrics(series, config=MetricConfig())
        for key, expected in fixture["expected"].items():
            if isinstance(expected, str):
                self.assertEqual(actual[key], expected, key)
            else:
                self.assertAlmostEqual(actual[key], expected, places=12, msg=key)

    def test_definition_catalog_is_traceable(self):
        catalog = metric_definition_catalog()
        self.assertEqual(catalog["algorithm_versions"]["core_metrics"], "1.5.0")
        codes = {item["code"] for item in catalog["definitions"]}
        self.assertTrue(
            {"cagr", "annual_vol", "max_drawdown", "es95_loss"} <= codes
        )
        self.assertIn("lookahead_safe", {x["code"] for x in catalog["constraints"]})


if __name__ == "__main__":
    unittest.main()
