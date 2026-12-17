import sqlite3
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from portfolio_system.factor_asof import run_as_of_checks
from portfolio_system.factor_quality_engine import (
    _load_reference_calendar,
    get_quality_run,
    run_quality_checks,
)
from portfolio_system.factor_quality_specs import factor_quality_spec
from portfolio_system.factor_series import build_core_factor_series
from portfolio_system.tests.test_factor_series import (
    create_database,
    insert_market_data,
)


class FactorAsOfTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "factor_asof.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_reference_calendar_excludes_incomplete_and_future_periods(self):
        create_database(self.db)
        fridays = list(
            pd.date_range("2021-01-01", periods=55, freq="W-FRI")
        )
        as_of = fridays[-1] + pd.Timedelta(days=6)  # Thursday of next week
        current_week_partial = as_of
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            insert_market_data(
                conn,
                [*fridays, current_week_partial],
                [*fridays, current_week_partial],
            )
            before = _load_reference_calendar(
                conn, "WIND::H00985.CSI", as_of
            )
            labels_before = list(before["weekly"]["period_label"])
            self.assertEqual(labels_before[-1], fridays[-1].strftime("%Y-%m-%d"))
            self.assertTrue(all(label <= as_of.strftime("%Y-%m-%d") for label in labels_before))
            self.assertEqual(
                before["source_metadata"]["as_of_date"],
                as_of.strftime("%Y-%m-%d"),
            )

            future_friday = as_of + pd.Timedelta(days=1)
            future_next = future_friday + pd.Timedelta(days=7)
            for date in (future_friday, future_next):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO market_series(
                      series_id,trade_date,return_value,close_value,source,
                      frequency,metadata_json
                    ) VALUES(?,?,?,?,?,?,?)
                    """,
                    (
                        "WIND::H00985.CSI",
                        date.strftime("%Y-%m-%d"),
                        None,
                        100.0,
                        "TEST",
                        "weekly",
                        "{}",
                    ),
                )
            conn.commit()
            after = _load_reference_calendar(
                conn, "WIND::H00985.CSI", as_of
            )
            self.assertEqual(
                list(after["weekly"]["period_label"]), labels_before
            )
        finally:
            conn.close()

    def test_engine_excludes_current_incomplete_factor_period_and_reports_asof_evidence(self):
        create_database(self.db)
        fridays = list(
            pd.date_range("2021-06-04", periods=60, freq="W-FRI")
        )
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            insert_market_data(conn, fridays, fridays)
            conn.commit()
        finally:
            conn.close()
        build_core_factor_series(db=self.db)
        as_of = fridays[-1] - pd.Timedelta(days=1)  # Thursday
        previous_week = fridays[-2]
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                """
                UPDATE factor_return_series
                SET observation_date=?, period_end=?, available_at=?
                WHERE factor_code='MARKET' AND observation_date=?
                  AND is_primary=1
                """,
                (
                    as_of.strftime("%Y-%m-%d"),
                    as_of.strftime("%Y-%m-%d"),
                    as_of.strftime("%Y-%m-%d"),
                    fridays[-1].strftime("%Y-%m-%d"),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        result = run_quality_checks(
            check_type="SINGLE_FACTOR",
            factor_codes=["MARKET"],
            as_of_date=as_of,
            db=self.db,
            benchmark_db=Path(self.tmp.name) / "missing.db",
        )
        summary = result["report"]["factors"]["MARKET"]
        self.assertEqual(
            summary["latest_observation_date"],
            previous_week.strftime("%Y-%m-%d"),
        )
        self.assertEqual(
            summary["as_of_evidence_status"],
            "INSUFFICIENT_ASOF_EVIDENCE",
        )
        run = get_quality_run(result["quality_run_id"], db=self.db)
        by_code = {
            item["check_code"]: item
            for item in run["checks"]
            if item["factor_code"] == "MARKET"
        }
        self.assertEqual(by_code["ASOF001"]["result_status"], "PASS")
        asof002 = by_code["ASOF002"]
        self.assertEqual(asof002["result_status"], "WARNING")
        details = asof002["details"]
        self.assertEqual(
            details["as_of_evidence_status"],
            "INSUFFICIENT_ASOF_EVIDENCE",
        )
        self.assertIn(
            "INSUFFICIENT_ASOF_EVIDENCE", details["reason_codes"]
        )
        self.assertIn(
            "FACTOR_REVISION_HISTORY_UNAVAILABLE",
            details["mandatory_gaps"],
        )
        self.assertIn(
            "FACTOR_INGESTED_AFTER_AS_OF", details["mandatory_gaps"]
        )
        factor_series = details["factor_series"]
        self.assertTrue(
            factor_series["field_presence"]["available_at"]
        )
        self.assertTrue(
            factor_series["field_presence"]["ingested_at"]
        )
        self.assertFalse(
            factor_series["field_presence"]["revision_at"]
        )
        self.assertGreater(
            factor_series["ingested_at"]["rows_after_as_of"], 0
        )
        self.assertTrue(
            all(
                item["available_at_provenance"]
                == "POLICY_DERIVED_FROM_MARKET_SERIES_CATALOG"
                for item in details["governed_inputs"]
            )
        )
        self.assertFalse(details["candidate_reference_source"]["supports_strict_asof_proof"])
        run_tail = run
        self.assertEqual(
            run_tail["report_json"]["as_of_evidence_status"],
            "INSUFFICIENT_ASOF_EVIDENCE",
        )

    def test_engine_excludes_factor_rows_available_after_as_of(self):
        create_database(self.db)
        fridays = list(
            pd.date_range("2021-06-04", periods=60, freq="W-FRI")
        )
        conn = sqlite3.connect(self.db)
        try:
            insert_market_data(conn, fridays, fridays)
            conn.commit()
        finally:
            conn.close()
        build_core_factor_series(db=self.db)
        as_of = fridays[-1]
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                """
                UPDATE factor_return_series
                SET available_at=?
                WHERE factor_code='MARKET' AND observation_date=?
                  AND is_primary=1
                """,
                (
                    (as_of + pd.Timedelta(days=3)).strftime("%Y-%m-%d"),
                    as_of.strftime("%Y-%m-%d"),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        result = run_quality_checks(
            check_type="SINGLE_FACTOR",
            factor_codes=["MARKET"],
            as_of_date=as_of,
            db=self.db,
            benchmark_db=Path(self.tmp.name) / "missing.db",
        )
        self.assertEqual(
            result["report"]["factors"]["MARKET"][
                "latest_observation_date"
            ],
            fridays[-2].strftime("%Y-%m-%d"),
        )

    def test_asof001_detects_future_period_labels(self):
        create_database(self.db)
        dates = list(
            pd.date_range("2021-01-01", periods=10, freq="W-FRI")
        )
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            insert_market_data(conn, dates, dates)
            conn.commit()
            as_of = pd.Timestamp("2021-02-25")  # Thursday
            rows = [
                {
                    "observation_date": "2021-02-25",
                    "available_at": "2021-02-25",
                    "ingested_at": "2021-02-25",
                    "period_label": "2021-02-26",
                }
            ]
            reference = pd.DataFrame(
                {
                    "period_label": ["2021-02-26"],
                    "period_end": [pd.Timestamp("2021-02-25")],
                    "available_at": [pd.Timestamp("2021-02-25")],
                }
            )
            results = run_as_of_checks(
                conn,
                "MARKET",
                rows,
                {"weekly": reference, "source_series_id": "WIND::H00985.CSI"},
                as_of,
                spec=factor_quality_spec("MARKET"),
                benchmark_db=Path(self.tmp.name) / "missing.db",
            )
            by_code = {item.check_code: item for item in results}
            self.assertEqual(by_code["ASOF001"].result_status, "FAIL")
            details = by_code["ASOF001"].details
            self.assertEqual(
                details["factor_violation_counts"][
                    "period_label_after_as_of"
                ],
                1,
            )
            self.assertEqual(
                details["reference_period_label_after_as_of"], 1
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
