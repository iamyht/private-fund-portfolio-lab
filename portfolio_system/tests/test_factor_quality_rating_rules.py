import json
import tempfile
import unittest
from pathlib import Path

from portfolio_system.factor_quality_governance import (
    ANOMALY_REVIEW_STATUSES,
    DEFAULT_ANOMALY_REVIEW_STATUS,
)
from portfolio_system.tests.factor_perturbation_support import (
    build_fixture,
    copy_case,
    quality_snapshot,
)


ROOT = Path(__file__).resolve().parents[2]
RUNTIME_RULE_FILE = (
    ROOT
    / "portfolio_system"
    / "config"
    / "factor_quality_rating_rules_v2_1_5.json"
)
PHASE_RULE_FILE = (
    ROOT
    / "V2.1_PHASE2B3C3"
    / "rating_rules"
    / "factor_quality_rating_rules_v2_1_5.json"
)


def _load_rule_file(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class FactorQualityRatingRuleConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = _load_rule_file(RUNTIME_RULE_FILE)
        cls.tempdir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tempdir.cleanup)
        fixture = build_fixture(Path(cls.tempdir.name) / "fixture")
        db, benchmark_db = copy_case(fixture, Path(cls.tempdir.name) / "case")
        cls.actual_quality = quality_snapshot(
            db, benchmark_db, fixture.as_of
        )

    def _standard_rules(self) -> list[dict]:
        result = []
        for key in (
            "hard_fail_rules",
            "evidence_rules",
            "warning_rules",
            "pass_rules",
            "na_rules",
        ):
            result.extend(self.rules[key])
        return result

    def _rules_by_id(self) -> dict[str, dict]:
        rules = {}
        for key in (
            "hard_fail_rules",
            "evidence_rules",
            "warning_rules",
            "pass_rules",
            "na_rules",
        ):
            for rule in self.rules[key]:
                self.assertNotIn(rule["rule_id"], rules)
                rules[rule["rule_id"]] = rule
        return rules

    def test_rule_file_copies_are_identical(self):
        self.assertEqual(
            RUNTIME_RULE_FILE.read_bytes(), PHASE_RULE_FILE.read_bytes()
        )

    def test_rule_versions_and_state_priority(self):
        self.assertEqual(self.rules["rating_rule_version"], "2.1.5")
        self.assertEqual(self.rules["quality_rule_baseline"], "2.1.4")
        self.assertEqual(
            self.rules["known_quality_rule_versions"], ["2.1.4"]
        )
        self.assertEqual(self.rules["max_known_quality_rule_version"], "2.1.4")
        self.assertEqual(
            self.rules["version_roles"]["quality_rule_version"]["version"],
            "2.1.4",
        )
        self.assertEqual(
            self.rules["version_roles"]["rating_rule_version"]["version"],
            "2.1.5",
        )
        self.assertEqual(
            self.rules["compatible_quality_rule_versions"], ["2.1.4"]
        )
        self.assertEqual(
            self.rules["rating_states"],
            ["PASS", "WARNING", "FAIL", "UNASSESSED"],
        )
        self.assertEqual(
            self.rules["rating_priority"],
            ["FAIL", "UNASSESSED", "WARNING", "PASS"],
        )
        self.assertEqual(
            [row["rating"] for row in self.rules["aggregation"]["matrix"]],
            ["FAIL", "UNASSESSED", "WARNING", "PASS"],
        )
        self.assertTrue(
            self.rules["aggregation"]["confirmed_data_error_priority"]
        )
        self.assertEqual(
            self.rules["aggregation"]["empty_applicable_checks"],
            "UNASSESSED",
        )

    def test_actual_quality_check_catalog_matches_rule_catalog(self):
        actual_checks = self.actual_quality["checks"]
        actual_codes = {item["check_code"] for item in actual_checks}
        self.assertEqual(
            actual_codes, set(self.rules["check_catalog"])
        )
        self.assertEqual(
            actual_codes, set(self.rules["check_status_matrix"])
        )
        self.assertEqual(
            set(self.rules["check_catalog"]),
            set(self.rules["check_status_matrix"]),
        )
        dimension_codes = {
            code
            for codes in self.rules["quality_dimensions"].values()
            for code in codes
        }
        self.assertEqual(actual_codes, dimension_codes)
        self.assertEqual(len(actual_checks), 120)
        self.assertEqual(len({item["factor_code"] for item in actual_checks}), 5)

    def test_all_possible_check_statuses_have_explicit_rules(self):
        for check_code, catalog in self.rules["check_catalog"].items():
            self.assertEqual(
                set(self.rules["check_status_matrix"][check_code]),
                set(catalog["possible_result_statuses"]),
                check_code,
            )

    def test_rule_references_and_required_fields_are_complete(self):
        rules = self._rules_by_id()
        required = {
            "rule_id",
            "rule_family",
            "check_code",
            "result_status",
            "severity",
            "evidence_condition",
            "reason_code",
            "rating_effect",
            "research_mode",
            "effective_from",
            "effective_to",
        }
        for rule in rules.values():
            self.assertTrue(required.issubset(rule), rule["rule_id"])
            self.assertEqual(rule["research_mode"], "NOT_USED_IN_C3")
            self.assertEqual(rule["effective_from"], "2.1.5")
            self.assertIsNone(rule["effective_to"])
            self.assertIn(
                rule["evidence_condition"], self.rules["condition_catalog"]
            )
            self.assertIn(rule["rating_effect"], {"NONE", "WARNING", "FAIL", "UNASSESSED"})
            self.assertIn(
                rule["evidence_status"],
                self.rules["evidence_status_levels"],
            )
            self.assertIn(rule["severity"], self.rules["severity_levels"])

        allowed_refs = set(rules) | {
            self.rules["anomaly_review_policy"]["evaluation_id"]
        }
        for mapping in self.rules["check_status_matrix"].values():
            for refs in mapping.values():
                for rule_id in refs:
                    self.assertIn(rule_id, allowed_refs)
        for check_code, mapping in self.rules["check_status_matrix"].items():
            for status, refs in mapping.items():
                for rule_id in refs:
                    rule = rules.get(rule_id)
                    if rule is None:
                        continue
                    rule_codes = rule["check_code"]
                    if rule_codes == "*":
                        pass
                    elif isinstance(rule_codes, list):
                        self.assertIn(check_code, rule_codes)
                    else:
                        self.assertEqual(rule_codes, check_code)
                    rule_statuses = rule["result_status"]
                    if rule_statuses == "*":
                        pass
                    elif isinstance(rule_statuses, list):
                        self.assertIn(status, rule_statuses)
                    else:
                        self.assertEqual(rule_statuses, status)
        for effect in self.rules["anomaly_review_policy"][
            "semantic_status_effects"
        ].values():
            self.assertIn(
                effect["evidence_condition"],
                self.rules["condition_catalog"],
            )
            self.assertIn(effect["rating_effect"], {"NONE", "WARNING", "FAIL", "UNASSESSED"})
        self.assertIn("QF004", rules)
        self.assertIn("QF005", rules)

    def test_required_hard_fail_and_evidence_rules_are_defined(self):
        rules = self._rules_by_id()
        self.assertTrue({f"QF{i:03d}" for i in range(1, 12)}.issubset(rules))
        self.assertTrue(
            {"QF001", "QF002", "QF003", "QF004", "QF005", "QF006", "QF011"}
            .issubset({rule["rule_id"] for rule in self.rules["hard_fail_rules"]})
        )
        self.assertTrue(
            {"QF007", "QF008", "QF009", "QF010"}
            .issubset({rule["rule_id"] for rule in self.rules["evidence_rules"]})
        )

        self.assertEqual(rules["QF001"]["check_code"], ["ASOF001"])
        self.assertEqual(rules["QF001"]["result_status"], ["FAIL"])
        self.assertEqual(rules["QF002"]["check_code"], ["FRESH001"])
        self.assertEqual(rules["QF002"]["result_status"], ["FAIL"])
        self.assertEqual(rules["QF002"]["threshold_source"], "quality_rule_2.1.4")
        self.assertTrue(rules["QF002"]["do_not_downgrade_current_failures"])
        self.assertEqual(rules["QF003"]["check_code"], ["VAL001", "VAL002"])
        self.assertEqual(
            set(rules["QF006"]["check_code"]),
            {"CON001", "CON002", "CON003", "CON004", "CON005", "CON006"},
        )
        self.assertTrue(rules["QF006"]["no_unconditional_check_code_escalation"])
        self.assertEqual(
            rules["QF006"]["condition_parameters"]["CON001"]["required_status"],
            "WARNING",
        )
        self.assertEqual(
            set(rules["QF011"]["check_code"]),
            {"COV001", "COV003", "COV004", "COV005", "COV006"},
        )
        self.assertEqual(rules["QF011"]["threshold_source"], "quality_rule_2.1.4")
        self.assertIn("acceptance_note", rules["QF011"])
        for rule_id in ("QF007", "QF008", "QF009", "QF010"):
            self.assertEqual(rules[rule_id]["rating_effect"], "UNASSESSED")
            self.assertEqual(rules[rule_id]["evidence_status"], "INSUFFICIENT")

        self.assertEqual(
            self.rules["check_status_matrix"]["CON001"]["WARNING"],
            ["QF006", "QF007"],
        )
        self.assertEqual(
            self.rules["check_status_matrix"]["COV006"]["FAIL"],
            ["QF011", "QF007"],
        )
        self.assertEqual(
            self.rules["check_status_matrix"]["COV001"]["WARNING"],
            ["W-COV001", "QF007"],
        )
        self.assertEqual(
            self.rules["check_status_matrix"]["FRESH001"]["WARNING"],
            ["W-FRESH001", "QF007"],
        )

    def test_anomaly_review_vocabulary_and_effects(self):
        policy = self.rules["anomaly_review_policy"]
        self.assertEqual(
            set(policy["schema17_review_statuses"]),
            set(ANOMALY_REVIEW_STATUSES),
        )
        self.assertNotIn("CONFIRMED_VALID", policy["schema17_review_statuses"])
        self.assertEqual(
            policy["latest_review_lookup"]["missing_review_default"],
            DEFAULT_ANOMALY_REVIEW_STATUS,
        )
        effects = policy["semantic_status_effects"]
        self.assertEqual(
            set(effects),
            {
                "PENDING_REVIEW",
                "UNRESOLVED",
                "UNKNOWN_CAUSE",
                "CONFIRMED_DATA_ERROR",
                "CONFIRMED_MARKET_EVENT",
            },
        )
        self.assertEqual(effects["PENDING_REVIEW"]["rating_effect"], "WARNING")
        self.assertEqual(effects["UNRESOLVED"]["rating_effect"], "WARNING")
        self.assertEqual(
            effects["CONFIRMED_DATA_ERROR"]["rating_effect"], "FAIL"
        )
        self.assertEqual(
            effects["CONFIRMED_DATA_ERROR"]["additional_rule_id"], "QF005"
        )
        self.assertEqual(
            effects["CONFIRMED_MARKET_EVENT"]["rating_effect"], "NONE"
        )
        self.assertEqual(
            policy["semantic_aliases"]["CONFIRMED_VALID"][
                "persisted_schema17_status"
            ],
            "CONFIRMED_MARKET_EVENT",
        )
        self.assertFalse(
            policy["semantic_aliases"]["CONFIRMED_VALID"][
                "persisted_in_schema17"
            ]
        )
        self.assertEqual(
            effects["UNKNOWN_CAUSE"]["rating_effect"],
            "WARNING",
        )
        self.assertEqual(
            policy["mixed_candidate_precedence"][0],
            "CONFIRMED_DATA_ERROR",
        )
        self.assertEqual(
            policy["mixed_candidate_precedence"][1],
            "ANOMALY_REVIEW_EVIDENCE_INVALID",
        )
        self.assertEqual(
            self.rules["check_status_matrix"]["ANOM001"]["WARNING"],
            ["ANOMALY_REVIEW_POLICY"],
        )

    def test_evidence_and_na_policy(self):
        evidence = self.rules["evidence_policy"]
        self.assertEqual(
            evidence["asof_required_fields"],
            ["system_replay_available", "source_asof_evidence_complete"],
        )
        self.assertEqual(
            evidence["strict_historical_evidence_formula"],
            "system_replay_available AND source_asof_evidence_complete",
        )
        self.assertTrue(evidence["fields_must_be_independent"])
        self.assertTrue(evidence["no_merge_or_inference_between_fields"])
        self.assertEqual(
            evidence["strict_historical_evidence_matrix"],
            [
                {
                    "system_replay_available": True,
                    "source_asof_evidence_complete": True,
                    "strict_historical_evidence": "COMPLETE",
                },
                {
                    "system_replay_available": True,
                    "source_asof_evidence_complete": False,
                    "strict_historical_evidence": "INSUFFICIENT",
                },
                {
                    "system_replay_available": False,
                    "source_asof_evidence_complete": True,
                    "strict_historical_evidence": "INSUFFICIENT",
                },
                {
                    "system_replay_available": False,
                    "source_asof_evidence_complete": False,
                    "strict_historical_evidence": "INSUFFICIENT",
                },
            ],
        )
        self.assertEqual(
            self.rules["check_status_matrix"]["ASOF002"],
            {
                "PASS": ["PASS_ASOF002_STRICT", "QF008"],
                "WARNING": ["QF008"],
            },
        )
        self.assertEqual(
            evidence["na_policy"]["legal_na_check_codes"],
            ["SRC001", "SRC002", "SRC003"],
        )
        self.assertTrue(evidence["na_policy"]["requires_reason"])
        self.assertEqual(
            evidence["na_policy"]["nonlegal_na_rule_id"], "QF007"
        )
        self.assertEqual(
            self.rules["check_status_matrix"]["SRC001"]["NA"],
            ["NA_LEGAL_REFERENCE", "QF007"],
        )
        for check_code, catalog in self.rules["check_catalog"].items():
            self.assertEqual(
                catalog["legal_na"],
                check_code in {"SRC001", "SRC002", "SRC003"},
            )
        self.assertEqual(
            self.rules["quality_run_policy"]["na_without_reason"]["rule_id"],
            "QF007",
        )
        self.assertEqual(
            self.rules["quality_run_policy"][
                "required_asof_evidence_field_missing"
            ]["rule_id"],
            "QF008",
        )
        self.assertEqual(
            evidence["coverage_evidence"]["threshold_source"],
            "quality_rule_2.1.4",
        )

    def test_quality_run_and_batch_policies(self):
        policy = self.rules["quality_run_policy"]
        self.assertEqual(
            policy["quality_run_not_found"]["action"],
            "REJECT_RATING_REQUEST",
        )
        self.assertEqual(
            policy["factor_without_generated_series"]["rating"],
            "UNASSESSED",
        )
        self.assertEqual(
            policy["factor_without_generated_series"]["rule_id"], "QF009"
        )
        self.assertEqual(
            policy["unknown_check_code"]["reason_code"], "UNKNOWN_CHECK_RULE"
        )
        self.assertEqual(
            policy["unexpected_result_status"]["reason_code"],
            "UNEXPECTED_CHECK_STATUS",
        )
        self.assertEqual(
            policy["condition_not_met"]["rule_id"], "QF007"
        )
        self.assertEqual(
            policy["condition_not_met"]["reason_code"],
            "CHECK_EVIDENCE_INSUFFICIENT",
        )
        self.assertEqual(
            policy["data_digest_mismatch"]["rating"],
            "UNASSESSED",
        )
        self.assertTrue(
            "factor_catalog.quality_status" in policy["never_use_as_rating_input"]
        )
        batch = self.rules["batch_policy"]
        self.assertTrue(batch["identify_all_catalog_factors"])
        self.assertEqual(batch["factor_without_series_or_checks"], "UNASSESSED")
        self.assertEqual(
            batch["run_statuses"], ["SUCCESS", "PARTIAL", "FAILED"]
        )
        self.assertEqual(
            self.rules["quality_run_policy"]["quality_run_not_success"]["rule_id"],
            "QF009",
        )
        self.assertEqual(
            self.rules["quality_run_policy"]["factor_definition_provenance_missing"][
                "rule_id"
            ],
            "QF010",
        )
        self.assertEqual(
            self.rules["quality_run_policy"]["quality_run_as_of_mismatch"][
                "rule_id"
            ],
            "QF010",
        )
        self.assertEqual(
            self.rules["quality_run_policy"]["factor_calculation_error"][
                "reason_code"
            ],
            "RATING_CALCULATION_ERROR",
        )
        requirement = policy["quality_run_id_requirement"]
        self.assertEqual(requirement["type"], "integer factor_quality_runs.id")
        self.assertTrue(requirement["must_reference_existing_run"])
        self.assertTrue(requirement["no_virtual_or_synthetic_run_id"])
        self.assertEqual(
            policy["quality_run_factor_mismatch"]["action"],
            "REJECT_RATING_REQUEST",
        )
        self.assertEqual(
            policy["quality_run_factor_mismatch"]["reason_code"],
            "QUALITY_RUN_FACTOR_MISMATCH",
        )
        self.assertEqual(
            policy["quality_run_batch_scope_mismatch"]["action"],
            "REJECT_RATING_REQUEST",
        )
        self.assertEqual(
            policy["check_rule_version_mismatch"]["rating"],
            "UNASSESSED",
        )
        self.assertEqual(
            policy["check_rule_version_mismatch"]["rule_id"],
            "QF010",
        )
        self.assertEqual(
            policy["check_rule_version_mismatch"]["reason_code"],
            "CHECK_RULE_VERSION_MISMATCH",
        )
        self.assertIn(
            "factor_code must be null",
            batch["quality_run_scope_requirement"],
        )
        self.assertEqual(
            batch["quality_run_scope_mismatch"]["reason_code"],
            "QUALITY_RUN_SCOPE_MISMATCH",
        )
        self.assertEqual(
            self.rules["aggregation"]["count_semantics"][
                "missing_checks_counted_in_counts"
            ],
            False,
        )
        self.assertEqual(
            self.rules["output_contract"]["quality_run_id_type"],
            "integer factor_quality_runs.id",
        )
        self.assertEqual(
            self.rules["output_contract"]["rating_reasons_shape"],
            "array of objects {reason_code, message}",
        )
        self.assertEqual(
            self.rules["output_contract"]["review_evidence_fields"],
            [
                "fingerprint",
                "review_id",
                "review_status",
                "reviewer",
                "reviewed_at",
                "evidence_reference",
                "reason_code",
                "review_version",
            ],
        )

    def test_coverage_hard_fail_requires_complete_evidence(self):
        matrix = self.rules["check_status_matrix"]
        for check_code in ("COV001", "COV003", "COV004", "COV005", "COV006"):
            self.assertEqual(matrix[check_code]["FAIL"][0], "QF011")
            self.assertIn("QF007", matrix[check_code]["FAIL"])
        self.assertEqual(matrix["COV006"]["FAIL"], ["QF011", "QF007"])
        self.assertEqual(
            matrix["COV001"]["WARNING"], ["W-COV001", "QF007"]
        )
        self.assertNotIn("FAIL", matrix["COV002"])
        self.assertNotIn("WARNING", matrix["COV005"])

        rules = self._rules_by_id()
        for rule_id in (
            "W-COV001",
            "W-COV002",
            "W-COV003",
            "W-COV004",
            "W-COV006",
        ):
            self.assertEqual(
                rules[rule_id]["evidence_condition"],
                "coverage_warning_evidence_complete",
            )
        qf011 = rules["QF011"]
        self.assertEqual(
            set(qf011["check_code"]),
            {"COV001", "COV003", "COV004", "COV005", "COV006"},
        )
        self.assertEqual(qf011["threshold_source"], "quality_rule_2.1.4")
        self.assertIn("COV006", qf011["condition_parameters"])
        self.assertIn(
            "参考日历完整",
            qf011["condition_parameters"]["COV006"]["required_evidence"],
        )
        self.assertIn(
            "COV006",
            self.rules["condition_catalog"][
                "coverage_hard_failure_with_complete_evidence"
            ],
        )

    def test_continuity_qf006_is_conditional_on_deterministic_evidence(self):
        rules = self._rules_by_id()
        matrix = self.rules["check_status_matrix"]
        self.assertEqual(
            matrix["CON001"]["WARNING"], ["QF006", "QF007"]
        )
        self.assertEqual(
            matrix["CON002"]["FAIL"], ["QF006", "QF007"]
        )
        qf006 = rules["QF006"]
        self.assertTrue(qf006["no_unconditional_check_code_escalation"])
        self.assertEqual(
            qf006["evidence_condition"],
            "sequence_integrity_deterministic_failure",
        )
        con001 = qf006["condition_parameters"]["CON001"]
        self.assertEqual(con001["required_status"], "WARNING")
        self.assertIn("duplicate_groups", con001["hard_when"])
        self.assertIn("COV003", con001["quality_2_1_4_note"])
        self.assertIn("W-COV003", con001["quality_2_1_4_note"])
        self.assertIn(
            "CON001", self.rules["condition_catalog"][
                "sequence_integrity_deterministic_failure"
            ]
        )
        self.assertNotIn("W-CON001", rules)

    def test_anomaly_review_as_of_cutoff_and_field_contract(self):
        policy = self.rules["anomaly_review_policy"]
        resolve = policy["resolve_function"]
        self.assertEqual(resolve["name"], "resolve_anomaly_review")
        self.assertEqual(
            resolve["signature"],
            "resolve_anomaly_review(fingerprint: str, as_of_date: date) -> AnomalyReviewResult",
        )
        cutoff = policy["as_of_cutoff"]
        self.assertEqual(cutoff["field"], "reviewed_at")
        self.assertIn("as_of_date", cutoff["comparison"])
        self.assertIn("Asia/Shanghai", cutoff["interpretation"])
        self.assertEqual(cutoff["future_reviews"], "IGNORE_NEVER_USE")
        self.assertEqual(cutoff["ordering"], "reviewed_at DESC, id DESC")
        lookup = policy["latest_review_lookup"]
        self.assertIn("reviewed_at", lookup["scope"])
        self.assertEqual(lookup["latest_eligible_review_invalid"], "UNASSESSED")
        self.assertTrue(
            lookup["review_association_validation"][
                "review_quality_run_must_exist"
            ]
        )
        self.assertIn(
            "chain",
            lookup["review_association_validation"]["previous_review_id_chain"],
        )
        self.assertTrue(policy["preserve_original_detection"])

        fields = policy["required_review_fields"]
        self.assertNotIn(
            "reviewer", fields["by_semantic_status"]["PENDING_REVIEW"]
        )
        for semantic_status in (
            "UNRESOLVED",
            "UNKNOWN_CAUSE",
            "CONFIRMED_DATA_ERROR",
            "CONFIRMED_MARKET_EVENT",
        ):
            self.assertIn(
                "reviewer",
                fields["by_semantic_status"][semantic_status],
            )
        self.assertIn("reviewed_at", fields["base"])
        self.assertIn("quality_run_id", fields["base"])
        self.assertEqual(
            policy["invalid_review_effect"]["rating"], "UNASSESSED"
        )
        self.assertEqual(
            policy["invalid_review_effect"]["rule_id"], "QF007"
        )
        self.assertEqual(
            policy["invalid_review_effect"]["evidence_condition"],
            "anomaly_review_evidence_incomplete",
        )
        missing_rule = policy["review_evidence_effect_rules"][-1]
        self.assertFalse(missing_rule["required_fields_complete"])
        self.assertEqual(missing_rule["rating_effect"], "UNASSESSED")
        self.assertIn(
            "核验记录",
            self.rules["condition_catalog"]["anomaly_review_evidence_incomplete"],
        )

    def test_qf005_structured_review_evidence_contract(self):
        policy = self.rules["anomaly_review_policy"]
        contract = policy["qf005_evidence_contract"]
        self.assertEqual(
            contract["required_fields"],
            [
                "fingerprint",
                "review_id",
                "review_status",
                "reviewer",
                "reviewed_at",
                "evidence_reference",
                "reason_code",
                "review_version",
            ],
        )
        self.assertEqual(
            contract["field_sources"],
            {
                "fingerprint": "factor_quality_anomaly_reviews.anomaly_fingerprint",
                "review_id": "factor_quality_anomaly_reviews.id",
                "review_status": "factor_quality_anomaly_reviews.review_status",
                "reviewer": "factor_quality_anomaly_reviews.reviewer",
                "reviewed_at": "factor_quality_anomaly_reviews.reviewed_at",
                "evidence_reference": "evidence_json.evidence_reference",
                "reason_code": "evidence_json.reason_code",
                "review_version": "evidence_json.review_version",
            },
        )
        self.assertEqual(
            contract["source_reason_codes"],
            ["CRITICAL_SOURCE_MISSING", "CRITICAL_SOURCE_UNVERIFIABLE"],
        )
        self.assertEqual(contract["review_status"], "CONFIRMED_DATA_ERROR")
        self.assertEqual(contract["rule_id"], "QF005")
        self.assertEqual(contract["additional_rule_id"], "QF004")
        self.assertTrue(contract["required_fields_complete_required"])
        self.assertTrue(contract["reviewed_at_within_as_of_cutoff_required"])
        rules = self._rules_by_id()
        self.assertEqual(
            rules["QF005"]["structured_review_evidence_contract"],
            "anomaly_review_policy.qf005_evidence_contract",
        )
        self.assertEqual(
            rules["QF005"]["source_reason_codes"],
            ["CRITICAL_SOURCE_MISSING", "CRITICAL_SOURCE_UNVERIFIABLE"],
        )

    def test_digest_includes_review_evidence_used_for_rating(self):
        digest = self.rules["digest_policy"]
        self.assertIn("anomaly_review_evidence", digest["factor_input_fields"])
        self.assertTrue(digest["review_inputs_included"])
        for field in (
            "reviewed_at_cutoff_used",
            "eligible_review_id",
            "reviewer",
            "reviewed_at",
            "evidence_reference",
            "reason_code",
            "review_version",
        ):
            self.assertIn(field, digest["review_input_fields"])
        self.assertIn(
            "reviewed_at",
            digest["review_note"],
        )
