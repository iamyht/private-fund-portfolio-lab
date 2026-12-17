"""C3-1 calculation-level state transition tests (T329-T335).

The actual rating-run persistence and immutability triggers are covered by
C3-2.  These tests prove that the pure calculation engine produces the
correct state when a new quality run is evaluated, while the historical run
remains calculable with an unchanged result.
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from portfolio_system.factor_quality_rating import (
    RATING_RULES_DIR,
    calculate_factor_quality_rating,
)
from portfolio_system.tests.factor_rating_support import (
    add_quality_run,
    fresh_case,
    rating_template,
    set_asof_evidence,
    update_check,
)


MARKET = "MARKET"


def _strip_generated_at(value):
    if isinstance(value, dict):
        return {
            key: _strip_generated_at(item)
            for key, item in value.items()
            if key != "generated_at"
        }
    if isinstance(value, list):
        return [_strip_generated_at(item) for item in value]
    return value


class RatingStateTransitionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.template = rating_template()
        self.db = fresh_case(Path(self._tmp.name))
        self.as_of = self.template.as_of
        self.old_run = self.template.quality_run_id

    def rating(self, run_id: int, **kwargs) -> dict:
        return calculate_factor_quality_rating(
            MARKET,
            self.as_of,
            run_id,
            db=self.db,
            **kwargs,
        )

    def silence_anomalies(self, run_id: int) -> None:
        update_check(
            self.db,
            MARKET,
            "ANOM002",
            quality_run_id=run_id,
            status="PASS",
            details={
                "candidate_anomalies": [],
                "candidate_error_count": 0,
            },
        )

    def clean_asof(self, run_id: int) -> None:
        set_asof_evidence(
            self.db,
            MARKET,
            status="PASS",
            system_replay_available=True,
            source_asof_evidence_complete=True,
            quality_run_id=run_id,
        )

    def make_pass(self, run_id: int) -> None:
        self.clean_asof(run_id)
        self.silence_anomalies(run_id)

    def make_fail(self, run_id: int) -> None:
        self.make_pass(run_id)
        update_check(
            self.db,
            MARKET,
            "FRESH001",
            quality_run_id=run_id,
            status="FAIL",
            details={"expected_periods_late": 5},
        )

    def make_warning(self, run_id: int) -> None:
        # Clean the ASOF evidence but leave the two anomaly candidates pending.
        self.clean_asof(run_id)

    def assert_old_unchanged(self, before: dict) -> None:
        after = self.rating(self.old_run)
        self.assertEqual(
            _strip_generated_at(before),
            _strip_generated_at(after),
        )

    # T329 ---------------------------------------------------------------
    def test_t329_unassessed_to_pass_in_new_run(self) -> None:
        set_asof_evidence(
            self.db,
            MARKET,
            status="WARNING",
            system_replay_available=False,
            source_asof_evidence_complete=False,
        )
        before = self.rating(self.old_run)
        self.assertEqual(before["rating"], "UNASSESSED")
        new_run = add_quality_run(self.db)
        self.make_pass(new_run)
        self.assertEqual(self.rating(new_run)["rating"], "PASS")
        self.assert_old_unchanged(before)

    # T330 ---------------------------------------------------------------
    def test_t330_pass_to_fail_in_new_run(self) -> None:
        self.silence_anomalies(self.old_run)
        before = self.rating(self.old_run)
        self.assertEqual(before["rating"], "PASS")
        new_run = add_quality_run(self.db)
        self.make_fail(new_run)
        new = self.rating(new_run)
        self.assertEqual(new["rating"], "FAIL")
        self.assertTrue(
            any(item["rule_id"] == "QF002" for item in new["hard_failures"])
        )
        self.assert_old_unchanged(before)

    # T331 ---------------------------------------------------------------
    def test_t331_pass_to_warning_in_new_run(self) -> None:
        self.silence_anomalies(self.old_run)
        before = self.rating(self.old_run)
        self.assertEqual(before["rating"], "PASS")
        new_run = add_quality_run(self.db)
        self.make_warning(new_run)
        new = self.rating(new_run)
        self.assertEqual(new["rating"], "WARNING")
        self.assertTrue(
            any(item["rule_id"] == "AR-PENDING-REVIEW" for item in new["warnings"])
        )
        self.assert_old_unchanged(before)

    # T332 ---------------------------------------------------------------
    def test_t332_warning_to_pass_in_new_run(self) -> None:
        before = self.rating(self.old_run)
        self.assertEqual(before["rating"], "WARNING")
        new_run = add_quality_run(self.db)
        self.make_pass(new_run)
        self.assertEqual(self.rating(new_run)["rating"], "PASS")
        self.assert_old_unchanged(before)

    # T333 ---------------------------------------------------------------
    def test_t333_fail_to_pass_in_new_run(self) -> None:
        self.make_fail(self.old_run)
        before = self.rating(self.old_run)
        self.assertEqual(before["rating"], "FAIL")
        new_run = add_quality_run(self.db)
        self.make_pass(new_run)
        self.assertEqual(self.rating(new_run)["rating"], "PASS")
        self.assert_old_unchanged(before)

    # T334 ---------------------------------------------------------------
    def test_t334_fail_to_unassessed_in_new_run(self) -> None:
        self.make_fail(self.old_run)
        before = self.rating(self.old_run)
        self.assertEqual(before["rating"], "FAIL")
        new_run = add_quality_run(self.db)
        # Do not repair ASOF002 evidence, and do not introduce a hard failure.
        new = self.rating(new_run)
        self.assertEqual(new["rating"], "UNASSESSED")
        self.assertEqual(new["hard_failures"], [])
        self.assertTrue(
            any(item["rule_id"] == "QF008" for item in new["evidence_gaps"])
        )
        self.assert_old_unchanged(before)

    # T335 ---------------------------------------------------------------
    def test_t335_rating_rule_version_change_keeps_old_quality_run(self) -> None:
        self.silence_anomalies(self.old_run)
        before = self.rating(self.old_run)
        new_run = add_quality_run(self.db)
        self.make_pass(new_run)
        with tempfile.TemporaryDirectory() as tmp:
            config = json.loads(
                (RATING_RULES_DIR / "factor_quality_rating_rules_v2_1_5.json")
                .read_text(encoding="utf-8")
            )
            updated = copy.deepcopy(config)
            updated["rating_rule_version"] = "2.1.6"
            updated["version_roles"]["rating_rule_version"]["version"] = "2.1.6"
            path = Path(tmp) / "factor_quality_rating_rules_v2_1_6.json"
            path.write_text(
                json.dumps(updated, ensure_ascii=False),
                encoding="utf-8",
            )
            new = self.rating(
                new_run,
                rating_rule_version="2.1.6",
                rules_path=path,
            )
            old_version = self.rating(new_run)
        self.assertEqual(new["rating"], "PASS")
        self.assertEqual(new["rating_rule_version"], "2.1.6")
        self.assertNotEqual(new["data_digest"], old_version["data_digest"])
        self.assert_old_unchanged(before)


if __name__ == "__main__":
    unittest.main()
