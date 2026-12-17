import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from portfolio_system.factor_quality_common import (
    REFERENCE_CALENDAR_BY_FACTOR,
    QUALITY_THRESHOLDS,
)
from portfolio_system.tests.factor_perturbation_support import (
    AS_OF_INDEX,
    build_fixture,
    copy_case,
    quality_snapshot,
    snapshot_without_run_id,
)


def _snapshot_core(snapshot):
    return snapshot_without_run_id(snapshot)


def _checks_by_code(snapshot):
    return {
        (item["factor_code"], item["check_code"]): item
        for item in snapshot["checks"]
    }


def _checks_without(snapshot, excluded_codes):
    excluded = set(excluded_codes)
    return [
        item
        for item in snapshot["checks"]
        if item["check_code"] not in excluded
    ]


def _add_column(conn, table, column, definition):
    columns = {
        row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')
    }
    if column not in columns:
        conn.execute(
            f'ALTER TABLE "{table}" ADD COLUMN "{column}" {definition}'
        )


def _insert_market_rows(conn, trade_date, closes):
    for series_id, close in closes.items():
        conn.execute(
            """
            INSERT OR REPLACE INTO market_series(
              series_id,trade_date,return_value,close_value,source,
              frequency,metadata_json
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                series_id,
                trade_date,
                None,
                float(close),
                "TEST",
                "weekly",
                "{}",
            ),
        )


def _append_factor_rows(conn, factor_codes, trade_date):
    for factor_code in factor_codes:
        row = conn.execute(
            """
            SELECT * FROM factor_return_series
            WHERE factor_code=? AND is_primary=1
            ORDER BY observation_date DESC, rowid DESC LIMIT 1
            """,
            (factor_code,),
        ).fetchone()
        if row is None:
            continue
        data = dict(row)
        data.update(
            {
                "observation_date": trade_date,
                "period_start": data.get("period_end"),
                "period_end": trade_date,
                "available_at": trade_date,
                "ingested_at": trade_date,
                "created_at": trade_date,
            }
        )
        columns = list(data)
        quoted = ",".join(f'"{column}"' for column in columns)
        placeholders = ",".join("?" for _ in columns)
        conn.execute(
            f"INSERT INTO factor_return_series({quoted})"
            f" VALUES({placeholders})",
            tuple(data[column] for column in columns),
        )


def _append_candidate_rows(benchmark_db, trade_date):
    conn = sqlite3.connect(benchmark_db)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT instrument_id,close,built_at
            FROM index_daily
            WHERE trade_date=(
              SELECT MAX(trade_date) FROM index_daily d2
              WHERE d2.instrument_id=index_daily.instrument_id
            )
            ORDER BY instrument_id
            """
        ).fetchall()
        for row in rows:
            instrument_id = row["instrument_id"]
            latest = conn.execute(
                """
                SELECT close FROM index_daily
                WHERE instrument_id=?
                ORDER BY trade_date DESC LIMIT 1
                """,
                (instrument_id,),
            ).fetchone()
            latest_close = float(latest["close"]) if latest else 100.0
            conn.execute(
                """
                INSERT INTO index_daily(
                  instrument_id,trade_date,close,built_at
                ) VALUES(?,?,?,?)
                """,
                (
                    instrument_id,
                    trade_date,
                    latest_close * 1.01,
                    row["built_at"],
                ),
            )
            conn.execute(
                """
                INSERT INTO index_daily_raw(
                  instrument_id,source_id,trade_date,close,imported_at
                ) VALUES(?,?,?,?,?)
                """,
                (
                    instrument_id,
                    "TEST",
                    trade_date,
                    latest_close * 1.01,
                    "2026-12-17T00:00:00+08:00",
                ),
            )
        conn.commit()
    finally:
        conn.close()


class FactorFuturePerturbationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="v21_3c2_")
        cls.root = Path(cls.tmp.name)
        cls.fixture = build_fixture(cls.root / "fixture")
        baseline_db, baseline_benchmark = copy_case(
            cls.fixture, cls.root / "baseline"
        )
        cls.baseline_db = baseline_db
        cls.baseline = quality_snapshot(
            baseline_db,
            baseline_benchmark,
            cls.fixture.as_of,
        )
        cls.factor_codes = sorted(REFERENCE_CALENDAR_BY_FACTOR)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _case(self, name):
        return copy_case(self.fixture, self.root / "cases" / name)

    def _assert_snapshot_equal(self, expected, actual, label):
        expected_core = _snapshot_core(expected)
        actual_core = _snapshot_core(actual)
        with self.subTest(label=label, part="report"):
            self.assertEqual(actual_core["report"], expected_core["report"])
        with self.subTest(label=label, part="checks"):
            self.assertEqual(actual_core["checks"], expected_core["checks"])
        with self.subTest(label=label, part="digests"):
            self.assertEqual(actual_core["digests"], expected_core["digests"])

    def _mutate_db(self, db, callback):
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            callback(conn)
            conn.commit()
        finally:
            conn.close()

    def _run_factor_perturbation(self, name, callback):
        db, benchmark = self._case(name)
        self._mutate_db(db, callback)
        actual = quality_snapshot(
            db, benchmark, self.fixture.as_of
        )
        self._assert_snapshot_equal(self.baseline, actual, name)

    def test_factor_future_perturbations_keep_historical_snapshot(self):
        as_of = self.fixture.as_of.strftime("%Y-%m-%d")
        last_date = self.fixture.dates[-1]
        appended_date = (last_date + pd.Timedelta(days=7)).strftime(
            "%Y-%m-%d"
        )
        scenarios = {
            "modify_future_returns": lambda conn: conn.execute(
                """
                UPDATE factor_return_series
                SET return_value = return_value * 7.0 + 0.75
                WHERE is_primary=1 AND observation_date>?
                """,
                (as_of,),
            ),
            "append_future_rows": lambda conn: _append_factor_rows(
                conn, self.factor_codes, appended_date
            ),
            "delete_future_rows": lambda conn: conn.execute(
                """
                DELETE FROM factor_return_series
                WHERE observation_date>?
                """,
                (as_of,),
            ),
            "modify_future_available_at": lambda conn: conn.execute(
                """
                UPDATE factor_return_series
                SET available_at='2020-01-01'
                WHERE observation_date>?
                """,
                (as_of,),
            ),
        }
        for name, callback in scenarios.items():
            self._run_factor_perturbation(name, callback)

    def test_raw_market_future_perturbations_keep_historical_snapshot(self):
        as_of = self.fixture.as_of.strftime("%Y-%m-%d")
        future_day_2 = (
            self.fixture.dates[-1] + pd.Timedelta(days=8)
        ).strftime("%Y-%m-%d")
        future_day_3 = (
            self.fixture.dates[AS_OF_INDEX] + pd.Timedelta(days=4)
        ).strftime("%Y-%m-%d")
        future_existing = self.fixture.dates[AS_OF_INDEX + 10].strftime(
            "%Y-%m-%d"
        )
        latest_closes = {}
        conn = sqlite3.connect(self.fixture.db)
        try:
            for row in conn.execute(
                """
                SELECT series_id,close_value
                FROM market_series
                WHERE trade_date>?
                ORDER BY series_id,trade_date
                """,
                (as_of,),
            ):
                latest_closes[row[0]] = float(row[1])
        finally:
            conn.close()
        scenarios = {
            "modify_future_closes": lambda c: c.execute(
                """
                UPDATE market_series
                SET close_value=close_value*8.0+10.0
                WHERE trade_date>?
                """,
                (as_of,),
            ),
            "append_future_trading_day": lambda c: _insert_market_rows(
                c,
                future_day_3,
                {key: value * 1.1 for key, value in latest_closes.items()},
            ),
            "modify_single_future_day_price": lambda c: c.execute(
                """
                UPDATE market_series
                SET close_value=99999.0
                WHERE trade_date=?
                """,
                (future_existing,),
            ),
            "append_future_abnormal_prices": lambda c: _insert_market_rows(
                c,
                future_day_2,
                {key: 1.0e9 for key in latest_closes},
            ),
        }
        for name, callback in scenarios.items():
            self._run_factor_perturbation(name, callback)

    def test_future_raw_availability_and_revision_metadata_keep_snapshot(self):
        seed_db, seed_benchmark = copy_case(
            self.fixture, self.root / "variants" / "raw_metadata_seed"
        )
        conn = sqlite3.connect(seed_db)
        try:
            _add_column(conn, "market_series", "available_at", "TEXT")
            _add_column(conn, "market_series", "ingested_at", "TEXT")
            _add_column(conn, "market_series", "revision_at", "TEXT")
            conn.execute(
                """
                UPDATE market_series
                SET available_at=trade_date,
                    ingested_at='2026-12-17T00:00:00+08:00',
                    revision_at='2020-01-01'
                """
            )
            conn.commit()
        finally:
            conn.close()
        baseline_db, baseline_benchmark = copy_case(
            self.fixture, self.root / "variants" / "raw_metadata_baseline"
        )
        shutil.copy2(seed_db, baseline_db)
        baseline = quality_snapshot(
            baseline_db, baseline_benchmark, self.fixture.as_of
        )
        case_db, case_benchmark = copy_case(
            self.fixture, self.root / "variants" / "raw_metadata_case"
        )
        shutil.copy2(seed_db, case_db)
        as_of = self.fixture.as_of.strftime("%Y-%m-%d")
        conn = sqlite3.connect(case_db)
        try:
            conn.execute(
                """
                UPDATE market_series
                SET available_at='2010-01-01',
                    ingested_at='2030-01-01T00:00:00+08:00',
                    revision_at='2030-01-02'
                WHERE trade_date>?
                """,
                (as_of,),
            )
            conn.commit()
        finally:
            conn.close()
        actual = quality_snapshot(
            case_db, case_benchmark, self.fixture.as_of
        )
        self._assert_snapshot_equal(
            baseline, actual, "future_raw_metadata"
        )

    def test_reference_calendar_future_trading_day_is_ignored(self):
        reference_as_of = self.fixture.dates[AS_OF_INDEX] - pd.Timedelta(
            days=1
        )  # Thursday before the next Friday
        baseline_db, baseline_benchmark = self._case(
            "reference_baseline"
        )
        conn = sqlite3.connect(baseline_db)
        try:
            conn.execute(
                "DELETE FROM market_series WHERE trade_date>?",
                (reference_as_of.strftime("%Y-%m-%d"),),
            )
            conn.commit()
        finally:
            conn.close()
        baseline = quality_snapshot(
            baseline_db, baseline_benchmark, reference_as_of
        )

        case_db, case_benchmark = self._case("reference_case")
        conn = sqlite3.connect(case_db)
        try:
            conn.execute(
                "DELETE FROM market_series WHERE trade_date>?",
                (reference_as_of.strftime("%Y-%m-%d"),),
            )
            conn.commit()
        finally:
            conn.close()
        future_friday = self.fixture.dates[AS_OF_INDEX]
        source = sqlite3.connect(self.fixture.db)
        source.row_factory = sqlite3.Row
        try:
            closes = {
                row["series_id"]: float(row["close_value"])
                for row in source.execute(
                    """
                    SELECT series_id,close_value
                    FROM market_series WHERE trade_date=?
                    """,
                    (future_friday.strftime("%Y-%m-%d"),),
                )
            }
        finally:
            source.close()
        conn = sqlite3.connect(case_db)
        try:
            _insert_market_rows(conn, future_friday.strftime("%Y-%m-%d"), closes)
            conn.commit()
        finally:
            conn.close()
        actual = quality_snapshot(
            case_db, case_benchmark, reference_as_of
        )
        self._assert_snapshot_equal(
            baseline, actual, "reference_future_trading_day"
        )

    def test_mad_and_volatility_windows_ignore_future_returns(self):
        baseline_checks = _checks_by_code(self.baseline)
        for factor_code in self.factor_codes:
            mad = baseline_checks[(factor_code, "ANOM002")]["details"]
            vol = baseline_checks[(factor_code, "ANOM003")]["details"]
            self.assertEqual(mad["window"], QUALITY_THRESHOLDS.mad_window)
            self.assertEqual(
                mad["min_periods"], QUALITY_THRESHOLDS.mad_min_periods
            )
            self.assertEqual(
                mad["window_position"], "strictly_prior"
            )
            self.assertEqual(
                vol["short_window"], QUALITY_THRESHOLDS.vol_short_window
            )
            self.assertEqual(
                vol["long_window"], QUALITY_THRESHOLDS.vol_long_window
            )
            self.assertEqual(
                vol["window_position"], "ends_at_observation"
            )
        db, benchmark = self._case("mad_vol_future")
        self._mutate_db(
            db,
            lambda conn: conn.execute(
                """
                UPDATE factor_return_series
                SET return_value=25.0
                WHERE is_primary=1 AND observation_date>?
                """,
                (self.fixture.as_of.strftime("%Y-%m-%d"),),
            ),
        )
        actual = quality_snapshot(
            db, benchmark, self.fixture.as_of
        )
        self._assert_snapshot_equal(
            self.baseline, actual, "mad_vol_future"
        )
        actual_checks = _checks_by_code(actual)
        for factor_code in self.factor_codes:
            for code in ("ANOM002", "ANOM003"):
                for item in actual_checks[(factor_code, code)]["details"][
                    "candidate_anomalies"
                ]:
                    self.assertLessEqual(
                        item["observation_date"],
                        self.fixture.as_of.strftime("%Y-%m-%d"),
                    )

    def test_candidate_future_perturbations_keep_historical_snapshot(self):
        as_of = self.fixture.as_of.strftime("%Y-%m-%d")
        appended_date = (
            self.fixture.dates[-1] + pd.Timedelta(days=7)
        ).strftime("%Y-%m-%d")
        scenarios = {
            "modify_future_candidate_closes": lambda benchmark: (
                _mutate_candidate(
                    benchmark,
                    """
                    UPDATE index_daily
                    SET close=close*6.0+20.0
                    WHERE trade_date>?
                    """,
                    as_of,
                ),
                _mutate_candidate(
                    benchmark,
                    """
                    UPDATE index_daily_raw
                    SET close=close*6.0+20.0
                    WHERE trade_date>?
                    """,
                    as_of,
                ),
            ),
            "append_future_candidate_rows": lambda benchmark: (
                _append_candidate_rows(benchmark, appended_date)
            ),
            "delete_future_candidate_rows": lambda benchmark: (
                _mutate_candidate(
                    benchmark,
                    "DELETE FROM index_daily WHERE trade_date>?",
                    as_of,
                ),
                _mutate_candidate(
                    benchmark,
                    "DELETE FROM index_daily_raw WHERE trade_date>?",
                    as_of,
                ),
            ),
        }
        for name, callback in scenarios.items():
            with self.subTest(scenario=name):
                db, benchmark = self._case(name)
                callback(benchmark)
                actual = quality_snapshot(
                    db, benchmark, self.fixture.as_of
                )
                self._assert_snapshot_equal(
                    self.baseline, actual, name
                )

    def test_t_plus_one_changes_historical_snapshot(self):
        db, benchmark = self._case("t_plus_one")
        next_as_of = self.fixture.dates[AS_OF_INDEX + 1]
        actual = quality_snapshot(db, benchmark, next_as_of)
        self.assertNotEqual(
            _snapshot_core(actual)["digests"]["factor_return_series"],
            _snapshot_core(self.baseline)["digests"][
                "factor_return_series"
            ],
        )
        self.assertNotEqual(
            actual["report"]["factors"]["MARKET"][
                "latest_observation_date"
            ],
            self.baseline["report"]["factors"]["MARKET"][
                "latest_observation_date"
            ],
        )
        self.assertNotEqual(
            _snapshot_core(actual), _snapshot_core(self.baseline)
        )

    def _revision_seed(self, name, table):
        db, benchmark = self._case(name)
        conn = sqlite3.connect(db)
        try:
            _add_column(conn, table, "revision_at", "TEXT")
            conn.execute(
                f'UPDATE "{table}" SET revision_at=?',
                ("2020-01-01",),
            )
            conn.commit()
        finally:
            conn.close()
        return db, benchmark

    def test_historical_factor_revision_after_as_of_is_not_used(self):
        seed_db, benchmark = self._revision_seed(
            "factor_revision_seed", "factor_return_series"
        )
        target_date = self.fixture.dates[100].strftime("%Y-%m-%d")
        baseline_db = self.root / "cases" / "factor_revision_baseline.db"
        shutil.copy2(seed_db, baseline_db)
        baseline = quality_snapshot(
            baseline_db, benchmark, self.fixture.as_of
        )

        revised_db = self.root / "cases" / "factor_revision_case.db"
        shutil.copy2(seed_db, revised_db)
        conn = sqlite3.connect(revised_db)
        try:
            conn.execute(
                """
                UPDATE factor_return_series
                SET return_value=9.87654321,
                    revision_at=?
                WHERE factor_code='MARKET' AND observation_date=?
                  AND is_primary=1
                """,
                (
                    (
                        self.fixture.as_of
                        + pd.Timedelta(days=1)
                    ).strftime("%Y-%m-%d"),
                    target_date,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        revised = quality_snapshot(
            revised_db, benchmark, self.fixture.as_of
        )

        deleted_db = self.root / "cases" / "factor_revision_deleted.db"
        shutil.copy2(seed_db, deleted_db)
        conn = sqlite3.connect(deleted_db)
        try:
            conn.execute(
                """
                DELETE FROM factor_return_series
                WHERE factor_code='MARKET' AND observation_date=?
                  AND is_primary=1
                """,
                (target_date,),
            )
            conn.commit()
        finally:
            conn.close()
        deleted = quality_snapshot(
            deleted_db, benchmark, self.fixture.as_of
        )
        self._assert_snapshot_equal(
            deleted, revised, "factor_revision_equals_deleted"
        )
        self.assertNotEqual(
            _snapshot_core(revised)["digests"]["factor_return_series"],
            _snapshot_core(baseline)["digests"]["factor_return_series"],
        )
        asof002 = _checks_by_code(revised)[("MARKET", "ASOF002")]
        self.assertEqual(asof002["result_status"], "WARNING")
        self.assertEqual(
            asof002["details"]["as_of_evidence_status"],
            "INSUFFICIENT_ASOF_EVIDENCE",
        )
        self.assertIn(
            "FACTOR_REVISION_HISTORY_UNAVAILABLE",
            asof002["details"]["mandatory_gaps"],
        )

    def test_historical_market_revision_after_as_of_is_not_used(self):
        seed_db, benchmark = self._revision_seed(
            "market_revision_seed", "market_series"
        )
        target_date = self.fixture.dates[100].strftime("%Y-%m-%d")
        baseline_db = self.root / "cases" / "market_revision_baseline.db"
        shutil.copy2(seed_db, baseline_db)
        baseline = quality_snapshot(
            baseline_db, benchmark, self.fixture.as_of
        )

        revised_db = self.root / "cases" / "market_revision_case.db"
        shutil.copy2(seed_db, revised_db)
        conn = sqlite3.connect(revised_db)
        try:
            conn.execute(
                """
                UPDATE market_series
                SET close_value=123456789.0,
                    revision_at=?
                WHERE series_id='WIND::H00985.CSI'
                  AND trade_date=?
                """,
                (
                    (
                        self.fixture.as_of
                        + pd.Timedelta(days=1)
                    ).strftime("%Y-%m-%d"),
                    target_date,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        revised = quality_snapshot(
            revised_db, benchmark, self.fixture.as_of
        )

        deleted_db = self.root / "cases" / "market_revision_deleted.db"
        shutil.copy2(seed_db, deleted_db)
        conn = sqlite3.connect(deleted_db)
        try:
            conn.execute(
                """
                DELETE FROM market_series
                WHERE series_id='WIND::H00985.CSI'
                  AND trade_date=?
                """,
                (target_date,),
            )
            conn.commit()
        finally:
            conn.close()
        deleted = quality_snapshot(
            deleted_db, benchmark, self.fixture.as_of
        )
        self.assertEqual(
            _snapshot_core(revised)["digests"],
            _snapshot_core(deleted)["digests"],
        )
        self.assertEqual(
            _checks_without(revised, {"ASOF002"}),
            _checks_without(deleted, {"ASOF002"}),
        )
        self.assertNotEqual(
            _snapshot_core(revised)["digests"],
            _snapshot_core(baseline)["digests"],
        )
        asof002 = _checks_by_code(revised)[("MARKET", "ASOF002")]
        self.assertEqual(asof002["result_status"], "WARNING")
        self.assertEqual(
            asof002["details"]["as_of_evidence_status"],
            "INSUFFICIENT_ASOF_EVIDENCE",
        )
        self.assertIn(
            "RAW_REVISION_AFTER_AS_OF:WIND::H00985.CSI",
            asof002["details"]["mandatory_gaps"],
        )


def _mutate_candidate(benchmark_db, sql, parameter):
    conn = sqlite3.connect(benchmark_db)
    try:
        conn.execute(sql, (parameter,))
        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    unittest.main()
