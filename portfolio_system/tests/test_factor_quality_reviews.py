import sqlite3
import tempfile
import unittest
from pathlib import Path

from portfolio_system.factor_quality_governance import (
    build_anomaly_fingerprint,
)
from portfolio_system.factor_quality_reviews import (
    current_anomaly_review_status,
    latest_anomaly_review,
    list_anomaly_reviews,
    record_anomaly_review,
)
from portfolio_system.tests.test_factor_series import create_database


class FactorQualityReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "reviews.db"
        create_database(self.db)
        self.conn = sqlite3.connect(self.db)
        self.conn.execute("PRAGMA foreign_keys=ON")
        cursor = self.conn.execute(
            """
            INSERT INTO factor_quality_runs(
              run_id,factor_code,check_type,as_of_date,rule_version,
              status,started_at
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                None,
                "MICROCAP",
                "FULL",
                "2026-12-17",
                "2.1.2",
                "SUCCESS",
                "2026-12-17T00:00:00+08:00",
            ),
        )
        self.quality_run_id = int(cursor.lastrowid)
        self.conn.commit()
        self.common = dict(
            factor_code="MICROCAP",
            quality_run_id=self.quality_run_id,
            check_code="ANOM002",
            observation_date="2024-02-08",
            original_return=-0.2270621686096843,
            rule_version="2.1.2",
            construction_version="v2.1-factor-series-1.0",
            factor_definition_version="v2.1-factor-catalog-1.1",
            detection_method="rolling_robust_mad_z",
            period_label="2024-02-08",
            metric_name="rolling_robust_z",
            metric_value=-11.06844633052909,
            threshold=5.0,
            history_window={"window": 52, "min_periods": 26},
            raw_evidence=[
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
            ],
        )

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_reviews_are_append_only_and_linked_to_quality_run(self):
        first = record_anomaly_review(self.conn, **self.common)
        self.assertEqual(first["review_status"], "PENDING_REVIEW")
        self.assertEqual(first["quality_run_id"], self.quality_run_id)
        self.assertIsNone(first["previous_review_id"])
        self.assertEqual(
            current_anomaly_review_status(
                self.conn,
                factor_code="MICROCAP",
                anomaly_fingerprint=first["anomaly_fingerprint"],
            ),
            "PENDING_REVIEW",
        )
        second = record_anomaly_review(
            self.conn,
            **self.common,
            review_status="CONFIRMED_MARKET_EVENT",
            reviewer="analyst",
            review_note="confirmed against market history",
        )
        self.assertEqual(second["anomaly_fingerprint"], first["anomaly_fingerprint"])
        self.assertEqual(second["previous_review_id"], first["id"])
        self.assertEqual(
            latest_anomaly_review(
                self.conn,
                factor_code="MICROCAP",
                anomaly_fingerprint=first["anomaly_fingerprint"],
            )["review_status"],
            "CONFIRMED_MARKET_EVENT",
        )
        history = list_anomaly_reviews(
            self.conn,
            factor_code="MICROCAP",
            anomaly_fingerprint=first["anomaly_fingerprint"],
        )
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["review_status"], "PENDING_REVIEW")
        self.assertEqual(
            history[1]["previous_review_id"], history[0]["id"]
        )

    def test_review_rows_cannot_be_updated_or_deleted(self):
        review = record_anomaly_review(self.conn, **self.common)
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute(
                """
                UPDATE factor_quality_anomaly_reviews
                SET review_status='UNRESOLVED' WHERE id=?
                """,
                (review["id"],),
            )
        self.conn.rollback()
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute(
                "DELETE FROM factor_quality_anomaly_reviews WHERE id=?",
                (review["id"],),
            )
        self.conn.rollback()
        self.assertEqual(
            len(
                list_anomaly_reviews(
                    self.conn,
                    factor_code="MICROCAP",
                    anomaly_fingerprint=review["anomaly_fingerprint"],
                )
            ),
            1,
        )

    def test_fingerprint_is_exposed_and_rule_change_creates_new_identity(self):
        review = record_anomaly_review(self.conn, **self.common)
        expected = build_anomaly_fingerprint(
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
            detection_parameters={
                "history_window": {"window": 52, "min_periods": 26},
                "threshold": 5.0,
            },
            raw_evidence=self.common["raw_evidence"],
        )
        self.assertEqual(review["anomaly_fingerprint"], expected)
        changed = dict(self.common)
        changed["rule_version"] = "2.1.3"
        newer = record_anomaly_review(self.conn, **changed)
        self.assertNotEqual(
            newer["anomaly_fingerprint"], review["anomaly_fingerprint"]
        )
        self.assertIsNone(newer["previous_review_id"])

    def test_same_anomaly_across_quality_runs_keeps_fingerprint(self):
        first = record_anomaly_review(self.conn, **self.common)
        cursor = self.conn.execute(
            """
            INSERT INTO factor_quality_runs(
              run_id,factor_code,check_type,as_of_date,rule_version,
              status,started_at
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                None,
                "MICROCAP",
                "FULL",
                "2026-12-18",
                "2.1.3",
                "SUCCESS",
                "2026-12-18T00:00:00+08:00",
            ),
        )
        second_run_id = int(cursor.lastrowid)
        self.conn.commit()
        changed = dict(self.common)
        changed["quality_run_id"] = second_run_id
        second = record_anomaly_review(self.conn, **changed)
        self.assertEqual(
            second["anomaly_fingerprint"],
            first["anomaly_fingerprint"],
        )
        self.assertEqual(second["previous_review_id"], first["id"])
        self.assertNotEqual(second["quality_run_id"], first["quality_run_id"])

    def test_review_validation(self):
        with self.assertRaises(ValueError):
            record_anomaly_review(
                self.conn,
                **self.common,
                review_status="UNKNOWN_STATUS",
            )
        with self.assertRaises(ValueError):
            record_anomaly_review(
                self.conn,
                **self.common,
                review_status="CONFIRMED_DATA_ERROR",
                reviewer=None,
            )
        missing_run = dict(self.common)
        missing_run["quality_run_id"] = 999999
        with self.assertRaises(ValueError):
            record_anomaly_review(self.conn, **missing_run)
        wrong_factor = dict(self.common)
        wrong_factor["factor_code"] = "MARKET"
        with self.assertRaises(ValueError):
            record_anomaly_review(self.conn, **wrong_factor)


if __name__ == "__main__":
    unittest.main()
