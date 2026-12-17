import unittest

from portfolio_system.factor_definitions import FACTOR_DEFINITIONS
from portfolio_system.factor_quality_specs import (
    FACTOR_QUALITY_SPECS,
    factor_quality_spec,
)
from portfolio_system.factor_series import CORE_FACTOR_INPUTS


EXPECTED_RETURN_TYPES = {
    "TOTAL_RETURN_INDEX": "TOTAL_RETURN",
    "LONG_SHORT_TOTAL_RETURN_PROXY": "TOTAL_RETURN_SPREAD_PROXY",
}


class FactorQualitySpecTests(unittest.TestCase):
    def test_specs_match_factor_definitions_and_builder_inputs(self):
        definitions = {
            item["factor_code"]: item for item in FACTOR_DEFINITIONS
        }
        self.assertEqual(
            set(FACTOR_QUALITY_SPECS),
            {"MARKET", "BOND", "SIZE", "MICROCAP", "LOW_VOL"},
        )
        for factor_code, spec in FACTOR_QUALITY_SPECS.items():
            definition = definitions[factor_code]
            self.assertEqual(spec.formula, definition["formula"])
            self.assertEqual(
                spec.catalog_return_basis, definition["return_basis"]
            )
            self.assertEqual(
                spec.factor_return_type,
                EXPECTED_RETURN_TYPES[definition["return_basis"]],
            )
            self.assertEqual(
                tuple(
                    (item.series_id, item.sign) for item in spec.inputs
                ),
                CORE_FACTOR_INPUTS[factor_code],
            )
            self.assertEqual(spec.frequency, "weekly")
            self.assertEqual(spec.return_unit, "decimal_ratio")

    def test_missing_factor_returns_none(self):
        self.assertIsNone(factor_quality_spec("NOPE"))


if __name__ == "__main__":
    unittest.main()
