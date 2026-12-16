import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd

from portfolio_system import analytics
from portfolio_system.analytics import series_metrics
from portfolio_system.integrate import (
    PRESERVED_EXTENSION_TABLES,
    preserve_extension_tables,
)
from portfolio_system.market_data_engine import (
    market_weekly_frame,
    refresh_independent_market_regimes,
    trailing_stress_labels,
)
from portfolio_system.migrations import ensure_schema
from portfolio_system.time_availability import (
    AvailabilityPolicy,
    market_series_availability,
    market_series_observations,
    private_nav_observations,
    public_nav_observations,
    weekly_return_frame,
)
from portfolio_system.unified_universe import (
    load_raw_series,
    load_raw_series_with_availability,
    load_weekly_returns,
)


PUBLIC_ID = "OF:000001"
PRIVATE_ID = "PF000001"
CUTOFF = "2025-03-21"


def _write_public_nav(
    path: Path,
    fund_id: str,
    dates,
    values,
    information_dates,
) -> None:
    conn = sqlite3.connect(path)
    conn.executemany(
        """
        INSERT OR REPLACE INTO fund_nav(
          fund_id,date,nav,acc_nav,adj_nav,information_date
        ) VALUES(?,?,?,?,?,?)
        """,
        [
            (
                fund_id,
                date.strftime("%Y-%m-%d"),
                float(value),
                float(value),
                float(value),
                information_date,
            )
            for date, value, information_date in zip(
                dates, values, information_dates
            )
        ],
    )
    conn.commit()
    conn.close()


class TimeAvailabilityDBTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.public_db = self.root / "public.db"
        self.main_db = self.root / "main.db"
        self.dates = pd.date_range("2025-01-03", periods=12, freq="W-FRI")
        returns = np.tile([0.01, -0.005, 0.007], 4)[: len(self.dates)]
        self.public_values = 100 * np.cumprod(1 + returns)
        self.private_values = 200 * np.cumprod(1 + returns[::-1] * 0.5)
        self.information_dates = [
            (date + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            for date in self.dates
        ]
        self._build_public_db()
        self._build_main_db()

    def tearDown(self):
        self.tmp.cleanup()

    def _build_public_db(self):
        conn = sqlite3.connect(self.public_db)
        conn.execute(
            """
            CREATE TABLE fund_nav(
              fund_id TEXT,
              date TEXT,
              nav REAL,
              acc_nav REAL,
              adj_nav REAL,
              information_date TEXT,
              PRIMARY KEY(fund_id,date)
            )
            """
        )
        conn.commit()
        conn.close()
        _write_public_nav(
            self.public_db,
            "000001",
            self.dates,
            self.public_values,
            self.information_dates,
        )

    def _build_main_db(self):
        conn = sqlite3.connect(self.main_db)
        conn.executescript(
            """
            CREATE TABLE products(
              canonical_id TEXT PRIMARY KEY,
              display_name TEXT,
              primary_source TEXT,
              primary_source_id TEXT
            );
            CREATE TABLE nav_history(
              source TEXT,
              source_id TEXT,
              nav_date TEXT,
              unit_nav REAL,
              acc_nav REAL,
              adj_nav REAL,
              quality TEXT,
              PRIMARY KEY(source,source_id,nav_date)
            );
            """
        )
        conn.executescript(analytics.METRICS_SCHEMA)
        ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO unified_source_registry(
              source_key,asset_class,db_path,access_mode,enabled,
              schema_version,data_cutoff,notes,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                "public_fund_real",
                "public",
                str(self.public_db),
                "immutable_readonly",
                1,
                12,
                "2025-03-21",
                "test",
                "2025-03-22T00:00:00+08:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO unified_source_registry(
              source_key,asset_class,db_path,access_mode,enabled,
              schema_version,data_cutoff,notes,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                "private_fund_analysis",
                "private",
                str(self.main_db),
                "immutable_readonly",
                1,
                12,
                "2025-03-21",
                "test",
                "2025-03-22T00:00:00+08:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO instrument_catalog(
              global_id,asset_class,source_key,source_id,display_name,
              strategy,fund_family,updated_at
            ) VALUES(?,?,?,?,?,?,?,?)
            """,
            (
                PUBLIC_ID,
                "public",
                "public_fund_real",
                "000001",
                "测试公募",
                "股票型",
                "测试公募",
                "2025-03-22T00:00:00+08:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO instrument_catalog(
              global_id,asset_class,source_key,source_id,display_name,
              strategy,fund_family,updated_at
            ) VALUES(?,?,?,?,?,?,?,?)
            """,
            (
                PRIVATE_ID,
                "private",
                "private_fund_analysis",
                PRIVATE_ID,
                "测试私募",
                "量化股多",
                "测试私募",
                "2025-03-22T00:00:00+08:00",
            ),
        )
        conn.execute(
            "INSERT INTO products VALUES(?,?,?,?)",
            (PRIVATE_ID, "测试私募", "test", PRIVATE_ID),
        )
        conn.executemany(
            "INSERT INTO nav_history VALUES(?,?,?,?,?,?,?)",
            [
                (
                    "test",
                    PRIVATE_ID,
                    date.strftime("%Y-%m-%d"),
                    float(value),
                    float(value),
                    float(value),
                    "adjusted",
                )
                for date, value in zip(self.dates, self.private_values)
            ],
        )
        conn.commit()
        conn.close()

    def _append_future_data(self):
        future = pd.date_range("2025-03-28", periods=4, freq="W-FRI")
        public_values = self.public_values[-1] * np.cumprod(
            np.repeat(1.01, len(future))
        )
        private_values = self.private_values[-1] * np.cumprod(
            np.repeat(0.995, len(future))
        )
        future_info = [
            (date + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            for date in future
        ]
        _write_public_nav(
            self.public_db,
            "000001",
            future,
            public_values,
            future_info,
        )
        conn = sqlite3.connect(self.main_db)
        conn.executemany(
            "INSERT INTO nav_history VALUES(?,?,?,?,?,?,?)",
            [
                (
                    "test",
                    PRIVATE_ID,
                    date.strftime("%Y-%m-%d"),
                    float(value),
                    float(value),
                    float(value),
                    "adjusted",
                )
                for date, value in zip(future, private_values)
            ],
        )
        conn.commit()
        conn.close()

    def test_future_data_perturbation_does_not_change_history(self):
        def snapshot():
            payloads = {
                instrument_id: load_raw_series_with_availability(
                    instrument_id,
                    self.main_db,
                    as_of_date=CUTOFF,
                )
                for instrument_id in (PUBLIC_ID, PRIVATE_ID)
            }
            weekly = load_weekly_returns(
                [PUBLIC_ID, PRIVATE_ID],
                self.main_db,
                as_of_date=CUTOFF,
            )
            metrics = {}
            for instrument_id, payload in payloads.items():
                result = series_metrics(payload["series"])
                self.assertIsNotNone(result)
                result.pop("weekly_series", None)
                metrics[instrument_id] = result
            return payloads, weekly, metrics

        before_payloads, before_weekly, before_metrics = snapshot()
        self._append_future_data()
        after_payloads, after_weekly, after_metrics = snapshot()

        for instrument_id in (PUBLIC_ID, PRIVATE_ID):
            pd.testing.assert_series_equal(
                before_payloads[instrument_id]["series"],
                after_payloads[instrument_id]["series"],
            )
            self.assertEqual(
                before_metrics[instrument_id],
                after_metrics[instrument_id],
            )
        pd.testing.assert_frame_equal(before_weekly, after_weekly)

    def test_public_information_date_controls_visibility(self):
        cutoff = "2025-01-10"
        payload = load_raw_series_with_availability(
            PUBLIC_ID,
            self.main_db,
            as_of_date=cutoff,
        )
        self.assertEqual(
            payload["series"].index.max().strftime("%Y-%m-%d"),
            "2025-01-03",
        )
        self.assertNotIn(
            pd.Timestamp("2025-01-10"),
            payload["series"].index,
        )
        self.assertTrue(payload["metadata"]["lookahead_safe"])
        self.assertEqual(
            payload["metadata"]["availability_confidence"],
            {"HIGH": 1},
        )
        visible_after = load_raw_series_with_availability(
            PUBLIC_ID,
            self.main_db,
            as_of_date="2025-01-11",
        )
        self.assertIn(
            pd.Timestamp("2025-01-10"),
            visible_after["series"].index,
        )
        self.assertEqual(
            load_weekly_returns(
                [PUBLIC_ID],
                self.main_db,
                as_of_date="2025-01-10",
            ).empty,
            True,
        )

    def test_missing_public_information_date_is_not_marked_safe(self):
        observations = public_nav_observations(
            ["2025-01-03"],
            [1.0],
            [None],
        )
        row = observations.iloc[0]
        self.assertEqual(row["availability_confidence"], "LOW")
        self.assertEqual(
            row["availability_source"],
            "observation_date_fallback",
        )
        self.assertFalse(bool(row["lookahead_safe"]))

    def test_private_availability_policy_and_confidence(self):
        payload = load_raw_series_with_availability(
            PRIVATE_ID,
            self.main_db,
            as_of_date="2025-01-10",
        )
        self.assertEqual(
            payload["series"].index.max().strftime("%Y-%m-%d"),
            "2025-01-10",
        )
        self.assertFalse(payload["metadata"]["lookahead_safe"])
        self.assertEqual(
            payload["metadata"]["availability_confidence"],
            {"LOW": 2},
        )
        self.assertIn(
            "private_availability_from_policy_not_publication_confirmed",
            payload["metadata"]["warnings"],
        )
        self.assertEqual(
            payload["metadata"]["availability_policy"]["private_policy"],
            "observation_date",
        )
        lagged = load_raw_series_with_availability(
            PRIVATE_ID,
            self.main_db,
            as_of_date="2025-01-20",
            availability_policy={"private_lag_days": 14},
        )
        self.assertEqual(
            lagged["series"].index.max().strftime("%Y-%m-%d"),
            "2025-01-03",
        )
        self.assertEqual(
            lagged["metadata"]["availability_policy"]["private_lag_days"],
            14,
        )
        observations = private_nav_observations(
            ["2025-01-03"],
            [1.0],
            AvailabilityPolicy(private_lag_days=2),
        )
        self.assertEqual(
            observations.iloc[0]["availability_policy"],
            "private_nav_observation_date_plus_2d",
        )
        self.assertEqual(
            observations.iloc[0]["available_at"].strftime("%Y-%m-%d"),
            "2025-01-05",
        )
        self.assertFalse(bool(observations.iloc[0]["lookahead_safe"]))

    def test_weekly_label_does_not_move_weekend_observation_earlier(self):
        observations = public_nav_observations(
            ["2024-12-27", "2025-01-03", "2025-01-04"],
            [100.0, 110.0, 200.0],
            ["2024-12-27", "2025-01-04", "2025-01-05"],
        )
        returns, details = weekly_return_frame(observations)
        label = pd.Timestamp("2025-01-03")
        self.assertIn(label, returns.index)
        self.assertAlmostEqual(returns.loc[label], 0.10, places=12)
        self.assertEqual(
            details.loc[label, "period_end"].strftime("%Y-%m-%d"),
            "2025-01-03",
        )
        self.assertEqual(
            details.loc[label, "available_at"].strftime("%Y-%m-%d"),
            "2025-01-04",
        )
        self.assertNotIn(pd.Timestamp("2025-01-04"), returns.index)
        self.assertIn(pd.Timestamp("2025-01-10"), returns.index)
        self.assertAlmostEqual(
            returns.loc[pd.Timestamp("2025-01-10")],
            200.0 / 110.0 - 1,
            places=12,
        )
        before_disclosure, _ = weekly_return_frame(
            observations,
            as_of_date="2025-01-03",
        )
        self.assertTrue(before_disclosure.empty)
        after_disclosure, _ = weekly_return_frame(
            observations,
            as_of_date="2025-01-04",
        )
        self.assertIn(pd.Timestamp("2025-01-03"), after_disclosure.index)
        self.assertNotIn(pd.Timestamp("2025-01-10"), after_disclosure.index)

    def test_market_publish_date_truncates_backfilled_history(self):
        catalog = {
            "publish_date": "2023-08-11",
            "first_available_date": "2013-12-31",
        }
        bounds = market_series_availability(catalog)
        self.assertEqual(bounds["available_from"], "2023-08-11")
        self.assertEqual(bounds["availability_confidence"], "HIGH")
        self.assertTrue(bounds["lookahead_safe"])
        observations, metadata = market_series_observations(
            ["2013-12-31", "2023-08-10", "2023-08-11", "2023-08-14"],
            [100.0, 110.0, 120.0, 121.0],
            catalog,
        )
        self.assertEqual(
            [date.strftime("%Y-%m-%d") for date in observations["observation_date"]],
            ["2023-08-11", "2023-08-14"],
        )
        self.assertEqual(metadata["available_from"], "2023-08-11")
        missing_publish = market_series_availability(
            {
                "publish_date": None,
                "first_available_date": "2020-01-01",
            }
        )
        self.assertEqual(missing_publish["available_from"], "2020-01-01")
        self.assertEqual(missing_publish["availability_confidence"], "LOW")
        self.assertFalse(missing_publish["lookahead_safe"])
        self.assertIn("publish_date_missing", missing_publish["warnings"])

    def test_trailing_stress_labels_ignore_future_returns(self):
        index = pd.date_range("2022-01-07", periods=160, freq="W-FRI")
        rng = np.random.default_rng(5)
        values = pd.Series(rng.normal(0.001, 0.02, 160), index=index)
        full = trailing_stress_labels(values)
        partial = trailing_stress_labels(values.iloc[:120])
        result = full.iloc[:120].copy()
        result["warmup"] = result["warmup"].astype(bool)
        partial["warmup"] = partial["warmup"].astype(bool)
        pd.testing.assert_frame_equal(result, partial)

    def test_market_weekly_frame_and_regime_respect_publish_date(self):
        series_id = "TEST::PUBLISHED"
        conn = sqlite3.connect(self.main_db)
        self.addCleanup(conn.close)
        conn.execute(
            """
            INSERT INTO market_series_catalog(
              series_id,source,code,name,asset_class,market_role,return_type,
              currency,publish_date,base_date,first_available_date,
              eligible_for_optimizer,comparable_to_standard_tr,quality_flag,
              notes,imported_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                series_id,
                "TEST",
                "TEST",
                "测试指数",
                "股票",
                "all_share",
                "TR",
                "CNY",
                "2023-07-01",
                "2022-12-30",
                "2022-12-31",
                1,
                1,
                None,
                "test",
                "2023-07-01T00:00:00+08:00",
            ),
        )
        dates = pd.bdate_range("2023-01-03", "2024-12-31")
        values = 1000 * np.cumprod(
            np.repeat(1.0005, len(dates))
        )
        conn.executemany(
            """
            INSERT INTO market_series(
              series_id,trade_date,return_value,close_value,source,frequency,
              metadata_json
            ) VALUES(?,?,?,?,?,?,?)
            """,
            [
                (
                    series_id,
                    date.strftime("%Y-%m-%d"),
                    None,
                    float(value),
                    "TEST",
                    "daily",
                    "{}",
                )
                for date, value in zip(dates, values)
            ],
        )
        conn.commit()
        self.assertTrue(
            market_weekly_frame(
                self.main_db,
                [series_id],
                as_of_date="2023-06-30",
            ).empty
        )
        visible = market_weekly_frame(
            self.main_db,
            [series_id],
            as_of_date="2023-08-31",
        )
        self.assertFalse(visible.empty)
        self.assertGreaterEqual(
            visible.index.min(),
            pd.Timestamp("2023-07-07"),
        )
        result = refresh_independent_market_regimes(
            conn,
            series_id=series_id,
            method="test_publish_method",
            as_of_date="2023-06-30",
        )
        self.assertEqual(result["status"], "empty")
        result = refresh_independent_market_regimes(
            conn,
            series_id=series_id,
            method="test_publish_method",
        )
        conn.close()
        self.assertGreater(result["rows"], 0)
        self.assertGreaterEqual(
            result["first_date"],
            "2023-07-01",
        )

    def test_preserve_extension_tables_keeps_structure_indexes_and_data(self):
        source = self.root / "rebuild_source.db"
        target = self.root / "rebuild_target.db"
        src = sqlite3.connect(source)
        src.executescript(
            """
            CREATE TABLE screening_presets(
              preset_id TEXT PRIMARY KEY,
              name TEXT,
              group_type TEXT,
              is_system INTEGER,
              enabled INTEGER,
              parameter_version TEXT,
              parameters_json TEXT,
              created_at TEXT,
              updated_at TEXT
            );
            CREATE INDEX idx_test_preset_group
              ON screening_presets(group_type);
            CREATE TRIGGER trg_test_preset_update
              AFTER INSERT ON screening_presets
              BEGIN
                UPDATE screening_presets
                SET updated_at=NEW.updated_at
                WHERE preset_id=NEW.preset_id;
              END;
            CREATE TABLE instrument_catalog(
              global_id TEXT PRIMARY KEY,
              strategy TEXT
            );
            CREATE INDEX idx_test_catalog_strategy
              ON instrument_catalog(strategy);
            CREATE TABLE candidate_pool_items(
              run_id INTEGER,
              global_id TEXT,
              PRIMARY KEY(run_id,global_id)
            );
            CREATE INDEX idx_test_pool_selected
              ON candidate_pool_items(run_id,global_id);
            """
        )
        src.execute(
            "INSERT INTO screening_presets VALUES(?,?,?,?,?,?,?,?,?)",
            ("custom_x", "保留预设", "mid", 0, 1, "1", "{}", "a", "a"),
        )
        src.execute("INSERT INTO instrument_catalog VALUES('PFKEEP01','量化股多')")
        src.execute("INSERT INTO candidate_pool_items VALUES(7,'PFKEEP01')")
        src.commit()
        src.close()
        dst = sqlite3.connect(target)
        self.addCleanup(dst.close)
        copied = preserve_extension_tables(dst, source)
        for table in (
            "screening_presets",
            "instrument_catalog",
            "candidate_pool_items",
        ):
            self.assertIn(table, copied)
            with closing(sqlite3.connect(source)) as source_conn:
                source_columns = [
                    row[1]
                    for row in source_conn.execute(
                        f'PRAGMA table_info("{table}")'
                    )
                ]
            target_columns = [
                row[1]
                for row in dst.execute(f'PRAGMA table_info("{table}")')
            ]
            self.assertEqual(target_columns, source_columns)
        with closing(sqlite3.connect(source)) as source_conn:
            source_indexes = {
                row[0]
                for row in source_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
        target_indexes = {
            row[0]
            for row in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        self.assertTrue(
            {
                "idx_test_preset_group",
                "idx_test_catalog_strategy",
                "idx_test_pool_selected",
            }.issubset(source_indexes)
        )
        self.assertTrue(
            {
                "idx_test_preset_group",
                "idx_test_catalog_strategy",
                "idx_test_pool_selected",
            }.issubset(target_indexes)
        )
        self.assertEqual(
            dst.execute(
                "SELECT COUNT(*) FROM screening_presets"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            dst.execute(
                "SELECT COUNT(*) FROM instrument_catalog"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            dst.execute(
                "SELECT COUNT(*) FROM candidate_pool_items"
            ).fetchone()[0],
            1,
        )
        self.assertIsNotNone(
            dst.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type='trigger' AND name='trg_test_preset_update'
                """
            ).fetchone()
        )
        self.assertEqual(dst.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        dst.close()

    def test_declared_extension_tables_keep_their_indexes(self):
        source = self.root / "declared_source.db"
        target = self.root / "declared_target.db"
        src = sqlite3.connect(source)
        src.executescript(analytics.METRICS_SCHEMA)
        ensure_schema(src)
        preserved_tables = set(PRESERVED_EXTENSION_TABLES)
        source_extension_indexes = {
            row[0]
            for row in src.execute(
                """
                SELECT name,tbl_name FROM sqlite_master
                WHERE type='index' AND sql IS NOT NULL
                """
            ).fetchall()
            if row[1] in preserved_tables
        }
        source_by_table = {}
        for table in preserved_tables:
            source_by_table[table] = {
                row[1]
                for row in src.execute(f'PRAGMA table_info("{table}")')
            }
        src.close()
        dst = sqlite3.connect(target)
        copied = preserve_extension_tables(dst, source)
        target_tables = {
            row[0]
            for row in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        target_indexes = {
            row[0]
            for row in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        try:
            self.assertTrue(preserved_tables.issubset(target_tables))
            self.assertEqual(set(copied), preserved_tables & target_tables)
            self.assertTrue(source_extension_indexes.issubset(target_indexes))
            for table in preserved_tables:
                target_columns = {
                    row[1]
                    for row in dst.execute(f'PRAGMA table_info("{table}")')
                }
                self.assertEqual(
                    target_columns,
                    source_by_table[table],
                )
        finally:
            dst.close()


if __name__ == "__main__":
    unittest.main()
