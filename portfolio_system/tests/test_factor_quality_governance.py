import unittest

from portfolio_system.factor_quality_governance import (
    ANOMALY_REVIEW_STATUSES,
    AS_OF_EVIDENCE_STATUSES,
    FRESHNESS_CAUSE_CODES,
    RESEARCH_ADMISSION_STATUSES,
    RESEARCH_MODES,
    ResearchAdmissionRequest,
    ResearchAdmissionResult,
    WARNING_WHITELIST_POLICIES,
    build_anomaly_fingerprint,
    classify_cross_source_difference,
    classify_freshness_cause,
)


class FactorQualityGovernanceTests(unittest.TestCase):
    def test_approved_status_vocabularies(self):
        self.assertIn("UNKNOWN_CAUSE", FRESHNESS_CAUSE_CODES)
        self.assertEqual(
            set(ANOMALY_REVIEW_STATUSES),
            {
                "PENDING_REVIEW",
                "CONFIRMED_MARKET_EVENT",
                "CONFIRMED_DATA_ERROR",
                "UNRESOLVED",
            },
        )
        self.assertEqual(
            set(RESEARCH_ADMISSION_STATUSES),
            {"FORMAL", "RESTRICTED", "PROHIBITED", "UNASSESSED"},
        )
        self.assertEqual(set(RESEARCH_MODES), {"FORMAL", "EXPLORATORY"})
        self.assertEqual(
            set(AS_OF_EVIDENCE_STATUSES),
            {
                "VERIFIED",
                "PARTIAL",
                "INSUFFICIENT_ASOF_EVIDENCE",
                "NOT_AVAILABLE",
            },
        )
        whitelist = {
            (
                item.rule_code,
                item.result_status,
                item.severity,
                item.evidence_condition,
                item.research_mode,
            )
            for item in WARNING_WHITELIST_POLICIES
        }
        self.assertEqual(
            whitelist,
            {
                (
                "FRESH001",
                "WARNING",
                "WARNING",
                "FRESH001_WARNING_SOFT_LAG_COMPLETE_EVIDENCE_CONFIDENCE_HIGH_OR_MEDIUM",
                "EXPLORATORY",
                ),
                (
                    "VAL003",
                    "WARNING",
                    "WARNING",
                    "VAL003_MINOR_GAP_LE_1PCT_AND_NO_INPUT_ERROR",
                    "EXPLORATORY",
                ),
                (
                    "SRC002",
                    "WARNING",
                    "WARNING",
                    "SRC002_PERIOD_BOUNDARY_OR_SOURCE_COVERAGE_ONLY_NO_UNEXPLAINED",
                    "EXPLORATORY",
                ),
            },
        )

    def test_freshness_cause_classification_and_confidence(self):
        self.assertEqual(
            classify_freshness_cause(
                input_error=True,
                expected_periods_late=3,
                current_period_incomplete=True,
                factor_vs_input_gap=0,
                candidate_later_for_limiting=False,
                candidate_source_complete=False,
            ),
            ("SOURCE_UNAVAILABLE", "HIGH", "INSUFFICIENT"),
        )
        self.assertEqual(
            classify_freshness_cause(
                input_error=False,
                expected_periods_late=3,
                current_period_incomplete=True,
                factor_vs_input_gap=1,
                candidate_later_for_limiting=False,
                candidate_source_complete=True,
            )[0],
            "TRANSFORM_LAG",
        )
        self.assertEqual(
            classify_freshness_cause(
                input_error=False,
                expected_periods_late=5,
                current_period_incomplete=True,
                factor_vs_input_gap=0,
                candidate_later_for_limiting=True,
                candidate_source_complete=True,
            ),
            ("INGESTION_LAG", "HIGH", "COMPLETE"),
        )
        self.assertEqual(
            classify_freshness_cause(
                input_error=False,
                expected_periods_late=5,
                current_period_incomplete=True,
                factor_vs_input_gap=0,
                candidate_later_for_limiting=False,
                candidate_source_complete=True,
            ),
            ("SOURCE_NOT_UPDATED", "MEDIUM", "COMPLETE"),
        )
        self.assertEqual(
            classify_freshness_cause(
                input_error=False,
                expected_periods_late=5,
                current_period_incomplete=True,
                factor_vs_input_gap=0,
                candidate_later_for_limiting=False,
                candidate_source_complete=False,
            ),
            ("UNKNOWN_CAUSE", "LOW", "PARTIAL"),
        )
        self.assertEqual(
            classify_freshness_cause(
                input_error=False,
                expected_periods_late=0,
                current_period_incomplete=True,
                factor_vs_input_gap=0,
                candidate_later_for_limiting=False,
                candidate_source_complete=True,
            ),
            ("INCOMPLETE_PERIOD", "HIGH", "COMPLETE"),
        )
        self.assertEqual(
            classify_freshness_cause(
                input_error=False,
                expected_periods_late=0,
                current_period_incomplete=False,
                factor_vs_input_gap=0,
                candidate_later_for_limiting=False,
                candidate_source_complete=True,
            ),
            (None, None, "COMPLETE"),
        )

    def test_cross_source_reason_precedence(self):
        self.assertEqual(
            classify_cross_source_difference(
                definition_mismatch=True,
                price_mismatch=True,
                period_boundary_mismatch=True,
                coverage_mismatch=True,
            ),
            ("RETURN_DEFINITION_MISMATCH", ("SOURCE_COVERAGE_MISMATCH", "PERIOD_BOUNDARY_MISMATCH", "PRICE_REVISION")),
        )
        self.assertEqual(
            classify_cross_source_difference(
                definition_mismatch=False,
                price_mismatch=True,
                period_boundary_mismatch=False,
                coverage_mismatch=False,
            )[0],
            "PRICE_REVISION",
        )
        self.assertEqual(
            classify_cross_source_difference(
                definition_mismatch=False,
                price_mismatch=False,
                period_boundary_mismatch=True,
                coverage_mismatch=True,
            ),
            ("PERIOD_BOUNDARY_MISMATCH", ("SOURCE_COVERAGE_MISMATCH",)),
        )
        self.assertEqual(
            classify_cross_source_difference(
                definition_mismatch=False,
                price_mismatch=False,
                period_boundary_mismatch=False,
                coverage_mismatch=True,
            ),
            ("SOURCE_COVERAGE_MISMATCH", ()),
        )
        self.assertEqual(
            classify_cross_source_difference(
                definition_mismatch=False,
                price_mismatch=False,
                period_boundary_mismatch=False,
                coverage_mismatch=False,
            ),
            ("UNEXPLAINED_DIFFERENCE", ()),
        )

    def test_anomaly_fingerprint_is_stable_and_change_sensitive(self):
        evidence = [
            {
                "series_id": "WIND::8841431.WI",
                "sign": 1.0,
                "close_start": 550000.0,
                "close_end": 551472.71,
            },
            {
                "series_id": "WIND::H00985.CSI",
                "sign": -1.0,
                "close_start": 6700.0,
                "close_end": 6776.4783,
            },
        ]
        kwargs = dict(
            factor_code="MICROCAP",
            construction_version="v2.1-factor-series-1.0",
            factor_definition_version="v2.1-factor-catalog-1.1",
            rule_version="2.1.2",
            check_code="ANOM002",
            detection_method="rolling_robust_mad_z",
            observation_date="2024-02-08",
            period_label="2024-02-08",
            original_return=-0.2270621686096843,
            metric_name="rolling_robust_z",
            metric_value=-11.06844633052909,
            detection_parameters={"window": 52, "threshold": 5.0},
            raw_evidence=evidence,
        )
        first = build_anomaly_fingerprint(**kwargs)
        reordered = dict(kwargs)
        reordered["raw_evidence"] = list(reversed(evidence))
        reordered["detection_parameters"] = {
            "threshold": 5.0,
            "window": 52,
        }
        self.assertEqual(first, build_anomaly_fingerprint(**reordered))
        changed_return = dict(kwargs)
        changed_return["original_return"] = -0.20
        self.assertNotEqual(first, build_anomaly_fingerprint(**changed_return))
        changed_rule = dict(kwargs)
        changed_rule["rule_version"] = "2.1.3"
        self.assertNotEqual(first, build_anomaly_fingerprint(**changed_rule))
        changed_definition = dict(kwargs)
        changed_definition["factor_definition_version"] = "v2.1-factor-catalog-2.0"
        self.assertNotEqual(
            first, build_anomaly_fingerprint(**changed_definition)
        )
        changed_factor = dict(kwargs)
        changed_factor["factor_code"] = "SIZE"
        self.assertNotEqual(first, build_anomaly_fingerprint(**changed_factor))
        changed_observation = dict(kwargs)
        changed_observation["observation_date"] = "2024-02-15"
        self.assertNotEqual(
            first, build_anomaly_fingerprint(**changed_observation)
        )
        changed_construction = dict(kwargs)
        changed_construction["construction_version"] = "v2.1-factor-series-2.0"
        self.assertNotEqual(
            first, build_anomaly_fingerprint(**changed_construction)
        )
        self.assertEqual(first, build_anomaly_fingerprint(**kwargs))
        self.assertNotEqual(
            build_anomaly_fingerprint(**kwargs),
            build_anomaly_fingerprint(**changed_construction),
        )

    def test_admission_request_and_result_contract(self):
        request = ResearchAdmissionRequest(
            "MARKET", "2026-12-17", "formal"
        )
        self.assertEqual(request.research_mode, "FORMAL")
        with self.assertRaises(ValueError):
            ResearchAdmissionRequest("MARKET", "2026-12-17", "INVALID")
        result = ResearchAdmissionResult(
            admission_status="PROHIBITED",
            quality_status="FAIL",
            reason_codes=("FRESHNESS_FAIL",),
            as_of_date="2026-12-17",
            quality_snapshot_id=None,
            rule_version="2.1.2",
            factor_type="PROXY",
            definition_status="CONFIRMED",
            series_status="GENERATED",
            research_mode="EXPLORATORY",
        )
        payload = result.as_dict()
        self.assertEqual(payload["admission_status"], "PROHIBITED")
        self.assertEqual(payload["reason_codes"], ["FRESHNESS_FAIL"])
        self.assertEqual(payload["research_mode"], "EXPLORATORY")


if __name__ == "__main__":
    unittest.main()
