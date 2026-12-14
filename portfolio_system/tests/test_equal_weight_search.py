import unittest

from portfolio_system.equal_weight_search import _apply_pool_universe_defaults


class EqualWeightPoolScopeTests(unittest.TestCase):
    def test_public_pool_auto_raises_domain_cap_to_one(self):
        params, adjustments = _apply_pool_universe_defaults(
            {"universe_scope": "public"},
            {},
        )
        self.assertEqual(params["max_asset_class_share"], 1.0)
        self.assertEqual(len(adjustments), 1)
        self.assertEqual(
            adjustments[0]["parameter"],
            "max_asset_class_share",
        )

    def test_private_pool_auto_raises_domain_cap_to_one(self):
        params, adjustments = _apply_pool_universe_defaults(
            {"universe_scope": "private"},
            {},
        )
        self.assertEqual(params["max_asset_class_share"], 1.0)
        self.assertEqual(len(adjustments), 1)

    def test_all_domain_pool_keeps_default_cap(self):
        params, adjustments = _apply_pool_universe_defaults(
            {"universe_scope": "all"},
            {},
        )
        self.assertEqual(params["max_asset_class_share"], 0.85)
        self.assertEqual(adjustments, [])

    def test_explicit_domain_cap_is_respected(self):
        params, adjustments = _apply_pool_universe_defaults(
            {"universe_scope": "public"},
            {"max_asset_class_share": 0.80},
        )
        self.assertEqual(params["max_asset_class_share"], 0.80)
        self.assertEqual(adjustments, [])


if __name__ == "__main__":
    unittest.main()
